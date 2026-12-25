"""HTTP API + web UI + M3U/XMLTV/HDHomeRun outputs."""
import gzip
import hashlib
import ipaddress
import json
import logging
import mimetypes
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

import anyio
import httpx
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import adbreaks, bundle, compress, config, connections, https, db, dvr, epg, fightdb, gamestats, guide, hls, home, jobs, library, libtasks, lineup, logview, matcher, media, multiview, mvstream, remote, scoreboard, sources, sports, tracks, vod
from . import streaming, tuner
from .streaming import ffmpeg_stream, stop_client
from . import reminders  # noqa: I001
from . import catchup  # noqa: I001

log = logging.getLogger("tunerbox.api")
ART_W = 480                     # guide show pictures: sharp in the guide panel, still small


def _startup():
    db.init()
    if not db.one("SELECT 1 FROM lineup LIMIT 1"):
        lineup.load_csv()
    dvr.recover()
    hls.cleanup_stale()
    threading.Thread(target=jobs.housekeeping, daemon=True).start()
    threading.Thread(target=streaming.has_option, args=("readrate_initial_burst",), daemon=True).start()  # warm the cache


@asynccontextmanager
async def _lifespan(_app):
    _startup()
    try:
        yield
    finally:
        hls.stop_all()


app = FastAPI(title="TunerBox", lifespan=_lifespan)


class LiveResponse(StreamingResponse):
    """Closes the ffmpeg generator as soon as the viewer disconnects. `cleanup`: frees what the
    endpoint opened before responding (a generator that never started doesn't run its own finally)."""
    def __init__(self, *a, cleanup=None, **kw):
        super().__init__(*a, **kw)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose:
                await aclose()
            if self.cleanup:
                await anyio.to_thread.run_sync(self.cleanup)


# ------------------------------------------------------------------ channels & guide
@app.get("/api/channels")
def api_channels(all: int = 0):
    return _json([{k: v for k, v in c.items() if k != "streams"} | {"alts": max(0, len(c["streams"]) - 1)}
                  for c in guide.channels(bool(all) or None)])


@app.get("/api/channels/{number}/feeds")
def api_channel_feeds(number: int):
    """A channel's feeds in the order they're tried (main first): for switching feed from the TV's menu.
    The index is the `alt` to play it with. Names and playlists only, never the stream address."""
    c = guide.channel(number)
    if not c:
        raise HTTPException(404)
    rows = guide.stream_rows(c["streams"])
    srcs = {r["id"]: r["name"] for r in db.rows("SELECT id, name FROM sources")}
    return [{"alt": i, "name": r.get("name") or "", "source": srcs.get(r.get("source_id"), ""),
             "status": r.get("status") or ""} for i, r in enumerate(rows)]


@app.get("/api/catchup")
def api_catchup():
    """{channel number: days of catch-up} for the channels whose playlist keeps an archive. The Roku reads
    this rather than /api/channels, which runs to megabytes with a big playlist."""
    return {str(c["number"]): c["catchup"] for c in guide.channels() if c.get("catchup")}


@app.get("/api/favorites")
def api_favorites():
    return sorted({int(n) for n in config.get("favorites") or []})


@app.post("/api/favorites")
def api_set_favorite(number: int = Body(...), on: bool = Body(True)):
    """Star / unstar a channel. Open to every screen on the network, like watching (not a setup change)."""
    favs = {int(n) for n in config.get("favorites") or []}
    (favs.add if on else favs.discard)(number)
    config.update({"favorites": sorted(favs)})
    return sorted(favs)


@app.get("/api/guide")
def api_guide(start: int, stop: int, numbers: str = ""):
    nums = {int(n) for n in numbers.split(",") if n.strip().lstrip("-").isdigit()}
    chans = [c for c in guide.channels(True) if not nums or c["number"] in nums]
    keys = {c["epg"] for c in chans if c["epg"]}
    progs = epg.programs(keys, start, stop)
    recs = {(r["number"], r["start"]): r["status"] for r in db.rows(
        "SELECT number, start, status FROM recordings WHERE stop > ? AND start < ? AND status IN ('scheduled','recording')",
        (start, stop))}
    rules = {(r["title"].lower(), r["number"]) for r in db.rows("SELECT title, number FROM rules")}
    reminded = reminders.keys(start, stop)
    # who is playing, for a game the guide lists as just "College Football". A key added, nothing changed:
    # Roku apps read this endpoint too and ignore keys they don't know.
    matchups = sports.guide_matchups(chans, progs)
    out = {}
    for c in chans:
        lst = []
        for p in progs.get(c["epg"], []):
            p = dict(p)
            p["matchup"] = matchups.get((c["epg"], p["start"]), "")
            p["rec"] = recs.get((c["number"], p["start"]), "")
            p["remind"] = (c["number"], p["start"]) in reminded
            p["series"] = (p["title"].lower(), c["number"]) in rules or (p["title"].lower(), None) in rules
            p["genre"] = epg.genre(p["category"])
            p.pop("channel", None)
            lst.append(p)
        out[c["number"]] = lst
    return _json(out)


def _json(obj):
    """obj as JSON, the same bytes FastAPI's own JSONResponse would send, but turned into JSON here: this runs
    on the worker thread a plain `def` endpoint runs on, while a returned dict is encoded on the event loop by
    jsonable_encoder (about half a second for a 12-hour guide, holding up every stream meanwhile). Only for
    plain JSON values (dicts, lists, str, int, float, bool, None)."""
    return Response(json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(),
                    media_type="application/json")


@app.get("/api/art/{number}/{start}")
async def api_art(number: int, start: int):
    """A show's picture from the guide, shrunk and kept on disk like On Demand posters."""
    def find():
        c = guide.channel(number)
        return epg.image(c["epg"], start) if c and c["epg"] else ""
    url = await anyio.to_thread.run_sync(find)
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(404)
    path = await anyio.to_thread.run_sync(vod.small_image, url, ART_W)
    if path:
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return RedirectResponse(url, status_code=302)


@app.get("/api/airdate/{number}/{start}")
def api_airdate(number: int, start: int):
    """When the show on channel `number` at `start` first aired: {"aired": "YYYY-MM-DD"}, "" if not known.
    A new endpoint (no pasiegel release up to v1.10.1 has it): a screen that gets a 404 just shows no date.
    A short timeout: a screen is waiting, and while Gracenote is slow each request holds a worker thread."""
    c = guide.channel(number)
    return {"aired": epg.airdate(c["epg"], start, timeout=5) if c and c["epg"] else ""}


@app.get("/api/guide/genre")
def api_guide_genre(genre: str, start: int, stop: int):
    """Channel numbers with a show of that genre (movies, sports, news, kids) on in [start, stop)."""
    if genre not in epg.GENRES:
        raise HTTPException(400, "Unknown genre")
    chans = [c for c in guide.channels(True) if c["epg"]]
    keys = epg.genre_channels(genre, {c["epg"] for c in chans}, start, stop)
    return sorted(c["number"] for c in chans if c["epg"] in keys)


@app.get("/api/now/{number}")
def api_now(number: int):
    c = guide.channel(number)
    if not c:
        raise HTTPException(404)
    now = int(time.time())
    progs = epg.programs([c["epg"]], now - 60, now + 6 * 3600).get(c["epg"], []) if c["epg"] else []
    cur = [p for p in progs if p["start"] <= now < p["stop"]]
    nxt = [p for p in progs if p["start"] >= now]
    return {"channel": {k: v for k, v in c.items() if k != "streams"},
            "now": cur[0] if cur else None, "next": nxt[0] if nxt else None}


# ------------------------------------------------------------------ playback
def _full(e):
    """503 for a playlist with no connection left, as a real HDHomeRun answers Plex when all its tuners are busy.
    The TV then asks /api/busy what is using them."""
    return HTTPException(503, str(e), headers={"X-HDHomeRun-Error": "805 All Tuners In Use"})


async def _started(fn):
    """Run what opens a stream (off the event loop) before responding: a full playlist is a 503."""
    try:
        return await anyio.to_thread.run_sync(fn)
    except connections.Full as e:
        raise _full(e) from None
    except OSError as e:            # ffmpeg missing
        raise HTTPException(502, str(e)) from None


async def _live(request, row, client, mode, audio, buf, name=""):
    mode = mode or row.get("video_mode") or None
    connections.name_client(client, name)
    who = "" if client else connections.app_reader(request.headers.get("user-agent", ""),
                                                   request.client.host if request.client else "")
    sub = await _started(lambda: tuner.open_for(row["url"], client or None, mode, audio, buf, row.get("source_id"), who))
    return LiveResponse(ffmpeg_stream(row["url"], client or None, mode, audio, request, buf, sub=sub),
                        media_type="video/mp2t", headers={"Cache-Control": "no-store"},
                        cleanup=lambda: sub.close(wait=False))


async def _hls(row, client, mode, buf, gone="No signal", cc=0, timeshift=0):
    # timeshift=<minutes> (richakev's fork; older servers ignore it and keep the short rolling playlist): a
    # playlist that keeps that much of the channel (at most Setup's timeshift_minutes) to pause and rewind in
    ts = hls.timeshift_minutes(timeshift) if timeshift > 0 else 0
    sid = await _started(lambda: hls.start(row["url"], client or None, mode or row.get("video_mode") or None,
                                           buf, source_id=row.get("source_id"), timeshift=ts))
    if not await hls.wait_ready(sid):
        raise HTTPException(502, gone)
    # cc=1: a master playlist that declares the captions in the picture (CC1), for players that only show
    # captions a playlist names (Roku). Without it, the media playlist as always.
    return RedirectResponse(f"/api/hls/s/{sid}/{'master' if cc else 'index'}.m3u8", status_code=302)


@app.get("/api/stream/{number}")
async def api_stream(request: Request, number: int, alt: int = 0, client: str = "", mode: str = "", audio: str = "aac",
                     buf: int = -1, name: str = ""):
    # channel list rebuilds can take a second with big playlists: keep them off the event loop
    c = await anyio.to_thread.run_sync(guide.channel, number)
    if not c or not c["streams"]:
        raise HTTPException(404, "No signal")
    rows = await anyio.to_thread.run_sync(guide.stream_rows, c["streams"])
    if alt >= len(rows):
        raise HTTPException(404, "No more alternates")
    return await _live(request, rows[alt], client, mode, audio, buf, name)


@app.get("/api/hls/{number}")
async def api_hls(number: int, alt: int = 0, client: str = "", mode: str = "", buf: int = -1, cc: int = 0,
                  timeshift: int = 0):
    """Native-HLS players (iPad/iPhone Safari): start a session, then redirect to its playlist."""
    c = await anyio.to_thread.run_sync(guide.channel, number)
    if not c or not c["streams"]:
        raise HTTPException(404, "No signal")
    rows = await anyio.to_thread.run_sync(guide.stream_rows, c["streams"])
    if alt >= len(rows):
        raise HTTPException(404, "No more alternates")
    return await _hls(rows[alt], client, mode, buf, cc=cc, timeshift=timeshift)


@app.get("/api/timeshift")
def api_timeshift(client: str = ""):
    """Pausing and rewinding live TV (richakev's fork: a 404 tells a Roku the server can't). `minutes`: how far
    back /api/hls/{n}?timeshift= and /api/feed/hls?timeshift= can keep (0: Setup has it off). With `client`,
    also keeps that screen's live sessions going while it's paused, as a paused player asks for nothing."""
    return {"minutes": hls.timeshift_minutes(), "kept": hls.keep_alive(client) if client else 0}


@app.get("/api/hls/s/{sid}/{name}")
def api_hls_file(sid: str, name: str):
    if name == "master.m3u8":
        text = hls.master(sid)
        if text is None:
            raise HTTPException(404)
        return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-cache"})
    p = hls.file(sid, name)
    if not p:
        raise HTTPException(404)
    if name.endswith(".m3u8"):
        return Response(hls.playlist(sid, p), media_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-cache"})
    return FileResponse(p, media_type="video/mp2t", headers={"Cache-Control": "no-cache"})


# event / PPV feeds that have no channel number: played by stream key
def _feed_row(key):
    rows = guide.stream_rows([key])
    if not rows:
        raise HTTPException(404, "Unknown feed")
    return rows[0]


@app.get("/api/feed/stream")
async def api_feed_stream(request: Request, key: str, client: str = "", mode: str = "", audio: str = "aac",
                          buf: int = -1, name: str = ""):
    r = await anyio.to_thread.run_sync(_feed_row, key)
    return await _live(request, r, client, mode, audio, buf, name)


@app.get("/api/feed/hls")
async def api_feed_hls(key: str, client: str = "", mode: str = "", buf: int = -1, cc: int = 0, timeshift: int = 0):
    r = await anyio.to_thread.run_sync(_feed_row, key)
    return await _hls(r, client, mode, buf, "Not live", cc=cc, timeshift=timeshift)


@app.get("/api/busy")
def api_busy(number: int | None = None, key: str = "", vod_id: str = "", client: str = "", mode: str = "",
             audio: str = "aac"):
    """After a channel, feed or On Demand title wouldn't start: if that's because every connection its
    playlists allow is in use, what is using them (so the screen can offer to watch that instead)."""
    if number is not None:
        c = guide.channel(number)
        rows = guide.stream_rows(c["streams"]) if c else []
    elif key:
        rows = guide.stream_rows([key])
    elif vod_id:
        it = vod.item(vod_id)
        rows = [{"source_id": it["source_id"]}] if it else []
    else:
        rows = []
    return {"full": connections.busy(rows, client, mode or None, audio)}


@app.post("/api/mv/plan")
def api_mv_plan(client: str = Body(...), tiles: list = Body([]), want: dict = Body(...), slot: int = Body(...)):
    """Multiview: which feed a channel should play from in tile `slot` of this screen, and which of its
    other tiles move to another playlist first to make room (multiview.plan)."""
    if not client or multiview.SEP in client:
        raise HTTPException(400, "Unknown screen")
    if not 1 <= slot <= multiview.MAX_TILES:
        raise HTTPException(400, "Unknown tile")
    cap = multiview.capacity()
    if cap < 2:
        raise HTTPException(409, "Multiview is turned off in Setup › Settings › Screens" if not config.get("multiview_enabled", True)
                            else "Your playlists allow one channel at a time")
    if not isinstance(want, dict) or not (want.get("key") or isinstance(want.get("number"), int)):
        raise HTTPException(400, "Pick a channel")
    clean = []
    for t in tiles[:multiview.MAX_TILES]:
        if isinstance(t, dict) and isinstance(t.get("slot"), int):
            alt = t.get("alt") if isinstance(t.get("alt"), int) else 0
            clean.append({"slot": t["slot"], "number": t.get("number") if isinstance(t.get("number"), int) else None,
                          "key": str(t.get("key") or "") or None, "alt": alt})
    if len({t["slot"] for t in clean} | {slot}) > cap:
        raise HTTPException(409, f"There's room for {cap} channels at once")
    want = {"number": want.get("number") if isinstance(want.get("number"), int) else None, "key": str(want.get("key") or "") or None}
    return multiview.plan(client, clean, want, slot)


@app.get("/api/mv/room")
def api_mv_room():
    """Multiview's "+ Add" tile: connections in use on each playlist that has a limit."""
    return multiview.room()


@app.get("/api/mv/stream")
async def api_mv_stream(request: Request, client: str = "", layout: str = "grid", tiles: str = "[]", sound: int = 1,
                        mode: str = "", name: str = ""):
    """Multiview for a screen that plays one video at a time (the Roku): its pictures tiled into one
    MPEG-TS stream (mvstream). `tiles`: JSON [{"slot", "number" | "key", "alt"}] in place order (place 1
    is the big one); `sound`: the slot whose sound is heard (POST /api/mv/sound changes it while it plays);
    mode=roku720: 1280x720, else 1920x1080."""
    if not client or multiview.SEP in client:
        raise HTTPException(400, "Unknown screen")
    if layout not in mvstream.PLACES:
        raise HTTPException(400, "Unknown layout")
    try:
        specs = mvstream.parse_tiles(tiles)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    cap = multiview.capacity()
    if cap < 2:
        raise HTTPException(409, "Multiview is turned off in Setup › Settings › Screens" if not config.get("multiview_enabled", True)
                            else "Your playlists allow one channel at a time")
    if len(specs) > min(cap, len(mvstream.PLACES[layout])):
        raise HTTPException(409, f"There's room for {min(cap, len(mvstream.PLACES[layout]))} channels in that layout")
    connections.name_client(client, name)
    w, h = (1280, 720) if mode == "roku720" else (1920, 1080)
    try:
        got = await anyio.to_thread.run_sync(lambda: mvstream.start(client, layout, specs, sound, w, h))
    except OSError as e:            # ffmpeg missing
        raise HTTPException(502, str(e)) from None
    if got is None:
        raise HTTPException(503, "None of the pictures has a signal")
    _scr, gen, proc = got
    return LiveResponse(mvstream.read(proc, request), media_type="video/mp2t", headers={"Cache-Control": "no-store"},
                        cleanup=lambda: mvstream.ended(client, gen))


@app.post("/api/mv/sound")
def api_mv_sound(client: str = Body(...), slot: int = Body(...)):
    """Multiview's tiled stream (mvstream): picture `slot`'s sound is heard now, without restarting it.
    {"ok": false} when the screen has no tiled stream playing (it asks for the stream again instead)."""
    return {"ok": mvstream.set_sound(client, slot)}


@app.get("/api/mv/status")
def api_mv_status(client: str = ""):
    """How a screen's tiled multiview pictures are doing (mvstream): {"on", "tiles": [{"slot", "ok", "why"}]}."""
    return mvstream.status(client)


# ------------------------------------------------------------------ search, sports & PPV
@app.get("/api/search")
def api_search(q: str = ""):
    return {**sports.search(q), "vod": vod.search(q)}


@app.get("/api/sports")
def api_sports(tab: str = ""):
    if tab not in ("", "now", "up", "ch", "ev"):
        raise HTTPException(400, "Unknown tab")
    return sports.overview(tab, why="screen")


@app.get("/api/sports/leagues")
def api_sports_leagues():
    return scoreboard.league_list()


@app.get("/api/sports/teams")
def api_sports_teams(league: str):
    """Every team of a league, for Settings › Favorite teams."""
    if league not in scoreboard.LEAGUES:
        raise HTTPException(404, "Unknown league")
    try:
        return scoreboard.teams(league)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Couldn't get the teams from ESPN: {e}")


@app.get("/api/sports/stats")
def api_sports_stats(ch: str = "", feed: str = "", id: str = ""):
    """Box score of the game on channel `ch` or event feed `feed` (or game `id`), for the stats panel
    while watching, and the other live games. "game" is null when the scoreboard doesn't know a game
    there; "others" still lists every live game, so the panel can open on its Live scores tab.
    "enabled" is false when no leagues or favorite teams are picked in Setup › Settings › Sports."""
    # "fight" (only when there is one): a wrestling or fight show's card from TheSportsDB (fightdb), when no
    # scoreboard game is there. Without one the answer is what it always was.
    if config.get("sports_spoiler_free"):
        return {"game": None, "others": [], "enabled": False}
    fight = None if id or not fightdb.selected() else gamestats.fight_for(ch=ch, feed=feed)
    extra = {"fight": fight} if fight else {}
    if not scoreboard.selected():
        return {"game": None, "others": [], "enabled": bool(fight), **extra}
    gid = id or gamestats.game_for(ch=ch, feed=feed)
    game = gamestats.summary(gid) if gid else None
    return {"game": game, "others": gamestats.others(gid if game else None), "enabled": True,
            **({} if game else extra)}


@app.get("/api/sports/promotions")
def api_sports_promotions():
    """Setup › Sports: the wrestling and fight promotions whose cards can be read from TheSportsDB."""
    return fightdb.promotion_list()


@app.get("/api/sports/places")
def api_sports_places(ch: str = "", feed: str = ""):
    """The other channels and event feeds showing the game on channel `ch` or event feed `feed`, so
    the TV's Switch feed dialog can offer them. {"game": null} when no game the scoreboard knows is on."""
    if not scoreboard.selected() or not (ch or feed):
        return {"game": None}
    return {"game": gamestats.places(ch=ch, feed=feed)}


@app.get("/api/sports/alerts")
def api_sports_alerts():
    """Favorite teams' games on now or starting soon; each TV screen pops one up when it starts."""
    return sports.favorite_alerts()


@app.get("/api/sports/recording-alerts")
def api_sports_recording_alerts():
    if not dvr.enabled() or not config.get("sports_recording_alerts"):
        return []
    now = int(time.time())
    return db.rows("""SELECT r.id, r.number, r.channel_name, r.title, r.subtitle, r.start, r.stop
                      FROM sports_recordings s JOIN recordings r ON r.id=s.recording_id
                      WHERE r.status IN ('scheduled','recording') AND r.start BETWEEN ? AND ? ORDER BY r.start""",
                   (now, now + 900))


@app.get("/api/sports/group")
def api_sports_group(name: str):
    g = sports.group_feeds(name)
    if not g:
        raise HTTPException(404)
    return g


@app.post("/api/sports/check")
def api_sports_check(group: str = Body("", embed=True)):
    return {"started": sports.start_check(group or None), **sports.check_state}


@app.get("/api/sports/check")
def api_sports_check_state():
    return sports.check_state


@app.get("/api/preview/{key:path}")
async def api_preview(request: Request, key: str, client: str = ""):
    rows = await anyio.to_thread.run_sync(guide.stream_rows, [key])
    if not rows:
        raise HTTPException(404)
    return await _live(request, rows[0], client, "", "aac", -1)


@app.post("/api/clientlog")
async def api_clientlog(request: Request):
    """Errors from the TV page (sent with sendBeacon), so lock-ups show up in tunerbox.log."""
    try:
        d = json.loads((await request.body())[:2000] or b"{}")
    except ValueError:
        d = {}
    log.warning("Page: %s [%s]", str(d.get("msg", ""))[:500], str(d.get("ua", ""))[:120])
    return {"ok": True}


@app.post("/api/stop")
def api_stop(client: str = Body(..., embed=True)):
    stop_client(client)
    hls.stop_client(client)
    return {"ok": True}


@app.get("/api/direct/{number}")
def api_direct(request: Request, number: int, alt: int = 0):
    """Original stream URL (for 'open in VLC/mpv'). It can hold the provider login, so with the setup
    lock on only this PC and paired phones get it."""
    if config.get("require_pairing"):
        _trusted(request)
    c = guide.channel(number)
    rows = guide.stream_rows(c["streams"]) if c else []
    if alt >= len(rows):
        raise HTTPException(404)
    return {"url": rows[alt]["url"].split("|")[0]}


# ------------------------------------------------------------------ lineup mapping (setup)
@app.get("/api/lineup")
def api_lineup():
    maps = {m["number"]: m for m in db.rows("SELECT * FROM mappings")}
    streams = {s["key"]: s for s in db.rows(
        """SELECT s.key, s.name, s.grp, s.status, s.tvg_id, s.logo, src.name AS source_name
           FROM streams s JOIN sources src ON src.id=s.source_id WHERE src.enabled=1""")}   # as the TV sees them
    removed = matcher.rejected()
    ordered = matcher.feed_order()
    scores = {(r["number"], r["stream_key"]): r["score"] for r in db.rows("SELECT * FROM feed_scores")}
    out = []
    for ch in lineup.all_channels():
        m = maps.get(ch["number"]) or {}
        s = streams.get(m.get("stream_key"))
        alts = json.loads(m.get("alt_keys") or "[]")
        # main first, then backups, each with how well it matched (None: not known, e.g. picked by hand)
        feeds = [{**streams[k], "score": scores.get((ch["number"], k))}
                 for k in [m.get("stream_key")] + alts if k in streams]
        out.append({**ch, "mode": m.get("mode", ""), "score": m.get("score", 0), "reason": m.get("reason", ""),
                    "stream": s, "alts": len(alts), "feeds": feeds, "removed": len(removed.get(ch["number"], ())),
                    "ordered": bool(ordered.get(ch["number"]))})
    return out


@app.get("/api/suggest")
def api_suggest(number: int | None = None, q: str = "", limit: int = 60, source_id: int | None = None):
    return matcher.suggest(number, q, limit, source_id)


@app.post("/api/mapping")
def api_mapping(number: int = Body(...), stream_key: str | None = Body(None), mode: str = Body("manual")):
    db.run("DELETE FROM feed_order WHERE number=?", (number,))     # a new choice starts from the match's own order
    if mode == "auto":
        db.run("DELETE FROM mappings WHERE number=?", (number,))
        jobs.rematch()
    elif mode == "none":
        db.run("INSERT OR REPLACE INTO mappings(number, stream_key, alt_keys, mode, score, reason) VALUES (?,?,?,?,?,?)",
               (number, None, "[]", "none", 0, "turned off"))
    else:
        if not db.one("SELECT key FROM streams WHERE key=?", (stream_key,)):
            raise HTTPException(400, "Unknown stream")
        db.run("INSERT OR REPLACE INTO mappings(number, stream_key, alt_keys, mode, score, reason) VALUES (?,?,?,?,?,?)",
               (number, stream_key, "[]", "manual", 100, "manual"))
    if mode != "auto":
        matcher.rebuild_extras()
    guide.invalidate()
    return {"ok": True}


@app.post("/api/mapping/remove-feed")
def api_mapping_remove_feed(number: int = Body(...), stream_key: str = Body(...)):
    """Take a wrongly matched feed (main or backup) off an auto-matched channel, for good: re-matching and
    scans skip it. Removing the main feed makes the first backup the main one."""
    m = db.one("SELECT * FROM mappings WHERE number=?", (number,))
    if not m or m["mode"] != "auto":
        raise HTTPException(400, "Only automatically matched channels have feeds to remove")
    keys = [m["stream_key"]] + json.loads(m["alt_keys"] or "[]")
    if stream_key not in keys:
        raise HTTPException(404, "That feed isn't on this channel")
    db.run("INSERT OR IGNORE INTO rejected_feeds(number, stream_key) VALUES (?,?)", (number, stream_key))
    db.run("DELETE FROM feed_order WHERE number=? AND stream_key=?", (number, stream_key))
    keys.remove(stream_key)
    if not keys:
        db.run("DELETE FROM mappings WHERE number=?", (number,))
    elif stream_key == m["stream_key"]:
        db.run("UPDATE mappings SET stream_key=?, alt_keys=?, reason=? WHERE number=?",
               (keys[0], json.dumps(keys[1:]), "backup moved up (main feed removed)", number))
    else:
        db.run("UPDATE mappings SET alt_keys=? WHERE number=?", (json.dumps(keys[1:]), number))
    matcher.rebuild_extras()
    guide.invalidate()
    return {"ok": True}


@app.post("/api/mapping/feed-order")
def api_mapping_feed_order(number: int = Body(...), keys: list[str] = Body(...)):
    """Choose the main feed and the order the backups are tried in, on an auto-matched channel. Re-matching
    keeps it (feeds found later go after these). An empty list goes back to the best-match order."""
    m = db.one("SELECT * FROM mappings WHERE number=?", (number,))
    if not m or m["mode"] != "auto":
        raise HTTPException(400, "Only automatically matched channels have feeds to order")
    if not keys:
        db.run("DELETE FROM feed_order WHERE number=?", (number,))
        jobs.rematch()
        return {"ok": True}
    current = [m["stream_key"]] + json.loads(m["alt_keys"] or "[]")
    # feeds on a switched-off playlist aren't listed in Setup or played: they keep their place after these
    on = {r["key"] for r in db.rows(
        f"""SELECT s.key FROM streams s JOIN sources src ON src.id=s.source_id
            WHERE src.enabled=1 AND s.key IN ({",".join("?" * len(current))})""", tuple(current))}
    shown = [k for k in current if k in on]
    if len(keys) != len(set(keys)) or set(keys) != set(shown):
        raise HTTPException(400, "The list must hold each of this channel's feeds once")
    keys = keys + [k for k in current if k not in on]
    with db.conn() as c:
        c.execute("DELETE FROM feed_order WHERE number=?", (number,))
        c.executemany("INSERT INTO feed_order(number, stream_key, pos) VALUES (?,?,?)",
                      [(number, k, i) for i, k in enumerate(keys)])
        c.execute("UPDATE mappings SET stream_key=?, alt_keys=? WHERE number=?", (keys[0], json.dumps(keys[1:]), number))
    guide.invalidate()
    return {"ok": True}


@app.post("/api/mapping/restore-feeds")
def api_mapping_restore_feeds(number: int = Body(..., embed=True)):
    """Let auto match use the feeds removed from this channel again (re-matches)."""
    db.run("DELETE FROM rejected_feeds WHERE number=?", (number,))
    m = db.one("SELECT mode FROM mappings WHERE number=?", (number,))
    if not m or m["mode"] == "auto":
        jobs.rematch()
    return {"ok": True}


@app.get("/api/extras")
def api_extras():
    return db.rows("""SELECT e.number, e.enabled, e.stream_key, s.name, s.grp, s.status, s.logo, s.tvg_id,
                             src.name AS source_name
                      FROM extras e JOIN streams s ON s.key=e.stream_key JOIN sources src ON src.id=s.source_id
                      WHERE e.active=1 ORDER BY e.number""")


@app.post("/api/extras")
def api_extras_update(stream_key: str = Body(...), number: int | None = Body(None), enabled: bool | None = Body(None)):
    if number is not None:
        clash = db.one("SELECT stream_key FROM extras WHERE number=? AND stream_key!=?", (number, stream_key))
        if clash or db.one("SELECT 1 FROM lineup WHERE number=?", (number,)):
            raise HTTPException(400, f"Channel {number} is already taken")
        db.run("UPDATE extras SET number=? WHERE stream_key=?", (number, stream_key))
    if enabled is not None:
        db.run("UPDATE extras SET enabled=? WHERE stream_key=?", (int(enabled), stream_key))
    guide.invalidate()
    return {"ok": True}


@app.post("/api/extras/bulk")
def api_extras_bulk(group: str = Body(...), enabled: bool = Body(...)):
    db.run("""UPDATE extras SET enabled=? WHERE stream_key IN (SELECT key FROM streams WHERE grp=?)""",
           (int(enabled), group))
    guide.invalidate()
    return {"ok": True}


# ------------------------------------------------------------------ sources
@app.get("/api/sources")
def api_sources():
    out = db.rows(f"SELECT * FROM sources ORDER BY {sources.ORDER}")
    for s in out:
        s["password"] = "••••" if s["password"] else ""
        s["count"] = db.one("SELECT count(*) n FROM streams WHERE source_id=?", (s["id"],))["n"]
        s["hidden"] = len(sources.hidden_groups(s))
        s["vod"] = vod.source_stats(s)
        s["conn_auto"] = connections.auto_limit(s)       # what the provider / device says, shown as "Automatic (2)"
        if s["type"] == "xtream":
            s["account"] = sources.account(s)            # expiry date, status, trial (read at each scan)
            if s["enabled"] and time.time() - ((s["account"] or {}).get("checked") or 0) > sources.ACCOUNT_TTL:
                full = db.one("SELECT * FROM sources WHERE id=?", (s["id"],))     # with the real password
                sources.refresh_account_later(full)
        s.pop("hidden_groups", None)
        s.pop("vod_hidden", None)
    return out


def _disk_path_ok(request, type_, url):
    """A playlist that's a file on this computer (not a web address) is read from its disk: only this PC
    or a paired device may point TunerBox at files."""
    url = (url or "").strip()
    if type_ == "m3u" and url and not re.match(r"^https?://", url, re.I) and not remote.can_pair(request):
        raise HTTPException(403, "Playlist files on disk can only be added on the TunerBox PC or a paired device "
                                 "while Setup is locked. Use a web address (http://…), or pair this device in Setup › Phones.")


def _address_ok(type_, url):
    """Catch an address pasted into one that was already there ("example.com/https://example.com/list.m3u"):
    it would be saved, read as a file that isn't there, and give no channels."""
    url = (url or "").strip()
    if type_ in ("m3u", "xtream") and "://" in url and not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        raise HTTPException(400, "That address doesn't look right: it has a second address inside it "
                                 f"({url[:60]}). Clear the box and paste the address again.")


@app.post("/api/sources")
def api_add_source(request: Request, data: dict = Body(...)):
    if not data.get("url"):
        raise HTTPException(400, "URL / server is required")
    _address_ok(data.get("type", "m3u"), data["url"])
    _disk_path_ok(request, data.get("type", "m3u"), data["url"])
    try:
        sid = sources.add_source(data.get("name", ""), data.get("type", "m3u"), data["url"].strip(),
                                 data.get("username", "").strip(), data.get("password", "").strip(),
                                 data.get("exclude_groups", ""), data.get("xtream_format", "ts"),
                                 data.get("video_mode") or None)
    except Exception as e:  # noqa: BLE001
        if data.get("type") == "hdhomerun":
            raise HTTPException(400, f"Can't reach an HDHomeRun at {data['url'].strip()}: {e}")
        raise
    return {"id": sid}


@app.get("/api/sources/export")
def api_export_sources(request: Request):
    """Download every playlist (logins included) as a JSON file. The file holds passwords, so the same devices
    as pairing may: this PC and paired phones; on a server without a screen (Docker), also any
    browser on the home network until Lock setup is on."""
    if not remote.can_pair(request):
        raise HTTPException(403, "Export from the TunerBox PC or a paired phone (Setup › Phones)")
    body = json.dumps(sources.export_sources(), indent=2, ensure_ascii=False)
    name = f"tunerbox-playlists-{time.strftime('%Y-%m-%d')}.json"
    return Response(body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.post("/api/sources/import")
def api_import_sources(request: Request, data: dict = Body(...)):
    for pl in (data.get("playlists") or []) if isinstance(data, dict) else []:
        if isinstance(pl, dict):
            _disk_path_ok(request, pl.get("type", "m3u"), str(pl.get("url") or ""))
    try:
        r = sources.import_sources(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    guide.invalidate()
    if r["added"] or r["updated"]:
        r["job"] = "scan" if jobs.scan(queue=True) else ""        # read the new / changed playlists
    return r


@app.put("/api/sources/order")
def api_source_order(data: dict = Body(...)):
    """Setup › Playlists ↑/↓: the playlists in priority order ({"ids": [...]}, every playlist, first first).
    When playlists carry an equally good feed for a channel, the first playlist's is used, so match again."""
    ids = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids) or not sources.set_order(ids):
        raise HTTPException(400, "Send every playlist's id, in the order wanted")
    guide.invalidate()
    return {"ok": True, "job": "match" if jobs.rematch(queue=True) else ""}


@app.get("/api/hdhomerun/discover")
def api_hdhr_discover():
    return sources.discover_hdhomerun()


@app.patch("/api/sources/{sid}")
def api_edit_source(request: Request, sid: int, data: dict = Body(...)):
    before = db.one("SELECT * FROM sources WHERE id=?", (sid,))
    if not before:
        raise HTTPException(404)
    if isinstance(data.get("url"), str) and data["url"].strip() != before["url"]:
        _address_ok(before["type"], data["url"])
        _disk_path_ok(request, before["type"], data["url"])
    for k in ("name", "url", "username", "password"):
        if isinstance(data.get(k), str):
            data[k] = data[k].strip()
    if "password" in data and data["password"] in ("", "••••"):
        data.pop("password")                    # left blank in the Edit form: keep the saved one
    if "name" in data and not data["name"]:
        raise HTTPException(400, "Give the playlist a name")
    if "url" in data:
        if not data["url"]:
            raise HTTPException(400, "URL / server is required")
        if before["type"] == "hdhomerun" and data["url"] != before["url"]:
            try:
                sources.hdhr_info(data["url"])      # fail now, with a clear message, if it isn't a tuner
            except Exception as e:  # noqa: BLE001
                raise HTTPException(400, f"Can't reach an HDHomeRun at {data['url']}: {e}") from None
            data["url"] = sources.hdhr_base(data["url"])
    if "max_conn" in data:
        try:
            data["max_conn"] = max(0, min(int(data["max_conn"] or 0), 99))
        except (TypeError, ValueError):
            raise HTTPException(400, "Connections must be a number") from None
    for k in ("name", "url", "username", "password", "exclude_groups", "xtream_format", "enabled", "video_mode", "max_conn"):
        if k in data:
            db.run(f"UPDATE sources SET {k}=? WHERE id=?", (data[k], sid))
    job = ""
    src = db.one("SELECT * FROM sources WHERE id=?", (sid,))
    if any(k in data and data[k] != before[k] for k in ("url", "username", "password", "xtream_format")):
        job = "scan" if jobs.scan(queue=True, source_id=sid) else ""      # a new address or login: read it again
    turned = {k: int(bool(data[k])) for k in ("vod_movies", "vod_series") if src and k in data and int(bool(data[k])) != src[k]}
    if turned:              # On Demand switched on or off for this playlist
        for k, on in turned.items():
            db.run(f"UPDATE sources SET {k}=? WHERE id=?", (on, sid))
            if not on:
                vod.clear(sid, vod.KINDS if src["type"] != "xtream" else ("movie",) if k == "vod_movies" else ("series",))
        if src["type"] != "xtream":
            job = "refresh" if jobs.quick_refresh(queue=True) else ""     # its video files move between channels and On Demand
        elif any(turned.values()):
            kinds = tuple(k for k, key in (("movie", "vod_movies"), ("series", "vod_series")) if turned.get(key))
            job = "vod" if jobs.vod_scan(sid, kinds) else ""
    guide.invalidate()
    return {"ok": True, "job": job}


def _kind(kind):
    if kind not in vod.KINDS:
        raise HTTPException(400, "Unknown kind")
    return kind


@app.get("/api/sources/{sid}/vod-cats")
def api_source_vod_cats(sid: int, kind: str = "movie"):
    g = vod.cats(sid, _kind(kind))
    if not g:
        raise HTTPException(404)
    return g


@app.put("/api/sources/{sid}/vod-cats")
def api_source_vod_cats_save(sid: int, hidden: list[str] = Body(..., embed=True), kind: str = "movie"):
    r = vod.set_hidden(sid, hidden, _kind(kind))
    if r is None:
        raise HTTPException(404)
    if r.pop("missing"):    # shown again, but never read (hidden since before titles were kept): read them
        src = db.one("SELECT type FROM sources WHERE id=?", (sid,))
        r["job"] = ("vod" if jobs.vod_scan(sid, (kind,)) else "") if src["type"] == "xtream" \
            else ("refresh" if jobs.quick_refresh(queue=True) else "")
    return r


@app.get("/api/sources/{sid}/vod-tags")
def api_source_vod_tags(sid: int):
    g = vod.tags(sid)
    if not g:
        raise HTTPException(404)
    return g


@app.put("/api/sources/{sid}/vod-tags")
def api_source_vod_tags_save(sid: int, hidden: list[str] = Body(..., embed=True)):
    r = vod.set_tags(sid, hidden)
    if r is None:
        raise HTTPException(404)
    return r


@app.get("/api/sources/{sid}/groups")
def api_source_groups(sid: int):
    g = sources.groups(sid)
    if not g:
        raise HTTPException(404)
    return g


@app.put("/api/sources/{sid}/groups")
def api_source_groups_save(sid: int, hidden: list[str] = Body(..., embed=True)):
    r = sources.set_hidden_groups(sid, hidden)
    if r is None:
        raise HTTPException(404)
    guide.invalidate()
    if r["shown_again"]:
        r["job"] = "scan" if jobs.scan(queue=True, source_id=sid) else ""        # the playlist has to be read again
    elif r["newly_hidden"]:
        r["job"] = "match" if jobs.rematch() else ""     # re-match + renumber without those groups
    return r


@app.delete("/api/sources/{sid}")
def api_del_source(sid: int):
    db.run("DELETE FROM streams WHERE source_id=?", (sid,))
    db.run("DELETE FROM sources WHERE id=?", (sid,))
    vod.clear(sid)
    guide.invalidate()
    return {"ok": True}


# ------------------------------------------------------------------ jobs & settings
@app.post("/api/jobs/{name}")
def api_job(name: str, force: int = 0, source: int = 0):
    # source: a playlist just added: read only that one (Setup's Add playlist)
    fn = {"scan": lambda: jobs.scan(bool(force), queue=True, source_id=source or None), "epg": jobs.refresh_epg, "match": jobs.rematch, "refresh": jobs.quick_refresh,
          "vod": jobs.vod_scan}.get(name)
    if not fn:
        raise HTTPException(404)
    started = fn()
    return {"started": started, **({"after": jobs.running_what()} if started == "queued" else {})}


@app.get("/api/log")
def api_log(request: Request, after: int = -1):
    """Setup › Log: the log's newest lines, then what's added after `pos` (logins and keys hidden)."""
    if config.get("require_pairing") and not remote.trusted(request):
        raise HTTPException(403, "Pair this device first (Setup › Phones on the TunerBox PC)")
    return logview.tail(after)


@app.get("/api/jobs")
def api_jobs():
    """The main lane's job (playlists, On Demand, the guide) at the top; My Library's own lane under "library", and
    grabbing its video details under "videos" (`resume_at`: when it starts again after the NAS stopped answering)."""
    return {**jobs.state, "library": dict(jobs.lib_state), "videos": {**jobs.vid_state, "resume_at": int(library.resume_at)},
            "epg_updated": int(db.get_meta("epg_updated", 0) or 0),
            "scan_updated": int(db.get_meta("scan_updated", 0) or 0)}


def _public_settings():
    # vod_available: some playlist has On Demand turned on (screens leave On Demand out otherwise).
    # multiview_max: how many channels a TV screen may show at once (1: no multiview). Both read-only.
    return {**{k: v for k, v in config.load().items() if k != "devices"}, "vod_available": vod.enabled(),
            "multiview_max": multiview.capacity()}


def _dvr_on():
    if not dvr.enabled():
        raise HTTPException(409, "Recordings are turned off. Turn them on in Setup › Settings › DVR.")


@app.get("/api/settings")
def api_settings():
    return _public_settings()


@app.post("/api/settings")
def api_save_settings(request: Request, data: dict = Body(...)):
    try:
        # a NAS has no "PC": there the home network (until locked) and paired devices stand in for it.
        # The lock itself only from the PC or a paired device, so whoever turns it on can still get in.
        if ("require_pairing" in data and bool(data["require_pairing"]) != bool(config.get("require_pairing"))
                and not remote.trusted(request)):
            raise PermissionError("Pair this browser first (Setup › Phones), so it can still change things "
                                  "once Setup is locked")
        data = config.clean_changes(data, from_pc=remote.acts_as_pc(request))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    before = (config.get("gracenote") or {}).get("lineup_id") or ""
    leagues = scoreboard.selected()
    fav_teams = config.get("sports_teams")
    promos = fightdb.selected()
    adult = config.get("vod_show_adult")
    config.update(data)
    if config.get("vod_show_adult") != adult:
        jobs.vod_scan()             # adult titles are left out (or kept) while the lists are read
    if scoreboard.selected() != leagues or config.get("sports_teams") != fav_teams:
        scoreboard.tick(force=True)     # fetch the newly picked leagues (and teams' games) now, not at the next refresh
    if fightdb.selected() != promos and fightdb.selected():
        fightdb.tick(force=True)        # read the newly picked promotions' shows now
    after = (config.get("gracenote") or {}).get("lineup_id") or ""
    if before and after != before:
        # a different provider has different channel numbers: drop the old ones (your
        # channels.csv, if any, is read again); the next scan loads the new provider's
        with db.conn() as c:
            c.execute("DELETE FROM lineup")
            c.execute("DELETE FROM programs WHERE channel LIKE 'gn:%'")
        db.set_meta("gn_lineup", "")
        lineup.load_csv()
    guide.invalidate()
    return _public_settings()


# ------------------------------------------------------------------ phone pairing + remote
def _pc_only(request: Request):
    if not remote.is_pc(request):
        raise HTTPException(403, "Only on the TunerBox PC")


def _manager(request: Request):
    """Pairing and the paired-phone list (see remote.can_pair)."""
    if not remote.can_pair(request):
        raise HTTPException(403, "Only on the TunerBox PC or a paired phone")


def _trusted(request: Request):
    if not remote.trusted(request):
        raise HTTPException(401, "Pair this phone first")


@app.get("/api/me")
def api_me(request: Request):
    d = remote.device(request)
    return {"pc": remote.is_pc(request), "paired": bool(d), "name": d["name"] if d else None,
            "manage": remote.can_pair(request), "admin": remote.acts_as_pc(request), "server": remote.trust_lan(),
            "require_pairing": bool(config.get("require_pairing")), "http_base": _http_base(request)}


@app.get("/api/https")
def api_https():
    """Setup › Settings › HTTPS: on or off, the port, any problem, what the certificate covers."""
    return https.status()


@app.get("/tunerbox-ca.crt")
def api_https_ca():
    """TunerBox's certificate authority, for a phone or PC to trust once (only the public certificate)."""
    path = https.ca_file()
    if not path.exists():
        try:
            https.ensure()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, f"Couldn't make the certificate: {e}") from e
    return FileResponse(path, media_type="application/x-x509-ca-cert", filename="tunerbox-ca.crt",
                        headers={"Cache-Control": "no-store"})


IMG_MAX = 5_000_000
_img_lock = threading.Lock()


def _img_fetch(u):
    """A picture from a plain-http site, kept on disk a day (logos, posters): pages on the HTTPS port
    can't load http pictures themselves. Only images, at most 5 MB."""
    key = hashlib.sha1(u.encode("utf-8")).hexdigest()
    folder = config.DATA / "cache" / "img"
    path, kind = folder / key, folder / f"{key}.type"
    if path.exists() and kind.exists() and time.time() - path.stat().st_mtime < 86400:
        return path, kind.read_text(encoding="utf-8")
    try:
        with httpx.stream("GET", u, timeout=10, follow_redirects=True,
                          headers={"User-Agent": config.get("user_agent") or "TunerBox"}) as r:
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if r.status_code != 200 or not ctype.startswith("image/") or ctype == "image/svg+xml":
                return None, ""
            data = b""
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > IMG_MAX:
                    return None, ""
    except (httpx.HTTPError, OSError):
        return None, ""
    with _img_lock:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f"{key}.part"
        tmp.write_bytes(data)
        tmp.replace(path)
        kind.write_text(ctype, encoding="utf-8")
    return path, ctype


@app.get("/api/img")
async def api_img(u: str):
    if not u.lower().startswith("http://") or len(u) > 2000:
        raise HTTPException(400, "Only http:// pictures")
    path, ctype = await anyio.to_thread.run_sync(_img_fetch, u)
    if not path:
        raise HTTPException(404)
    return FileResponse(path, media_type=ctype, headers={"Cache-Control": "public, max-age=86400",
                                                         "X-Content-Type-Options": "nosniff"})


@app.post("/api/pair/start")
def api_pair_start(request: Request):
    _manager(request)
    p = remote.start_pairing()
    # always plain http (a phone scanning it needs no certificate), even when Setup is open over HTTPS
    port = https.http_port() if request.url.scheme == "https" else (request.url.port or config.get("port", 8642))
    # the address this browser used (a NAS's own address, not the container's), else this PC's
    host = request.url.hostname or ""
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        host = remote.lan_ip()
    if ":" in host:                 # IPv6 literal
        host = f"[{host}]"
    base = f"http://{host}:{port}"
    link = f"{base}/pair#{p['code']}.{p['key']}"
    return {"code": p["code"], "expires": p["expires"], "url": link, "address": f"{base}/pair",
            "qr": remote.qr_svg(link)}


@app.get("/api/pair/state")
def api_pair_state(request: Request):
    _manager(request)
    return {**remote.pairing_state(), "devices": remote.devices()}


@app.post("/api/pair/cancel")
def api_pair_cancel(request: Request):
    _manager(request)
    remote.cancel_pairing()
    return {"ok": True}


@app.post("/api/pair/complete")
def api_pair_complete(request: Request, code: str = Body(...), name: str = Body("Phone"), key: str = Body("")):
    try:
        token = remote.complete_pairing(code, name, key)
    except ValueError as e:
        raise HTTPException(403, str(e))
    log.info("Phone paired: %s from %s", name[:40], request.client.host if request.client else "?")
    resp = JSONResponse({"ok": True})
    resp.set_cookie(remote.COOKIE, token, max_age=60 * 60 * 24 * 365 * 5, httponly=True, samesite="lax", path="/")
    return resp


@app.post("/api/pair/forget")
def api_pair_forget(request: Request):
    """A phone un-pairing itself."""
    d = remote.device(request)
    if d:
        remote.remove_device(d["id"])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(remote.COOKIE, path="/")
    return resp


@app.get("/api/devices")
def api_devices(request: Request):
    _manager(request)
    return remote.devices()


@app.patch("/api/devices/{did}")
def api_device_rename(request: Request, did: str, name: str = Body(..., embed=True)):
    _manager(request)
    remote.rename_device(did, name)
    return remote.devices()


@app.delete("/api/devices/{did}")
def api_device_remove(request: Request, did: str):
    _manager(request)
    remote.remove_device(did)
    return remote.devices()


@app.get("/api/remote/events")
async def api_remote_events(request: Request, screen: str, name: str = ""):
    """Each TV screen listens here for the buttons a phone presses."""
    return LiveResponse(remote.events(request, screen[:40], name), media_type="text/event-stream",
                        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/api/remote/state")
async def api_remote_state(screen: str = Body(...), state: dict = Body(...)):
    remote.set_state(screen[:40], state)
    return {"ok": True}


@app.get("/api/remote/screens")
async def api_remote_screens(request: Request):
    _trusted(request)
    remote.phone_seen(request)
    return remote.screens()


@app.get("/api/idle")
def api_idle():
    """What keeps a TV screen from sleeping or starting its screensaver."""
    rec = len(dvr._active)
    phones = remote.phones_open()
    return {"recording": rec, "phones": phones, "busy": bool(rec or phones)}


@app.post("/api/remote/send")
async def api_remote_send(request: Request, screen: str = Body(...), cmd: dict = Body(...)):
    _trusted(request)
    remote.phone_seen(request)
    if cmd.get("type") not in ("key", "tune", "feed", "volume", "power"):
        raise HTTPException(400, "Unknown command")
    if not remote.send(screen, cmd):
        raise HTTPException(404, "That TV isn't on. Turn it on or pick another one.")
    return {"ok": True}


@app.get("/api/gracenote/providers")
def api_providers(zip: str, country: str = "USA"):
    return epg.gracenote_providers(zip, country)


@app.get("/api/stats")
def api_stats():
    return {
        "lineup": db.one("SELECT count(*) n FROM lineup")["n"],
        "mapped": db.one("SELECT count(*) n FROM mappings WHERE stream_key IS NOT NULL")["n"],
        "manual": db.one("SELECT count(*) n FROM mappings WHERE mode='manual'")["n"],
        "streams": db.one("SELECT count(*) n FROM streams")["n"],
        "working": db.one("SELECT count(*) n FROM streams WHERE status='ok'")["n"],
        "dead": db.one("SELECT count(*) n FROM streams WHERE status='dead'")["n"],
        "extras": db.one("SELECT count(*) n FROM extras WHERE active=1")["n"],
        "programs": db.one("SELECT count(*) n FROM programs")["n"],
    }


@app.get("/api/overview")
def api_overview():
    """Setup › Overview: is everything working? One request for the health cards."""
    maps = db.rows("SELECT mode, score, reason, stream_key FROM mappings")
    weak = sum(1 for m in maps if m["stream_key"] and m["mode"] == "auto" and (m["score"] < 92 or "network" in (m["reason"] or "").lower()))
    srcs = db.rows(f"SELECT id, name, type, enabled, status, updated_at FROM sources ORDER BY {sources.ORDER}")
    for s in srcs:
        s["count"] = db.one("SELECT count(*) n FROM streams WHERE source_id=?", (s["id"],))["n"]
    gn = config.get("gracenote") or {}
    recs = {r["status"]: r["n"] for r in db.rows("SELECT status, count(*) n FROM recordings WHERE status IN ('scheduled','recording') GROUP BY status")}
    vc = vod.counts()
    return {
        "lineup": db.one("SELECT count(*) n FROM lineup")["n"],
        "mapped": sum(1 for m in maps if m["stream_key"]), "manual": sum(1 for m in maps if m["mode"] == "manual"), "weak": weak,
        "extras": db.one("SELECT count(*) n FROM extras WHERE active=1")["n"],
        "playlists": srcs,
        "guide": {"programs": db.one("SELECT count(*) n FROM programs WHERE stop > ?", (int(time.time()),))["n"],
                  "updated": int(db.get_meta("epg_updated", 0) or 0), "gracenote": bool(gn.get("enabled")),
                  "postal_code": gn.get("postal_code", ""), "lineup_id": gn.get("lineup_id", "")},
        "scanned": int(db.get_meta("scan_updated", 0) or 0),
        "dvr": {"scheduled": recs.get("scheduled", 0), "recording": recs.get("recording", 0), "free": dvr._free_bytes()},
        "library": library.counts(), "libraries": len(library.shares()),
        "vod": {"movies": vc["movie"]["total"], "shows": vc["series"]["total"]},
        "local_channels": db.one("SELECT count(*) n FROM media_channels WHERE enabled=1")["n"],
    }


# ------------------------------------------------------------------ On Demand (movies and shows from the playlists)
@app.get("/api/vod")
def api_vod():
    return vod.counts()


@app.get("/api/vod/categories")
def api_vod_categories(kind: str = "movie"):
    return vod.categories(_kind(kind))


@app.get("/api/vod/titles")
def api_vod_titles(kind: str = "movie", cat: str | None = None, tab: str = "", offset: int = 0, limit: int = 120):
    if tab not in ("", "continue", "list"):
        raise HTTPException(400, "Unknown list")
    return vod.titles(_kind(kind), cat, tab, max(0, offset), max(1, min(limit, 500)))


@app.get("/api/vod/search")
def api_vod_search(q: str = "", limit: int = 60):
    return vod.search(q[:100], max(1, min(limit, 200)))


@app.get("/api/vod/for-program/{number}/{start}")
def api_vod_for_program(number: int, start: int):
    """The guide's show (channel `number`, the airing at `start`) in On Demand, to watch from the beginning or
    carry on from where the broadcast is. {"match": null} when it isn't there; {"match": {"show": id}} when the
    show is but not that episode. `slot`: the airing's start and stop, for working out how far in it is."""
    c = guide.channel(number)
    p = db.one("SELECT * FROM programs WHERE channel=? AND start<=? AND stop>?", (c["epg"], start, start)) \
        if c and c["epg"] and vod.enabled() else None
    m = vod.for_program(p["title"], p["subtitle"], p["episode"], p["category"]) if p else None
    if m and m.get("id"):
        it = vod.item(m["id"])
        if not it:
            m = None
        else:
            m.update({k: it[k] for k in ("title", "sub", "duration", "position")})
    return {"match": m, "slot": {"start": p["start"], "stop": p["stop"]} if p else None}


@app.get("/api/vod/title/{title_id}")
def api_vod_title(title_id: str):
    t = vod.title(title_id)
    if not t:
        raise HTTPException(404, "That title is no longer in the playlist")
    return t


@app.get("/api/vod/title/{title_id}/versions")
def api_vod_versions(title_id: str):
    """Pick a version: its versions, with the bitrate and length of each fetched from the provider."""
    v = vod.check_versions(title_id)
    if v is None:
        raise HTTPException(404, "That title is no longer in the playlist")
    return v


@app.get("/api/vod/peek/{version_id}")
def api_vod_peek(version_id: str, force: int = 0, client: str = "", again: int = 0):
    """Pick a version: one version's picture and sound, read from the start of its file (one at a time).
    `force` (Read details again): also one that couldn't be read earlier today. `client`: the screen asking
    ("mine" in the answer: only its own stream holds the connection, which it can let go of for the read)."""
    v = vod.peek(version_id, force=bool(force), client=client[:64], again=bool(again))
    if v is None:
        raise HTTPException(404, "That title is no longer in the playlist")
    return v


@app.get("/api/vod/poster/{title_id}")
async def api_vod_poster(title_id: str):
    """A small copy of a title's poster for TV grids (made once, then served from disk).
    Falls back to the provider's own image when it can't be shrunk."""
    path = await anyio.to_thread.run_sync(vod.poster_file, title_id)
    if path:
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})
    url = await anyio.to_thread.run_sync(vod.poster_url, title_id)
    if url.lower().startswith(("http://", "https://")):
        return RedirectResponse(url, status_code=302)
    raise HTTPException(404)


def _vod_item(item_id, prepare=False):
    if catchup.is_item(item_id):                    # a show from a channel's catch-up archive
        it = catchup.item(item_id)
        if not it:
            raise HTTPException(404, "That show is no longer in the channel's archive")
        return it
    it = (vod.prepare if prepare else vod.item)(item_id)
    if not it:
        raise HTTPException(404, "That title is no longer in the playlist")
    return it


def _vod_source(it, ss):
    """(address, start in it) to play an On Demand title or a catch-up show from ss seconds in."""
    if it.get("catchup"):
        return catchup.url_at(it, ss)
    return it["url"], ss


def _vod_label(it):
    return " · ".join(str(x) for x in (it.get("title"), it.get("sub")) if x)


def _log_play(it, ss, client, how):
    """One line in the log for each movie or episode started: Setup › Log shows what's playing."""
    where = "My Library" if library.is_library(it["source_id"]) else (
        (db.one("SELECT name FROM sources WHERE id=?", (it["source_id"],)) or {}).get("name") or "a playlist")
    at = f" from {int(ss // 3600)}:{int(ss % 3600 // 60):02d}:{int(ss % 60):02d}" if ss >= 1 else ""
    log.info("On Demand: playing %s (%s)%s for %s, %s", _vod_label(it) or "a title", where, at,
             connections.client_name(client) if client else "-", how)


@app.get("/api/vod/play/{item_id}")
def api_vod_play(item_id: str):
    """What the player needs before it starts: title, length, where to resume, the next episode."""
    it = _vod_item(item_id, prepare=True)
    return {k: v for k, v in it.items() if k not in ("url", "video_mode", "row")}     # the address holds the provider login


@app.get("/api/vod/stream/{item_id}")
async def api_vod_stream(request: Request, item_id: str, ss: float = 0.0, client: str = "", mode: str = "", a: int = 0,
                         name: str = ""):
    connections.name_client(client, name)
    it = await anyio.to_thread.run_sync(_vod_item, item_id)
    url, ss = await anyio.to_thread.run_sync(_vod_source, it, max(0.0, ss))
    if not url:
        raise HTTPException(404, "Can't play this")
    cmd = await anyio.to_thread.run_sync(          # off the event loop: the first call asks ffmpeg what it supports
        lambda: vod.stream_cmd(url, ss, mode or it["video_mode"] or None, catchup.pace(ss) if it.get("catchup") else None,
                               max(0, a)))
    proc = await _started(lambda: streaming.start_cmd(cmd, client or None, url, _vod_label(it), it["source_id"]))
    _log_play(it, ss, client, "streamed as MPEG-TS")
    # the movie's picture and sound, as ffmpeg reads them while it plays: kept for Pick a version
    keep = None if it.get("catchup") else (lambda text: vod.save_av(item_id, text))
    return LiveResponse(ffmpeg_stream(url, client or None, request=request, buffer=0, proc=proc, on_header=keep),
                        media_type="video/mp2t", headers={"Cache-Control": "no-store"},
                        cleanup=lambda: streaming.release(proc, client or None))


def _mv_vod(item_id, at):
    """mvstream: an On Demand title playing in a multiview picture, the way the full-screen player plays it."""
    it = _vod_item(item_id)
    url, ss = _vod_source(it, max(0.0, at))
    if not url:
        raise LookupError("Can't play this")
    cmd = vod.stream_cmd(url, ss, it["video_mode"] or None, catchup.pace(ss) if it.get("catchup") else None, 0)
    _log_play(it, ss, "", "in a multiview picture")
    return {"url": url, "cmd": cmd, "label": _vod_label(it), "source_id": it["source_id"],
            "duration": it.get("duration") or 0, "at": ss}


mvstream.vod_open = _mv_vod


@app.get("/api/vod/hls/{item_id}")
async def api_vod_hls(item_id: str, ss: float = 0.0, client: str = "", mode: str = "", a: int = 0):
    it = await anyio.to_thread.run_sync(_vod_item, item_id)
    url, ss = await anyio.to_thread.run_sync(_vod_source, it, max(0.0, ss))
    if not url:
        raise HTTPException(404, "Can't play this")
    sid = await _started(lambda: hls.start(url, client or None, mode or it["video_mode"] or None, 0,
                                           vod.hls_pre(ss, catchup.pace(ss) if it.get("catchup") else None),
                                           _vod_label(it), it["source_id"], max(0, a) if a > 0 else None))
    if not await hls.wait_ready(sid):
        raise HTTPException(502, "Can't play this title")
    _log_play(it, ss, client, "streamed as HLS")
    return RedirectResponse(f"/api/hls/s/{sid}/index.m3u8", status_code=302)


def _lib_item(item_id):
    """A title from your own libraries (audio tracks and subtitles are read only for those)."""
    if catchup.is_item(item_id):
        return None
    it = vod.item(item_id)
    if not it:
        raise HTTPException(404, "That title is no longer in the library")
    return it if library.is_library(it["source_id"]) else None


@app.get("/api/vod/tracks/{item_id}")
def api_vod_tracks(item_id: str):
    """A title's audio tracks and subtitles, for the Menu while it plays. Empty for playlist titles."""
    it = _lib_item(item_id)
    if not it:
        return {"audio": [], "subs": [], "library": False}
    return {**tracks.public(tracks.info(item_id, it["url"])), "library": True}


@app.get("/api/vod/subs/{item_id}/{sub_id}")
def api_vod_subs(item_id: str, sub_id: str):
    """One subtitle track as timed lines: {cues: [[start, end, text]]}. The first time, the file is read
    for it (a long film over the network can take a minute); after that it comes from the cache."""
    it = _lib_item(item_id)
    if not it:
        raise HTTPException(404, "No subtitles for this title")
    try:
        return {"cues": tracks.cues(item_id, it["url"], sub_id)}
    except KeyError:
        raise HTTPException(404, "No such subtitles") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None


@app.post("/api/vod/progress")
def api_vod_progress(id: str = Body(...), position: float = Body(...), duration: float = Body(0)):
    if catchup.is_item(id):
        return {"watched": False}                   # catch-up shows aren't kept in Continue Watching
    r = vod.set_progress(id, position, duration)
    if r is None:
        raise HTTPException(404)
    return r


@app.post("/api/vod/watched")
def api_vod_watched(id: str = Body(...), watched: bool = Body(True)):
    if catchup.is_item(id):
        return {}
    return vod.set_watched(id, watched)


@app.post("/api/vod/forget")
def api_vod_forget(id: str = Body(..., embed=True)):
    """Remove a movie or show from Continue Watching."""
    return vod.forget(id)


@app.post("/api/vod/list")
def api_vod_list(id: str = Body(...), on: bool = Body(True)):
    r = vod.set_listed(id, on)
    if r is None:
        raise HTTPException(404)
    return r


# ------------------------------------------------------------------ reminders
@app.get("/api/reminders")
def api_reminders():
    """Reminders for programs that haven't ended; each TV screen pops one up when its program starts."""
    return reminders.upcoming()


@app.post("/api/reminders")
def api_remind(number: int = Body(...), start: int = Body(...)):
    r = reminders.add(number, start)
    if not r:
        raise HTTPException(400, "No guide data for that program")
    return r


@app.delete("/api/reminders/{rid}")
def api_remind_cancel(rid: int):
    reminders.remove(rid)
    return {"ok": True}


@app.get("/api/tuners")
def api_tuners():
    """Setup › Tuners: each running tuner and On Demand stream, who's on it, and each playlist's connection limit."""
    return connections.in_use()


@app.get("/api/stopped")
def api_stopped(client: str = ""):
    """A TV screen whose stream ended asks this before reconnecting or trying a backup feed: true when
    Setup › Tuners › Stop ended it, so it says so instead."""
    return {"stopped": connections.was_stopped(client)}


@app.post("/api/tuners/stop")
def api_tuner_stop(request: Request, id: str = Body(..., embed=True)):
    """Setup › Tuners › Stop: force-stop a stuck or unwanted stream and free its connection. Every screen
    on it gets the end of the stream; a recording on it is stopped too (else the DVR would reopen it)."""
    if config.get("require_pairing"):
        _trusted(request)
    recs = connections.stop(id, cancel=dvr.cancel)
    if recs is None:
        raise HTTPException(404, "That stream has already stopped")
    log.info("Setup stopped stream %s (recordings stopped: %s)", id, recs or "none")
    return {"ok": True, "recordings": recs}


# ------------------------------------------------------------------ DVR
@app.get("/api/recordings")
def api_recordings():
    """Every recording; `conflict` says why an upcoming one won't get a connection ("" when it will), and
    `size` is its bytes on disk (so far, while recording; 0 with no file)."""
    rows = db.rows("SELECT * FROM recordings ORDER BY CASE status WHEN 'recording' THEN 0 WHEN 'scheduled' THEN 1 ELSE 2 END, "
                   "CASE WHEN status IN ('scheduled','recording') THEN start ELSE -start END")
    clash = dvr.conflicts()
    ads = adbreaks.jobs()
    for r in rows:
        r["conflict"] = clash.get(r["id"], "") if r["status"] == "scheduled" else ""
        r["size"] = dvr.file_size(r)
        r["ads_job"] = ads.get(r["id"])       # commercials being found or removed now
    return rows


def _clashes(ids):
    """Conflict texts for the given recording ids, for the message after scheduling."""
    clash = dvr.conflicts()
    return [clash[i] for i in ids if i in clash]


@app.post("/api/recordings")
def api_record(number: int = Body(...), start: int = Body(...), series: bool = Body(False),
               new_only: bool = Body(False), any_channel: bool = Body(False)):
    _dvr_on()
    if series:
        c = guide.channel(number)
        p = db.one("SELECT * FROM programs WHERE channel=? AND start<=? AND stop>?", (c["epg"], start, start)) if c and c["epg"] else None
        if not p:
            raise HTTPException(400, "No guide data for that program")
        rid = dvr.add_rule(p["title"], None if any_channel else number, new_only)
        dvr.record_program(number, start)
        ids = [r["id"] for r in db.rows("SELECT id FROM recordings WHERE status='scheduled' AND (rule_id=? OR (number=? AND start=?))",
                                        (rid, number, p["start"]))]
        return {"ok": True, "conflicts": _clashes(ids)}
    rec = dvr.record_program(number, start)
    if not rec:
        raise HTTPException(400, "No guide data for that program")
    dvr.tick()
    return {**rec, "conflicts": _clashes([rec["id"]])}


@app.get("/api/recordings/for-program/{number}/{start}")
def api_rec_for_program(number: int, start: int, stop: int = 0, title: str = ""):
    """What the DVR is doing with one show (the TV's Record dialog): {"recording", "rule"}, each null when
    there's none. The recording has `size` (bytes so far), `playlist` (where it's recording from),
    `rec_start` / `rec_stop` (with the padding) and `conflict`."""
    return dvr.for_program(number, start, stop or None, title)


@app.post("/api/recordings/manual")
def api_record_manual(number: int = Body(...), start: int = Body(...), minutes: int = Body(...), title: str = Body("")):
    _dvr_on()
    return dvr.schedule(number, start, start + minutes * 60, title)


@app.delete("/api/recordings/{rid}")
def api_cancel(request: Request, rid: int, delete: int = 0):
    if delete and config.get("require_pairing"):
        _trusted(request)        # deleting a recorded file is a setup change; cancelling isn't
    if delete:
        adbreaks.stop(rid)       # finding or removing its commercials: stopped, so the file can go
    dvr.cancel(rid, bool(delete))
    return {"ok": True}


@app.post("/api/recordings/{rid}/progress")
def api_rec_progress(rid: int, position: float = Body(...), duration: float = Body(0)):
    """Where playback of a recording got to, so any screen can resume it (Home › Continue Watching)."""
    dvr.progress(rid, position, duration)
    return {"ok": True}


@app.get("/api/recordings/{rid}/art")
async def api_rec_art(rid: int):
    r = await anyio.to_thread.run_sync(db.one, "SELECT image FROM recordings WHERE id=?", (rid,))
    url = epg.image_url((r or {}).get("image") or "")
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(404)
    path = await anyio.to_thread.run_sync(vod.small_image, url, ART_W)
    if path:
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return RedirectResponse(url, status_code=302)


@app.get("/api/home")
def api_home(recent: str = "", include_sports: bool = True):
    """Everything the Home screen shows. `recent`: this screen's last channels, newest first."""
    nums = [int(n) for n in recent.split(",")[:20] if n.strip().isdigit()]
    return home.overview(nums, include_sports=include_sports)


@app.get("/api/home/sports")
def api_home_sports():
    return home.sports_update()


@app.get("/api/recordings/{rid}/file")
def api_rec_file(rid: int, download: int = 0):
    """A recording's file: played in the browser, or with download=1 saved (Setup › DVR › Download)."""
    r = db.one("SELECT file FROM recordings WHERE id=?", (rid,))
    if not r or not r["file"] or not Path(r["file"]).exists():
        raise HTTPException(404)
    media = "video/mp4" if r["file"].endswith(".mp4") else "video/mp2t"
    return FileResponse(r["file"], media_type=media, filename=Path(r["file"]).name if download else None)


# A recording's commercials (Setup › DVR › Commercials…): found and removed only when asked (adbreaks.py)
def _ads(fn, rid, *args):
    try:
        out = fn(rid, *args)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    if out is None:
        raise HTTPException(404, "No such recording")
    return out


@app.get("/api/recordings/{rid}/commercials")
def api_rec_ads(rid: int):
    """{"job", "found", "removed", "duration", "file"}: what's running, the breaks found last time
    ({"cuts": [[start, end]], "logo", "duration", "found"}) and whether they've been taken out."""
    return _ads(adbreaks.status, rid)


@app.post("/api/recordings/{rid}/commercials/find")
def api_rec_ads_find(request: Request, rid: int):
    if config.get("require_pairing"):
        _trusted(request)
    return _ads(adbreaks.start_find, rid)


@app.post("/api/recordings/{rid}/commercials/remove")
def api_rec_ads_remove(request: Request, rid: int, cuts: list[list[float]] = Body(...), keep_original: bool = Body(False)):
    """Re-encode the recording without the cuts ([[start, end]] seconds); it then plays the new file, and the
    old one is deleted unless keep_original."""
    if config.get("require_pairing"):
        _trusted(request)
    if any(len(c) != 2 or not c[0] < c[1] for c in cuts):
        raise HTTPException(400, "Each cut needs a start before its end")
    return _ads(adbreaks.start_remove, rid, cuts, keep_original)


@app.post("/api/recordings/{rid}/commercials/stop")
def api_rec_ads_stop(rid: int):
    return _ads(adbreaks.stop, rid)


@app.get("/api/recordings/{rid}/frame")
def api_rec_frame(rid: int, t: float = 0, w: int = 240):
    """One frame of a recording at t seconds as a JPEG (the pictures either side of a commercial cut)."""
    r = db.one("SELECT file FROM recordings WHERE id=?", (rid,))
    if not r or not r["file"] or not Path(r["file"]).exists():
        raise HTTPException(404)
    jpeg = adbreaks.frame(r["file"], t, w)
    if not jpeg:
        raise HTTPException(404, "No picture there")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/rules")
def api_rules():
    return db.rows("SELECT * FROM rules ORDER BY title")


@app.post("/api/rules/{rid}")
def api_rule_retention(rid: int, keep_last: int | None = Body(None), watched_days: int | None = Body(None)):
    """A series rule's retention: keep the newest `keep_last` recordings, delete watched ones after
    `watched_days` days (0 = no limit; a field left out is unchanged). Returns the rule and how many
    recordings were deleted straight away."""
    if not db.one("SELECT id FROM rules WHERE id=?", (rid,)):
        raise HTTPException(404, "No such series recording")
    gone = dvr.set_retention(rid, keep_last, watched_days)
    return {**db.one("SELECT * FROM rules WHERE id=?", (rid,)), "deleted": gone}


@app.get("/api/rules/{rid}/retention")
def api_rule_retention_preview(rid: int, keep_last: int | None = None, watched_days: int | None = None):
    """How many recordings POST /api/rules/{rid} with these settings would delete straight away
    ({"deleted": n}); nothing is changed. Setup and the TV ask before deleting any."""
    n = dvr.retention_preview(rid, keep_last, watched_days)
    if n is None:
        raise HTTPException(404, "No such series recording")
    return {"deleted": n}


@app.delete("/api/rules/{rid}")
def api_del_rule(rid: int):
    db.run("DELETE FROM rules WHERE id=?", (rid,))
    db.run("DELETE FROM recordings WHERE rule_id=? AND status='scheduled'", (rid,))
    return {"ok": True}


# ------------------------------------------------------------------ outputs for other apps
def _http_base(request: Request):
    """This server's plain-http address as the caller sees it. Opened over HTTPS (https.py), it's the
    same host on the http port instead: Plex, VLC and phones are given http addresses, which need no
    certificate. Over http it's exactly the address that was used (Docker port mappings included)."""
    if request.url.scheme != "https":
        return str(request.base_url).rstrip("/")
    host = request.url.hostname or remote.lan_ip()
    if ":" in host:                 # IPv6 literal
        host = f"[{host}]"
    return f"http://{host}:{https.http_port()}"


def _base(request: Request):
    return _http_base(request)


@app.get("/playlist.m3u")
def out_m3u(request: Request):
    base = _base(request)
    lines = [f'#EXTM3U x-tvg-url="{base}/epg.xml"']
    for c in guide.channels():
        lines.append(f'#EXTINF:-1 tvg-chno="{c["number"]}" tvg-id="ch{c["number"]}" tvg-name="{c["name"]}" '
                     f'tvg-logo="{c["logo"]}" group-title="{"Local Lineup" if c["kind"] == "lineup" else (c.get("group") or "Extra")}",'
                     f'{c["number"]} {c["name"]}')
        lines.append(f"{base}/api/stream/{c['number']}")
    return PlainTextResponse("\n".join(lines) + "\n", media_type="audio/x-mpegurl")


def _roku_json(request, obj):
    """A big JSON reply for the Roku, compact and gzipped when the caller accepts it."""
    body = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
    headers = {"Cache-Control": "no-store"}
    if "gzip" in request.headers.get("accept-encoding", "").lower():
        body = gzip.compress(body, compresslevel=5)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
    return Response(body, media_type="application/json", headers=headers)


@app.get("/channels.json")
def out_channels_json(request: Request, unmapped: int = 1):
    """The channel list for the Roku, as playlist.m3u has it but as rows it reads with its built-in JSON parser:
    {"channels": [[number, name, logo, group, stream address, tvg-id, tvg-name, backups]]}, by number (backups:
    how many more feeds after the main one, played with ?alt=1.., in Setup's order). unmapped=0 leaves
    out the extra channels (the Roku's "Hide unmapped channels", on by default), which with a big playlist is
    most of them."""
    base = _base(request)
    chans = [c for c in guide.channels() if unmapped or c["kind"] != "extra"]
    chans.sort(key=lambda c: c["number"])
    rows = [[str(c["number"]), c["name"], c["logo"] or "",
             "Local Lineup" if c["kind"] == "lineup" else (c.get("group") or "Extra"),
             f"{base}/api/stream/{c['number']}", f"ch{c['number']}", c["name"],
             max(0, len(c.get("streams") or []) - 1)] for c in chans]
    return _roku_json(request, {"channels": rows})


XMLTV_CHANNELS = 50         # channels whose listings are read and sent at a time in epg.xml


@app.get("/epg.xml")
def out_xmltv():
    """Three days of every channel as XMLTV, sent as it's made: with a big playlist it runs to 100 MB or more,
    too much to hold in memory whole on a small computer."""
    return StreamingResponse(_xmltv(guide.channels(), int(time.time())), media_type="application/xml")


def _xmltv(chans, now):
    times = {}          # most shows start and end on the same few hundred half hours

    def fmt(t):
        if t not in times:
            times[t] = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t))
        return times[t]
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="TunerBox">']
    for c in chans:
        out.append(f'<channel id="ch{c["number"]}"><display-name>{escape(c["name"])}</display-name>'
                   f'<display-name>{c["number"]}</display-name>'
                   + (f'<icon src="{escape(c["logo"])}"/>' if c["logo"] else "") + "</channel>")
    yield "\n".join(out) + "\n"
    listed = [c for c in chans if c["epg"]]
    for i in range(0, len(listed), XMLTV_CHANNELS):
        part = listed[i:i + XMLTV_CHANNELS]
        progs = epg.programs({c["epg"] for c in part}, now - 3600, now + 3 * 86400)
        out = []
        for c in part:
            for p in progs.get(c["epg"], []):
                out.append(f'<programme start="{fmt(p["start"])}" stop="{fmt(p["stop"])}" channel="ch{c["number"]}">'
                           f'<title>{escape(p["title"] or "")}</title>'
                           + (f'<sub-title>{escape(p["subtitle"])}</sub-title>' if p["subtitle"] else "")
                           + (f'<desc>{escape(p["descr"])}</desc>' if p["descr"] else "")
                           + (f'<category>{escape(p["category"])}</category>' if p["category"] else "")
                           + (f'<episode-num system="onscreen">{escape(p["episode"])}</episode-num>' if p["episode"] else "")
                           + (f'<icon src="{escape(epg.image_url(p["image"]))}"/>' if p["image"] else "")
                           + ("<new/>" if p["is_new"] else "") + "</programme>")
        if out:
            yield "\n".join(out) + "\n"
    yield "</tv>"


@app.get("/guide.json")
def out_guide_json(request: Request, hours: int = 12, desc: int = 1, teams: int = 0):
    """The guide for the Roku: from 3 hours ago to `hours` ahead, only channels that have listings, as
    {"programs": {"<number>": [[start, stop, title, subtitle, descr, category, episode, rating]]}}. A fraction
    of epg.xml (three days of every channel) and read with the Roku's built-in JSON parser instead of picking
    the XML apart in BrightScript. Gzipped when the caller accepts it. desc=0 leaves the descriptions out
    (the column stays, empty): usually most of the bytes, and the Roku fetches the one it shows from
    /api/guide when it's needed. An older TunerBox ignores desc=0 and sends them, so the Roku works with both.
    teams=1 adds "matchups": {"<number>": {"<start>": "Texas at Texas A&M"}}: who is playing in a game the
    guide lists as just "College Football" (see sports.guide_matchups). The rows stay as they are, so a Roku
    that doesn't ask, or a TunerBox that doesn't know teams=1, works as before."""
    hours = max(1, min(72, hours))
    now = int(time.time())
    chans = guide.channels()
    progs = epg.programs({c["epg"] for c in chans if c["epg"]}, now - 3 * 3600, now + hours * 3600,
                         cols="channel, start, stop, title, subtitle, category, episode, rating" + (", descr" if desc else ""))
    out = {}
    for c in chans:
        rows = progs.get(c["epg"]) if c["epg"] else None
        if rows:
            out[str(c["number"])] = [[p["start"], p["stop"], p["title"] or "", p["subtitle"] or "", (p["descr"] or "") if desc else "",
                                       p["category"] or "", p["episode"] or "", p["rating"] or ""] for p in rows]
    body = {"programs": out}
    if teams:
        by_epg = {}
        for c in chans:
            if c["epg"] and str(c["number"]) in out:
                by_epg.setdefault(c["epg"], []).append(str(c["number"]))
        found = {}
        for (key, start), text in sports.guide_matchups(chans, progs).items():
            for num in by_epg.get(key, []):
                found.setdefault(num, {})[str(start)] = text
        body["matchups"] = found
    return _roku_json(request, body)


# HDHomeRun emulation so Plex / Emby / Jellyfin can add TunerBox as a tuner
@app.get("/discover.json")
def hdhr_discover(request: Request):
    base = _base(request)
    return {"FriendlyName": config.box_name(), "Manufacturer": "Silicondust", "ModelNumber": "HDTC-2US",
            "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20200101",
            "DeviceID": config.get("hdhr_device_id") or config.LEGACY_DEVICE_ID,
            "DeviceAuth": "tunerbox", "BaseURL": base, "LineupURL": f"{base}/lineup.json",
            "TunerCount": sources.tuner_count()}


@app.get("/lineup_status.json")
def hdhr_status():
    return {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]}


@app.get("/lineup.json")
def hdhr_lineup(request: Request):
    base = _base(request)
    return [{"GuideNumber": str(c["number"]), "GuideName": c["name"],
             "URL": f"{base}/api/stream/{c['number']}?audio=copy"} for c in guide.channels()]


@app.post("/lineup.post")
def hdhr_post():
    return {}


# ------------------------------------------------------------------ local channels (folders of videos)
@app.get("/api/media/channels")
def api_media_channels():
    out = media.channels()
    for ch in out:
        np_ = media.now_playing(ch["id"]) if ch["item_count"] else None
        ch["now"] = {"title": np_[0]["title"], "subtitle": np_[0]["subtitle"], "episode": np_[0]["episode"]} if np_ else None
    return out


@app.get("/api/media/next-number")
def api_media_next():
    return {"number": media.next_number()}


@app.post("/api/media/channels")
def api_media_create(data: dict = Body(...)):
    try:
        cid = media.create(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    guide.invalidate()
    return {"id": cid, "job": jobs.media_scan(cid)}


@app.put("/api/media/channels/{cid}")
def api_media_update(cid: int, data: dict = Body(...)):
    try:
        rescan = media.update(cid, data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not rescan:
        media.write_epg(cid)
    guide.invalidate()
    return {"ok": True, "job": jobs.media_scan(cid) if rescan else False}


@app.post("/api/media/channels/{cid}/scan")
def api_media_rescan(cid: int):
    return {"job": jobs.media_scan(cid)}


@app.delete("/api/media/channels/{cid}")
def api_media_delete(cid: int):
    media.delete(cid)
    guide.invalidate()
    return {"ok": True}


@app.get("/api/media/folder")
def api_media_folder(request: Request, path: str):
    """Quick check that TunerBox can open a folder (UNC shares need the PC to have access). It tells
    whether paths exist, so with the setup lock on only this PC and paired phones may ask."""
    if config.get("require_pairing"):
        _trusted(request)
    import os
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
    p = path.strip().strip('"')

    def count():
        if not os.path.isdir(p):
            return None
        n, end = 0, time.time() + 8
        for dp, _, fns in os.walk(p):
            n += sum(1 for f in fns if Path(f).suffix.lower() in media.VIDEO_EXT)
            if n > 2000 or time.time() > end:
                return -n
        return n
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        n = ex.submit(count).result(timeout=10)      # an offline \server can hang for half a minute
    except FutTimeout:
        return {"ok": False, "message": "no answer from that location (is the server/share online?)"}
    finally:
        ex.shutdown(wait=False)
    if n is None:
        return {"ok": False, "message": "TunerBox can't open this folder from the PC"}
    return {"ok": True, "videos": abs(n), "message": f"{abs(n)}{'+' if n < 0 else ''} videos found"}


@app.get("/api/media/piece/{cid}/{idx}")
async def api_media_piece(request: Request, cid: int, idx: int, ss: float = 0.0):
    """One file of a local channel in the channel's common format (read by TunerBox's own ffmpeg)."""
    if not (request.client and request.client.host in ("127.0.0.1", "::1")):
        raise HTTPException(403)
    cmd = await anyio.to_thread.run_sync(media.piece_cmd, cid, idx, ss)
    if not cmd:
        raise HTTPException(404)
    return LiveResponse(ffmpeg_stream("", None, request=request, buffer=0, cmd=cmd), media_type="video/mp2t")


# ------------------------------------------------------------------ local library (your own movies and shows)
def _lib_err(fn, *a):
    try:
        return fn(*a)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "Not found")
    except library.LibraryError as e:
        raise HTTPException(400, str(e))


@app.get("/api/library")
def api_library():
    return {"settings": library.public_settings(), "shares": library.shares(), "counts": library.counts(),
            "tasks": libtasks.listing()}


@app.post("/api/library/settings")
def api_library_settings(request: Request, data: dict = Body(...)):
    key_added = bool(data.get("tmdb_key")) and not library.settings()["tmdb_key"]
    if "tmdb_key" in data and not data["tmdb_key"] and not data.get("clear_key"):
        data.pop("tmdb_key")                 # a blank box keeps the saved key
    data.pop("clear_key", None)
    out = _lib_err(library.save_settings, data)
    if key_added:
        jobs.library_details()
    return out


@app.post("/api/library/test-key")
def api_library_test_key(key: str = Body("", embed=True)):
    return library.test_key(key or library.settings()["tmdb_key"])


def _lib_conn(data):
    """The library being added or edited, from what Setup sent (a blank password uses the saved one)."""
    old = library.share(int(data["id"])) if data.get("id") else None
    d = {**data}
    d.setdefault("kind", (old or {}).get("kind") or "movie")
    return library.clean(d, old)


def _lib_folder_ok(request, sh):
    if sh["type"] == "folder" and not remote.can_pair(request):
        raise HTTPException(403, "Folders on the TunerBox computer can only be added on the TunerBox PC or a paired "
                                 r"device while Setup is locked. Use a network location (\\nas\share), or pair this "
                                 "device in Setup › Phones.")


@app.post("/api/library/browse")
def api_library_browse(request: Request, data: dict = Body(...)):
    """Connect and list the folders in `path` (inside the location), to check a library and pick its folder."""
    sh = _lib_err(_lib_conn, data)
    _lib_folder_ok(request, sh)
    return library.check(sh, str(data.get("path") or ""))


@app.post("/api/library/shares")
def api_library_add(request: Request, data: dict = Body(...)):
    _lib_folder_ok(request, _lib_err(library.clean, data))
    sid = _lib_err(library.add, data)
    return {"id": sid, "job": jobs.library_scan(sid)}


@app.put("/api/library/shares/{sid}")
def api_library_update(request: Request, sid: int, data: dict = Body(...)):
    old = library.share(sid)
    if old and data.get("location") is not None:
        _lib_folder_ok(request, _lib_err(library.clean, data, old))
    moved = _lib_err(library.update, sid, data)
    return {"ok": True, "job": jobs.library_scan(sid) if moved and library.share(sid)["enabled"] else False}


@app.delete("/api/library/shares/{sid}")
def api_library_delete(sid: int):
    library.delete(sid)
    return {"ok": True}


def _queued(job):
    """{"job": …}, and when it waits for another job, what that one is ("after": "the guide update")."""
    return {"job": bool(job), **({"queued": True, "after": jobs.running_what(library=True)} if job == "queued" else {})}


@app.post("/api/library/scan")
def api_library_scan(share_id: int = Body(0, embed=True), refresh: bool = Body(False, embed=True)):
    return _queued(jobs.library_scan(share_id or None, refresh))


@app.put("/api/library/tasks/{key}")
def api_library_task_update(key: str, data: dict = Body(...)):
    """Turn one of My Library's automatic tasks on or off, or change how often it runs."""
    try:
        return libtasks.update(key, data)
    except KeyError:
        raise HTTPException(404, "No such task")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/library/tasks/reset")
def api_library_tasks_reset():
    """My Library's automatic tasks back to their defaults."""
    return libtasks.reset()


@app.post("/api/library/tasks/run-all")
def api_library_tasks_run_all():
    return _queued(jobs.library_tasks_all())


@app.post("/api/library/tasks/{key}/run")
def api_library_task_run(key: str):
    if key not in libtasks.KEYS:
        raise HTTPException(404, "No such task")
    return _queued(jobs.library_task(key))


@app.get("/api/library/titles")
def api_library_titles(share_id: int = 0, filter: str = "review", q: str = "", kind: str = ""):
    return library.review(share_id or None, filter, q[:100], kind=kind if kind in ("movie", "series") else "")


@app.get("/api/library/tmdb")
def api_library_tmdb(kind: str, q: str, year: str = ""):
    if kind not in library.KINDS or not q.strip():
        raise HTTPException(400, "kind and q are needed")
    return _lib_err(library.search_tmdb, kind, q.strip()[:120], year.strip()[:4])


@app.post("/api/library/titles/{title_id}/match")
def api_library_match(title_id: str, tmdb_id: int = Body(..., embed=True)):
    return _lib_err(library.pin, title_id, tmdb_id)


@app.post("/api/library/titles/{title_id}/unmatch")
def api_library_unmatch(title_id: str):
    return _lib_err(library.unmatch, title_id)


@app.post("/api/library/titles/{title_id}/lookup")
def api_library_lookup(title_id: str):
    return _lib_err(library.relookup, title_id)


@app.post("/api/library/titles/{title_id}/ignore")
def api_library_ignore(title_id: str, on: bool = Body(True, embed=True)):
    return _lib_err(library.ignore, title_id, on)


@app.api_route("/api/library/file/{item_id}", methods=["GET", "HEAD"])
async def api_library_file(request: Request, item_id: str):
    """A library video's bytes, with ranges, for TunerBox's own ffmpeg (this computer only: no logins needed)."""
    if not (request.client and request.client.host in ("127.0.0.1", "::1")):
        raise HTTPException(403)
    try:
        status, headers, body = await anyio.to_thread.run_sync(library.open_range, item_id, request.headers.get("range", ""))
    except KeyError:
        raise HTTPException(404)
    except library.LibraryError as e:
        log.warning("Library file %s: %s", item_id, e)      # Setup › Log: why a video couldn't be read or played
        raise HTTPException(502, str(e))
    if request.method == "HEAD":
        await anyio.to_thread.run_sync(body.close)      # closes the file it opened
        return Response(status_code=status, headers=headers, media_type="application/octet-stream")

    async def chunks():
        try:
            while data := await anyio.to_thread.run_sync(body.read):
                yield data
        finally:                # done, or the reader hung up: the file is closed on the NAS now, not someday
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(body.close)
    # and once the response is over in any way (a reader gone before the first byte never starts chunks())
    return StreamingResponse(chunks(), status_code=status, headers=headers, media_type="application/octet-stream",
                             background=BackgroundTask(body.close))


# ------------------------------------------------------------------ web UI
@app.get("/")
def index(request: Request):
    # a new install: the first screen opened walks through setup first (each step can be skipped)
    if not config.get("welcome_done"):
        q = request.url.query
        return RedirectResponse("/welcome" + (f"?next={quote('/?' + q, safe='')}" if q else ""), 303)
    return _page("index.html")


# iPhone and iPad also look for the home-screen icon at these fixed addresses (when adding to the home screen
# and when the icon named on the page doesn't load); without them they draw a plain letter instead
_ROOT_ICONS = {"apple-touch-icon.png": "apple-180.png", "apple-touch-icon-precomposed.png": "apple-180.png",
               "apple-touch-icon-180x180.png": "apple-180.png", "favicon.ico": "icon-192.png"}


def _root_icon(file):
    def serve():
        return FileResponse(config.WEB / "icons" / file, media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})
    return serve


for _name, _file in _ROOT_ICONS.items():
    app.add_api_route(f"/{_name}", _root_icon(_file), methods=["GET", "HEAD"], include_in_schema=False)


@app.get("/welcome")
def welcome_page(request: Request):
    if config.get("require_pairing") and not remote.trusted(request):
        return RedirectResponse("/pair?next=/welcome", 303)
    return _page("welcome.html")


@app.get("/setup")
def setup_page(request: Request):
    if config.get("require_pairing") and not remote.trusted(request):
        return RedirectResponse("/pair?next=/setup", 303)
    return _page("setup.html")


@app.get("/pair")
def pair_page():
    return _page("pair.html")


@app.get("/remote")
def remote_page(request: Request):
    if not remote.trusted(request):
        return RedirectResponse("/pair", 303)
    return _page("remote.html")


# setup changes need this PC or a paired phone once "require_pairing" is on (watching TV never does)
_LOCKED = ("/api/sources", "/api/mapping", "/api/extras", "/api/settings", "/api/jobs", "/api/rules",
           "/api/lineup", "/api/gracenote", "/api/media/channels", "/api/library")


@app.middleware("http")
async def _setup_lock(request: Request, call_next):
    media.set_port(request.scope.get("server", (None, None))[1])
    if (request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith(_LOCKED)
            and config.get("require_pairing") and not remote.trusted(request)):
        return JSONResponse({"detail": "Pair this device first (Setup › Phones on the TunerBox PC)"}, 403)
    r = await call_next(request)
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith(("/api/sources", "/api/library")):
        logview.forget()        # a login or key may have changed: the log hides the new one from the next line on
    return r


def _named(html):
    """Setup's header shows the network name, so you can tell which box you're setting up. Titles and
    home-screen apps stay "TunerBox"."""
    name = config.box_name()
    if name == "TunerBox":
        return html
    return html.replace("<small>Setup</small>", f"<small>Setup · {escape(name)}</small>")


_ASSET = re.compile(r'((?:src|href)="/static/([^"?]+\.(?:js|css|png|webmanifest)))"')


def _page(name):
    """Serve a page with ?v=<file time> on its scripts, styles, icons and manifest, so an updated TunerBox
    never runs with a script the browser or app window cached from the old version. For the icons: Safari
    keeps the home-screen icon it once got for an address (even a failed one, e.g. while a proxy said
    502) and Add to Home Screen reuses it without asking again; a new address makes it fetch the icon."""
    html = _named((config.WEB / name).read_text(encoding="utf-8"))

    def stamp(m):
        f = config.WEB / m.group(2)
        if m.group(2) == "tv.js":
            v = bundle.version()
        else:
            v = int(f.stat().st_mtime) if f.exists() else 0
        return f'{m.group(1)}?v={v}"'
    return HTMLResponse(_ASSET.sub(stamp, html), headers={"Cache-Control": "no-cache"})


@app.api_route("/static/tv.js", methods=["GET", "HEAD"])
def tv_script(request: Request):
    """The TV page's script, joined from web/tv/*.js (see bundle.py). It's served no-cache like the other
    static files, so the ETag lets the browser check it's unchanged and get a 304 instead of the whole script."""
    text, tag = bundle.tv_js(), bundle.etag()
    asked = [t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")]
    if tag in asked:
        return Response(status_code=304, headers={"ETag": tag})
    return Response(text, media_type="text/javascript; charset=utf-8", headers={"ETag": tag})


@app.middleware("http")
async def _revalidate_static(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"      # always check with the server (cheap: ETag)
    return resp


# ------------------------------------------------------------------ other websites
# TunerBox has no logins on the home network, so two browser tricks need closing:
#  * cross-site requests: a page on another site making your browser POST here (start scans, change setup).
#    Browsers say where a request comes from (Origin, Sec-Fetch-Site); changes from other sites are refused.
#  * DNS rebinding: another site pointing its own name at TunerBox's address so its pages can read the
#    answers. TunerBox only answers to IP addresses, local names (nas, nas.local, tunerbox.lan…) and names
#    added under Settings › Advanced › Allowed host names.
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".localhost")


def _host_ok(host):
    host = (host or "").strip().lower()
    if host.startswith("["):                              # [IPv6]:port
        host = host[1:host.find("]")] if "]" in host else host
    elif host.count(":") == 1:
        host = host.split(":")[0]
    host = host.rstrip(".")
    if not host:
        return True                                       # HTTP/1.0 without Host: nothing to rebind
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost" or "." not in host or host.endswith(LOCAL_SUFFIXES):
        return True
    extra = [h.lower() for h in (config.get("allowed_hosts") or [])]
    extra += [h.strip().lower() for h in os.environ.get("TUNERBOX_ALLOWED_HOSTS", "").split(",") if h.strip()]
    extra += [h.lower() for h in (config.get("https_hosts") or [])]     # names on the HTTPS certificate
    return host in extra or any(h.startswith("*.") and host.endswith(h[1:]) for h in extra)


def _same_origin(request):
    """False when a browser says this change comes from another website."""
    origin = request.headers.get("origin")
    if origin:
        if origin == "null":
            return False
        try:
            o = urlsplit(origin)
        except ValueError:
            return False
        return (o.netloc or "").lower() == (request.headers.get("host") or "").lower()
    return request.headers.get("sec-fetch-site", "") not in ("cross-site", "same-site")


@app.middleware("http")
async def _other_sites(request: Request, call_next):
    if not _host_ok(request.headers.get("host")):
        return PlainTextResponse("TunerBox doesn't answer to this address. Use its IP address, or add this name "
                                 "under Setup › Settings › Advanced › Allowed host names.", 403)
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
        return JSONResponse({"detail": "Refused: this request came from another website"}, 403)
    return await call_next(request)


mimetypes.add_type("font/woff2", ".woff2")      # web/vendor/inter: unknown to Python on some systems
app.mount("/static", StaticFiles(directory=config.WEB), name="static")
app.add_middleware(compress.Gzip)      # added last, so it's outermost: it sees each answer as it goes out
