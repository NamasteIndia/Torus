"""Track choice, limits, language, same release, genres and pages."""
import json

import pytest

import main
import service
from resources.lib import config, db, ranking, tracks
from resources.lib.providers.base import Stream


def _s(title, size="", desc=""):
    return Stream(title=title, url=title, raw_name=title, size=size, raw_description=desc)


def _t(index, language="eng", name="", **kw):
    return {"index": index, "language": language, "name": name, **kw}


@pytest.mark.parametrize("streams,sdh,want", [
    ([_t(0, name="Forced", isforced=True), _t(1), _t(2, name="SDH")], True, 2),
    ([_t(0), _t(1, isimpaired=True)], True, 1),
    ([_t(0, name="English (SDH)"), _t(1, name="English")], False, 1),
    ([_t(0, "hin"), _t(1)], True, 1),                       # no SDH: regular English
    ([_t(0, name="Signs & Songs"), _t(1, "fre")], True, None),
    ([_t(0, "", "English [CC]")], True, 0),
    ([_t(0, "hin", "Hindi")], True, None), ([], True, None), (None, True, None)])
def test_pick_subtitle(streams, sdh, want):
    assert tracks.pick_subtitle(streams, sdh) == want


@pytest.mark.parametrize("streams,current,want", [
    ([_t(0, "hin"), _t(1, channels=2), _t(2, channels=6)], 0, 2),
    ([_t(0, "hin"), _t(1)], 1, None),                       # already English
    ([_t(0, name="Commentary"), _t(1)], 0, 1),
    ([_t(0, "kor")], 0, None)])
def test_pick_audio(streams, current, want):
    assert tracks.pick_audio(streams, {"index": current}) == want


def test_tracks_are_set_once_and_wait_for_kodi(kodi, tmp_profile, monkeypatch):
    calls, info = [], {}
    def rpc(method, **p):
        if method == "Player.GetActivePlayers":
            return [{"playerid": 1, "type": "video"}]
        if method == "Player.GetProperties":
            return info
        calls.append((method, p.get("stream", p.get("subtitle"))))
    monkeypatch.setattr(service, "_rpc", rpc)
    monkeypatch.setattr(service, "_background", lambda *a: None)
    p = service.TorusPlayer()
    p.identity = {"imdb": "tt1", "mtype": "movie"}
    p.started = True
    kodi.player.update(playing=True, total=6000.0, time=1.0)
    p.tick()
    assert calls == []                                       # tracks not listed yet
    info.update(audiostreams=[_t(0, "hin"), _t(1)], currentaudiostream=_t(0, "hin"),
                subtitles=[_t(0), _t(1, name="SDH")])
    p.tick(); p.tick()
    assert calls == [("Player.SetAudioStream", 1), ("Player.SetSubtitle", 1)]


def test_limits_reorder_but_never_hide(monkeypatch):
    big, mid, small = _s("M 2024 2160p REMUX", "70 GB"), _s("M 2024 1080p REMUX", "30 GB"), _s("M 2024 1080p WEB-DL", "900 MB")
    assert ranking.rank([small, mid, big])[0] is big          # default: no limits
    monkeypatch.setattr(config, "max_resolution", lambda: 1080)
    assert ranking.rank([small, mid, big]) == [mid, small, big]
    monkeypatch.setattr(config, "max_size_gb", lambda: 10)
    assert ranking.rank([mid, big, small])[0] is small


@pytest.mark.parametrize("title,desc,foreign", [
    ("Show.S01E01.HINDI.1080p", "", True), ("Show.S01E01.Hindi.English.1080p", "", False),
    ("Show.S01E01.Dual.Audio.Hindi.1080p", "", False), ("Show.S01E01.1080p-NTb", "", False),
    ("The.French.Dispatch.2021.1080p", "", False), ("The.Italian.Job.1080p", "", False),
    ("Movie.2021.1080p", "🇮🇹", True), ("Movie.2021.ITA.1080p", "🇬🇧 / 🇮🇹", False)])
def test_language_marking(title, desc, foreign):
    assert ranking.lacks_english(_s(title, desc=desc)) is foreign


def test_next_episode_keeps_the_same_release(kodi, tmp_profile, monkeypatch):
    monkeypatch.setattr(config, "torbox_token", lambda: "K")
    monkeypatch.setattr(main.cinemeta, "meta", lambda *a, **k: {})
    monkeypatch.setattr(main.cinemeta, "next_episode", lambda *a: None)
    monkeypatch.setattr(main.providers, "find", lambda i, m, s, e: [
        _s(f"Show.S01E0{e}.2160p.WEB-DL-FLUX.mkv"), _s(f"Show.S01E0{e}.1080p.WEB-DL-NTb.mkv")])
    main.play("tt1", "series", 1, 1, url="picked", title="Show.S01E01.1080p.WEB-DL-NTb.mkv")
    assert db.last_release("tt1") == "ntb:1080"
    main.play("tt1", "series", 1, 2)
    assert "NTb" in kodi.resolved[-1]["item"].getPath()
    main.play("tt2", "series", 1, 2)                          # other shows unaffected
    assert "FLUX" in kodi.resolved[-1]["item"].getPath()


def test_genres_and_pages(kodi, tmp_profile, monkeypatch):
    main.router("action=genres&mtype=series")
    assert any("genre=Reality-TV" in i["url"] for i in kodi.items)
    seen = []
    pages = [[{"id": f"tt{i}", "name": "x"} for i in range(50)], []]
    def catalog(mtype, cat, genre=None, skip=0):
        seen.append((genre, skip))
        return pages.pop(0)
    monkeypatch.setattr(main.cinemeta, "catalog", catalog)
    kodi.items.clear()
    main.router("action=catalog&mtype=series&cat=top&genre=Sci-Fi")
    following = kodi.items[-1]["url"].split("?", 1)[1]
    kodi.items.clear()
    main.router(following)
    assert seen == [("Sci-Fi", 0), ("Sci-Fi", 50)] and kodi.items == []
