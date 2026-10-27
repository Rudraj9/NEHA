"""
voice/wake.py
-------------
Local, offline wake-word detection engine for NEHA Assistant.

Technology & Compliance:
- Provider: Vosk (Apache 2.0 licensed, local Kaldi-based offline speech recognizer).
- Processing: 100% on-device CPU execution. Zero cloud streaming, zero ambient audio uploads.
- Target Keyword: 'Hi NEHA'.
- Zero-Payment Architecture: Requires NO Picovoice AccessKey, NO recurring subscription,
  and NO paid accounts.
- Model Storage: Resolved relative to project root at `models/vosk-model-small-en-us-0.15`
  (or configurable via VOSK_MODEL_PATH).
- Vocabulary Verification: Checks whether 'hi' and 'neha' exist in the model's lexicon.
- Restricted Grammar with Unknown Path: Uses grammar `["hi neha", "stop listening", "bas neha", "[unk]"]`
  with the `[unk]` wildcard so unrelated background speech is never forced into the wake phrase.
- Single Shared Model: Loads the model once into memory across coordinator restarts.
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Dict, Any, Optional, Callable, Tuple, List

try:
    import vosk
except ImportError:
    vosk = None

try:
    import numpy as np
except ImportError:
    np = None

logger = logging.getLogger("neha_wake")

# Custom detector hook for automated testing: (frame) -> bool
_custom_wake_detector: Optional[Callable[[Any], bool]] = None

# Module-level cached Vosk Model singleton
_shared_vosk_model: Optional[Any] = None
_shared_model_path: Optional[str] = None

# Default relative model directory
DEFAULT_RELATIVE_MODEL = Path("models") / "vosk-model-small-en-us-0.15"
TARGET_PHRASE = "hi neha"
TARGET_WORDS = ["hi", "neha"]
DEFAULT_COOLDOWN_SEC = 2.0


def set_custom_wake_detector(detector: Optional[Callable[[Any], bool]]) -> None:
    """Sets a custom wake-word detector function for unit tests."""
    global _custom_wake_detector
    _custom_wake_detector = detector


def get_project_root() -> Path:
    """Returns absolute path to the NEHA project root."""
    return Path(__file__).resolve().parent.parent


def get_vosk_model_path() -> Path:
    """
    Returns resolved absolute path to the local Vosk model directory.
    Prefers VOSK_MODEL_PATH from environment (resolved relative to project root if not absolute),
    defaulting to `models/vosk-model-small-en-us-0.15`.
    """
    raw = os.environ.get("VOSK_MODEL_PATH", "").strip()
    if raw:
        candidate = Path(raw)
        return candidate if candidate.is_absolute() else (get_project_root() / candidate)
    return get_project_root() / DEFAULT_RELATIVE_MODEL


def get_wake_word_cooldown() -> float:
    """Returns detection cooldown in seconds (default: 2.0)."""
    try:
        val = float(os.environ.get("WAKE_WORD_COOLDOWN", str(DEFAULT_COOLDOWN_SEC)).strip())
        return max(0.5, min(10.0, val))
    except (ValueError, TypeError):
        return DEFAULT_COOLDOWN_SEC


def normalize_transcript(text: str) -> str:
    """Normalizes transcript by stripping punctuation and collapsing whitespace."""
    if not text:
        return ""
    cleaned = re.sub(r"[^\w\s]", "", text).strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def contains_strict_phrase(normalized_text: str, target_phrase: str = TARGET_PHRASE) -> bool:
    """
    Checks if target_phrase appears as an exact consecutive word sequence.
    Avoids loose partial matches (e.g. 'china' does not match 'neha').
    """
    if not normalized_text:
        return False

    tokens = normalized_text.split()
    target_tokens = target_phrase.lower().split()
    target_len = len(target_tokens)

    if len(tokens) < target_len:
        return False

    for i in range(len(tokens) - target_len + 1):
        if tokens[i : i + target_len] == target_tokens:
            return True

    return False


def get_shared_vosk_model(model_path: Optional[Path] = None) -> Any:
    """
    Retrieves or initializes the shared in-memory Vosk Model singleton.
    Loads once to prevent expensive re-parsing of acoustic/graph files.
    """
    global _shared_vosk_model, _shared_model_path

    if vosk is None:
        raise RuntimeError("Vosk library is not installed in the active environment.")

    resolved_path = str(model_path or get_vosk_model_path())

    if _shared_vosk_model is not None and _shared_model_path == resolved_path:
        return _shared_vosk_model

    if not os.path.isdir(resolved_path):
        raise FileNotFoundError(f"Vosk model directory not found at: {resolved_path}")

    vosk.SetLogLevel(-1)  # Quiet internal Kaldi debug messages
    logger.info("Loading shared Vosk model from: %s", resolved_path)
    _shared_vosk_model = vosk.Model(resolved_path)
    _shared_model_path = resolved_path
    return _shared_vosk_model


def check_model_vocabulary(model: Any, words: List[str] = TARGET_WORDS) -> Tuple[bool, Dict[str, int]]:
    """Checks whether target words exist in the model's lexicon graph."""
    results: Dict[str, int] = {}
    all_present = True

    for w in words:
        clean = w.strip().lower()
        try:
            wid = model.vosk_model_find_word(clean)
        except Exception:
            wid = -1
        results[clean] = wid
        if wid < 0:
            all_present = False

    return all_present, results


def check_wake_word_availability() -> Dict[str, Any]:
    """
    Verifies if local Vosk wake-word detection is ready and properly configured.
    Returns status dictionary with actionable checklist if setup is required.
    """
    if _custom_wake_detector is not None:
        return {
            "available": True,
            "configured": True,
            "provider": "Mock / Custom Test Detector",
            "keyword": "Hi NEHA",
            "missing": [],
            "checklist": [],
            "message": "Custom test detector is active.",
        }

    missing = []
    checklist = []

    # 1. Check Vosk library installation
    if vosk is None:
        missing.append("vosk library not installed in .venv")
        checklist.append("1. Run: .\\.venv\\Scripts\\pip install vosk")

    # 2. Check model directory
    model_dir = get_vosk_model_path()
    if not model_dir.is_dir():
        missing.append(f"Vosk model directory missing at: '{model_dir}'")
        checklist.append(
            f"2. Free Vosk small model download karein: https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"
        )
        checklist.append(
            f"3. Zip extract karein aur folder ko yahan rakhein: '{model_dir}'"
        )
    else:
        # Check essential Kaldi model files
        conf_dir = model_dir / "conf"
        am_dir = model_dir / "am"
        if not (conf_dir.exists() or am_dir.exists()):
            missing.append(f"Model directory at '{model_dir}' does not contain valid Kaldi model files")
            checklist.append(f"4. Re-extract valid Vosk model files into: '{model_dir}'")

    if missing:
        return {
            "available": False,
            "configured": False,
            "provider": "Vosk (Local Offline)",
            "keyword": "Hi NEHA",
            "model_path": str(model_dir),
            "missing": missing,
            "checklist": checklist,
            "message": "Local Vosk 'Hi NEHA' wake-word detection setup incomplete hai.",
        }

    # 3. Check vocabulary
    try:
        shared_model = get_shared_vosk_model(model_dir)
        all_ok, vmap = check_model_vocabulary(shared_model, TARGET_WORDS)
        if not all_ok:
            missing_words = [w for w, wid in vmap.items() if wid < 0]
            return {
                "available": False,
                "configured": False,
                "provider": "Vosk (Local Offline)",
                "keyword": "Hi NEHA",
                "model_path": str(model_dir),
                "missing": [f"Words not in model vocabulary: {', '.join(missing_words)}"],
                "checklist": ["Model does not contain the required vocabulary for 'Hi NEHA'."],
                "message": "Model vocabulary check failed.",
            }
    except Exception as e:
        return {
            "available": False,
            "configured": False,
            "provider": "Vosk (Local Offline)",
            "keyword": "Hi NEHA",
            "model_path": str(model_dir),
            "missing": [f"Model load error: {e}"],
            "checklist": ["Ensure model files are not corrupted."],
            "message": f"Error validating Vosk model: {e}",
        }

    return {
        "available": True,
        "configured": True,
        "provider": "Vosk (Local Offline)",
        "keyword": "Hi NEHA",
        "model_path": str(model_dir),
        "missing": [],
        "checklist": [],
        "message": "Local offline wake-word engine 'Hi NEHA' ke liye ready hai (Vosk).",
    }


class VoskWakeDetector:
    """
    On-device keyword spotter for 'Hi NEHA' using Kaldi/Vosk with restricted grammar.
    Processes 16kHz mono 16-bit PCM audio frames.
    """

    def __init__(self, model_path: Optional[Path] = None) -> None:
        self._is_ready = False
        self._frame_length = 2048  # 128ms @ 16kHz
        self._sample_rate = 16000
        self._last_wake_time: float = 0.0
        self._cooldown: float = get_wake_word_cooldown()
        self._recognizer = None

        if _custom_wake_detector is not None:
            self._is_ready = True
            return

        status = check_wake_word_availability()
        if not status["available"]:
            raise RuntimeError(
                f"Wake word detector cannot start: {'; '.join(status['missing'])}"
            )

        model_dir = model_path or get_vosk_model_path()
        model = get_shared_vosk_model(model_dir)

        # Restricted grammar with unknown wildcard to prevent false positives
        grammar_list = ["hi neha", "stop listening", "bas neha", "[unk]"]
        grammar_json = json.dumps(grammar_list)

        try:
            self._recognizer = vosk.KaldiRecognizer(model, float(self._sample_rate), grammar_json)
            self._is_ready = True
        except Exception as e:
            raise RuntimeError(f"Failed to create Vosk KaldiRecognizer: {e}")

    @property
    def frame_length(self) -> int:
        """Preferred audio block length in samples."""
        return self._frame_length

    @property
    def sample_rate(self) -> int:
        """Required sample rate (16000 Hz)."""
        return self._sample_rate

    def reset(self) -> None:
        """Resets the internal recognizer lattice and clears partial buffers."""
        if self._recognizer is not None:
            try:
                self._recognizer.Reset()
            except Exception:
                pass
        self._last_wake_time = 0.0

    def process(self, pcm_frame: Any) -> bool:
        """
        Processes a single chunk of 16-bit PCM audio samples.
        Returns True if 'Hi NEHA' wake phrase is recognized.
        """
        if _custom_wake_detector is not None:
            return bool(_custom_wake_detector(pcm_frame))

        if not self._is_ready or self._recognizer is None:
            return False

        # Convert input to raw PCM bytes
        if isinstance(pcm_frame, bytes):
            raw_bytes = pcm_frame
        elif np is not None and isinstance(pcm_frame, np.ndarray):
            raw_bytes = pcm_frame.astype(np.int16).tobytes()
        else:
            try:
                raw_bytes = bytes(pcm_frame)
            except Exception:
                return False

        now = time.time()

        try:
            if self._recognizer.AcceptWaveform(raw_bytes):
                # Final utterance result
                res_raw = self._recognizer.Result()
                res_json = json.loads(res_raw)
                text = res_json.get("text", "")
                norm = normalize_transcript(text)

                if contains_strict_phrase(norm, TARGET_PHRASE):
                    if (now - self._last_wake_time) >= self._cooldown:
                        self._last_wake_time = now
                        self._recognizer.Reset()
                        return True
            else:
                # In-progress partial result
                partial_raw = self._recognizer.PartialResult()
                partial_json = json.loads(partial_raw)
                partial_text = partial_json.get("partial", "")
                norm_part = normalize_transcript(partial_text)

                if contains_strict_phrase(norm_part, TARGET_PHRASE):
                    if (now - self._last_wake_time) >= self._cooldown:
                        self._last_wake_time = now
                        self._recognizer.Reset()
                        return True

            return False
        except Exception as e:
            logger.debug("Vosk recognition error: %s", e)
            return False

    def close(self) -> None:
        """Releases the active recognizer instance."""
        if self._recognizer is not None:
            try:
                self._recognizer.Reset()
            except Exception:
                pass
            self._recognizer = None
        self._is_ready = False


# Backward compatibility alias
PorcupineWakeDetector = VoskWakeDetector
