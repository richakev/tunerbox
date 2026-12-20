"""Wrestling and fight cards from TheSportsDB (thesportsdb.com), for the Sports & Events screen.

The guide's listings stay what Sports & Events shows, and ESPN (scoreboard.py) stays the source of
the games it knows. This only adds what neither has: the card, venue and results of a promotion's
show, matched to a wrestling or fight listing by promotion and date, or to an event feed by name.
A show nothing carries isn't listed, and nothing is ever listed twice (see sports._games).

TheSportsDB's free key (its public "123") gives each promotion's next show and last show, and
blocks quick bursts of lookups. So the shows are read one promotion at a time, a few seconds apart,
in the background every few hours, and kept here between reads. A lookup that fails keeps what was
read before; with nothing read, Sports & Events looks the way it does without this.
"""
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

import httpx

from . import config, db

log = logging.getLogger("tunerbox.fightdb")

API = "https://www.thesportsdb.com/api/v1/json/{key}/{call}"
FREE_KEY = "123"            # TheSportsDB's public key: one next and one last show per promotion
GAP = 6.0                   # seconds between lookups: the free key blocks a burst of 10 or so
EVERY = 6 * 3600            # read every promotion again this often (each show's card changes until it's on)
AFTER_SHOW = 4 * 3600       # and this long after a show it knows started, so the next one comes up
RETRY = 30 * 60             # after a read that got nothing (TheSportsDB down, or blocking us)
KEEP_BEFORE, KEEP_AHEAD = 3 * 86400, 21 * 86400
SHOW_LONG = 3 * 3600        # how long a show runs, for a feed's row on Sports & Events
DAY_SLACK = 1               # a listing's date may be a day off the venue's (time zones)

# key: (name in Setup, TheSportsDB league id, sport, the promotion's names in a title or feed name,
# its shows' names: they pick the right show when a promotion has more than one that day or week).
# Short names are only for promotions whose short name isn't a common word.
PROMOTIONS = {
    "wwe": ("WWE", 4444, "Wrestling", r"\bwwe\b|world wrestling entertainment",
            r"\b(raw|smackdown|nxt|main event|saturday night'?s main event|survivor series|royal rumble|"
            r"wrestlemania|summerslam|elimination chamber|backlash|money in the bank|night of champions|"
            r"bad blood|crown jewel|clash|evolution|worlds collide|stand & deliver|halloween havoc|"
            r"heatwave|deadline|vengeance day|roadblock|battleground|no mercy|great american bash|new year'?s evil)\b"),
    "aew": ("AEW", 4563, "Wrestling", r"\baew\b|all elite wrestling",
            r"\b(dynamite|collision|rampage|dark|revolution|double or nothing|forbidden door|all in|all out|"
            r"full gear|worlds end|grand slam|dynasty|wrestledream|fight for the fallen|winter is coming)\b"),
    "njpw": ("NJPW", 4449, "Wrestling", r"\bnjpw\b|new japan pro.?wrestling",
             r"\b(wrestle kingdom|dominion|g1|world tag league|best of the super juniors|new japan cup|"
             r"strong|wrestle dynasty|king of pro.?wrestling|power struggle|destruction)\b"),
    "cmll": ("CMLL", 4595, "Wrestling", r"\bcmll\b|consejo mundial de lucha libre", ""),
    "aaa": ("Lucha Libre AAA", 4593, "Wrestling", r"lucha libre aaa|aaa lucha libre|aaa worldwide|\baaa triplemania|triplemania",
            r"\b(triplemania|verano de escandalo|guerra de titanes|heroes inmortales)\b"),
    "gcw": ("GCW", 4611, "Wrestling", r"\bgcw\b|game changer wrestling", ""),
    "mlw": ("MLW", 4991, "Wrestling", r"\bmlw\b|major league wrestling", r"\b(fusion|underground)\b"),
    "aiw": ("AIW", 4987, "Wrestling", r"\baiw\b|absolute intense wrestling", ""),
    "czw": ("CZW", 4989, "Wrestling", r"\bczw\b|combat zone wrestling", r"\b(cage of death|tournament of death)\b"),
    "icw": ("ICW", 5291, "Wrestling", r"insane championship wrestling|\bicw fight club", r"\b(fear & loathing|fight club)\b"),
    "hoh": ("House of Hardcore", 5059, "Wrestling", r"house of hardcore", ""),
    "ufc": ("UFC", 4443, "MMA", r"\bufc\b|ultimate fighting championship", r"\b(fight night)\b"),
    "one": ("ONE Championship", 4495, "MMA", r"\bone (championship|friday fights|fight night|samurai|fc)\b",
            r"\b(friday fights|fight night|samurai)\b"),
    "cagewarriors": ("Cage Warriors", 4492, "MMA", r"cage warriors", ""),
    "invicta": ("Invicta FC", 4493, "MMA", r"invicta( fc| fighting)?\b", ""),
    "bkfc": ("Bare Knuckle FC", 4567, "MMA", r"\bbkfc\b|bare knuckle fighting championship", r"\b(fight night|knucklemania)\b"),
    "glory": ("Glory Kickboxing", 4798, "MMA", r"\bglory (\d{1,3}|kickboxing|rivals|collision)\b", ""),
    "k1": ("K-1", 4605, "MMA", r"\bk-1\b", ""),
}
_PROMO = {k: re.compile(v[3], re.I) for k, v in PROMOTIONS.items()}
_SHOWS = {k: re.compile(v[4], re.I) for k, v in PROMOTIONS.items() if v[4]}
_WORD = re.compile(r"[a-z0-9]+")
_FILLER = {"the", "of", "and", "vs", "v", "at", "live", "night", "fight", "fights", "event", "ppv", "hd", "uhd",
           "4k", "sd", "us", "uk", "ca", "match", "card", "main", "prelims", "pm", "am", "et", "pt", "ct", "gmt"}


def promotion_list():
    """For Setup › Sports: every promotion, and whether ESPN already covers it (UFC, when followed there)."""
    from . import scoreboard
    espn = set(scoreboard.selected())
    return [{"key": k, "name": v[0], "sport": v[2], "espn": k in espn} for k, v in PROMOTIONS.items()]


def selected():
    """The promotions to read: the ones picked in Setup, less any ESPN already follows (UFC)."""
    from . import scoreboard
    want = config.get("fight_promotions", list(PROMOTIONS))
    espn = set(scoreboard.selected())
    return [k for k in PROMOTIONS if k in want and k not in espn]


# ------------------------------------------------------------------ reading TheSportsDB
def _ts(e):
    """(UTC start, whether the time is real). TheSportsDB gives midnight UTC with no local time when it
    only knows the date (WWE's Raw, at 7 PM Eastern by that): only the date counts then."""
    try:
        t = datetime.fromisoformat((e.get("strTimestamp") or "").replace("Z", "")).replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            t = datetime.fromisoformat(f"{e.get('dateEvent')}T{e.get('strTime') or '00:00:00'}").replace(tzinfo=timezone.utc)
        except ValueError:
            return 0, False
    placeholder = (e.get("strTime") or "00:00:00").startswith("00:00") and not e.get("strTimeLocal")
    return int(t.timestamp()), not placeholder


def _matches(text):
    """A card or results text ("Singles Match\\nBig Cass vs. Chad Gable\\n\\nTag Team Match\\n...") as
    [{"type", "who"}]: blank lines between matches, the match's kind on its first line."""
    out = []
    for block in re.split(r"(?:\r?\n){2,}", (text or "").strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            out.append({"type": "", "who": lines[0]})
        else:
            out.append({"type": lines[0], "who": " · ".join(lines[1:])})
    return out[:30]


def parse(key, e):
    """One TheSportsDB event as the dict kept here, or None."""
    eid, name = str(e.get("idEvent") or ""), (e.get("strEvent") or "").strip()
    day = e.get("dateEventLocal") or e.get("dateEvent") or ""
    start, timed = _ts(e)
    if not eid or not name or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not start:
        return None
    if (e.get("strPostponed") or "").lower() == "yes":
        return None
    card, results = _matches(e.get("strDescriptionEN")), _matches(e.get("strResult"))
    if card == results:                 # before the show, both hold the card
        results = []
    place = ", ".join(x for x in (e.get("strCity"), e.get("strCountry")) if x)
    return {"id": f"tsdb:{eid}", "promo": key, "name": name, "day": day, "start": start, "timed": timed,
            "venue": (e.get("strVenue") or "").strip(), "place": place,
            "poster": e.get("strPoster") or e.get("strThumb") or "", "card": card, "results": results}


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _get(client, call):
    key = FREE_KEY
    r = client.get(API.format(key=key, call=call))
    r.raise_for_status()
    d = r.json() or {}
    return next(iter(d.values()), None) or [] if isinstance(d, dict) else []


def refresh(keys=None, now=None, gap=GAP, sleep=time.sleep):
    """Read each promotion's next and last show, then the fighting shows of the next three days (UTC): the
    free key only gives a promotion's very next show, so WWE's NXT turns up there while Raw is the next.
    Returns how many lookups worked."""
    now = int(now or time.time())
    keys = selected() if keys is None else keys
    by_lid = {PROMOTIONS[k][1]: k for k in keys}
    calls = [(k, c) for k in keys for c in (f"eventsnextleague.php?id={PROMOTIONS[k][1]}",
                                            f"eventspastleague.php?id={PROMOTIONS[k][1]}")]
    if keys:
        calls += [("", f"eventsday.php?d={time.strftime('%Y-%m-%d', time.gmtime(now + d * 86400))}&s=Fighting")
                  for d in (0, 1, 2)]
    good = 0
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": config.get("user_agent")}) as client:
        for i, (key, call) in enumerate(calls):
            if i:
                sleep(gap)
            what = PROMOTIONS[key][0] if key else "shows of the day"
            try:
                # a day's shows are every promotion's: only the picked ones are kept
                evs = [ev for ev in (parse(key or by_lid[_int(e.get("idLeague"))], e) for e in _get(client, call)
                                     if key or _int(e.get("idLeague")) in by_lid) if ev]
            except (httpx.HTTPError, ValueError) as e:
                log.warning("TheSportsDB %s: %s", what, e)
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
                    sleep(gap * 10)             # blocked: wait it out before the next lookup
                continue
            try:
                with db.conn() as c:
                    c.executemany("INSERT OR REPLACE INTO fight_events(id, promo, day, start, data) VALUES (?, ?, ?, ?, ?)",
                                  [(ev["id"], ev["promo"], ev["day"], ev["start"], json.dumps(ev)) for ev in evs])
            except Exception as e:  # noqa: BLE001
                if not db.is_locked(e):
                    raise
                log.warning("TheSportsDB %s: database busy, kept what it had", what)
                continue
            good += 1
    try:
        db.run("DELETE FROM fight_events WHERE start < ? OR start > ?", (now - KEEP_BEFORE, now + KEEP_AHEAD))
    except Exception as e:  # noqa: BLE001
        if not db.is_locked(e):
            raise
    if good:
        db.set_meta("fight_read", now)
        db.set_meta("fight_sig", ",".join(keys))
    log.info("TheSportsDB: read %d of %d lookups for %d promotions", good, len(calls), len(keys))
    _cache["t"] = 0
    return good


def events(start, stop, keys=None):
    """Kept shows of the picked promotions starting in [start, stop), earliest first."""
    keys = selected() if keys is None else keys
    if not keys:
        return []
    q = ",".join("?" * len(keys))
    return [json.loads(r["data"]) for r in db.rows(
        f"SELECT data FROM fight_events WHERE promo IN ({q}) AND start >= ? AND start < ? ORDER BY start, id",
        (*keys, start, stop))]


def due(now):
    keys = selected()
    if not keys:
        return False
    last = int(db.get_meta("fight_read", 0) or 0)
    if db.get_meta("fight_sig", "") != ",".join(keys) or now - last > EVERY:
        return True
    # a show started since the last read: its results, and the promotion's next show, come up
    return any(last < e["start"] + AFTER_SHOW <= now for e in events(last - AFTER_SHOW - 86400, now, keys))


_run = {"running": False, "tried": 0}
_lock = threading.Lock()


def tick(now=None, force=False):
    """Called from the housekeeping loop: read in the background when it's time."""
    now = int(now or time.time())
    with _lock:
        if _run["running"] or (not force and now - _run["tried"] < RETRY) or not (force or due(now)):
            return False
        _run.update(running=True, tried=now)

    def work():
        try:
            refresh()
        except Exception:  # noqa: BLE001
            log.exception("TheSportsDB refresh")
        finally:
            _run["running"] = False
    threading.Thread(target=work, daemon=True, name="fightdb").start()
    return True


# ------------------------------------------------------------------ matching
_cache = {"t": 0, "evs": []}


def _near(now):
    """Shows from two days back to a week ahead, re-read from the database once a minute."""
    if now - _cache["t"] > 60:
        _cache.update(t=now, evs=events(now - 2 * 86400, now + 8 * 86400))
    return _cache["evs"]


def promotion_of(text):
    """The promotion a title or feed name names, or ''."""
    for k, rx in _PROMO.items():
        if rx.search(text or ""):
            return k
    return ""


def _local_day(t):
    return date.fromtimestamp(t)


def _words(s):
    return set(_WORD.findall((s or "").lower())) - _FILLER


# dates and times in a feed's name ("start:2026-11-21 08:25:00", "(11.27 1:00 PM ET)", "8:30am"): not show numbers
_WHEN = re.compile(r"\b(?:start|stop)\s*:\s*\S+(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?|\b20\d\d-\d\d-\d\d\b|"
                   r"\b\d{1,2}[.:]\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?|\b\d{1,2}\s*[ap]\.?m\b", re.I)
_ISO_DAY = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_MD_DAY = re.compile(r"\((\d{1,2})\.(\d{1,2})\b")
_FEED_PREFIX = re.compile(r"^\s*(?:(?:live\s+)?event|ppv\s+event)\s*\d*\s*[-:]\s*", re.I)
_FEED_DATE = re.compile(
    r"\b(?:(?P<year>20\d{2})[-/.](?P<month>\d{1,2})[-/.](?P<day>\d{1,2})|"
    r"(?P<month_alt>\d{1,2})[-/.](?P<day_alt>\d{1,2})(?:[-/.](?P<year_alt>20\d{2}))?)\b")
_FEED_TIME = re.compile(r"\b(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap])\.?m\.?\b", re.I)
_FEED_24H = re.compile(r"(?<![\d:])(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::[0-5]\d)?(?![\d:])")
_FEED_ZONE = re.compile(r"\b(ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT|UTC|GMT)\b", re.I)
_FEED_ZONE_OFFSETS = {
    "ET": -5, "EST": -5, "EDT": -4, "CT": -6, "CST": -6, "CDT": -5,
    "MT": -7, "MST": -7, "MDT": -6, "PT": -8, "PST": -8, "PDT": -7,
    "UTC": 0, "GMT": 0,
}
_FEED_SEASONAL_ZONES = {"ET", "CT", "MT", "PT"}


def _days_in(text, near):
    """The dates a feed's name gives ("start:2026-11-21", "(11.27 1:00 PM ET)"), as dates."""
    out = set()
    for y, m, d in _ISO_DAY.findall(text):
        try:
            out.add(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    for m, d in _MD_DAY.findall(text):
        try:
            out.add(date(near.year, int(m), int(d)))
        except ValueError:
            pass
    return out


def _us_dst(day, hour):
    march = date(day.year, 3, 1)
    nov = date(day.year, 11, 1)
    start = 1 + (6 - march.weekday()) % 7 + 7
    end = 1 + (6 - nov.weekday()) % 7
    start_day, end_day = date(day.year, 3, start), date(day.year, 11, end)
    return (start_day < day < end_day or (day == start_day and hour >= 2)
            or (day == end_day and hour < 2))


@lru_cache(maxsize=32768)
def _feed_schedule_parts(name):
    raw = (name or "").strip()
    title = _FEED_PREFIX.sub("", raw, count=1)
    found_time = _FEED_TIME.search(title)
    if not found_time and _FEED_DATE.search(title):
        found_time = _FEED_24H.search(title)
    if not found_time:
        return None

    hour, minute = int(found_time["hour"]), int(found_time["minute"] or 0)
    if minute > 59 or hour > 23:
        return None
    if found_time.re is _FEED_TIME:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if found_time["ampm"].lower() == "p" else 0)
    zone_match = _FEED_ZONE.search(title)
    zone_code = zone_match.group(1).upper() if zone_match else ""

    title = re.sub(r"\b(?:start|stop)\s*:\s*(?=20\d\d-)", " ", title, flags=re.I)
    title = _FEED_DATE.sub(" ", title)
    title = found_time.re.sub(" ", title)
    title = _FEED_ZONE.sub(" ", title)
    title = re.sub(r"\(\s*\)", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" .:-()[]")
    if not title:
        return None

    date_match = _FEED_DATE.search(raw)
    if date_match:
        if date_match["year"]:
            date_parts = (int(date_match["year"]), int(date_match["month"]), int(date_match["day"]))
        else:
            date_parts = (int(date_match["year_alt"]) if date_match["year_alt"] else None,
                          int(date_match["month_alt"]), int(date_match["day_alt"]))
    else:
        date_parts = None
    return title, hour, minute, zone_code, date_parts


def feed_schedule(name, now=None):
    """A dated event-feed name ("PPV EVENT 01: WWE Raw (11.30 8:00 PM ET)").
    The start is only set when both a date and time are present; a time-only alternate feed can
    still be matched to the dated one by title and time."""
    parts = _feed_schedule_parts(name)
    if parts is None:
        return None
    title, hour, minute, zone_code, date_parts = parts
    now = int(now or time.time())
    start = None
    if date_parts:
        explicit_year, month, day = date_parts
        year = explicit_year or datetime.fromtimestamp(now).year
        try:
            dates = [date(year, month, day)]
            if explicit_year is None:
                dates = [date(y, month, day) for y in (year - 1, year, year + 1)]
            def stamp(day_value):
                local = datetime(day_value.year, day_value.month, day_value.day, hour, minute)
                if zone_code:
                    offset = _FEED_ZONE_OFFSETS[zone_code]
                    if zone_code in _FEED_SEASONAL_ZONES and _us_dst(day_value, hour):
                        offset += 1
                    local = local.replace(tzinfo=timezone(timedelta(hours=offset)))
                else:
                    local = local.astimezone()
                return int(local.timestamp())
            starts = [stamp(d) for d in dates]
            eligible = [t for t in starts if t >= now - 3 * 3600]
            start = min(eligible, key=lambda t: abs(t - now)) if eligible else min(starts)
        except ValueError:
            return None
    return {"title": title, "start": start, "hour": hour, "minute": minute}


def _show_hit(key, title, ev):
    """How well a title names this show: 2 = the same show name (Raw, Dynamite) or number, 1 = nothing
    against it, 0 = not this show: another of the promotion's (NXT for a Raw listing), another number
    (Cage Warriors 213 for 214) or other fighters ("Fight Night: Prochazka vs Stirling")."""
    rx = _SHOWS.get(key)
    plain = _WHEN.sub(" ", title)
    nums, tnums = set(re.findall(r"\b\d{2,4}\b", ev["name"])), set(re.findall(r"\b\d{2,4}\b", plain))
    if nums and tnums:
        return 2 if nums & tnums else 0
    # what's left once the promotion and show names are taken out: fighters, places, a show's own name
    rest = lambda s: _words(rx.sub(" ", _PROMO[key].sub(" ", s)) if rx else _PROMO[key].sub(" ", s)) - _words(PROMOTIONS[key][0])  # noqa: E731
    a_rest, b_rest = {w for w in rest(plain) if not w.isdigit()}, {w for w in rest(ev["name"]) if not w.isdigit()}
    if rx:
        a, b = {m.lower() for m in rx.findall(plain)}, {m.lower() for m in rx.findall(ev["name"])}
        if a and b:
            if not a & b:
                return 0
            # the same kind of show ("Fight Night") with other names: another one
            return 0 if a_rest and b_rest and not a_rest & b_rest else 2
    return 2 if len(a_rest & b_rest) >= 2 else 1


def for_listing(p, now=None):
    """The show a guide listing (title, subtitle, start) is, or None: the same promotion, on the same date
    (a day either way when the show's name says so), and not another of its shows."""
    now = int(now or time.time())
    text = f"{p.get('title') or ''} {p.get('subtitle') or ''}"
    key = promotion_of(text)
    if not key or key not in selected():
        return None
    day = _local_day(p["start"])
    best, score = None, 0
    for ev in _near(now):
        if ev["promo"] != key:
            continue
        hit = _show_hit(key, text, ev)
        if not hit:
            continue
        # a title that's just the promotion ("UFC", "PFL MMA"): a 24/7 channel's fights all day long,
        # unless it's live or on when the show is
        if hit < 2 and not (p.get("is_live") or (ev["timed"] and abs(ev["start"] - p["start"]) <= 90 * 60)):
            continue
        off = abs((date.fromisoformat(ev["day"]) - day).days)
        if ev["timed"] and abs(ev["start"] - p["start"]) > 6 * 3600:
            continue
        if off > DAY_SLACK or (off and hit < 2):
            continue
        s = hit * 2 - off
        if s > score:
            best, score = ev, s
    return best


def for_feed(name, now=None):
    """The show an event feed's name is, or None: its promotion and the show's number or name
    ("PPV EVENT 06: Cage Warriors 214 Unplugged" is Cage Warriors 214)."""
    now = int(now or time.time())
    key = promotion_of(name)
    if not key or key not in selected():
        return None
    days = _days_in(name, _local_day(now))
    for ev in _near(now):
        if ev["promo"] != key or _over(ev, now) or _show_hit(key, name, ev) != 2:
            continue
        # a feed that gives its date is for that day's show only (a day either way: time zones)
        if days and not any(abs((date.fromisoformat(ev["day"]) - d).days) <= DAY_SLACK for d in days):
            continue
        return ev
    return None


def _over(ev, now):
    """Whether a show has ended. One with only a date is over once that day is."""
    if ev["timed"]:
        return ev["start"] + SHOW_LONG < now
    return date.fromisoformat(ev["day"]) < _local_day(now)


def public(ev):
    """A show as the TV gets it: no results before it's over (they'd spoil a recording)."""
    over = _over(ev, time.time())
    return {"id": ev["id"], "promotion": PROMOTIONS[ev["promo"]][0], "sport": PROMOTIONS[ev["promo"]][2],
            "name": ev["name"], "day": ev["day"], "start": ev["start"] if ev["timed"] else None,
            "venue": ev["venue"], "place": ev["place"], "poster": ev["poster"], "card": ev["card"],
            "results": ev["results"] if over and not config.get("sports_spoiler_free") else [], "source": "TheSportsDB"}


def main_match(ev):
    """The card's main event (TheSportsDB lists it first), for a row's second line: 'Big Cass vs. Chad Gable'."""
    return ev["card"][0]["who"] if ev.get("card") else ""
