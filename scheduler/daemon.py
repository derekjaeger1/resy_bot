"""Background scheduler: the continuous watcher and verified drop snipes."""

from __future__ import annotations

import logging
import signal
import sys
import threading
from datetime import datetime, timedelta
from typing import Callable, Optional

from apscheduler.events import EVENT_JOB_ERROR
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

import notifications
from app_time import now_local_naive
from config import (
    APP_TIMEZONE,
    MAX_BOOKING_ATTEMPTS_PER_CHECK,
    MONITOR_FAR_INTERVAL_SECONDS,
    MONITOR_NEAR_INTERVAL_SECONDS,
    MONITOR_POLL_TICK_SECONDS,
    MONITOR_WEEK_INTERVAL_SECONDS,
    SNIPE_EARLY_WAKE_SECONDS,
)
from providers.base import (
    BookingUnverified,
    Diner,
    ExistingReservation,
    ProviderActionRequired,
    ProviderError,
    ProviderUnavailable,
    ReservationProvider,
    SlotUnavailable,
)
from providers.registry import ProviderRegistry
from release_rules import resolve_release_rule
from storage.database import Database
from storage.models import (
    MonitorStatus,
    ReleasePattern,
    ReservationStatus,
    ScheduledReservation,
)

from .sniper import ReservationSniper, SnipeResult

logger = logging.getLogger(__name__)

MANUAL_RULE_SOURCE = "manual"


def _clock(value: datetime) -> str:
    return value.strftime("%I:%M %p").lstrip("0")


class SchedulerDaemon:
    """Runs the watcher loop and the scheduled drop snipes."""

    def __init__(
        self,
        db: Database,
        providers: Optional[ProviderRegistry] = None,
        on_snipe_complete: Optional[Callable[[ScheduledReservation, SnipeResult], None]] = None,
    ):
        self.db = db
        self.providers = providers or ProviderRegistry(db)
        self.on_snipe_complete = on_snipe_complete
        self.scheduler = BackgroundScheduler(timezone=APP_TIMEZONE)
        self._running = False
        # monitor_id -> {checked_at, slots, error, action_url}. The dashboard
        # reads this; reading it never contacts a provider.
        self._availability_cache: dict[int, dict] = {}
        # One lock per watch so the watcher, an immediate check and a drop
        # snipe can never book the same watch twice.
        self._group_locks: dict[str, threading.Lock] = {}
        self._group_locks_guard = threading.Lock()

        self.scheduler.add_listener(self._on_job_error, EVENT_JOB_ERROR)

    # ------------------------------------------------------------ lifecycle

    def _on_job_error(self, event) -> None:
        logger.error("Job %s failed: %s", event.job_id, event.exception)

    def start(self) -> None:
        if self._running:
            return
        self.reconcile_drop_jobs()
        self.load_pending_jobs()
        self.scheduler.start()
        self._running = True
        self.start_monitor_polling()
        # Slow, network-bound housekeeping runs after startup so the web
        # server (and its health check) is never held up by it.
        self.scheduler.add_job(
            self.refresh_release_rules,
            trigger=DateTrigger(run_date=now_local_naive() + timedelta(seconds=20)),
            id="release_rules_refresh",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._housekeeping,
            trigger=IntervalTrigger(hours=12),
            id="housekeeping",
            replace_existing=True,
        )
        logger.info("Scheduler daemon started")

    def stop(self) -> None:
        if not self._running:
            return
        self.scheduler.shutdown(wait=False)
        self._running = False
        self.providers.close()
        logger.info("Scheduler daemon stopped")

    def is_running(self) -> bool:
        return self._running

    def get_scheduled_jobs(self) -> list:
        return self.scheduler.get_jobs()

    def _housekeeping(self) -> None:
        removed = self.db.clear_old_snipe_logs(days=14)
        if removed:
            logger.info("Removed %d old snipe log rows", removed)

    # ------------------------------------------------------------ helpers

    def _lock_for(self, monitor) -> threading.Lock:
        key = getattr(monitor, "watch_group_id", None) or f"monitor-{monitor.id}"
        with self._group_locks_guard:
            lock = self._group_locks.get(key)
            if lock is None:
                lock = self._group_locks[key] = threading.Lock()
            return lock

    def _provider_for(self, restaurant) -> Optional[ReservationProvider]:
        return self.providers.get(getattr(restaurant, "provider", None) or "resy")

    def _diner(self) -> Optional[Diner]:
        profile = self.db.get_diner_profile()
        if not profile:
            return None
        return Diner(
            first_name=profile.first_name,
            last_name=profile.last_name,
            email=profile.email,
            phone=profile.phone,
        )

    @staticmethod
    def _window(monitor) -> tuple[int, int]:
        """The watch's acceptable time range in minutes after midnight."""
        try:
            if monitor.time_start and monitor.time_end:
                start = datetime.strptime(monitor.time_start, "%H:%M")
                end = datetime.strptime(monitor.time_end, "%H:%M")
                return start.hour * 60 + start.minute, end.hour * 60 + end.minute
        except ValueError:
            pass
        center = datetime.strptime(monitor.preferred_time or "19:00", "%H:%M")
        minutes = center.hour * 60 + center.minute
        window = int(monitor.time_window or 0)
        return minutes - window, minutes + window

    def _matching_slots(self, monitor, slots: list) -> list:
        """Slots on the watch's date, inside its window, best choice first."""
        start, end = self._window(monitor)
        center = (start + end) // 2
        now = now_local_naive()
        wanted_type = (monitor.table_type or "").lower()
        matches = []
        for slot in slots:
            when = slot.date_time
            if when.date() != monitor.target_date or when <= now:
                continue
            minutes = when.hour * 60 + when.minute
            if not (start <= minutes <= end):
                continue
            if wanted_type and slot.table_type and wanted_type not in slot.table_type.lower():
                continue
            matches.append(slot)
        # Closest to the middle of the window first; earlier wins a tie.
        matches.sort(
            key=lambda s: (abs(s.date_time.hour * 60 + s.date_time.minute - center), s.date_time)
        )
        return matches

    def _cache_monitor_availability(
        self,
        monitor,
        matching_slots: list,
        error: Optional[str] = None,
        action_url: Optional[str] = None,
    ) -> None:
        self._availability_cache[monitor.id] = {
            "checked_at": now_local_naive(),
            "error": error,
            "action_url": action_url,
            "slots": [
                {
                    "date": monitor.target_date.isoformat(),
                    "time": slot.date_time.strftime("%H:%M"),
                    "type": slot.table_type or slot.dining_area_name,
                }
                for slot in sorted(matching_slots, key=lambda s: s.date_time)
            ],
        }

    # ------------------------------------------------------------ watcher

    def _poll_monitors(self) -> None:
        """One watcher tick: check every watch date that is due."""
        expired = self.db.expire_old_monitors()
        if expired:
            logger.info("Expired %d watch dates that have passed", expired)

        monitors = self.db.get_active_monitors()
        if not monitors:
            return
        # Least recently checked first, so a per-tick cap rotates fairly.
        monitors.sort(key=lambda m: m.last_checked or datetime.min)

        now = now_local_naive()
        today = now.date()
        restaurants = {r.id: r for r in self.db.get_restaurants()}
        checked_per_provider: dict[str, int] = {}
        stopped: dict[str, str] = {}

        for monitor in monitors:
            restaurant = restaurants.get(monitor.restaurant_id)
            if not restaurant:
                continue
            provider = self._provider_for(restaurant)
            if provider is None:
                self._cache_monitor_availability(
                    monitor, [], error=f"{restaurant.provider} is not available in this app."
                )
                continue

            days_away = (monitor.target_date - today).days
            if days_away <= 1:
                interval = MONITOR_NEAR_INTERVAL_SECONDS
            elif days_away <= 7:
                interval = MONITOR_WEEK_INTERVAL_SECONDS
            else:
                interval = MONITOR_FAR_INTERVAL_SECONDS
            interval = max(interval, provider.min_check_interval)
            if monitor.last_checked and (now - monitor.last_checked).total_seconds() < interval:
                continue

            if provider.name in stopped:
                self._cache_monitor_availability(monitor, [], error=stopped[provider.name])
                continue

            status = provider.status()
            if not status.ready:
                stopped[provider.name] = f"{provider.label}: {status.detail or status.summary}"
                self._cache_monitor_availability(monitor, [], error=stopped[provider.name])
                continue

            cap = provider.max_checks_per_tick
            if cap is not None and checked_per_provider.get(provider.name, 0) >= cap:
                continue  # picked up next tick; it is now the least recently checked
            checked_per_provider[provider.name] = checked_per_provider.get(provider.name, 0) + 1

            try:
                self._check_monitor(monitor.id, blocking=False)
            except ProviderUnavailable as exc:
                stopped[provider.name] = f"{provider.label}: {exc}"
                logger.warning("%s unavailable; skipping its watches this tick: %s", provider.label, exc)
            except Exception:
                logger.exception("Unexpected error checking watch date %s", monitor.id)

    def _check_monitor(self, monitor_id: int, *, blocking: bool = True) -> str:
        """Check one watch date and book if a qualifying table exists.

        Returns one of: booked, none, action, error, stopped, busy, inactive.
        Raises ProviderUnavailable when the provider cannot be used at all.
        """
        monitor = self.db.get_monitor(monitor_id)
        if not monitor or monitor.status != MonitorStatus.ACTIVE:
            return "inactive"
        lock = self._lock_for(monitor)
        if not lock.acquire(blocking=blocking, timeout=45 if blocking else -1):
            return "busy"
        try:
            return self._check_monitor_locked(monitor_id)
        finally:
            lock.release()

    def _check_monitor_locked(self, monitor_id: int) -> str:
        # Re-read under the lock: a sibling date may have booked meanwhile.
        monitor = self.db.get_monitor(monitor_id)
        if not monitor or monitor.status != MonitorStatus.ACTIVE:
            return "inactive"
        restaurant = self.db.get_restaurant(monitor.restaurant_id)
        if not restaurant:
            return "error"
        provider = self._provider_for(restaurant)
        if provider is None:
            self._cache_monitor_availability(monitor, [], error="Unsupported reservation provider.")
            return "error"

        self.db.update_monitor_checked(monitor.id)
        try:
            slots = provider.get_availability(
                restaurant,
                monitor.target_date,
                monitor.party_size,
                pivot_time=monitor.preferred_time or "19:00",
            )
        except ProviderUnavailable as exc:
            self._cache_monitor_availability(monitor, [], error=f"{provider.label}: {exc}")
            raise
        except ProviderError as exc:
            self._cache_monitor_availability(monitor, [], error=str(exc))
            return "error"

        matching = self._matching_slots(monitor, slots)
        self._cache_monitor_availability(monitor, matching)
        if not matching:
            return "none"

        diner = self._diner()
        last_error: Optional[str] = None
        for slot in matching[:MAX_BOOKING_ATTEMPTS_PER_CHECK]:
            label = _clock(slot.date_time)
            logger.info(
                "Match: %s on %s at %s via %s; booking",
                restaurant.name, monitor.target_date, label, provider.label,
            )
            try:
                result = provider.book(restaurant, slot, diner)
            except SlotUnavailable as exc:
                last_error = str(exc)
                continue
            except ExistingReservation as exc:
                # The account already holds a table there that day, so this
                # date can never book. Stop just this date.
                self.db.cancel_monitor(monitor.id, note=str(exc))
                self._cache_monitor_availability(monitor, [], error=str(exc))
                return "stopped"
            except ProviderActionRequired as exc:
                url = exc.action_url or provider.booking_url(
                    restaurant, monitor.target_date, slot.date_time.strftime("%H:%M"), monitor.party_size
                )
                message = f"Table open at {label}, but it needs you: {exc}"
                self._cache_monitor_availability(monitor, matching, error=message, action_url=url)
                notifications.send(
                    self.db,
                    f"Table open: {restaurant.name}",
                    f"{monitor.target_date.strftime('%a %b %d')} at {label} for {monitor.party_size}. {exc}",
                    url=url,
                    dedupe_key=f"action:{monitor.id}",
                )
                return "action"
            except BookingUnverified as exc:
                self._stop_group_unverified(monitor, restaurant, provider, slot, exc)
                return "stopped"
            except ProviderUnavailable as exc:
                self._cache_monitor_availability(monitor, matching, error=f"{provider.label}: {exc}")
                raise
            except ProviderError as exc:
                self._cache_monitor_availability(
                    monitor, matching, error=f"Booking attempt failed: {exc}"
                )
                return "error"
            else:
                self._finalize_monitor_success(monitor, restaurant, provider, result, slot)
                return "booked"

        self._cache_monitor_availability(
            monitor, [], error=f"Tables appeared but were taken first ({last_error or 'gone'})."
        )
        return "none"

    def _stop_group_unverified(self, monitor, restaurant, provider, slot, exc) -> None:
        """A booking was submitted without confirmation: stop, never retry."""
        note = (
            f"A booking for {_clock(slot.date_time)} on "
            f"{monitor.target_date.strftime('%b %d')} was submitted but not confirmed. {exc}"
        )
        for row in self._group_rows(monitor):
            if row.status == MonitorStatus.ACTIVE:
                self.db.cancel_monitor(row.id, note=note)
        self._cancel_group_snipes(monitor, "Stopped: an earlier booking could not be confirmed")
        self.db.add_history(
            restaurant_name=restaurant.name,
            venue_id=restaurant.venue_id,
            target_date=monitor.target_date,
            party_size=monitor.party_size,
            success=False,
            booked_time=slot.date_time.strftime("%H:%M"),
            error_message=note,
            provider=provider.name,
            manage_reservation_url=getattr(exc, "action_url", None),
        )
        notifications.send(
            self.db,
            f"Check your booking: {restaurant.name}",
            note,
            url=getattr(exc, "action_url", None),
        )
        logger.warning("Unverified booking for watch date %s: %s", monitor.id, exc)

    def _group_rows(self, monitor) -> list:
        group_id = getattr(monitor, "watch_group_id", None)
        if not group_id:
            return [monitor]
        return self.db.get_group_monitors(group_id) or [monitor]

    def _cancel_group_snipes(self, monitor, reason: str) -> None:
        """Cancel pending drop attempts that belong to this watch."""
        rows = self._group_rows(monitor)
        dates = {m.target_date for m in rows}
        group_id = getattr(monitor, "watch_group_id", None)
        for reservation in self.db.get_pending_reservations():
            same_group = group_id and reservation.watch_group_id == group_id
            legacy_match = (
                not reservation.watch_group_id
                and reservation.restaurant_id == monitor.restaurant_id
                and reservation.party_size == monitor.party_size
                and reservation.target_date in dates
            )
            if same_group or legacy_match:
                self.db.update_reservation_status(
                    reservation.id, ReservationStatus.CANCELLED, result_message=reason
                )
                self.cancel_job(reservation.id)

    def _finalize_monitor_success(self, monitor, restaurant, provider, result, slot=None) -> None:
        """Mark the winning date booked and close the rest of the watch."""
        when = result.date_time or (slot.date_time if slot else None)
        booked_time = when.strftime("%H:%M") if when else ""
        confirmation = result.confirmation_number or ""
        self.db.update_monitor_success(
            monitor.id, booked_time=booked_time, resy_token=confirmation or None
        )
        for sibling in self._group_rows(monitor):
            if sibling.id != monitor.id and sibling.status == MonitorStatus.ACTIVE:
                self.db.cancel_monitor(sibling.id, note="Another date in this watch was booked.")
        self._cancel_group_snipes(monitor, "Cancelled automatically because this watch already booked")

        self.db.add_history(
            restaurant_name=restaurant.name,
            venue_id=restaurant.venue_id,
            target_date=monitor.target_date,
            party_size=monitor.party_size,
            success=True,
            booked_time=booked_time,
            resy_token=confirmation if provider.name == "resy" else None,
            provider=provider.name,
            provider_confirmation=confirmation or None,
            manage_reservation_url=result.manage_reservation_url,
        )
        label = _clock(when) if when else booked_time
        notifications.send(
            self.db,
            f"Booked: {restaurant.name}",
            f"{monitor.target_date.strftime('%a %b %d')} at {label} for {monitor.party_size}.",
            url=result.manage_reservation_url,
        )
        logger.info(
            "BOOKED %s on %s at %s via %s", restaurant.name, monitor.target_date, label, provider.label
        )

    # ------------------------------------------------------------ dashboard feeds

    def get_watch_group_availability(self, group_id: str) -> dict:
        """Cached results from the watcher; never contacts a provider."""
        monitors = [m for m in self.db.get_group_monitors(group_id) if m.status == MonitorStatus.ACTIVE]
        slots: dict[tuple, dict] = {}
        checked, errors, action_url = [], [], None
        for monitor in monitors:
            cached = self._availability_cache.get(monitor.id)
            if not cached:
                continue
            if cached.get("checked_at"):
                checked.append(cached["checked_at"])
            if cached.get("error") and cached["error"] not in errors:
                errors.append(cached["error"])
            action_url = action_url or cached.get("action_url")
            for slot in cached.get("slots") or []:
                slots[(slot.get("date"), slot.get("time"), slot.get("type"))] = slot
        return {
            "slots": sorted(slots.values(), key=lambda s: (s.get("date") or "", s.get("time") or "")),
            "checked_at": max(checked) if checked else None,
            "errors": errors,
            "action_url": action_url,
        }

    def check_watch_group_now(self, group_id: str) -> dict:
        """Check a watch immediately (used right after it is created)."""
        monitors = [m for m in self.db.get_group_monitors(group_id) if m.status == MonitorStatus.ACTIVE]
        if not monitors:
            return {"status": "error", "message": "Watch could not be loaded."}
        restaurant = self.db.get_restaurant(monitors[0].restaurant_id)
        provider = self._provider_for(restaurant) if restaurant else None
        if provider is None:
            return {"status": "error", "message": "Restaurant could not be loaded."}

        status = provider.status()
        if not status.ready:
            return {
                "status": "error",
                "provider": provider.name,
                "message": f"{provider.label}: {status.detail or status.summary}",
            }

        outcome = "watching"
        cap = provider.max_checks_per_tick or len(monitors)
        for monitor in monitors[:cap]:
            try:
                result = self._check_monitor(monitor.id)
            except ProviderUnavailable as exc:
                return {"status": "error", "provider": provider.name, "message": f"{provider.label}: {exc}"}
            if result == "booked":
                booked = self.db.get_monitor(monitor.id)
                return {
                    "status": "booked",
                    "date": booked.target_date.isoformat(),
                    "time": booked.booked_time,
                    "provider": provider.name,
                }
            if result == "action":
                outcome = "action"
            if result == "stopped":
                break
        return {"status": outcome, "provider": provider.name}

    def poll_monitors_now(self) -> None:
        """Queue an immediate watcher tick without blocking the caller."""
        if not self._running:
            return
        self.scheduler.add_job(
            self._poll_monitors,
            trigger=DateTrigger(run_date=now_local_naive() + timedelta(seconds=1)),
            id=f"monitor_now_{int(now_local_naive().timestamp() * 1000)}",
            name="Immediate watch check",
            replace_existing=False,
            misfire_grace_time=60,
        )

    def start_monitor_polling(self) -> None:
        self.scheduler.add_job(
            self._poll_monitors,
            trigger=IntervalTrigger(seconds=MONITOR_POLL_TICK_SECONDS),
            id="monitor_poll",
            name="Watch polling",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info("Watcher tick every %ss", MONITOR_POLL_TICK_SECONDS)

    def stop_monitor_polling(self) -> None:
        if self.scheduler.get_job("monitor_poll"):
            self.scheduler.remove_job("monitor_poll")

    # ------------------------------------------------------------ drop snipes

    def _resy(self):
        return self.providers.get("resy")

    def _resy_ready(self) -> bool:
        resy = self._resy()
        return bool(resy and getattr(resy, "enabled", lambda: False)() and self.db.get_credentials())

    def _paired_monitor(self, reservation):
        """The watch date a drop attempt belongs to."""
        if reservation.watch_group_id:
            for monitor in self.db.get_group_monitors(reservation.watch_group_id):
                if monitor.target_date == reservation.target_date:
                    return monitor
            return None
        for monitor in self.db.get_monitors():
            if (
                monitor.restaurant_id == reservation.restaurant_id
                and monitor.target_date == reservation.target_date
                and monitor.party_size == reservation.party_size
            ):
                return monitor
        return None

    def _execute_snipe(self, reservation_id: int) -> None:
        resy = self._resy()
        credentials = resy.credentials() if self._resy_ready() else None
        if not credentials:
            self.db.update_reservation_status(
                reservation_id,
                ReservationStatus.FAILED,
                result_message="Resy was paused or not connected at the drop time.",
            )
            return

        with self.db.get_session() as session:
            reservation = session.query(ScheduledReservation).filter_by(id=reservation_id).first()
        if not reservation or reservation.status != ReservationStatus.PENDING:
            return

        monitor = self._paired_monitor(reservation)
        lock = self._lock_for(monitor) if monitor else threading.Lock()
        with lock:
            if monitor:
                monitor = self.db.get_monitor(monitor.id)
                if monitor.status != MonitorStatus.ACTIVE:
                    self.db.update_reservation_status(
                        reservation_id,
                        ReservationStatus.CANCELLED,
                        result_message="Watch already finished before the drop.",
                    )
                    return
            result = ReservationSniper(self.db, credentials).snipe(reservation)
            logger.info("Snipe result: %s", result)
            if result.success and monitor:
                self._on_snipe_success(monitor, reservation, result)

        if self.on_snipe_complete:
            self.on_snipe_complete(reservation, result)

    def _on_snipe_success(self, monitor, reservation, result: SnipeResult) -> None:
        raw_time = str(result.booked_time or "")
        booked_time = raw_time.split(" ")[-1][:5] if raw_time else ""
        self.db.update_monitor_success(
            monitor.id, booked_time=booked_time, resy_token=result.resy_token or None
        )
        for sibling in self._group_rows(monitor):
            if sibling.id != monitor.id and sibling.status == MonitorStatus.ACTIVE:
                self.db.cancel_monitor(sibling.id, note="Another date in this watch was booked.")
        self._cancel_group_snipes(monitor, "Cancelled automatically because this watch already booked")
        restaurant = self.db.get_restaurant(monitor.restaurant_id)
        notifications.send(
            self.db,
            f"Booked at the drop: {restaurant.name if restaurant else 'your table'}",
            f"{monitor.target_date.strftime('%a %b %d')} at {booked_time} for {monitor.party_size}.",
        )

    def schedule_job(self, reservation: ScheduledReservation) -> str:
        """Schedule a drop snipe. Wakes a few seconds early to warm up."""
        job_id = f"snipe_{reservation.id}"
        wake_time = reservation.snipe_at - timedelta(seconds=SNIPE_EARLY_WAKE_SECONDS)
        if wake_time < now_local_naive():
            wake_time = now_local_naive() + timedelta(seconds=1)
        self.scheduler.add_job(
            self._execute_snipe,
            trigger=DateTrigger(run_date=wake_time),
            args=[reservation.id],
            id=job_id,
            name=f"Snipe for reservation {reservation.id}",
            replace_existing=True,
            misfire_grace_time=30,
        )
        logger.info("Scheduled %s: wake %s, release %s", job_id, wake_time, reservation.snipe_at)
        return job_id

    def cancel_job(self, reservation_id: int) -> bool:
        job_id = f"snipe_{reservation_id}"
        try:
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                return True
        except Exception:
            pass
        return False

    def load_pending_jobs(self) -> int:
        """(Re)schedule every pending drop snipe from the current release rules."""
        count = 0
        for reservation in self.db.get_pending_reservations():
            restaurant = self.db.get_restaurant(reservation.restaurant_id)
            if restaurant:
                expected = self.db.calculate_snipe_time(restaurant, reservation.target_date)
                if expected != reservation.snipe_at:
                    reservation = self.db.update_reservation(reservation.id, snipe_at=expected) or reservation
            if reservation.snipe_at > now_local_naive():
                self.schedule_job(reservation)
                count += 1
            else:
                self.db.update_reservation_status(
                    reservation.id,
                    ReservationStatus.FAILED,
                    result_message="The drop time passed while the app was offline; the watch keeps checking.",
                )
        logger.info("Loaded %d pending drop snipes", count)
        return count

    def reconcile_drop_jobs(self) -> None:
        """Cancel drop snipes whose watch is gone or whose rule is unverified."""
        for reservation in self.db.get_pending_reservations():
            restaurant = self.db.get_restaurant(reservation.restaurant_id)
            monitor = self._paired_monitor(reservation)
            if (
                not restaurant
                or not restaurant.release_verified
                or not monitor
                or monitor.status != MonitorStatus.ACTIVE
            ):
                self.db.update_reservation_status(
                    reservation.id,
                    ReservationStatus.CANCELLED,
                    result_message="Cancelled: no active watch or no verified release rule.",
                )
                self.cancel_job(reservation.id)

    def arm_drop_jobs(self, restaurant_id: Optional[int] = None) -> int:
        """Create drop snipes for active watch dates with a verified rule.

        Safe to call repeatedly: a date that already has a pending snipe is
        left alone. Returns how many new snipes were armed.
        """
        armed = 0
        pending = self.db.get_pending_reservations()
        now = now_local_naive()
        for monitor in self.db.get_active_monitors():
            if restaurant_id is not None and monitor.restaurant_id != restaurant_id:
                continue
            restaurant = self.db.get_restaurant(monitor.restaurant_id)
            if (
                not restaurant
                or (restaurant.provider or "resy") != "resy"
                or not restaurant.release_verified
            ):
                continue
            already = any(
                r.restaurant_id == monitor.restaurant_id
                and r.target_date == monitor.target_date
                and (
                    r.watch_group_id == monitor.watch_group_id
                    if r.watch_group_id
                    else r.party_size == monitor.party_size
                )
                for r in pending
            )
            if already:
                continue
            snipe_at = self.db.calculate_snipe_time(restaurant, monitor.target_date)
            if snipe_at <= now:
                continue
            start, end = self._window(monitor)
            center = (start + end) // 2
            reservation = self.db.schedule_reservation(
                restaurant_id=restaurant.id,
                target_date=monitor.target_date,
                party_size=monitor.party_size,
                snipe_at=snipe_at,
                preferred_times=[{
                    "time": f"{center // 60:02d}:{center % 60:02d}",
                    "window_minutes": max(center - start, end - center),
                    "table_type": monitor.table_type,
                }],
                watch_group_id=monitor.watch_group_id,
            )
            pending.append(reservation)
            self.schedule_job(reservation)
            armed += 1
        return armed

    def refresh_release_rules(self) -> None:
        """Re-read published Resy release rules (never overrides manual ones)."""
        for restaurant in self.db.get_restaurants():
            if (restaurant.provider or "resy") != "resy":
                continue
            if restaurant.release_source == MANUAL_RULE_SOURCE:
                continue
            try:
                rule = resolve_release_rule(
                    restaurant.name, restaurant.url_slug, getattr(restaurant, "city_slug", None)
                )
            except Exception:
                continue
            if not rule.verified and restaurant.release_verified:
                # A failed fetch must not erase a rule we already verified.
                continue
            updates = {
                "release_verified": bool(rule.verified and rule.snipeable),
                "release_source": rule.source,
                "release_note": rule.note,
            }
            if rule.verified and rule.snipeable and rule.days_in_advance is not None and rule.release_time:
                updates.update({
                    "days_in_advance": rule.days_in_advance,
                    "release_time": rule.release_time,
                    "release_pattern": ReleasePattern.DAILY,
                })
            self.db.update_restaurant(restaurant.id, **updates)
        self.reconcile_drop_jobs()
        self.arm_drop_jobs()


def run_daemon_standalone(db: Database) -> None:
    """Run the watcher without the web UI."""
    import time

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    daemon = SchedulerDaemon(db)

    def signal_handler(signum, frame):
        logger.info("Received shutdown signal")
        daemon.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    daemon.start()
    print("Reservation Sniper watcher running. Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        daemon.stop()
