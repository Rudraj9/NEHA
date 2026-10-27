"""
voice/handsfree.py
------------------
Hands-free voice coordinator and state machine for NEHA Assistant.

State Machine:
  HANDS_FREE_OFF -> WAITING_FOR_WAKE -> ACKNOWLEDGING -> LISTENING ->
  RECORDING -> TRANSCRIBING -> GENERATING -> SPEAKING -> FOLLOW_UP ->
  (back to LISTENING or WAITING_FOR_WAKE)

Coordinated Audio Stream:
- Single audio owner: Mic is opened only when listening/waiting, and strictly
  PAUSED/MUTED during acknowledgment, transcription, generation, and speech playback.
- Prevents self-triggering or echo from assistant's own voice.
- Preserves pre-roll audio so initial words are never clipped.
- Spoken stop commands: Standalone "Bas NEHA" or "Stop listening" cleanly returns
  to wake-word waiting without calling the LLM.
- Enforces single active conversation turn with thread-safe cancellation.
"""

import enum
import logging
import os
import queue
import re
import threading
import time
from typing import Optional, Callable, Dict, Any, Tuple

try:
    import numpy as np
except ImportError:
    np = None

try:
    import sounddevice as sd
except ImportError:
    sd = None

from . import recorder
from . import stt
from . import tts
from . import ack
from . import vad
from . import wake

logger = logging.getLogger("neha_handsfree")

# Standalone spoken stop phrases (normalized: lowercased, stripped punctuation)
STOP_COMMAND_PHRASES = {
    "bas neha",
    "stop listening",
    "बस नेहा",
    "बस neha",
    "स्टॉप लिसनिंग",
}


def is_stop_command(transcript: str) -> bool:
    """
    Checks if transcript is a standalone spoken stop phrase.
    Normalizes case, whitespace, and strips punctuation.
    Strict match: questions like 'What does stop listening mean?' return False.
    """
    if not transcript:
        return False
    # Strip common punctuation: .,!?:;"'~-_/()[]{}
    normalized = re.sub(r"[^\w\s\u0900-\u097F]", "", transcript).strip().lower()
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized in STOP_COMMAND_PHRASES


def _log_diag(stage: str, message: str) -> None:
    """Prints a timestamped, sanitized diagnostic message to console."""
    now_str = time.strftime("%H:%M:%S")
    print(f"[{now_str}] [{stage}] {message}")


def _get_device_desc(resolved_dev: Any) -> str:
    """Returns human-readable device name and index for diagnostics."""
    if sd is None:
        return f"Device {resolved_dev}"
    try:
        if resolved_dev is None:
            default_in = sd.default.device[0] if hasattr(sd, "default") and sd.default.device else None
            if default_in is not None:
                info = sd.query_devices(default_in)
                return f"'{info.get('name', 'Default')}' [index={default_in}]"
            return "System Default"
        if isinstance(resolved_dev, int):
            info = sd.query_devices(resolved_dev)
            return f"'{info.get('name', f'Device {resolved_dev}')}' [index={resolved_dev}]"
        return f"'{resolved_dev}'"
    except Exception:
        return str(resolved_dev or "Unknown")


class HandsFreeState(str, enum.Enum):
    HANDS_FREE_OFF = "hands_free_off"      # UI: "Mic off."
    SETUP_REQUIRED = "setup_required"      # UI: "Setup required"
    WAITING_FOR_WAKE = "waiting_for_wake"  # UI: "Say Hi NEHA."
    ACKNOWLEDGING = "acknowledging"        # UI: "Haan Rocky, bolo."
    LISTENING = "listening"                # UI: "Listening…" (waiting for question)
    RECORDING = "recording"                # UI: "Listening…" (speech in progress)
    TRANSCRIBING = "transcribing"          # UI: "Transcribing…"
    GENERATING = "generating"              # UI: "Thinking…"
    SPEAKING = "speaking"                  # UI: "Speaking…"
    FOLLOW_UP = "follow_up"                # UI: "Ready for your next question."
    ERROR = "error"                        # UI: "Notice / Error"


class HandsFreeCoordinator:
    """
    Manages background hands-free listening, wake-word detection,
    automatic voice activity detection, and conversation handoff.
    """

    def __init__(
        self,
        on_state_change: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_user_transcript: Optional[Callable[[str], None]] = None,
        on_assistant_turn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._state = HandsFreeState.HANDS_FREE_OFF
        self._lock = threading.RLock()
        self._worker_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._external_pause_event = threading.Event()
        self._turn_generation: int = 0
        self._wake_debounce_time: float = 0.0

        # Event callbacks
        self._on_state_change = on_state_change
        self._on_user_transcript = on_user_transcript
        self._on_assistant_turn = on_assistant_turn

        # Audio stream control
        self._current_stream = None
        self._detector: Optional[wake.PorcupineWakeDetector] = None

    @property
    def state(self) -> HandsFreeState:
        with self._lock:
            return self._state

    def is_active(self) -> bool:
        with self._lock:
            return self._state not in (HandsFreeState.HANDS_FREE_OFF, HandsFreeState.SETUP_REQUIRED)

    def _set_state(self, new_state: HandsFreeState, extra: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self._state = new_state
            logger.info("HandsFree state: %s", new_state.value)

        if self._on_state_change:
            payload = {"state": new_state.value}
            if extra:
                payload.update(extra)
            try:
                self._on_state_change(new_state.value, payload)
            except Exception as e:
                logger.error("Error in on_state_change callback: %s", e)

    def start(self) -> Tuple[bool, str]:
        """
        Enables hands-free mode.
        Validates wake-word configuration and starts background coordinator.
        """
        with self._lock:
            if self._state not in (HandsFreeState.HANDS_FREE_OFF, HandsFreeState.SETUP_REQUIRED):
                return True, "Hands-free already running."

            # Verify wake-word readiness
            availability = wake.check_wake_word_availability()
            if not availability["available"]:
                checklist_msg = "\n".join(availability.get("checklist", []))
                self._set_state(HandsFreeState.SETUP_REQUIRED, {
                    "message": "Setup required",
                    "missing": availability.get("missing", []),
                    "checklist": availability.get("checklist", []),
                })
                return False, f"Wake word unavailable: {'; '.join(availability.get('missing', []))}\n{checklist_msg}"

            self._stop_event.clear()
            self._external_pause_event.clear()
            self._turn_generation += 1
            self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                "message": "Waiting for Hi NEHA",
                "mic_active": True,
            })
            self._worker_thread = threading.Thread(
                target=self._run_coordinator_loop,
                name="NehaHandsFreeWorker",
                daemon=True,
            )
            self._worker_thread.start()
            return True, "Hands-free enabled."

    def stop(self) -> None:
        """
        Disables hands-free mode immediately and releases all audio resources.
        """
        with self._lock:
            self._stop_event.set()
            self._external_pause_event.clear()
            self._turn_generation += 1

            if self._current_stream is not None:
                try:
                    self._current_stream.stop()
                    self._current_stream.close()
                except Exception:
                    pass
                self._current_stream = None

            if self._detector is not None:
                try:
                    self._detector.close()
                except Exception:
                    pass
                self._detector = None

            self._set_state(HandsFreeState.HANDS_FREE_OFF, {"message": "Mic off."})

    def pause_for_external_turn(self) -> None:
        """Pauses hands-free capture during a manual typed interaction to prevent overlapping turns."""
        with self._lock:
            if not self.is_active():
                return
            self._turn_generation += 1
            self._external_pause_event.set()
            if self._current_stream is not None:
                try:
                    self._current_stream.stop()
                    self._current_stream.close()
                except Exception:
                    pass
                self._current_stream = None

    def resume_after_external_turn(self) -> None:
        """Resumes hands-free waiting after external interaction completes."""
        with self._lock:
            if self.is_active():
                self._external_pause_event.clear()
                self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                    "message": "Waiting for Hi NEHA",
                    "mic_active": True,
                })

    def interrupt_speech(self) -> None:
        """Stops assistant speech and safely transitions to waiting state."""
        with self._lock:
            tts.stop_speech()
            if self._state in (HandsFreeState.SPEAKING, HandsFreeState.GENERATING):
                self._turn_generation += 1
                if self.is_active():
                    self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                        "message": "Waiting for Hi NEHA",
                        "notice": "Speech interrupted.",
                        "mic_active": True,
                    })

    def reset_conversation(self) -> None:
        """Invalidates pending turn and returns to wake-word waiting."""
        with self._lock:
            self._turn_generation += 1
            tts.stop_speech()
            if self.is_active():
                self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                    "message": "Waiting for Hi NEHA",
                    "notice": "Conversation reset.",
                    "mic_active": True,
                })

    # --------------------------------------------------------------------------
    # Main Coordinator Execution Loop
    # --------------------------------------------------------------------------

    def _run_coordinator_loop(self) -> None:
        """Continuous supervisor loop running on the worker thread."""
        logger.info("HandsFree worker thread started.")
        gen = self._turn_generation

        while not self._stop_event.is_set():
            try:
                # If externally paused (e.g. typed turn in flight), wait
                if self._external_pause_event.is_set():
                    time.sleep(0.1)
                    continue

                # 1. State: WAITING_FOR_WAKE ("Waiting for Hi NEHA")
                self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                    "message": "Waiting for Hi NEHA",
                    "mic_active": True,
                })

                wake_detected = self._listen_for_wake_word(gen)
                if not wake_detected or self._stop_event.is_set() or gen != self._turn_generation:
                    continue

                # Debounce check (1.2s)
                now = time.time()
                if now - self._wake_debounce_time < 1.2:
                    time.sleep(0.2)
                    continue
                self._wake_debounce_time = now

                # 2. Wake detected -> Enter multi-turn conversational session
                self._run_conversation_session(gen)

            except Exception as e:
                logger.exception("Unexpected error in HandsFree loop: %s", e)
                if not self._stop_event.is_set():
                    self._set_state(HandsFreeState.ERROR, {"error": str(e)})
                    time.sleep(2.0)

        logger.info("HandsFree worker thread exited.")

    def _listen_for_wake_word(self, gen: int) -> bool:
        """
        Opens microphone stream and processes audio with local Vosk wake-word spotter.
        Uses a bounded queue so recognition work stays on the worker thread,
        not in the real-time audio callback.
        Returns True when 'Hi NEHA' is recognized.
        """
        try:
            detector = wake.VoskWakeDetector()
            self._detector = detector
        except Exception as e:
            logger.error("Failed to create VoskWakeDetector: %s", e)
            self._set_state(HandsFreeState.ERROR, {"error": f"Wake engine init error: {e}"})
            time.sleep(2.0)
            return False

        frame_len = detector.frame_length
        sample_rate = detector.sample_rate
        device_spec = recorder.get_configured_mic_device()
        resolved_dev = recorder.resolve_device(device_spec)
        dev_desc = _get_device_desc(resolved_dev)

        _log_diag("HandsFree Wake", f"Opening wake-listening stream on {dev_desc} (16000 Hz, mono int16, blocksize={frame_len})...")

        # Bounded audio queue (max 100 frames ~ 12 seconds buffer)
        audio_queue: queue.Queue = queue.Queue(maxsize=100)

        def _audio_callback(indata, frames, time_info, status):
            if status:
                logger.debug("SoundDevice status: %s", status)
            if self._stop_event.is_set() or gen != self._turn_generation or self._external_pause_event.is_set():
                return

            pcm = indata[:, 0].copy()
            try:
                audio_queue.put_nowait(pcm)
            except queue.Full:
                pass  # Bounded queue drops overflow frames safely

        try:
            if sd is not None:
                with sd.InputStream(
                    samplerate=sample_rate,
                    blocksize=frame_len,
                    device=resolved_dev,
                    channels=1,
                    dtype="int16",
                    callback=_audio_callback,
                ) as stream:
                    self._current_stream = stream
                    while (
                        not self._stop_event.is_set()
                        and gen == self._turn_generation
                        and not self._external_pause_event.is_set()
                    ):
                        try:
                            chunk = audio_queue.get(timeout=0.05)
                        except queue.Empty:
                            continue

                        if detector.process(chunk):
                            _log_diag("HandsFree Wake", f"Wake phrase 'Hi NEHA' recognized! Closing wake stream and triggering turn...")
                            # Reset recognizer state and clear queue
                            detector.reset()
                            while not audio_queue.empty():
                                try:
                                    audio_queue.get_nowait()
                                except queue.Empty:
                                    break
                            return True
            else:
                # Fallback for environments without sounddevice
                time.sleep(0.5)
        except Exception as e:
            logger.error("Microphone stream error in wake-word detection: %s", e)
            self._set_state(HandsFreeState.ERROR, {"error": f"Microphone error: {e}"})
            time.sleep(2.0)
            return False
        finally:
            self._current_stream = None
            if self._detector:
                try:
                    self._detector.reset()
                    self._detector.close()
                except Exception:
                    pass
                self._detector = None
            while not audio_queue.empty():
                try:
                    audio_queue.get_nowait()
                except queue.Empty:
                    break

        return False

    def _run_conversation_session(self, gen: int) -> None:
        """
        Executes a continuous hands-free multi-turn conversational session:
        Acknowledgment -> Listen -> Transcribe -> Spoken Stop check -> Groq -> Speak -> Follow-up.
        Iterative loop prevents stack overflow and maintains single microphone ownership.
        """
        # Step A: Spoken Acknowledgment ("Haan Rocky, bolo." or local chime)
        self._set_state(HandsFreeState.ACKNOWLEDGING, {
            "message": "Haan Rocky, bolo.",
            "mic_active": False,
        })
        _log_diag("HandsFree Ack", "Playing local wake acknowledgment...")
        t0_ack = time.time()
        try:
            ack.play_acknowledgment()
        except Exception as e:
            logger.warning("Acknowledgment playback error: %s", e)

        ack_dur = time.time() - t0_ack
        _log_diag("HandsFree Ack", f"Acknowledgment playback complete in {ack_dur:.2f}s. Settling delay 0.30s...")
        time.sleep(0.3)

        if self._stop_event.is_set() or gen != self._turn_generation or self._external_pause_event.is_set():
            return

        is_follow_up = False
        consecutive_errors = 0

        # Multi-turn conversation loop: keeps listening for follow-up questions
        while (
            not self._stop_event.is_set()
            and gen == self._turn_generation
            and not self._external_pause_event.is_set()
        ):
            # Step B: Voice Activity Detection (VAD) Speech Capture
            # Mic is opened ONLY for question capture
            state_to_set = HandsFreeState.FOLLOW_UP if is_follow_up else HandsFreeState.LISTENING
            status_msg = "Ready for your next question." if is_follow_up else "Listening…"

            self._set_state(state_to_set, {
                "message": status_msg,
                "mic_active": True,
            })

            speech_wav = self._capture_speech_with_vad(gen, is_follow_up=is_follow_up)
            if self._stop_event.is_set() or gen != self._turn_generation or self._external_pause_event.is_set():
                break

            # If silence timeout or noise was rejected
            if not speech_wav:
                reason_desc = "Follow-up listening window expired (no speech detected)" if is_follow_up else "Initial speech timeout (no speech detected)"
                _log_diag("HandsFree Notice", f"{reason_desc}. Returning to wake-word waiting.")
                self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                    "notice": "No speech detected (timeout). Say “Hi NEHA” to activate.",
                    "message": "Waiting for Hi NEHA",
                    "mic_active": True,
                })
                break

            # Step C: Transcribing Speech (Whisper via Groq)
            # Microphone stream is CLOSED
            self._set_state(HandsFreeState.TRANSCRIBING, {
                "message": "Transcribing…",
                "mic_active": False,
            })

            stt_model = stt.get_stt_model()
            stt_lang = stt.get_stt_language() or "auto"
            _log_diag("HandsFree STT", f"Submitting audio to Groq Whisper (model='{stt_model}', language='{stt_lang}', bytes={len(speech_wav)})...")

            t0_stt = time.time()
            try:
                success, transcript = stt.transcribe_audio(speech_wav)
            except Exception as e:
                success = False
                transcript = f"Transcription error: {e}"
            stt_dur = time.time() - t0_stt
            _log_diag("HandsFree STT", f"Transcription returned in {stt_dur:.2f}s (success={success}).")

            if self._stop_event.is_set() or gen != self._turn_generation or self._external_pause_event.is_set():
                break

            if not success or not transcript.strip():
                if not success:
                    _log_diag("HandsFree STT Error", f"STT failed: {transcript}")
                else:
                    _log_diag("HandsFree Notice", "Whisper returned empty transcript (audio may have been ambient noise).")
                consecutive_errors += 1
                self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                    "notice": "Could not understand audio (empty transcript). Say “Hi NEHA” to try again." if success else f"STT error: {transcript}",
                    "message": "Waiting for Hi NEHA",
                    "mic_active": True,
                })
                if consecutive_errors >= 3:
                    self._set_state(HandsFreeState.ERROR, {
                        "error": "Consecutive transcription errors. Hands-free paused.",
                        "mic_active": False,
                    })
                    return
                # Return to wake-word waiting without crashing
                break

            consecutive_errors = 0
            clean_transcript = transcript.strip()
            debug_mode = os.environ.get("HANDS_FREE_DEBUG", "0").lower() in ("1", "true")
            if debug_mode:
                _log_diag("HandsFree STT", f"Recognized transcript: \"{clean_transcript}\"")
            else:
                _log_diag("HandsFree STT", f"Recognized transcript ({len(clean_transcript)} chars, {len(clean_transcript.split())} words). [Set HANDS_FREE_DEBUG=1 to print text]")

            # Step D: Spoken Stop Command Check ("Bas NEHA", "Stop listening")
            if is_stop_command(clean_transcript):
                _log_diag("HandsFree Stop", f"Spoken stop phrase recognized: '{clean_transcript}'. Returning to wake waiting without LLM inference.")
                self._set_state(HandsFreeState.WAITING_FOR_WAKE, {
                    "notice": f"Conversation stopped: “{clean_transcript}”. Say “Hi NEHA” to reactivate.",
                    "message": "Waiting for Hi NEHA",
                    "mic_active": True,
                })
                break

            # Notify UI of user transcript
            if self._on_user_transcript:
                self._on_user_transcript(clean_transcript)

            # Step E: Generating LLM Response
            self._set_state(HandsFreeState.GENERATING, {
                "message": "Thinking…",
                "mic_active": False,
            })

            # Delegate turn execution (Groq chat & TTS playback) to bridge controller
            if self._on_assistant_turn:
                self._on_assistant_turn(clean_transcript)

            if self._stop_event.is_set() or gen != self._turn_generation or self._external_pause_event.is_set():
                break

            # Half-duplex acoustic settling delay after TTS finishes
            time.sleep(0.3)

            # Step F: Mark next turn as follow-up
            is_follow_up = True

    def _capture_speech_with_vad(self, gen: int, is_follow_up: bool = False) -> Optional[bytes]:
        """
        Streams microphone input through the VoiceActivityDetector until endpointing
        or timeout is reached.
        """
        sample_rate = 16000
        frame_ms = 30
        frame_len = int((sample_rate * frame_ms) / 1000)  # 480 samples

        start_timeout = (
            vad.get_vad_setting("follow_up_timeout", vad.DEFAULT_FOLLOW_UP_TIMEOUT)
            if is_follow_up
            else vad.get_vad_setting("speech_start_timeout", vad.DEFAULT_SPEECH_START_TIMEOUT)
        )
        silence_dur = vad.get_vad_setting("silence_duration", vad.DEFAULT_SILENCE_DURATION)
        min_speech_dur = vad.get_vad_setting("min_speech_duration", vad.DEFAULT_MIN_SPEECH_DURATION)
        max_duration = vad.get_vad_setting("max_utterance_duration", vad.DEFAULT_MAX_UTTERANCE_DURATION)

        detector = vad.VoiceActivityDetector(
            sample_rate=sample_rate,
            frame_ms=frame_ms,
            speech_start_timeout=start_timeout,
            silence_duration=silence_dur,
            min_speech_duration=min_speech_dur,
            max_utterance_duration=max_duration,
        )

        device_spec = recorder.get_configured_mic_device()
        resolved_dev = recorder.resolve_device(device_spec)
        dev_desc = _get_device_desc(resolved_dev)

        _log_diag("HandsFree VAD", f"Opening question capture stream on {dev_desc} (16000 Hz, mono int16, frame_ms=30ms, frame_len={frame_len})...")
        _log_diag("HandsFree VAD", f"Listening for speech onset (timeout={start_timeout:.1f}s, silence_hangover={silence_dur:.1f}s, base_thresh={detector.energy_threshold:.1f} RMS)...")

        is_done = [False]
        speech_started_ui = [False]

        def _vad_callback(indata, frames, time_info, status):
            if self._stop_event.is_set() or gen != self._turn_generation or self._external_pause_event.is_set():
                return

            pcm_frame = indata[:, 0].copy()
            continue_recording = detector.process_frame(pcm_frame)

            if detector.speech_started and not speech_started_ui[0]:
                speech_started_ui[0] = True
                _log_diag("HandsFree VAD", f"Speech onset detected! (Frame energy: {detector.peak_energy:.1f} RMS >= threshold: {detector.dynamic_threshold:.1f} RMS, pre-roll={detector.pre_roll_frames_count} frames). Capturing question...")
                self._set_state(HandsFreeState.RECORDING, {
                    "message": "Listening…",
                    "mic_active": True,
                })

            if not continue_recording:
                is_done[0] = True

        try:
            if sd is not None:
                with sd.InputStream(
                    samplerate=sample_rate,
                    blocksize=frame_len,
                    device=resolved_dev,
                    channels=1,
                    dtype="int16",
                    callback=_vad_callback,
                ) as stream:
                    self._current_stream = stream
                    while (
                        not is_done[0]
                        and not self._stop_event.is_set()
                        and gen == self._turn_generation
                        and not self._external_pause_event.is_set()
                    ):
                        time.sleep(0.03)
        except Exception as e:
            logger.error("VAD microphone stream failure: %s", e)
            _log_diag("HandsFree VAD Error", f"Stream open failed: {e}")
            return None
        finally:
            self._current_stream = None

        _log_diag("HandsFree VAD", f"Capture stream closed. Reason='{detector.completion_reason}', duration={detector.total_duration:.2f}s, total_frames={detector.total_frames}, speech_frames={detector.speech_frames}, peak_energy={detector.peak_energy:.1f} RMS, peak_amp={detector.max_amplitude} (int16).")

        captured = detector.get_captured_audio()
        if captured is None or len(captured) == 0:
            _log_diag("HandsFree VAD", f"No speech audio extracted (reason='{detector.completion_reason}').")
            return None

        # Encode to standard 16-bit PCM WAV in memory
        wav_bytes = recorder.audio_to_wav_bytes(captured, sample_rate=sample_rate)
        _log_diag("HandsFree Audio", f"Encoded 16-bit PCM WAV: {len(wav_bytes)} bytes ({len(captured)} samples, {len(captured)/sample_rate:.2f}s). Stream released.")
        return wav_bytes
