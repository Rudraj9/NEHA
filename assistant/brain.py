"""
assistant/brain.py
------------------
NEHA ka central intelligence aur conversation engine, powered by the official Groq Python SDK.

Features:
- Configurable model using GROQ_MODEL (default: llama-3.3-70b-versatile).
- Session conversation history in memory with bounded recent turns.
- System prompt preservation for personality and behavioral boundaries.
- Graceful error handling for authentication, rate limits, timeouts, and network issues.
- Clean isolation: Failed requests never leave incomplete turns in conversation history.
- Reset support via clear_history().
- Tool calling ("abilities"): the model can call the safe tools in assistant/tools.py
  for up to MAX_TOOL_ROUNDS rounds before giving its final answer.
- Long-term memory (assistant/memory.py) is injected into the system prompt.
"""

import json
import os
from typing import Any, List, Dict, Optional, Tuple
from dotenv import load_dotenv

# Official Groq SDK imports
from groq import (
    Groq,
    APIConnectionError,
    APIStatusError,
    BadRequestError,
    RateLimitError,
    AuthenticationError,
    NotFoundError,
)

from .personality import build_system_prompt
from . import memory
from . import tools

# Load environment variables from local .env file (if present)
load_dotenv()

# Configuration constants
DEFAULT_MODEL: str = "llama-3.3-70b-versatile"
DEFAULT_TIMEOUT: float = 30.0  # seconds
DEFAULT_MAX_RETRIES: int = 2
DEFAULT_MAX_TURNS: int = 10  # 10 turns = 10 user + 10 assistant messages
MAX_TOOL_ROUNDS: int = 5  # max model<->tool round trips per user message

# In-memory session history (list of role/content dicts)
# System prompt is prepended dynamically so it is always preserved.
_conversation_history: List[Dict[str, str]] = []

# Optional custom client for testing/mocking
_custom_client: Optional[Any] = None


def get_configured_model() -> str:
    """Returns the configured model name from environment or default."""
    return os.environ.get("GROQ_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def tools_enabled() -> bool:
    """Tools are on unless NEHA_TOOLS_ENABLED is set to false/0/no."""
    return os.environ.get("NEHA_TOOLS_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")


def get_max_turns() -> int:
    """Returns the maximum conversation turns to keep in memory."""
    try:
        val = int(os.environ.get("MAX_CONVERSATION_TURNS", str(DEFAULT_MAX_TURNS)))
        return max(1, val)
    except ValueError:
        return DEFAULT_MAX_TURNS


def set_client(client: Optional[Any]) -> None:
    """Sets a custom/mock client (primarily used for automated verification)."""
    global _custom_client
    _custom_client = client


def get_client() -> Groq:
    """
    Initializes and returns the Groq client.
    Uses custom client if provided, otherwise creates official Groq client.
    """
    if _custom_client is not None:
        return _custom_client

    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    return Groq(
        api_key=api_key,
        timeout=DEFAULT_TIMEOUT,
        max_retries=DEFAULT_MAX_RETRIES,
    )


def validate_credentials() -> Tuple[bool, str]:
    """
    Checks if a valid-looking GROQ_API_KEY is present in the environment.

    Returns:
        (is_valid, message): Boolean flag and guidance string.
    """
    api_key = os.environ.get("GROQ_API_KEY", "").strip()

    if not api_key:
        return False, (
            "GROQ_API_KEY environment variable nahi mili!\n"
            "Kaise configure karein:\n"
            "  1. Groq Console se free API key lein: https://console.groq.com/keys\n"
            "  2. Project folder mein '.env' file banayein (.env.example ko copy karke):\n"
            "     Copy-Item .env.example .env\n"
            "  3. '.env' file ke andar GROQ_API_KEY=gsk_your_key_here likhein.\n"
            "Dhyan rahe: Apni real key chat mein na daalein aur Git par commit na karein!"
        )

    if "your_groq_api_key_here" in api_key.lower():
        return False, (
            "GROQ_API_KEY abhi bhi placeholder value par set hai!\n"
            "Kripya '.env' file kholein aur 'gsk_your_groq_api_key_here' ki jagah apni\n"
            "actual Groq API key (https://console.groq.com/keys) daalein."
        )

    return True, "Credentials found."


def clear_history() -> None:
    """Resets all conversation turns while retaining system prompt."""
    global _conversation_history
    _conversation_history.clear()


def get_history() -> List[Dict[str, str]]:
    """Returns a copy of the current conversation history turns."""
    return list(_conversation_history)


def _trim_history() -> None:
    """Ensures conversation history does not exceed MAX_CONVERSATION_TURNS pairs."""
    global _conversation_history
    max_messages = get_max_turns() * 2  # user + assistant pair per turn
    if len(_conversation_history) > max_messages:
        _conversation_history = _conversation_history[-max_messages:]


def _tool_calls_of(msg: Any) -> List[Any]:
    """Returns the tool calls of a completion message (robust to mocks / None)."""
    calls = getattr(msg, "tool_calls", None)
    return list(calls) if isinstance(calls, (list, tuple)) else []


def get_reasoning_effort() -> Optional[str]:
    """
    Reasoning effort for reasoning models (Groq gpt-oss). 'low' keeps voice replies
    fast and saves tokens on the free tier. Override with GROQ_REASONING_EFFORT
    (low/medium/high, or 'off' to never send the parameter).
    """
    value = os.environ.get("GROQ_REASONING_EFFORT", "low").strip().lower()
    if value in ("", "off", "none", "default"):
        return None
    return value if "gpt-oss" in get_configured_model() else None


def _fallback_reply(tool_results: List[Tuple[str, Dict[str, Any]]]) -> str:
    """Builds a short confirmation when the model ran tools but returned no text."""
    if not tool_results:
        return ""
    name, result = tool_results[-1]
    if result.get("ok"):
        detail = next((str(result[k]) for k in ("opened", "result", "label", "cancelled") if k in result), "")
        return f"Ho gaya, Rocky{': ' + detail if detail else '.'}"
    return f"Maaf kijiye Rocky, yeh nahi ho paya: {result.get('error', name)}"


def _is_tool_use_failure(err: Exception) -> bool:
    """Groq returns 400 'tool_use_failed' when the model emits a malformed tool call."""
    text = str(getattr(err, "body", "") or "") + " " + str(err)
    return "tool_use_failed" in text or "failed to call a function" in text.lower()


def _run_completion_loop(client: Any, model_name: str, messages: List[Dict[str, Any]]) -> str:
    """
    Calls the model, executing any requested tools and feeding results back,
    until the model produces a final text answer (or MAX_TOOL_ROUNDS is hit).
    """
    use_tools = tools_enabled()
    tool_results: List[Tuple[str, Dict[str, Any]]] = []
    effort = get_reasoning_effort()
    for _round in range(MAX_TOOL_ROUNDS + 1):
        kwargs: Dict[str, Any] = {"model": model_name, "messages": messages}
        if effort:
            kwargs["reasoning_effort"] = effort
        offer_tools = use_tools and _round < MAX_TOOL_ROUNDS
        if offer_tools:
            kwargs["tools"] = tools.get_tool_schemas()
            kwargs["tool_choice"] = "auto"

        try:
            completion = client.chat.completions.create(**kwargs)
        except BadRequestError as err:
            if offer_tools and _is_tool_use_failure(err):
                # Model produced a broken tool call: answer without tools instead.
                use_tools = False
                continue
            raise

        msg = completion.choices[0].message
        calls = _tool_calls_of(msg) if offer_tools else []
        if not calls:
            text = (msg.content or "").strip()
            return text or _fallback_reply(tool_results)

        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {"id": c.id, "type": "function",
                 "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                for c in calls
            ],
        })
        for c in calls:
            result_json = tools.execute(c.function.name, c.function.arguments)
            try:
                tool_results.append((c.function.name, json.loads(result_json)))
            except ValueError:
                pass
            messages.append({
                "role": "tool",
                "tool_call_id": c.id,
                "content": result_json,
            })
    return _fallback_reply(tool_results)


def get_response(message: str) -> str:
    """
    Sends the user message along with session history to Groq and returns the response.

    Guarantees:
    - System prompt (with live time + long-term memory) is always first.
    - Sends recent conversation history for multi-turn context.
    - The model may call tools; only the final answer text is stored in history.
    - Bounded history (trims oldest turns when limit is reached).
    - If the API call fails, the turn is NOT added to history (no corrupt/half turns).
    - Clear, friendly error messages without sensitive credential leakage.
    """
    clean_message = message.strip()
    if not clean_message:
        return ""

    # Construct messages payload: System prompt + historical turns + new user message
    messages_payload: List[Dict[str, Any]] = [
        {"role": "system", "content": build_system_prompt(memory.format_for_prompt())}
    ]
    messages_payload.extend(_conversation_history)
    messages_payload.append({"role": "user", "content": clean_message})

    model_name = get_configured_model()

    try:
        client = get_client()
        reply_clean = _run_completion_loop(client, model_name, messages_payload)

        # SUCCESS: Only now commit the complete turn to session history
        _conversation_history.append({"role": "user", "content": clean_message})
        _conversation_history.append({"role": "assistant", "content": reply_clean})
        _trim_history()

        return reply_clean

    except AuthenticationError:
        # Invalid API Key or Unauthorized
        return (
            "[Authentication Error]: Groq API key invalid ya unauthorized hai.\n"
            "Kripya apni key verify karein: https://console.groq.com/keys\n"
            "Aur '.env' file mein GROQ_API_KEY check karein."
        )

    except RateLimitError:
        # Rate limit hit (RPM / TPM exceeded)
        return (
            "[Rate Limit Notice]: Groq API ki rate limit reach ho gayi hai.\n"
            "Kripya kuch seconds wait karein aur dobara apna message bhejein."
        )

    except NotFoundError:
        # Model not found or deprecated
        return (
            f"[Model Error]: Configured model '{model_name}' Groq par nahi mila ya unavailable hai.\n"
            "Kripya '.env' mein GROQ_MODEL ko check karein (e.g., llama-3.3-70b-versatile ya llama-3.1-8b-instant)."
        )

    except APIConnectionError:
        # Network unreachable, DNS failure, or request timeout
        return (
            "[Network/Timeout Error]: Groq server se connect nahi ho paya ya request timeout ho gayi.\n"
            "Kripya apna internet connection check karein aur dobara try karein."
        )

    except APIStatusError as e:
        # HTTP status code errors (4xx / 5xx)
        return (
            f"[API Error]: Groq service ne error return kiya (Status {e.status_code}).\n"
            "Kripya thodi der baad dobara koshish karein."
        )

    except Exception as e:
        # Unexpected errors (without leaking sensitive data)
        return (
            f"[Unexpected Error]: Ek unexpected issue aaya: {type(e).__name__}.\n"
            "Aap naya message bhej kar dobara try kar sakte hain."
        )


ERROR_PREFIXES: Tuple[str, ...] = (
    "[Authentication Error]",
    "[Rate Limit Notice]",
    "[Model Error]",
    "[Network/Timeout Error]",
    "[API Error]",
    "[Unexpected Error]",
)


_SPOKEN_ERROR_NOTICES: Dict[str, str] = {
    "[Rate Limit Notice]": "Rocky, Groq ki free limit abhi full hai. Bas das-pandrah second ruko, phir dobara bolo.",
    "[Network/Timeout Error]": "Rocky, internet connection mein problem lag rahi hai. Please check karo.",
    "[Authentication Error]": "Rocky, Groq API key mein problem hai. Screen pe details dekho.",
}


def spoken_notice_for_error(response: str) -> str:
    """
    Short, FIXED sentence to speak when a reply is an error, so NEHA never goes
    silent. The raw error text itself is never spoken (it may contain details).
    """
    trimmed = (response or "").strip()
    for prefix, notice in _SPOKEN_ERROR_NOTICES.items():
        if trimmed.startswith(prefix):
            return notice
    return "Maaf kijiye Rocky, kuch gadbad ho gayi. Details screen pe hain."


def is_error_response(response: str) -> bool:
    """
    Checks if a response string represents an error or failure notice.
    Used to prevent speaking errors or secret-containing messages aloud.
    """
    if not response:
        return True
    trimmed = response.strip()
    return any(trimmed.startswith(prefix) for prefix in ERROR_PREFIXES)

