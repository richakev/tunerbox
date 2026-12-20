"""Shared broadcast preferences for watching and scheduling a game."""
import re

from . import guide

MAX_ALSO, MAX_FEEDS = 5, 8
SIGNAL_TTL = 15 * 60
PRELIMS = re.compile(r"\b(early )?prelim", re.I)
_ENGLISH = re.compile(r"\benglish\b(?!\s+(?:premier|football|league))|[\[(]eng?[\])]", re.I)
_SIDE = re.compile(r"(?:^|[|:(\[])\s*(home|away)(?:\s+(?:feed|broadcast))?\s*(?:$|[|:)\]])", re.I)
_QUALITY = [(label, re.compile(pattern, re.I)) for label, pattern in [
    ("4K", r"\b(?:4k|uhd|2160p?)\b"), ("1080p", r"\b(?:fhd|full hd|1080p?)\b"),
    ("HD", r"\b(?:hd|720p?)\b"), ("SD", r"\b(?:sd|480p?|576p?)\b"),
]]


def option(item, streams, now):
    key = item.get("key")
    if "number" in item:
        channel = guide.channel(item["number"])
        keys = channel["streams"] if channel else []
        key = keys[0] if keys else None
    stream = streams.get(key, {})
    name = stream.get("name") or item["name"]
    checked = stream.get("checked_at") or 0
    signal = stream.get("status") if 0 < checked and 0 <= now - checked < SIGNAL_TTL else "unknown"
    if key is None:
        signal = "dead"
    quality = next((label for label, rx in _QUALITY if rx.search(name)), "")
    order = ({"ok": 0, "dead": 2}.get(signal, 1), bool(PRELIMS.search(name)),
             not _ENGLISH.search(name), stream.get("priority") or 0, stream.get("source_id", 0),
             {"4K": 0, "1080p": 1, "HD": 2, "SD": 4}.get(quality, 3))
    side = _SIDE.search(name)
    return order, {**item, "signal": signal, "quality": quality, "side": side[1].title() if side else ""}


def rank_places(games, rows, now):
    """Rank watch options without changing the channel used for guide and DVR actions."""
    streams = {r["key"]: r for r in rows}
    for game in games:
        feeds = game.get("feeds") or []
        if not feeds and not game.get("also"):
            continue
        channels = [game["ch"], *game.get("also", [])] if game["ch"] else []
        # Feed dictionaries may belong to a cached group or be shared by multiple events.
        places = sorted((option(item, streams, now) for item in channels + feeds), key=lambda pair: pair[0])
        also, ranked = [], []
        for rank, (_, item) in enumerate(places):
            item["rank"] = rank
            if "number" not in item:
                ranked.append(item)
            elif item["number"] == game["ch"]["number"]:
                game["ch"] = item
            else:
                also.append(item)
        if channels:
            game["also"] = also[:MAX_ALSO]
        if feeds:
            game["feeds"] = ranked[:MAX_FEEDS] if game.get("event") else ranked
            game["feed"] = ranked[0]
