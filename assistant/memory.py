"""
assistant/memory.py
-------------------
NEHA ki long-term (persistent) memory.

Facts that Rocky asks NEHA to remember are saved to a small local JSON file
(data/memory.json by default) so they survive app restarts. The saved facts are
injected into the system prompt on every request, which is how NEHA "remembers".

- Stored 100% locally. Nothing here is uploaded except as part of the normal
  chat request to the configured LLM.
- Bounded: at most MAX_FACTS facts are kept (oldest dropped first).
- Override the storage folder with NEHA_DATA_DIR.
"""

import json
import os
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

MAX_FACTS: int = 60
MAX_FACT_LENGTH: int = 300

_lock = threading.RLock()
_custom_path: Optional[Path] = None


def get_data_dir() -> Path:
    """Returns (and creates) NEHA's local data folder."""
    env_dir = os.environ.get("NEHA_DATA_DIR", "").strip()
    base = Path(env_dir) if env_dir else Path(__file__).resolve().parent.parent / "data"
    base.mkdir(parents=True, exist_ok=True)
    return base


def set_memory_path(path: Optional[Path]) -> None:
    """Overrides the memory file location (used by tests)."""
    global _custom_path
    _custom_path = Path(path) if path is not None else None


def _memory_path() -> Path:
    return _custom_path if _custom_path is not None else get_data_dir() / "memory.json"


def _load() -> List[Dict[str, object]]:
    path = _memory_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [f for f in data if isinstance(f, dict) and f.get("fact")] if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(facts: List[Dict[str, object]]) -> None:
    path = _memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def list_facts() -> List[Dict[str, object]]:
    """Returns all remembered facts (oldest first)."""
    with _lock:
        return _load()


def add_fact(fact: str) -> Dict[str, object]:
    """Saves a new fact. Duplicates (case-insensitive) are not stored twice."""
    clean = " ".join(str(fact).split())[:MAX_FACT_LENGTH]
    if not clean:
        raise ValueError("Empty fact")
    with _lock:
        facts = _load()
        for existing in facts:
            if str(existing["fact"]).lower() == clean.lower():
                return existing
        next_id = max((int(f.get("id", 0)) for f in facts), default=0) + 1
        entry = {"id": next_id, "fact": clean, "saved": time.strftime("%Y-%m-%d %H:%M")}
        facts.append(entry)
        facts = facts[-MAX_FACTS:]
        _save(facts)
        return entry


def forget(query: str) -> List[Dict[str, object]]:
    """
    Removes facts matching `query`: either an exact id ("3") or a text
    substring (case-insensitive). Returns the removed facts.
    """
    q = str(query).strip().lower()
    if not q:
        return []
    with _lock:
        facts = _load()
        if q.isdigit():
            removed = [f for f in facts if str(f.get("id")) == q]
        else:
            removed = [f for f in facts if q in str(f["fact"]).lower()]
        if removed:
            _save([f for f in facts if f not in removed])
        return removed


def clear_all() -> None:
    with _lock:
        _save([])


def format_for_prompt() -> str:
    """Formats remembered facts for inclusion in the system prompt."""
    facts = list_facts()
    if not facts:
        return ""
    lines = [f"- [{f['id']}] {f['fact']}" for f in facts]
    return "Long-term memory (facts Rocky asked you to remember):\n" + "\n".join(lines)
