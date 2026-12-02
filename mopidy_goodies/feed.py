"""Tidal's activity feed: what the app shows under the bell.

New releases by the artists the user follows and the monthly "history
mixes" (My Most Listened of each month), newest first. tidalapi doesn't wrap
it; it is ``GET v2/feed/activities`` with the session mopidy-tidal already has.
"""
import logging
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_IMAGE = "https://resources.tidal.com/images/{}/750x750.jpg"
MAX_LIMIT = 100
# The feed changes a few times a week; clients ask every time they open it.
_TTL = 60.0
_cache = {}
_lock = threading.Lock()


def feed(session, limit=50, now=None):
    """The newest ``limit`` activities, each with the ``period`` it falls in
    (``this_week``, ``this_month``, ``last_month`` or ``older``), so every
    client groups them the same way."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    payload = _fetch(session, limit)
    now = now or datetime.now(timezone.utc)
    activities = []
    for raw in payload.get("activities") or []:
        item = _activity(raw, now)
        if item is not None:
            activities.append(item)
    stats = payload.get("stats") or {}
    return {
        "activities": activities,
        "unseen": int(stats.get("totalNotSeenActivities") or 0),
    }


def _fetch(session, limit):
    key = (id(session), limit)
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < _TTL:
            return hit[1]
    payload = session.request.request(
        "GET",
        "feed/activities",
        params={"limit": limit, "locale": _locale(session)},
        base_url=session.config.api_v2_location,
    ).json()
    with _lock:
        _cache.clear()
        _cache[key] = (time.monotonic(), payload)
    return payload


def _locale(session):
    return getattr(session, "locale", None) or "en_US"


def _activity(raw, now):
    body = raw.get("followableActivity") or {}
    kind = body.get("activityType") or ""
    occurred = body.get("occurredAt")
    item = {
        "type": _TYPES.get(kind, kind.lower()),
        "occurred_at": occurred,
        "period": _period(occurred, now),
        "seen": bool(raw.get("seen")),
    }
    if body.get("historyMix"):
        item["mix"] = _mix(body["historyMix"])
    elif body.get("album"):
        item["album"] = _album(body["album"])
    else:
        # A kind of activity we don't know how to show: clients can't open it.
        logger.debug("goodies: feed activity %r has nothing we know", kind)
        return None
    return item


_TYPES = {
    "NEW_ALBUM_RELEASE": "album_release",
    "NEW_HISTORY_MIX": "history_mix",
}


def _period(occurred, now):
    try:
        at = datetime.fromisoformat(str(occurred).replace("Z", "+00:00"))
    except ValueError:
        return "older"
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    days = (now - at).total_seconds() / 86400
    if days < 7:
        return "this_week"
    if days < 30:
        return "this_month"
    if days < 60:
        return "last_month"
    return "older"


def _mix(mix):
    images = mix.get("images") or {}
    image = next(
        (images[size]["url"] for size in ("MEDIUM", "LARGE", "SMALL") if (images.get(size) or {}).get("url")),
        None,
    )
    return {
        "id": mix.get("id"),
        "uri": f"tidal:mix:{mix.get('id')}",
        "title": mix.get("title") or (mix.get("titleTextInfo") or {}).get("text"),
        "subtitle": mix.get("subTitle") or (mix.get("subTitleTextInfo") or {}).get("text"),
        "mix_type": mix.get("mixType"),
        "image": image,
    }


def _album(album):
    cover = album.get("cover")
    return {
        "id": str(album.get("id")),
        "uri": f"tidal:album:{album.get('id')}",
        "title": album.get("title"),
        "artists": [
            {"id": str(a.get("id")), "name": a.get("name")}
            for a in album.get("artists") or []
        ],
        "release_date": album.get("releaseDate"),
        "kind": album.get("type"),
        "image": _IMAGE.format(cover.replace("-", "/")) if cover else None,
    }
