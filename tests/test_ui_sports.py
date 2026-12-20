"""The Sports & Events screen in a real browser: the list of sports on the left, the big game and score
cards, replays folded away, a sport's page by day, and an older server (no "kind") still working.

Needs Playwright (see test_ui_gamestats.py); skipped when it isn't installed."""
import json
import mimetypes
import time
from pathlib import Path

import pytest

from tunerbox import bundle

sync_api = pytest.importorskip("playwright.sync_api")

WEB = Path(__file__).resolve().parent.parent / "web"
BASE = "http://tunerbox.test"
CHANNELS = [{"number": n, "name": f"C{n}", "label": f"C{n}", "mapped": True, "alts": 0, "epg": None, "logo": ""} for n in (2, 5, 6, 7)]


def _team(name, abbr, score, color):
    return {"name": name, "abbr": abbr, "logo": "", "color": color, "score": score}


def _data(now, kinds=True):
    def row(title, ch, start, stop, sport, kind, live=0, event=None, sub=""):
        r = {"title": title, "subtitle": sub, "start": start, "stop": stop, "sport": sport, "is_live": live,
             "ch": {"number": ch, "name": f"C{ch}", "label": f"C{ch}"} if ch else None, "also": [], "feeds": [], "feed": None,
             "heading": title, "matchup": sub, "event": event, "category": "Sports", "is_new": 0}
        if kinds:
            r["kind"] = kind
        return r
    ev = lambda i, a, b: {"id": f"nba:{i}", "league": "NBA", "league_name": "NBA", "heading": "NBA", "sport": "Basketball",  # noqa: E731
                          "name": f"{a[0]} at {b[0]}", "fav": [], "teams": [_team(*a), _team(*b)], "state": "in",
                          "detail": "2nd 5:00", "score": "", "on": []}
    on_now = [
        row("NBA", 5, now - 3600, now + 3600, "Basketball", "game", 1, ev(1, ("Lakers", "LAL", "50", "552583"), ("Celtics", "BOS", "48", "007a33")), "Lakers at Celtics"),
        row("NBA", 6, now - 1800, now + 5400, "Basketball", "game", 1, ev(2, ("Suns", "PHX", "20", "1d1160"), ("Heat", "MIA", "22", "98002e")), "Suns at Heat"),
        row("NBA League Pass", 7, now - 900, now + 3000, "Basketball", "on"),      # listed before the live one...
        row("Cubs Classics", 7, now - 600, now + 3000, "Baseball", "replay"),
        row("Live: OVW TV", 2, now - 600, now + 3000, "Wrestling", "live", 1),
    ]
    upcoming = [row("WWE NXT", 2, now + 7200, now + 14400, "Wrestling", "live", 1),
                {**row("AEW Dynamite", 6, now + 7200, now + 14400, "Wrestling", "live"), "is_new": 1}]   # only "New"
    return {"on_now": on_now, "upcoming": upcoming, "channels": [], "groups": []}


def _js():
    js = bundle.tv_js()
    end = js.rindex("})();")
    return js[:end] + """window.__sp = { S, openSports, sportsKey, SP, RM, loadGameAlerts, HM, homeRows, homeLoad,
        homeKey, pickGame, gamePlaces, notePlaceFailure, nextGamePlace,
        mockPlayback: () => { playFeed = (f) => window.played.push(f.key); tune = (i) => window.played.push(i); } };
    """ + js[end:]


class Server:
    def __init__(self, data, layout="enhanced"):
        self.data, self.layout = data, layout

    def __call__(self, route):
        url = route.request.url
        path = url[len(BASE):].split("?")[0]
        q = url.split("?", 1)[1] if "?" in url else ""
        J = lambda o: route.fulfill(body=json.dumps(o), content_type="application/json")  # noqa: E731
        if path in ("/", "/index.html"):
            return route.fulfill(path=str(WEB / "index.html"), content_type="text/html")
        if path == "/static/tv.js":
            return route.fulfill(body=_js(), content_type="text/javascript")
        if path.startswith("/static/"):
            f = WEB / path[len("/static/"):]
            if f.is_file():
                return route.fulfill(path=str(f), content_type=mimetypes.guess_type(f.name)[0] or "application/octet-stream")
        if path == "/api/channels":
            return J(CHANNELS)
        if path == "/api/sports":
            tab = q.partition("=")[2]
            keys = {"now": ["on_now"], "up": ["upcoming"], "ch": ["channels"], "ev": ["groups"]}.get(tab, list(self.data))
            return J({k: self.data[k] for k in keys})
        if path == "/api/settings":
            st = {"sports_layout": self.layout} if self.layout else {}         # None: an older server
            return J({**st, **getattr(self, "extra", {})})
        if path == "/api/sports/alerts":
            return J(getattr(self, "alerts", []))
        if path.startswith("/api/now/"):
            return J({"now": None, "next": None})
        if path.startswith("/api/"):
            return J({})
        return route.fulfill(status=404, body="")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = None
        for kw in ({}, {"channel": "chrome"}):
            try:
                b = p.chromium.launch(**kw)
                break
            except Exception:  # noqa: BLE001
                continue
        if not b:
            pytest.skip("no browser for Playwright (python -m playwright install chromium)")
        yield b
        b.close()


def _open(browser, srv, pg=None):
    if pg is None:
        pg = browser.new_page(viewport={"width": 1280, "height": 720})
        pg.route("**/*", srv)
    pg.goto(BASE + "/")
    pg.wait_for_function("window.__sp")
    pg.evaluate(f"""() => {{
        document.querySelectorAll('#home,#dvr,#guide,#od,.screen,#welcome').forEach((e) => e.classList.add('hidden'));
        const m = window.__sp; m.S.layer = []; m.S.channels = {json.dumps(CHANNELS)};
        m.S.byNum = new Map(m.S.channels.map((c, i) => [c.number, i])); m.openSports(); }}""")
    if srv.layout == "enhanced":
        pg.wait_for_function("document.querySelectorAll('#sp-rail .sp-ri').length > 4")
    return pg


def rail(pg):
    return pg.evaluate("[...document.querySelectorAll('#sp-rail .sp-ri .sp-rn')].map((e) => e.textContent)")


def test_dashboard_filters_persist_and_reset(browser):
    data = _data(int(time.time()))
    data["on_now"][0]["event"]["close"] = True
    data["on_now"][1]["ch"] = None
    srv = Server(data)
    pg = _open(browser, srv)
    assert "Close games" in rail(pg) and "Today" in rail(pg)
    pg.locator("#sp-rail .sp-ri").nth(rail(pg).index("Filters")).click()
    pg.get_by_text("Available to watch only", exact=True).click()
    _open(browser, srv, pg)
    assert pg.locator("#sp-main .sp-hero").count() == 1
    assert pg.locator("#sp-main .sp-card").count() == 0
    pg.locator("#sp-rail .sp-ri").nth(rail(pg).index("Filters")).click()
    pg.get_by_text("Clear filters", exact=True).click()
    pg.locator("#sp-rail .sp-ri").first.click()
    assert pg.locator("#sp-main .sp-card").count() == 1
    pg.close()


def test_opt_in_alerts_track_game_changes(browser):
    t = int(time.time())
    srv = Server(_data(t))
    game = srv.data["on_now"][0]
    game["event"].update(fav=["Lakers"], start=t + 600, state="pre")
    game["feeds"] = [{"key": "a", "signal": "unknown"}]
    srv.alerts = [game]
    pg = _open(browser, srv)
    pg.evaluate("""() => {
        const m = window.__sp;
        m.S.settings = {sports_early_alerts: true, sports_feed_alerts: true, sports_status_alerts: true};
        window.alertKeys = async () => { await m.loadGameAlerts(); return m.RM.games.map(r => r.key || "start"); };
    }""")
    assert pg.evaluate("alertKeys()") == ["early:nba:1", "start"]
    game["event"].update(state="in", start=t)
    game["feeds"][0]["signal"] = "ok"
    assert "feed:nba:1" in pg.evaluate("alertKeys()")
    assert pg.evaluate("alertKeys()") == ["start"]
    game["event"]["notice"] = "Delayed"
    assert pg.evaluate("alertKeys()") == ["Delayed:nba:1"]
    pg.close()


@pytest.mark.parametrize("enabled", [True, False])
def test_game_failover_is_opt_in_and_does_not_loop(browser, enabled):
    data = _data(int(time.time()))
    game = data["on_now"][0]
    game["ch"].update(rank=1)
    game["feeds"] = [{"name": key, "key": key, "rank": rank} for key, rank in [("first", 0), ("last", 2)]]
    pg = _open(browser, Server(data))
    played = pg.evaluate("""([g, enabled]) => {
        const m = window.__sp;
        window.played = []; m.mockPlayback(); m.S.mode = "live"; m.S.settings = {sports_failover: enabled};
        m.pickGame(g, true);
        for (const key of ["feed:first", "feed:first", "ch:5", "feed:last"]) m.nextGamePlace(key);
        return window.played;
    }""", [game, enabled])
    assert played == (["first", 1, "last"] if enabled else ["first"])
    pg.close()


def test_ranked_game_picker_demotes_failed_feed_then_recovers(browser):
    data = _data(int(time.time()))
    game = data["on_now"][0]
    game["ch"].update(rank=1, signal="unknown")
    game["feeds"] = [{"name": "Arena", "key": "a", "signal": "ok", "quality": "4K", "rank": 0},
                     {"name": "Backup", "key": "b", "signal": "dead", "rank": 2}]
    pg = _open(browser, Server(data))
    pg.evaluate("g => { window.game = g; window.__sp.pickGame(g); }", game)
    first = pg.locator("#dlg-list li.sel")
    assert "Arena" in first.inner_text() and "Suggested · 4K · Online" in first.inner_text()
    pg.evaluate("""() => {
        const t = Date.now();
        Date.now = () => t;
        window.__sp.notePlaceFailure("feed:a");
        window.__sp.pickGame(window.game);
        window.advance = () => { Date.now = () => t + 301000; };
    }""")
    assert "C5" in first.inner_text()
    assert "Recently failed" in pg.locator("#dlg-list li").last.inner_text()
    pg.evaluate("() => { window.advance(); window.__sp.pickGame(window.game); }")
    assert "Arena" in first.inner_text()
    assert pg.evaluate("window.__sp.gamePlaces(window.game, {feed: 'a'}).length") == 2
    pg.close()


def test_home_shows_other_rows_first_and_preserves_selection(browser):
    pg = browser.new_page(viewport={"width": 1280, "height": 720})
    pg.route("**/*", Server(_data(int(time.time()))))
    pg.goto(BASE + "/")
    pg.wait_for_function("window.__sp")
    game = _data(int(time.time()))["on_now"][0]
    ev = game["event"]
    base = {"rows": ["teams", "fav", "sports"], "favorites": [
        {"number": 5, "name": "C5", "label": "C5", "logo": "", "now": None, "game": None}],
        "teams": [], "sports": [], "recent": [], "continue": [], "library_new": [], "recorded": [], "coming": [],
        "sports_pending": True}
    update = {"teams": [game], "sports": [], "games_by_channel": {"5": ev}}
    pg.evaluate("""([base, update]) => {
        const m = window.__sp;
        m.S.mode = "live"; m.S.layer = ["home"]; m.S.settings = {};
        m.HM.data = null; m.HM.rows = m.homeRows(base); m.HM.r = 0; m.HM.cols = {};
        window.fetch = (url) => {
            if (url.startsWith("/api/home?")) return Promise.resolve(new Response(JSON.stringify(base)));
            if (url === "/api/home/sports") return new Promise((resolve) => {
                window.releaseSports = () => resolve(new Response(JSON.stringify(update)));
            });
            throw new Error("Unexpected request: " + url);
        };
        m.homeLoad(true);
    }""", [base, update])
    pg.wait_for_function("window.releaseSports && window.__sp.HM.data")
    assert pg.evaluate("window.__sp.HM.rows.map(r => r.id)") == ["nav", "fav"]
    assert pg.evaluate("window.__sp.HM.data.favorites[0].game") is None
    pg.evaluate("window.releaseSports()")
    pg.wait_for_function("window.__sp.HM.rows.some(r => r.id === 'teams')")
    assert pg.evaluate("window.__sp.HM.rows[window.__sp.HM.r].id") == "fav"
    assert pg.evaluate("window.__sp.HM.data.favorites[0].game.id") == ev["id"]
    pg.close()


def test_home_older_server_uses_complete_response_without_sports_request(browser):
    pg = browser.new_page(viewport={"width": 1280, "height": 720})
    pg.route("**/*", Server(_data(int(time.time()))))
    pg.goto(BASE + "/")
    pg.wait_for_function("window.__sp")
    game = _data(int(time.time()))["on_now"][0]
    base = {"rows": ["sports"], "favorites": [], "teams": [], "sports": [game], "recent": [],
            "continue": [], "library_new": [], "recorded": [], "coming": []}
    pg.evaluate("""(base) => {
        const m = window.__sp;
        m.S.mode = "live"; m.S.layer = ["home"]; m.S.settings = {};
        m.HM.data = null; m.HM.rows = m.homeRows(base); m.HM.r = 0; m.HM.cols = {};
        window.requests = [];
        window.fetch = (url) => {
            window.requests.push(url);
            return Promise.resolve(new Response(JSON.stringify(base)));
        };
        m.homeLoad(true);
    }""", base)
    pg.wait_for_function("window.__sp.HM.data !== null")
    assert pg.evaluate("window.__sp.HM.rows.map(r => r.id)") == ["nav", "sports"]
    assert pg.evaluate("window.requests.length") == 1
    pg.close()


def test_home_refresh_retains_sports_on_failure_and_ignores_stale_updates(browser):
    pg = browser.new_page(viewport={"width": 1280, "height": 720})
    pg.route("**/*", Server(_data(int(time.time()))))
    pg.goto(BASE + "/")
    pg.wait_for_function("window.__sp")
    game = _data(int(time.time()))["on_now"][0]
    base = {"rows": ["sports"], "favorites": [{"number": 5, "now": {"start": 200, "stop": 300}, "game": None}],
            "teams": [], "sports": [], "recent": [],
            "continue": [], "library_new": [], "recorded": [], "coming": [], "sports_pending": True}
    pg.evaluate("""([base, game]) => {
        const m = window.__sp;
        m.S.mode = "live"; m.S.layer = ["home"]; m.S.settings = {};
        m.HM.data = {...base, sports: [game], favorites: [{...base.favorites[0],
            now: {start: 100, stop: 200}, game: game.event}]};
        m.HM.rows = m.homeRows(m.HM.data); m.HM.r = 1; m.HM.cols = {};
        window.sportsRequests = [];
        window.fetch = (url) => {
            if (url.startsWith("/api/home?")) return Promise.resolve(new Response(JSON.stringify(base)));
            if (url === "/api/home/sports") return new Promise((resolve, reject) => {
                window.sportsRequests.push({resolve, reject});
            });
            throw new Error("Unexpected request: " + url);
        };
        m.homeLoad();
    }""", [base, game])
    pg.wait_for_function("window.sportsRequests.length === 1")
    assert pg.evaluate("window.__sp.HM.data.sports.length") == 1
    assert pg.evaluate("window.__sp.HM.data.favorites[0].game") is None
    pg.evaluate("window.sportsRequests[0].reject(new Error('offline'))")
    pg.wait_for_function("document.querySelector('#toast').textContent.includes(\"Couldn't load Home sports\")")
    assert pg.evaluate("window.__sp.HM.data.sports.length") == 1

    pg.evaluate("() => { window.__sp.homeLoad(); }")
    pg.wait_for_function("window.sportsRequests.length === 2")
    pg.evaluate("() => { window.__sp.homeLoad(); }")
    pg.wait_for_function("window.sportsRequests.length === 3")
    pg.evaluate("""() => {
        const response = (sports) => new Response(JSON.stringify({teams: [], sports, games_by_channel: {}}));
        window.sportsRequests[2].resolve(response([]));
    }""")
    pg.wait_for_function("window.__sp.HM.data.sports.length === 0")
    pg.evaluate("""(game) => window.sportsRequests[1].resolve(
        new Response(JSON.stringify({teams: [], sports: [game], games_by_channel: {}})))""", game)
    pg.wait_for_timeout(50)
    assert pg.evaluate("window.__sp.HM.data.sports.length") == 0
    pg.close()


def test_live_now_has_the_big_game_cards_and_folds_replays_away(browser):
    pg = _open(browser, Server(_data(int(time.time()))))
    assert rail(pg)[:2] == ["Live now", "Coming up"] and {"Basketball", "Wrestling"} <= set(rail(pg))
    assert "Baseball" not in rail(pg)                                  # only a replay: folded away
    assert pg.inner_text(".sp-hero .sp-hs").replace("\n", "") == "50–48"       # the first game, big
    assert pg.locator(".sp-card").count() == 1                          # the other game as a score card
    rows = pg.evaluate("[...document.querySelectorAll('#sp-main .sp-row .sp-t')].map((e) => e.textContent)")
    assert "Cubs Classics" not in rows and any("OVW" in r for r in rows)
    order = [r for r in rows if "OVW" in r or "League Pass" in r]
    assert order[0].endswith("Live: OVW TV") and order[1].endswith("NBA League Pass")     # ...shown after it
    more = pg.locator(".sp-more")
    assert more.inner_text() == "Show 1 replay and show"
    more.click()
    assert any("Cubs Classics" in t for t in pg.evaluate("[...document.querySelectorAll('#sp-main .sp-row .sp-t')].map((e) => e.textContent)"))
    # the keys: into the right side, down through the cards, back to the list
    pg.evaluate("() => { const m = window.__sp; m.sportsKey('ArrowLeft'); m.sportsKey('ArrowRight'); }")   # the click went in
    assert pg.evaluate("document.querySelector('#sp-main .f.sel').classList.contains('sp-hero')")
    pg.evaluate("() => { const m = window.__sp; m.sportsKey('ArrowDown'); }")
    assert pg.evaluate("document.querySelector('#sp-main .f.sel').classList.contains('sp-card')")
    pg.evaluate("() => { const m = window.__sp; m.sportsKey('ArrowLeft'); }")
    assert pg.evaluate("window.__sp.SP.zone") == "rail"
    pg.close()


def test_a_sport_shows_what_is_on_big_then_the_rest_by_day(browser):
    pg = _open(browser, Server(_data(int(time.time()))))
    i = rail(pg).index("Wrestling")
    pg.locator("#sp-rail .sp-ri").nth(i).click()
    pg.wait_for_function("document.querySelector('.sp-hero')")
    assert "OVW" in pg.inner_text(".sp-hero")                           # on now beats tonight's show
    heads = pg.evaluate("[...document.querySelectorAll('#sp-main .sp-h')].map((e) => e.textContent)")
    assert heads and heads[0] in ("Later today", "Tomorrow")            # tonight's NXT, under its day
    assert "WWE NXT" in pg.inner_text("#sp-main .sp-row")
    # not started yet: its time, then NEW, whether the guide says live or only new; LIVE is for what's on now
    for title in ("WWE NXT", "AEW Dynamite"):
        r = pg.locator("#sp-main .sp-row", has_text=title)
        assert r.locator(".badge").inner_text() != "LIVE" and r.locator(".sp-tag").inner_text() == "NEW"
        assert r.locator(".sp-tag.live").count() == 0
    pg.close()


def test_an_older_server_folds_nothing_away(browser):
    pg = _open(browser, Server(_data(int(time.time()), kinds=False)))
    assert "Baseball" in rail(pg) and pg.locator(".sp-more").count() == 0
    i = rail(pg).index("Wrestling")
    pg.locator("#sp-rail .sp-ri").nth(i).click()
    pg.wait_for_timeout(300)
    assert pg.locator(".sp-hero").count() == 1
    pg.close()


def test_a_close_game_goes_big_and_extra_games_fold_into_a_more_card(browser):
    now = int(time.time())
    d = _data(now)
    game = d["on_now"][0]
    more = []
    for n in range(3, 11):           # eight more games; the sixth is close late on
        ev = json.loads(json.dumps(game["event"]))
        ev.update(id=f"nba:{n}", name=f"Game {n}", close=(n == 8))
        more.append({**game, "event": ev, "matchup": f"Game {n}", "ch": {"number": 5, "name": "C5", "label": "C5"}})
    d["on_now"] = d["on_now"][:2] + more + d["on_now"][2:]
    pg = _open(browser, Server(d))
    assert "CLOSE GAME" in pg.inner_text(".sp-hero")                 # the close one is the big one
    assert pg.locator(".sp-card:not(.sp-mcard)").count() == 5
    assert pg.inner_text(".sp-mcard").startswith("+4 more games")   # 9 other games: 5 cards, 4 folded
    pg.locator(".sp-mcard").click()
    assert pg.evaluate("window.__sp.SP.sec") == "s:Basketball"
    pg.close()


@pytest.mark.parametrize("layout", ["basic", None])          # the default, and an older server (no setting)
def test_basic_layout_is_the_tabs_and_one_list(browser, layout):
    pg = _open(browser, Server(_data(int(time.time())), layout))
    pg.wait_for_function("document.querySelectorAll('#spb-list li').length > 1")
    assert pg.is_visible("#sports-basic") and not pg.is_visible("#sports")
    assert pg.inner_text("#spb-tabs").split()[0:2] == ["On", "Now"]
    pg.evaluate("() => window.__sp.sportsKey('Back')")                # the keys reach the open one
    assert not pg.is_visible("#sports-basic")
    pg.close()


def test_the_layout_follows_the_setting_the_next_time_sports_opens(browser):
    srv = Server(_data(int(time.time())), "basic")
    pg = _open(browser, srv)
    pg.wait_for_function("document.querySelectorAll('#spb-list li').length > 1")
    pg.evaluate("() => window.__sp.sportsKey('Back')")
    srv.layout = "enhanced"
    pg.evaluate("() => window.__sp.openSports()")
    pg.wait_for_function("document.querySelectorAll('#sp-rail .sp-ri').length > 4")
    assert pg.is_visible("#sports") and not pg.is_visible("#sports-basic")
    pg.close()


@pytest.mark.parametrize("on", [True, False])
def test_close_game_popup_can_be_turned_off(browser, on):
    now = int(time.time())
    game = _data(now)["on_now"][0]
    game["event"].update(fav=["Los Angeles Lakers"], close=True)
    srv = Server(_data(now))
    srv.extra, srv.alerts = {"sports_close_alerts": on}, [game]
    pg = _open(browser, srv)
    pg.evaluate("async () => { const m = window.__sp; m.S.settings = { ...m.S.settings, sports_close_alerts: %s }; await m.loadGameAlerts(); }" % ("true" if on else "false"))
    keys = pg.evaluate("window.__sp.RM.games.map((r) => r.key || 'start')")
    assert keys == (["start", "close:nba:1"] if on else ["start"])       # the game-start pop-up stays either way
    pg.close()


def test_basic_layout_puts_live_first_and_marks_coming_up_new(browser):
    pg = _open(browser, Server(_data(int(time.time())), "basic"))
    pg.wait_for_function("document.querySelectorAll('#spb-list li .badge').length > 4")
    badges = pg.evaluate("[...document.querySelectorAll('#spb-list li .badge')].map((e) => e.textContent)")
    assert badges == ["LIVE", "LIVE", "LIVE", "ON", "ON"]               # Live: OVW TV moves up past League Pass
    pg.evaluate("() => window.__sp.sportsKey('ArrowRight')")            # Coming Up
    pg.wait_for_function("document.querySelector('#spb-list li .sp-tag')")
    tags = pg.evaluate("[...document.querySelectorAll('#spb-list li')].map((li) => li.querySelector('.sp-tag')?.textContent)")
    assert tags == ["NEW", "NEW"]                                       # will be live, or only New: NEW either way
    pg.close()
