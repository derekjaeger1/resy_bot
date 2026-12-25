"""The web app driven through its real routes, using the demo provider."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app_time import now_local_naive
from storage.models import MonitorStatus
from web.app import create_app


@pytest.fixture
def client(db, daemon):
    app = create_app(db, daemon, require_login=False)
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def watch_form(venue="demo-bistro", name="Demo Bistro", days=0, **overrides):
    start = now_local_naive().date() + timedelta(days=1)
    form = {
        "provider": "demo", "provider_venue_id": venue, "restaurant_name": name,
        "date_start": start.isoformat(), "date_end": (start + timedelta(days=days)).isoformat(),
        "party_size": "2", "time_start": "18:00", "time_end": "21:00",
    }
    form.update(overrides)
    return form


def test_pages_render(client):
    for path in ("/", "/new", "/settings", "/activity", "/health", "/manifest.webmanifest"):
        assert client.get(path).status_code == 200, path


def test_search_returns_demo_results(client):
    data = client.get("/api/venues/search", params={"q": "demo b", "provider": "demo"}).json()
    assert [r["name"] for r in data["results"]] == ["Demo Bistro"]
    assert client.get("/api/venues/search", params={"q": "x", "provider": "nope"}).status_code == 404


def test_create_watch_books_and_shows_in_wallet_then_cancels(client, db, sim):
    response = client.post("/watches", data=watch_form(days=2))
    assert response.status_code == 303
    assert "Booked" in response.headers["location"]
    assert [m.status for m in db.get_monitors()].count(MonitorStatus.SUCCESS) == 1

    home = client.get("/").text
    assert "Demo Bistro" in home and "SNIPER" in home and "7:30 PM" in home

    reference = sim.list_reservations()[0].reference
    cancel = client.post("/reservations/cancel", data={"provider": "demo", "reference": reference})
    assert "Cancelled" in cancel.headers["location"]
    assert sim.list_reservations() == []
    assert db.get_history()[0].cancelled_at is not None


def test_watch_without_a_selected_restaurant_is_a_friendly_error_not_422(client, db):
    response = client.post("/watches", data=watch_form(venue="", name=""))
    assert response.status_code == 303 and "error=" in response.headers["location"]
    response = client.post("/watches", data={})
    assert response.status_code == 303
    assert not db.get_monitors()


@pytest.mark.parametrize("overrides", [
    {"time_start": "21:00", "time_end": "18:00"},
    {"date_start": "2020-01-01", "date_end": "2020-01-01"},
    {"date_end": "2099-01-01"},
    {"party_size": "0"},
    {"date_start": "garbage"},
])
def test_invalid_watch_input_is_rejected_cleanly(client, db, overrides):
    response = client.post("/watches", data=watch_form(**overrides))
    assert response.status_code == 303 and "error=" in response.headers["location"]
    assert not db.get_monitors()


def test_watch_keeps_running_and_can_be_stopped(client, db):
    response = client.post("/watches", data=watch_form("demo-fully-booked", "Demo Fully Booked", days=1))
    assert "Watching+continuously" in response.headers["location"]
    group = db.get_active_monitors()[0].watch_group_id
    feed = client.get(f"/api/watch-groups/{group}/availability").json()
    assert feed["status"] == "watching" and feed["slots"] == [] and feed["checked_at"]

    assert client.post(f"/watch-groups/{group}/cancel").status_code == 303
    assert not db.get_active_monitors()
    assert client.get(f"/api/watch-groups/{group}/availability").json()["status"] == "inactive"
    assert "STOPPED" in client.get("/").text


def test_settings_actions(client, db):
    bad = client.post("/settings/diner-profile", data={"first_name": "A", "last_name": "B", "email": "x", "phone": "1"})
    assert "error=" in bad.headers["location"]
    ok = client.post("/settings/diner-profile", data={
        "first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com", "phone": "212 555 0100"})
    assert "message=" in ok.headers["location"] and db.get_diner_profile().first_name == "Ada"
    assert "must+start+with+https" in client.post(
        "/settings/notifications", data={"url": "http://insecure"}).headers["location"]


def test_login_is_required_and_throttled(db, daemon):
    app = create_app(db, daemon)
    with TestClient(app, follow_redirects=False) as c:
        assert c.get("/").headers["location"] == "/login"
        assert c.get("/api/venues/search?q=demo").status_code == 401
        assert c.get("/health").status_code == 200
        for _ in range(8):
            assert c.post("/login", data={"password": "wrong"}).headers["location"] == "/login?bad=1"
        assert c.post("/login", data={"password": "test-password"}).headers["location"] == "/login?locked=1"
