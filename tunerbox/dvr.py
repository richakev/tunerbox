"""DVR: one-off and series recordings. A recording is one more reader of the channel's shared tuner
(tuner.py), so recording what a TV is watching doesn't use a second provider connection."""
import logging
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config, db, guide, media, sports_dvr, tuner
from .streaming import NO_WINDOW, ffmpeg_bin

log = logging.getLogger("tunerbox.dvr")
_active = {}  # recording id -> tuner.Subscriber
_busy = set()  # recording ids whose capture thread hasn't finished (still writing or making the MP4)
RESUME_WAIT = 30  # seconds Record waits for a stopped recording to finish its MP4 before adding to it
MIN_FREE_START = 2_000_000_000      # don't start a recording with less free space than this
MIN_FREE_RUNNING = 500_000_000      # stop running recordings (keeping what they have) below this
MIN_KEEP = 200_000                  # smaller captures are treated as "no data"


def rec_dir() -> Path:
    p = config.data_path(config.get("recordings_dir", "recordings"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ext(base: Path, ext):
    """base + extension. (Path.with_suffix would cut "Mr. Robot (...)" down to "Mr.ts".)"""
    return base.with_name(base.name + ext)


def _safe(s):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", s or "").strip()[:80] or "Recording"


# ------------------------------------------------------------------ scheduling
def schedule(number, start, stop, title="", subtitle="", descr="", episode="", rule_id=None, image=""):
    ch = guide.channel(number)
    name = ch["name"] if ch else str(number)
    db.run("""INSERT OR IGNORE INTO recordings(number, channel_name, title, subtitle, descr, episode,
              start, stop, rule_id, image) VALUES (?,?,?,?,?,?,?,?,?,?)""",
           (number, name, title or name, subtitle, descr, episode, int(start), int(stop), rule_id, image or ""))
    return db.one("SELECT * FROM recordings WHERE number=? AND start=?", (number, int(start)))


def record_program(number, start):
    """Record the show on `number` at `start` because someone asked to (Record on the TV), unlike
    schedule_program for series rules. A recording of it that was stopped (or failed) while the show is still
    on is picked up again: what it has so far goes back into its capture file and the rest is added to it, as
    when a stream drops and reconnects. Each show has one recording (UNIQUE number, start), so without this
    a second Record did nothing."""
    rec = schedule_program(number, start)
    if rec and _resumable(rec):
        _resume(rec["id"])
        rec = db.one("SELECT * FROM recordings WHERE id=?", (rec["id"],))
    return rec


RESUME_MIN_LEFT = 5     # seconds of the show that must be left to resume (tick() marks a show that has ended missed)


def _resumable(rec):
    """Stopped while the show is still on, and nothing else is recording the rest of it (_record_rest_apart)."""
    return (rec["status"] in ("cancelled", "failed") and rec["stop"] - time.time() > RESUME_MIN_LEFT
            and not db.one("""SELECT 1 FROM recordings WHERE number=? AND id!=? AND status IN ('scheduled','recording')
                              AND start < ? AND stop > ?""", (rec["number"], rec["id"], rec["stop"], rec["start"])))


def _resume(rec_id):
    """Pick a stopped recording up again without holding up the request: it goes back to 'scheduled' (tick()
    starts it) once its capture thread has finished, which may still be making the MP4. The new capture thread
    puts what it had back into the capture file (_continue_from) before adding the rest."""
    if rec_id in _busy:
        threading.Thread(target=_resume_when_free, args=(rec_id,), name="dvr-resume", daemon=True).start()
    else:
        _reopen(rec_id)


def _resume_when_free(rec_id):
    end = time.time() + RESUME_WAIT
    while rec_id in _busy and time.time() < end:
        time.sleep(0.2)
    if rec_id in _busy:
        log.warning("Recording %s: still finishing the stopped part, not resumed", rec_id)
    elif _reopen(rec_id):
        tick()


def _reopen(rec_id):
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rec_id,))
    if not rec or not _resumable(rec):
        return False
    db.run("UPDATE recordings SET status='scheduled', error='' WHERE id=?", (rec_id,))
    log.info("Recording %s: resumed", rec["title"])
    return True


def _continue_from(rec, old: Path, base: Path):
    """In a resumed recording's capture thread: put what it recorded before (`old`, usually the MP4) back into
    the capture file so the rest is added to it. True to go on recording. When ffmpeg can't read it back, it
    stays as it was, a recording of its own, and the rest of the show is recorded separately."""
    ts = _ext(base, ".ts")
    if old.exists() and old != ts:
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(old),
                            "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "mpegts", str(ts)],
                           capture_output=True, creationflags=NO_WINDOW)
        if r.returncode == 0 and ts.exists():
            old.unlink(missing_ok=True)
        else:
            ts.unlink(missing_ok=True)
            _record_rest_apart(rec, old)
            return False
    row = db.one("SELECT status FROM recordings WHERE id=?", (rec["id"],))
    if row and row["status"] == "recording":
        return True
    if row:                         # stopped again while that ran: make the MP4 of what it has
        _finish_file(rec["id"], base, cancelled=True)
    return False


def _record_rest_apart(rec, old: Path):
    db.run("UPDATE recordings SET status='cancelled', file=?, error=? WHERE id=?",
           (str(old), "Stopped early (the rest is a separate recording)", rec["id"]))
    log.warning("Recording %s: couldn't add to the stopped part, recording the rest separately", rec["title"])
    sub = f"{rec['subtitle']} (continued)" if rec["subtitle"] else "(continued)"
    schedule(rec["number"], int(time.time()), rec["stop"], rec["title"], sub, rec["descr"], rec["episode"],
             image=rec["image"])
    tick()


def schedule_program(number, start):
    ch = guide.channel(number)
    if not ch or not ch["epg"]:
        return None
    p = db.one("SELECT * FROM programs WHERE channel=? AND start<=? AND stop>?", (ch["epg"], start, start))
    if not p:
        return None
    return schedule(number, p["start"], p["stop"], p["title"], p["subtitle"], p["descr"], p["episode"], image=p["image"])


def add_rule(title, number=None, new_only=False):
    rid = db.run("INSERT INTO rules(title, number, new_only, created) VALUES (?,?,?,?)",
                 (title, number, int(new_only), int(time.time())))
    apply_rules()
    return rid


def enabled():
    """Setup › Settings › DVR › Recordings."""
    return config.get("dvr_enabled", True) is not False


def apply_rules():
    """Create scheduled recordings for upcoming airings that match series rules."""
    if not enabled():
        return 0
    now = int(time.time())
    chans = guide.channels(True)
    by_epg = {}
    for c in chans:
        if c["epg"] and c["mapped"]:
            by_epg.setdefault(c["epg"], c)  # lowest channel number wins
    made = 0
    for r in db.rows("SELECT * FROM rules"):
        if r["number"] is not None:
            c = guide.channel(r["number"])
            eps = [c["epg"]] if c and c["epg"] else []
        else:
            eps = list(by_epg)
        if not eps:
            continue
        q = ",".join("?" * len(eps))
        progs = db.rows(f"""SELECT * FROM programs WHERE channel IN ({q}) AND start > ?
                            AND lower(title)=lower(?) ORDER BY start""", (*eps, now, r["title"]))
        seen = set()
        for p in progs:
            if r["new_only"] and not p["is_new"]:
                continue
            ident = (p["subtitle"] or p["episode"] or str(p["start"])).lower()
            if ident in seen:
                continue  # same episode on another channel/time
            seen.add(ident)
            dup = db.one("""SELECT id FROM recordings WHERE rule_id=? AND status IN ('done','scheduled','recording')
                            AND lower(coalesce(subtitle,''))=? AND subtitle != ''""", (r["id"], (p["subtitle"] or "").lower()))
            if dup:
                continue
            num = r["number"] if r["number"] is not None else by_epg[p["channel"]]["number"]
            before = db.one("SELECT id FROM recordings WHERE number=? AND start=?", (num, p["start"]))
            if not before:
                schedule(num, p["start"], p["stop"], p["title"], p["subtitle"], p["descr"], p["episode"], r["id"], p["image"])
                made += 1
    return made


LIVE_AHEAD = 3600                       # conflicts(): how far ahead live TV is assumed to stay on


def conflicts():
    """Upcoming recordings that won't get a connection: {recording id: why}. Recordings of the same
    stream share one tuner, so one connection (even on different channel numbers); a channel whose
    backup feed is on a playlist with room is fine. Earlier recordings get first pick, as they do
    when they start. Live TV only counts when recordings don't take connections from it (Setup ›
    Settings › DVR): then what is on now is assumed to stay on for the next LIVE_AHEAD seconds."""
    from .connections import dvr_takes_over, limit_of, live_used
    now = int(time.time())
    before, after = int(config.get("dvr_pad_before", 60)), int(config.get("dvr_pad_after", 180))
    recs = db.rows("SELECT * FROM recordings WHERE status IN ('scheduled','recording') AND stop > ? ORDER BY start, id", (now,))
    takes = dvr_takes_over()
    if not recs or (takes and len(recs) < 2):
        return {}
    srcs = {s["id"]: s for s in db.rows("SELECT * FROM sources")}
    limits = {sid: limit_of(s) for sid, s in srcs.items()}
    if not any(limits.values()):
        return {}
    live = {} if takes else {sid: live_used(sid) for sid, lim in limits.items() if lim}
    feeds = {}                          # channel number -> its feeds (playlist, stream url), in the order they're tried
    for n in {r["number"] for r in recs}:
        c = guide.channel(n)
        feeds[n] = [(x["source_id"], x["url"]) for x in guide.stream_rows(c["streams"])] if c else []
    placed, out = [], {}                # placed: (start, stop, stream url, playlist, title)

    def busiest(sid, a, b, overlap):
        """Most streams on playlist `sid` recording at one moment in [a, b)."""
        mine = [p for p in overlap if p[3] == sid]
        return max((len({p[2] for p in mine if p[0] <= t < p[1]}) for t in {a, *(p[0] for p in mine if a <= p[0] < b)}),
                   default=0)

    def fits(sid, url, a, b, overlap):
        if any(p[2] == url for p in overlap) or not limits.get(sid):
            return True                 # joins a recording of the same stream, or no limit
        return busiest(sid, a, b, overlap) + (live.get(sid, 0) if a < now + LIVE_AHEAD else 0) < limits[sid]

    for r in recs:
        a, b = r["start"] - before, r["stop"] + after
        overlap = [p for p in placed if p[0] < b and a < p[1]]
        mine = feeds.get(r["number"], [])
        pick = next((f for f in mine if fits(*f, a, b, overlap)), None)
        if pick is None and mine:
            first = mine[0][0]
            sids = {f[0] for f in mine}
            others = list(dict.fromkeys(p[4] for p in overlap if p[3] in sids))
            lim = limits.get(first, 0)
            name = srcs[first]["name"] if first in srcs else "the playlist"
            rule = f"{name} allows {lim} connection{'' if lim == 1 else 's'} at a time"
            if others:
                out[r["id"]] = f"Overlaps {' and '.join(others[:2])}{' and others' if len(others) > 2 else ''}: {rule}"
            else:
                out[r["id"]] = f"Live TV is using {name}'s connections ({rule}): the recording waits until one is free"
            continue
        if pick:
            placed.append((a, b, pick[1], pick[0], r["title"]))
    return out


# ------------------------------------------------------------------ recorder
def _start(rec):
    ch = guide.channel(rec["number"])
    streams = guide.stream_rows(ch["streams"]) if ch else []
    if not sports_dvr.attach(rec, streams):
        log.info("Skipping sports recording %s: game or rule no longer active", rec["id"])
        return
    if not streams:
        db.run("UPDATE recordings SET status='failed', error='No stream mapped' WHERE id=?", (rec["id"],))
        return
    free = _free_bytes()
    if free is not None and free < MIN_FREE_START:
        db.run("UPDATE recordings SET status='failed', error=? WHERE id=?",
               (f"Not enough disk space ({free / 1e9:.1f} GB free)", rec["id"]))
        log.warning("Recording %s not started: only %.1f GB free", rec["title"], free / 1e9)
        return
    base = _base(rec)
    base.parent.mkdir(parents=True, exist_ok=True)
    with db.conn() as con:
        claimed = con.execute("""UPDATE recordings SET status='recording', file=?
                                 WHERE id=? AND status='scheduled' AND number=? AND start=? AND stop=?""",
                              (str(base) + ".mp4", rec["id"], rec["number"], rec["start"], rec["stop"]))
        if not claimed.rowcount:
            return
    _busy.add(rec["id"])
    threading.Thread(target=_record_then_free, args=(rec, streams, base), daemon=True).start()


def _base(rec):
    """Where a recording's files go, without the extension: <title>/<title - episode - subtitle (date time)>."""
    when = datetime.fromtimestamp(rec["start"]).strftime("%Y-%m-%d %H%M")
    parts = [_safe(rec["title"])]
    if rec["episode"]:
        parts.append(_safe(rec["episode"]))
    if rec["subtitle"]:
        parts.append(_safe(rec["subtitle"]))
    return rec_dir() / _safe(rec["title"]) / (" - ".join(parts) + f" ({when})")


def _record_then_free(rec, streams, base):
    try:
        if rec["file"]:                                         # a resumed recording
            try:
                go_on = _continue_from(rec, Path(rec["file"]), base)
            except Exception as e:  # noqa: BLE001  ffmpeg missing, or the MP4 is open (Windows)
                log.warning("Recording %s: couldn't resume (%s)", rec["title"], e)
                go_on = False
                row = db.one("SELECT status FROM recordings WHERE id=?", (rec["id"],))
                if row and row["status"] == "recording":       # don't leave it "recording" with nothing capturing
                    old = Path(rec["file"])
                    db.run("UPDATE recordings SET status='cancelled', file=?, error=? WHERE id=?",
                           (str(old) if old.exists() else "", f"Couldn't resume: {e}"[:300], rec["id"]))
            if not go_on:
                return
        _record(rec, streams, base)
    finally:
        _busy.discard(rec["id"])


GOOD_RUN = 60   # seconds of recording after which a dropout no longer counts against the retries


def _record(rec, streams, base: Path):
    from .connections import Full, dvr_takes_over
    padding = int(config.get("dvr_pad_after", 180))
    stop_at = rec["stop"] + padding
    sports_game = bool(rec.get("sports_link"))
    retry_margin = 0 if sports_game else 5
    ts = _ext(base, ".ts")
    err = ""
    attempt = tries = waiting = 0
    take = logged = False
    while attempt < len(streams) * 3:  # cycle through alternates on failure
        if sports_game:
            stop_at = sports_dvr.deadline(rec, int(time.time()), padding)
        s = streams[tries % len(streams)]
        tries += 1
        if stop_at - int(time.time()) <= retry_margin:
            break
        try:
            sub = tuner.join(s["url"], s.get("video_mode") or "copy", "aac", 0, any_mode=True, name=f"dvr:{rec['id']}",
                             source_id=s.get("source_id"), take=take)
        except OSError as e:            # ffmpeg missing
            err = str(e)
            break
        except Full as e:               # other recordings (or live TV) hold the connections
            if not take:
                waiting += 1
                if waiting % len(streams):
                    continue            # try the next feed: it may be on a playlist with room
                if dvr_takes_over():    # every feed is full: now stop live TV on the next one tried
                    take = True
                    continue
            take = False                # nothing could be stopped (only recordings on it): wait
            if not logged:
                logged = True
                log.warning("Recording %s waiting for a connection: %s", rec["title"], e)
                db.run("UPDATE recordings SET error=? WHERE id=?", (f"No connection free: {e}", rec["id"]))
            if not _wait_while_recording(rec["id"], 15):
                break                   # cancelled or deleted while waiting
            continue
        if logged:
            log.info("Recording %s got a connection", rec["title"])
            db.run("UPDATE recordings SET error='' WHERE id=?", (rec["id"],))
        waiting, take, logged = 0, False, False
        attempt += 1
        _active[rec["id"]] = sub
        began = time.monotonic()
        try:
            if sports_game:
                while rec["id"] in _active:
                    now = int(time.time())
                    if stop_at <= now or not _capture(sub, ts, stop_at):
                        break
                    stop_at = sports_dvr.deadline(rec, int(time.time()), padding)
            else:
                _capture(sub, ts, stop_at)
        finally:
            sub.close()
        ran = time.monotonic() - began
        err = sub.tuner.error()[-300:]
        if _active.pop(rec["id"], None) is None:
            break  # cancelled
        if sports_game:
            stop_at = sports_dvr.deadline(rec, int(time.time()), padding)
        if int(time.time()) >= stop_at - retry_margin:
            break
        log.warning("Recording %s interrupted (attempt %d): %s", rec["title"], attempt, err)
        if ran >= GOOD_RUN:
            attempt = 0                 # it recorded for a while: this dropout gets a full set of retries
        time.sleep(3)
    row = db.one("SELECT status, error FROM recordings WHERE id=?", (rec["id"],))
    if not row:                     # deleted while recording
        ts.unlink(missing_ok=True)
        return
    _finish_file(rec["id"], base, cancelled=row["status"] == "cancelled", err=err, note=row["error"] or "")


def _wait_while_recording(rec_id, secs):
    """Sleep up to `secs`; False as soon as the recording is cancelled or deleted."""
    end = time.time() + secs
    while time.time() < end:
        if not db.one("SELECT 1 FROM recordings WHERE id=? AND status='recording'", (rec_id,)):
            return False
        time.sleep(1)
    return True


def _capture(sub, ts: Path, stop_at):
    """Append the tuner's stream to `ts` until stop_at, the tuner ends or the recording is stopped."""
    with open(ts, "ab") as out:
        while time.time() < stop_at:
            try:
                chunk = sub.get(timeout=1)
            except queue.Empty:
                continue
            if not chunk:
                return False
            out.write(chunk)
    return True


def _finish_file(rec_id, base: Path, cancelled=False, err="", note=""):
    """Turn a finished (or cut-short) capture into an MP4 and set the recording's final status.
    `note` is kept as the error text of a recording that still has a file (e.g. "stopped early")."""
    ts = _ext(base, ".ts")
    if ts.exists() and ts.stat().st_size > MIN_KEEP:
        mp4 = _ext(base, ".mp4")
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
                            "-fflags", "+genpts", "-i", str(ts), "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                            "-movflags", "+faststart", str(mp4)],
                           capture_output=True, creationflags=NO_WINDOW)
        if r.returncode == 0 and mp4.exists():
            ts.unlink(missing_ok=True)
            final = mp4
        else:
            final = ts
        db.run("UPDATE recordings SET status=?, file=?, error=? WHERE id=?",
               ("cancelled" if cancelled else "done", str(final), note, rec_id))
        measure(rec_id, final)
        rule = db.one("SELECT rule_id FROM recordings WHERE id=?", (rec_id,))
        if rule and rule["rule_id"]:
            prune(rule["rule_id"])  # a series keeping its newest N: this one may push the oldest out
    else:
        ts.unlink(missing_ok=True)
        if cancelled:   # stopped before anything worth keeping was recorded
            db.run("UPDATE recordings SET status='cancelled', file='', error='' WHERE id=?", (rec_id,))
        else:
            db.run("UPDATE recordings SET status='failed', file='', error=? WHERE id=?",
                   (note or err or "No data", rec_id))


def measure(rec_id, path):
    """Store how long a recording's file really plays: it's shorter than its time slot when it was stopped
    early, started late or was interrupted. Leaves it unset (0) when ffmpeg can't read the length."""
    dur = media.probe(str(path))[0]
    if dur >= 1:
        db.run("UPDATE recordings SET duration=? WHERE id=?", (int(round(dur)), rec_id))
    return dur


_measuring = threading.Lock()
_unreadable = {}    # recording id -> (file, size, mtime) ffmpeg couldn't read the length of: not tried again until it changes


def measure_missing():
    """Measure recordings made before their length was stored. One ffmpeg can't read is tried again only
    when its file changes (or after a restart), not every hour. Runs on its own thread so a long backlog
    never holds up a recording that's due to start."""
    if not _measuring.acquire(blocking=False):
        return
    try:
        for r in db.rows("SELECT id, file FROM recordings WHERE status IN ('done','cancelled') AND file!='' "
                         "AND COALESCE(duration,0)=0"):
            try:
                st = Path(r["file"]).stat()
            except OSError:
                continue
            sig = (r["file"], st.st_size, st.st_mtime)
            if _unreadable.get(r["id"]) == sig:
                continue
            if measure(r["id"], r["file"]) >= 1:
                _unreadable.pop(r["id"], None)
            else:
                _unreadable[r["id"]] = sig
    except Exception:  # noqa: BLE001
        log.exception("DVR: measuring recordings")
    finally:
        _measuring.release()


def _free_bytes():
    try:
        return shutil.disk_usage(rec_dir()).free
    except OSError:
        return None


def progress(rec_id, position, duration):
    """Where playback of a recording got to. Near the end counts as watched (and starts over next time)."""
    position, duration = max(0, int(position)), max(0, int(duration))
    if not duration:                # a player that didn't say: keep the length the DVR measured
        row = db.one("SELECT duration FROM recordings WHERE id=?", (rec_id,))
        duration = int(row["duration"] or 0) if row else 0
    done = bool(duration) and position >= duration - 60
    db.run("UPDATE recordings SET position=?, duration=?, watched=?, watched_at=? WHERE id=?",
           (0 if done else position, duration, int(done), int(time.time()), rec_id))


# ------------------------------------------------------------------ what's recorded for a program
def for_program(number, start, stop=None, title=""):
    """The recording of the show on channel `number` at `start` (one that overlaps it, when `stop` is
    given: a manual recording needn't start with the show), with how it's going, and the series rule
    that covers the show. {"recording": {...} or None, "rule": {...} or None}."""
    stop = int(stop) if stop else int(start) + 1
    rec = db.one("""SELECT * FROM recordings WHERE number=? AND start < ? AND stop > ?
                    AND (status IN ('scheduled','recording') OR (status IN ('done','cancelled') AND file != ''))
                    ORDER BY CASE status WHEN 'recording' THEN 0 WHEN 'scheduled' THEN 1 ELSE 2 END, start = ? DESC, start
                    LIMIT 1""", (number, stop, int(start), int(start)))
    rule = None
    if rec and rec["rule_id"]:
        rule = db.one("SELECT * FROM rules WHERE id=?", (rec["rule_id"],))
    if not rule and (title or (rec and rec["title"])):
        rule = db.one("""SELECT * FROM rules WHERE lower(title)=lower(?) AND (number=? OR number IS NULL)
                         ORDER BY number IS NULL LIMIT 1""", (title or rec["title"], number))
    if rec:
        rec = {**rec, **_details(rec)}
    return {"recording": rec, "rule": rule}


def file_size(rec):
    """Bytes on disk for a recording (so far, while it's capturing); 0 when it has no file."""
    f = rec["file"] or ""
    if not f:
        return 0
    path = Path(f)
    if rec["status"] == "recording" or not path.exists():
        path = _ext(Path(f.removesuffix(".mp4")), ".ts")     # still capturing, or the MP4 isn't made yet
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _details(rec):
    """How a recording is going: when it really starts and stops (with the padding), bytes so far,
    the playlist it's recording from, and why it won't get a connection when it's upcoming."""
    before, after = int(config.get("dvr_pad_before", 60)), int(config.get("dvr_pad_after", 180))
    out = {"rec_start": rec["start"] - before, "rec_stop": rec["stop"] + after, "size": file_size(rec), "playlist": "", "conflict": ""}
    sub = _active.get(rec["id"])
    sid = getattr(getattr(sub, "tuner", None), "source_id", None)
    if sid:
        src = db.one("SELECT name FROM sources WHERE id=?", (sid,))
        out["playlist"] = src["name"] if src else ""
    if rec["status"] == "scheduled":
        out["conflict"] = conflicts().get(rec["id"], "")
    return out


# ------------------------------------------------------------------ retention
PRUNE_EVERY = 3600                  # tick(): how often series rules' retention is applied
PLAYING_GRACE = 3600                # a recording played this recently isn't deleted (it may be on screen)
_pruned = 0


def set_retention(rule_id, keep_last=None, watched_days=None):
    """A series rule's retention: keep only the newest `keep_last` recordings, delete watched ones
    `watched_days` after they were watched (0 = no limit). Applied straight away."""
    if keep_last is not None:
        db.run("UPDATE rules SET keep_last=? WHERE id=?", (max(0, int(keep_last)), rule_id))
    if watched_days is not None:
        db.run("UPDATE rules SET watched_days=? WHERE id=?", (max(0, int(watched_days)), rule_id))
    return prune(rule_id)


def _delete_recording(rec, why):
    """Delete a finished recording's file and row. False when the file can't be removed yet (e.g. open on Windows)."""
    if rec["file"]:
        f = Path(rec["file"])
        try:
            f.unlink(missing_ok=True)
        except OSError as e:
            log.warning("DVR: couldn't delete %s (%s): %s", f.name, why, e)
            return False
        try:                        # the show's folder, once its last recording is gone
            if f.parent != rec_dir() and f.parent.parent == rec_dir() and not any(f.parent.iterdir()):
                f.parent.rmdir()
        except OSError:
            pass
    db.run("DELETE FROM recordings WHERE id=?", (rec["id"],))
    log.info("DVR: deleted %s%s (%s)", rec["title"], f" - {rec['subtitle']}" if rec["subtitle"] else "", why)
    return True


def prune(rule_id=None):
    """Apply series rules' retention (one rule, or all). Only finished recordings with a file count;
    one played in the last PLAYING_GRACE seconds is left for now. Returns how many were deleted."""
    now = int(time.time())
    q = "SELECT * FROM rules WHERE (keep_last > 0 OR watched_days > 0)" + (" AND id=?" if rule_id is not None else "")
    gone = 0
    for r in db.rows(q, (rule_id,) if rule_id is not None else ()):
        for rec, why in _doomed(r, now):
            gone += _delete_recording(rec, why)
    return gone


def _doomed(rule, now):
    """[(recording, why)] that `rule`'s retention deletes now."""
    recs = db.rows("""SELECT * FROM recordings WHERE rule_id=? AND status IN ('done','cancelled') AND file != ''
                      ORDER BY start DESC, id DESC""", (rule["id"],))
    doomed = {}
    if rule["keep_last"]:
        for rec in recs[rule["keep_last"]:]:
            doomed[rec["id"]] = (rec, f"keeping the newest {rule['keep_last']}")
    if rule["watched_days"]:
        cut = now - rule["watched_days"] * 86400
        for rec in recs:
            if rec["watched"] and rec["watched_at"] and rec["watched_at"] < cut:
                doomed.setdefault(rec["id"], (rec, f"watched over {rule['watched_days']} days ago"))
    return [(rec, why) for rec, why in doomed.values()
            if not (rec["watched_at"] and now - rec["watched_at"] < PLAYING_GRACE)]


def retention_preview(rule_id, keep_last=None, watched_days=None):
    """How many recordings set_retention(rule_id, keep_last, watched_days) would delete straight away
    (None: no such rule). Nothing is changed: Setup and the TV ask before deleting."""
    rule = db.one("SELECT * FROM rules WHERE id=?", (rule_id,))
    if not rule:
        return None
    if keep_last is not None:
        rule["keep_last"] = max(0, int(keep_last))
    if watched_days is not None:
        rule["watched_days"] = max(0, int(watched_days))
    return len(_doomed(rule, int(time.time())))


def _halt(sub):
    if sub:
        sub.close()


def cancel(rec_id, delete_file=False):
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rec_id,))
    if not rec:
        return
    if rec["status"] == "recording":
        db.run("UPDATE recordings SET status='cancelled' WHERE id=?", (rec_id,))
        _halt(_active.pop(rec_id, None))
    elif rec["status"] == "scheduled":
        db.run("DELETE FROM recordings WHERE id=?", (rec_id,))
    elif delete_file:
        if rec["file"]:
            Path(rec["file"]).unlink(missing_ok=True)
        db.run("DELETE FROM recordings WHERE id=?", (rec_id,))


_ticking = threading.RLock()   # tick() runs from the jobs loop, Record requests and resume threads


def tick():
    with _ticking:          # one at a time, so two can't both start the same scheduled recording
        _tick()


def _tick():
    global _pruned
    if time.time() - _pruned > PRUNE_EVERY:
        _pruned = time.time()
        try:
            prune()
        except Exception:  # noqa: BLE001
            log.exception("DVR retention")
        threading.Thread(target=measure_missing, name="dvr-measure", daemon=True).start()
    if _active:
        free = _free_bytes()
        if free is not None and free < MIN_FREE_RUNNING:
            for rid in list(_active):
                log.warning("Disk almost full (%.1f GB free): stopping recording %s", free / 1e9, rid)
                db.run("UPDATE recordings SET error='Stopped early: disk almost full' WHERE id=?", (rid,))
                _halt(_active.pop(rid, None))
    now = int(time.time())
    pad = int(config.get("dvr_pad_before", 60))
    for rec in db.rows("SELECT * FROM recordings WHERE status='scheduled' AND start-?<=? ORDER BY start", (pad, now)):
        if not enabled():           # recordings turned off: nothing starts; one that's over is marked skipped
            if rec["stop"] <= now:
                db.run("UPDATE recordings SET status='failed', error='Skipped: recordings were turned off' WHERE id=?", (rec["id"],))
            continue
        if rec["stop"] <= now:
            db.run("UPDATE recordings SET status='failed', error='Missed (app was not running)' WHERE id=?", (rec["id"],))
        else:
            log.info("Recording: %s on %s", rec["title"], rec["number"])
            _start(rec)


def recover():
    """Recordings left 'recording' from a previous run can't be resumed, but what was captured
    before TunerBox stopped is kept (in the background: making the MP4 can take a while)."""
    left = db.rows("SELECT id, file FROM recordings WHERE status='recording'")
    if not left:
        return

    def salvage():
        for r in left:
            if r["file"]:
                _finish_file(r["id"], Path(r["file"].removesuffix(".mp4")), note="Partial: TunerBox stopped while recording")
            else:
                db.run("UPDATE recordings SET status='failed', error='Interrupted (app restarted)' WHERE id=?", (r["id"],))
    threading.Thread(target=salvage, daemon=True).start()
