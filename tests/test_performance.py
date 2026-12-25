"""The shortcuts that keep a big playlist quick: each must give the same answer as doing the work again."""
import json
import time
import xml.etree.ElementTree as ET

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from tunerbox import api, db, epg, guide, scoreboard, sports, vod


def _team(name, nick, loc):
    return {"id": nick, "name": name, "nick": nick, "loc": loc, "short": nick, "abbr": loc[:3].upper(), "score": "0", "logo": ""}


def _game(start):
    return {"id": "nfl:1", "league": "nfl", "start": start, "state": "in", "detail": "", "on": [],
            "home": _team("Philadelphia Eagles", "Eagles", "Philadelphia"), "away": _team("Dallas Cowboys", "Cowboys", "Dallas")}


@pytest.fixture
def now(monkeypatch):
    t = int(time.time()) // 600 * 600 + 60          # never next to a ten-minute edge, where matches are redone
    monkeypatch.setattr(scoreboard, "_match_cache", {"entry": None})
    return t


def _program(channel, start, stop, title, subtitle=""):
    db.run("INSERT INTO programs(channel, start, stop, title, subtitle, category) VALUES (?, ?, ?, ?, ?, 'Sports')",
           (channel, start, stop, title, subtitle))


def _counted(monkeypatch):
    calls, real = [], scoreboard.text_matches
    monkeypatch.setattr(scoreboard, "text_matches", lambda *a: calls.append(1) or real(*a))
    return calls


def _match(evs, now):
    return scoreboard.match_programs(evs, {"gn:5"}, now - 3600, now + 86400, cache_key="k")


def test_a_score_update_keeps_the_matches(monkeypatch, now):
    _program("gn:5", now, now + 7200, "NFL Football", "Dallas Cowboys at Philadelphia Eagles")
    calls = _counted(monkeypatch)
    ev = _game(now)
    want = {("gn:5", now): "nfl:1"}
    assert _match([ev], now) == want and calls
    calls.clear()
    monkeypatch.setattr(scoreboard, "selected", lambda: ["nfl"])
    monkeypatch.setattr(scoreboard, "fetch", lambda client, key, day: [])
    scoreboard.refresh(full=False)
    scored = {**ev, "state": "post", "period": 4, "home": {**ev["home"], "score": "21"}}
    assert _match([scored], now) == want and not calls


def test_a_moved_game_or_new_team_is_matched_again(now):
    _program("gn:5", now, now + 7200, "NFL Football", "Dallas Cowboys at Philadelphia Eagles")
    ev = _game(now)
    assert _match([ev], now)
    assert _match([{**ev, "start": now + 6 * 3600}], now) == {}
    assert _match([{**ev, "home": _team("New York Giants", "Giants", "New York")}], now) == {}


def test_remembered_sport_verdicts_are_the_same(monkeypatch):
    monkeypatch.setattr(sports, "_maybe_memo", {})
    monkeypatch.setattr(sports, "MAYBE_MAX", 3)         # small enough to be emptied on the way
    listings = [{"title": t, "category": c, "subtitle": s} for t, c, s in [
        ("College Football", "Sports", ""), ("Evening News", "News", ""), (None, None, None),
        ("Special", "", "NBA Basketball"), ("Special", "", ""), ("Special", "Basketball", "")]]
    want = [True, False, False, True, False, True]
    assert [sports._maybe_sport(p) for p in listings] == want
    assert [sports._maybe_sport(p) for p in listings] == want
    assert len(sports._maybe_memo) <= 3


def _lineup(n):
    for i in range(1, n + 1):
        db.run("INSERT INTO lineup(number, name) VALUES (?, ?)", (i, f"Café & Co {i}"))
    guide.invalidate()


def test_channels_reply_is_unchanged():
    _lineup(3)
    r = TestClient(api.app).get("/api/channels?all=1")
    want = [{k: v for k, v in c.items() if k != "streams"} | {"alts": 0} for c in guide.channels(True)]
    assert len(want) == 3 and r.headers["content-type"] == "application/json"
    assert r.content == json.dumps(jsonable_encoder(want), ensure_ascii=False, separators=(",", ":")).encode()


@pytest.mark.parametrize("count", [0, 1, 4, 5])
def test_epg_xml_has_every_channel_once_in_order(monkeypatch, count):
    monkeypatch.setattr(api, "XMLTV_CHANNELS", 2)       # channels fall in several parts, the last one full or not
    now = int(time.time())
    chans = [{"number": i, "name": f"A & B {i}", "logo": "", "epg": "x:shared" if i in (1, 4) else f"gn:{i}"}
             for i in range(1, count + 1)]
    chans.append({"number": 99, "name": "No guide", "logo": "http://l/?a=1&b=2", "epg": None})
    monkeypatch.setattr(guide, "channels", lambda *a: chans)
    for key in {c["epg"] for c in chans if c["epg"]}:
        _program(key, now, now + 1800, "One <1>")
        _program(key, now + 1800, now + 3600, "Two")
    r = TestClient(api.app).get("/epg.xml")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
    tv = ET.fromstring(r.text)
    assert [c.get("id") for c in tv.findall("channel")] == [f"ch{c['number']}" for c in chans]
    assert [(p.get("channel"), p.findtext("title")) for p in tv.findall("programme")] == [
        (f"ch{i}", t) for i in range(1, count + 1) for t in ("One <1>", "Two")]
    assert [e.tag for e in tv] == ["channel"] * len(chans) + ["programme"] * 2 * count


def test_epg_xml_reads_a_few_channels_at_a_time(monkeypatch):
    monkeypatch.setattr(api, "XMLTV_CHANNELS", 2)
    asked = []
    monkeypatch.setattr(epg, "programs", lambda keys, *a: asked.append(len(keys)) or {})
    list(api._xmltv([{"number": i, "name": "n", "logo": "", "epg": f"gn:{i}"} for i in range(5)], 0))
    assert asked == [2, 2, 1]


def test_recently_added_uses_its_index():
    plan = " ".join(r["detail"] for r in db.rows(
        f"EXPLAIN QUERY PLAN SELECT {vod._COLS} {vod._FROM} WHERE t.kind=? AND t.added>0 "
        "ORDER BY t.added DESC, t.name LIMIT 60", ("movie",)))
    assert "ix_vod_added" in plan


def test_remembered_kinds_still_depend_on_everything_they_should():
    """Two listings with the same texts but another flag, guide or year must not share an answer."""
    p = {"title": "AEW Dynamite", "category": "Sports", "subtitle": "", "is_live": 0, "is_new": 0}
    assert sports.sport_type(p) == "Wrestling"
    for _ in range(2):
        assert sports.program_kind({**p, "channel": "x:a"}) == "on"
        assert sports.program_kind({**p, "channel": "gn:5"}) == "replay"
        assert sports.program_kind({**p, "channel": "gn:5", "is_new": 1}) == "live"
        assert sports.program_kind({**p, "channel": "gn:5", "is_live": 1}) == "live"
        assert sports.program_kind(p, genres="Talk") == "show"
        old = {**p, "title": "Slammiversary 2024"}
        assert sports.program_kind(old, now=1_720_000_000) == "on"          # July 2024
        assert sports.program_kind(old, now=1_790_000_000) == "replay"      # September 2026
        assert sports.sport_type({"title": "Special", "category": "", "genres": "Series|Basketball"}) == "Basketball"
        assert sports.sport_type({"title": "Special", "category": None, "genres": None}) == ""


@pytest.mark.parametrize("desc", [0, 1])
def test_guide_json_from_fewer_columns_is_unchanged(monkeypatch, desc):
    now = int(time.time())
    db.run("INSERT INTO programs VALUES ('gn:5', ?, ?, 'College Football', 'Texas at Texas A&M', 'Big game', 'S01E02', "
           "'Sports', 'TV-G', 'http://p/1', 1, 1)", (now, now + 3600))
    db.run("INSERT INTO programs(channel, start, stop) VALUES ('gn:5', ?, ?)", (now + 3600, now + 7200))
    monkeypatch.setattr(guide, "channels", lambda *a: [{"number": 5, "name": "ESPN", "label": "ESPN", "epg": "gn:5"}])
    client, url, real, asked = TestClient(api.app), f"/guide.json?desc={desc}&teams=1", epg.programs, []

    def everything(*a, cols="*"):
        asked.append(cols)
        return real(*a)
    got = client.get(url)
    monkeypatch.setattr(epg, "programs", everything)
    assert got.status_code == 200 and got.content == client.get(url).content
    assert ("descr" in asked[0]) == bool(desc)
    assert got.json() == {
        "programs": {"5": [[now, now + 3600, "College Football", "Texas at Texas A&M", "Big game" if desc else "",
                            "Sports", "S01E02", "TV-G"], [now + 3600, now + 7200, "", "", "", "", "", ""]]},
        "matchups": {"5": {str(now): "Texas at Texas A&M"}}}


def test_vod_counts_match_the_separate_queries():
    for i, (on, tags) in enumerate([(1, ""), (0, ""), (1, '["EN"]')], 1):      # shown, off, only EN shown
        db.run("INSERT INTO sources(id, name, type, url, enabled, vod_movies, vod_series, vod_tags) "
               "VALUES (?, 'p', 'xtream', 'http://p', ?, 1, 1, ?)", (i, on, tags))
        for n, (kind, tag, hidden) in enumerate([("movie", "EN", 0), ("movie", "FR", 0), ("movie", "", 0),
                                                 ("series", "EN", 0), ("series", "DE", 1)]):
            db.run("INSERT INTO vod_titles(id, source_id, kind, name, tag, hidden) VALUES (?, ?, ?, 'n', ?, ?)",
                   (f"{i}:{n}", i, kind, tag, hidden))
    c = vod.counts()
    assert c["tags"] == db.one(f"SELECT count(DISTINCT t.tag) n {vod._FROM}")["n"] == 3
    for kind, want in (("movie", 4), ("series", 2)):
        assert c[kind]["total"] == db.one(f"SELECT count(*) n {vod._FROM} WHERE t.kind=?", (kind,))["n"] == want
