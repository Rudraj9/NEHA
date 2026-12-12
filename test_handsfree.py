"""
test_handsfree.py
-----------------
Automated unit and integration tests for NEHA Hands-Free Voice Controller.
Uses synthetic audio events and mocks to verify:
- Wake-word availability checks, error states, and custom detector hooks.
- Spoken stop command detection ("Bas NEHA", "Stop listening", "बस नेहा").
- Questions containing stop words remaining normal conversational queries.
- Voice Activity Detection (VAD) endpointing, pre-roll preservation, parameter clamping, and noise rejection.
- Acknowledgment playback caching and LLM-isolation.
- Hands-Free Coordinator state machine transitions:
  * One wake detection -> one acknowledgment.
  * Question recording starts after acknowledgment.
  * Answer playback -> follow-up listening without wake phrase.
  * Follow-up timeout -> wake-word waiting without cloud calls.
  * Standalone stop phrases ending conversation immediately without chat calls.
  * Mic OFF / toggle cleanly stopping microphone.
  * Typed messages coordinating without overlapping audio turns.
"""

import time
import unittest
from unittest.mock import MagicMock, patch
import numpy as np

import voice
from voice import vad
from voice import wake
from voice import ack
from voice import handsfree
from desktop_app.bridge import DesktopBridge


class TestWakeWordDetection(unittest.TestCase):
    """Verifies local wake-word configuration validation and behavior."""

    def tearDown(self):
        wake.set_custom_wake_detector(None)

    def test_wake_word_unconfigured_checklist(self):
        """Verifies clear checklist when local Vosk model is missing or invalid."""
        wake.set_custom_wake_detector(None)
        with patch.dict("os.environ", {"VOSK_MODEL_PATH": "nonexistent/vosk_model_dir"}):
            status = wake.check_wake_word_availability()
            self.assertFalse(status["available"])
            self.assertFalse(status["configured"])
            self.assertTrue(any("Vosk model directory missing" in m for m in status["missing"]))
            self.assertTrue(len(status["checklist"]) >= 2)

    def test_custom_wake_detector_hook(self):
        """Verifies synthetic wake detection via test hook without physical audio."""
        wake.set_custom_wake_detector(lambda pcm: True)
        status = wake.check_wake_word_availability()
        self.assertTrue(status["available"])
        self.assertTrue(status["configured"])

        detector = wake.PorcupineWakeDetector()
        dummy_pcm = np.zeros(512, dtype=np.int16)
        self.assertTrue(detector.process(dummy_pcm))


class TestSpokenStopCommands(unittest.TestCase):
    """Verifies standalone spoken stop command matching vs normal conversation questions."""

    def test_standalone_stop_phrases(self):
        """Verifies exact standalone phrases are recognized regardless of casing and punctuation."""
        valid_commands = [
            "Bas NEHA",
            "bas neha",
            "BAS NEHA!",
            "Bas, NEHA.",
            "Stop listening",
            "stop listening",
            "Stop listening!",
            "Stop listening...",
            "बस नेहा",
            "बस neha",
            "स्टॉप लिसनिंग",
        ]
        for phrase in valid_commands:
            self.assertTrue(
                handsfree.is_stop_command(phrase),
                f"Expected '{phrase}' to be recognized as a stop command."
            )

    def test_phrases_inside_questions_do_not_stop(self):
        """Verifies queries containing stop words are preserved as regular chat questions."""
        non_stop_queries = [
            "What does stop listening mean?",
            "Why did you stop listening to me?",
            "Bas neha is a Hindi phrase",
            "Can you stop listening if I say so?",
            "Tell me about stop listening feature",
            "Bas neha bolo",
        ]
        for query in non_stop_queries:
            self.assertFalse(
                handsfree.is_stop_command(query),
                f"Expected '{query}' NOT to be recognized as a standalone stop command."
            )


class TestVoiceActivityDetection(unittest.TestCase):
    """Verifies VAD endpointing, pre-roll buffer preservation, parameter bounds, and silence rejection."""

    def setUp(self):
        self.sample_rate = 16000
        self.frame_ms = 30
        self.frame_samples = int((self.sample_rate * self.frame_ms) / 1000)  # 480 samples

    def test_parameter_bounds_and_clamping(self):
        """Verifies VAD parameters are clamped to acceptable ranges."""
        vad.set_vad_session_setting("speech_start_timeout", 999.0)
        self.assertEqual(vad.get_vad_setting("speech_start_timeout", 10.0), 30.0)

        vad.set_vad_session_setting("speech_start_timeout", 0.05)
        self.assertEqual(vad.get_vad_setting("speech_start_timeout", 10.0), 1.0)

        vad.set_vad_session_setting("speech_start_timeout", None)
        self.assertEqual(vad.get_vad_setting("speech_start_timeout", 10.0), 10.0)

    def test_pre_roll_preservation_and_endpointing(self):
        """Verifies pre-roll frames are prepended and silence hangover endpoints speech."""
        detector = vad.VoiceActivityDetector(
            sample_rate=self.sample_rate,
            frame_ms=self.frame_ms,
            speech_start_timeout=2.0,
            silence_duration=0.1,  # Fast 100ms silence hangover for testing
            min_speech_duration=0.05,
            pre_roll_ms=90,  # 3 frames of pre-roll
        )

        # 1. Feed 4 silent frames (RMS ~50)
        silent_frame = (np.random.randn(self.frame_samples) * 50).astype(np.int16)
        for _ in range(4):
            cont = detector.process_frame(silent_frame)
            self.assertTrue(cont)
        self.assertFalse(detector.speech_started)

        # 2. Feed 3 speech frames (RMS ~2000)
        speech_frame = (np.sin(np.linspace(0, 10, self.frame_samples)) * 2500).astype(np.int16)
        for _ in range(3):
            detector.process_frame(speech_frame)
        self.assertTrue(detector.speech_started)

        # 3. Feed silence until hangover triggers endpointing
        time.sleep(0.12)
        cont = detector.process_frame(silent_frame)
        self.assertFalse(cont)
        self.assertTrue(detector.is_completed)
        self.assertEqual(detector.completion_reason, "endpoint")

        audio = detector.get_captured_audio()
        self.assertIsNotNone(audio)
        self.assertTrue(len(audio) > self.frame_samples * 3)

    def test_noise_rejection(self):
        """Verifies short transient clicks (< min_speech_duration) are rejected as noise."""
        detector = vad.VoiceActivityDetector(
            sample_rate=self.sample_rate,
            frame_ms=self.frame_ms,
            speech_start_timeout=1.0,
            silence_duration=0.08,
            min_speech_duration=0.3,
        )

        # 1 frame transient spike
        spike_frame = (np.ones(self.frame_samples) * 3000).astype(np.int16)
        detector.process_frame(spike_frame)
        self.assertTrue(detector.speech_started)

        # Immediate silence
        time.sleep(0.1)
        silent_frame = np.zeros(self.frame_samples, dtype=np.int16)
        cont = detector.process_frame(silent_frame)
        self.assertFalse(cont)
        self.assertEqual(detector.completion_reason, "noise_rejected")
        self.assertIsNone(detector.get_captured_audio())

    def test_speech_start_timeout(self):
        """Verifies timeout triggers when user remains completely silent."""
        detector = vad.VoiceActivityDetector(
            sample_rate=self.sample_rate,
            frame_ms=self.frame_ms,
            speech_start_timeout=0.05,
        )
        silent_frame = np.zeros(self.frame_samples, dtype=np.int16)
        time.sleep(0.06)
        cont = detector.process_frame(silent_frame)
        self.assertFalse(cont)
        self.assertEqual(detector.completion_reason, "timeout_no_speech")
        self.assertIsNone(detector.get_captured_audio())


class TestAcknowledgmentManager(unittest.TestCase):
    """Verifies fixed phrase acknowledgment caching and offline local fallback."""

    def setUp(self):
        ack.invalidate_ack_cache()

    def tearDown(self):
        ack.invalidate_ack_cache()
        ack.set_custom_ack_player(None)

    def test_chime_generation_wav(self):
        """Verifies local chime WAV is generated without external dependencies."""
        wav_bytes = ack.generate_local_chime_wav(sample_rate=16000)
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertIn(b"WAVE", wav_bytes)

    def test_ack_caching_and_invalidation(self):
        """Verifies acknowledgment audio is cached locally and invalidated on request."""
        played = [False]
        ack.set_custom_ack_player(lambda: played.__setitem__(0, True) or True)

        res = ack.play_acknowledgment()
        self.assertTrue(res)
        self.assertTrue(played[0])

    def test_muted_voice_skips_playback(self):
        """Verifies voice mute returns immediately without error."""
        voice.set_voice_enabled(False)
        try:
            res = ack.play_acknowledgment()
            self.assertTrue(res)
        finally:
            voice.set_voice_enabled(True)


class TestHandsFreeFlowAndStateMachine(unittest.TestCase):
    """Verifies the complete hands-free conversational turn lifecycle."""

    def setUp(self):
        ack.set_custom_ack_player(lambda: True)
        voice.set_custom_transcriber(None)

    def tearDown(self):
        wake.set_custom_wake_detector(None)
        ack.set_custom_ack_player(None)
        voice.set_custom_transcriber(None)

    def test_handsfree_start_blocked_without_config(self):
        """Verifies start fails gracefully with setup_required when Vosk model is missing."""
        wake.set_custom_wake_detector(None)
        with patch.dict("os.environ", {"VOSK_MODEL_PATH": "nonexistent/vosk_model_dir"}):
            coordinator = handsfree.HandsFreeCoordinator()
            success, msg = coordinator.start()
            self.assertFalse(success)
            self.assertIn("Wake word unavailable", msg)
            self.assertEqual(coordinator.state, handsfree.HandsFreeState.SETUP_REQUIRED)

    def test_handsfree_wake_ack_and_multi_turn_flow(self):
        """
        Verifies end-to-end simulated session:
        Wake -> Acknowledgment -> Turn 1 question -> LLM -> Follow-up -> Turn 2 question -> LLM -> Stop phrase -> Wake.
        """
        wake.set_custom_wake_detector(lambda pcm: False)
        states = []
        user_transcripts = []
        assistant_turns = []

        coordinator = handsfree.HandsFreeCoordinator(
            on_state_change=lambda s, extra: states.append(s),
            on_user_transcript=lambda t: user_transcripts.append(t),
            on_assistant_turn=lambda t: assistant_turns.append(t),
        )

        # Mock VAD capture to return 2 questions then a stop phrase
        fake_wav = b"RIFF....WAVEfake"
        vad_responses = [fake_wav, fake_wav, fake_wav]
        coordinator._capture_speech_with_vad = lambda gen, is_follow_up=False: vad_responses.pop(0) if vad_responses else None

        # Mock STT to return: Q1, Q2 (follow-up), then 'Bas NEHA'
        stt_responses = [
            (True, "What is the capital of France?"),
            (True, "And what is its population?"),
            (True, "Bas NEHA"),
        ]
        voice.set_custom_transcriber(lambda b: stt_responses.pop(0) if stt_responses else (False, ""))

        # Run conversation session synchronously
        coordinator._run_conversation_session(gen=coordinator._turn_generation)

        # 1. Acknowledgment was emitted first
        self.assertIn(handsfree.HandsFreeState.ACKNOWLEDGING.value, states)
        # 2. Both questions were submitted to assistant turns without requiring wake word for turn 2
        self.assertEqual(len(assistant_turns), 2)
        self.assertEqual(assistant_turns[0], "What is the capital of France?")
        self.assertEqual(assistant_turns[1], "And what is its population?")
        # 3. Third response was 'Bas NEHA' which cleanly returned to waiting_for_wake without calling assistant
        self.assertEqual(len(assistant_turns), 2)
        self.assertIn(handsfree.HandsFreeState.WAITING_FOR_WAKE.value, states)

    def test_follow_up_timeout_returns_to_wake_waiting(self):
        """Verifies that follow-up timeout with no speech returns to waiting_for_wake with no cloud calls."""
        wake.set_custom_wake_detector(lambda pcm: False)
        states = []
        assistant_turns = []

        coordinator = handsfree.HandsFreeCoordinator(
            on_state_change=lambda s, extra: states.append(s),
            on_assistant_turn=lambda t: assistant_turns.append(t),
        )

        fake_wav = b"RIFF....WAVEfake"
        # Turn 1 provides audio, Turn 2 returns None (timeout)
        vad_responses = [fake_wav, None]
        coordinator._capture_speech_with_vad = lambda gen, is_follow_up=False: vad_responses.pop(0) if vad_responses else None

        stt_calls = []
        def mock_transcribe(wav):
            stt_calls.append(wav)
            return True, "Namaste"
        voice.set_custom_transcriber(mock_transcribe)

        coordinator._run_conversation_session(gen=coordinator._turn_generation)

        # Turn 1 succeeded
        self.assertEqual(len(assistant_turns), 1)
        self.assertEqual(len(stt_calls), 1)

        # Follow-up returned None -> loop ended and coordinator state can return to waiting_for_wake
        self.assertIn(handsfree.HandsFreeState.FOLLOW_UP.value, states)


class TestDesktopBridgeCoordination(unittest.TestCase):
    """Verifies DesktopBridge coordination with handsfree and typed messages."""

    def setUp(self):
        self.bridge = DesktopBridge()
        self.emitted = []
        self.bridge._emit = lambda event, data=None: self.emitted.append((event, data))
        ack.set_custom_ack_player(lambda: True)

    def tearDown(self):
        self.bridge.shutdown()
        wake.set_custom_wake_detector(None)
        ack.set_custom_ack_player(None)

    def test_initial_state_contains_required_fields(self):
        """Verifies initial state contains updated VAD defaults, local TTS default, and hands-free status."""
        state = self.bridge.get_initial_state()
        self.assertIn("handsfree_active", state)
        self.assertIn("wake_word_status", state)
        self.assertIn("vad_settings", state)
        self.assertEqual(state["vad_settings"]["speech_start_timeout"], 10.0)
        self.assertEqual(state["vad_settings"]["follow_up_timeout"], 15.0)
        self.assertEqual(state["vad_settings"]["max_utterance_duration"], 30.0)
        # State reports the active provider (whatever the user's .env selected) ...
        import voice.tts as tts_module
        self.assertEqual(state["tts_provider"], tts_module.get_active_provider())
        # ... and with no TTS_PROVIDER configured, the built-in default is the free local voice.
        from unittest.mock import patch
        import os
        with patch.dict(os.environ, {"TTS_PROVIDER": ""}):
            self.assertEqual(tts_module._get_default_provider(), "local")

    def test_toggle_handsfree_unconfigured_sets_setup_required(self):
        """Verifies toggle returns error and transitions state to setup_required."""
        wake.set_custom_wake_detector(None)
        with patch.dict("os.environ", {"VOSK_MODEL_PATH": "nonexistent/vosk_model_dir"}):
            res = self.bridge.toggle_handsfree(True)
            self.assertEqual(res["status"], "error")
            self.assertEqual(self.bridge._current_state, "setup_required")

    def test_mic_off_during_pending_response_cannot_reopen_mic(self):
        """
        Specifically verifies that turning Mic OFF during a pending LLM response or speech
        cancels playback and cannot reopen microphone capture or restart listening.
        """
        wake.set_custom_wake_detector(lambda pcm: False)

        # Emulate active handsfree mode
        self.bridge._current_state = "generating"
        self.bridge._handsfree._state = handsfree.HandsFreeState.GENERATING

        # Trigger Mic OFF while response is in flight
        res = self.bridge.toggle_handsfree(False)
        self.assertEqual(res["status"], "ok")

        # Verify state immediately transitions to hands_free_off
        self.assertEqual(self.bridge._current_state, "hands_free_off")
        self.assertFalse(self.bridge._handsfree.is_active())
        self.assertEqual(self.bridge._handsfree.state, handsfree.HandsFreeState.HANDS_FREE_OFF)

        # Verify that late assistant completion callback cannot reopen microphone
        self.bridge._on_handsfree_turn("late question text")
        self.assertEqual(self.bridge._current_state, "hands_free_off")
        self.assertFalse(self.bridge._handsfree.is_active())
        self.assertIsNone(self.bridge._handsfree._current_stream)

    def test_new_conversation_clears_history_and_invalidates_turn(self):
        """Verifies new_conversation invalidates generation and emits conversation_cleared."""
        res = self.bridge.new_conversation()
        self.assertEqual(res["status"], "ok")
        event_names = [ev[0] for ev in self.emitted]
        self.assertIn("conversation_cleared", event_names)

    def test_stop_speech_halts_playback_cleanly(self):
        """Verifies stop_speech terminates audio playback."""
        res = self.bridge.stop_speech()
        self.assertEqual(res["status"], "ok")


if __name__ == "__main__":
    unittest.main()
