"""Drop sniper and Resy provider against a fake Resy API."""
from datetime import time, timedelta

import httpx

from app_time import now_local_naive
from providers.registry import ProviderRegistry
from providers.resy_provider import ResyProvider
from resy.client import ResyClient
from scheduler.daemon import SchedulerDaemon
from storage.models import MonitorStatus, ReservationStatus


class FakeResy:
    def __init__(self, day, open_after=0, conflict=False):
        self.day, self.open_after, self.conflict = day, open_after, conflict
        self.calls = []

    def __call__(self, request):
        path = request.url.path
        self.calls.append(path)
        if path == "/2/user":
            return httpx.Response(200, json={"first_name": "Ada"})
        if path == "/4/find":
            finds = self.calls.count("/4/find")
            slots = [] if finds <= self.open_after else [
                {"config": {"id": i, "token": f"rgs://{clock}", "type": "Dining Room"},
                 "date": {"start": f"{self.day} {clock}:00"}}
                for i, clock in enumerate(["17:00", "19:15", "20:00", "22:30"])
            ]
            return httpx.Response(200, json={"results": {"venues": [{"slots": slots}]}})
        if path == "/3/details":
            return httpx.Response(201, json={"book_token": {"value": "bt"}, "user": {"payment_methods": [{"id": 9}]}})
        if path == "/3/book":
            if self.conflict:
                return httpx.Response(412, json={"venue": {"name": "Resy Place"}, "specs": {"day": self.day}})
            return httpx.Response(201, json={"resy_token": "resy-tok-1", "reservation_id": 77})
        return httpx.Response(404)


def install(monkeypatch, fake):
    ResyClient.clear_cooldown()
    ResyClient._last_request_monotonic = 0.0
    monkeypatch.setattr(
        ResyClient, "client",
        property(lambda self: httpx.Client(transport=httpx.MockTransport(fake), base_url="https://resy.test")),
    )


def setup_resy_watch(db, day, days=2):
    db.save_credentials(api_key="k", auth_token="t", email="ada@example.com")
    restaurant = db.add_restaurant(
        venue_id=4242, name="Resy Place", release_time=time(9, 0), days_in_advance=14,
        release_verified=True, provider="resy", provider_venue_id="4242",
    )
    for offset in range(days):
        db.add_monitor(
            restaurant_id=restaurant.id, target_date=day + timedelta(days=offset), party_size=2,
            preferred_time="19:30", time_window=90, watch_group_id="rg", time_start="18:00", time_end="21:00",
        )
    return restaurant


def test_drop_snipe_books_closest_time_and_finishes_the_watch(db, monkeypatch):
    day = now_local_naive().date() + timedelta(days=14)
    fake = FakeResy(day.isoformat(), open_after=2)
    install(monkeypatch, fake)
    monkeypatch.setattr("scheduler.sniper.POLL_INTERVAL_SECONDS", 0.01)
    restaurant = setup_resy_watch(db, day)
    daemon = SchedulerDaemon(db, ProviderRegistry(db, [ResyProvider(db)]))

    reservation = db.schedule_reservation(
        restaurant_id=restaurant.id, target_date=day, party_size=2, snipe_at=now_local_naive(),
        preferred_times=[{"time": "19:30", "window_minutes": 90}], watch_group_id="rg",
    )
    other = db.schedule_reservation(
        restaurant_id=restaurant.id, target_date=day + timedelta(days=1), party_size=2,
        snipe_at=now_local_naive() + timedelta(days=1),
        preferred_times=[{"time": "19:30", "window_minutes": 90}], watch_group_id="rg",
    )
    daemon._execute_snipe(reservation.id)

    assert fake.calls.count("/4/find") == 3  # polled fresh each time, no stale cache
    assert fake.calls.count("/3/book") == 1
    done = {r.id: r for r in db.get_scheduled_reservations()}
    assert done[reservation.id].status == ReservationStatus.SUCCESS
    assert done[reservation.id].booked_time.endswith("19:15:00")  # closest to 7:30, not 5:00 or 10:30
    assert done[other.id].status == ReservationStatus.CANCELLED
    rows = db.get_group_monitors("rg")
    assert [m.status for m in rows] == [MonitorStatus.SUCCESS, MonitorStatus.CANCELLED]
    assert rows[0].booked_time == "19:15"
    assert len([h for h in db.get_history() if h.success]) == 1


def test_resy_watch_path_and_existing_reservation_conflict(db, monkeypatch):
    day = now_local_naive().date() + timedelta(days=3)
    fake = FakeResy(day.isoformat(), conflict=True)
    install(monkeypatch, fake)
    setup_resy_watch(db, day)
    daemon = SchedulerDaemon(db, ProviderRegistry(db, [ResyProvider(db)]))
    first, second = db.get_group_monitors("rg")

    assert daemon._check_monitor(first.id) == "stopped"
    assert db.get_monitor(first.id).status == MonitorStatus.CANCELLED
    assert "already have a reservation" in db.get_monitor(first.id).status_note
    assert db.get_monitor(second.id).status == MonitorStatus.ACTIVE


def test_resy_paused_switch_blocks_every_request(db, monkeypatch):
    day = now_local_naive().date() + timedelta(days=3)
    fake = FakeResy(day.isoformat())
    install(monkeypatch, fake)
    setup_resy_watch(db, day, days=1)
    resy = ResyProvider(db)
    daemon = SchedulerDaemon(db, ProviderRegistry(db, [resy]))

    resy.set_enabled(False)
    daemon._poll_monitors()
    assert fake.calls == []
    assert "switched off" in daemon.get_watch_group_availability("rg")["errors"][0]

    resy.set_enabled(True)
    daemon._poll_monitors()
    assert "/3/book" in fake.calls
    assert db.get_group_monitors("rg")[0].status == MonitorStatus.SUCCESS
