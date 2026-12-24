"""TorBox cloud library — your own files already on TorBox.

A fallback for when the indexers don't have something: browse what you've added
to your TorBox account and play it directly. Uses the main TorBox API with the
linked device-code token (Bearer). Playback links come from requestdl.
"""
from __future__ import annotations
from urllib.parse import urlencode

from . import config
from .http import HttpError, get_json

API = "https://api.torbox.app/v1/api"


def _bearer() -> dict:
    return {"Authorization": f"Bearer {config.torbox_token()}"}


def mylist() -> list[dict]:
    """The user's TorBox torrents, each carrying a `files` list."""
    try:
        data = get_json(f"{API}/torrents/mylist?bypass_cache=true",
                        headers=_bearer(), timeout=30).get("data")
    except Exception:  # noqa: BLE001 - network/API best-effort; caller shows empty
        return []
    return data if isinstance(data, list) else []


def get_torrent(torrent_id) -> dict | None:
    for torrent in mylist():
        if str(torrent.get("id")) == str(torrent_id):
            return torrent
    return None


def files(torrent: dict) -> list[dict]:
    """All files in a torrent — no filtering, so nothing you own is ever hidden."""
    return torrent.get("files") or []


def request_link(torrent_id, file_id) -> str:
    """A directly-playable URL for one file in a TorBox torrent, or "" on failure.

    Tries the documented token-as-query auth first, then Bearer — so it works
    whichever the linked token expects.
    """
    token = config.torbox_token()
    base = f"{API}/torrents/requestdl?torrent_id={torrent_id}&file_id={file_id}"
    for url, headers in ((f"{base}&token={token}", None), (base, _bearer())):
        try:
            data = get_json(url, headers=headers).get("data")
            if isinstance(data, str) and data:
                return data
        except Exception:  # noqa: BLE001 - try the next auth style
            continue
    return ""


def stream_link(torrent_id, file_id) -> str:
    """The URL to hand to the player for one cloud file, or "" on failure.

    A plain requestdl link is a temporary CDN URL: TorBox only guarantees it for
    about 3 hours, so a long pause followed by a seek or reconnect can fail. The
    documented alternative is the permalink, the requestdl URL with redirect=true,
    which issues a fresh CDN link on every open. We request a plain link first
    purely to check that TorBox accepts the token and the file exists.
    """
    query = {"token": config.torbox_token(), "torrent_id": torrent_id, "file_id": file_id}
    try:
        if get_json(f"{API}/torrents/requestdl?{urlencode(query)}").get("data"):
            return f"{API}/torrents/requestdl?{urlencode({**query, 'redirect': 'true'})}"
    except Exception:  # noqa: BLE001 - fall through to the other auth style
        pass
    return request_link(torrent_id, file_id)


def link_rejected() -> bool:
    """True only when TorBox itself says the stored login is no longer valid."""
    try:
        get_json(f"{API}/user/me", headers=_bearer(), timeout=8)
    except HttpError as exc:
        return exc.status in (401, 403)
    except Exception:  # noqa: BLE001
        pass
    return False
