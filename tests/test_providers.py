"""Provider-specific parsing and pacing, with no network."""
import sqlite3
from datetime import datetime

import httpx
import pytest

from providers.opentable_web import OpenTableWebClient, OpenTableWebConfig, parse_restaurant_ref
from providers.resy_provider import parse_resy_time
from resy.client import AuthenticationError, ResyClient, ResyProtectionTriggered
from resy.models import ResyCredentials
from storage.database import Database

CHECKOUT = "/booking/details?rid=123&partySize=2&slotHash=abc&dateTime="


def parse(controls, day="2026-12-18"):
    return OpenTableWebClient.parse_slot_controls(
        controls, rid="123", day=day, party_size=2, page_url="https://www.opentable.com/r/x"
    )


def test_opentable_checkout_links_ignore_other_days():
    slots = parse([
        {"text": "7:00 PM", "href": CHECKOUT + "2026-12-18T19:00", "checkout": True},
        {"text": "7:30 PM", "href": CHECKOUT + "2026-12-18T19%3A30%3A00", "checkout": True},
        # "Next available" suggestion for a different night must never match.
        {"text": "6:00 PM", "href": CHECKOUT + "2026-12-19T18:00", "checkout": True},
        # A bare time label is ignored once dated links exist.
        {"text": "9:00 PM", "href": "", "checkout": False},
    ])
    assert [s.date_time for s in slots] == [datetime(2026, 12, 18, 19, 0), datetime(2026, 12, 18, 19, 30)]
    assert all(s.raw["date_verified"] for s in slots)
    assert slots[0].raw["href"].startswith("https://www.opentable.com/booking/details")


def test_opentable_label_fallback_is_flagged_unverified():
    slots = parse([
        {"text": "6:45 PM", "href": "", "checkout": False},
        {"text": "Notify me", "href": "", "checkout": False},
        {"text": "6:45 PM", "href": "", "checkout": False},
    ])
    assert [s.date_time for s in slots] == [datetime(2026, 12, 18, 18, 45)]
    assert slots[0].raw["date_verified"] is False


def test_opentable_checkout_page_must_show_the_requested_slot():
    when = datetime(2026, 12, 18, 19, 0)
    shows = OpenTableWebClient._page_shows_slot
    assert shows("Friday, Dec 18 at 7:00 PM for 2 people", when)
    assert shows("December 18, 2026 · 7:00 pm", when)
    assert not shows("Saturday, Dec 19 at 7:00 PM", when)
    assert not shows("Friday, Dec 18 at 7:30 PM", when)
    assert not shows("Dec 180 at 7:00 PM", when)


@pytest.mark.parametrize("text,expected", [
    ("https://www.opentable.com/r/gramercy-tavern-new-york?corrid=1", "/r/gramercy-tavern-new-york"),
    ("opentable.com/r/le-coucou-new-york", "/r/le-coucou-new-york"),
    ("https://www.opentable.com/restref/client/?rid=98765&covers=2", "98765"),
    ("https://evil.example.com/r/opentable.com", None),
    ("gramercy tavern", None),
])
def test_opentable_link_recognition(text, expected):
    ref = parse_restaurant_ref(text)
    assert (ref["id"] if ref else None) == expected


def test_opentable_pause_is_timed_and_resumable(tmp_path):
    client = OpenTableWebClient(OpenTableWebConfig(profile_dir=str(tmp_path), cooldown_base_seconds=600))
    assert client.pause_state() is None
    with pytest.raises(Exception):
        client._pause("blocked")
    state = client.pause_state()
    assert state["reason"] == "blocked" and state["level"] == 1
    with pytest.raises(Exception):
        client._require_unpaused()
    client.resume()
    assert client.pause_state() is None
    # A marker left by the previous version (empty file) must not lock forever.
    (tmp_path / ".provider-paused").touch()
    assert client.pause_state() is None


def test_resy_time_parsing():
    day = datetime(2026, 12, 18).date()
    assert parse_resy_time("2026-12-18 19:15:00", day) == datetime(2026, 12, 18, 19, 15)
    assert parse_resy_time("19:15", day) == datetime(2026, 12, 18, 19, 15)
    assert parse_resy_time("", day) is None


def resy_client(handler, **kwargs):
    client = ResyClient(ResyCredentials(api_key="k", auth_token="t"), **kwargs)
    client._client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://resy.test")
    ResyClient.clear_cooldown()
    ResyClient._last_request_monotonic = 0.0
    return client


def test_resy_expired_login_is_not_treated_as_a_rate_limit():
    client = resy_client(lambda request: httpx.Response(419), min_interval=0)
    with pytest.raises(AuthenticationError):
        client.find_slots(1, 2, "2026-12-18")
    assert ResyClient.cooldown_remaining() == 0


def test_resy_rate_limit_starts_a_cooldown_that_blocks_everything():
    client = resy_client(lambda request: httpx.Response(429), min_interval=0)
    with pytest.raises(ResyProtectionTriggered):
        client.find_slots(1, 2, "2026-12-18")
    assert ResyClient.cooldown_remaining() > 0
    with pytest.raises(ResyProtectionTriggered):
        client._request("POST", "/3/book", urgent=True)
    ResyClient.clear_cooldown()


def test_resy_sniper_profile_polls_fresh_and_books_without_pacing_delay():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/4/find":
            return httpx.Response(200, json={"results": {"venues": [{"slots": [
                {"config": {"id": 1, "token": "rgs://x", "type": "Dining Room"},
                 "date": {"start": "2026-12-18 19:00:00"}}]}]}})
        if request.url.path == "/3/details":
            return httpx.Response(201, json={"book_token": {"value": "bt"}})
        return httpx.Response(201, json={"resy_token": "tok"})

    client = resy_client(handler, min_interval=5, find_cache_seconds=0)
    start = datetime.now()
    slots = client.find_slots(1, 2, "2026-12-18")
    details = client.get_slot_details(slots[0])
    assert client.book_reservation(details)["resy_token"] == "tok"
    # details + book are urgent: they must not wait out the 5s pacing gap.
    assert (datetime.now() - start).total_seconds() < 4
    assert calls == ["/4/find", "/3/details", "/3/book"]


def test_database_migrates_a_pre_provider_schema(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE restaurants (id INTEGER PRIMARY KEY, venue_id INTEGER UNIQUE NOT NULL,
            name VARCHAR(255) NOT NULL, address VARCHAR(500), city VARCHAR(100),
            release_pattern VARCHAR(6) NOT NULL, release_time TIME NOT NULL, days_in_advance INTEGER,
            release_day_of_week INTEGER, created_at DATETIME, updated_at DATETIME);
        INSERT INTO restaurants (venue_id, name, release_pattern, release_time, days_in_advance)
            VALUES (834, 'Old Favorite', 'DAILY', '09:00:00.000000', 14);
        CREATE TABLE monitored_reservations (id INTEGER PRIMARY KEY, restaurant_id INTEGER NOT NULL,
            target_date DATE NOT NULL, party_size INTEGER NOT NULL, preferred_time VARCHAR(10) NOT NULL,
            time_window INTEGER NOT NULL, table_type VARCHAR(100), status VARCHAR(9) NOT NULL,
            last_checked DATETIME, check_count INTEGER, booked_time VARCHAR(50), resy_token VARCHAR(255),
            booked_at DATETIME, created_at DATETIME, updated_at DATETIME);
        INSERT INTO monitored_reservations (restaurant_id, target_date, party_size, preferred_time, time_window, status, check_count)
            VALUES (1, '2030-01-01', 2, '19:00', 60, 'ACTIVE', 0);
    """)
    conn.commit()
    conn.close()

    db = Database(str(path))
    restaurant = db.get_restaurants()[0]
    assert (restaurant.provider, restaurant.provider_venue_id) == ("resy", "834")
    monitor = db.get_active_monitors()[0]
    assert monitor.watch_group_id is None and monitor.status_note is None
