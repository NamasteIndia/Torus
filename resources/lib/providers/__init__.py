"""Provider factory + a parallel merging provider.

The default queries Comet and Torrentio concurrently and merges their results,
deduped by release filename. This both widens coverage and is resilient: if one
host is slow or down, the other's results still come through.
"""

from __future__ import annotations
import concurrent.futures
import re
import time

from .. import config
from ..http import log
from .base import Provider, Stream
from .comet import CometProvider
from .torrentio import TorrentioProvider


def _dedup_key(stream: Stream) -> str:
    # Infohash is the cryptographic torrent id — the reliable "same release"
    # signal across providers. Fall back to a normalized title, then the url.
    return stream.infohash or re.sub(r"[^a-z0-9]", "", stream.title.lower()) or stream.url


# A source search must never hang on one slow/dead provider (e.g. elfhosted/Comet
# stalling): return as soon as the FASTEST provider answers, then allow only a
# short grace for the rest. The whole search is hard-capped either way.
SEARCH_TIMEOUT = 12    # give up entirely if not even one provider has answered
STRAGGLER_GRACE = 3    # after the first answers, wait at most this long for others


class MergedProvider(Provider):
    """Query several providers concurrently; merge + dedup; tolerate failures.

    Crucially, a stalled provider can't hold up the ones that already answered:
    we wait for the first to return, give the rest a brief grace, then move on
    with whatever we have. That's the whole point of running several providers —
    if one is down, the others still work, with no user-visible delay."""

    def __init__(self, providers: list[Provider],
                 search_timeout: float = SEARCH_TIMEOUT,
                 straggler_grace: float = STRAGGLER_GRACE):
        self.providers = providers
        self.search_timeout = search_timeout
        self.straggler_grace = straggler_grace
        self.failed = False  # did any provider error or time out in the last search?

    def _collect(self, future, provider, results) -> bool:
        """Store one finished provider's streams; True if it found any."""
        try:
            results[provider] = future.result()
        except Exception as exc:  # noqa: BLE001 - one provider down != failure
            log(f"provider {provider.__class__.__name__} failed: {exc}")
            results[provider] = []
            self.failed = True
        return bool(results[provider])

    def search(self, imdb_id, media_type, season=None, episode=None) -> list[Stream]:
        self.failed = False
        results: dict[Provider, list[Stream]] = {}
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(self.providers))
        try:
            futures = {
                pool.submit(provider.search, imdb_id, media_type, season, episode): provider
                for provider in self.providers
            }
            # Wait for the first provider that actually FOUND something, then give
            # the rest a short grace. A provider that errors or comes back empty
            # must not start that clock: it used to, so one provider failing fast
            # cut the healthy one off after 3 seconds ("No cached sources found").
            deadline = time.monotonic() + self.search_timeout
            waiting = set(futures)
            while waiting:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                done, waiting = concurrent.futures.wait(
                    waiting, timeout=left, return_when=concurrent.futures.FIRST_COMPLETED)
                if any(self._collect(f, futures[f], results) for f in done) and waiting:
                    done, waiting = concurrent.futures.wait(
                        waiting, timeout=min(self.straggler_grace,
                                             max(0, deadline - time.monotonic())))
                    for future in done:
                        self._collect(future, futures[future], results)
                    break
            for future in waiting:
                self.failed = True
                log(f"provider {futures[future].__class__.__name__} too slow - "
                    "skipped so it can't block the others")
        finally:
            # Don't block on a still-running (stalled) provider request; let its
            # thread finish in the background — we already have our results.
            pool.shutdown(wait=False)

        merged, seen = [], set()
        for provider in self.providers:  # stable order (Torrentio first)
            for stream in results.get(provider, []):
                key = _dedup_key(stream)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(stream)
        return merged


def get_provider() -> Provider:
    key = config.torbox_token()
    name = config.provider()
    if name == "comet":
        return CometProvider(key)
    if name == "torrentio":
        return TorrentioProvider(key)
    # Default: merge both for coverage + resilience. Torrentio FIRST so that when
    # the same torrent (matched by infohash) comes from both, we keep Torrentio's
    # URL — it redirects straight to the TorBox CDN, whereas Comet proxies the
    # bytes through elfhosted, which is frequently slow/timing out.
    return MergedProvider([TorrentioProvider(key), CometProvider(key)])


class SourcesUnreachable(Exception):
    """Nothing found, but only because a provider errored or timed out."""


RETRY_DELAY = 1.5


def find(imdb_id, media_type, season=None, episode=None) -> list[Stream]:
    """Search the configured provider(s), retrying once after a failed lookup.

    [] means the providers answered and have nothing cached. SourcesUnreachable
    means we can't tell, so the caller can say so instead of "not found"."""
    for attempt in range(2):
        if attempt:
            time.sleep(RETRY_DELAY)
        provider = get_provider()
        try:
            streams = provider.search(imdb_id, media_type, season, episode)
            failed = getattr(provider, "failed", False)
        except Exception as exc:  # noqa: BLE001 - single-provider mode raises directly
            log(f"source search failed: {exc}")
            streams, failed = [], True
        if streams or not failed:
            return streams
    raise SourcesUnreachable()
