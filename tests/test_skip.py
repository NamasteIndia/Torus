"""Skip intro / recap / credits."""
import json

import pytest

import service
from resources.lib import segments
from resources.lib.http import HttpError
from resources.lib.segments import Segment

INTRO, CREDITS = Segment("intro", 60, 90), Segment("credits", 2600, 3000)


def _tidb(**kinds):
    return {k: [{"start_ms": a, "end_ms": b}] for k, (a, b) in kinds.items()}


def _serve(monkeypatch, tidb=None, introdb=None):
    urls = []
    def get(url, **k):
        urls.append(url)
        body = tidb if "theintrodb" in url else introdb
        if body is None:
            raise HttpError("404", 404)
        return body
    monkeypatch.setattr(segments, "get_json", get)
    return urls


def test_null_bounds_mean_start_and_end_of_file(monkeypatch):
    _serve(monkeypatch, _tidb(intro=(None, 90000), credits=(2800000, None)))
    assert segments.fetch("tt0903747", "series", 1, 1, 3000) == [
        Segment("intro", 0, 90), Segment("credits", 2800, 3000)]


def test_second_database_fills_gaps_only(monkeypatch):
    urls = _serve(monkeypatch, _tidb(intro=(60000, 90000)), {
        "intro": {"start_sec": 5, "end_sec": 50}, "recap": None,
        "outro": {"start_sec": 2900.5, "end_sec": 2990}})
    assert segments.fetch("tt0903747", "series", 1, 1, 3000) == [
        INTRO, Segment("credits", 2900.5, 2990)]
    assert "duration_ms=3000000" in urls[0] and "season=1" in urls[1]


def test_untimed_title_is_empty(monkeypatch):
    _serve(monkeypatch)
    assert segments.fetch("tt0903747", "movie", 0, 0, 7000) == []
    assert segments.fetch("nope", "movie", 0, 0, 7000) == []


@pytest.mark.parametrize("bad", [dict(credits=(100000, 200000)), dict(intro=(2000000, 2100000)),
                                 dict(intro=(60000, 61000)), dict(credits=(4000000, None))])
def test_implausible_times_are_rejected(monkeypatch, bad):
    _serve(monkeypatch, _tidb(**bad))
    assert segments.fetch("tt0903747", "series", 1, 1, 3000) == []


# --- in the player ---------------------------------------------------------
@pytest.fixture
def player(kodi, tmp_profile, monkeypatch):
    monkeypatch.setattr(service, "_background", lambda f, *a: f(*a))
    monkeypatch.setattr(service.segments, "fetch", lambda *a: [INTRO, CREDITS])
    monkeypatch.setattr(service.cinemeta, "meta", lambda *a: {"name": "Show"})
    monkeypatch.setattr(service.cinemeta, "next_episode",
                        lambda i, s, e: {"imdb": i, "season": s, "episode": e + 1, "name": "", "poster": ""})
    monkeypatch.setattr(service.providers, "find", lambda *a: [])
    p = service.TorusPlayer()
    kodi.win[service.PLAYING_PROP] = json.dumps({"imdb": "tt1", "mtype": "series", "season": 1, "episode": 1})
    kodi.player.update(playing=True, total=3000.0)
    kodi.playlist.update(items=["e1", "e2"], pos=0)
    p.onPlayBackStarted()
    p.onAVStarted()
    def at(t):
        kodi.player["time"] = float(t)
        p.tick()
    p.at = at
    p.at(1)
    return p


def _mode(monkeypatch, mode):
    monkeypatch.setattr(service.config, "skip_mode", lambda kind: mode)


def test_button_skips_the_intro(kodi, player):
    player.at(61)
    assert player.button.getProperty("label") == "Skip intro"
    player.button.onClick(100)
    assert kodi.player["seeks"] == [90] and player.button is None


def test_other_key_dismisses_and_it_stays_gone(kodi, player):
    player.at(61)
    player.button.onAction(type("A", (), {"getId": lambda s: 1})())
    player.at(62); player.at(63)
    assert player.button is None and kodi.player["seeks"] == []
    player.at(10); player.at(61)          # rewound past it: offered again
    assert player.button


def test_button_goes_away_when_the_intro_ends(player):
    player.at(61); player.at(88)
    assert player.button is None


def test_auto_and_off(kodi, player, monkeypatch):
    _mode(monkeypatch, "off"); player.at(61)
    assert player.button is None and kodi.player["seeks"] == []
    player.handled.clear(); _mode(monkeypatch, "auto"); player.at(62)
    assert kodi.player["seeks"] == [90]


def test_skipping_credits_finishes_episode_and_starts_next(kodi, player):
    player.at(2601)                        # 87%: below the usual 90% mark
    assert player.button.getProperty("label") == "Next episode"
    player.button.onClick(100)
    assert kodi.player["next"] == 1
    player.last_save = -999; player.at(2605)   # still ticking while the next one loads
    rows = service.db.list_continue()
    assert [(r["episode"], bool(r["nextup"])) for r in rows] == [(2, True)]


def test_credits_with_a_scene_after_seek_to_the_scene(kodi, player):
    player.segments = [Segment("credits", 2600, 2900)]
    player.at(2601)
    assert player.button.getProperty("label") == "Skip credits"
    player.button.onClick(100)
    assert kodi.player["seeks"] == [2900] and kodi.player["next"] == 0


def test_last_item_stops_after_credits(kodi, player):
    kodi.playlist["items"] = ["e1"]
    player.at(2601); player.button.onClick(100)
    assert kodi.player["stopped"] == 1


def test_identity_is_not_left_for_other_addons(kodi, player):
    assert service.PLAYING_PROP not in kodi.win


# --- nobody has timed it -----------------------------------------------------
def test_outage_is_told_apart_from_untimed(monkeypatch):
    monkeypatch.setattr(segments, "get_json", lambda *a, **k: (_ for _ in ()).throw(HttpError("x", 503)))
    with pytest.raises(segments.Unreachable):
        segments.fetch("tt0903747", "movie", 0, 0, 7000)


BOUNDS = "0,2,2,5,5,95"   # Kodi omits the 4th and last chapter


@pytest.mark.parametrize("name,number,pos,want", [
    ("Intro", "02", 70, Segment("intro", 60, 150)),
    ("Opening Credits", "02", 70, Segment("intro", 60, 150)),
    ("Previously On", "02", 70, Segment("recap", 60, 150)),
    ("End Credits", "04", 2900, Segment("credits", 2850, 3000)),
    ("Intro", "02", 55, None),                  # buffering ahead, not on screen yet
    ("Chapter 02", "02", 70, None), ("Credits", "02", 70, None), ("", "", 70, None)])
def test_chapter_names(name, number, pos, want):
    assert segments.from_chapter(name, number, BOUNDS, pos, 3000) == want


def test_chapter_bounds_missing_or_garbled():
    assert segments.from_chapter("Intro", "02", "", 70, 3000) is None
    assert segments.from_chapter("Intro", "02", "a,b", 70, 3000) is None


def test_untimed_episode_uses_chapters_then_end_button(kodi, player, monkeypatch):
    player.segments = []
    labels = {"Player.ChapterName": "Intro", "Player.Chapter": "02", "Player.Chapters": "0,2,2,5"}
    monkeypatch.setattr(service.xbmc, "getInfoLabel", lambda k: labels.get(k, ""))
    player.at(70)
    player.button.onClick(100)
    assert kodi.player["seeks"] == [150]
    labels.clear()
    player.at(2950)
    assert player.button is None
    player.at(2965)
    assert player.button.getProperty("label") == "Next episode"
    player.button.onClick(100)
    assert kodi.player["next"] == 1


def test_estimated_credits_are_never_skipped_automatically(kodi, player, monkeypatch):
    player.segments = []
    _mode(monkeypatch, "auto")
    player.at(2965)
    assert kodi.player["next"] == 0
