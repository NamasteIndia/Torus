"""Source ranking — deterministic, home-theater-biased scoring.

Priority order, enforced by weight separation so higher factors never lose to
lower ones:
    resolution  >>  source (REMUX>BluRay>WEB-DL)  >>  release-group tier (TRaSH)
    >>  HDR/Dolby Vision  >>  lossless audio
Junk (CAM/TS) is pushed to the bottom. rank() puts the user's own preferences first.
"""

from __future__ import annotations
import re

from . import config, matching, release_groups
from .providers.base import Stream

_DV = re.compile(r"(?<![a-z])dv(?![a-z])")


def score(stream: Stream) -> int:
    text = f"{stream.raw_name} {stream.raw_description} {stream.title}".lower()
    points = 0

    # resolution — dominant
    if any(k in text for k in ("2160", "4k", "uhd")):
        points += 100000
    elif "1080" in text:
        points += 50000
    elif "720" in text:
        points += 20000
    elif "480" in text:
        points += 8000

    # source
    if "remux" in text:
        points += 6000
    elif "bluray" in text or "blu-ray" in text:
        points += 4000
    elif any(k in text for k in ("web-dl", "webdl", "web dl")):
        points += 2000
    elif "webrip" in text:
        points += 1000

    # release-group tier (TRaSH Guides) — tiebreaker within a quality bracket
    points += release_groups.tier_bonus(stream.title or stream.raw_name)

    # HDR / Dolby Vision
    if "dolby vision" in text or "dovi" in text or _DV.search(text):
        points += 600
    if "hdr10+" in text or "hdr10plus" in text:
        points += 300
    elif "hdr" in text:
        points += 200

    # audio
    if "truehd" in text or "atmos" in text:
        points += 200
    elif any(k in text for k in ("dts-hd", "dtshd", "dts:x", "dtsx")):
        points += 150

    if stream.cached:
        points += 50

    # junk
    if any(bad in text for bad in ("camrip", "hdcam", "telesync", " cam ", " ts ")):
        points -= 100000

    return points


_RESOLUTIONS = ((2160, ("2160", "4k", "uhd")), (1080, ("1080",)), (720, ("720",)), (480, ("480",)))
_SIZE = re.compile(r"([\d.]+)\s*([GMK])B", re.IGNORECASE)
_MARKER = re.compile(r"s\d{1,2}[ ._-]?e\d{1,3}|\bs\d{1,2}\b|\b(?:19|20)\d{2}\b|\b(?:2160|1080|720|480)p",
                     re.IGNORECASE)
_HAS_ENGLISH = re.compile(r"\b(eng|english|multi|dual)\b", re.IGNORECASE)
_OTHER_LANGUAGE = re.compile(
    r"\b(hindi|tamil|telugu|malayalam|kannada|bengali|ita|italian|french|vff|vfq|truefrench|"
    r"german|spanish|castellano|latino|rus|russian|ukr|ukrainian|polish|pldub|portuguese|dublado|"
    r"turkish|korean|japanese|chinese|mandarin|arabic|hungarian|czech)\b", re.IGNORECASE)
_FLAG = re.compile("[\U0001F1E6-\U0001F1FF]{2}")
_ENGLISH_FLAGS = {"\U0001F1EC\U0001F1E7", "\U0001F1FA\U0001F1F8"}  # GB, US


def resolution(stream: Stream) -> int:
    text = f"{stream.quality} {stream.title} {stream.raw_name}".lower()
    return next((p for p, keys in _RESOLUTIONS if any(k in text for k in keys)), 0)


def _size_gb(stream: Stream) -> float:
    match = _SIZE.search(stream.size or "")
    if not match:
        return 0
    try:
        return float(match.group(1)) / {"G": 1, "M": 1024, "K": 1024 ** 2}[match.group(2).upper()]
    except ValueError:
        return 0


def within_limits(stream: Stream) -> bool:
    """Unknown sizes pass: better to try one than to hide it."""
    limit = config.max_size_gb()
    return resolution(stream) <= config.max_resolution() and (
        not limit or _size_gb(stream) <= limit)


def lacks_english(stream: Stream) -> bool:
    """The release says it is in another language and doesn't mention English.

    Only the part after the year / SxxEyy counts, so "The French Dispatch" is
    fine. Unmarked releases are assumed to be English, which is the convention."""
    title = re.sub(r"[._]", " ", stream.title or stream.raw_name)
    marker = _MARKER.search(title)
    tags = title[marker.end():] if marker else ""
    flags = set(_FLAG.findall(stream.raw_description))
    if _HAS_ENGLISH.search(tags) or flags & _ENGLISH_FLAGS \
            or re.search(r"multi|dual", stream.raw_description, re.IGNORECASE):
        return False
    return bool(flags or _OTHER_LANGUAGE.search(tags))


def release_key(stream: Stream) -> str:
    """Identifies "the same kind of release": group + resolution. "" if unknown."""
    group = release_groups.extract_group(stream.title).lower()
    return f"{group}:{resolution(stream)}" if group else ""


def rank(streams: list[Stream], expected: str = "", series: bool = False,
         previous: str = "") -> list[Stream]:
    """Rank best-first. Nothing is ever dropped; these decide the order, in turn:

    1. the release belongs to the `expected` title (so one-click Play can't grab
       a different show; if nothing matches, this has no effect)
    2. it isn't marked as another language only, when English audio is wanted
    3. it is within the resolution and size limits from settings
    4. it is the same kind of release as the `previous` episode
    5. quality score
    """
    english = config.audio_mode() == "english"

    def key(s):
        return (bool(expected) and matching.matches(s.title or s.raw_name, expected, series),
                not (english and lacks_english(s)),
                within_limits(s),
                bool(previous) and release_key(s) == previous,
                score(s))
    return sorted(streams, key=key, reverse=True)
