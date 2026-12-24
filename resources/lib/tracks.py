"""Pick the audio and subtitle track inside a file, by language.

Pure selection logic over the stream lists Kodi's JSON-RPC returns; the service
does the talking. Every function returns None for "leave things as they are".
"""
from __future__ import annotations
import re

_ENGLISH = {"en", "eng", "english"}
_SDH = re.compile(r"\b(sdh|cc|closed captions?|hearing|hoh|hi)\b", re.IGNORECASE)
_PARTIAL = re.compile(r"\b(forced|signs?|songs?|commentary|foreign parts?)\b", re.IGNORECASE)
_NOT_MAIN = re.compile(r"\b(commentary|descriptive|description|described|isolated)\b", re.IGNORECASE)


def _english(stream) -> bool:
    language = (stream.get("language") or "").lower()
    if language and language not in ("und", "unk"):
        return language.split("-")[0].split("_")[0] in _ENGLISH
    return bool(re.search(r"\benglish\b|\beng\b", stream.get("name") or "", re.IGNORECASE))


def _main_audio(stream) -> bool:
    return not (stream.get("isimpaired") or _NOT_MAIN.search(stream.get("name") or ""))


def pick_audio(streams, current) -> int | None:
    """Index of the main English track, or None if one is already playing or the
    file has none."""
    usable = [s for s in streams or [] if _english(s) and _main_audio(s)]
    if not usable or any(s["index"] == (current or {}).get("index") for s in usable):
        return None
    return max(usable, key=lambda s: (s.get("channels") or 0, -s["index"]))["index"]


def pick_subtitle(streams, want_sdh: bool) -> int | None:
    """Index of the English track to show. Falls back to the other full English
    kind (SDH or regular); forced / signs / commentary tracks never qualify."""
    full = [s for s in streams or [] if _english(s) and not s.get("isforced")
            and not _PARTIAL.search(s.get("name") or "")]
    if not full:
        return None

    def is_sdh(s):
        return bool(s.get("isimpaired") or _SDH.search(s.get("name") or ""))
    return min(full, key=lambda s: (is_sdh(s) != want_sdh, s["index"]))["index"]
