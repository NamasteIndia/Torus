"""Starting the next episode after a long one: the "not found / timeout" bug."""
import json
import time

import pytest

import main
import service
from resources.lib import http, providers, source_cache, torbox
from resources.lib.providers import MergedProvider
from resources.lib.providers.base import Provider, Stream


class _P(Provider):
    def __init__(self, result, delay=0): self.result, self.delay = result, delay
    def search(self, *a, **k):
        time.sleep(self.delay)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture(autouse=True)
def _env(tmp_profile, monkeypatch):
    monkeypatch.setattr(providers, "RETRY_DELAY", 0)
    monkeypatch.setattr(main.config, "torbox_token", lambda: "KEY")
    monkeypatch.setattr(main.torbox, "link_rejected", lambda: False)
    monkeypatch.setattr(main.cinemeta, "meta", lambda *a, **k: {})
    monkeypatch.setattr(main.cinemeta, "next_episode", lambda *a: None)


def _said(monkeypatch):
    said = []
    monkeypatch.setattr(main, "notify", said.append)
    return said


# --- search ----------------------------------------------------------------
@pytest.mark.parametrize("fast", [RuntimeError("403"), []])
def test_fast_failure_does_not_cut_off_the_healthy_provider(fast):
    merged = MergedProvider([_P(fast), _P([Stream("A", "ua")], delay=0.4)],
                            search_timeout=5, straggler_grace=0.1)
    assert [s.url for s in merged.search("tt1", "series", 1, 2)] == ["ua"]


def test_search_is_still_capped():
    start = time.time()
    merged = MergedProvider([_P([]), _P([], delay=2)], search_timeout=0.3)
    assert merged.search("tt1", "series", 1, 2) == [] and merged.failed
    assert time.time() - start < 1


def test_find_retries_once_after_a_failure(monkeypatch):
    queue = [_P(RuntimeError("timeout")), _P([Stream("A", "ua")])]
    monkeypatch.setattr(providers, "get_provider", lambda: queue.pop(0))
    assert providers.find("tt1", "series", 1, 2)[0].url == "ua"


def test_find_tells_unreachable_from_empty(monkeypatch):
    monkeypatch.setattr(providers, "get_provider", lambda: _P(RuntimeError("timeout")))
    with pytest.raises(providers.SourcesUnreachable):
        providers.find("tt1", "movie")
    monkeypatch.setattr(providers, "get_provider", lambda: _P([]))
    assert providers.find("tt1", "movie") == []


@pytest.mark.parametrize("rejected,unreachable,word", [
    (True, True, "Relink"), (False, True, "timed out"), (False, False, "No cached")])
def test_message_names_the_real_problem(kodi, monkeypatch, rejected, unreachable, word):
    said = _said(monkeypatch)
    monkeypatch.setattr(main.torbox, "link_rejected", lambda: rejected)
    monkeypatch.setattr(providers, "get_provider",
                        lambda: _P(RuntimeError("x") if unreachable else []))
    main.play(imdb="tt1", mtype="series", season_number=1, episode_number=2)
    assert word in said[0] and kodi.resolved[-1]["ok"] is False


# --- prefetch cache --------------------------------------------------------
def test_prefetched_sources_play_when_the_search_is_down(kodi, monkeypatch):
    source_cache.save("tt1", 1, 2, [Stream("Show S01E02", "http://ready")])
    monkeypatch.setattr(providers, "get_provider", lambda: _P(RuntimeError("down")))
    main.play(imdb="tt1", mtype="series", season_number=1, episode_number=2)
    assert kodi.resolved[-1]["item"].getPath() == "http://ready"
    assert source_cache.load("tt1", 1, 2, 9999) == []   # single use


def test_cache_is_per_episode_account_and_age(monkeypatch):
    source_cache.save("tt1", 1, 2, [Stream("A", "u")])
    assert source_cache.load("tt1", 1, 2, 60)[0].url == "u"
    assert source_cache.load("tt1", 1, 3, 60) == []
    now = time.time()
    monkeypatch.setattr(source_cache.time, "time", lambda: now + 61)
    assert source_cache.load("tt1", 1, 2, 60) == []
    monkeypatch.setattr(main.config, "torbox_token", lambda: "OTHER")
    assert source_cache.load("tt1", 1, 2, 999) == []


def test_all_prefetched_links_dead_searches_again(kodi, monkeypatch):
    source_cache.save("tt1", 1, 2, [Stream("A", "old")])
    monkeypatch.setattr(providers, "get_provider", lambda: _P([Stream("A", "new")]))
    monkeypatch.setattr(main, "probe", lambda u, *a: "dead" if u == "old" else "ok")
    main.play(imdb="tt1", mtype="series", season_number=1, episode_number=2)
    assert kodi.resolved[-1]["item"].getPath() == "new"


# --- link check ------------------------------------------------------------
def test_dead_top_source_is_never_given_to_kodi(kodi, monkeypatch):
    monkeypatch.setattr(main, "_resolve_ranked", lambda *a, **k: [
        Stream("A", "a"), Stream("B", "b"), Stream("C", "c")])
    monkeypatch.setattr(main, "probe", lambda u, *a: {"a": "dead", "b": "ok"}[u])
    main.play(imdb="tt1", mtype="series", season_number=1, episode_number=2)
    assert kodi.resolved[-1]["item"].getPath() == "b"
    assert json.loads(kodi.win[main.PLAYING_PROP])["candidates"] == ["b", "c", "a"]


def test_no_verdict_still_plays_the_best_source(kodi, monkeypatch):
    monkeypatch.setattr(main, "_resolve_ranked", lambda *a, **k: [Stream("A", "a"), Stream("B", "b")])
    monkeypatch.setattr(main, "probe", lambda *a: "unknown")
    main.play(imdb="tt1", mtype="movie")
    assert kodi.resolved[-1]["item"].getPath() == "a"


def test_expired_hand_picked_link_is_looked_up_again(kodi, monkeypatch):
    monkeypatch.setattr(main, "_resolve_ranked", lambda *a, **k: [Stream("X", "x"), Stream("Mine", "new")])
    monkeypatch.setattr(main, "probe", lambda u, *a: "dead")
    main.play(imdb="tt1", mtype="movie", url="old", title="Mine")
    assert kodi.resolved[-1]["item"].getPath() == "new"


@pytest.mark.parametrize("args,verdict", [
    ((206, "video/x-matroska", "bytes 0-1/4000000000", "2"), "ok"),
    ((206, "application/octet-stream", "bytes 0-1/*", "2"), "ok"),
    ((200, "video/mp4", "", "300000"), "dead"),          # provider's "failed" clip
    ((206, "video/mp4", "bytes 0-1/300000", "2"), "dead"),
    ((200, "text/html", "", ""), "dead"),
    ((404, "", "", ""), "dead"), ((500, "", "", ""), "dead"), ((429, "", "", ""), "unknown")])
def test_classify(args, verdict):
    assert http._classify(*args) == verdict


class _Conn:
    script = {}
    def __init__(self, host, ip, timeout): self.host = host
    def request(self, method, path, headers=None): self.reply = self.script[self.host + path]
    def getresponse(self):
        status, headers = self.reply
        return type("R", (), {"status": status, "getheader": lambda s, k: headers.get(k)})()
    def close(self): pass


def test_probe_follows_redirects_and_survives_errors(monkeypatch):
    monkeypatch.setattr(http, "resolve", lambda h: ["1.2.3.4"])
    monkeypatch.setattr(http, "_PinnedHTTPSConnection", _Conn)
    _Conn.script = {
        "p.test/r": (302, {"Location": "https://cdn.test/f?x=1"}),
        "cdn.test/f?x=1": (206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-1/99999999"}),
        "p.test/loop": (302, {"Location": "/loop"})}
    assert http.probe("https://p.test/r") == "ok"
    assert http.probe("https://p.test/loop") == "dead"
    assert http.probe("https://p.test/raises") == "unknown"
    assert http.probe("http://plain") == "unknown"


# --- network details -------------------------------------------------------
def test_expired_dns_answer_beats_a_poisoned_resolver(monkeypatch):
    http._save_dns_cache({"h": {"ips": ["9.9.9.9"], "exp": 0}})
    monkeypatch.setattr(http, "_doh_query", lambda h: [])
    monkeypatch.setattr(http.socket, "gethostbyname", lambda h: "127.0.0.1")
    assert http.resolve("h") == ["9.9.9.9"]


def test_errors_never_contain_the_token(monkeypatch):
    monkeypatch.setattr(http, "resolve", lambda h: ["1.2.3.4"])
    monkeypatch.setattr(http, "_PinnedHTTPSConnection", _Conn)
    for url in ("https://p.test/torbox=SECRET/x", "https://p.test/y?token=SECRET"):
        with pytest.raises(http.HttpError) as err:
            http.get_json(url)
        assert "SECRET" not in str(err.value)


def test_cloud_files_play_through_the_permalink(monkeypatch):
    monkeypatch.setattr(torbox, "get_json", lambda *a, **k: {"data": "https://cdn/temp"})
    link = torbox.stream_link(5, 2)
    assert "requestdl?" in link and "redirect=true" in link and "file_id=2" in link


def test_link_rejected_only_on_an_auth_error(monkeypatch):
    monkeypatch.undo()
    def reply(status):
        def f(*a, **k): raise http.HttpError("x", status)
        return f
    monkeypatch.setattr(torbox, "get_json", reply(401))
    assert torbox.link_rejected() is True
    monkeypatch.setattr(torbox, "get_json", reply(500))
    assert torbox.link_rejected() is False


# --- the whole thing: 50-minute episode, then next ---------------------------
def test_fifty_minute_episode_then_next_with_providers_down(kodi, monkeypatch):
    monkeypatch.setattr(service, "_background", lambda f, *a: f(*a))
    monkeypatch.setattr(service.segments, "fetch", lambda *a: [])
    monkeypatch.setattr(service.cinemeta, "next_episode",
                        lambda i, s, e: {"imdb": i, "season": s, "episode": e + 1, "name": "", "poster": ""})
    calls = []
    def find(imdb, mt, s, e):
        calls.append((s, e))
        return [Stream("Show S01E02", "http://e2")]
    monkeypatch.setattr(providers, "find", find)

    player = service.TorusPlayer()
    kodi.win[service.PLAYING_PROP] = json.dumps({"imdb": "tt1", "mtype": "series", "season": 1, "episode": 1})
    kodi.player["playing"], kodi.player["total"] = True, 3000.0
    player.onPlayBackStarted()
    player.onAVStarted()
    for second in range(0, 3000, 5):
        kodi.player["time"] = float(second)
        player.tick()
        assert not calls or second >= 2400
    assert calls == [(1, 2)]                                   # looked up exactly once
    player.onPlayBackEnded()

    def down(*a): raise providers.SourcesUnreachable()
    monkeypatch.setattr(providers, "find", down)
    main.play(imdb="tt1", mtype="series", season_number=1, episode_number=2)
    assert kodi.resolved[-1]["item"].getPath() == "http://e2"
