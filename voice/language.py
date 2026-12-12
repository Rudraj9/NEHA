"""
voice/language.py
-----------------
Lightweight, offline language detection by Unicode script, used to pick the
right Sarvam Bulbul voice language for each reply.

Roman-script text (English / Hinglish) returns None so the configured default
(SARVAM_TTS_LANGUAGE, usually hi-IN) is used.
"""

from typing import Dict, Optional, Tuple

# (start, end) code point range -> Sarvam BCP-47 language code
_SCRIPT_RANGES: Tuple[Tuple[int, int, str], ...] = (
    (0x0900, 0x097F, "hi-IN"),  # Devanagari (Hindi / Marathi)
    (0x0980, 0x09FF, "bn-IN"),  # Bengali
    (0x0A00, 0x0A7F, "pa-IN"),  # Gurmukhi (Punjabi)
    (0x0A80, 0x0AFF, "gu-IN"),  # Gujarati
    (0x0B00, 0x0B7F, "od-IN"),  # Odia
    (0x0B80, 0x0BFF, "ta-IN"),  # Tamil
    (0x0C00, 0x0C7F, "te-IN"),  # Telugu
    (0x0C80, 0x0CFF, "kn-IN"),  # Kannada
    (0x0D00, 0x0D7F, "ml-IN"),  # Malayalam
)

SUPPORTED_SARVAM_LANGUAGES = frozenset(code for _, _, code in _SCRIPT_RANGES) | {"en-IN"}


def detect_indic_language(text: str, min_share: float = 0.2) -> Optional[str]:
    """
    Returns the Sarvam language code of the dominant Indian script in `text`,
    or None when the text is mostly Latin/other script.
    """
    counts: Dict[str, int] = {}
    letters = 0
    for ch in text or "":
        if not ch.isalpha():
            continue
        letters += 1
        cp = ord(ch)
        for start, end, code in _SCRIPT_RANGES:
            if start <= cp <= end:
                counts[code] = counts.get(code, 0) + 1
                break
    if not counts or letters == 0:
        return None
    code, n = max(counts.items(), key=lambda kv: kv[1])
    return code if n / letters >= min_share else None
