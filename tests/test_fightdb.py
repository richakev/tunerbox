"""Wrestling and fight cards from TheSportsDB (fightdb.py): added to what Sports & Events already lists,
never a second row, and nothing changes when they're off or TheSportsDB has nothing."""
import json
import time
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from tunerbox import api, config, db, fightdb, gamestats, guide, sports


def _show(eid, name, start, timed=True, card="Singles Match\r\nBig Cass vs. Chad Gable", result=None, day=None):
    """A TheSportsDB event as it comes back from the API."""
    utc = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(start if timed else start - start % 86400))
    return {"idEvent": str(eid), "strEvent": name, "strTimestamp": utc, "dateEvent": utc[:10],
            "strTime": utc[11:] if timed else "00:00:00", "strTimeLocal": "20:00:00" if timed else "",
            "dateEventLocal": day or date.fromtimestamp(start).isoformat(), "strVenue": "Simmons Bank Arena",
            "strCity": "North Little Rock, Arkansas", "strCountry": "United States", "strPostponed": "no",
            "strDescriptionEN": card, "strResult": result if result is not None else card}


def _keep(key, *shows):
    evs = [fightdb.parse(key, s) for s in shows]
    db.run("DELETE FROM fight_events")
    for ev in evs:
        db.run("INSERT INTO fight_events(id, promo, day, start, data) VALUES (?, ?, ?, ?, ?)",
               (ev["id"], key, ev["day"], ev["start"], json.dumps(ev)))
    fightdb._cache["t"] = 0
    gamestats._lookup["t"] = 0
    return evs


@pytest.fixture
def lineup():
    """A playlist with two lineup channels and a PPV event-feed group."""
    sid = db.run("INSERT INTO sources(name, type, url) VALUES ('p', 'm3u', 'http://x')")

    def channel(n, title, start, stop, category="", is_new=1):      # Gracenote flags a first run "New"
        db.run("INSERT INTO streams(key, source_id, name, url) VALUES (?, ?, ?, 'http://s')", (f"k{n}", sid, f"C{n}"))
        db.run("INSERT INTO lineup(number, name) VALUES (?, ?)", (n, f"C{n}"))
        db.run("INSERT INTO mappings(number, stream_key, mode) VALUES (?, ?, 'manual')", (n, f"k{n}"))
        db.run("INSERT INTO programs(channel, start, stop, title, category, is_new) VALUES (?, ?, ?, ?, ?, ?)",
               (f"gn:{n}", start, stop, title, category, is_new))

    def feed(key, name):
        db.run("INSERT INTO streams(key, source_id, name, url, grp) VALUES (?, ?, ?, 'http://f', 'US| PPV EVENT')",
               (key, sid, name))

    config.update({"sports_leagues": []})        # ESPN off: these tests are about TheSportsDB alone
    yield channel, feed
    guide.invalidate()


def _overview():
    guide.invalidate()
    sports._fc_cache["key"] = None
    return sports.overview()


def test_parse_keeps_the_card_and_holds_back_results():
    now = int(time.time())
    ev = fightdb.parse("wwe", _show(1, "RAW #1749", now + 3600, timed=False))
    assert ev["timed"] is False and ev["card"] == [{"type": "Singles Match", "who": "Big Cass vs. Chad Gable"}]
    assert ev["results"] == []                       # before the show both fields hold the card
    done = fightdb.parse("aew", _show(2, "Collision #172", now - 6 * 3600, card="Tag Team Match\r\nA vs. B",
                                      result="Tag Team Match\r\nA defeat B"))
    assert done["results"] == [{"type": "Tag Team Match", "who": "A defeat B"}]
    assert fightdb.public(done)["results"]           # over: shown
    soon = fightdb.parse("aew", _show(3, "Dynamite #374", now - 600, card="Tag Team Match\r\nA vs. B",
                                      result="Tag Team Match\r\nA defeat B"))
    assert fightdb.public(soon)["results"] == []     # still on: not spoiled
    assert fightdb.parse("wwe", {**_show(4, "X", now), "strPostponed": "yes"}) is None


def test_a_listing_gets_its_shows_card_and_no_second_row(lineup):
    channel, feed = lineup
    now = int(time.time())
    channel(2, "WWE Monday Night Raw", now - 600, now + 7200, "Series")
    feed("f1", "WWE RAW #1749 LIVE")                 # an event feed for the same show
    _keep("wwe", _show(1, "RAW #1749", now, timed=False))
    on_now = _overview()["on_now"]
    assert [p["title"] for p in on_now] == ["WWE Monday Night Raw"]         # one row: the listing
    p = on_now[0]
    assert p["fight"]["name"] == "RAW #1749" and p["fight"]["venue"] == "Simmons Bank Arena"
    assert p["matchup"] == "Big Cass vs. Chad Gable" and p["sport"] == "Wrestling"
    assert [f["key"] for f in p["feeds"]] == ["f1"]                       # and the feed named for it


def test_another_show_of_the_promotion_isnt_matched(lineup):
    channel, _ = lineup
    now = int(time.time())
    channel(2, "WWE NXT", now - 600, now + 7200, "Series")
    _keep("wwe", _show(1, "RAW #1749", now, timed=False))                 # Raw's card isn't NXT's
    assert "fight" not in _overview()["on_now"][0]


def test_a_replay_or_another_week_isnt_matched(lineup):
    channel, _ = lineup
    now = int(time.time())
    channel(2, "WWE Raw Rewind", now - 600, now + 3600, "Series")
    channel(3, "WWE Monday Night Raw", now - 600, now + 3600, "Series")
    _keep("wwe", _show(1, "RAW #1749", now + 7 * 86400, timed=False))     # next week's
    assert not any("fight" in p for p in _overview()["on_now"])


def test_a_show_only_a_feed_carries_gets_one_row(lineup):
    _, feed = lineup
    now = int(time.time())
    feed("f1", "PPV EVENT 06: Cage Warriors 214 Unplugged (1:00 PM ET)")
    feed("f2", "LIVE EVENT 05 - 1pm Cage Warriors 214: Unplugged")
    feed("f3", "PPV EVENT 07: Cage Warriors 213")                         # another show: not this one
    _keep("cagewarriors", _show(9, "Cage Warriors 214", now + 3600))
    up = _overview()["upcoming"]
    rows = [p for p in up if p.get("fight")]
    assert len(rows) == 1 and rows[0]["title"] == "Cage Warriors 214" and rows[0]["sport"] == "MMA"
    assert sorted(f["key"] for f in rows[0]["feeds"]) == ["f1", "f2"]


@pytest.mark.parametrize(("hour", "section"), [(18, "upcoming"), (20, "on_now")])
def test_dated_wrestling_event_feeds_show_in_sports_without_a_cached_card(lineup, monkeypatch, hour, section):
    _, feed = lineup
    et = timezone(timedelta(hours=-5))
    now = int(datetime(2026, 11, 30, hour, tzinfo=et).timestamp())
    monkeypatch.setattr(sports.time, "time", lambda: now)
    feed("f1", "LIVE EVENT 01 - 8pm WWE Monday Night RAW")
    feed("f2", "PPV EVENT 01: WWE Monday Night RAW (11.30 8:00 PM ET)")

    rows = _overview()[section]
    row = next(p for p in rows if p["title"] == "WWE Monday Night RAW")
    assert (row["sport"], row["start"], row["is_live"], [f["key"] for f in row["feeds"]]) == (
        "Wrestling", int(datetime(2026, 11, 30, 20, tzinfo=et).timestamp()), int(hour == 20), ["f1", "f2"])


def test_dated_24_hour_feed_uses_its_zone_and_keeps_event_number():
    start = int(datetime(2026, 12, 1, 1, tzinfo=timezone.utc).timestamp())
    item = fightdb.feed_schedule("PPV Event 01: UFC 310 start:2026-11-30 20:00:00 ET", start)
    assert item["title"] == "UFC 310" and item["start"] == start
    assert fightdb.feed_schedule("UFC 310 (11.30 24:30 ET)", start) is None
    assert fightdb.feed_schedule("UFC 310 20:00", start) is None


def test_eastern_event_feed_time_uses_daylight_saving():
    now = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())
    item = fightdb.feed_schedule("PPV EVENT 01: WWE RAW (6.1 8:00 PM ET)", now)
    assert item["start"] == int(datetime(2026, 6, 2, 0, tzinfo=timezone.utc).timestamp())


def test_cached_feed_schedule_keeps_time_dependent_year_and_independent_results():
    name = "PPV EVENT 01: WWE RAW (11.30 8:00 PM ET)"
    start = int(datetime(2026, 12, 1, 1, tzinfo=timezone.utc).timestamp())
    fightdb._feed_schedule_parts.cache_clear()
    before = fightdb.feed_schedule(name, start)
    before["title"] = "changed"
    after = fightdb.feed_schedule(name, start + fightdb.SHOW_LONG + 1)

    assert after["title"] == "WWE RAW"
    assert after["start"] == int(datetime(2027, 12, 1, 1, tzinfo=timezone.utc).timestamp())
    assert fightdb._feed_schedule_parts.cache_info().hits == 1


def test_cached_scheduled_feeds_reflect_feed_and_region_changes(lineup):
    _, feed = lineup
    now = int(datetime(2026, 11, 30, 20, tzinfo=timezone.utc).timestamp())
    feed("f1", "PPV EVENT 01: WWE RAW (11.30 8:00 PM ET)")
    first = sports._scheduled_feed_rows([], [], now)
    assert [f["key"] for f in first[0]["feeds"]] == ["f1"]
    assert not first[0]["is_live"]
    live = sports._scheduled_feed_rows([], [], first[0]["start"])
    assert live[0]["is_live"]

    db.run("UPDATE streams SET status='ok' WHERE key='f1'")
    second = sports._scheduled_feed_rows([], [], now)
    assert second[0]["feeds"][0]["status"] == "ok"

    db.run("UPDATE streams SET name='PPV EVENT 01: WWE NXT (11.30 8:00 PM ET)' WHERE key='f1'")
    assert sports._scheduled_feed_rows([], [], now)[0]["title"] == "WWE NXT"
    config.update({"sports_regions": "CA"})
    assert sports._scheduled_feed_rows([], [], now) == []


def test_scheduled_feed_groups_keep_different_times_and_titles_separate(lineup, monkeypatch):
    _, feed = lineup
    now = int(datetime(2026, 11, 30, 20, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(sports.time, "time", lambda: now)
    feed("f1", "PPV EVENT 01: WWE RAW (11.30 8:00 PM ET)")
    feed("f2", "LIVE EVENT 02 - 8pm WWE RAW")
    feed("f3", "PPV EVENT 03: WWE RAW (11.30 9:00 PM ET)")
    feed("f4", "PPV EVENT 04: WWE NXT (11.30 8:00 PM ET)")
    feed("f5", "PPV EVENT 05: WWE RAW (12.01 8:00 PM ET)")

    rows = _overview()["upcoming"]
    assert [(p["title"], [f["key"] for f in p["feeds"]]) for p in rows] == [
        ("WWE RAW", ["f2", "f1"]), ("WWE NXT", ["f4"]),
        ("WWE RAW", ["f3"]), ("WWE RAW", ["f2", "f5"])]


def test_no_row_without_a_feed_or_a_real_start_time(lineup):
    _, feed = lineup
    now = int(time.time())
    feed("f1", "WWE SmackDown #1424")
    feed("f2", "LIVE EVENT 02 - 9pm WWE SmackDown")
    _keep("wwe", _show(1, "SmackDown #1424", now + 3600, timed=False),    # only the date is known
          _show(2, "RAW #1750", now + 7200))                                # no feed carries it
    upcoming = _overview()["upcoming"]
    assert not any(p.get("fight") or p["title"] == "WWE SmackDown" for p in upcoming)


def test_ufc_stays_on_espn_when_espn_follows_it(lineup):
    config.update({"sports_leagues": ["ufc"]})
    assert "ufc" not in fightdb.selected()
    config.update({"sports_leagues": []})
    assert "ufc" in fightdb.selected()


def test_off_changes_nothing(lineup):
    channel, feed = lineup
    now = int(time.time())
    channel(2, "WWE Monday Night Raw", now - 600, now + 7200, "Series")
    feed("f1", "PPV EVENT 06: Cage Warriors 214 Unplugged")
    _keep("wwe", _show(1, "RAW #1749", now, timed=False))
    config.update({"fight_promotions": []})
    out = _overview()
    assert [p["title"] for p in out["on_now"]] == ["WWE Monday Night Raw"]
    assert not any("fight" in p for p in out["on_now"] + out["upcoming"])


def test_stats_panel_gets_the_card(lineup):
    channel, _ = lineup
    now = int(time.time())
    channel(2, "WWE Monday Night Raw", now - 600, now + 7200, "Series")
    _keep("wwe", _show(1, "RAW #1749", now, timed=False))
    guide.invalidate()
    d = TestClient(api.app).get("/api/sports/stats?ch=2").json()
    assert d["game"] is None and d["fight"]["name"] == "RAW #1749" and d["enabled"] is True
    assert d["fight"]["card"][0]["who"] == "Big Cass vs. Chad Gable"


def test_refresh_reads_each_promotion_and_keeps_what_it_had(monkeypatch):
    now = int(time.time())
    calls = []

    def fake(client, call):
        calls.append(call)
        if "4563" in call:
            raise httpx.ConnectError("down")
        if "eventsday" in call:     # every promotion's shows that day: only the picked ones are kept
            return [{**_show(5, "NXT #866", now + 3600), "idLeague": "4444"}, {**_show(6, "RevPro Contenders", now), "idLeague": "9999"}]
        return [_show(1, "RAW #1749", now + 3600, timed=False)] if "next" in call else []
    monkeypatch.setattr(fightdb, "_get", fake)
    slept = []
    assert fightdb.refresh(["wwe", "aew"], now=now, sleep=slept.append) == 5   # AEW's two failed
    assert len(calls) == 7 and slept == [fightdb.GAP] * 6                       # spaced out
    assert sum("eventsday.php" in c for c in calls) == 3                         # the next three days
    assert sorted(e["name"] for e in fightdb.events(now - 86400, now + 86400, ["wwe"])) == ["NXT #866", "RAW #1749"]
    assert db.one("SELECT count(*) n FROM fight_events")["n"] == 2                # RevPro isn't picked
    db.run("DELETE FROM fight_events WHERE id='tsdb:5'")
    monkeypatch.setattr(fightdb, "_get", lambda client, call: (_ for _ in ()).throw(httpx.ConnectError("down")))
    assert fightdb.refresh(["wwe"], now=now, sleep=lambda s: None) == 0
    assert [e["name"] for e in fightdb.events(now - 86400, now + 86400, ["wwe"])] == ["RAW #1749"]   # still there


def test_due_after_a_show_and_every_few_hours(monkeypatch):
    now = int(time.time())
    assert fightdb.due(now)                                   # never read
    db.set_meta("fight_read", now)
    db.set_meta("fight_sig", ",".join(fightdb.selected()))
    assert not fightdb.due(now)
    assert fightdb.due(now + fightdb.EVERY + 1)
    _keep("wwe", _show(1, "RAW #1749", now + 600))
    assert fightdb.due(now + 600 + fightdb.AFTER_SHOW)        # Raw is over: its results and the next show


def test_promotion_names():
    assert fightdb.promotion_of("WWE Monday Night Raw") == "wwe"
    assert fightdb.promotion_of("All Elite Wrestling: Collision") == "aew"
    assert fightdb.promotion_of("LIVE EVENT 01 - 8:30am ONE Friday Fights 180") == "one"
    assert fightdb.promotion_of("flohockey: Ottawa Valley Titans U14 AAA vs Pittsburgh U14") == ""
    assert fightdb.promotion_of("Glory") == "" and fightdb.promotion_of("Glory 98") == "glory"
    assert fightdb.promotion_of("One Tree Hill") == ""


def test_a_feed_for_another_show_isnt_matched():
    now = int(time.time())
    _keep("ufc", _show(1, "UFC Fight Night 295 Adesanya vs Magomedov", now + 86400))
    soon = date.fromtimestamp(now + 86400)
    assert fightdb.for_feed("UFC FIGHT NIGHT: ADESANYA VS MAGOMEDOV PRELIMS", now)["id"] == "tsdb:1"
    assert fightdb.for_feed("UFC event: 1 name: UFC FIGHT NIGHT: PROCHAZKA VS STIRLING start:2026-11-21 08:25:00", now) is None
    assert fightdb.for_feed("UFC 294: Somebody vs Else", now) is None                          # another number
    assert fightdb.for_feed(f"UFC Fight Night 295 start:{soon.isoformat()} 20:00:00", now)["id"] == "tsdb:1"
    assert fightdb.for_feed("UFC Fight Night 295 start:2020-01-04 20:00:00", now) is None      # another date
    _keep("cagewarriors", _show(2, "Cage Warriors 215 Manchester", now + 3600))
    assert fightdb.for_feed("PPV EVENT 06: Cage Warriors 214 Unplugged (11.27 1:00 PM ET)", now) is None


def test_a_247_channels_filler_isnt_the_show(lineup):
    """A channel of old fights all day ("UFC" every hour) on the day of a UFC show: not the show."""
    channel, _ = lineup
    now = int(time.time())
    channel(2, "UFC", now - 600, now + 3000, "Sports")
    channel(3, "Bare Knuckle Fighting Championship", now - 600, now + 3000, "Sports")
    _keep("ufc", _show(1, "UFC Fight Night 295 Adesanya vs Magomedov", now + 5 * 3600))
    bkfc = fightdb.parse("bkfc", _show(2, "BKFC Fight Night Hershey Pague vs Richman", now, timed=False))
    db.run("INSERT INTO fight_events(id, promo, day, start, data) VALUES (?, ?, ?, ?, ?)",
           (bkfc["id"], "bkfc", bkfc["day"], bkfc["start"], json.dumps(bkfc)))
    fightdb._cache["t"] = 0
    assert not any("fight" in p for p in _overview()["on_now"])
    db.run("UPDATE programs SET is_live=1 WHERE channel='gn:3'")         # live: it is the show
    assert [p["title"] for p in _overview()["on_now"] if p.get("fight")] == ["Bare Knuckle Fighting Championship"]


def test_a_gracenote_rerun_of_the_show_is_a_replay_without_its_card(lineup):
    channel, _ = lineup
    now = int(time.time())
    channel(2, "WWE Monday Night Raw", now - 600, now + 7200, "Series", is_new=0)    # neither New nor Live
    _keep("wwe", _show(1, "RAW #1749", now, timed=False))
    p = next(p for p in _overview()["on_now"] if p["title"] == "WWE Monday Night Raw")
    assert p["kind"] == "replay" and "fight" not in p
