"""Work out which movie or episode a TorBox Cloud file is, from its name.

Skip times, the next episode and Continue Watching all need an IMDb id, and a
cloud file only has a file name. The name is parsed for title / year / SxxEyy and
looked up on Cinemeta. Only an exact title match counts: a wrong guess would
bring wrong skip times and a wrong resume point, which is worse than none.
"""
from __future__ import annotations
import re
import unicodedata
from dataclasses import dataclass

from . import cinemeta, db
from .http import log

VIDEO = re.compile(r"\.(mkv|mp4|m4v|avi|ts|m2ts|mov|wmv|webm)$", re.IGNORECASE)
_SAMPLE = re.compile(r"\b(sample|trailer)\b", re.IGNORECASE)

_SXXEYY = re.compile(r"\bs(\d{1,2})[ ._-]*e(\d{1,3})|\b(\d{1,2})x(\d{2,3})\b", re.IGNORECASE)
_BARE_EPISODE = re.compile(r"\b(?:episode|ep|e)[ ._-]?(\d{1,3})\b", re.IGNORECASE)
_DASH_EPISODE = re.compile(r" - (\d{1,3})(?:v\d)?(?=\s*[\[( ]|$)")  # "Show - 05 [1080p]"
_SEASON = re.compile(r"\b(?:season[ ._-]?|s)(\d{1,2})\b", re.IGNORECASE)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_QUALITY = re.compile(r"\b(2160p|1080p|720p|480p|4k|uhd|bluray|web[ -]?dl|webrip|remux|complete)\b",
                      re.IGNORECASE)
_JUNK_PREFIX = re.compile(r"^\s*(?:www\.\S+\s*-?\s*|\[[^\]]*\]\s*)+", re.IGNORECASE)


@dataclass(frozen=True)
class Parsed:
    title: str
    year: int = 0
    season: int = 0
    episode: int = 0


def is_video(file: dict) -> bool:
    name = file.get("short_name") or file.get("name") or ""
    return bool(VIDEO.search(name)) and not _SAMPLE.search(name)


def _clean(text: str) -> str:
    text = VIDEO.sub("", _JUNK_PREFIX.sub("", text))
    return re.sub(r"[._]+", " ", text).strip()


def _title_year(text: str) -> tuple[str, int]:
    """Split "Title 2021" / "Title (2021) 1080p ..." into title and year."""
    quality = _QUALITY.search(text)
    if quality and quality.start() > 0:
        text = text[:quality.start()]
    # The last year that isn't at the very start: "1917 2019", "2012 2009".
    years = [m for m in _YEAR.finditer(text) if text[:m.start()].strip(" ([-")]
    if years:
        return text[:years[-1].start()].strip(" ([-"), int(years[-1].group())
    return text.strip(" ([-"), 0


def parse(path: str, folder: str = "", main_file: bool = True) -> Parsed | None:
    """`path` is TorBox's file name (may include folders), `folder` the torrent's
    name. `main_file` is False for the smaller files of a multi-video torrent:
    without a title of their own those are extras, not the movie."""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if not parts:
        return None
    name = _clean(parts[-1])
    parents = [_clean(p) for p in reversed(parts[:-1])] + ([_clean(folder)] if folder else [])

    season = episode = 0
    before = ""
    match = _SXXEYY.search(name)
    if match:
        season, episode = (int(g) for g in match.groups() if g is not None)
        before = name[:match.start()]
    else:
        match = _DASH_EPISODE.search(name) or _BARE_EPISODE.search(name)
        if match:
            episode = int(match.group(1))
            before = name[:match.start()]
            found = next((m for m in map(_SEASON.search, [before] + parents) if m), None)
            season = int(found.group(1)) if found else 1
            before = _SEASON.sub("", before)

    if episode:
        title, year = _title_year(before)
        if not title:  # "S01E02.mkv": the show's name is on a folder
            for parent in parents:
                cut = _SXXEYY.search(parent) or _SEASON.search(parent)
                title, year = _title_year(parent[:cut.start()] if cut else parent)
                if title:
                    break
        return Parsed(title, year, season, episode) if title and season else None

    title, year = _title_year(name)
    if title and (year or _QUALITY.search(name)):
        return Parsed(title, year)
    if main_file:
        for parent in parents:
            title, year = _title_year(parent)
            if title and year:
                return Parsed(title, year)
    return None


def _key(title: str) -> str:
    text = unicodedata.normalize("NFKD", title.replace("&", " and "))
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in text if not unicodedata.combining(c)).lower())


def _lookup(parsed: Parsed, mtype: str) -> str:
    titles = [parsed.title]
    country = re.sub(r"\s+\(?(?:us|uk|au|nz)\)?$", "", parsed.title, flags=re.IGNORECASE)
    if country != parsed.title:  # "The Office US"
        titles.append(country)
    for title in titles:
        exact = [m for m in cinemeta.catalog(mtype, "top", search=title, timeout=8)
                 if _key(m.get("name", "")) == _key(title)
                 and str(m.get("id") or "").startswith("tt")]
        if parsed.year:
            def off(m):
                start = re.match(r"\d{4}", str(m.get("releaseInfo") or ""))
                return abs(int(start.group()) - parsed.year) if start else 99
            exact = sorted((m for m in exact if off(m) <= 1), key=off)
        if exact:
            return exact[0]["id"]
    return ""


def identify(path: str, folder: str = "", main_file: bool = True) -> dict | None:
    """{imdb, mtype, season, episode} for a cloud file, or None if unsure."""
    parsed = parse(path, folder, main_file)
    if not parsed or not _key(parsed.title):
        return None
    mtype = "series" if parsed.episode else "movie"
    key = f"{mtype}:{_key(parsed.title)}:{parsed.year}"
    imdb = db.cloud_title(key)
    if not imdb:
        try:
            imdb = _lookup(parsed, mtype)
        except Exception as exc:  # noqa: BLE001 - playback goes on without it
            log(f"cloud title lookup failed: {exc}")
            return None
        if not imdb:
            log("cloud file not recognised")
            return None
        db.set_cloud_title(key, imdb)
    return {"imdb": imdb, "mtype": mtype, "season": parsed.season, "episode": parsed.episode}


def find_next(torrents: list[dict], torrent_id, file_id, season: int, episode: int) -> dict | None:
    """The cloud file holding the next episode: {torrent_id, file_id, name, folder}.

    Looks in the same torrent first, then through the rest of the library for the
    same show (people often add episodes one at a time)."""
    def entry(t, f):
        return {"torrent_id": t.get("id"), "file_id": f.get("id"),
                "name": f.get("name") or f.get("short_name") or "", "folder": t.get("name") or ""}

    mine = next((t for t in torrents if str(t.get("id")) == str(torrent_id)), None)
    current = next((f for f in (mine or {}).get("files") or []
                    if str(f.get("id")) == str(file_id)), None)
    if not current:
        return None
    here = entry(mine, current)
    this = parse(here["name"], here["folder"])
    if not this or not this.episode:
        return None
    best = None
    for torrent in [mine] + [t for t in torrents if t is not mine]:
        for file in torrent.get("files") or []:
            if not is_video(file):
                continue
            item = entry(torrent, file)
            other = parse(item["name"], item["folder"])
            if not other or not other.episode or _key(other.title) != _key(this.title):
                continue
            where = (other.season, other.episode)
            # Straight on, or the start of the next season. Never jump a gap.
            if where in ((season, episode + 1), (season + 1, 1)):
                rank = (where, torrent is not mine)
                if best is None or rank < best[0]:
                    best = (rank, item)
    return best[1] if best else None
