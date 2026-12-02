from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from mopidy_goodies import feed as mod
from mopidy_goodies.feed import feed

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)

MIX = {
    "followableActivity": {
        "activityType": "NEW_HISTORY_MIX",
        "occurredAt": "2026-12-01T00:00:00.000Z",
        "historyMix": {
            "id": "008a55",
            "mixType": "HISTORY_MONTHLY_MIX",
            "title": "November 2026",
            "subTitle": "Led Zeppelin, Pink Floyd and more",
            "images": {"SMALL": {"url": "http://img/s"}, "MEDIUM": {"url": "http://img/m"}},
        },
    },
    "seen": True,
}
ALBUM = {
    "followableActivity": {
        "activityType": "NEW_ALBUM_RELEASE",
        "occurredAt": "2026-11-10T00:00:00.000Z",
        "album": {
            "id": 77,
            "title": "Luck and Strange",
            "cover": "ab-cd-ef",
            "releaseDate": "2026-11-10",
            "type": "ALBUM",
            "artists": [{"id": 9, "name": "David Gilmour"}],
        },
    },
    "seen": False,
}


class _Session:
    def __init__(self, payload):
        self.calls = []
        self.config = NS(api_v2_location="https://api.tidal.com/v2/")
        self.request = NS(request=self._request)
        self._payload = payload

    def _request(self, method, path, params=None, base_url=None):
        self.calls.append((method, path, params, base_url))
        return NS(json=lambda: self._payload)


@pytest.fixture(autouse=True)
def _fresh_cache():
    mod._cache.clear()


def test_history_mixes_and_releases_come_out_ready_to_open():
    session = _Session({"activities": [MIX, ALBUM], "stats": {"totalNotSeenActivities": 1}})
    out = feed(session, limit=20, now=NOW)
    assert session.calls == [
        ("GET", "feed/activities", {"limit": 20, "locale": "en_US"}, "https://api.tidal.com/v2/")
    ]
    assert out["unseen"] == 1
    mix, album = out["activities"]
    assert mix == {
        "type": "history_mix",
        "occurred_at": "2026-12-01T00:00:00.000Z",
        "period": "this_week",
        "seen": True,
        "mix": {
            "id": "008a55",
            "uri": "tidal:mix:008a55",
            "title": "November 2026",
            "subtitle": "Led Zeppelin, Pink Floyd and more",
            "mix_type": "HISTORY_MONTHLY_MIX",
            "image": "http://img/m",
        },
    }
    assert album["type"] == "album_release" and album["period"] == "this_month"
    assert album["seen"] is False
    assert album["album"] == {
        "id": "77",
        "uri": "tidal:album:77",
        "title": "Luck and Strange",
        "artists": [{"id": "9", "name": "David Gilmour"}],
        "release_date": "2026-11-10",
        "kind": "ALBUM",
        "image": "https://resources.tidal.com/images/ab/cd/ef/750x750.jpg",
    }


@pytest.mark.parametrize(
    "occurred, period",
    [
        ("2026-12-02T17:00:00Z", "this_week"),
        ("2026-11-26T00:00:00.000Z", "this_week"),
        ("2026-11-20T00:00:00.000Z", "this_month"),
        ("2026-10-20T00:00:00.000Z", "last_month"),
        ("2026-08-01T00:00:00.000Z", "older"),
        ("not a date", "older"),
        (None, "older"),
    ],
)
def test_period_tells_how_long_ago(occurred, period):
    assert mod._period(occurred, NOW) == period


def test_activities_of_an_unknown_kind_are_left_out():
    odd = {"followableActivity": {"activityType": "NEW_SOMETHING", "occurredAt": "2026-12-01T00:00:00Z"}}
    out = feed(_Session({"activities": [odd, MIX]}), now=NOW)
    assert [a["type"] for a in out["activities"]] == ["history_mix"]
    assert out["unseen"] == 0


def test_limit_is_kept_within_bounds_and_answers_are_reused_for_a_minute():
    session = _Session({"activities": []})
    feed(session, limit=1000, now=NOW)
    feed(session, limit=1000, now=NOW)
    feed(session, limit=0, now=NOW)
    assert [c[2]["limit"] for c in session.calls] == [100, 1]
