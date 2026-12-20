"""Opt-in scoreboard recording rules. Only guide-matched channels can be recorded."""
import json
import logging
import threading

from . import config, db, guide, scoreboard, sports, sports_ranking

log = logging.getLogger("tunerbox.sports_dvr")
MAX_EXTRA = 2 * 3600
_last = None
_lock = threading.Lock()


def tick(now):
    active = config.get("sports_record_favorites") or config.get("sports_record_leagues")
    sig = (now // 60 if active else 0, config.get("sports_record_favorites"), tuple(config.get("sports_record_leagues") or []),
           tuple(config.get("sports_teams") or []), config.get("dvr_enabled"))
    if sig == _last or not _lock.acquire(False):
        return

    def run():
        global _last
        try:
            sync(now)
            _last = sig
        except Exception:
            log.exception("Sports recording rules")
        finally:
            _lock.release()

    threading.Thread(target=run, name="sports-dvr", daemon=True).start()


def sync(now):
    leagues = set(config.get("sports_record_leagues") or [])
    teams = scoreboard.favorites() if config.get("sports_record_favorites") else set()
    enabled = config.get("dvr_enabled", True) and bool(leagues or teams)
    events = scoreboard.events(now - 8 * 3600, now + 2 * 86400) if enabled else []
    wanted = {e["id"]: e for e in events if (e["league"] in leagues or scoreboard.favorite_teams(e, teams))
              and e["state"] != "post" and e.get("notice") not in ("Canceled", "Postponed")}
    candidates = {}
    if wanted:
        for p in sports._sport_programs(now, now + 2 * 86400, events):
            event = p["game"]
            if not event or event["id"] not in wanted or p["stop"] <= now:
                continue
            ch = guide.channel(p["ch"]["number"])
            if ch and ch["mapped"]:
                candidates.setdefault(event["id"], []).append(p)
    streams = {r["key"]: r for r in sports.broadcast_rows()} if candidates else {}
    for listings in candidates.values():
        listings.sort(key=lambda p: (sports_ranking.option(p["ch"], streams, now)[0], p["ch"]["number"]))
    with db.conn() as con:
        con.execute("DELETE FROM sports_recordings WHERE scheduled_stop < ?", (now - 7 * 86400,))
        links = {r["event_id"]: r for r in con.execute(
            """SELECT s.*, r.status, r.number, r.start, r.file FROM sports_recordings s
               LEFT JOIN recordings r ON r.id=s.recording_id""")}
        for eid, link in links.items():
            if link["status"] == "scheduled" and not link["file"] and eid not in wanted:
                con.execute("DELETE FROM recordings WHERE id=? AND status='scheduled'", (link["recording_id"],))
                con.execute("DELETE FROM sports_recordings WHERE event_id=?", (eid,))
        for eid, listings in candidates.items():
            link = links.get(eid)
            if link and (link["status"] != "scheduled" or link["file"]):
                continue
            p = listings[0]
            ch = p["ch"]
            alternatives = json.dumps([q["ch"]["number"] for q in listings[1:]
                                       if q["start"] <= p["start"] < q["stop"]])
            if link:
                rid = link["recording_id"]
                if (link["number"], link["start"], link["scheduled_stop"], link["alternatives"]) == (
                        ch["number"], p["start"], p["stop"], alternatives):
                    continue
                updated = con.execute("""UPDATE OR IGNORE recordings SET number=?, channel_name=?, start=?, stop=?
                                         WHERE id=? AND status='scheduled'""",
                                      (ch["number"], ch["name"], p["start"], p["stop"], rid))
                if not updated.rowcount:
                    continue
            else:
                # Don't duplicate a user or series recording of any simulcast.
                if any(con.execute("SELECT 1 FROM recordings WHERE number=? AND start=?",
                                   (q["ch"]["number"], q["start"])).fetchone() for q in listings):
                    continue
                cur = con.execute("""INSERT INTO recordings(number, channel_name, title, subtitle, descr, start, stop)
                                     VALUES (?,?,?,?,?,?,?)""",
                                  (ch["number"], ch["name"], p["title"], scoreboard.title(wanted[eid]),
                                   p.get("descr") or "", p["start"], p["stop"]))
                rid = cur.lastrowid
            con.execute("""INSERT OR REPLACE INTO sports_recordings(event_id, recording_id, scheduled_stop, alternatives)
                           VALUES (?,?,?,?)""", (eid, rid, p["stop"], alternatives))


def attach(rec, streams):
    """Recheck opt-in at start in case settings changed since the last scheduling pass."""
    if rec.get("file"):  # An explicit resume keeps its own recording window.
        return True
    link = db.one("""SELECT s.*, e.data FROM sports_recordings s LEFT JOIN sports_events e ON e.id=s.event_id
                     WHERE s.recording_id=?""", (rec["id"],))
    if not link:
        return True
    event = json.loads(link["data"]) if link["data"] else None
    if not event or event.get("notice") in ("Postponed", "Canceled") or event["state"] == "post":
        return False
    if event["league"] not in (config.get("sports_record_leagues") or []) and not (
            config.get("sports_record_favorites") and scoreboard.favorite_teams(event)):
        return False
    rec["sports_link"] = link
    keys = {s["key"] for s in streams}
    for number in json.loads(link["alternatives"]):
        ch = guide.channel(number)
        if ch and ch["mapped"]:
            streams.extend(guide.stream_rows([k for k in ch["streams"] if k not in keys]))
            keys.update(ch["streams"])
    return True


def deadline(rec, now, padding):
    """Poll only around the scheduled end. Keep capturing on the same tuner during overtime."""
    link = rec["sports_link"]
    stop = link["scheduled_stop"]
    limit = stop + MAX_EXTRA
    if now < stop:
        return stop
    if "final_stop" not in rec:
        row = db.one("SELECT data FROM sports_events WHERE id=?", (link["event_id"],))
        live = row and json.loads(row["data"])["state"] == "in"
        if live and now < limit:
            rec["extended"] = True
            until = min(now + 30, limit)
            db.run("UPDATE recordings SET stop=? WHERE id=? AND status='recording'", (until, rec["id"]))
            return until
        rec["final_stop"] = min(now, limit) if rec.get("extended") or live else stop
        db.run("UPDATE recordings SET stop=? WHERE id=? AND status='recording'", (rec["final_stop"], rec["id"]))
    return rec["final_stop"] + padding
