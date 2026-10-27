"""
tools/test_vosk_wake.py
-----------------------
Standalone Offline Microphone Wake-Word Experiment for NEHA.

Evaluates Vosk (local, open-source Kaldi-based ASR) for recognizing the spoken
phrase "Hi NEHA" completely offline on Windows without cloud services, API keys,
or recurring subscriptions.

Features:
- 100% offline local processing (Apache 2.0 licensed Kaldi/Vosk).
- Device enumeration (--list-devices) and device selection (--device <index|name>).
- Bounded audio queue (zero disk persistence, zero memory leaks).
- Strict phrase detection for "hi neha" with configurable cooldown (--cooldown).
- Duplicate suppression across partial and final recognition frames.
- Vocabulary verification: Verifies whether "hi" and "neha" exist in the model's lexicon.
- Restricted grammar option with [unk] wildcard path to prevent forced false positives.
- Clean shutdown on Ctrl+C.

Usage Examples:
  # 1. List input-capable microphones:
  python tools/test_vosk_wake.py --list-devices

  # 2. Check model vocabulary for required words without opening microphone:
  python tools/test_vosk_wake.py --check-vocab

  # 3. Run live microphone detection experiment (default model & mic):
  python tools/test_vosk_wake.py

  # 4. Run on a specific microphone with restricted grammar:
  python tools/test_vosk_wake.py --device 1 --grammar

  # 5. Specify a custom model path and 2.5s cooldown:
  python tools/test_vosk_wake.py --model models/vosk-model-small-en-us-0.15 --cooldown 2.5
"""

import argparse
import json
import os
import queue
import re
import sys
import time
from typing import Optional, List, Dict, Any, Tuple

# Audio dependencies
try:
    import sounddevice as sd
except ImportError:
    sd = None

try:
    import vosk
except ImportError:
    vosk = None

DEFAULT_MODEL_DIR = os.path.join("models", "vosk-model-small-en-us-0.15")
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_COOLDOWN_SEC = 2.0
TARGET_PHRASE = "hi neha"
TARGET_WORDS = ["hi", "neha"]


def print_banner() -> None:
    print("=" * 72)
    print("  NEHA Assistant - Standalone Offline Vosk Wake-Word Experiment")
    print("  100% Local Processing | No Cloud Streaming | Zero API Keys")
    print("=" * 72)


def list_devices() -> None:
    """Lists all available input-capable microphone devices."""
    if sd is None:
        print("[Error]: 'sounddevice' package is not installed in the active environment.")
        print("  Install via: .\\.venv\\Scripts\\python.exe -m pip install sounddevice")
        return

    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        default_input = sd.default.device[0] if hasattr(sd, "default") and sd.default.device else None

        print("\nAvailable Audio Input Devices (Microphones):")
        print(f" {'Index':<6} | {'Device Name':<38} | {'Host API':<14} | {'Ch':<3} | Status")
        print("-" * 72)

        count = 0
        for idx, dev in enumerate(devices):
            max_in = dev.get("max_input_channels", 0)
            if max_in > 0:
                count += 1
                hostapi_idx = dev.get("hostapi", 0)
                hostapi_name = (
                    hostapis[hostapi_idx].get("name", "Unknown")
                    if hostapis and hostapi_idx < len(hostapis)
                    else "Unknown"
                )
                status = "[Default Input]" if idx == default_input else ""
                dev_name = dev.get("name", f"Device {idx}")[:38]
                print(f" {idx:<6} | {dev_name:<38} | {hostapi_name:<14} | {max_in:<3} | {status}")

        print("-" * 72)
        print(f"Total input devices found: {count}\n")
        print("Run with a specific device: python tools/test_vosk_wake.py --device <index>")
    except Exception as e:
        print(f"[Error querying audio devices]: {e}")


def resolve_device(device_arg: Optional[str]) -> Optional[int]:
    """Resolves device index from command-line argument, .env MIC_DEVICE, or system default."""
    if sd is None:
        return None

    # 1. Explicit CLI argument
    if device_arg is not None and str(device_arg).strip() != "":
        arg_val = str(device_arg).strip()
        try:
            return int(arg_val)
        except ValueError:
            # Substring search
            devices = sd.query_devices()
            arg_lower = arg_val.lower()
            for idx, dev in enumerate(devices):
                if dev.get("max_input_channels", 0) > 0 and arg_lower in dev.get("name", "").lower():
                    return idx
            print(f"[Warning]: Device '{arg_val}' not found by name. Falling back to default.")

    # 2. Check environment variable MIC_DEVICE if set
    env_device = os.environ.get("MIC_DEVICE", "").strip()
    if env_device:
        try:
            return int(env_device)
        except ValueError:
            devices = sd.query_devices()
            env_lower = env_device.lower()
            for idx, dev in enumerate(devices):
                if dev.get("max_input_channels", 0) > 0 and env_lower in dev.get("name", "").lower():
                    return idx

    # 3. System default input
    default_dev = sd.default.device[0] if hasattr(sd, "default") and sd.default.device else None
    return default_dev if default_dev is not None and default_dev >= 0 else None


def check_vocabulary(model_path: str, words: List[str]) -> Tuple[bool, Dict[str, int]]:
    """
    Inspects whether target words exist in the model's lexicon using vosk_model_find_word.
    Returns (all_present, word_id_map).
    """
    if vosk is None:
        raise RuntimeError("Vosk is not installed in the active environment.")

    if not os.path.isdir(model_path):
        raise FileNotFoundError(f"Model directory not found at '{model_path}'.")

    vosk.SetLogLevel(-1)  # Quiet Kaldi logs during check
    model = vosk.Model(model_path)

    results: Dict[str, int] = {}
    all_present = True

    for w in words:
        clean_w = w.strip().lower()
        word_id = model.vosk_model_find_word(clean_w)
        results[clean_w] = word_id
        if word_id < 0:
            all_present = False

    return all_present, results


def normalize_transcript(text: str) -> str:
    """Normalizes transcript by removing punctuation and collapsing whitespace."""
    if not text:
        return ""
    # Strip common punctuation
    cleaned = re.sub(r"[^\w\s]", "", text).strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def contains_strict_phrase(normalized_text: str, target_phrase: str = TARGET_PHRASE) -> bool:
    """
    Strict phrase matcher: Checks if the consecutive words of target_phrase
    appear as a complete phrase in normalized_text.
    Avoids loose substring matching (e.g. 'china' matching 'neha').
    """
    if not normalized_text:
        return False

    tokens = normalized_text.split()
    target_tokens = target_phrase.lower().split()
    target_len = len(target_tokens)

    if len(tokens) < target_len:
        return False

    # Check for exact consecutive sub-sequence
    for i in range(len(tokens) - target_len + 1):
        if tokens[i : i + target_len] == target_tokens:
            return True

    return False


def run_wake_test(
    model_path: str,
    device_idx: Optional[int],
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
    use_grammar: bool = False,
    show_partials: bool = False,
) -> None:
    """
    Main live microphone listening loop.
    Buffers audio via a bounded queue, feeds it to Vosk, and detects 'Hi NEHA'.
    """
    if sd is None or vosk is None:
        print("[Error]: Required libraries (vosk or sounddevice) are missing.")
        print("  Install: .\\.venv\\Scripts\\python.exe -m pip install vosk sounddevice")
        return

    if not os.path.isdir(model_path):
        print(f"\n[Model Error]: Vosk model directory not found at: '{model_path}'")
        print("\nDownload instructions for standard small English model (~41MB):")
        print("  1. URL: https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip")
        print(f"  2. Extract folder to: '{os.path.abspath(DEFAULT_MODEL_DIR)}'")
        print("  3. Re-run this script.\n")
        sys.exit(1)

    print(f"\n[1/3] Loading Vosk model from: '{model_path}'...")
    vosk.SetLogLevel(-1)  # Suppress internal Kaldi debugging logs
    try:
        model = vosk.Model(model_path)
    except Exception as e:
        print(f"[Error loading model]: {e}")
        sys.exit(1)

    # Vocabulary check
    all_present, vocab_map = check_vocabulary(model_path, TARGET_WORDS)
    print(f"[2/3] Vocabulary Lexicon Check for Target Words:")
    for w, wid in vocab_map.items():
        status = f"PRESENT (ID: {wid})" if wid >= 0 else "MISSING (-1)"
        print(f"      - '{w}': {status}")

    if not all_present:
        print("\n[CRITICAL NOTICE]: One or more wake words are NOT in the model's lexicon!")
        print("  A restricted grammar cannot add new words to a pre-trained acoustic model.")
        print("  Recognition for the missing word will fail or be recognized as an unknown phone.")

    # Recognizer initialization
    if use_grammar:
        # Restricted grammar with unknown-speech [unk] wildcard
        grammar_list = ["hi neha", "stop listening", "bas neha", "[unk]"]
        grammar_json = json.dumps(grammar_list)
        recognizer = vosk.KaldiRecognizer(model, float(sample_rate), grammar_json)
        print(f"[3/3] Recognizer: Restricted Grammar mode ({grammar_list})")
    else:
        recognizer = vosk.KaldiRecognizer(model, float(sample_rate))
        print(f"[3/3] Recognizer: Open Vocabulary mode (Standard English)")

    # Audio device setup
    try:
        dev_info = sd.query_devices(device_idx, "input") if device_idx is not None else sd.query_devices(kind="input")
        dev_name = dev_info.get("name", f"Device #{device_idx}")
        print(f"\n[Audio Hardware]: Device #{device_idx} -> '{dev_name}'")
        print(f"                 Sample Rate: {sample_rate} Hz, Channels: 1 (Mono), Format: 16-bit PCM")
    except Exception as e:
        print(f"[Device Selection Error]: {e}")
        sys.exit(1)

    # Bounded queue for audio blocks (100 blocks = ~2.5 seconds max buffer, zero memory leak)
    audio_queue: queue.Queue = queue.Queue(maxsize=100)

    def audio_callback(indata, frames, time_info, status):
        if status:
            pass  # Overflow or underflow warning
        try:
            # Drop block if queue is saturated to protect CPU / latency
            audio_queue.put_nowait(bytes(indata))
        except queue.Full:
            pass

    print("\n" + "=" * 72)
    print("  MICROPHONE LISTENING ACTIVE - Say “Hi NEHA” to test recognition.")
    print(f"  Cooldown between triggers: {cooldown_sec:.1f}s | Press Ctrl+C to stop.")
    print("=" * 72 + "\n")

    detection_count = 0
    last_wake_time = 0.0
    last_partial_printed = ""

    try:
        with sd.RawInputStream(
            samplerate=sample_rate,
            blocksize=4000,  # ~250ms chunks
            device=device_idx,
            dtype="int16",
            channels=1,
            callback=audio_callback,
        ):
            while True:
                data = audio_queue.get()
                now = time.time()

                if recognizer.AcceptWaveform(data):
                    # Final result for an utterance
                    res_raw = recognizer.Result()
                    res_json = json.loads(res_raw)
                    text = res_json.get("text", "").strip()

                    if text:
                        norm_text = normalize_transcript(text)
                        print(f"  [Recognized Speech]: \"{text}\"")

                        # Check for strict wake phrase match
                        if contains_strict_phrase(norm_text, TARGET_PHRASE):
                            if (now - last_wake_time) >= cooldown_sec:
                                last_wake_time = now
                                detection_count += 1
                                print("\n  " + "*" * 50)
                                print(f"  >>> [WAKE DETECTED #{detection_count}] Phrase: \"{TARGET_PHRASE}\" (Timestamp: {time.strftime('%H:%M:%S')})")
                                print("  " + "*" * 50 + "\n")
                                recognizer.Reset()
                            else:
                                print(f"  (Ignored duplicate detection within {cooldown_sec:.1f}s cooldown)")

                    last_partial_printed = ""
                else:
                    # In-progress partial result
                    partial_raw = recognizer.PartialResult()
                    partial_json = json.loads(partial_raw)
                    partial_text = partial_json.get("partial", "").strip()

                    if partial_text:
                        norm_partial = normalize_transcript(partial_text)

                        if show_partials and partial_text != last_partial_printed:
                            last_partial_printed = partial_text
                            print(f"  ... [partial]: {partial_text}", end="\r", flush=True)

                        # Early detection on partial result
                        if contains_strict_phrase(norm_partial, TARGET_PHRASE):
                            if (now - last_wake_time) >= cooldown_sec:
                                last_wake_time = now
                                detection_count += 1
                                print("\n  " + "*" * 50)
                                print(f"  >>> [WAKE DETECTED #{detection_count}] Phrase: \"{TARGET_PHRASE}\" [from partial result] (Timestamp: {time.strftime('%H:%M:%S')})")
                                print("  " + "*" * 50 + "\n")
                                recognizer.Reset()
                                last_partial_printed = ""

    except KeyboardInterrupt:
        print("\n\n[NEHA Vosk Test]: Capture stopped by user (Ctrl+C).")
    except Exception as e:
        print(f"\n[Microphone Stream Error]: {type(e).__name__}: {e}")
    finally:
        print("\n" + "-" * 72)
        print(f"  Experiment Session Complete.")
        print(f"  Total 'Hi NEHA' Detections Recorded: {detection_count}")
        print("-" * 72 + "\n")


def main():
    parser = argparse.ArgumentParser(
        description="NEHA Offline Wake-Word Experiment (Vosk)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List all audio input devices and exit",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Audio input device index or name substring (default: system default / MIC_DEVICE)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_MODEL_DIR,
        help=f"Path to local Vosk model directory (default: {DEFAULT_MODEL_DIR})",
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=DEFAULT_SAMPLE_RATE,
        help=f"Audio sample rate in Hz (default: {DEFAULT_SAMPLE_RATE})",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=DEFAULT_COOLDOWN_SEC,
        help=f"Minimum seconds between wake detections (default: {DEFAULT_COOLDOWN_SEC})",
    )
    parser.add_argument(
        "--grammar",
        action="store_true",
        help="Use restricted grammar with [unk] wildcard (default: open vocabulary)",
    )
    parser.add_argument(
        "--show-partials",
        action="store_true",
        help="Display in-progress partial recognition text in console",
    )
    parser.add_argument(
        "--check-vocab",
        action="store_true",
        help="Check if wake words ('hi', 'neha') exist in model lexicon and exit",
    )

    args = parser.parse_args()

    print_banner()

    if args.list_devices:
        list_devices()
        return

    if args.check_vocab:
        print(f"\nChecking model lexicon at: '{args.model}'...")
        try:
            all_ok, vmap = check_vocabulary(args.model, TARGET_WORDS)
            print("Results:")
            for w, wid in vmap.items():
                print(f"  - '{w}': {'FOUND (ID: ' + str(wid) + ')' if wid >= 0 else 'NOT IN VOCABULARY (-1)'}")
            if all_ok:
                print("\n[Status]: All target wake words are supported by the model vocabulary.")
            else:
                print("\n[Status]: Some target words are MISSING. Model cannot recognize them natively.")
        except Exception as e:
            print(f"[Error checking vocabulary]: {e}")
        return

    # Resolve device
    resolved_dev = resolve_device(args.device)

    # Run experiment
    run_wake_test(
        model_path=args.model,
        device_idx=resolved_dev,
        sample_rate=args.sample_rate,
        cooldown_sec=args.cooldown,
        use_grammar=args.grammar,
        show_partials=args.show_partials,
    )


if __name__ == "__main__":
    main()
