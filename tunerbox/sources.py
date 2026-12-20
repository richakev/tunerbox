"""Playlist sources: M3U (url or file) and Xtream Codes."""
import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlsplit, urlunsplit

import httpx

from . import config, db
from .timing import SLOW, Steps
from .text import norm

log = logging.getLogger("tunerbox.sources")
ATTR = re.compile(r'([\w-]+)="([^"]*)"')


def client(timeout=60):
    return httpx.Client(timeout=timeout, follow_redirects=True,
                        headers={"User-Agent": config.get("user_agent")})


# ---------------------------------------------------------------- M3U
def parse_m3u(text: str):
    """Returns (header_attrs, [entry dicts])."""
    header, entries, cur, opts = {}, [], None, {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            header = dict(ATTR.findall(line))
        elif line.startswith("#EXTINF"):
            attrs = dict(ATTR.findall(line))
            # display name = text after the last comma that is outside quotes
            name, inq = "", False
            for i, ch in enumerate(line):
                if ch == '"':
                    inq = not inq
                elif ch == "," and not inq:
                    name = line[i + 1:]
            cur = {"name": name.strip() or attrs.get("tvg-name", ""), "attrs": attrs}
            opts = {}
        elif line.startswith("#EXTVLCOPT:"):
            k, _, v = line[11:].partition("=")
            opts[k.strip().lower()] = v.strip()
        elif line.startswith("#EXTGRP:") and cur is not None:
            cur["attrs"].setdefault("group-title", line[8:].strip())
        elif not line.startswith("#"):
            if cur is None:
                cur = {"name": line.rsplit("/", 1)[-1], "attrs": {}}
            url = line
            ua = opts.get("http-user-agent")
            ref = opts.get("http-referrer") or opts.get("http-referer")
            extra = []
            if ua:
                extra.append(f"User-Agent={ua}")
            if ref:
                extra.append(f"Referer={ref}")
            if extra and "|" not in url:
                url += "|" + "&".join(extra)
            cur["url"] = url
            entries.append(cur)
            cur, opts = None, {}
    return header, entries


def xtream_from_get_url(url: str):
    """http://host:port/get.php?username=u&password=p&type=m3u_plus -> (server, u, p)"""
    u = urlparse(url)
    if not u.path.endswith("get.php"):
        return None
    q = parse_qs(u.query)
    if "username" in q and "password" in q:
        return f"{u.scheme}://{u.netloc}", q["username"][0], q["password"][0]
    return None


def _size(size, r):
    """'77.0 MB (gzip, 14.2 MB sent, HTTP/1.1)' for a log line: the list's size, what came over the network when
    the provider compressed it (num_bytes_downloaded counts the bytes before they're unzipped), and how."""
    enc = r.headers.get("content-encoding")
    sent = f", {r.num_bytes_downloaded / 1e6:.1f} MB sent" if enc and enc != "identity" else ""
    return f"{size / 1e6:.1f} MB ({enc or 'uncompressed'}{sent}, {r.http_version})"


def fetch_m3u(src):
    loc = src["url"].strip()
    steps = Steps()
    if re.match(r"^https?://", loc, re.I):
        with client(120) as c:
            r = c.get(loc)
            r.raise_for_status()
            size = len(r.content)
            steps.lap(f"download {_size(size, r)}")
            text = r.content.decode("utf-8", "replace")
    else:
        text = Path(loc).read_text(encoding="utf-8", errors="replace")
        size = len(text)
        steps.lap(f"reading the file {size / 1e6:.1f} MB")
    header, entries = parse_m3u(text)
    steps.lap(f"reading {len(entries)} entries")
    if steps.total() >= SLOW:
        log.info("Playlist %s: %s", src["name"], steps)
    from . import catchup
    out = []
    for e in entries:
        a = e["attrs"]
        days, rule = catchup.m3u_info(a, header)
        out.append({
            "name": e["name"], "url": e["url"], "tvg_id": a.get("tvg-id", ""),
            "logo": a.get("tvg-logo", ""), "grp": a.get("group-title", ""),
            "archive_days": days, "catchup": rule,
        })
    epg = (header.get("x-tvg-url") or header.get("url-tvg") or "").split(",")[0].strip()
    if epg and not re.match(r"^https?://", epg, re.I) and not Path(epg).is_absolute():
        # relative guide link: resolve next to the playlist
        if re.match(r"^https?://", loc, re.I):
            from urllib.parse import urljoin
            epg = urljoin(loc, epg)
        else:
            epg = str(Path(loc).parent / epg)
    return out, epg


# ---------------------------------------------------------------- Xtream
def xtream_base(src):
    return src["url"].rstrip("/")


def xtream_api(src, action=None, timeout=120, **params):
    p = {"username": src["username"], "password": src["password"]}
    if action:
        p["action"] = action
    p.update(params)
    steps = Steps()
    with client(timeout) as c:
        with c.stream("GET", f"{xtream_base(src)}/player_api.php", params=p) as r:
            steps.lap("provider answered")     # connecting, plus the provider putting the list together
            r.raise_for_status()
            body = r.read()
        steps.lap(f"download {_size(len(body), r)}")
        data = r.json()
    steps.lap("reading the JSON")
    if steps.total() >= SLOW:
        # the big lists take a while: which part did tells a slow provider, a slow connection and a slow
        # machine apart
        log.info("Xtream %s from %s: %s", action or "login", src["name"], steps)
    return data


ACCOUNT_TTL = 12 * 3600         # Setup re-reads an Xtream account's expiry when it's older than this


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def save_account(src, info):
    """Keep what the provider says about the login (player_api.php without an action): when it expires
    (0 = never), its status (Active, Expired, Banned, Disabled), whether it's a trial, and the connection
    limit (advertised to Plex as tuners)."""
    ui = (info or {}).get("user_info") if isinstance(info, dict) else None
    if not isinstance(ui, dict):
        return None
    acc = {"exp": _int(ui.get("exp_date")), "status": str(ui.get("status") or "").strip(),
           "trial": str(ui.get("is_trial") or "0").strip() in ("1", "true", "True"),
           "created": _int(ui.get("created_at")), "checked": int(time.time())}
    db.set_meta(f"xtream_account_{src['id']}", json.dumps(acc))
    si = info.get("server_info") if isinstance(info, dict) else None
    if isinstance(si, dict) and si.get("time_now") and si.get("timestamp_now"):
        # catch-up starts are written in the server's clock: how far ahead of UTC it is (to 15 minutes)
        try:
            wall = datetime.strptime(str(si["time_now"]).strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            off = round((wall.timestamp() - int(si["timestamp_now"])) / 900) * 900
            if abs(off) <= 14 * 3600:
                db.set_meta(f"xtream_tz_{src['id']}", off)
        except (TypeError, ValueError):
            pass
    if "max_connections" in ui:
        db.set_meta(f"xtream_max_{src['id']}", _int(ui.get("max_connections")))
    return acc


def account(src):
    """The account details last read for an Xtream playlist, or None."""
    try:
        return json.loads(db.get_meta(f"xtream_account_{src['id']}", "") or "null")
    except (TypeError, ValueError):
        return None


def refresh_account(src):
    """Read the account details again (a tiny request, not a scan). Quietly keeps the old ones on failure."""
    try:
        return save_account(src, xtream_api(src))
    except Exception as e:  # noqa: BLE001 - provider down, login changed...
        log.info("Xtream account check for %s failed: %s", src.get("name"), e)
        return None


_checking = set()


def refresh_account_later(src):
    """refresh_account in the background, once at a time per playlist (Setup can reload the list often)."""
    import threading
    if src["id"] in _checking:
        return
    _checking.add(src["id"])

    def run():
        try:
            refresh_account(src)
        finally:
            _checking.discard(src["id"])
    threading.Thread(target=run, daemon=True).start()


def fetch_xtream(src):
    info = xtream_api(src)
    if isinstance(info, dict) and info.get("user_info", {}).get("auth") == 0:
        raise RuntimeError("Xtream login rejected")
    save_account(src, info)
    cats = {str(c["category_id"]): c.get("category_name", "") for c in xtream_api(src, "get_live_categories") or []}
    streams = xtream_api(src, "get_live_streams") or []
    ext = src.get("xtream_format") or "ts"
    base = xtream_base(src)
    from . import catchup
    out = []
    for s in streams:
        sid = s.get("stream_id")
        if sid is None:
            continue
        out.append({
            "xid": sid,
            "name": s.get("name") or str(sid),
            "url": f"{base}/live/{src['username']}/{src['password']}/{sid}.{ext}",
            "tvg_id": s.get("epg_channel_id") or "",
            "logo": s.get("stream_icon") or "",
            "grp": cats.get(str(s.get("category_id")), ""),
            "archive_days": catchup.xtream_days(s),
        })
    epg = f"{base}/xmltv.php?username={src['username']}&password={src['password']}"
    return out, epg


# ---------------------------------------------------------------- HDHomeRun
def tuner_count():
    """Tuners TunerBox's HDHomeRun emulation offers Plex: the setting, or - when every enabled
    playlist has a connection limit (its own, or what the provider or device states) - their sum."""
    from .connections import limit_of
    n = int(config.get("tuner_count") or 0)
    if n > 0:
        return n
    limits = [limit_of(s) for s in db.rows("SELECT * FROM sources WHERE enabled=1")]
    if limits and all(limits):
        return max(1, sum(limits))
    return 4


def hdhr_base(addr):
    a = (addr or "").strip().rstrip("/")
    if not a:
        raise ValueError("Enter the tuner's address")
    if not re.match(r"^https?://", a, re.I):
        a = "http://" + a
    return a


def hdhr_info(addr, timeout=6):
    with client(timeout) as c:
        r = c.get(hdhr_base(addr) + "/discover.json")
        r.raise_for_status()
        d = r.json()
    if d.get("DeviceAuth") == "tunerbox":
        raise RuntimeError("That address is TunerBox itself, not an HDHomeRun tuner")
    return d


def fetch_hdhomerun(src):
    try:
        d = hdhr_info(src["url"], 15)
    except Exception:
        if not hdhr_moved(src["id"]):       # gone from that address: the router may have given it a new one
            raise
        src = db.one("SELECT * FROM sources WHERE id=?", (src["id"],))
        d = hdhr_info(src["url"], 15)
    try:        # each channel being watched or recorded uses one of the device's tuners
        db.set_meta(f"hdhr_tuners_{src['id']}", int(d.get("TunerCount") or 0))
    except (TypeError, ValueError):
        pass
    if d.get("DeviceID"):                   # how to find it again if its address changes (hdhr_moved)
        db.set_meta(f"hdhr_device_{src['id']}", d["DeviceID"])
    lineup_url = d.get("LineupURL") or hdhr_base(src["url"]) + "/lineup.json"
    with client(30) as c:
        r = c.get(lineup_url)
        r.raise_for_status()
        rows = r.json()
    # the station's callsign, from whichever subchannel names it (8.1 'WOOD-HD' -> 8.2 is WOOD-DT2)
    from .text import find_callsigns
    calls = {}
    for it in rows:
        major = str(it.get("GuideNumber", "")).split(".")[0]
        found = sorted(find_callsigns(it.get("GuideName", "")))
        if found and major not in calls:
            calls[major] = found[0][0]
    from .epg import ota_callsigns
    ota = ota_callsigns()          # exact callsign per channel number, from the local antenna lineup
    out = []
    for it in rows:
        if it.get("DRM") or not it.get("URL"):
            continue
        num = str(it.get("GuideNumber", ""))
        major, _, minor = num.partition(".")
        call = calls.get(major)
        tvg = ota.get(num) or ((call if not minor or minor == "1" else f"{call}DT{minor}") if call else "")
        tvg = f"ota:{tvg}" if tvg else ""
        # "num"/"label": Setup lists an antenna's channels one by one, not its single group
        out.append({"name": it.get("GuideName") or num, "url": it["URL"], "tvg_id": tvg, "logo": "",
                    "grp": f"Antenna ({d.get('FriendlyName') or 'HDHomeRun'})", "xid": f"hd{num}",
                    "num": num, "label": f"{num} {it.get('GuideName') or ''}".strip()})
    return out, ""


def discover_hdhomerun(timeout=2.0):
    """HDHomeRun tuners on this network: the tuners' own UDP discovery, then SiliconDust's lookup."""
    import socket
    import struct
    import zlib
    found = {}
    payload = bytes([1, 4]) + struct.pack(">I", 0xFFFFFFFF) + bytes([2, 4]) + struct.pack(">I", 0xFFFFFFFF)
    pkt = struct.pack(">HH", 2, len(payload)) + payload
    pkt += struct.pack("<I", zlib.crc32(pkt) & 0xFFFFFFFF)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        s.bind(("", 0))
        s.sendto(pkt, ("255.255.255.255", 65001))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, (ip, _) = s.recvfrom(2048)
            except socket.timeout:
                continue
            if len(data) > 4 and struct.unpack(">H", data[:2])[0] == 3:
                found.setdefault(ip, {"ip": ip})
        s.close()
    except OSError as e:
        log.info("HDHomeRun broadcast discovery failed: %s", e)
    try:
        with client(4) as c:
            for d in c.get("https://api.hdhomerun.com/discover").json() or []:
                ip = d.get("LocalIP") or ""
                if ip and d.get("DeviceID"):
                    found.setdefault(ip.split(":")[0], {"ip": ip.split(":")[0]})
    except Exception as e:  # noqa: BLE001
        log.info("HDHomeRun cloud discovery failed: %s", e)
    out = []
    for ip in found:
        try:
            d = hdhr_info(ip, 3)
        except Exception:  # noqa: BLE001
            continue
        out.append({"ip": ip, "name": d.get("FriendlyName", "HDHomeRun"), "model": d.get("ModelNumber", ""),
                    "id": d.get("DeviceID", ""), "tuners": d.get("TunerCount", 0)})
    return out


HDHR_CHECK = 15 * 60                        # seconds between looks at each antenna tuner's address
_hdhr_checked = {"t": 0}


def hdhr_tick(now):
    """From housekeeping: every HDHR_CHECK seconds (and at startup), check the antenna tuners in the
    background, so one that moved is found before anyone tunes to it."""
    if now - _hdhr_checked["t"] < HDHR_CHECK:
        return
    _hdhr_checked["t"] = now
    threading.Thread(target=hdhr_check, daemon=True).start()


def hdhr_check():
    """Each antenna source: answering where it is, note its DeviceID (to find it by later); not
    answering, look for it elsewhere (hdhr_moved)."""
    for src in db.rows("SELECT * FROM sources WHERE type='hdhomerun' AND enabled=1"):
        try:
            d = hdhr_info(src["url"], 4)
        except Exception:  # noqa: BLE001 - not there: has it moved?
            try:
                hdhr_moved(src["id"])
            except Exception:  # noqa: BLE001
                log.exception("Looking for the HDHomeRun of %s", src["name"])
            continue
        if d.get("DeviceID") and db.get_meta(f"hdhr_device_{src['id']}") != d["DeviceID"]:
            db.set_meta(f"hdhr_device_{src['id']}", d["DeviceID"])


def _channel_numbers(source_id):
    """The antenna channel numbers ("8.1") a source has, from its stream keys ("<id>:xhd8.1")."""
    return {r["key"].split(":xhd", 1)[1] for r in db.rows("SELECT key FROM streams WHERE source_id=?", (source_id,))
            if ":xhd" in r["key"]}


def _lineup_numbers(ip):
    try:
        d = hdhr_info(ip, 4)
        with client(8) as c:
            r = c.get(d.get("LineupURL") or hdhr_base(ip) + "/lineup.json")
            r.raise_for_status()
            return {str(it.get("GuideNumber", "")) for it in r.json()}
    except Exception:  # noqa: BLE001
        return set()


_moving = {}                                # source id -> when hdhr_moved last looked
_moving_lock = threading.Lock()
MOVE_RETRY = 60                             # seconds before looking for the same tuner again


def _with_host(url, host):
    """`url` pointed at `host` instead, keeping its scheme, port, path and query."""
    u = urlsplit(url)
    return urlunsplit(u._replace(netloc=host + (f":{u.port}" if u.port else "")))


def hdhr_moved(source_id, now=None):
    """An antenna source's HDHomeRun didn't answer: look for the same device at a new address, which
    routers hand out when a lease runs out or the tuner restarts. It's known by the DeviceID it gave
    before; with none noted (it moved before one was), by its lineup: the one tuner on the network, not
    used by another antenna source, that has this source's channels. When found, the source and all its
    channels' stream addresses move there. True when it moved. Looks at most once a minute per source,
    so a screen retrying a dead tuner doesn't flood the network."""
    now = now or time.time()
    with _moving_lock:
        if now - _moving.get(source_id, 0) < MOVE_RETRY:
            return False
        _moving[source_id] = now
    src = db.one("SELECT * FROM sources WHERE id=? AND type='hdhomerun'", (source_id,))
    if not src:
        return False
    dev = db.get_meta(f"hdhr_device_{source_id}")
    old = urlsplit(hdhr_base(src["url"])).hostname or ""
    try:
        hdhr_info(src["url"], 3)
        return False                        # it answers where it is: something else is wrong
    except Exception:  # noqa: BLE001
        pass
    near = discover_hdhomerun()
    if dev:
        found = next((d for d in near if str(d.get("id")).upper() == str(dev).upper()), None)
    else:
        others = {urlsplit(hdhr_base(s["url"])).hostname for s in
                  db.rows("SELECT url FROM sources WHERE type='hdhomerun' AND id<>?", (source_id,))}
        ours = _channel_numbers(source_id)
        fits = [d for d in near if d["ip"] not in others and ours
                and len(ours & _lineup_numbers(d["ip"])) >= 0.8 * len(ours)]
        found = fits[0] if len(fits) == 1 else None     # two that fit: can't tell which, leave it
        dev = found["id"] if found else "?"
    if found and found["ip"] == old:        # still there (it missed one request): nothing to move
        return False
    if not found:
        log.warning("HDHomeRun %s (%s) isn't answering at %s and wasn't found elsewhere on the network",
                    dev, src["name"], old)
        return False
    new = found["ip"]
    with db.conn() as c:
        c.execute("UPDATE sources SET url=? WHERE id=?", (_with_host(hdhr_base(src["url"]), new), source_id))
        rows = [(_with_host(r["url"], new), r["key"]) for r in
                c.execute("SELECT key, url FROM streams WHERE source_id=?", (source_id,)).fetchall()
                if (urlsplit(r["url"]).hostname or "") == old]
        c.executemany("UPDATE streams SET url=? WHERE key=?", rows)
    if found.get("id"):
        db.set_meta(f"hdhr_device_{source_id}", found["id"])
    from . import guide
    guide.invalidate()
    log.warning("HDHomeRun %s (%s) moved from %s to %s: its source and %d channels now use the new address",
                dev, src["name"], old, new, len(rows))
    return True


# ---------------------------------------------------------------- refresh
def refresh_source(src):
    steps = Steps()
    try:
        if src["type"] == "xtream":
            items, epg = fetch_xtream(src)
        elif src["type"] == "hdhomerun":
            items, epg = fetch_hdhomerun(src)
        else:
            items, epg = fetch_m3u(src)
            steps.lap(f"fetching {len(items)} entries")
            from . import vod
            items = vod.take_m3u(src, items)        # video files are On Demand titles, not channels
            steps.lap("On Demand files")
    except Exception as e:  # noqa: BLE001
        log.exception("Source %s failed", src["name"])
        db.run("UPDATE sources SET status=? WHERE id=?", (f"error: {e}", src["id"]))
        return 0
    if src["type"] in ("xtream", "hdhomerun"):
        steps.lap(f"fetching {len(items)} entries")
    if not items:
        # An empty answer (HTTP 200 with no body, or get_live_streams returning []) is almost always the
        # provider having a bad moment. Deleting every stream would cost the channels their feeds and extra
        # numbers until the next good scan, so keep what the last scan found.
        had = db.one("SELECT COUNT(*) AS n FROM streams WHERE source_id=?", (src["id"],))["n"]
        if had:
            log.warning("Source %s came back empty; keeping the %d channels from the last scan", src["name"], had)
            db.run("UPDATE sources SET status=? WHERE id=?",
                   (f"error: the playlist came back empty; kept the {had} channels from the last scan", src["id"]))
            return 0

    rx = exclude_regex(src)
    now = int(time.time())
    all_groups = {}
    for it in items:
        unit = it.get("label") or it["grp"] or ""
        all_groups[unit] = all_groups.get(unit, 0) + 1
    hidden = hide_new_groups(src, all_groups)
    kept = [it for it in items if not left_out(it, hidden, rx)]
    keys = stream_keys(src, kept)
    seen = set(keys)
    steps.lap("sorting")
    with db.conn() as c:
        c.execute("DELETE FROM source_groups WHERE source_id=?", (src["id"],))
        c.executemany("INSERT INTO source_groups(source_id, grp, count) VALUES (?,?,?)",
                      [(src["id"], g, n) for g, n in all_groups.items()])
        c.executemany("""INSERT INTO streams(key, source_id, name, url, tvg_id, logo, grp, norm, seen_at,
                                             archive_days, catchup)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(key) DO UPDATE SET name=excluded.name, url=excluded.url,
                           tvg_id=excluded.tvg_id, logo=excluded.logo, grp=excluded.grp,
                           norm=excluded.norm, seen_at=excluded.seen_at,
                           archive_days=excluded.archive_days, catchup=excluded.catchup""",
                      [(key, src["id"], it["name"], it["url"], it["tvg_id"], it["logo"], it["grp"],
                        norm(it["name"]), now, it.get("archive_days") or 0, it.get("catchup") or "")
                       for key, it in zip(keys, kept)])
        c.execute("DELETE FROM streams WHERE source_id=? AND seen_at<?", (src["id"], now))
        c.execute("UPDATE sources SET status=?, epg_url=?, updated_at=? WHERE id=?",
                  (f"ok: {len(seen)} channels", epg or "", now, src["id"]))
    steps.lap("saving")
    log.info("Source %s: %d channels in %s", src["name"], len(seen), steps)
    return len(seen)


def stream_keys(src, items):
    """A stable key per playlist entry, so its extra channel number (and any recording on it) survives
    refreshes. Xtream/HDHomeRun entries carry their own id. Plain M3U entries are keyed by name, tvg-id and
    group; when that key is new but the entry's URL belonged to a stream that is now gone, the old key is
    kept. That way a PPV slot renamed for tonight's event ("PPV 03" -> "PPV 03: UFC 310") keeps its number."""
    keys, counts = [], {}
    for it in items:
        if "xid" in it:
            keys.append(f"{src['id']}:x{it['xid']}")
            continue
        base = hashlib.sha1(f"{it['name']}|{it['tvg_id']}|{it['grp']}".encode()).hexdigest()[:12]
        counts[base] = counts.get(base, 0) + 1
        keys.append(f"{src['id']}:{base}" + (f"-{counts[base]}" if counts[base] > 1 else ""))
    if all("xid" in it for it in items):
        return keys
    old_by_url = {}
    for r in db.rows("SELECT key, url FROM streams WHERE source_id=? ORDER BY rowid", (src["id"],)):
        old_by_url.setdefault(r["url"], []).append(r["key"])
    old = {k for ks in old_by_url.values() for k in ks}
    taken = {k for k in keys if k in old}          # entries whose key is unchanged keep it
    for i, it in enumerate(items):
        if "xid" in it or keys[i] in old:
            continue
        free = [k for k in old_by_url.get(it["url"], []) if k not in taken]
        if free:
            keys[i] = free[0]
            taken.add(free[0])
    return keys


def exclude_regex(src):
    excl = (src.get("exclude_groups") or "").strip()
    try:
        return re.compile(excl, re.I) if excl else None
    except re.error:
        log.warning("Bad skip pattern for %s: %s", src.get("name"), excl)
        return None


def _num(name):
    """An antenna channel's number from its Setup label: '8.1 WOOD-HD' -> '8.1' (else '')."""
    first = (name or "").split(" ", 1)[0]
    return first if re.fullmatch(r"\d+(\.\d+)?", first) else ""


def left_out(it, hidden, rx):
    """A playlist entry the person has left out: its group is unticked or matches the skip pattern, or (an
    antenna channel) the channel itself is unticked. Channels are matched by number, so one the tuner
    renames stays left out."""
    grp = it["grp"] or ""
    if grp in hidden or (rx and rx.search(grp)):
        return True
    return bool(it.get("num")) and it["num"] in {_num(h) for h in hidden}


def hidden_groups(src):
    try:
        return set(json.loads(src.get("hidden_groups") or "[]"))
    except ValueError:
        return set()


def hide_new_groups(src, names):
    """A group a playlist lists for the first time starts unticked: the person picks what they watch, and a
    provider adding a group shouldn't add its channels behind their back. The first scan of a playlist (nothing
    seen yet) shows everything, as before. Every name ever listed is remembered (in meta, so the database
    stays as other TunerBox versions expect it), so a group a provider drops for a scan and lists again keeps
    the tick it had. An antenna's channels are left alone. -> the hidden groups, as they are now."""
    cur = db.one("SELECT * FROM sources WHERE id=?", (src["id"],)) or src     # Setup may have changed it meanwhile
    hidden = hidden_groups(cur)
    if src["type"] == "hdhomerun":
        return hidden
    key = f"seen_groups_{src['id']}"
    try:
        seen = db.get_meta(key)
        seen = set(json.loads(seen)) if seen is not None else None
    except (ValueError, TypeError):
        seen = None
    if seen is None:            # from before this was remembered: the groups the last scan found
        seen = {r["grp"] for r in db.rows("SELECT grp FROM source_groups WHERE source_id=?", (src["id"],))}
    rx = exclude_regex(cur)
    new = {g for g in names if g not in seen and g not in hidden and not (rx and rx.search(g))} if seen else set()
    if new:
        hidden |= new
        db.run("UPDATE sources SET hidden_groups=? WHERE id=?", (json.dumps(sorted(hidden)), src["id"]))
        log.info("Source %s: %d new group(s) left unticked: %s", src["name"], len(new), ", ".join(sorted(new)[:10]))
    db.set_meta(key, json.dumps(sorted(seen | set(names))))
    return hidden


def groups(source_id):
    """Every group of a playlist with its channel count and whether it's left out."""
    src = db.one("SELECT * FROM sources WHERE id=?", (source_id,))
    if not src:
        return None
    rx, hidden = exclude_regex(src), hidden_groups(src)
    rows = db.rows("SELECT grp, count FROM source_groups WHERE source_id=?", (source_id,))
    partial = False
    if not rows:                # scanned before 1.2: only the groups that were kept are known
        partial = bool(rx or hidden)
        rows = db.rows("SELECT grp, count(*) AS count FROM streams WHERE source_id=? GROUP BY grp", (source_id,))
        known = {r["grp"] for r in rows}
        rows += [{"grp": g, "count": 0} for g in hidden if g not in known]
    channels = src["type"] == "hdhomerun"
    if channels and any(_num(r["grp"]) for r in rows):
        # an antenna: one row per channel, in channel order. A channel counts as hidden by its number.
        nums = {_num(h) for h in hidden} - {""}
        out = [{"name": r["grp"], "count": r["count"], "hidden": r["grp"] in hidden or _num(r["grp"]) in nums,
                "pattern": False} for r in rows]
        known = {r["grp"] for r in rows} | {_num(r["grp"]) for r in rows}
        # hidden before the switch to channels (the whole "Antenna (…)" group), so it can be ticked again
        out += [{"name": h, "count": 0, "hidden": True, "pattern": False} for h in hidden
                if h not in known and _num(h) not in known]
        out.sort(key=lambda g: tuple(int(x) for x in _num(g["name"]).split(".")) if _num(g["name"]) else (1e9,))
        return {"source": {"id": src["id"], "name": src["name"]}, "groups": out, "partial": False, "channels": True}
    out = [{"name": r["grp"], "count": r["count"], "hidden": r["grp"] in hidden,
            "pattern": bool(rx and rx.search(r["grp"] or ""))} for r in rows]
    out.sort(key=lambda g: g["name"].lower())
    return {"source": {"id": src["id"], "name": src["name"]}, "groups": out, "partial": partial}


def set_hidden_groups(source_id, names):
    """Save the hidden list. Newly hidden groups are dropped right away; groups shown again
    need the playlist re-read, so the caller rescans."""
    src = db.one("SELECT * FROM sources WHERE id=?", (source_id,))
    if not src:
        return None
    old, new = hidden_groups(src), set(names)
    db.run("UPDATE sources SET hidden_groups=? WHERE id=?", (json.dumps(sorted(new)), source_id))
    dropped = new - old
    if dropped:
        with db.conn() as c:
            q = ",".join("?" * len(dropped))
            c.execute(f"DELETE FROM streams WHERE source_id=? AND grp IN ({q})", (source_id, *dropped))
            keys = [f"{source_id}:xhd{n}" for n in {_num(h) for h in dropped} - {""}]     # antenna channels
            if keys:
                c.execute(f"DELETE FROM streams WHERE key IN ({','.join('?' * len(keys))})", keys)
    return {"hidden": len(new), "newly_hidden": len(dropped), "shown_again": len(old - new)}


# Playlists in priority order: Setup › Playlists lists them this way, and when two playlists carry an equally
# good feed for a channel the first one is used. Priority 0 (every playlist before they were ever reordered)
# falls back to the order they were added.
ORDER = "priority, id"


def next_priority():
    return (db.one("SELECT max(priority) p FROM sources")["p"] or 0) + 1


def set_order(ids):
    """Save the playlist order (every playlist id, first first). False if the list isn't exactly the playlists."""
    have = [r["id"] for r in db.rows(f"SELECT id FROM sources ORDER BY {ORDER}")]
    if sorted(ids) != sorted(have):
        return False
    with db.conn() as c:
        c.executemany("UPDATE sources SET priority=? WHERE id=?", [(i + 1, sid) for i, sid in enumerate(ids)])
    return True


def add_source(name, type_, url, username="", password="", exclude_groups="", xtream_format="ts", video_mode=None):
    if type_ == "m3u":
        xt = xtream_from_get_url(url)
        if xt:  # an Xtream get.php link: use the API instead (better groups + EPG ids)
            url, username, password = xt
            type_ = "xtream"
    if type_ == "hdhomerun":
        d = hdhr_info(url)          # fail now, with a clear message, if it isn't a tuner
        url = hdhr_base(url)
        name = name or d.get("FriendlyName") or "HDHomeRun"
        # antenna TV is MPEG-2, which browsers can't play: re-encode to H.264 unless told otherwise
        video_mode = video_mode or "h264"
    return db.run("""INSERT INTO sources(name, type, url, username, password, exclude_groups, xtream_format, video_mode,
                                         priority)
                     VALUES (?,?,?,?,?,?,?,?,?)""",
                  (name or url, type_, url, username, password, exclude_groups, xtream_format, video_mode or "",
                   next_priority()))


# ---------------------------------------------------------------- backup / move to another PC
EXPORT_KIND = "tunerbox-playlists"
_TYPES = ("m3u", "xtream", "hdhomerun")


def export_sources():
    """Every playlist with its settings (logins included), for Setup > Playlists > Export."""
    from . import __version__
    out = []
    for s in db.rows(f"SELECT * FROM sources ORDER BY {ORDER}"):
        out.append({"name": s["name"], "type": s["type"], "url": s["url"], "username": s["username"] or "",
                    "password": s["password"] or "", "enabled": bool(s["enabled"]),
                    "exclude_groups": s["exclude_groups"] or "", "hidden_groups": sorted(hidden_groups(s)),
                    "xtream_format": s["xtream_format"] or "ts", "video_mode": s.get("video_mode") or "",
                    "max_connections": int(s.get("max_conn") or 0),
                    "on_demand": {"movies": bool(s.get("vod_movies")), "series": bool(s.get("vod_series")),
                                  "hidden": json.loads(s.get("vod_hidden") or "[]"),
                                  "tags": json.loads(s.get("vod_tags") or "null")}})
    return {"kind": EXPORT_KIND, "version": 1, "app_version": __version__,
            "exported": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "playlists": out}


def _same(a, b):
    """The same playlist: same kind, address and login (a renamed one still counts)."""
    def key(s):
        return (s["type"], (s["url"] or "").strip().rstrip("/").lower(), (s.get("username") or "").strip())
    return key(a) == key(b)


def import_sources(data):
    """Add the playlists in an export file. One that's already here (same address and login) has
    its settings updated instead of being added twice. Returns counts plus any entries skipped."""
    if not isinstance(data, dict) or data.get("kind") != EXPORT_KIND or not isinstance(data.get("playlists"), list):
        raise ValueError("That isn't a TunerBox playlists file")
    have = db.rows("SELECT * FROM sources")
    added = updated = 0
    skipped = []
    for i, p in enumerate(data["playlists"], 1):
        if not isinstance(p, dict):
            skipped.append(f"entry {i}: not a playlist")
            continue
        typ, url = str(p.get("type") or "m3u"), str(p.get("url") or "").strip()
        name = str(p.get("name") or "").strip() or url
        if typ not in _TYPES or not url:
            skipped.append(f"{name or f'entry {i}'}: missing address or unknown type")
            continue
        hidden = p.get("hidden_groups") or []
        if not isinstance(hidden, list):
            hidden = []
        row = {"name": name, "type": typ, "url": url, "username": str(p.get("username") or "").strip(),
               "password": str(p.get("password") or ""), "enabled": 1 if p.get("enabled", True) else 0,
               "exclude_groups": str(p.get("exclude_groups") or ""),
               "hidden_groups": json.dumps(sorted({str(g) for g in hidden})),
               "xtream_format": "m3u8" if p.get("xtream_format") == "m3u8" else "ts",
               "video_mode": p.get("video_mode") if p.get("video_mode") in ("copy", "h264", "roku720") else ""}
        if "max_connections" in p:      # files from before connection limits don't have it
            try:
                row["max_conn"] = max(0, min(int(p["max_connections"] or 0), 99))
            except (TypeError, ValueError):
                pass
        od = p.get("on_demand")
        if isinstance(od, dict):        # files from before On Demand don't have it: leave those settings alone
            hidden_od = od.get("hidden") if isinstance(od.get("hidden"), list) else []
            row.update(vod_movies=1 if od.get("movies") else 0, vod_series=1 if od.get("series") else 0,
                       vod_hidden=json.dumps(sorted({(str(h[0]), str(h[1])) for h in hidden_od
                                                     if isinstance(h, list) and len(h) == 2 and h[0] in ("movie", "series")})))
            tags = od.get("tags")
            row["vod_tags"] = json.dumps(sorted({str(t) for t in tags})) if isinstance(tags, list) else ""
        cur = next((s for s in have if _same(s, row)), None)
        if cur:
            cols = [k for k in row if k not in ("type", "url", "username")]
            db.run(f"UPDATE sources SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                   (*[row[k] for k in cols], cur["id"]))
            updated += 1
        else:
            row["priority"] = next_priority()         # in the file's order, after the playlists already here
            cols = list(row)
            db.run(f"INSERT INTO sources({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                   tuple(row[k] for k in cols))
            have.append(row)
            added += 1
    return {"added": added, "updated": updated, "skipped": skipped}


def enabled_sources():
    return db.rows(f"SELECT * FROM sources WHERE enabled=1 ORDER BY {ORDER}")
