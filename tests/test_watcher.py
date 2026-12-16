"""The watch lifecycle, end to end, against the offline demo provider."""
import threading
from datetime import datetime, time

from providers.base import BookingUnverified, ExistingReservation
from storage.models import MonitorStatus, ReleasePattern, ReservationStatus


def statuses(db, group="g1"):
    return [m.status for m in db.get_group_monitors(group)]


def test_books_once_and_closes_the_rest_of_the_watch(db, daemon, sim, make_watch, tomorrow):
    make_watch(start=tomorrow, days=3)
    result = daemon.check_watch_group_now("g1")

    assert result["status"] == "booked"
    assert result["time"] == "19:30"  # closest to the middle of 6-9 PM
    assert statuses(db) == [MonitorStatus.SUCCESS, MonitorStatus.CANCELLED, MonitorStatus.CANCELLED]
    assert sim.book_calls == 1
    history = db.get_history()
    assert len(history) == 1 and history[0].success and history[0].provider == "demo"
    assert history[0].provider_confirmation.startswith("DEMO-")

    # Later ticks must never book again.
    daemon._poll_monitors()
    assert sim.book_calls == 1


def test_keeps_watching_until_a_table_appears(db, daemon, sim, make_watch, tomorrow):
    _, [monitor] = make_watch("demo-hard-to-get", start=tomorrow)
    assert daemon._check_monitor(monitor.id) == "none"
    assert daemon._check_monitor(monitor.id) == "none"
    assert daemon._check_monitor(monitor.id) == "booked"
    assert db.get_monitor(monitor.id).check_count == 3


def test_card_required_table_is_handed_to_the_user_not_booked(db, daemon, make_watch, tomorrow):
    _, [monitor] = make_watch("demo-card-required", start=tomorrow)
    assert daemon._check_monitor(monitor.id) == "action"
    assert db.get_monitor(monitor.id).status == MonitorStatus.ACTIVE
    feed = daemon.get_watch_group_availability("g1")
    assert "needs you" in feed["errors"][0]
    assert feed["action_url"] == "https://example.com/demo-checkout"
    assert not db.get_history()


def test_tries_the_next_table_when_the_first_is_taken(db, daemon, sim, make_watch, tomorrow):
    _, [monitor] = make_watch("demo-contested", start=tomorrow)
    assert daemon._check_monitor(monitor.id) == "booked"
    assert sim.book_calls == 2
    assert db.get_monitor(monitor.id).booked_time in {"19:00", "20:00"}


def test_never_books_outside_the_window(db, daemon, sim, make_watch, tomorrow):
    _, [monitor] = make_watch(start=tomorrow, time_start="22:15", time_end="23:45")
    assert daemon._check_monitor(monitor.id) == "none"
    assert sim.book_calls == 0


def test_concurrent_checks_cannot_double_book(db, daemon, sim, make_watch, tomorrow):
    _, monitors = make_watch(start=tomorrow, days=6)
    threads = [threading.Thread(target=daemon._check_monitor, args=(m.id,)) for m in monitors]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sim.book_calls == 1
    assert statuses(db).count(MonitorStatus.SUCCESS) == 1
    assert len(sim.list_reservations()) == 1


def test_unconfirmed_booking_stops_the_watch_instead_of_retrying(db, daemon, sim, make_watch, tomorrow, monkeypatch):
    make_watch(start=tomorrow, days=2)

    def unverified(*args, **kwargs):
        sim.book_calls += 1
        raise BookingUnverified("No confirmation appeared.")

    monkeypatch.setattr(sim, "book", unverified)
    daemon.check_watch_group_now("g1")
    daemon._poll_monitors()
    assert sim.book_calls == 1
    assert set(statuses(db)) == {MonitorStatus.CANCELLED}
    assert "not confirmed" in db.get_group_monitors("g1")[0].status_note
    assert db.get_history()[0].success is False


def test_existing_reservation_stops_only_that_date(db, daemon, sim, make_watch, tomorrow, monkeypatch):
    _, monitors = make_watch(start=tomorrow, days=2)
    monkeypatch.setattr(
        sim, "book", lambda *a, **k: (_ for _ in ()).throw(ExistingReservation("Already booked there."))
    )
    assert daemon._check_monitor(monitors[0].id) == "stopped"
    assert statuses(db) == [MonitorStatus.CANCELLED, MonitorStatus.ACTIVE]


def test_poll_tick_respects_per_provider_cap_and_rotates(db, daemon, sim, make_watch, tomorrow):
    sim.max_checks_per_tick = 2
    _, monitors = make_watch("demo-fully-booked", start=tomorrow, days=5)
    daemon._poll_monitors()
    checked = [m.id for m in db.get_group_monitors("g1") if m.check_count]
    assert len(checked) == 2
    for m in db.get_group_monitors("g1"):  # make every date due again
        with db.get_session() as s:
            row = s.get(type(m), m.id)
            if row.last_checked:
                row.last_checked = datetime(2000, 1, 1)
            s.commit()
    daemon._poll_monitors()
    assert sum(1 for m in db.get_group_monitors("g1") if m.check_count) == 4


def test_snipe_time_daily_and_weekly(db):
    restaurant = db.add_restaurant(venue_id=1, name="R", release_time=time(9, 0), days_in_advance=14)
    target = datetime(2026, 12, 25).date()  # a Friday
    assert db.calculate_snipe_time(restaurant, target) == datetime(2026, 12, 11, 9, 0)

    weekly = db.update_restaurant(
        restaurant.id, release_pattern=ReleasePattern.WEEKLY, release_day_of_week=0
    )
    # The horizon lands on Fri Dec 11; the Monday release on or before it is Dec 7.
    assert db.calculate_snipe_time(weekly, target) == datetime(2026, 12, 7, 9, 0)


def test_drop_snipes_arm_once_and_cancel_when_the_watch_books(db, daemon, sim, tomorrow):
    from datetime import timedelta

    far = tomorrow + timedelta(days=40)
    restaurant = db.add_restaurant(
        venue_id=4242, name="Resy Place", release_time=time(9, 0), days_in_advance=14,
        release_verified=True, provider="resy", provider_venue_id="4242",
    )
    for offset in range(2):
        db.add_monitor(
            restaurant_id=restaurant.id, target_date=far + timedelta(days=offset), party_size=2,
            preferred_time="19:30", time_window=90, watch_group_id="rg", time_start="18:00", time_end="21:00",
        )
    assert daemon.arm_drop_jobs(restaurant.id) == 2
    assert daemon.arm_drop_jobs(restaurant.id) == 0  # idempotent
    pending = db.get_pending_reservations()
    assert {r.watch_group_id for r in pending} == {"rg"}
    assert pending[0].snipe_at == datetime.combine(far - timedelta(days=14), time(9, 0))

    monitor = db.get_group_monitors("rg")[0]
    daemon._cancel_group_snipes(monitor, "done")
    assert not db.get_pending_reservations()
    assert all(r.status == ReservationStatus.CANCELLED for r in db.get_scheduled_reservations())
