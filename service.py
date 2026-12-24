"""Torus background service — the resume engine.

Runs for the whole Kodi session. When Torus starts playback it stashes the media
identity (imdb/season/episode) in a window property; this service reads it, then
periodically and on pause/stop persists the play position to SQLite (keyed by
IMDb id, never the torrent). That's what powers Resume and Continue Watching.

It also offers "Skip intro / recap / credits" and looks up the next episode's
sources before the current one ends. Network work runs in background threads;
the results are only used if the same item is still playing.
"""
import json
import threading
import time
from urllib.parse import urlencode

import xbmc
import xbmcgui

from resources.lib import cinemeta, config, db, providers, segments, source_cache, tracks
from resources.lib.kodi.skip_button import SkipButton

PLAYING_PROP = "torus.playing"
NEXT_PROP = "torus.next"
HOME = 10000  # Kodi Home window; properties here persist for the session.

SAVE_EVERY = 15           # seconds between resume-point writes
PREFETCH_REMAINING = 600  # look up the next episode when this much is left...
PREFETCH_RATIO = 0.8      # ...or this much has been watched
PREFETCH_RETRY = 60       # wait between attempts if that lookup fails
PREFETCH_ATTEMPTS = 3
TRACK_ATTEMPTS = 5        # ticks to wait for Kodi to list the file's tracks
BUTTON_SECONDS = 12       # how long the skip button stays up
END_BUTTON = 40           # credits untimed: offer "Next episode" this close to the end
LABELS = {"intro": "Skip intro", "recap": "Skip recap", "credits": "Skip credits"}


def _rpc(method, **params):
    """One JSON-RPC call to Kodi; its result, or None on any error."""
    reply = xbmc.executeJSONRPC(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
    return json.loads(reply).get("result")


def _background(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


class TorusPlayer(xbmc.Player):
    def __init__(self):
        super().__init__()
        self.identity = None
        self.name = ""
        self.poster = ""
        self.advanced = False    # have we already marked this item finished?
        self.last_ratio = 0.0    # last observed watched fraction (0 = never played)
        self.button = None
        self._reset_item()

    def _reset_item(self):
        """Forget everything that belongs to the previous item."""
        self._hide_button()
        self.started = False       # Kodi has the file open and knows its duration
        self.segments = []
        self.segments_known = False  # lookup finished, with or without a result
        self.handled = set()       # segments already skipped or declined
        self.leaving = False       # credits skipped; don't re-save a resume point
        self.next_ep = None        # looked up in the background
        self.next_known = False
        self.lookup_started = False
        self.track_tries = 0       # -1 once tracks are set
        self.prefetch_tries = 0
        self.prefetch_done = False
        self.prefetch_at = 0.0
        self.last_save = time.monotonic()

    def _read_identity(self):
        raw = xbmcgui.Window(HOME).getProperty(PLAYING_PROP)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def onPlayBackStarted(self):
        # Capture identity per attempt so a failed play can't act on a stale one.
        self.identity = self._read_identity()
        self.advanced = False
        self.last_ratio = 0.0
        self._reset_item()

    def onPlayBackError(self):
        # Playback failed to OPEN (dead/too-slow link, expired, no network). This
        # fires only on a genuine failure — never on a user-initiated stop — so
        # it's safe to auto-retry the next-best source. Resume point is untouched.
        identity = self._read_identity()
        self.identity = None
        self._retry_next_source(identity)

    def _apply_resume(self, item, identity):
        """Put the stored resume point on a retry item so it picks up where the
        failed source left off (or where the user last watched)."""
        try:
            prog = db.get_progress(identity.get("imdb", ""),
                                   identity.get("season", 0), identity.get("episode", 0))
        except Exception:  # noqa: BLE001
            prog = None
        if prog and prog.get("duration"):
            ratio = prog["position"] / prog["duration"]
            if 0.01 < ratio < 0.95:
                duration = float(prog["duration"])
                resume_at = max(0.0, float(prog["position"]) - 10)
                item.setProperty("ResumeTime", str(resume_at))
                item.setProperty("TotalTime", str(duration))

    def _retry_next_source(self, identity):
        """When a source fails to open, play the next of the fallbacks main.py
        stashed (top 3, Torrentio-preferred), carrying the resume point."""
        if not identity:
            return
        candidates = identity.get("candidates") or []
        idx = identity.get("cand_idx", 0) + 1
        if idx >= len(candidates):
            xbmcgui.Window(HOME).clearProperty(PLAYING_PROP)
            if candidates:  # we had fallbacks but they're exhausted
                xbmcgui.Dialog().notification(
                    "Torus", "Couldn't play — no working source",
                    xbmcgui.NOTIFICATION_WARNING)
            return
        next_url = candidates[idx]
        item = xbmcgui.ListItem(path=next_url)
        self._apply_resume(item, identity)
        state = dict(identity)
        state["url"] = next_url
        state["cand_idx"] = idx
        xbmcgui.Window(HOME).setProperty(PLAYING_PROP, json.dumps(state))
        xbmc.log(f"[Torus] source failed, retrying fallback {idx}", xbmc.LOGINFO)
        self.play(next_url, item)
        # Playing a single URL replaces the video playlist, wiping the next-episode
        # pointer main.py queued — so re-queue it, or a retried episode would lose
        # autoplay-next / the ⏭ button.
        self._requeue_next_episode(identity)

    def _requeue_next_episode(self, identity):
        if identity.get("mtype") != "series":
            return
        nxt = self._next_episode(identity)
        if not nxt:
            return
        url = "plugin://plugin.video.torus/?" + urlencode({
            "action": "play", "imdb": nxt["imdb"], "mtype": "series",
            "season": nxt["season"], "episode": nxt["episode"]})
        pl = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        if any(pl[i].getPath() == url for i in range(len(pl))):
            return
        li = xbmcgui.ListItem(label="S%02dE%02d" % (nxt["season"], nxt["episode"]))
        li.setProperty("IsPlayable", "true")
        pl.add(url, li)

    def onAVStarted(self):
        if not self.identity:
            self.identity = self._read_identity()
        # It opened, so the hand-over from main.py is done. Left in place, it would
        # attach this title to whatever another addon plays next.
        xbmcgui.Window(HOME).clearProperty(PLAYING_PROP)
        self.name, self.poster = "", ""
        self.advanced = False
        self.last_ratio = 0.0
        self.started = True
        if self.identity:
            # In the background: a slow reply must not hold up the skip button.
            _background(self._load_name, self.identity)

    def _load_name(self, identity):
        """Title/poster once, so Continue Watching renders without extra calls."""
        if identity["imdb"].startswith("cloud:"):
            return  # a cloud file whose title wasn't recognised
        try:
            meta = cinemeta.meta(identity["mtype"], identity["imdb"])
        except Exception as exc:  # noqa: BLE001 - metadata is best-effort
            xbmc.log(f"[Torus] resume meta lookup failed: {exc}", xbmc.LOGDEBUG)
            return
        if self.identity is identity:
            self.name = meta.get("name", "")
            self.poster = cinemeta.image(meta.get("poster"))

    def save(self):
        if not self.identity or self.leaving:
            return
        self.last_save = time.monotonic()
        try:
            position = self.getTime()
            duration = self.getTotalTime()
        except Exception:
            return
        if duration <= 0:
            return
        self.last_ratio = position / duration
        if self.last_ratio > 0.9:  # effectively finished
            if not self.advanced:
                self._advance()
        else:
            i = self.identity
            db.save_progress(i["imdb"], i["mtype"], i.get("season", 0),
                             i.get("episode", 0), position, duration,
                             self.name, self.poster, i.get("url", ""))

    def _next_episode(self, identity):
        """Return the next episode after the current one, or None."""
        if not identity or identity.get("mtype") != "series":
            return None
        if identity is self.identity and self.next_known:
            return self.next_ep
        return cinemeta.next_episode(identity["imdb"], identity.get("season", 0),
                                     identity.get("episode", 0))

    def _advance(self):
        """Mark the current item finished; queue the next episode if it's a series."""
        i = self.identity
        db.clear_progress(i["imdb"], i.get("season", 0), i.get("episode", 0))
        self.advanced = True
        nxt = self._next_episode(i)
        if nxt:
            db.set_next_up(nxt["imdb"], "series", nxt["season"], nxt["episode"],
                           nxt["name"], nxt["poster"])
        return nxt

    # --- once a second while playing -------------------------------------------
    def tick(self):
        identity = self.identity
        if not identity or not self.started:
            return
        try:
            position, duration = self.getTime(), self.getTotalTime()
        except Exception:  # noqa: BLE001 - stopped between the check and here
            return
        if duration <= 0:
            return
        self.last_ratio = position / duration
        if 0 <= self.track_tries < TRACK_ATTEMPTS:
            self._choose_tracks()
        self._ensure_next_queued()
        if not self.lookup_started:
            self.lookup_started = True
            _background(self._lookup, identity, duration)
        if time.monotonic() - self.last_save >= SAVE_EVERY:
            self.save()
        self._maybe_prefetch(identity, position, duration)
        self._skip_tick(position, duration)

    @staticmethod
    def _ensure_next_queued():
        """Put back the next episode if Kodi dropped it while opening this one."""
        window = xbmcgui.Window(HOME)
        raw = window.getProperty(NEXT_PROP)
        if not raw:
            return
        window.clearProperty(NEXT_PROP)
        following = json.loads(raw)
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        if any(playlist[i].getPath() == following["url"] for i in range(len(playlist))):
            return
        item = xbmcgui.ListItem(label=following["label"])
        item.setProperty("IsPlayable", "true")
        playlist.add(following["url"], item)
        xbmc.log("[Torus] next episode re-queued", xbmc.LOGINFO)

    def _choose_tracks(self):
        """Switch to the preferred audio and subtitles, once per item, so a choice
        made by hand during playback is never overridden."""
        self.track_tries += 1
        audio, subs = config.audio_mode(), config.subtitle_mode()
        player = next((p["playerid"] for p in _rpc("Player.GetActivePlayers") or []
                       if p.get("type") == "video"), None)
        if player is None:
            return
        info = _rpc("Player.GetProperties", playerid=player, properties=[
            "audiostreams", "currentaudiostream", "subtitles"]) or {}
        if not info.get("audiostreams"):
            return  # not listed yet; try again on the next tick
        if not info.get("subtitles") and subs in ("sdh", "english") \
                and self.track_tries < TRACK_ATTEMPTS:
            return
        self.track_tries = -1
        if audio == "english":
            index = tracks.pick_audio(info["audiostreams"], info.get("currentaudiostream"))
            if index is not None:
                _rpc("Player.SetAudioStream", playerid=player, stream=index)
        if subs == "off":
            _rpc("Player.SetSubtitle", playerid=player, subtitle="off")
        elif subs != "kodi":
            index = tracks.pick_subtitle(info.get("subtitles"), subs == "sdh")
            if index is not None:
                _rpc("Player.SetSubtitle", playerid=player, subtitle=index, enable=True)

    def _lookup(self, identity, duration):
        """Background: skip times, and which episode comes next."""
        if config.skip_mode("intro") != "off" or config.skip_mode("credits") != "off":
            found, notice = [], ""
            try:
                found = segments.fetch(identity["imdb"], identity["mtype"],
                                       identity.get("season", 0), identity.get("episode", 0),
                                       duration)
                if not found:
                    notice = ("Couldn't tell which title this file is"
                              if identity["imdb"].startswith("cloud:")
                              else "Nobody has timed this one yet")
            except segments.Unreachable:
                notice = "Couldn't reach the skip-time databases"
            xbmc.log("[Torus] skip times: " + (", ".join(
                f"{s.kind} {s.start:.0f}-{s.end:.0f}s" for s in found) or notice), xbmc.LOGINFO)
            if self.identity is identity:
                self.segments = found
                self.segments_known = True
                if notice and config.skip_notice():
                    xbmcgui.Dialog().notification("Torus: no skip times", notice,
                                                  xbmcgui.NOTIFICATION_INFO, 4000, False)
        if identity.get("mtype") == "series":
            nxt = cinemeta.next_episode(identity["imdb"], identity.get("season", 0),
                                        identity.get("episode", 0))
            if self.identity is identity and nxt:  # None may just mean a failed request
                self.next_ep, self.next_known = nxt, True

    # --- next episode's sources ------------------------------------------------
    def _maybe_prefetch(self, identity, position, duration):
        if self.prefetch_done or identity.get("mtype") != "series":
            return
        if duration - position > PREFETCH_REMAINING and position / duration < PREFETCH_RATIO:
            return
        if self.prefetch_tries >= PREFETCH_ATTEMPTS or time.monotonic() < self.prefetch_at:
            return
        if self._next_is_cloud():  # already in the library, nothing to search for
            self.prefetch_done = True
            return
        self.prefetch_tries += 1
        self.prefetch_at = time.monotonic() + PREFETCH_RETRY
        _background(self._prefetch, identity)

    @staticmethod
    def _next_is_cloud() -> bool:
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        following = playlist.getposition() + 1
        return 0 < following < len(playlist) \
            and "action=torbox_play" in playlist[following].getPath()

    def _prefetch(self, identity):
        try:
            nxt = self._next_episode(identity)
            if not nxt or not config.torbox_token():
                return
            streams = providers.find(nxt["imdb"], "series", nxt["season"], nxt["episode"])
            if streams and self.identity is identity:
                source_cache.save(nxt["imdb"], nxt["season"], nxt["episode"], streams)
                self.prefetch_done = True
                xbmc.log("[Torus] next episode's sources are ready", xbmc.LOGINFO)
        except Exception as exc:  # noqa: BLE001 - play() searches again if needed
            xbmc.log(f"[Torus] next-episode lookup failed: {type(exc).__name__}", xbmc.LOGINFO)

    # --- skip intro / recap / credits -------------------------------------------
    def _hide_button(self):
        button, self.button = self.button, None
        if button:
            button.close()

    def _current_segment(self, position, duration):
        """What could be skipped right now: timed by the community, else named by
        the file's own chapters, else (series) an estimate near the very end."""
        for seg in self.segments:
            if seg.start <= position < seg.end - 3:
                return seg
        known = {s.kind for s in self.segments}
        chapter = segments.from_chapter(
            *(xbmc.getInfoLabel(f"Player.{label}") for label in
              ("ChapterName", "Chapter", "Chapters")), position, duration)
        if chapter and chapter.kind not in known:
            return chapter if position < chapter.end - 3 else None
        if self.segments_known and "credits" not in known and self._has_next() \
                and duration - END_BUTTON <= position < duration - 3 \
                and config.skip_mode("credits") == "ask":  # a guess is never skipped unasked
            return segments.Segment("credits", duration - END_BUTTON, duration)
        return None

    def _skip_tick(self, position, duration):
        for seg in list(self.handled):
            if position < seg.start - 5:  # rewound to before it: offer it again
                self.handled.discard(seg)
        current = self._current_segment(position, duration)
        if current in self.handled:
            current = None
        if self.button:
            if self.button.segment == current and time.monotonic() < self.button.until \
                    and not self.button.dismissed:
                return
            self.handled.add(self.button.segment)
            self._hide_button()
            if current in self.handled:
                return
        if not current:
            return
        mode = config.skip_mode("credits" if current.kind == "credits" else "intro")
        if mode == "auto":
            self.skip(current)
            xbmcgui.Dialog().notification("Torus", LABELS[current.kind].replace("Skip", "Skipped"),
                                          xbmcgui.NOTIFICATION_INFO, 2000, False)
        elif mode == "ask":
            label = LABELS[current.kind]
            if current.kind == "credits" and self._ends_item(current) and self._has_next():
                label = "Next episode"
            self.button = SkipButton.open(current, label, self.skip, BUTTON_SECONDS)
        else:
            self.handled.add(current)

    def _ends_item(self, seg) -> bool:
        """Is there nothing left worth watching after these credits?"""
        try:
            return self.getTotalTime() - seg.end < 15
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _has_next() -> bool:
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        return 0 <= playlist.getposition() < len(playlist) - 1

    def skip(self, seg):
        self.handled.add(seg)
        self._hide_button()
        if not self.isPlaying():
            return
        if seg.kind != "credits" or not self._ends_item(seg):
            self.seekTime(seg.end)  # includes jumping to a post-credits scene
            return
        # Leaving during the credits counts as finished, even when they start
        # before the usual 90% mark.
        if self.identity and not self.advanced:
            self._advance()
        self.leaving = True
        if self._has_next():
            self.playnext()
        else:
            self.stop()

    def onPlayBackPaused(self):
        self.save()

    def onPlayBackStopped(self):
        self.save()
        self._hide_button()
        self.identity = None

    def onPlayBackEnded(self):
        self._hide_button()
        identity = self.identity
        self.identity = None
        if not identity:
            return
        # Only treat as "finished" if we actually watched to near the end. A
        # failed/instant-ended playback (dead link) must NOT clear the resume point.
        if not (self.advanced or self.last_ratio > 0.9):
            return
        # Mark finished + queue "next up" in Continue Watching. Starting the next
        # episode is Kodi's job now: it autoplays the next-episode item main.py
        # queued into the video playlist, so there's no popup here.
        self.identity = identity  # _advance() reads self.identity
        if not self.advanced:
            self._advance()
        self.identity = None


def main() -> None:
    monitor = xbmc.Monitor()
    player = TorusPlayer()
    xbmc.log("[Torus] service started", xbmc.LOGINFO)

    # Prune only if the user enabled it; otherwise keep everything (Continue
    # Watching just shows the 40 most recent). Runs at startup + ~daily.
    def maybe_prune():
        if not config.prune_enabled():
            return
        try:
            removed = db.prune(config.prune_days())
            if removed:
                xbmc.log(f"[Torus] pruned {removed} old resume points", xbmc.LOGINFO)
        except Exception as exc:  # noqa: BLE001
            xbmc.log(f"[Torus] prune failed: {exc}", xbmc.LOGDEBUG)

    day_seconds = 24 * 60 * 60
    pruned_at = time.monotonic()
    maybe_prune()

    while not monitor.abortRequested():
        if player.identity and player.isPlaying():
            try:
                player.tick()
            except Exception as exc:  # noqa: BLE001 - the service must outlive any glitch
                xbmc.log(f"[Torus] player tick failed: {exc}", xbmc.LOGWARNING)
        if time.monotonic() - pruned_at >= day_seconds:
            pruned_at = time.monotonic()
            maybe_prune()
        if monitor.waitForAbort(1):
            break

    xbmc.log("[Torus] service stopped", xbmc.LOGINFO)


if __name__ == "__main__":
    main()
