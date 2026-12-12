"""
vision package
--------------
Camera-based input for NEHA (hand-gesture control). Heavy dependencies
(mediapipe, opencv) are imported lazily, so NEHA still runs without them.
"""

from .gestures import (
    GESTURE_ACTIONS,
    GESTURE_EMOJI,
    GestureController,
    GestureStabilizer,
    check_gesture_availability,
    ensure_model,
)

__all__ = [
    "GESTURE_ACTIONS",
    "GESTURE_EMOJI",
    "GestureController",
    "GestureStabilizer",
    "check_gesture_availability",
    "ensure_model",
]
