"""
test_abilities.py
-----------------
Automated verification for NEHA's Jarvis-style abilities:

1. Safe calculator (math works, code injection is rejected).
2. Persistent long-term memory (save, de-duplicate, forget, prompt injection).
3. Tool executor (unknown tool, bad JSON, argument filtering, action listener).
4. Safety boundaries: website schemes, app allowlist, lab-folder sandbox.
5. Timers fire and cancel.
6. Brain tool-calling loop with a mocked Groq client (incl. tool_use_failed fallback).
7. Script-based language detection for multilingual TTS.
8. Gesture stabilizer (hold, latch, cooldown, low-confidence rejection).
9. Desktop bridge wiring for gestures and tool actions.

NO live network calls, webcam, microphone or real app launches are used.
"""

import json
import os
import shutil
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import assistant.brain as brain
from assistant import memory, tools
from voice.language import detect_indic_language
import voice.sarvam_tts as sarvam_tts
from vision.gestures import GestureStabilizer


class _TempDataDirMixin:
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="neha_test_")
        self._env = patch.dict(os.environ, {"NEHA_DATA_DIR": self._tmp, "LAB_DIR": os.path.join(self._tmp, "lab")})
        self._env.start()
        memory.set_memory_path(None)
        self.opened_urls, self.opened_apps, self.actions = [], [], []
        tools.set_openers(app_opener=self.opened_apps.append, browser_opener=self.opened_urls.append)
        tools.set_action_listener(self.actions.append)

    def tearDown(self):
        tools.set_action_listener(None)
        tools.set_timer_notifier(None)
        tools.cancel_all_timers()
        self._env.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)


def _run(_tool, **args):
    return json.loads(tools.execute(_tool, json.dumps(args)))


class TestCalculator(_TempDataDirMixin, unittest.TestCase):

    def test_basic_and_functions(self):
        self.assertEqual(_run("calculate", expression="2 + 3 * 4")["result"], 14)
        self.assertEqual(_run("calculate", expression="2^10")["result"], 1024)
        self.assertAlmostEqual(_run("calculate", expression="2*pi*sqrt(1/9.81)")["result"], 2.006, places=3)
        self.assertEqual(_run("calculate", expression="factorial(5)")["result"], 120)

    def test_rejects_code_injection(self):
        for evil in ("__import__('os').system('echo hi')", "().__class__", "open('x')", "[1,2]", "lambda: 1"):
            res = _run("calculate", expression=evil)
            self.assertFalse(res["ok"], evil)

    def test_guards(self):
        self.assertFalse(_run("calculate", expression="1/0")["ok"])
        self.assertFalse(_run("calculate", expression="10**100000")["ok"])
        self.assertFalse(_run("calculate", expression="factorial(100000)")["ok"])


class TestMemory(_TempDataDirMixin, unittest.TestCase):

    def test_remember_dedupe_forget(self):
        self.assertTrue(_run("remember", fact="Rocky's exam is on 20 December")["ok"])
        _run("remember", fact="rocky's EXAM is on 20 december")  # duplicate, different case
        _run("remember", fact="Rocky prefers dark mode")
        facts = memory.list_facts()
        self.assertEqual(len(facts), 2)

        prompt_block = memory.format_for_prompt()
        self.assertIn("exam is on 20 December", prompt_block)

        self.assertTrue(_run("forget", query="dark mode")["ok"])
        self.assertEqual(len(memory.list_facts()), 1)
        self.assertTrue(_run("forget", query=str(facts[0]["id"]))["ok"])
        self.assertEqual(memory.list_facts(), [])
        self.assertFalse(_run("forget", query="nothing")["ok"])

    def test_persists_to_disk(self):
        memory.add_fact("Lab partner name is Aman")
        path = os.path.join(self._tmp, "memory.json")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)[0]["fact"], "Lab partner name is Aman")


class TestExecutorAndSafety(_TempDataDirMixin, unittest.TestCase):

    def test_executor_edge_cases(self):
        self.assertFalse(json.loads(tools.execute("rm_rf", "{}"))["ok"])
        self.assertFalse(json.loads(tools.execute("calculate", "{not json"))["ok"])
        # Unknown/extra args are dropped rather than crashing
        self.assertTrue(json.loads(tools.execute("get_current_datetime", '{"evil": 1}'))["ok"])
        self.assertTrue(all("summary" in a for a in self.actions))
        self.assertEqual(self.actions[-1]["tool"], "get_current_datetime")

    def test_website_schemes(self):
        self.assertTrue(_run("open_website", url="youtube.com")["ok"])
        self.assertEqual(self.opened_urls[-1], "https://youtube.com")
        self.assertTrue(_run("open_website", url="localhost:8000")["ok"])
        self.opened_urls.pop()
        for bad in ("javascript:alert(1)", "file:///C:/Windows/system32", "ftp://x.com", "mailto:a@b.c"):
            self.assertFalse(_run("open_website", url=bad)["ok"], bad)
        self.assertEqual(len(self.opened_urls), 1)

    def test_web_search(self):
        res = _run("web_search", query="ohm's law", site="youtube")
        self.assertTrue(res["ok"])
        self.assertIn("youtube.com/results?search_query=ohm%27s+law", self.opened_urls[-1])

    def test_app_allowlist(self):
        self.assertTrue(_run("open_app", name="Calc")["ok"])
        self.assertEqual(self.opened_apps[-1], "calc.exe")
        res = _run("open_app", name="C:\\Windows\\System32\\format.com")
        self.assertFalse(res["ok"])
        self.assertIn("allowed", res)
        self.assertEqual(len(self.opened_apps), 1)

    def test_lab_sandbox(self):
        lab = tools.get_lab_dir()
        (lab / "readings.csv").write_text("t,v\n0,1.2\n1,2.4\n", encoding="utf-8")
        self.assertEqual(_run("list_lab_files")["files"][0]["path"], "readings.csv")
        self.assertIn("0,1.2", _run("read_lab_file", path="readings.csv")["content"])
        with open(os.path.join(self._tmp, "secret.txt"), "w") as fh:
            fh.write("secret")
        self.assertFalse(_run("read_lab_file", path="../secret.txt")["ok"])
        self.assertFalse(_run("read_lab_file", path=os.path.join(self._tmp, "secret.txt"))["ok"])

    def test_lab_notebook(self):
        _run("add_lab_note", text="Resistor R1 = 220 ohm, measured 218")
        _run("add_lab_note", text="LED forward voltage 1.9V")
        notes = _run("read_lab_notes", last_n=1)["notes"]
        self.assertEqual(len(notes), 1)
        self.assertIn("LED forward voltage", notes[0])

    def test_system_status(self):
        res = _run("system_status")
        self.assertTrue(res["ok"])
        self.assertIn("cpu_cores", res)


class TestTimers(_TempDataDirMixin, unittest.TestCase):

    def test_timer_fires_and_cancels(self):
        fired = threading.Event()
        messages = []
        tools.set_timer_notifier(lambda m: (messages.append(m), fired.set()))
        res = _run("set_timer", seconds=0.2, label="Titration check")
        self.assertTrue(res["ok"])
        self.assertTrue(fired.wait(3))
        self.assertIn("Titration check", messages[0])

        long_timer = _run("set_timer", minutes=10, label="Boil")
        self.assertEqual(len(_run("list_timers")["timers"]), 1)
        self.assertTrue(_run("cancel_timer", timer_id=long_timer["timer_id"])["ok"])
        self.assertEqual(_run("list_timers")["timers"], [])
        self.assertFalse(_run("set_timer", seconds=-5)["ok"])


def _tool_call(call_id, name, args):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _completion(content=None, tool_calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))])


class TestBrainToolLoop(_TempDataDirMixin, unittest.TestCase):

    def setUp(self):
        super().setUp()
        brain.clear_history()
        self.client = MagicMock()
        brain.set_client(self.client)

    def tearDown(self):
        brain.set_client(None)
        brain.clear_history()
        super().tearDown()

    def test_tool_call_then_answer(self):
        self.client.chat.completions.create.side_effect = [
            _completion(tool_calls=[_tool_call("c1", "calculate", {"expression": "12*12"})]),
            _completion(content="Rocky, 12 x 12 = 144."),
        ]
        reply = brain.get_response("12 guna 12 kitna hota hai?")
        self.assertEqual(reply, "Rocky, 12 x 12 = 144.")

        first_kwargs = self.client.chat.completions.create.call_args_list[0].kwargs
        self.assertIn("tools", first_kwargs)
        second_msgs = self.client.chat.completions.create.call_args_list[1].kwargs["messages"]
        tool_msg = second_msgs[-1]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(json.loads(tool_msg["content"])["result"], 144)

        # History holds only the clean user/assistant pair (no tool chatter)
        self.assertEqual([m["role"] for m in brain.get_history()], ["user", "assistant"])

    def test_memory_in_system_prompt(self):
        memory.add_fact("Rocky's lab is on Thursdays")
        self.client.chat.completions.create.return_value = _completion(content="Yaad hai!")
        brain.get_response("Mera lab kab hai?")
        system = self.client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
        self.assertIn("Rocky's lab is on Thursdays", system)

    def test_tool_use_failed_falls_back_without_tools(self):
        from groq import BadRequestError
        err = BadRequestError("Failed to call a function", response=MagicMock(status_code=400),
                              body={"error": {"code": "tool_use_failed"}})
        self.client.chat.completions.create.side_effect = [err, _completion(content="Plain answer.")]
        self.assertEqual(brain.get_response("hello"), "Plain answer.")
        self.assertNotIn("tools", self.client.chat.completions.create.call_args.kwargs)

    def test_tools_can_be_disabled(self):
        self.client.chat.completions.create.return_value = _completion(content="ok")
        with patch.dict(os.environ, {"NEHA_TOOLS_ENABLED": "false"}):
            brain.get_response("hi")
        self.assertNotIn("tools", self.client.chat.completions.create.call_args.kwargs)

    def test_empty_reply_after_tool_gets_confirmation(self):
        self.client.chat.completions.create.side_effect = [
            _completion(tool_calls=[_tool_call("c1", "open_app", {"name": "notepad"})]),
            _completion(content=""),
        ]
        reply = brain.get_response("Notepad khol do")
        self.assertIn("notepad", reply)
        self.assertEqual(self.opened_apps, ["notepad.exe"])
        self.assertEqual(brain.get_history()[-1]["content"], reply)

    def test_reasoning_effort_only_for_gpt_oss(self):
        self.client.chat.completions.create.return_value = _completion(content="ok")
        with patch.dict(os.environ, {"GROQ_MODEL": "openai/gpt-oss-20b", "GROQ_REASONING_EFFORT": "low"}):
            brain.get_response("hi")
            self.assertEqual(self.client.chat.completions.create.call_args.kwargs.get("reasoning_effort"), "low")
        with patch.dict(os.environ, {"GROQ_MODEL": "llama-3.3-70b-versatile"}):
            brain.get_response("hi")
            self.assertNotIn("reasoning_effort", self.client.chat.completions.create.call_args.kwargs)

    def test_runaway_tool_loop_is_bounded(self):
        looping = _completion(tool_calls=[_tool_call("x", "get_current_datetime", {})])
        self.client.chat.completions.create.side_effect = [looping] * brain.MAX_TOOL_ROUNDS + [_completion(content="Done.")]
        self.assertEqual(brain.get_response("time?"), "Done.")
        self.assertEqual(self.client.chat.completions.create.call_count, brain.MAX_TOOL_ROUNDS + 1)


class TestSpokenErrorNotices(unittest.TestCase):

    def test_errors_get_fixed_spoken_notice(self):
        notice = brain.spoken_notice_for_error("[Rate Limit Notice]: Groq API ki rate limit reach ho gayi hai.")
        self.assertIn("limit", notice)
        generic = brain.spoken_notice_for_error("[API Error]: Status 500 secret-ish details")
        self.assertNotIn("500", generic)  # raw error details are never spoken


class TestLanguageDetection(unittest.TestCase):

    def test_scripts(self):
        self.assertIsNone(detect_indic_language("Haan Rocky, ho gaya!"))
        self.assertEqual(detect_indic_language("नमस्ते रॉकी"), "hi-IN")
        self.assertEqual(detect_indic_language("வணக்கம் ராக்கி"), "ta-IN")
        self.assertEqual(detect_indic_language("నమస్కారం"), "te-IN")
        self.assertEqual(detect_indic_language("ನಮಸ್ಕಾರ"), "kn-IN")
        self.assertEqual(detect_indic_language("নমস্কার"), "bn-IN")

    def test_sarvam_language_resolution(self):
        with patch.dict(os.environ, {"SARVAM_TTS_LANGUAGE": "", "SARVAM_TTS_LANG": "en-IN", "SARVAM_AUTO_LANGUAGE": "true"}):
            self.assertEqual(sarvam_tts.get_sarvam_language(), "en-IN")  # legacy name honoured
            self.assertEqual(sarvam_tts.resolve_language_for_text("வணக்கம்"), "ta-IN")
            self.assertEqual(sarvam_tts.resolve_language_for_text("Hello"), "en-IN")
        with patch.dict(os.environ, {"SARVAM_AUTO_LANGUAGE": "false", "SARVAM_TTS_LANGUAGE": "hi-IN"}):
            self.assertEqual(sarvam_tts.resolve_language_for_text("வணக்கம்"), "hi-IN")


class TestGestureStabilizer(unittest.TestCase):

    def test_hold_latch_and_cooldown(self):
        st = GestureStabilizer(hold_frames=3, min_score=0.6, cooldown=1.0)
        t = 100.0
        fires = [st.update("Thumb_Up", 0.9, t + i * 0.05) for i in range(10)]
        self.assertEqual([f for f in fires if f], ["Thumb_Up"])  # fires exactly once while held
        self.assertIsNone(fires[0])
        self.assertIsNone(fires[1])
        self.assertEqual(fires[2], "Thumb_Up")

        # Hand drops then shows palm quickly: blocked by cooldown, then allowed
        st.update(None, 0.0, t + 0.6)
        early = [st.update("Open_Palm", 0.9, t + 0.65 + i * 0.05) for i in range(3)]
        self.assertEqual([f for f in early if f], [])
        later = [st.update("Open_Palm", 0.9, t + 1.5 + i * 0.05) for i in range(3)]
        self.assertIn("Open_Palm", later)

    def test_low_confidence_and_unmapped_ignored(self):
        st = GestureStabilizer(hold_frames=2, min_score=0.6, cooldown=0)
        self.assertEqual([st.update("Thumb_Up", 0.3, i) for i in range(5)], [None] * 5)
        self.assertEqual([st.update("Closed_Fist", 0.99, 10 + i) for i in range(5)], [None] * 5)

    def test_flicker_resets_streak(self):
        st = GestureStabilizer(hold_frames=3, min_score=0.5, cooldown=0)
        seq = ["Victory", "Victory", "Thumb_Up", "Victory", "Victory"]
        self.assertEqual([st.update(g, 0.9, i) for i, g in enumerate(seq)], [None] * 5)


class TestBridgeWiring(unittest.TestCase):

    def test_gesture_and_action_events_reach_ui(self):
        from desktop_app.bridge import DesktopBridge
        window = MagicMock()
        bridge = DesktopBridge(window)
        with patch.object(bridge._gestures, "start", return_value=(True, "starting")) as start:
            self.assertEqual(bridge.toggle_gestures(True)["status"], "ok")
            start.assert_called_once()

        bridge._on_gesture("Thumb_Up", "talk_or_send", 0.93)
        tools.execute("get_current_datetime", "{}")
        scripts = " ".join(str(c) for c in window.evaluate_js.call_args_list)
        self.assertIn('"event": "gesture"', scripts)
        self.assertIn('"action": "talk_or_send"', scripts)
        self.assertIn('"event": "action"', scripts)

        state = bridge.get_initial_state()
        self.assertIn("gestures_active", state)
        self.assertIn("calculate", state["tools"])
        bridge.shutdown()
        tools.set_action_listener(None)
        tools.set_timer_notifier(None)


if __name__ == "__main__":
    unittest.main()
