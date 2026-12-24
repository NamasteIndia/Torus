"""TorBox Cloud files get the same extras as any other video."""
import json
from urllib.parse import parse_qsl

import pytest

import main
import service
from resources.lib import db, identify
from resources.lib.identify import Parsed


@pytest.mark.parametrize("path,folder,want", [
    ("The.Office.US.S02E05.1080p.WEB-DL-NTb.mkv", "", Parsed("The Office US", 0, 2, 5)),
    ("Show Name S01/Show.Name.2019.S01E02.mkv", "", Parsed("Show Name", 2019, 1, 2)),
    ("Pack/S01E02.mkv", "Breaking.Bad.S01.1080p.BluRay", Parsed("Pack", 0, 1, 2)),
    ("S01E02 - Cat's in the Bag.mkv", "Breaking.Bad.S01.1080p.BluRay", Parsed("Breaking Bad", 0, 1, 2)),
    ("Season 2/Episode 7.mkv", "Fargo (2014) Season 2 Complete", Parsed("Fargo", 2014, 2, 7)),
    ("Lost 3x04 Title.avi", "", Parsed("Lost", 0, 3, 4)),
    ("[Group] Frieren - 05 [1080p].mkv", "", Parsed("Frieren", 0, 1, 5)),
    ("[Group] Spy x Family S2 - 05 [1080p].mkv", "", Parsed("Spy x Family", 0, 2, 5)),
    ("www.Site.org - Dune.Part.Two.2024.2160p.mkv", "", Parsed("Dune Part Two", 2024)),
    ("1917.2019.1080p.mkv", "", Parsed("1917", 2019)),
    ("Blade.Runner.2049.2017.1080p.mkv", "", Parsed("Blade Runner 2049", 2017)),
    ("movie.mkv", "Heat (1995) 1080p", Parsed("Heat", 1995)),
    ("holiday video.mkv", "holiday video.mkv", None)])
def test_parse(path, folder, want):
    assert identify.parse(path, folder) == want


def test_extras_are_not_the_movie():
    assert identify.parse("Behind the scenes.mkv", "Heat (1995) 1080p", main_file=False) is None


@pytest.fixture
def catalog(tmp_profile, monkeypatch):
    calls = []
    metas = {"series": [("tt0386676", "The Office", "2005–2013"), ("tt0290978", "The Office", "2001–2003"),
                        ("tt0903747", "Breaking Bad", "2008–2013")],
             "movie": [("tt1160419", "Dune", "2021"), ("tt0087182", "Dune", "1984"),
                       ("tt4154796", "Marvel's Thing & Co", "2019")]}
    def search(mtype, cat, search=None, **k):
        calls.append(search)
        return [{"id": i, "name": n, "releaseInfo": r} for i, n, r in metas[mtype]]
    monkeypatch.setattr(identify.cinemeta, "catalog", search)
    return calls


@pytest.mark.parametrize("name,imdb", [
    ("The.Office.US.S02E05.mkv", "tt0386676"), ("The.Office.2001.S01E01.mkv", "tt0290978"),
    ("Dune.1984.1080p.mkv", "tt0087182"), ("Marvels.Thing.and.Co.2019.mkv", "tt4154796"),
    ("Dune.Prophecy.S01E01.mkv", None), ("Dune.1999.1080p.mkv", None)])
def test_identify_needs_an_exact_match(catalog, name, imdb):
    found = identify.identify(name)
    assert (found and found["imdb"]) == imdb


def test_a_title_is_looked_up_once(catalog):
    identify.identify("Breaking.Bad.S01E01.mkv")
    assert identify.identify("Breaking.Bad.S01E02.mkv")["episode"] == 2
    assert len(catalog) == 1


def test_identify_survives_an_outage(tmp_profile, monkeypatch):
    def down(*a, **k): raise RuntimeError("x")
    monkeypatch.setattr(identify.cinemeta, "catalog", down)
    assert identify.identify("Breaking.Bad.S01E01.mkv") is None


def _t(tid, name, *files):
    return {"id": tid, "name": name, "files": [
        {"id": i, "name": n, "size": 100} for i, n in enumerate(files)]}


def test_find_next():
    pack = _t(1, "Lost S01", "Lost.S01E02.mkv", "Lost.S01E01.mkv", "sample.Lost.S01E03.mkv", "a.srt")
    single = _t(2, "Lost.S01E03.mkv", "Lost.S01E03.mkv")
    season2 = _t(3, "Lost S02", "Lost.S02E01.mkv")
    other = _t(4, "Fargo", "Fargo.S01E02.mkv")
    lib = [other, season2, single, pack]
    def after(tid, fid, s, e, lib=lib):
        n = identify.find_next(lib, tid, fid, s, e)
        return n and (n["torrent_id"], n["file_id"])
    assert after(1, 1, 1, 1) == (1, 0)          # same pack, whatever the order
    assert after(1, 0, 1, 2) == (2, 0)          # another torrent; the sample is ignored
    assert after(2, 0, 1, 3) == (3, 0)          # next season
    assert after(3, 0, 2, 1) is None
    assert after(1, 1, 1, 1, [_t(1, "Lost", "x.srt", "Lost.S01E01.mkv", "Lost.S01E04.mkv")]) is None


# --- playing ---------------------------------------------------------------
@pytest.fixture
def cloud(kodi, catalog, monkeypatch):
    lib = [_t(1, "Breaking Bad S01", "BB/Breaking.Bad.S01E01.mkv", "BB/Breaking.Bad.S01E02.mkv")]
    monkeypatch.setattr(main.config, "torbox_token", lambda: "K")
    monkeypatch.setattr(main.torbox, "stream_link", lambda t, f: f"http://cloud/{t}/{f}")
    monkeypatch.setattr(main.torbox, "mylist", lambda: lib)
    monkeypatch.setattr(main.cinemeta, "meta", lambda *a, **k: {})
    monkeypatch.setattr(main.cinemeta, "next_episode", lambda i, s, e: {
        "imdb": i, "season": s, "episode": e + 1, "name": "Breaking Bad", "poster": ""})
    return kodi


def _open(kodi, url):
    kodi.playlist["items"][:] = kodi.playlist["items"] or [url]
    kodi.playlist["pos"] = kodi.playlist["items"].index(url)
    main.router(url.split("?", 1)[1])
    return json.loads(kodi.win[main.PLAYING_PROP])


def test_cloud_season_plays_through_the_library(cloud):
    main.torbox_files("1")
    first = cloud.items[0]["url"]
    state = _open(cloud, first)
    assert (state["imdb"], state["season"], state["episode"]) == ("tt0903747", 1, 1)
    following = cloud.playlist["items"][1]
    assert dict(parse_qsl(following.split("?")[1]))["file_id"] == "1"
    assert service.TorusPlayer._next_is_cloud()
    state = _open(cloud, following)
    assert state["episode"] == 2
    assert "action=play" in cloud.playlist["items"][2]        # not in the library: normal search


def test_unrecognised_file_resumes_but_stays_out_of_continue_watching(cloud):
    url = main.build_url(action="torbox_play", torrent_id=9, file_id=3, name="holiday.mkv")
    state = _open(cloud, url)
    assert state["imdb"] == "cloud:9:3" and len(cloud.playlist["items"]) == 1
    db.save_progress("cloud:9:3", "movie", 0, 0, 500, 1000)
    assert db.list_continue() == []
    _open(cloud, url)
    assert cloud.resolved[-1]["item"].getProperty("ResumeTime") == "490.0"


def test_recognised_file_is_in_continue_watching(cloud):
    db.save_progress("tt0903747", "series", 1, 1, 500, 1000)
    assert [r["imdb"] for r in db.list_continue()] == ["tt0903747"]


def test_next_episode_survives_kodi_resetting_the_playlist(cloud, monkeypatch):
    # Seen in real Kodi: the plugin can finish before Kodi rebuilds the playlist.
    monkeypatch.setattr(service, "_background", lambda *a: None)
    main.torbox_files("1")
    first = cloud.items[0]["url"]
    _open(cloud, first)
    following = cloud.playlist["items"][1]
    cloud.playlist["items"][:] = [first]
    player = service.TorusPlayer()
    player.onPlayBackStarted(); player.onAVStarted()
    cloud.player.update(playing=True, total=3000.0, time=1.0)
    player.tick(); player.tick()
    assert cloud.playlist["items"] == [first, following]
