"""Live games from ESPN's public scoreboard (no account or key needed), matched onto the guide.

The guide alone misses games: many listings have no "Sports" category, and event feeds have no
listings at all. The scoreboard says which games the leagues picked in Settings are playing; each
game is then matched to a guide listing (both team names, around the start time) or to a playlist
event feed, so it shows up under Sports > On Now / Coming Up with its score.
"""
import bisect
import json
import logging
import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import httpx

from . import config, db

log = logging.getLogger("tunerbox.scoreboard")

URL = "https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard"
TEAMS_URL = "https://site.api.espn.com/apis/site/v2/sports/{path}/teams"
# key: (name in Settings, short tag, sport, ESPN path, extra query). "groups" asks for every
# Division I game; without it the college scoreboards only list ranked teams.
LEAGUES = {
    "nfl": ("NFL", "NFL", "Football", "football/nfl", {}),
    "ncaaf": ("College Football", "NCAAF", "Football", "football/college-football", {"groups": 80}),
    "nba": ("NBA", "NBA", "Basketball", "basketball/nba", {}),
    "wnba": ("WNBA", "WNBA", "Basketball", "basketball/wnba", {}),
    "ncaab": ("Men's College Basketball", "NCAAM", "Basketball", "basketball/mens-college-basketball", {"groups": 50}),
    "ncaaw": ("Women's College Basketball", "NCAAW", "Basketball", "basketball/womens-college-basketball", {"groups": 50}),
    "mlb": ("MLB", "MLB", "Baseball", "baseball/mlb", {}),
    "nhl": ("NHL", "NHL", "Hockey", "hockey/nhl", {}),
    "mls": ("MLS", "MLS", "Soccer", "soccer/usa.1", {}),
    "epl": ("Premier League", "EPL", "Soccer", "soccer/eng.1", {}),
    "ucl": ("Champions League", "UCL", "Soccer", "soccer/uefa.champions", {}),
    "laliga": ("La Liga", "La Liga", "Soccer", "soccer/esp.1", {}),
    "ligamx": ("Liga MX", "Liga MX", "Soccer", "soccer/mex.1", {}),
    # fight cards: an event is a card of fights between two fighters, no teams (see _card)
    "ufc": ("UFC", "UFC", "MMA", "mma/ufc", {}),
    "pfl": ("PFL", "PFL", "MMA", "mma/pfl", {}),
}

# What the TV and phone head a game with, where the Settings name is longer than needed
HEADING = {"ncaab": "College Basketball"}

FULL_EVERY = 6 * 3600     # all three days
BUSY_EVERY = 5 * 60       # today only, while a game is on or about to start
IDLE_EVERY = 30 * 60
RETRY = 2 * 60            # after a refresh that got nothing
EARLY, LATE = 45 * 60, 5 * 60   # a listing counts if it's on air between 5 and 45 minutes after the start


CARD_SPORTS = {"MMA"}       # leagues of fight cards: no teams to pick as favorites, no scores
CARD_LONG = 3 * 3600        # a main card runs about this long


def league_list():
    # "teams": false for leagues with no teams to pick (fight cards)
    return [{"key": k, "name": v[0], "sport": v[2], "teams": v[2] not in CARD_SPORTS} for k, v in LEAGUES.items()]


def favorites():
    """{(league, ESPN team id)} of the favorite teams picked in Settings ("nfl:21" each)."""
    out = set()
    for f in config.get("sports_teams") or []:
        league, _, tid = str(f).partition(":")
        if league in LEAGUES and tid:
            out.add((league, tid))
    return out


def selected():
    """Leagues whose games are looked up: the ones picked, plus those of the favorite teams."""
    want = set(config.get("sports_leagues") or []) | {lg for lg, _ in favorites()}
    want.update(config.get("sports_record_leagues") or [])
    return [k for k in LEAGUES if k in want]


def favorite_teams(ev, favs=None):
    """Names of the favorite teams playing in a game (away first), [] when none is."""
    favs = favorites() if favs is None else favs
    return [ev[s]["name"] for s in ("away", "home") if ev[s].get("id") and (ev["league"], ev[s]["id"]) in favs]


# ------------------------------------------------------------------ teams (Settings › Favorite teams)
TEAMS_KEEP = 7 * 86400
_teams_mem = {}


def teams(key, now=None):
    """Every team of a league, by name: [{id, name, abbr, logo}]. Kept a week (they hardly change);
    an old copy is used when ESPN can't be reached."""
    now = int(now or time.time())
    got = _teams_mem.get(key)
    if got is None:
        try:
            got = json.loads(db.get_meta(f"teams:{key}", "") or "null")
        except ValueError:
            got = None
    if got and now - got["t"] < TEAMS_KEEP:
        _teams_mem[key] = got
        return got["teams"]
    _, _, sport, path, extra = LEAGUES[key]
    if sport in CARD_SPORTS:
        return []
    try:
        r = httpx.get(TEAMS_URL.format(path=path), params={"limit": 1000, **extra}, timeout=20,
                      follow_redirects=True, headers={"User-Agent": config.get("user_agent")})
        r.raise_for_status()
        out = []
        for lg in (r.json().get("sports") or [{}])[0].get("leagues") or []:
            for t in lg.get("teams") or []:
                tm = t.get("team") or {}
                if tm.get("id") and tm.get("displayName"):
                    out.append({"id": str(tm["id"]), "name": tm["displayName"], "abbr": tm.get("abbreviation") or "",
                                "logo": ((tm.get("logos") or [{}])[0]).get("href") or ""})
    except (httpx.HTTPError, ValueError, IndexError, AttributeError) as e:
        log.warning("Teams %s: %s", key, e)
        if got:
            return got["teams"]
        raise
    out.sort(key=lambda t: t["name"].lower())
    got = {"t": now, "teams": out}
    _teams_mem[key] = got
    db.set_meta(f"teams:{key}", json.dumps(got))
    return out


# ------------------------------------------------------------------ download
def _days(now, full):
    """ESPN files games under the US Eastern date. Today (+ the next two for a full refresh), and
    yesterday too in the small hours, when last night's late games are still going."""
    et = datetime.fromtimestamp(now, timezone.utc) - timedelta(hours=5)
    days = [et + timedelta(days=i) for i in range(3 if full else 1)]
    if et.hour < 6:
        days.insert(0, et - timedelta(days=1))
    return [d.strftime("%Y%m%d") for d in days]


def _start(text):
    for fmt in ("%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp())
        except (TypeError, ValueError):
            pass
    return 0


def _color(c):
    """A team colour as "rrggbb", or "" (the TV puts it in a style, so nothing else gets through)."""
    c = str(c or "").strip().lstrip("#").lower()
    return c if re.fullmatch(r"[0-9a-f]{6}", c) else ""


def _sides(ev):
    """The two teams in the order the game's name gives them (soccer: home first), with their logo
    and colour, for the Home screen's picture of the matchup. Two teams with the same colour: the
    second one gets its other colour."""
    order = ("home", "away") if LEAGUES[ev["league"]][2] == "Soccer" else ("away", "home")
    scored = ev["state"] != "pre" and all(ev[s]["score"] != "" for s in order)
    out = [{"name": ev[s]["name"], "abbr": ev[s]["abbr"], "logo": ev[s].get("logo") or "", "color": ev[s].get("color") or "",
            "score": ev[s]["score"] if scored else ""} for s in order]
    if out[0]["color"] and out[0]["color"] == out[1]["color"] and ev[order[1]].get("alt"):
        out[1]["color"] = ev[order[1]]["alt"]
    return out


def _fighter(t):
    """A fighter, in the shape of a team: matching looks for the full name, or the last name on its
    own ("UFC FIGHT NIGHT: PROCHAZKA VS STIRLING")."""
    a = t.get("athlete") or {}
    full = a.get("displayName") or a.get("fullName") or ""
    last = full.split()[-1] if full else ""
    return {"id": "", "name": full, "short": a.get("shortName") or full, "nick": last, "loc": "",
            "abbr": last, "score": "", "logo": "", "color": "", "alt": ""}


def _card(key, e):
    """A fight card (UFC, PFL) as a game: its two sides are the main event's fighters (the last fight),
    its name the card's ("UFC Fight Night: Procházka vs. Stirling"). It starts with the prelims;
    "main" is when the main card starts (the last fights' start), when guides and feeds start it."""
    comps = [c for c in e.get("competitions") or [] if len(c.get("competitors") or []) == 2]
    start = _start(e.get("date"))
    if not comps or not start:
        return None
    last = comps[-1]
    a, b = sorted(last["competitors"], key=lambda t: t.get("order") or 0)
    if not ((a.get("athlete") or {}).get("displayName") and (b.get("athlete") or {}).get("displayName")):
        return None
    main = max(_start(c.get("date")) or start for c in comps)
    st = (e.get("status") or {}).get("type") or {}
    state = st.get("state") or "pre"
    if state == "pre" and last.get("timeValid") is False:      # "TBD": the date is a placeholder
        return None
    detail = ""
    if state == "in":       # which part of the card is on: the first fight not over yet
        nxt = next((c for c in comps if ((c.get("status") or {}).get("type") or {}).get("state") != "post"), last)
        detail = "Main card" if (_start(nxt.get("date")) or start) >= main and main > start else "Prelims" if main > start else ""
    elif state == "post":
        detail = st.get("shortDetail") or "Final"
    on = []
    for b_ in last.get("broadcasts") or []:
        on += [n for n in b_.get("names") or [] if n and n not in on]
    return {"id": f"{key}:{e.get('id')}", "league": key, "start": start, "state": state, "detail": detail,
            "away": _fighter(a), "home": _fighter(b), "on": on[:3],
            "card": e.get("name") or "", "main": main, "end": main + CARD_LONG}


def parse_event(key, e):
    """One scoreboard event as the dict TunerBox keeps, or None (no teams, no start time yet)."""
    if LEAGUES[key][2] in CARD_SPORTS:
        return _card(key, e)
    comp = (e.get("competitions") or [{}])[0]
    teams = {}
    for t in comp.get("competitors") or []:
        tm = t.get("team") or {}
        teams[t.get("homeAway")] = {
            "id": str(tm.get("id") or t.get("id") or ""), "name": tm.get("displayName") or "", "short": tm.get("shortDisplayName") or "",
            "nick": tm.get("name") or "", "loc": tm.get("location") or "",
            "abbr": tm.get("abbreviation") or "", "score": str(t.get("score") or ""),
            "logo": tm.get("logo") or "", "color": _color(tm.get("color")), "alt": _color(tm.get("alternateColor"))}
    start = _start(e.get("date"))
    st = (e.get("status") or {}).get("type") or {}
    state = st.get("state") or "pre"
    if set(teams) != {"home", "away"} or not all(t["name"] for t in teams.values()) or not start:
        return None
    if state == "pre" and comp.get("timeValid") is False:      # "TBD": the date is a placeholder
        return None
    on = []
    for b in comp.get("broadcasts") or []:
        on += [n for n in b.get("names") or [] if n and n not in on]
    status = e.get("status") or {}
    try:
        period, clock = int(status.get("period") or 0), float(status.get("clock") or 0)
    except (TypeError, ValueError):
        period, clock = 0, 0.0
    status_text = " ".join(str(st.get(k) or "") for k in ("name", "description", "shortDetail")).lower()
    notice = next((word for word in ("Postponed", "Delayed", "Canceled", "Suspended")
                   if word.lower() in status_text.replace("cancelled", "canceled")), "")
    return {"id": f"{key}:{e.get('id')}", "league": key, "start": start, "state": state,
            "detail": (st.get("shortDetail") or "") if state != "pre" else "",
            "notice": notice,
            "home": teams["home"], "away": teams["away"], "on": on[:3], "period": period, "clock": clock}


def fetch(client, key, day):
    _, _, _, path, extra = LEAGUES[key]
    r = client.get(URL.format(path=path), params={"dates": day, "limit": 500, **extra})
    r.raise_for_status()
    return [ev for ev in (parse_event(key, e) for e in r.json().get("events") or []) if ev]


def refresh(full=True, now=None):
    """Download the picked leagues' games. Returns how many league-days were read."""
    now = int(now or time.time())
    keys = selected()
    good = 0
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": config.get("user_agent")}) as client:
        for key in keys:
            for day in _days(now, full):
                try:
                    evs = fetch(client, key, day)
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("Scoreboard %s %s: %s", key, day, e)
                    continue
                try:
                    with db.conn() as c:
                        c.execute("DELETE FROM sports_events WHERE league=? AND day=?", (key, day))
                        c.executemany("INSERT OR REPLACE INTO sports_events(id, league, day, start, data) VALUES (?, ?, ?, ?, ?)",
                                      [(ev["id"], key, day, ev["start"], json.dumps(ev)) for ev in evs])
                except Exception as e:  # noqa: BLE001
                    if not db.is_locked(e):
                        raise
                    # a long job has the database: these scores keep what they had and come again next refresh
                    log.warning("Scoreboard %s %s: database busy, trying again next refresh", key, day)
                    continue
                good += 1
    try:
        db.run("DELETE FROM sports_events WHERE start < ?", (now - 86400,))
    except Exception as e:  # noqa: BLE001
        if not db.is_locked(e):
            raise
        log.warning("Scoreboard: database busy, old games cleared next refresh")
    if good or not keys:
        db.set_meta("sports_quick", now)
        if full:
            db.set_meta("sports_full", now)
            db.set_meta("sports_sig", ",".join(keys))
    return good


def events(start, stop):
    """Games of the picked leagues starting in [start, stop), earliest first."""
    keys = selected()
    if not keys:
        return []
    q = ",".join("?" * len(keys))
    return [json.loads(r["data"]) for r in db.rows(
        f"SELECT data FROM sports_events WHERE league IN ({q}) AND start >= ? AND start < ? ORDER BY start, id",
        (*keys, start, stop))]


def _busy(now):
    return any(e["state"] == "in" or (e["state"] == "pre" and e["start"] - 900 < now)
               for e in events(now - 5 * 3600, now + 900))


def due(now):
    """'full', 'quick' or None."""
    keys = selected()
    if not keys:
        return None
    if db.get_meta("sports_sig", "") != ",".join(keys) or now - int(db.get_meta("sports_full", 0) or 0) > FULL_EVERY:
        return "full"
    if now - int(db.get_meta("sports_quick", 0) or 0) > (BUSY_EVERY if _busy(now) else IDLE_EVERY):
        return "quick"
    return None


_run = {"running": False, "tried": 0}
_lock = threading.Lock()


def tick(now=None, force=False):
    """Called from the housekeeping loop: refresh in the background when it's time."""
    now = int(now or time.time())
    with _lock:
        if _run["running"] or (not force and now - _run["tried"] < RETRY):
            return False
        kind = "full" if force else due(now)
        if not kind:
            return False
        _run.update(running=True, tried=now)

    def work():
        try:
            refresh(kind == "full")
        except Exception:  # noqa: BLE001
            log.exception("scoreboard refresh")
        finally:
            _run["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return True


# ------------------------------------------------------------------ matching
_CLOCK = re.compile(r"@?\s*\b\d{1,2}[:.]\d{2}\s*(?:[ap]\.?m\.?)?(?:\s*[ecmp][sd]?t)?\b", re.I)
_SEP = re.compile(r" (?:at|vs|v|versus) ")
_RANK = re.compile(r"^(?:no )?\d{1,2} ")
_TAIL = re.compile(r"(?: (?:hd|fhd|uhd|4k|sd|live|\d+))+$")
_WORDS = re.compile(r"[a-z0-9]+")
_STATE = re.compile(r"(?<=[a-z]) st(?= (?:at|vs|v|versus) |$)")


def _n(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", " ", s.replace("&", " and ").replace("@", " at ")).strip()
    return _STATE.sub(" state", s)          # "Coppin St" -> "coppin state", but not "St. Louis"


def team_keys(t):
    """Names to look for. `strong` ones may appear anywhere in a listing ("Philadelphia Eagles",
    "Eagles"); the rest ("Michigan") must be a whole side of "A at B", so Michigan never matches
    "Michigan State at ..."."""
    full, nick, loc, short = _n(t["name"]), _n(t["nick"]), _n(t["loc"]), _n(t["short"])
    strong = {full} | ({nick} if len(nick) >= 4 else set())
    return {"strong": strong - {""}, "exact": {full, nick, loc, short, f"{loc} {nick}".strip()} - {""}}


def event_keys(ev):
    """Both teams' keys, less any name they share: for Fairleigh Dickinson Knights at Vermont State
    Knights, "knights" says nothing about either side and would match every Knights game."""
    home, away = team_keys(ev["home"]), team_keys(ev["away"])
    for k in ("strong", "exact"):
        both = home[k] & away[k]
        home[k], away[k] = home[k] - both, away[k] - both
    return home, away


def candidates(*texts):
    """Normalized pieces of a listing or feed name to test: the whole thing and each part around a
    colon or bar ("NFL Football: Cowboys at Eagles", "NBA 03 | Lakers vs Celtics @ 7:30 PM")."""
    out = []
    for text in texts:
        text = _CLOCK.sub(" ", text or "")
        for part in [text] + (re.split(r"[:|]", text) if re.search(r"[:|]", text) else []):
            n = _n(part)
            if n and n not in out:
                out.append(n)
    return out


def _hit(team, side):
    return side in team["exact"] or any(f" {a} " in f" {side} " for a in team["strong"])


def text_matches(keys, texts):
    home, away = keys
    for text in texts:
        parts = _SEP.split(text)
        if len(parts) == 2:
            a, b = (_TAIL.sub("", _RANK.sub("", p)).strip() for p in parts)
            if (_hit(home, a) and _hit(away, b)) or (_hit(home, b) and _hit(away, a)):
                return True
        padded = f" {text} "
        if all(any(f" {a} " in padded for a in t["strong"]) for t in (home, away)):
            return True
    return False


class Finder:
    """Finds which of many named things (event feeds) carries a game, without testing every name
    against every game: a word index narrows it to the few names that have a word of both teams."""

    def __init__(self, items):
        self.items = items                       # [(thing, candidates(name))], best first
        self.words = {}
        for i, (_, texts) in enumerate(items):
            for w in {w for t in texts for w in t.split()}:
                self.words.setdefault(w, set()).add(i)

    def _with(self, team):
        """Names holding every word of one of the team's names."""
        out = set()
        for alias in team["exact"] | team["strong"]:
            sets = [self.words.get(w) for w in alias.split()]
            if all(sets):
                out |= set.intersection(*sets)
        return out

    def find_all(self, keys, limit=30):
        """Every thing whose name has both teams, in the order they were given."""
        home, away = keys
        out = []
        for i in sorted(self._with(home) & self._with(away)):
            if text_matches(keys, self.items[i][1]):
                out.append(self.items[i][0])
                if len(out) >= limit:
                    break
        return out

    def find(self, keys):
        return next(iter(self.find_all(keys, 1)), None)


_match_cache = {"entry": None}      # (key, time, map): swapped whole, so two threads never mix two of them


def _match_key(ev):
    """What a game's matching depends on. Scores, states and clocks aren't part of it, so the refresh every
    few minutes during games keeps the matches; a moved start or a changed team name works them out again."""
    return (ev["id"], ev["start"], ev.get("main"),
            *(ev[side][k] for side in ("home", "away") for k in ("name", "nick", "loc", "short")))


def match_programs(evs, epg_ids, lo, hi, cache_key=None, sport_of=None):
    """{(guide channel, program start): event id} for listings between lo and hi on the given guide
    channels. `sport_of(program)` (optional) names the sport a listing is clearly about, so an NFL
    game never lands on a baseball listing that happens to share two nicknames."""
    if not evs:
        return {}
    key = (cache_key, tuple(_match_key(e) for e in evs), lo // 600)
    entry = _match_cache["entry"]
    if cache_key is not None and entry and entry[0] == key and time.time() - entry[1] < 600:
        return entry[2]
    starts = [e["start"] for e in evs]             # already sorted
    keys = [event_keys(e) for e in evs]
    # a fight card's listing starts with its main card, hours after the card (its prelims) does
    early = max([EARLY] + [e["main"] - e["start"] + EARLY for e in evs if e.get("main")])
    # Most listings name no team at all. A listing can only match if it has the last word of some
    # team name, which is cheap to check before the real (slow) comparison.
    last = {a.split()[-1] for home, away in keys for t in (home, away) for a in t["exact"] | t["strong"]}
    if "state" in last:
        last.add("st")
    out = {}
    for p in db.rows("SELECT channel, start, stop, title, subtitle, category FROM programs WHERE stop > ? AND start < ?",
                     (lo, hi)):
        if p["channel"] not in epg_ids:
            continue
        i, j = bisect.bisect_right(starts, p["start"] - early), bisect.bisect_left(starts, p["stop"] - LATE)
        if i >= j:
            continue
        raw = f"{p['title'] or ''} {p['subtitle'] or ''}".lower()
        if raw.isascii() and last.isdisjoint(_WORDS.findall(raw)):
            continue
        texts = candidates(p["subtitle"], p["title"], f"{p['title'] or ''} {p['subtitle'] or ''}")
        sport = None
        for n in range(i, j):
            if p["start"] >= evs[n].get("main", evs[n]["start"]) + EARLY:
                continue
            if not text_matches(keys[n], texts):
                continue
            if sport is None:
                sport = (sport_of(p) if sport_of else "") or ""
            if sport and sport != LEAGUES[evs[n]["league"]][2]:
                continue
            out[(p["channel"], p["start"])] = evs[n]["id"]
            break
    if cache_key is not None:
        _match_cache["entry"] = (key, time.time(), out)
    return out


# ------------------------------------------------------------------ what the Sports screen shows
# A close game late on: the Sports screen puts it first and marks it, and a favorite team's pops up.
# Regulation periods (men's college basketball plays halves), how close is close, and how late is late
# (seconds left on the clock in the last period; soccer's clock counts up, baseball has none).
REGULATION = {"Basketball": 4, "Football": 4, "Hockey": 3, "Soccer": 2, "Baseball": 9}
REGULATION_LEAGUE = {"ncaab": 2}
CLOSE_MARGIN = {"Basketball": 6, "Football": 8, "Hockey": 1, "Soccer": 1, "Baseball": 2}
LATE_CLOCK = {"Basketball": 300, "Football": 480, "Hockey": 600}


def overtime(ev):
    sport = LEAGUES[ev["league"]][2]
    reg = REGULATION_LEAGUE.get(ev["league"], REGULATION.get(sport))
    return bool(reg and ev.get("state") == "in" and (ev.get("period") or 0) > reg)


def is_close(ev):
    sport = LEAGUES[ev["league"]][2]
    if ev.get("state") != "in" or ev.get("card") or sport not in CLOSE_MARGIN:
        return False
    try:
        margin = abs(float(ev["home"]["score"]) - float(ev["away"]["score"]))
    except (TypeError, ValueError, KeyError):
        return False
    if margin > CLOSE_MARGIN[sport]:
        return False
    per, clock = ev.get("period") or 0, ev.get("clock") or 0
    reg = REGULATION_LEAGUE.get(ev["league"], REGULATION[sport])
    if per > reg:                       # overtime, extra innings
        return True
    if sport == "Baseball":
        return per >= 7
    if sport == "Soccer":
        return per >= 2 and clock >= 70 * 60
    return per == reg and 0 < clock <= LATE_CLOCK[sport]


def title(ev):
    if ev.get("card"):
        return ev["card"]
    if LEAGUES[ev["league"]][2] == "Soccer":
        return f"{ev['home']['name']} vs {ev['away']['name']}"
    return f"{ev['away']['name']} at {ev['home']['name']}"


def short_title(ev):
    """title() with the teams' short names ("Texas at Texas A&M", "Cowboys at Eagles"): it has to
    fit in a guide cell."""
    if ev.get("card"):
        return ev["card"]
    away, home = (ev[s].get("short") or ev[s]["name"] for s in ("away", "home"))
    return f"{home} vs {away}" if LEAGUES[ev["league"]][2] == "Soccer" else f"{away} at {home}"


def public(ev):
    """The part of a game the TV and phone screens show next to a listing."""
    name, tag, sport, _, _ = LEAGUES[ev["league"]]
    score = ""
    if ev["state"] != "pre" and ev["home"]["score"] != "" and ev["away"]["score"] != "":
        score = f"{ev['away']['abbr']} {ev['away']['score']}, {ev['home']['abbr']} {ev['home']['score']}"
    hide = config.get("sports_spoiler_free")
    teams = _sides(ev)
    if hide:
        for team in teams:
            team["score"] = ""
    return {"id": ev["id"], "league": tag, "league_name": name, "heading": HEADING.get(ev["league"], name),
            "sport": sport, "name": title(ev), "fav": favorite_teams(ev), "teams": teams,
            "state": ev["state"], "detail": "" if hide else ev["detail"], "score": "" if hide else score,
            "on": ev["on"], "notice": ev.get("notice", ""), "start": ev["start"],
            "main_card": bool(ev.get("card") and ev["detail"] == "Main card"),
            "close": not hide and is_close(ev), "ot": not hide and overtime(ev)}
