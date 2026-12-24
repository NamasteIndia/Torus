"""Sources for the NEXT episode, looked up while the current one still plays.

Without this, everything needed to start the next episode (provider search,
stream resolution) happens in the few seconds after the credits, so one slow or
failing request shows up as "not found" or a timeout. The service fills this
shortly before the end; play() uses it when Kodi advances.

Holds one episode only. URLs are the providers' resolve links, which ask TorBox
for a new CDN link each time they are opened.
"""
from __future__ import annotations
import dataclasses
import hashlib
import json
import os
import time

from . import config
from .providers.base import Stream

FRESH = 30 * 60       # use directly, no new search needed
STALE = 6 * 60 * 60   # use only if a new search fails


def _path() -> str:
    return os.path.join(config.profile_dir(), "next_sources.json")


def _key(imdb, season, episode) -> str:
    # Includes the account and provider so relinking or switching invalidates it.
    account = hashlib.sha256(config.torbox_token().encode()).hexdigest()[:12]
    return f"{imdb}:{int(season or 0)}:{int(episode or 0)}:{config.provider()}:{account}"


def save(imdb, season, episode, streams: list[Stream]) -> None:
    data = {"key": _key(imdb, season, episode), "at": time.time(),
            "streams": [dataclasses.asdict(s) for s in streams]}
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, _path())


def load(imdb, season, episode, max_age: float) -> list[Stream]:
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        if data["key"] != _key(imdb, season, episode):
            return []
        if not 0 <= time.time() - data["at"] <= max_age:
            return []
        return [Stream(**s) for s in data["streams"]]
    except Exception:  # noqa: BLE001 - missing or unreadable cache is just a miss
        return []


def clear() -> None:
    try:
        os.remove(_path())
    except OSError:
        pass
