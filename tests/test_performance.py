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
