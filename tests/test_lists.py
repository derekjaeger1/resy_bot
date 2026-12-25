"""Restaurant lists and the "who has a table at this time" check."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app_time import now_local_naive
from web.app import create_app


@pytest.fixture
def client(db, daemon):
    app = create_app(db, daemon, require_login=False)
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


VENUES = {
    "demo-bistro": "Demo Bistro",
    "demo-fully-booked": "Demo Fully Booked",
    "demo-card-required": "Demo Card Required",
}


def make_list(client, name="Short list", venues=VENUES):
    response = client.post("/lists", data={"name": name})
    assert response.status_code == 303
    path = response.headers["location"]
    for venue, label in venues.items():
        added = client.post(f"{path}/restaurants", data={
            "provider": "demo", "provider_venue_id": venue, "restaurant_name": label,
        })
        assert added.status_code == 303 and "Added" in added.headers["location"]
    return int(path.rsplit("/", 1)[1])


def day(offset=3):
    return (now_local_naive().date() + timedelta(days=offset)).isoformat()


def test_create_list_add_remove_and_delete(client, db):
    list_id = make_list(client)
    assert [r.name for r in db.get_list_restaurants(list_id)] == sorted(VENUES.values())
    page = client.get(f"/lists/{list_id}").text
    assert "Short list" in page and "Demo Bistro" in page
    assert "3 restaurants" in client.get("/lists").text

    again = client.post(f"/lists/{list_id}/restaurants", data={
        "provider": "demo", "provider_venue_id": "demo-bistro", "restaurant_name": "Demo Bistro",
    })
    assert "already+on+this+list" in again.headers["location"]
    assert len(db.get_list_restaurants(list_id)) == 3

    bistro = db.get_restaurant_by_provider("demo", "demo-bistro")
    client.post(f"/lists/{list_id}/restaurants/{bistro.id}/remove")
    assert len(db.get_list_restaurants(list_id)) == 2
    by_id = client.post(f"/lists/{list_id}/restaurants", data={"restaurant_id": str(bistro.id)})
    assert "Added" in by_id.headers["location"]

    client.post(f"/lists/{list_id}/delete")
    assert db.get_lists() == [] and db.get_restaurant(bistro.id) is not None


def test_list_name_rules(client, db):
    assert "error=" in client.post("/lists", data={"name": "   "}).headers["location"]
    make_list(client, venues={})
    assert "already" in client.post("/lists", data={"name": "short LIST"}).headers["location"]
    assert "error=" in client.post("/lists/1/restaurants", data={}).headers["location"]
    assert client.get("/lists/999").status_code == 303


def test_availability_at_a_time_across_the_list(client, db):
    list_id = make_list(client)
    results = {}
    for restaurant in db.get_list_restaurants(list_id):
        results[restaurant.provider_venue_id] = client.get(
            f"/api/restaurants/{restaurant.id}/availability",
            params={"date": day(), "time": "17:30", "party": 2, "flex": 30},
        ).json()

    bistro = results["demo-bistro"]
    assert bistro["status"] == "ok" and bistro["exact"] is True
    assert bistro["slots"][0]["time"] == "17:30" and bistro["slots"][0]["label"] == "5:30 PM"
    assert {s["time"] for s in bistro["slots"]} == {"17:00", "17:30", "18:00"}
    assert results["demo-fully-booked"] == {"status": "ok", "exact": False, "slots": [], "day_total": 0}
    assert any(s["needs_card"] for s in results["demo-card-required"]["slots"])


def test_exact_only_and_off_grid_times(client, db):
    list_id = make_list(client, venues={"demo-bistro": "Demo Bistro"})
    rid = db.get_list_restaurants(list_id)[0].id
    url = f"/api/restaurants/{rid}/availability"
    exact = client.get(url, params={"date": day(), "time": "19:00", "flex": 0}).json()
    assert [s["time"] for s in exact["slots"]] == ["19:00"]
    off = client.get(url, params={"date": day(), "time": "19:10", "flex": 0}).json()
    assert off["slots"] == [] and off["exact"] is False and off["day_total"] > 0
    near = client.get(url, params={"date": day(), "time": "19:10", "flex": 30}).json()
    assert near["exact"] is False and near["slots"][0]["time"] == "19:00"


def test_bad_lookups_are_rejected(client, db):
    list_id = make_list(client, venues={"demo-bistro": "Demo Bistro"})
    rid = db.get_list_restaurants(list_id)[0].id
    url = f"/api/restaurants/{rid}/availability"
    assert client.get(url, params={"date": "nope", "time": "19:00"}).status_code == 400
    assert client.get(url, params={"date": day(), "time": "25:99"}).status_code == 400
    assert client.get(url, params={"date": day(-1), "time": "19:00"}).status_code == 400
    assert client.get("/api/restaurants/999/availability", params={"date": day(), "time": "19:00"}).status_code == 404


def test_paused_provider_is_reported_per_restaurant(client, db, sim):
    list_id = make_list(client, venues={"demo-bistro": "Demo Bistro"})
    rid = db.get_list_restaurants(list_id)[0].id
    sim.get_availability = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called"))
    sim.status = lambda: type("S", (), {"ready": False, "detail": "Paused for now.", "summary": "Paused"})()
    data = client.get(f"/api/restaurants/{rid}/availability", params={"date": day(), "time": "19:00"}).json()
    assert data["status"] == "error" and "Paused for now." in data["message"]


def test_book_a_slot_from_the_list(client, db, sim):
    list_id = make_list(client, venues={"demo-bistro": "Demo Bistro", "demo-card-required": "Demo Card Required"})
    by_venue = {r.provider_venue_id: r.id for r in db.get_list_restaurants(list_id)}
    back = f"/lists/{list_id}?date={day()}&time=17:30"

    booked = client.post(f"/restaurants/{by_venue['demo-bistro']}/book",
                         data={"date": day(), "time": "17:30", "party": 2, "back": back})
    assert booked.headers["location"].startswith("/?message=Booked")
    assert sim.book_calls == 1
    assert len(sim.list_reservations()) == 1
    assert "5:30 PM" in client.get("/").text

    gone = client.post(f"/restaurants/{by_venue['demo-bistro']}/book",
                       data={"date": day(), "time": "03:00", "party": 2, "back": back})
    assert gone.headers["location"].startswith(back + "&error=")
    assert sim.book_calls == 1

    card = client.post(f"/restaurants/{by_venue['demo-card-required']}/book",
                       data={"date": day(), "time": "19:00", "party": 2, "back": "https://evil.example"})
    assert card.headers["location"].startswith("/lists?error=")
    assert len(sim.list_reservations()) == 1


def test_deleting_a_restaurant_removes_it_from_lists(client, db):
    list_id = make_list(client, venues={"demo-bistro": "Demo Bistro"})
    rid = db.get_list_restaurants(list_id)[0].id
    db.delete_restaurant(rid)
    assert db.get_list_restaurants(list_id) == []
