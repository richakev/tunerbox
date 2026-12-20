"""Setup › DVR › Recordings, in a real browser: recordings are split into Recording now, Coming up, Recorded and
Didn't record, each with its own details (size so far, length and any conflict, size and watched progress, why it
failed), with a summary line above. The server is mocked.

Needs Playwright (see test_ui_gamestats.py); skipped when it isn't installed."""
import json
import time

import pytest

from test_ui_multiview import BASE, WEB, browser  # noqa: F401  (browser: the shared fixture)

sync_api = pytest.importorskip("playwright.sync_api")

NOW = int(time.time())


def rec(rid, status, start, **kw):
    return {"id": rid, "number": 8, "channel_name": "WOOD", "title": f"Show {rid}", "subtitle": "", "episode": "",
            "start": start, "stop": start + 3600, "status": status, "file": "", "rule_id": None, "error": "",
            "position": 0, "duration": 0, "watched": 0, "watched_at": 0, "conflict": "", "size": 0, **kw}


RECS = [
    rec(1, "recording", NOW - 600, title="The News", file="/rec/The News.ts", size=700_000_000),
    rec(2, "scheduled", NOW + 7200, title="Late Movie", conflict="Both connections are in use then", rule_id=4),
    rec(3, "scheduled", NOW + 3600, title="Game Night"),
    rec(4, "done", NOW - 86400 * 2, title="Old Doc", file="/rec/Old Doc.mp4", size=2_500_000_000, watched=1),
    rec(5, "done", NOW - 86400, title="Cooking", subtitle="Pasta", file="/rec/Cooking.mp4", size=900_000_000,
        position=1500, duration=3600),
    rec(6, "cancelled", NOW - 3 * 3600, title="Stopped Show", file="/rec/Stopped.mp4", size=100_000_000),
    rec(7, "failed", NOW - 5 * 3600, title="Broken", error="The channel didn't send any video"),
]
RULES = [{"id": 4, "title": "Late Movie", "number": 8, "new_only": 0, "keep_last": 0, "watched_days": 0}]


def server(recs, calls):
    def handle(route):
        path = route.request.url[len(BASE):].split("?")[0]
        if path == "/setup":
            return route.fulfill(path=str(WEB / "setup.html"), content_type="text/html")
        if path.startswith("/static/"):
            f = WEB / path[len("/static/"):]
            if f.is_file():
                return route.fulfill(path=str(f))
            return route.fulfill(body="", content_type="text/javascript")
        if path.startswith("/api/recordings/") and route.request.method == "DELETE":
            calls.append(route.request.url[len(BASE):])
            return route.fulfill(body='{"ok": true}', content_type="application/json")
        if path == "/api/recordings":
            return route.fulfill(body=json.dumps(recs), content_type="application/json")
        if path == "/api/rules":
            return route.fulfill(body=json.dumps(RULES), content_type="application/json")
        return route.fulfill(body="{}", content_type="application/json")
    return handle


def open_dvr(browser, recs, calls=None):  # noqa: F811
    pg = browser.new_page(viewport={"width": 1280, "height": 900})
    pg.route("**/*", server(recs, [] if calls is None else calls))
    pg.goto(BASE + "/setup#dvr")
    pg.wait_for_selector("#rec-body table, #rec-body p")
    return pg


def rows(pg, group):
    return pg.eval_on_selector_all(f'#rec-body table[data-group="{group}"] tbody tr',
                                   "rs => rs.map(r => r.innerText.replace(/\\s+/g, ' ').trim())")


def test_sports_dvr_picks_recording_leagues_separately(browser):  # noqa: F811
    pg = browser.new_page()
    pg.route("**/*", server([], []))
    pg.route("**/api/sports/leagues", lambda route: route.fulfill(json=[
        {"key": "nfl", "name": "NFL", "sport": "Football"}, {"key": "nba", "name": "NBA", "sport": "Basketball"}]))
    pg.route("**/api/sports/promotions", lambda route: route.fulfill(json=[]))
    saved = []

    def settings(route):
        if route.request.method == "POST":
            saved.append(route.request.post_data_json)
        route.fulfill(json={"sports_leagues": ["nba"], "sports_record_leagues": [], "home_order": []})

    pg.route("**/api/settings", settings)
    pg.goto(BASE + "/setup#settings")
    pg.locator('#set-nav [data-cat="sports"]').click(timeout=4000)
    pg.locator("#record-leagues .chip").first.click(timeout=4000)
    pg.locator('input[name="sports_record_favorites"]').check(timeout=4000)
    pg.evaluate("""() => document.querySelector('#set-form').dispatchEvent(new Event('submit', {cancelable: true}))""")
    pg.wait_for_function("document.querySelector('#set-dirty').textContent === 'All changes saved'", timeout=4000)
    assert saved[0]["sports_leagues"] == ["nba"]
    assert saved[0]["sports_record_leagues"] == ["nfl"] and saved[0]["sports_record_favorites"]
    assert not saved[0]["sports_failover"]
    pg.close()


def test_recordings_are_grouped_with_their_details(browser):  # noqa: F811
    pg = open_dvr(browser, RECS)
    heads = pg.eval_on_selector_all("#rec-body h4", "hs => hs.map(h => h.innerText)")
    assert heads == ["Recording now 1", "Coming up 2", "Recorded 3", "Didn't record 1"]

    now = rows(pg, "now")
    assert len(now) == 1 and "The News" in now[0] and "700 MB" in now[0] and "Stop" in now[0]

    coming = rows(pg, "coming")                                   # soonest first
    assert "Game Night" in coming[0] and "Late Movie" in coming[1]
    assert "1 h" in coming[0] and "Cancel" in coming[0]
    assert "⚠ Both connections are in use then" in coming[1] and "Series recording" in coming[1]

    done = rows(pg, "done")                                       # newest first
    assert ["Stopped Show" in done[0], "Cooking" in done[1], "Old Doc" in done[2]] == [True] * 3
    assert "Stopped early" in done[0]
    assert "Pasta" in done[1] and "900 MB" in done[1] and "25 min in of 1 h" in done[1]
    assert "2.5 GB" in done[2] and "Watched" in done[2]
    assert "New" in done[0] and all("Open" in r and "Delete" in r for r in done)

    failed = rows(pg, "failed")
    assert "Broken" in failed[0] and "didn't send any video" in failed[0] and "Remove" in failed[0]

    assert pg.text_content("#rec-sum") == "1 recording now · 2 coming up · 3 recordings (3.5 GB) · 2 not watched yet"
    pg.close()


def test_buttons_stop_cancel_and_remove(browser):  # noqa: F811
    calls = []
    pg = open_dvr(browser, RECS, calls)
    pg.click('table[data-group="now"] button:has-text("Stop")')
    pg.click('table[data-group="coming"] tr[data-id="3"] button:has-text("Cancel")')
    pg.click('table[data-group="failed"] button:has-text("Remove")')       # no file, so no "delete its file?" prompt
    pg.wait_for_function("document.querySelectorAll('#rec-body table').length")
    assert calls == ["/api/recordings/1", "/api/recordings/3", "/api/recordings/7?delete=1"]
    pg.close()


def test_nothing_recorded_says_how_to_record(browser):  # noqa: F811
    pg = open_dvr(browser, [])
    assert "Nothing recorded yet" in pg.text_content("#rec-body")
    assert pg.text_content("#rec-sum") == ""
    pg.close()


def _rules_api(pg, deletes, posts):
    """/api/rules/4/retention says how many a setting deletes; POST /api/rules/4 saves it."""
    def handle(route):
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data))
            return route.fulfill(body=json.dumps({**RULES[0], "deleted": deletes}), content_type="application/json")
        if "/retention" in route.request.url:
            return route.fulfill(body=json.dumps({"deleted": deletes}), content_type="application/json")
        return route.fallback()
    pg.route("**/api/rules/4**", handle)


def test_a_retention_setting_that_deletes_recordings_asks_first(browser):  # noqa: F811
    pg = open_dvr(browser, RECS)
    posts, asked, answer = [], [], {"ok": False}
    _rules_api(pg, 2, posts)
    pg.on("dialog", lambda d: (asked.append(d.message), d.accept() if answer["ok"] else d.dismiss()))
    pg.select_option('#rule-body select[data-f="keep_last"]', "1")
    pg.wait_for_function("document.querySelector('#rule-body select[data-f=\"keep_last\"]').value === '0'")  # put back
    assert asked and "deletes 2 recordings of Late Movie" in asked[0] and posts == []
    answer["ok"] = True
    pg.select_option('#rule-body select[data-f="keep_last"]', "1")
    pg.wait_for_function("document.querySelector('#toast') && !document.querySelector('#toast').classList.contains('hidden')")
    assert posts == [{"keep_last": 1}]
    pg.close()


def test_a_retention_setting_that_deletes_nothing_just_saves(browser):  # noqa: F811
    pg = open_dvr(browser, RECS)
    posts, asked = [], []
    _rules_api(pg, 0, posts)
    pg.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    pg.select_option('#rule-body select[data-f="watched_days"]', "7")
    pg.wait_for_function("document.querySelector('#toast') && !document.querySelector('#toast').classList.contains('hidden')")
    assert posts == [{"watched_days": 7}] and asked == []
    pg.close()
