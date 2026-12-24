"""Intro / recap / credits timestamps from community databases.

TheIntroDB (theintrodb.org) is asked first because it can match on the file's
duration, so a different cut of an episode doesn't get the wrong times. IntroDB
(introdb.app) fills in whatever is missing. Both are free and keyless; only the
IMDb id, season/episode and duration are sent.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from urllib.parse import urlencode

from .http import get_json, log

THEINTRODB = "https://api.theintrodb.org/v4/media"
INTRODB = "https://api.introdb.app/segments"

MIN_LENGTH = 5  # seconds; anything shorter isn't worth a button


@dataclass(frozen=True)
class Segment:
    kind: str      # "intro" | "recap" | "credits"
    start: float
    end: float


def _query(imdb, mtype, season, episode, **extra) -> str:
    query = {"imdb_id": imdb}
    if mtype == "series":
        query.update(season=int(season), episode=int(episode))
    query.update(extra)
    return urlencode(query)


def _from_theintrodb(imdb, mtype, season, episode, duration) -> list[tuple]:
    data = get_json(f"{THEINTRODB}?" + _query(
        imdb, mtype, season, episode, duration_ms=int(duration * 1000)), timeout=8)
    out = []
    for kind in ("intro", "recap", "credits"):
        for seg in data.get(kind) or []:
            start, end = seg.get("start_ms"), seg.get("end_ms")  # null = file start / end
            out.append((kind, (start or 0) / 1000, duration if end is None else end / 1000))
    return out


def _from_introdb(imdb, mtype, season, episode, duration) -> list[tuple]:
    extra = {} if mtype == "series" else {"is_movie": "true"}
    data = get_json(f"{INTRODB}?" + _query(imdb, mtype, season, episode, **extra), timeout=8)
    out = []
    for theirs, kind in (("intro", "intro"), ("recap", "recap"), ("outro", "credits")):
        seg = data.get(theirs)
        if seg and seg.get("start_sec") is not None:
            end = seg.get("end_sec")
            out.append((kind, float(seg["start_sec"]), duration if end is None else float(end)))
    return out


def _plausible(kind, start, end, duration) -> bool:
    """Reject times that can't be right for this file (wrong cut, bad entry)."""
    if start < 0 or end - start < MIN_LENGTH or start >= duration:
        return False
    if kind == "credits":
        return start > duration * 0.5
    return end < duration * 0.5


def fetch(imdb, mtype, season, episode, duration) -> list[Segment]:
    """Segments in play order; [] when nobody has timed this title yet."""
    if not re.fullmatch(r"tt\d{7,8}", imdb or "") or duration <= 0:
        return []
    found: list[Segment] = []
    for source in (_from_theintrodb, _from_introdb):
        have = {s.kind for s in found}
        if {"intro", "credits"} <= have:
            break
        try:
            rows = source(imdb, mtype, season, episode, duration)
        except Exception as exc:  # noqa: BLE001 - 404 = not timed yet; never fatal
            log(f"skip times: {exc}")
            continue
        for kind, start, end in rows:
            if kind not in have and _plausible(kind, start, end, duration):
                found.append(Segment(kind, start, min(end, duration)))
    return sorted(found, key=lambda s: s.start)
