"""
vision/gestures.py
------------------
Hand-gesture control for NEHA using the webcam + MediaPipe Gesture Recognizer.

Privacy: frames are processed 100% locally on the CPU and never stored or
uploaded. The camera is opened only while gesture control is switched on and
released immediately when it is switched off.

Recognized gestures (MediaPipe canned model) and NEHA actions:
    Open_Palm   ✋  -> "stop"          stop speaking / cancel recording
    Thumb_Up    👍  -> "talk_or_send"  start listening, or send the reviewed transcript
    Thumb_Down  👎  -> "cancel"        discard the transcript / cancel
    Victory     ✌️  -> "toggle_voice"  mute / unmute spoken replies
    Pointing_Up ☝️  -> "toggle_chat"   open / close the chat drawer
(Closed_Fist and ILoveYou are detected but unmapped: fists trigger by accident too often.)

Requirements: `pip install mediapipe opencv-python` and the model file
models/gesture_recognizer.task (downloaded automatically on first use).
"""

import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

MODEL_URL: str = (
    "https://storage.googleapis.com/mediapipe-models/gesture_recognizer/"
    "gesture_recognizer/float16/latest/gesture_recognizer.task"
)
DEFAULT_MODEL_PATH: Path = Path(__file__).resolve().parent.parent / "models" / "gesture_recognizer.task"

GESTURE_ACTIONS: Dict[str, str] = {
    "Open_Palm": "stop",
    "Thumb_Up": "talk_or_send",
    "Thumb_Down": "cancel",
    "Victory": "toggle_voice",
    "Pointing_Up": "toggle_chat",
}
GESTURE_EMOJI: Dict[str, str] = {
    "Open_Palm": "✋", "Thumb_Up": "👍", "Thumb_Down": "👎", "Victory": "✌️",
    "Pointing_Up": "☝️", "Closed_Fist": "✊", "ILoveYou": "🤟",
}

GestureCallback = Callable[[str, str, float], None]          # (gesture, action, score)
StatusCallback = Callable[[str, Dict[str, Any]], None]       # (status, extra)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default


def get_model_path() -> Path:
    env = os.environ.get("GESTURE_MODEL_PATH", "").strip()
    return Path(env) if env else DEFAULT_MODEL_PATH


def check_gesture_availability() -> Dict[str, Any]:
    """Reports whether the gesture dependencies and model are ready."""
    missing = []
    try:
        import cv2  # noqa: F401
    except ImportError:
        missing.append("opencv-python (pip install opencv-python)")
    try:
        import mediapipe  # noqa: F401
    except ImportError:
        missing.append("mediapipe (pip install mediapipe)")
    model = get_model_path()
    return {
        "available": not missing,
        "missing": missing,
        "model_present": model.exists(),
        "model_path": str(model),
    }


def ensure_model(path: Optional[Path] = None) -> Path:
    """Downloads the official MediaPipe gesture model (~8 MB) if it is not present."""
    target = path or get_model_path()
    if target.exists() and target.stat().st_size > 0:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".download")
    urllib.request.urlretrieve(MODEL_URL, tmp)
    os.replace(tmp, target)
    return target


class GestureStabilizer:
    """
    Turns a noisy per-frame gesture stream into clean, single-fire events.

    A gesture fires when it is seen with score >= min_score for `hold_frames`
    consecutive frames. It fires only once per "pose": the hand must change
    gesture (or leave the frame) before the same gesture can fire again, and a
    global cooldown separates any two events.
    """

    def __init__(self, hold_frames: int = 5, min_score: float = 0.6, cooldown: float = 1.2,
                 active_gestures: Optional[set] = None) -> None:
        self.hold_frames = max(1, hold_frames)
        self.min_score = min_score
        self.cooldown = cooldown
        self.active = set(active_gestures) if active_gestures is not None else set(GESTURE_ACTIONS)
        self._candidate: Optional[str] = None
        self._streak = 0
        self._latched: Optional[str] = None
        self._last_fire = -1e9

    def reset(self) -> None:
        self._candidate, self._streak, self._latched = None, 0, None

    def update(self, gesture: Optional[str], score: float, now: Optional[float] = None) -> Optional[str]:
        now = time.monotonic() if now is None else now
        label = gesture if (gesture in self.active and score >= self.min_score) else None

        if label != self._latched:
            self._latched = None  # pose changed: re-arm
        if label is None:
            self._candidate, self._streak = None, 0
            return None

        if label == self._candidate:
            self._streak += 1
        else:
            self._candidate, self._streak = label, 1

        if (self._streak >= self.hold_frames and self._latched is None
                and now - self._last_fire >= self.cooldown):
            self._latched = label
            self._last_fire = now
            return label
        return None


class GestureController:
    """Owns the webcam + recognizer on a background thread and emits stable gesture events."""

    def __init__(self, on_gesture: GestureCallback, on_status: Optional[StatusCallback] = None,
                 camera_index: Optional[int] = None) -> None:
        self._on_gesture = on_gesture
        self._on_status = on_status
        self._camera_index = camera_index if camera_index is not None else int(_env_float("GESTURE_CAMERA_INDEX", 0))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.stabilizer = GestureStabilizer(
            hold_frames=int(_env_float("GESTURE_HOLD_FRAMES", 5)),
            min_score=_env_float("GESTURE_MIN_SCORE", 0.6),
            cooldown=_env_float("GESTURE_COOLDOWN", 1.2),
        )

    def is_active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _status(self, status: str, **extra: Any) -> None:
        if self._on_status is not None:
            try:
                self._on_status(status, extra)
            except Exception:
                pass

    def start(self) -> Tuple[bool, str]:
        with self._lock:
            if self.is_active():
                return True, "Gesture control already running."
            avail = check_gesture_availability()
            if not avail["available"]:
                return False, "Missing: " + ", ".join(avail["missing"])
            try:
                ensure_model()
            except Exception as e:
                return False, f"Gesture model download failed ({type(e).__name__}). Check internet or place it at {get_model_path()}."
            self._stop.clear()
            self.stabilizer.reset()
            self._thread = threading.Thread(target=self._run, name="neha-gestures", daemon=True)
            self._thread.start()
            return True, "Gesture control starting."

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._thread = None

    def _run(self) -> None:
        import cv2
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision

        backend = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY
        cap = cv2.VideoCapture(self._camera_index, backend)
        if not cap.isOpened():
            self._status("error", message=f"Camera {self._camera_index} could not be opened (in use or no permission).")
            return
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

        recognizer = None
        try:
            options = vision.GestureRecognizerOptions(
                base_options=BaseOptions(model_asset_path=str(get_model_path())),
                running_mode=vision.RunningMode.VIDEO,
                num_hands=1,
                min_hand_detection_confidence=0.6,
                min_tracking_confidence=0.5,
            )
            recognizer = vision.GestureRecognizer.create_from_options(options)
            self._status("active", message="Camera on. Show a gesture ✋👍👎✌️☝️")

            frame_interval = 1.0 / 15.0  # ~15 fps keeps CPU usage low
            t0 = time.monotonic()
            last_ts = -1
            while not self._stop.is_set():
                started = time.monotonic()
                ok, frame = cap.read()
                if not ok:
                    self._status("error", message="Camera stopped delivering frames.")
                    break
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                ts = int((time.monotonic() - t0) * 1000)
                if ts <= last_ts:
                    ts = last_ts + 1
                last_ts = ts
                result = recognizer.recognize_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), ts)

                gesture, score = None, 0.0
                if result.gestures and result.gestures[0]:
                    top = result.gestures[0][0]
                    gesture, score = top.category_name, float(top.score)

                fired = self.stabilizer.update(gesture, score)
                if fired:
                    try:
                        self._on_gesture(fired, GESTURE_ACTIONS.get(fired, ""), score)
                    except Exception:
                        pass

                elapsed = time.monotonic() - started
                if elapsed < frame_interval:
                    self._stop.wait(frame_interval - elapsed)
        except Exception as e:
            self._status("error", message=f"Gesture engine error: {type(e).__name__}: {e}")
        finally:
            if recognizer is not None:
                try:
                    recognizer.close()
                except Exception:
                    pass
            cap.release()
            self._status("stopped", message="Camera off.")
