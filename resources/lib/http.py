"""JSON-over-HTTPS with DNS-over-HTTPS (DoH) resolution.

Why DoH: some ISPs (e.g. Jio/Airtel in India) DNS-poison metadata hosts, handing
back a dead IP so requests hang. We bypass the system resolver entirely — resolve every
hostname via encrypted DoH to a well-known resolver IP (no system DNS needed for
the resolver itself), then connect straight to the real IP with correct SNI and
full certificate validation. This makes the addon work behind ISP DNS blocks
with zero network configuration.
"""

from __future__ import annotations
import http.client
import json
import os
import socket
import ssl
import time
import urllib.parse

from . import config

try:
    import xbmc

    def log(message: str) -> None:
        xbmc.log(f"[Torus] {message}", xbmc.LOGINFO)

except Exception:

    def log(message: str) -> None:
        print(f"[Torus] {message}")


class HttpError(Exception):
    """Raised when a request fails or returns a non-2xx status."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _safe(url: str) -> str:
    """Host only. Provider and TorBox URLs carry the account token in their path
    or query, and error messages end up in kodi.log, which people post publicly."""
    return urllib.parse.urlsplit(url).hostname or "?"


USER_AGENT = "Torus/0.1 (Kodi)"

# DoH resolvers reached by fixed anycast IP (so they need no system DNS), each
# with the SNI/host used for TLS validation and its query path.
_DOH_RESOLVERS = [
    ("cloudflare-dns.com", "1.1.1.1", "/dns-query"),
    ("dns.google", "8.8.8.8", "/resolve"),
]

_SSL_CTX = ssl.create_default_context()


def default_headers(extra: dict | None = None) -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if extra:
        headers.update(extra)
    return headers


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection to a specific IP while keeping SNI/cert = the real host."""

    def __init__(self, sni_host: str, ip: str, timeout: int):
        super().__init__(sni_host, 443, timeout=timeout, context=_SSL_CTX)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        # self.host is the SNI host passed to super().__init__ -> correct SNI + cert check.
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


# --- DoH resolution with a small on-disk cache -----------------------------
def _dns_cache_path() -> str:
    return os.path.join(config.profile_dir(), "dns_cache.json")


def _load_dns_cache() -> dict:
    try:
        with open(_dns_cache_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_dns_cache(cache: dict) -> None:
    try:
        with open(_dns_cache_path(), "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
    except Exception:
        pass


def _doh_query(name: str) -> list:
    for sni, ip, path in _DOH_RESOLVERS:
        conn = None
        try:
            conn = _PinnedHTTPSConnection(sni, ip, 8)
            conn.request(
                "GET",
                f"{path}?name={urllib.parse.quote(name)}&type=A",
                headers={"accept": "application/dns-json", "User-Agent": USER_AGENT},
            )
            data = json.loads(conn.getresponse().read().decode("utf-8"))
            ips = [a["data"] for a in data.get("Answer", []) if a.get("type") == 1]
            if ips:
                return ips
        except Exception as exc:  # noqa: BLE001 - try the next resolver
            log(f"DoH via {sni} failed for {name}: {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return []


def resolve(host: str) -> list:
    """Return real IPs for host via DoH (cached ~5 min).

    If DoH hiccups, reuse the last good answer even though it has expired: on an
    ISP that poisons DNS the system resolver would return a dead IP. System DNS is
    only used for a host we have never resolved."""
    cache = _load_dns_cache()
    now = time.time()
    entry = cache.get(host)
    if entry and entry.get("exp", 0) > now and entry.get("ips"):
        return entry["ips"]

    ips = _doh_query(host)
    if ips:
        cache[host] = {"ips": ips, "exp": now + 300}
        _save_dns_cache(cache)
        return ips

    if entry and entry.get("ips"):
        return entry["ips"]

    try:  # DoH unavailable (rare) — fall back to whatever the system returns
        return [socket.gethostbyname(host)]
    except Exception:
        return []


_REDIRECT_STATUS = (301, 302, 303, 307, 308)


def get_json(url: str, params: dict | None = None,
             headers: dict | None = None, timeout: int = 20,
             max_redirects: int = 5) -> dict:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    for _ in range(max_redirects + 1):
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        path = parts.path + (f"?{parts.query}" if parts.query else "")

        ips = resolve(host)
        if not ips:
            raise HttpError(f"Could not resolve {host}")

        redirect_to = None
        last_error = None
        for ip in ips:
            conn = None
            try:
                conn = _PinnedHTTPSConnection(host, ip, timeout)
                conn.request("GET", path, headers=default_headers(headers))
                response = conn.getresponse()
                if response.status in _REDIRECT_STATUS:
                    location = response.getheader("Location")
                    response.read()
                    if not location:
                        raise HttpError(f"redirect without Location from {_safe(url)}")
                    # urljoin handles both absolute and relative Location values.
                    redirect_to = urllib.parse.urljoin(url, location)
                    break
                body = response.read().decode("utf-8")
                if response.status >= 400:
                    raise HttpError(f"HTTP {response.status} from {_safe(url)}",
                                    response.status)
                return json.loads(body)
            except HttpError:
                raise
            except Exception as exc:  # noqa: BLE001 - try the next IP
                last_error = exc
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        if redirect_to:
            url = redirect_to
            continue
        raise HttpError(f"Request to {_safe(url)} failed: {type(last_error).__name__}")

    raise HttpError(f"Too many redirects from {_safe(url)}")


# --- stream check ----------------------------------------------------------
# When a provider can't open a file it often answers 200 with a short "failed"
# clip instead of an error. No real movie or episode is this small.
_MIN_VIDEO_BYTES = 10 * 1024 * 1024


def _classify(status: int, content_type: str, content_range: str, content_length: str) -> str:
    if status == 429:
        return "unknown"  # busy, not broken
    if status not in (200, 206):
        return "dead"
    if content_type.lower().startswith(("text/", "application/json")):
        return "dead"
    size = content_range.rsplit("/", 1)[-1] if content_range else (
        content_length if status == 200 else "")
    if size.isdigit() and int(size) < _MIN_VIDEO_BYTES:
        return "dead"
    return "ok"


def probe(url: str, budget: float = 10) -> str:
    """Check that a stream URL opens, without downloading it.

    "ok"      - it answers with a video
    "dead"    - it answers with an error, a web page or a provider's error clip
    "unknown" - no verdict in time (or not https); the player may still manage
    """
    deadline = time.monotonic() + budget
    try:
        for _ in range(6):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.port not in (None, 443):
                return "unknown"
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            response = conn = None
            for ip in resolve(parts.hostname)[:2]:
                left = deadline - time.monotonic()
                if left <= 0:
                    return "unknown"
                conn = _PinnedHTTPSConnection(parts.hostname, ip, left)
                try:
                    conn.request("GET", path, headers={
                        "User-Agent": USER_AGENT, "Accept": "*/*", "Range": "bytes=0-1"})
                    response = conn.getresponse()
                    break
                except Exception:  # noqa: BLE001 - try the next IP
                    conn.close()
            if response is None:
                return "unknown"
            try:
                if response.status in _REDIRECT_STATUS:
                    location = response.getheader("Location")
                    if not location:
                        return "dead"
                    url = urllib.parse.urljoin(url, location)
                    continue
                return _classify(response.status, response.getheader("Content-Type") or "",
                                 response.getheader("Content-Range") or "",
                                 response.getheader("Content-Length") or "")
            finally:
                conn.close()
        return "dead"  # redirect loop
    except Exception as exc:  # noqa: BLE001 - a check must never block playback
        log(f"stream check failed: {type(exc).__name__}")
        return "unknown"
