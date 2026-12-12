"""
tools/test_gestures.py
----------------------
Live webcam preview to check NEHA's hand-gesture recognition.

Run:   .venv\\Scripts\\python.exe tools\\test_gestures.py   (press Q or Esc to quit)

Shows the camera feed with the raw per-frame gesture + confidence, and prints a
line whenever a *stable* gesture fires (the same events the desktop app uses).
Nothing is recorded or uploaded.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vision.gestures import (  # noqa: E402
    GESTURE_ACTIONS, GestureStabilizer, check_gesture_availability, ensure_model, get_model_path,
)


def main() -> None:
    avail = check_gesture_availability()
    if not avail["available"]:
        print("Missing dependencies:", ", ".join(avail["missing"]))
        sys.exit(1)
    ensure_model()

    import cv2
    import mediapipe as mp
    from mediapipe.tasks.python import BaseOptions, vision

    cam = int(os.environ.get("GESTURE_CAMERA_INDEX", "0"))
    cap = cv2.VideoCapture(cam, cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY)
    if not cap.isOpened():
        print(f"Camera {cam} could not be opened. Try GESTURE_CAMERA_INDEX=1")
        sys.exit(1)

    recognizer = vision.GestureRecognizer.create_from_options(vision.GestureRecognizerOptions(
        base_options=BaseOptions(model_asset_path=str(get_model_path())),
        running_mode=vision.RunningMode.VIDEO, num_hands=1))
    stabilizer = GestureStabilizer()
    t0 = time.monotonic()
    last_fired, fired_at = "", 0.0
    print("Show: 👍 Thumb_Up  ✋ Open_Palm  👎 Thumb_Down  ✌️ Victory  ☝️ Pointing_Up   (Q to quit)")

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            frame = cv2.flip(frame, 1)
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            res = recognizer.recognize_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb),
                                                 int((time.monotonic() - t0) * 1000))
            gesture, score = None, 0.0
            if res.gestures and res.gestures[0]:
                gesture, score = res.gestures[0][0].category_name, res.gestures[0][0].score

            fired = stabilizer.update(gesture, score)
            if fired:
                last_fired, fired_at = fired, time.monotonic()
                print(f"[FIRED] {fired:12s} -> action '{GESTURE_ACTIONS[fired]}'  (score {score:.2f})")

            cv2.putText(frame, f"{gesture or '-'} {score:.2f}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
            if last_fired and time.monotonic() - fired_at < 1.0:
                cv2.putText(frame, f"FIRED: {last_fired}", (10, 65), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (80, 220, 120), 2)
            cv2.imshow("NEHA gesture test", frame)
            if cv2.waitKey(1) & 0xFF in (ord("q"), 27):
                break
    finally:
        recognizer.close()
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
