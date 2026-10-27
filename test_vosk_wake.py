"""
test_vosk_wake.py
-----------------
Unit tests for the standalone offline Vosk wake-word experiment logic.
Verifies:
- Strict consecutive phrase matching vs non-matching tokens.
- Case and punctuation normalization.
- Vocabulary verification on Vosk model.
- Device resolution fallbacks.
"""

import os
import unittest
from unittest.mock import patch, MagicMock

import tools.test_vosk_wake as vosk_wake


class TestVoskWakeExperiment(unittest.TestCase):
    """Unit tests for tools/test_vosk_wake.py logic."""

    def test_normalize_transcript(self):
        """Verifies punctuation removal and whitespace collapsing."""
        self.assertEqual(vosk_wake.normalize_transcript("Hi, NEHA!"), "hi neha")
        self.assertEqual(vosk_wake.normalize_transcript("  HI   NEHA... "), "hi neha")
        self.assertEqual(vosk_wake.normalize_transcript("what? is this!"), "what is this")
        self.assertEqual(vosk_wake.normalize_transcript(""), "")

    def test_contains_strict_phrase(self):
        """Verifies strict consecutive token sequence matching."""
        # Exact matches
        self.assertTrue(vosk_wake.contains_strict_phrase("hi neha"))
        self.assertTrue(vosk_wake.contains_strict_phrase("please say hi neha now"))
        self.assertTrue(vosk_wake.contains_strict_phrase("hi neha bolo"))
        self.assertTrue(vosk_wake.contains_strict_phrase("oh hi neha"))

        # Partial, reversed, or fragmented non-matches
        self.assertFalse(vosk_wake.contains_strict_phrase("hi"))
        self.assertFalse(vosk_wake.contains_strict_phrase("neha"))
        self.assertFalse(vosk_wake.contains_strict_phrase("neha hi"))
        self.assertFalse(vosk_wake.contains_strict_phrase("hi there"))
        self.assertFalse(vosk_wake.contains_strict_phrase("hi dear neha"))  # word in between
        self.assertFalse(vosk_wake.contains_strict_phrase("china"))         # substring of neha
        self.assertFalse(vosk_wake.contains_strict_phrase("shine ha"))
        self.assertFalse(vosk_wake.contains_strict_phrase(""))

    def test_model_vocabulary_verification(self):
        """Verifies target words 'hi' and 'neha' exist in the model dictionary."""
        model_dir = os.path.join("models", "vosk-model-small-en-us-0.15")
        if not os.path.isdir(model_dir):
            self.skipTest("Vosk small model not downloaded; skipping live model check.")

        all_ok, vmap = vosk_wake.check_vocabulary(model_dir, ["hi", "neha", "bas", "stop", "listening"])
        self.assertTrue(all_ok)
        self.assertGreaterEqual(vmap["hi"], 0)
        self.assertGreaterEqual(vmap["neha"], 0)

        # Non-existent nonsense word returns < 0
        _, missing_map = vosk_wake.check_vocabulary(model_dir, ["nonexistentwordxyz123"])
        self.assertEqual(missing_map["nonexistentwordxyz123"], -1)

    def test_resolve_device_integer_and_name(self):
        """Verifies device argument parsing handles integer and string matching."""
        mock_devices = [
            {"name": "Realtek Microphone", "max_input_channels": 2},
            {"name": "Headset (Rockerz 110)", "max_input_channels": 1},
        ]
        with patch("sounddevice.query_devices", return_value=mock_devices):
            # Integer string
            self.assertEqual(vosk_wake.resolve_device("1"), 1)
            # Name substring
            self.assertEqual(vosk_wake.resolve_device("rockerz"), 1)
            self.assertEqual(vosk_wake.resolve_device("realtek"), 0)


if __name__ == "__main__":
    unittest.main()
