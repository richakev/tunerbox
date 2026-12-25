"""The Roku app (separate repo, tunerbox-roku) is a second front end on this API. These checks fail
when a change here would break it: a route it calls is renamed or removed, or a field it reads is
dropped. If one fails on purpose, update the Roku app in the same change (and this list with it).
The endpoints are also listed in ideas/IMPROVEMENT-IDEAS.md under "Roku app"."""
import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from tunerbox import api, db, gamestats, guide, hls, home, scoreboard, sports

# (method, path) exactly as the Roku calls them; {x} marks a value the Roku fills in
ROKU_ROUTES = [
    ("GET", "/playlist.m3u"),
    ("GET", "/epg.xml"),
    ("GET", "/guide.json"),
    ("GET", "/channels.json"),
    ("GET", "/api/stream/{number}"),
    ("GET", "/api/channels/{number}/feeds"),
    ("GET", "/api/feed/stream"),
    ("GET", "/api/hls/{number}"),        # ?cc=1: a master playlist naming the CC1 captions (MainScene.brs)
    ("GET", "/api/feed/hls"),
    ("GET", "/api/hls/s/{sid}/{name}"),
    # pause / rewind live TV (richakev's fork only: a 404 keeps the Roku on its plain live stream)
    ("GET", "/api/timeshift"),
    ("GET", "/api/favorites"),
    ("POST", "/api/favorites"),
    ("GET", "/api/settings"),
    ("GET", "/api/search"),
    ("POST", "/api/recordings"),
    ("GET", "/api/sports"),
    ("GET", "/api/sports/group"),
    ("GET", "/api/sports/check"),
    ("GET", "/api/sports/stats"),
    ("POST", "/api/mv/plan"),           # multiview (richakev's fork only: the Roku checks /api/mv/status first)
    ("GET", "/api/mv/stream"),
    ("GET", "/api/mv/status"),
    ("POST", "/api/mv/sound"),
    ("GET", "/api/mv/room"),
    ("POST", "/api/stop"),             # leaving multiview frees every picture first
    ("POST", "/api/sports/check"),
    ("GET", "/api/vod"),
    ("GET", "/api/vod/categories"),
    ("GET", "/api/vod/titles"),
    ("GET", "/api/vod/search"),
    ("GET", "/api/vod/title/{title_id}"),
    ("GET", "/api/vod/poster/{title_id}"),
    ("GET", "/api/vod/play/{item_id}"),
    ("GET", "/api/vod/stream/{item_id}"),
    ("POST", "/api/vod/progress"),
    ("POST", "/api/vod/watched"),
    ("POST", "/api/vod/list"),
    ("POST", "/api/vod/forget"),
    ("GET", "/api/vod/tracks/{item_id}"),
    ("GET", "/api/vod/subs/{item_id}/{sub_id}"),
    # the show on a channel in On Demand (richakev's fork only: the Roku takes a 404 as "not in On Demand")
    ("GET", "/api/vod/for-program/{number}/{start}"),
    # catch-up TV (MainScene.brs: Start over, past shows in the Guide)
    ("GET", "/api/catchup"),
    ("GET", "/api/guide"),
    # Home (HomeView.brs / MainScene.brs)
    ("GET", "/api/home"),
    ("GET", "/api/art/{number}/{start}"),
    ("GET", "/api/recordings/{rid}/art"),
    ("GET", "/api/recordings/{rid}/file"),
    ("POST", "/api/recordings/{rid}/progress"),
    ("DELETE", "/api/recordings/{rid}"),
    ("DELETE", "/api/reminders/{rid}"),
    ("GET", "/api/home/sports"),        # Home's games and scores after the rest (a 404: Home without them)
    # DVR (MainDvr.brs): the Record dialog, series settings, the Recordings screen, the guide's REC marks
    ("GET", "/api/recordings"),
    ("GET", "/api/rules"),
    ("DELETE", "/api/rules/{rid}"),
    # richakev's fork only: without for-program the Roku works from /api/recordings + /api/rules, and a rule
    # without keep_last offers no retention settings
    ("GET", "/api/recordings/for-program/{number}/{start}"),
    ("POST", "/api/rules/{rid}"),
    ("GET", "/api/rules/{rid}/retention"),
    # "All connections in use" (MainDvr.brs busyAsk), and playback errors in tunerbox.log
    ("GET", "/api/busy"),
    ("POST", "/api/clientlog"),
    # favorite teams' games popping up (MainAlerts.brs), and where else the game on a channel is (Switch feed)
    ("GET", "/api/sports/alerts"),
    ("GET", "/api/sports/places"),
    ("GET", "/api/vod/peek/{version_id}"),
]


@pytest.fixture
def client():
    return TestClient(api.app)        # not as a context manager: no startup jobs or network refreshes


def _routes():
    return {(m, r.path) for r in api.app.routes if isinstance(r, Route) for m in (r.methods or ())}


@pytest.mark.parametrize("method,path", ROKU_ROUTES, ids=[f"{m} {p}" for m, p in ROKU_ROUTES])
def test_route_the_roku_calls_exists(method, path):
    assert (method, path) in _routes(), f"the Roku app calls {method} {path}; update tunerbox-roku too"


def test_playlist_and_epg_formats(client):
    assert client.get("/playlist.m3u").text.startswith("#EXTM3U")
    assert client.get("/epg.xml").text.lstrip().startswith("<")


def test_guide_json_rows(client, monkeypatch):
    # LoadTask.brs loadGuide / jsonProgs: {"programs": {"<number>": [[start, stop, title, subtitle, desc, cat, ep, rating]]}}
    from tunerbox import epg, guide
    monkeypatch.setattr(guide, "channels", lambda *a: [{"number": 5, "epg": "x:a"}, {"number": 6, "epg": ""}])
    p = {"start": 100, "stop": 200, "title": "News", "subtitle": None, "descr": "d", "category": "News", "episode": "",
         "rating": "TV-G"}
    monkeypatch.setattr(epg, "programs", lambda keys, a, b, **k: {"x:a": [p]})
    r = client.get("/guide.json?hours=12", headers={"Accept-Encoding": "identity"})
    assert r.json() == {"programs": {"5": [[100, 200, "News", "", "d", "News", "", "TV-G"]]}}     # no listings: left out
    z = client.get("/guide.json", headers={"Accept-Encoding": "gzip"})
    assert z.headers.get("content-encoding") == "gzip" and z.json() == r.json()       # the Roku asks for gzip
    # desc=0 (the Roku): the same rows with the description column empty
    n = client.get("/guide.json?hours=12&desc=0", headers={"Accept-Encoding": "identity"})
    assert n.json() == {"programs": {"5": [[100, 200, "News", "", "", "News", "", "TV-G"]]}}


def test_guide_json_teams(client, monkeypatch):
    # LoadTask.brs guideJsonUrl asks teams=1 and reads "matchups": {"<number>": {"<start>": text}} beside the
    # rows; the rows are the same with or without it, and without teams=1 the reply is as before
    from tunerbox import epg, guide
    monkeypatch.setattr(guide, "channels", lambda *a: [{"number": 5, "epg": "x:a"}, {"number": 6, "epg": "x:a"},
                                                       {"number": 7, "epg": "x:b"}])
    p = {"start": 100, "stop": 200, "title": "College Football", "subtitle": "", "descr": "", "category": "Sports",
         "episode": "", "rating": ""}
    monkeypatch.setattr(epg, "programs", lambda keys, a, b, **k: {"x:a": [p], "x:b": [{**p, "start": 300}]})
    monkeypatch.setattr(sports, "guide_matchups", lambda chans, progs: {("x:a", 100): "Texas at Texas A&M"})
    plain = client.get("/guide.json?hours=12").json()
    assert set(plain) == {"programs"}
    r = client.get("/guide.json?hours=12&teams=1").json()
    assert r["programs"] == plain["programs"]
    assert r["matchups"] == {"5": {"100": "Texas at Texas A&M"}, "6": {"100": "Texas at Texas A&M"}}


def test_api_guide_programs_by_number(client, monkeypatch):
    # GuideView.brs (the focused show) and LoadTask.brs (TunerBox 1.9.0 and older, which have no /guide.json)
    # read {"<number>": [{start, stop, title, subtitle, descr, category, episode, rating, ...}]}. The JSON is
    # made in the endpoint (off the event loop), and must be the same bytes FastAPI's own encoding sent.
    import json
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse
    from tunerbox import epg
    monkeypatch.setattr(guide, "channels", lambda *a: [{"number": 5, "name": "Five", "epg": "x:a"}, {"number": 6, "name": "Six", "epg": ""}])
    p = {"channel": "x:a", "start": 100, "stop": 200, "title": "Café – Noticias", "subtitle": None, "descr": "d \u2022 \"q\"",
         "category": "News", "episode": "", "rating": "TV-G", "is_new": 1, "image": "", "score": 1.5}
    monkeypatch.setattr(epg, "programs", lambda keys, a, b, **k: {"x:a": [p]})
    monkeypatch.setattr(sports, "guide_matchups", lambda chans, progs: {("x:a", 100): "Texas at Texas A&M"})
    r = client.get("/api/guide?start=0&stop=300", headers={"Accept-Encoding": "identity"})
    assert r.headers["content-type"] == "application/json"
    got = r.json()
    assert list(got) == ["5", "6"] and got["6"] == []
    row = got["5"][0]
    assert {k: row[k] for k in ("start", "stop", "title", "subtitle", "descr", "category", "episode", "rating")} == \
        {"start": 100, "stop": 200, "title": "Café – Noticias", "subtitle": None, "descr": 'd \u2022 "q"',
         "category": "News", "episode": "", "rating": "TV-G"}
    assert {"matchup", "rec", "remind", "series", "genre"} <= set(row) and "channel" not in row
    assert row["matchup"] == "Texas at Texas A&M"
    assert r.content == JSONResponse(jsonable_encoder(json.loads(r.content))).body


def test_channels_json_rows(client, monkeypatch):
    # LoadTask.brs loadBoot / rowsToChannels: {"channels": [[number, name, logo, group, url, tvg-id, tvg-name,
    # backups]]} (backups: feeds after the main one, for failover and Switch feed),
    # by number; unmapped=0 leaves out the extra channels (Roku: Hide unmapped channels)
    from tunerbox import guide
    monkeypatch.setattr(guide, "channels", lambda *a: [
        {"number": 20001, "name": "Extra", "logo": "", "kind": "extra", "group": "Sports"},
        {"number": 7, "name": "Seven", "logo": "l.png", "kind": "lineup", "streams": ["a", "b", "c"]},
        {"number": 3, "name": "Three", "logo": None, "kind": "media", "group": "My Channels"}])
    rows = client.get("/channels.json?unmapped=0").json()["channels"]
    assert [r[0] for r in rows] == ["3", "7"]
    assert rows[1][:4] == ["7", "Seven", "l.png", "Local Lineup"] and rows[1][4].endswith("/api/stream/7")
    assert rows[1][5:] == ["ch7", "Seven", 2] and rows[0][7] == 0
    assert [r[0] for r in client.get("/channels.json?unmapped=1").json()["channels"]] == ["3", "7", "20001"]


def test_favorites_is_a_list(client):
    # the Roku keeps the reply only when it's a JSON array (LoadTask.brs loadFavs / setFav)
    assert isinstance(client.get("/api/favorites").json(), list)


def test_settings_has_sports_show_unmatched(client):
    s = client.get("/api/settings").json()
    assert isinstance(s.get("sports_show_unmatched"), bool)


def test_settings_has_home_screen(client):
    # the Roku shows Home only when this is true (MainScene.brs applySettings)
    assert isinstance(client.get("/api/settings").json().get("home_screen"), bool)


def test_settings_has_theme(client):
    # the Roku's default colour theme (MainScene.brs applySettings; "light" means Midnight there, as on TV screens)
    assert client.get("/api/settings").json().get("theme") in ("midnight", "classic", "retro", "contrast", "light")


# the row ids HomeView.brs rowIds() / makeRow() draws; a row it doesn't know is left off the Roku's Home
ROKU_HOME_ROWS = {"fav", "teams", "cont", "contrec", "libnew", "sports", "recent", "recorded", "coming"}


def test_home_lists(client):
    d = client.get("/api/home").json()
    for key in ("favorites", "teams", "recent", "continue", "library_new", "sports", "recorded", "coming"):   # HomeView.brs makeRow
        assert isinstance(d.get(key), list), key
    assert isinstance(d.get("rows"), list) and all(isinstance(r, str) for r in d["rows"])     # the order HomeView.brs draws
    assert isinstance(d.get("dvr"), bool)       # added: Recordings on in Setup (older servers leave it out; clients fall back)


def test_catchup_is_days_by_channel(client, monkeypatch):
    # MainScene.brs cuDaysOf: { "<channel number>": days }, only channels with an archive
    from tunerbox import guide
    monkeypatch.setattr(guide, "channels", lambda *a: [{"number": 5, "catchup": 3}, {"number": 7, "catchup": 0}])
    assert client.get("/api/catchup").json() == {"5": 3}


def test_vod_tracks_shape(client):
    # MainScene.brs vodTracks: audio and subs lists (empty for a playlist title or a catch-up show)
    d = client.get("/api/vod/tracks/cu-5-1700000000").json()
    assert isinstance(d.get("audio"), list) and isinstance(d.get("subs"), list)


def test_vod_for_program_shape(client, monkeypatch):
    # MainScene.brs gotOdProg / odChoices / odChoiceLabel: match.show, or match.id, kind, sub, duration, position
    from tunerbox import guide, vod
    monkeypatch.setattr(guide, "channel", lambda n: {"number": n, "epg": "x:five"} if n == 5 else None)
    monkeypatch.setattr(vod, "enabled", lambda: True)
    db.run("INSERT INTO programs(channel, start, stop, title, subtitle, episode, category) VALUES "
           "('x:five', 1000, 4600, 'Dragnet', 'The Human Bomb', 'S01E01', 'Series')")
    monkeypatch.setattr(vod, "for_program", lambda *a: {"id": "1:e101", "kind": "episode", "title_id": "1:s7"})
    monkeypatch.setattr(vod, "item", lambda i: {"title": "Dragnet", "sub": "S1 E1 · The Human Bomb",
                                                "duration": 1500, "position": 400})
    m = client.get("/api/vod/for-program/5/1000").json()["match"]
    for key in ("id", "kind", "sub", "duration", "position"):
        assert key in m, key
    monkeypatch.setattr(vod, "for_program", lambda *a: {"show": "1:s7"})
    assert client.get("/api/vod/for-program/5/1000").json()["match"] == {"show": "1:s7"}
    assert client.get("/api/vod/for-program/6/1000").json()["match"] is None


def test_home_rows_known_to_roku():
    assert set(home.ROWS) == ROKU_HOME_ROWS, "a Home row was added or renamed; add it to HomeView.brs makeRow too"


def test_sports_lists(client):
    d = client.get("/api/sports").json()
    for key in ("on_now", "upcoming", "channels", "groups"):     # all four or the Roku shows an error
        assert key in d, key


def test_sports_group_feeds(client):
    sid = db.run("INSERT INTO sources(name, type, url) VALUES ('p', 'm3u', 'http://x')")
    db.run("INSERT INTO streams(key, source_id, name, url, grp) "
           "VALUES ('e1', ?, 'UFC 300: Main Card', 'http://s', 'PPV Events')", (sid,))
    d = client.get("/api/sports/group", params={"name": "PPV Events"}).json()
    f = d["feeds"][0]
    for key in ("key", "name", "group"):       # MainScene.brs plays /api/feed/stream?key=<key>
        assert key in f, key


def test_search_has_channels_and_programs(client):
    d = client.get("/api/search", params={"q": "news"}).json()
    assert "channels" in d and "programs" in d


def test_vod_counts(client):
    # OnDemandView.brs: enabled, and total / list / continue for each kind
    c = client.get("/api/vod").json()
    assert "enabled" in c
    for kind in ("movie", "series"):
        for key in ("total", "list", "continue"):
            assert key in c[kind], f"{kind}.{key}"


def test_sports_stats_fields(client, monkeypatch):
    # StatsView.brs reads these: the game (header, team tabs, Team stats, Plays) and the other live games
    from test_gamestats import _ev, _nba
    monkeypatch.setattr(gamestats, "game_for", lambda ch="", feed="": "nba:1")
    monkeypatch.setattr(gamestats, "summary", lambda gid: {**gamestats.parse("nba", _nba()), "id": gid})
    gamestats._lookup["t"] = 0
    feed = {"key": "f9", "name": "NBA 03", "group": "NBA League Pass", "status": "ok", "slot": False}
    monkeypatch.setattr(sports, "overview", lambda tab="": {"on_now": [
        {"event": _ev("nba:2"), "ch": {"number": 206, "name": "ESPN"}, "also": [{"number": 207, "name": "ESPN2"}], "feeds": [feed]}]})
    monkeypatch.setattr(gamestats, "_live_scores", lambda lg, now: {})
    monkeypatch.setattr(scoreboard, "selected", lambda: ["nba"])
    d = client.get("/api/sports/stats", params={"ch": "5"}).json()
    assert d["enabled"] is True                  # false: StatsView says to turn sports on in Settings
    gamestats._lookup["t"] = 0
    g = d["game"]
    for key in ("id", "league", "state", "detail", "teams", "players", "team_stats", "plays"):
        assert key in g, key
    for key in ("name", "short", "abbr", "color", "logo", "score", "record"):   # StatsView drawTeams: one-line scoreline
        assert key in g["teams"][0], key
    tb = g["players"][0]["tables"][0]
    assert {"abbr"} <= g["players"][0].keys() and {"title", "cols", "rows"} <= tb.keys()
    assert {"name", "num", "stats"} <= tb["rows"][0].keys()
    assert {"label", "values"} <= g["team_stats"][0].keys() and {"text", "when", "score"} <= g["plays"][0].keys()
    o = d["others"][0]
    for key in ("id", "name", "league", "detail", "teams", "ch", "also", "feeds"):
        assert key in o, key
    assert {"abbr", "color", "logo", "score"} <= o["teams"][0].keys()   # StatsView drawGame: the tile's logos
    assert {"number", "name"} <= o["ch"].keys() and {"key", "name", "group", "status", "slot"} <= o["feeds"][0].keys()


@pytest.mark.parametrize("path", ["/api/stream/{number}", "/api/feed/stream", "/api/vod/stream/{item_id}"])
def test_stream_takes_roku_client_and_name(path):
    # the Roku adds ?client=roku-<id>&name=<its name> (MainScene.brs withDevice / playVodAt) so
    # Setup › Tuners can say which Roku is watching
    route = next(r for r in api.app.routes if isinstance(r, Route) and r.path == path)
    params = {p.name for p in route.dependant.query_params}
    assert {"client", "name"} <= params


def test_fight_card_rows_have_the_game_fields(client):
    # a UFC / PFL card is a game like any other on the Roku's Sports and Home screens (SportsView.brs,
    # HomeView.brs gameHeading): the same keys, an empty score, and no stats panel game
    import time
    from test_fight_cards import _raw, _store
    from tunerbox import config, guide
    now = int(time.time())
    _store(scoreboard.parse_event("ufc", _raw(now - 3600, "in", 1)))
    config.update({"sports_leagues": ["ufc"]})
    guide.invalidate()
    (p,) = [p for p in client.get("/api/sports").json()["on_now"] if p.get("event")]
    for key in ("title", "start", "stop", "is_live", "ch", "heading", "matchup", "sport"):
        assert key in p, key
    for key in ("id", "league", "name", "score", "detail", "state", "teams"):
        assert key in p["event"], key
    assert p["event"]["score"] == "" and len(p["event"]["teams"]) == 2
    assert client.get("/api/sports/stats", params={"id": p["event"]["id"]}).json()["game"] is None


def test_sports_rows_have_a_kind(client):
    # SportsView.brs: "kind" folds replays and shows away (absent on older servers: nothing is folded)
    import time
    from tunerbox import guide
    now = int(time.time())
    sid = db.run("INSERT INTO sources(name, type, url) VALUES ('p', 'm3u', 'http://x')")
    db.run("INSERT INTO streams(key, source_id, name, url) VALUES ('k2', ?, 'CW', 'http://s')", (sid,))
    db.run("INSERT INTO lineup(number, name) VALUES (2, 'CW')")
    db.run("INSERT INTO mappings(number, stream_key, mode) VALUES (2, 'k2', 'manual')")
    db.run("INSERT INTO programs(channel, start, stop, title, category, is_live) VALUES ('gn:2', ?, ?, 'WWE NXT', '', 1)",
           (now - 600, now + 3600))
    guide.invalidate()
    (p,) = client.get("/api/sports").json()["on_now"]
    assert p["kind"] == "live" and p["sport"] == "Wrestling"


def test_settings_have_the_sports_layout(client):
    # LoadTask.brs loadSports: "enhanced" picks SportsViewEnhanced; anything else (or none: an older
    # TunerBox) is the Basic SportsView
    assert client.get("/api/settings").json()["sports_layout"] == "basic"        # the default


@pytest.fixture
def hls_session(monkeypatch):
    monkeypatch.setattr(guide, "channel", lambda n: {"number": n, "streams": ["k1"]})
    monkeypatch.setattr(guide, "stream_rows", lambda keys: [{"url": "http://x/1", "source_id": None}])
    calls = []
    monkeypatch.setattr(hls, "start", lambda *a, **k: calls.append(k) or "ab12")

    async def ready(sid, **_):
        return True
    monkeypatch.setattr(hls, "wait_ready", ready)
    monkeypatch.setitem(hls._sessions, "ab12", {"last": 0, "client": ""})
    return calls


@pytest.mark.parametrize("path", ["/api/hls/5", "/api/feed/hls?key=k1"])
def test_hls_redirects_to_the_media_playlist_by_default(client, hls_session, path):
    # older Rokus (and pasiegel's) don't send cc: they must still get index.m3u8
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/api/hls/s/ab12/index.m3u8"
    sep = "&" if "?" in path else "?"
    r = client.get(f"{path}{sep}cc=0", follow_redirects=False)
    assert r.headers["location"] == "/api/hls/s/ab12/index.m3u8"


@pytest.mark.parametrize("path", ["/api/hls/5?cc=1", "/api/feed/hls?key=k1&cc=1"])
def test_hls_cc_redirects_to_a_master_naming_cc1(client, hls_session, path):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/api/hls/s/ab12/master.m3u8"
    m = client.get(r.headers["location"])
    assert m.status_code == 200 and m.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    text = m.text
    assert text.startswith("#EXTM3U")
    assert 'TYPE=CLOSED-CAPTIONS' in text and 'INSTREAM-ID="CC1"' in text and 'GROUP-ID="cc"' in text
    assert 'CLOSED-CAPTIONS="cc"' in text and text.rstrip().endswith("index.m3u8")


def test_hls_master_of_an_unknown_session_is_404(client):
    assert client.get("/api/hls/s/nope/master.m3u8").status_code == 404


def test_timeshift_says_how_far_back(client, monkeypatch):
    # MainScene.brs tsProbe: a number of minutes; 0 (or a 404, from an older server) keeps live TV as it was
    monkeypatch.setattr(hls.config, "get", lambda k, d=None: 30 if k == "timeshift_minutes" else d)
    r = client.get("/api/timeshift")
    assert r.status_code == 200 and r.json()["minutes"] == 30
    monkeypatch.setattr(hls.config, "get", lambda k, d=None: 0 if k == "timeshift_minutes" else d)
    assert client.get("/api/timeshift").json()["minutes"] == 0


def test_timeshift_keeps_a_paused_screens_session(client, monkeypatch):
    monkeypatch.setitem(hls._sessions, "zz99", {"last": 0, "client": "roku-1", "timeshift": 30})
    r = client.get("/api/timeshift?client=roku-1")
    assert r.json()["kept"] == 1 and hls._sessions["zz99"]["last"] > 0


@pytest.mark.parametrize("path", ["/api/hls/5", "/api/feed/hls?key=k1"])
def test_hls_without_timeshift_keeps_the_short_playlist(client, hls_session, path):
    # pasiegel's Rokus and web UI never send timeshift
    client.get(path, follow_redirects=False)
    assert hls_session[-1]["timeshift"] == 0


@pytest.mark.parametrize("path", ["/api/hls/5?timeshift=20&cc=1", "/api/feed/hls?key=k1&timeshift=20&cc=1"])
def test_hls_timeshift_asks_for_a_long_playlist(client, hls_session, monkeypatch, path):
    monkeypatch.setattr(hls.config, "get", lambda k, d=None: 30 if k == "timeshift_minutes" else d)
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/api/hls/s/ab12/master.m3u8"
    assert hls_session[-1]["timeshift"] == 20
    client.get(path.replace("timeshift=20", "timeshift=999"), follow_redirects=False)
    assert hls_session[-1]["timeshift"] == 30            # never more than Setup allows
    monkeypatch.setattr(hls.config, "get", lambda k, d=None: 0 if k == "timeshift_minutes" else d)
    client.get(path, follow_redirects=False)
    assert hls_session[-1]["timeshift"] == 0             # Setup has it off: the usual playlist


def test_timeshift_playlist_length():
    def size(cmd):
        return int(cmd[cmd.index("-hls_list_size") + 1])
    assert size(hls._cmd(None)) == 8                      # unchanged without timeshift
    assert size(hls._cmd(None, buffer=10)) == 13
    assert size(hls._cmd(None, timeshift=30)) == 900      # 30 minutes of 2-second segments


# ---------------------------------------------------------------- DVR (tunerbox-roku MainDvr.brs, HomeView.brs)
REC_FIELDS = ("id", "number", "channel_name", "title", "subtitle", "episode", "descr", "start", "stop", "status",
              "file", "position", "duration", "watched", "image", "error", "rule_id", "conflict")
RULE_FIELDS = ("id", "title", "number", "new_only", "keep_last", "watched_days")


def _rule_and_recording():
    rid = db.run("INSERT INTO rules(title, number, new_only) VALUES ('Evening Show', 5, 0)")
    rec = db.run("INSERT INTO recordings(number, channel_name, title, start, stop, status, file, rule_id) "
                 "VALUES (5, 'Five', 'Evening Show', 1000, 4600, 'done', '/nowhere/a.ts', ?)", (rid,))
    return rid, rec


def test_recordings_rows_have_what_the_roku_reads(client):
    # the Recordings screen's rows and tiles, the guide's REC marks, the older servers' Record dialog
    _rule_and_recording()
    (r,) = client.get("/api/recordings").json()
    for key in REC_FIELDS:
        assert key in r, key


def test_recording_for_program_shape(client):
    # MainDvr.brs showRecordDialog / dvrStatusLines: {recording, rule}, the recording with its padded times
    rid, rec = _rule_and_recording()
    d = client.get("/api/recordings/for-program/5/1000", params={"stop": 4600, "title": "Evening Show"}).json()
    for key in ("rec_start", "rec_stop", "size", "playlist", "conflict", "id", "status", "file", "position", "watched"):
        assert key in d["recording"], key
    for key in RULE_FIELDS:
        assert key in d["rule"], key
    assert client.get("/api/recordings/for-program/6/1000").json() == {"recording": None, "rule": None}


def test_rules_and_retention(client):
    # MainDvr.brs seriesDialog (keep_last present: retention offered), seriesValue (preview), seriesSave
    rid, _ = _rule_and_recording()
    (u,) = client.get("/api/rules").json()
    for key in RULE_FIELDS:
        assert key in u, key
    assert isinstance(client.get(f"/api/rules/{rid}/retention", params={"keep_last": 1}).json()["deleted"], int)
    d = client.post(f"/api/rules/{rid}", json={"keep_last": 3}).json()
    assert d["keep_last"] == 3 and isinstance(d["deleted"], int)
    for key in RULE_FIELDS:
        assert key in d, key


def test_busy_lists_full_playlists(client):
    # MainDvr.brs busyGot: {"full": []} when the failure wasn't the connection limit
    assert client.get("/api/busy", params={"number": 5, "client": "roku-x"}).json() == {"full": []}


def test_clientlog_takes_msg_and_ua(client):
    assert client.post("/api/clientlog", json={"msg": "Roku can't play channel 5", "ua": "Roku 4800X"}).json() == {"ok": True}


def test_sports_alerts_is_a_list(client):
    # MainAlerts.brs alertsGot: the Sports screen's rows for the favorite teams' games
    assert isinstance(client.get("/api/sports/alerts").json(), list)
