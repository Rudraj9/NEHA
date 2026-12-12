"""
assistant/tools.py
------------------
NEHA ki "abilities" — tools that the LLM can call (Groq function calling) to
actually DO things instead of only talking about them.

Design rules (safety boundary):
- No arbitrary shell / code execution. Ever.
- Apps can only be opened from a fixed allowlist (APP_ALLOWLIST).
- Websites: only http/https URLs, opened in the default browser.
- File access is read-only and sandboxed to the lab folder (LAB_DIR, default data/lab).
- Writes are limited to NEHA's own data files (memory.json, lab_notebook.md).

Every tool returns a JSON string so the model gets structured, honest results.
An optional action listener (set by the desktop bridge / terminal) is notified
after each tool call so the UI can show what NEHA did.
"""

import ast
import ctypes
import json
import math
import operator
import os
import platform
import re
import shutil
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import memory

MAX_RESULT_CHARS: int = 6000
MAX_FILE_CHARS: int = 12000
MAX_TIMER_SECONDS: int = 24 * 3600

ActionListener = Callable[[Dict[str, Any]], None]
TimerNotifier = Callable[[str], None]

_action_listener: Optional[ActionListener] = None
_timer_notifier: Optional[TimerNotifier] = None
_active_timers: Dict[int, Dict[str, Any]] = {}
_timer_lock = threading.Lock()
_timer_counter = 0

# Optional hooks so tests can avoid opening real apps/browsers.
_opener: Callable[[str], Any] = getattr(os, "startfile", None) or (lambda target: webbrowser.open(target))
_browser_open: Callable[[str], Any] = webbrowser.open


def set_action_listener(listener: Optional[ActionListener]) -> None:
    """Registers a callback that receives {tool, args, ok, summary} after each tool call."""
    global _action_listener
    _action_listener = listener


def set_timer_notifier(notifier: Optional[TimerNotifier]) -> None:
    """Registers a callback invoked with a message when a timer finishes."""
    global _timer_notifier
    _timer_notifier = notifier


def set_openers(app_opener: Optional[Callable[[str], Any]] = None,
                browser_opener: Optional[Callable[[str], Any]] = None) -> None:
    """Overrides how apps / URLs are opened (used by tests)."""
    global _opener, _browser_open
    if app_opener is not None:
        _opener = app_opener
    if browser_opener is not None:
        _browser_open = browser_opener


# ------------------------------------------------------------------------------
# Tool implementations
# ------------------------------------------------------------------------------

def _get_current_datetime() -> Dict[str, Any]:
    now = time.localtime()
    return {
        "ok": True,
        "date": time.strftime("%A, %d %B %Y", now),
        "time": time.strftime("%I:%M %p", now),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S", now),
        "timezone": time.strftime("%Z", now),
    }


# --- Safe calculator ----------------------------------------------------------

_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_MATH_FUNCS: Dict[str, Callable[..., Any]] = {
    name: getattr(math, name) for name in (
        "sqrt", "cbrt", "exp", "log", "log10", "log2", "sin", "cos", "tan",
        "asin", "acos", "atan", "atan2", "sinh", "cosh", "tanh", "degrees",
        "radians", "floor", "ceil", "factorial", "hypot", "gcd", "lcm", "comb", "perm",
    ) if hasattr(math, name)
}
_MATH_FUNCS.update({"abs": abs, "round": round, "min": min, "max": max})
_MATH_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}


def _safe_eval(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left, right = _safe_eval(node.left), _safe_eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 1000:
            raise ValueError("Exponent too large")
        return _BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_safe_eval(node.operand))
    if isinstance(node, ast.Name) and node.id in _MATH_CONSTS:
        return _MATH_CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _MATH_FUNCS and not node.keywords:
        args = [_safe_eval(a) for a in node.args]
        if node.func.id == "factorial" and args and args[0] > 1000:
            raise ValueError("Factorial argument too large")
        return _MATH_FUNCS[node.func.id](*args)
    raise ValueError(f"Unsupported expression element: {type(node).__name__}")


def _calculate(expression: str) -> Dict[str, Any]:
    expr = str(expression).strip().replace("^", "**").replace("×", "*").replace("÷", "/")
    if not expr or len(expr) > 300:
        return {"ok": False, "error": "Expression empty or too long."}
    try:
        value = _safe_eval(ast.parse(expr, mode="eval"))
    except ZeroDivisionError:
        return {"ok": False, "error": "Division by zero."}
    except (ValueError, TypeError, SyntaxError, OverflowError) as e:
        return {"ok": False, "error": f"Could not evaluate: {e}"}
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        value = int(value)
    return {"ok": True, "expression": expr, "result": value}


# --- Memory -------------------------------------------------------------------

def _remember(fact: str) -> Dict[str, Any]:
    try:
        entry = memory.add_fact(fact)
    except ValueError:
        return {"ok": False, "error": "Fact was empty."}
    return {"ok": True, "saved": entry}


def _forget(query: str) -> Dict[str, Any]:
    removed = memory.forget(query)
    if not removed:
        return {"ok": False, "error": f"No remembered fact matched '{query}'."}
    return {"ok": True, "removed": removed}


# --- Browser & apps -----------------------------------------------------------

def _open_website(url: str) -> Dict[str, Any]:
    target = str(url).strip()
    if not target:
        return {"ok": False, "error": "URL empty."}
    scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(?!\d)", target)
    if scheme and scheme.group(1).lower() not in ("http", "https"):
        return {"ok": False, "error": "Only http/https website URLs are allowed."}
    if "://" not in target:
        target = "https://" + target
    parsed = urllib.parse.urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "error": "Only http/https website URLs are allowed."}
    _browser_open(target)
    return {"ok": True, "opened": target}


_SEARCH_SITES = {
    "google": "https://www.google.com/search?q={}",
    "youtube": "https://www.youtube.com/results?search_query={}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={}",
    "github": "https://github.com/search?q={}",
    "stackoverflow": "https://stackoverflow.com/search?q={}",
    "scholar": "https://scholar.google.com/scholar?q={}",
}


def _web_search(query: str, site: str = "google") -> Dict[str, Any]:
    q = str(query).strip()
    if not q:
        return {"ok": False, "error": "Search query empty."}
    template = _SEARCH_SITES.get(str(site).strip().lower(), _SEARCH_SITES["google"])
    url = template.format(urllib.parse.quote_plus(q))
    _browser_open(url)
    return {
        "ok": True,
        "opened": url,
        "note": "Results were opened in Rocky's browser. You cannot read them; do not invent results.",
    }


# Friendly name -> what to launch (Windows App Paths / URI schemes). Nothing else can be launched.
APP_ALLOWLIST: Dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "paint": "mspaint.exe",
    "file explorer": "explorer.exe",
    "task manager": "taskmgr.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "vs code": "code",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "firefox": "firefox.exe",
    "word": "winword.exe",
    "excel": "excel.exe",
    "powerpoint": "powerpnt.exe",
    "settings": "ms-settings:",
    "camera": "microsoft.windows.camera:",
    "snipping tool": "ms-screenclip:",
    "spotify": "spotify:",
    "whatsapp": "whatsapp:",
}
_APP_ALIASES: Dict[str, str] = {
    "vscode": "vs code", "visual studio code": "vs code", "code": "vs code",
    "calc": "calculator", "explorer": "file explorer", "files": "file explorer",
    "cmd": "command prompt", "google chrome": "chrome", "microsoft edge": "edge",
    "ms word": "word", "ms excel": "excel", "ppt": "powerpoint",
    "screenshot": "snipping tool", "windows terminal": "terminal",
}


def _open_app(name: str) -> Dict[str, Any]:
    key = " ".join(str(name).strip().lower().split())
    key = _APP_ALIASES.get(key, key)
    if key not in APP_ALLOWLIST:
        return {"ok": False, "error": f"'{name}' is not in the allowed app list.", "allowed": sorted(APP_ALLOWLIST)}
    target = APP_ALLOWLIST[key]
    if key == "vs code":
        target = shutil.which("code") or target
    try:
        _opener(target)
    except OSError as e:
        return {"ok": False, "error": f"Could not open {key}: {e.strerror or e}. It may not be installed."}
    return {"ok": True, "opened": key}


# --- System status (Windows, via ctypes; no extra deps) -----------------------

def _system_status() -> Dict[str, Any]:
    info: Dict[str, Any] = {"ok": True, "os": f"{platform.system()} {platform.release()}", "cpu_cores": os.cpu_count()}
    try:
        usage = shutil.disk_usage(Path.home().anchor or "/")
        info["disk_free_gb"] = round(usage.free / 1e9, 1)
        info["disk_total_gb"] = round(usage.total / 1e9, 1)
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            class _Power(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                            ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                            ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            ps = _Power()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
                pct = ps.BatteryLifePercent & 0xFF
                info["battery_percent"] = None if pct == 255 else pct
                info["charging"] = ps.ACLineStatus == 1

            class _Mem(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = _Mem()
            ms.dwLength = ctypes.sizeof(_Mem)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                info["ram_used_percent"] = ms.dwMemoryLoad
                info["ram_total_gb"] = round(ms.ullTotalPhys / 1e9, 1)
            info["uptime_hours"] = round(ctypes.windll.kernel32.GetTickCount64() / 3.6e6, 1)
        except Exception:
            pass
    return info


# --- Timers -------------------------------------------------------------------

def _set_timer(seconds: float = 0, minutes: float = 0, label: str = "") -> Dict[str, Any]:
    global _timer_counter
    try:
        total = float(seconds or 0) + float(minutes or 0) * 60
    except (TypeError, ValueError):
        return {"ok": False, "error": "Duration must be a number."}
    if total <= 0 or total > MAX_TIMER_SECONDS:
        return {"ok": False, "error": "Timer must be between 1 second and 24 hours."}
    clean_label = str(label or "").strip()[:80] or "Timer"

    with _timer_lock:
        _timer_counter += 1
        timer_id = _timer_counter

    def _fire() -> None:
        with _timer_lock:
            _active_timers.pop(timer_id, None)
        message = f"Rocky, aapka timer khatam ho gaya: {clean_label}."
        notifier = _timer_notifier
        if notifier is not None:
            try:
                notifier(message)
            except Exception:
                pass
        else:
            print(f"\n[NEHA Timer] {message}", flush=True)

    t = threading.Timer(total, _fire)
    t.daemon = True
    with _timer_lock:
        _active_timers[timer_id] = {"label": clean_label, "ends_at": time.time() + total, "thread": t}
    t.start()
    return {"ok": True, "timer_id": timer_id, "label": clean_label, "seconds": round(total),
            "ends_at": time.strftime("%I:%M:%S %p", time.localtime(time.time() + total))}


def _list_timers() -> Dict[str, Any]:
    with _timer_lock:
        items = [{"timer_id": tid, "label": t["label"], "seconds_left": max(0, round(t["ends_at"] - time.time()))}
                 for tid, t in _active_timers.items()]
    return {"ok": True, "timers": items}


def _cancel_timer(timer_id: int) -> Dict[str, Any]:
    with _timer_lock:
        entry = _active_timers.pop(int(timer_id), None)
    if entry is None:
        return {"ok": False, "error": f"No active timer with id {timer_id}."}
    entry["thread"].cancel()
    return {"ok": True, "cancelled": entry["label"]}


def system_status_snapshot() -> Dict[str, Any]:
    """System stats for the HUD (does not notify the action listener)."""
    return _system_status()


def timers_snapshot() -> List[Dict[str, Any]]:
    """Active timers for the HUD (does not notify the action listener)."""
    return _list_timers()["timers"]


def cancel_all_timers() -> None:
    with _timer_lock:
        for entry in _active_timers.values():
            entry["thread"].cancel()
        _active_timers.clear()


# --- Lab notebook & lab files ---------------------------------------------------

def get_lab_dir() -> Path:
    env_dir = os.environ.get("LAB_DIR", "").strip()
    lab = Path(env_dir) if env_dir else memory.get_data_dir() / "lab"
    lab.mkdir(parents=True, exist_ok=True)
    return lab.resolve()


def _notebook_path() -> Path:
    return memory.get_data_dir() / "lab_notebook.md"


def _add_lab_note(text: str) -> Dict[str, Any]:
    clean = str(text).strip()
    if not clean:
        return {"ok": False, "error": "Note text empty."}
    stamp = time.strftime("%Y-%m-%d %H:%M")
    with open(_notebook_path(), "a", encoding="utf-8") as fh:
        fh.write(f"\n## {stamp}\n{clean[:4000]}\n")
    return {"ok": True, "saved_at": stamp, "file": str(_notebook_path())}


def _read_lab_notes(last_n: int = 5) -> Dict[str, Any]:
    path = _notebook_path()
    if not path.exists():
        return {"ok": True, "notes": [], "info": "Lab notebook is empty."}
    entries = [e.strip() for e in path.read_text(encoding="utf-8").split("\n## ") if e.strip()]
    n = max(1, min(int(last_n or 5), 30))
    return {"ok": True, "notes": ["## " + e.lstrip("# ") for e in entries[-n:]]}


def _list_lab_files() -> Dict[str, Any]:
    lab = get_lab_dir()
    files = []
    for p in sorted(lab.rglob("*")):
        if p.is_file():
            files.append({"path": p.relative_to(lab).as_posix(), "size_kb": round(p.stat().st_size / 1024, 1)})
            if len(files) >= 100:
                break
    return {"ok": True, "lab_folder": str(lab), "files": files}


def _read_lab_file(path: str) -> Dict[str, Any]:
    lab = get_lab_dir()
    try:
        target = (lab / str(path)).resolve()
    except (OSError, ValueError):
        return {"ok": False, "error": "Invalid path."}
    if lab != target and lab not in target.parents:
        return {"ok": False, "error": "Access denied: only files inside the lab folder can be read."}
    if not target.is_file():
        return {"ok": False, "error": f"File not found in lab folder: {path}"}
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return {"ok": False, "error": f"Could not read file: {e}"}
    truncated = len(text) > MAX_FILE_CHARS
    return {"ok": True, "path": str(path), "content": text[:MAX_FILE_CHARS], "truncated": truncated}


# ------------------------------------------------------------------------------
# Registry
# ------------------------------------------------------------------------------

@dataclass
class Tool:
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: Callable[..., Dict[str, Any]]

    def schema(self) -> Dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}


def _params(props: Optional[Dict[str, Any]] = None, required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"type": "object", "properties": props or {}, "required": required or []}


_TOOLS: List[Tool] = [
    Tool("get_current_datetime", "Get the current local date, day and time.", _params(), _get_current_datetime),
    Tool("calculate",
         "Evaluate a math expression exactly (use for any arithmetic, unit math, lab calculations). "
         "Python syntax; supports + - * / // % ** and sqrt, log, log10, sin, cos, tan, radians, degrees, factorial, pi, e.",
         _params({"expression": {"type": "string", "description": "e.g. '2*pi*sqrt(0.5/9.81)'"}}, ["expression"]),
         _calculate),
    Tool("remember", "Save a fact about Rocky permanently (preferences, goals, deadlines, project details). "
         "Use when Rocky asks you to remember something.",
         _params({"fact": {"type": "string"}}, ["fact"]), _remember),
    Tool("forget", "Delete a remembered fact by its id number or by matching text.",
         _params({"query": {"type": "string", "description": "Fact id (e.g. '3') or text to match"}}, ["query"]),
         _forget),
    Tool("open_website", "Open a website in Rocky's default browser.",
         _params({"url": {"type": "string", "description": "e.g. 'youtube.com' or 'https://docs.python.org'"}}, ["url"]),
         _open_website),
    Tool("web_search", "Open a web search in Rocky's browser. You cannot read the results yourself.",
         _params({"query": {"type": "string"},
                  "site": {"type": "string", "enum": sorted(_SEARCH_SITES), "description": "Default google"}},
                 ["query"]),
         _web_search),
    Tool("open_app", "Open a desktop application. Allowed: " + ", ".join(sorted(APP_ALLOWLIST)) + ".",
         _params({"name": {"type": "string"}}, ["name"]), _open_app),
    Tool("system_status", "Get battery, charging, RAM, disk space and uptime of Rocky's PC.", _params(), _system_status),
    Tool("set_timer", "Start a countdown timer; NEHA announces when it ends (great for experiments, study sessions).",
         _params({"seconds": {"type": "number"}, "minutes": {"type": "number"},
                  "label": {"type": "string", "description": "What the timer is for"}}),
         _set_timer),
    Tool("list_timers", "List active timers and time remaining.", _params(), _list_timers),
    Tool("cancel_timer", "Cancel an active timer by id.",
         _params({"timer_id": {"type": "integer"}}, ["timer_id"]), _cancel_timer),
    Tool("add_lab_note", "Append a timestamped entry to Rocky's lab notebook (observations, readings, results, ideas).",
         _params({"text": {"type": "string"}}, ["text"]), _add_lab_note),
    Tool("read_lab_notes", "Read the most recent lab notebook entries.",
         _params({"last_n": {"type": "integer", "description": "How many entries (default 5)"}}), _read_lab_notes),
    Tool("list_lab_files", "List files Rocky has put in the lab folder (data files, code, reports).",
         _params(), _list_lab_files),
    Tool("read_lab_file", "Read a text file (csv, txt, py, md, json...) from the lab folder to analyze it.",
         _params({"path": {"type": "string", "description": "Path relative to the lab folder"}}, ["path"]),
         _read_lab_file),
]
_REGISTRY: Dict[str, Tool] = {t.name: t for t in _TOOLS}


def get_tool_schemas() -> List[Dict[str, Any]]:
    return [t.schema() for t in _TOOLS]


def get_tool_names() -> List[str]:
    return [t.name for t in _TOOLS]


def _summarize(name: str, result: Dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"{name} failed: {result.get('error', 'unknown error')}"
    for key in ("opened", "result", "label", "saved_at", "cancelled"):
        if key in result:
            return f"{name}: {result[key]}"
    if "saved" in result:
        return f"Remembered: {result['saved']['fact']}"
    return name.replace("_", " ")


def execute(name: str, arguments: Any) -> str:
    """
    Runs a tool by name with JSON-string (or dict) arguments.
    Always returns a JSON string; never raises.
    """
    tool = _REGISTRY.get(name)
    if tool is None:
        result: Dict[str, Any] = {"ok": False, "error": f"Unknown tool '{name}'."}
        args: Dict[str, Any] = {}
    else:
        try:
            if isinstance(arguments, dict):
                args = arguments
            else:
                args = json.loads(arguments) if arguments and str(arguments).strip() else {}
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as e:
            args = {}
            result = {"ok": False, "error": f"Invalid arguments: {e}"}
        else:
            allowed = set(tool.parameters.get("properties", {}))
            clean_args = {k: v for k, v in args.items() if k in allowed}
            try:
                result = tool.handler(**clean_args)
            except TypeError as e:
                result = {"ok": False, "error": f"Bad arguments for {name}: {e}"}
            except Exception as e:  # tools must never crash the conversation
                result = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    if _action_listener is not None:
        try:
            _action_listener({"tool": name, "args": args, "ok": bool(result.get("ok")),
                              "summary": _summarize(name, result)})
        except Exception:
            pass

    text = json.dumps(result, ensure_ascii=False, default=str)
    return text[:MAX_RESULT_CHARS]
