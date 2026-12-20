"""SQLite storage. One short-lived connection per call keeps threads simple."""
import logging
import os
import sqlite3
import sys
import time
from contextlib import contextmanager

from . import config

log = logging.getLogger("tunerbox.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    type TEXT NOT NULL,            -- m3u | xtream | hdhomerun
    url TEXT NOT NULL,             -- m3u url/path, or xtream server
    username TEXT DEFAULT '',
    password TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    exclude_groups TEXT DEFAULT '', -- regex, matched against group-title
    hidden_groups TEXT DEFAULT '[]', -- JSON list of exact group names to leave out
    xtream_format TEXT DEFAULT 'ts',
    epg_url TEXT DEFAULT '',       -- discovered x-tvg-url / xmltv.php
    status TEXT DEFAULT '',
    updated_at INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS streams (
    key TEXT PRIMARY KEY,          -- stable id across refreshes
    source_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    tvg_id TEXT DEFAULT '',
    logo TEXT DEFAULT '',
    grp TEXT DEFAULT '',
    norm TEXT DEFAULT '',
    status TEXT DEFAULT 'unknown', -- unknown | ok | dead
    checked_at INTEGER DEFAULT 0,
    seen_at INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_streams_source ON streams(source_id);
CREATE TABLE IF NOT EXISTS lineup (
    number INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    callsign TEXT DEFAULT '',
    affiliate TEXT DEFAULT '',
    station_id TEXT DEFAULT '',
    logo TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mappings (
    number INTEGER PRIMARY KEY,
    stream_key TEXT,               -- NULL with mode 'none' = deliberately off
    alt_keys TEXT DEFAULT '[]',    -- JSON list of fallback stream keys
    mode TEXT DEFAULT 'auto',      -- auto | manual | none
    score INTEGER DEFAULT 0,
    reason TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rejected_feeds (   -- feeds removed from a lineup channel: auto match skips them
    number INTEGER NOT NULL,
    stream_key TEXT NOT NULL,
    PRIMARY KEY (number, stream_key)
);
CREATE TABLE IF NOT EXISTS feed_scores (      -- how well each auto-matched feed matched its channel (0-100)
    number INTEGER NOT NULL,
    stream_key TEXT NOT NULL,
    score INTEGER NOT NULL,
    PRIMARY KEY (number, stream_key)
);
CREATE TABLE IF NOT EXISTS feed_order (       -- the main/backup order chosen in Setup: auto match keeps it
    number INTEGER NOT NULL,
    stream_key TEXT NOT NULL,
    pos INTEGER NOT NULL,
    PRIMARY KEY (number, stream_key)
);
CREATE TABLE IF NOT EXISTS extras (
    stream_key TEXT PRIMARY KEY,
    number INTEGER UNIQUE,
    enabled INTEGER DEFAULT 1,
    active INTEGER DEFAULT 1       -- still present in the latest scan
);
CREATE TABLE IF NOT EXISTS programs (
    channel TEXT NOT NULL,         -- gn:<number> or x:<xmltv id>
    start INTEGER NOT NULL,
    stop INTEGER NOT NULL,
    title TEXT,
    subtitle TEXT,
    descr TEXT,
    episode TEXT,
    category TEXT,
    rating TEXT,
    image TEXT,
    is_new INTEGER DEFAULT 0,
    is_live INTEGER DEFAULT 0,
    PRIMARY KEY (channel, start)
);
CREATE INDEX IF NOT EXISTS ix_programs_time ON programs(channel, stop);
-- Every category an XMLTV guide gives a listing, where it gives more than one ("Series|Pro wrestling"):
-- programs.category keeps only the first. A table of its own (not a column) so an older TunerBox, which
-- inserts programs rows by position, still works on this database.
CREATE TABLE IF NOT EXISTS program_genres (
    channel TEXT NOT NULL,
    start INTEGER NOT NULL,
    stop INTEGER NOT NULL,
    genres TEXT NOT NULL,
    PRIMARY KEY (channel, start)
);
CREATE INDEX IF NOT EXISTS ix_program_genres_stop ON program_genres(stop);
-- More about a listing than programs holds: Gracenote's episode and series ids (to look up when the episode
-- first aired) and, from an XMLTV guide, its original air date. Own table for the same reason as above.
CREATE TABLE IF NOT EXISTS program_meta (
    channel TEXT NOT NULL,
    start INTEGER NOT NULL,
    stop INTEGER NOT NULL,
    tms_id TEXT DEFAULT '',        -- Gracenote program id, upper case (EP..., SH..., MV...)
    series_id TEXT DEFAULT '',
    aired TEXT DEFAULT '',         -- original air date YYYY-MM-DD ('' = not known)
    PRIMARY KEY (channel, start)
);
CREATE INDEX IF NOT EXISTS ix_program_meta_stop ON program_meta(stop);
-- Original air dates from Gracenote's show details, by episode id (they don't change, so kept across refreshes)
CREATE TABLE IF NOT EXISTS airdates (
    tms_id TEXT PRIMARY KEY,
    aired TEXT NOT NULL,
    fetched INTEGER NOT NULL
);
-- When a show's details were last asked for, so one whose episode isn't listed isn't asked again at once
CREATE TABLE IF NOT EXISTS airdate_series (
    series_id TEXT PRIMARY KEY,
    fetched INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS epg_names (
    norm TEXT NOT NULL,            -- normalized XMLTV display-name
    channel TEXT NOT NULL,
    PRIMARY KEY (norm, channel)
);
CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number INTEGER NOT NULL,
    channel_name TEXT,
    title TEXT,
    subtitle TEXT,
    descr TEXT,
    episode TEXT,
    start INTEGER NOT NULL,
    stop INTEGER NOT NULL,
    status TEXT DEFAULT 'scheduled', -- scheduled|recording|done|failed|cancelled
    file TEXT DEFAULT '',
    rule_id INTEGER,
    error TEXT DEFAULT '',
    UNIQUE (number, start)
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    number INTEGER,                -- NULL = any channel
    new_only INTEGER DEFAULT 0,
    created INTEGER DEFAULT 0,
    keep_last INTEGER DEFAULT 0,   -- keep only the newest N recordings (0 = all)
    watched_days INTEGER DEFAULT 0 -- delete watched recordings after N days (0 = never)
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number INTEGER NOT NULL,
    channel_name TEXT,
    title TEXT,
    subtitle TEXT,
    start INTEGER NOT NULL,
    stop INTEGER NOT NULL,
    created INTEGER DEFAULT 0,
    UNIQUE (number, start)
);
CREATE TABLE IF NOT EXISTS sports_recordings (
    event_id TEXT PRIMARY KEY,
    recording_id INTEGER NOT NULL UNIQUE, -- keep the link after cancellation to suppress re-scheduling
    scheduled_stop INTEGER NOT NULL,
    alternatives TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sports_events (  -- games from the scoreboard (see scoreboard.py)
    id TEXT PRIMARY KEY,           -- <league>:<ESPN event id>
    league TEXT NOT NULL,
    day TEXT NOT NULL,             -- the scoreboard day it was listed under (YYYYMMDD)
    start INTEGER NOT NULL,
    data TEXT NOT NULL             -- JSON
);
CREATE TABLE IF NOT EXISTS fight_events (  -- wrestling and fight shows from TheSportsDB (see fightdb.py)
    id TEXT PRIMARY KEY,           -- tsdb:<TheSportsDB event id>
    promo TEXT NOT NULL,           -- fightdb.PROMOTIONS key
    day TEXT NOT NULL,             -- the show's date where it's held (YYYY-MM-DD)
    start INTEGER NOT NULL,
    data TEXT NOT NULL             -- JSON
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS source_groups (   -- every group in the playlist, kept or not
    source_id INTEGER NOT NULL,
    grp TEXT NOT NULL,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (source_id, grp)
);
"""


def _connect():
    config.DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(config.DATA / "tunerbox.db", timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


# A write transaction blocks every other writer until it commits; they wait up to the 30 s timeout above
# and then fail with "database is locked". Big jobs write in batches to stay well under that; one that
# held the lock longer than this is logged with where it came from, so the next culprit is easy to find.
SLOW_WRITE = 5.0
BATCH = 5000            # rows per transaction for the big writers (On Demand catalogues, the guide)


def _caller():
    """'module.function:line' of the code that opened the connection (outside db.py and contextlib)."""
    f = sys._getframe(2)
    while f and os.path.basename(f.f_code.co_filename) in ("db.py", "contextlib.py"):
        f = f.f_back
    return f"{os.path.basename(f.f_code.co_filename)[:-3]}.{f.f_code.co_name}:{f.f_lineno}" if f else "?"


def is_locked(e):
    return isinstance(e, sqlite3.OperationalError) and "locked" in str(e)


@contextmanager
def conn():
    con = _connect()
    t = time.monotonic()
    try:
        yield con
        wrote = con.in_transaction
        con.commit()
        held = time.monotonic() - t
        if wrote and held > SLOW_WRITE:
            log.warning("Database write took %.1f s (other writers wait meanwhile): %s", held, _caller())
    finally:
        con.close()


def _add_column(c, table, column, decl):
    if column not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# Schema changes after the first release, in order. The database's PRAGMA user_version is how many have
# run. Add new ones at the end and never edit or reorder old ones. Each must be safe to run on a database
# that already has the change: databases from before this list existed are at version 0 whatever they hold.
MIGRATIONS = [
    lambda c: _add_column(c, "sources", "hidden_groups", "TEXT DEFAULT '[]'"),   # 1.2
    lambda c: _add_column(c, "sources", "video_mode", "TEXT DEFAULT ''"),        # 1.4: per-playlist video
    lambda c: _add_column(c, "sources", "vod_movies", "INTEGER DEFAULT 0"),      # 1.5: On Demand movies on
    lambda c: _add_column(c, "sources", "vod_series", "INTEGER DEFAULT 0"),      # 1.5: On Demand TV shows on
    lambda c: _add_column(c, "sources", "vod_hidden", "TEXT DEFAULT '[]'"),      # 1.5: [kind, category] left out
    lambda c: _add_column(c, "sources", "vod_tags", "TEXT DEFAULT ''"),          # 1.5: On Demand labels shown ('' = all)
    lambda c: _add_column(c, "recordings", "image", "TEXT DEFAULT ''"),          # Home: the show's picture
    lambda c: _add_column(c, "recordings", "position", "INTEGER DEFAULT 0"),     # Home: resume a recording
    lambda c: _add_column(c, "recordings", "duration", "INTEGER DEFAULT 0"),
    lambda c: _add_column(c, "recordings", "watched", "INTEGER DEFAULT 0"),
    lambda c: _add_column(c, "recordings", "watched_at", "INTEGER DEFAULT 0"),
    lambda c: _add_column(c, "sources", "max_conn", "INTEGER DEFAULT 0"),        # connections allowed (0 = automatic)
    lambda c: _add_column(c, "streams", "archive_days", "INTEGER DEFAULT 0"),    # 1.9: catch-up days (0 = none)
    lambda c: _add_column(c, "streams", "catchup", "TEXT DEFAULT ''"),           # 1.9: an M3U channel's catch-up rule
    lambda c: _add_column(c, "sources", "priority", "INTEGER DEFAULT 0"),        # playlist order (ties go to the first)
    lambda c: _add_column(c, "rules", "keep_last", "INTEGER DEFAULT 0"),         # DVR: keep the newest N (0 = all)
    lambda c: _add_column(c, "rules", "watched_days", "INTEGER DEFAULT 0"),      # DVR: delete watched after N days
    lambda c: _add_column(c, "recordings", "ad_breaks", "TEXT DEFAULT ''"),      # commercials found (adbreaks.py), JSON
    lambda c: _add_column(c, "recordings", "ads_removed", "INTEGER DEFAULT 0"),  # 1 once they've been taken out
]


def migrate(c):
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    if ver > len(MIGRATIONS):
        log.warning("Database is from a newer TunerBox (schema %s, this version knows %s)", ver, len(MIGRATIONS))
    for n, step in enumerate(MIGRATIONS[ver:], ver + 1):
        step(c)
        c.execute(f"PRAGMA user_version={n}")
        c.commit()
        log.info("Database upgraded to schema %s", n)
    # The version number alone can't be trusted: a test or development build may have used the same
    # numbers for different changes, leaving a database "up to date" without this version's columns.
    # Every step is safe to run again, so make sure all of them have been applied.
    for step in MIGRATIONS[:min(ver, len(MIGRATIONS))]:
        step(c)
    c.commit()


def init():
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")    # stored in the database file: once is enough
        c.executescript(SCHEMA)
        migrate(c)
    from . import media, vod
    media.init()
    vod.init()


def rows(sql, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def one(sql, args=()):
    with conn() as c:
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None


def run(sql, args=()):
    with conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def get_meta(k, default=None):
    r = one("SELECT v FROM meta WHERE k=?", (k,))
    return r["v"] if r else default


def set_meta(k, v):
    run("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, str(v)))
