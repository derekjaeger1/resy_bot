"""Database operations for the Resy Bot."""

import json
from datetime import datetime, date, time, timedelta
from typing import Optional
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from .models import (
    Base,
    AppSetting,
    Credentials,
    DinerProfile,
    Restaurant,
    RestaurantList,
    RestaurantListItem,
    ScheduledReservation,
    ReservationHistory,
    MonitoredReservation,
    SnipeLog,
    ReleasePattern,
    ReservationStatus,
    MonitorStatus,
    SnipeLogType,
)
from app_time import now_local_naive
from config import DATABASE_PATH


class Database:
    """Database manager for the Resy Bot."""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or str(DATABASE_PATH)
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 15},
        )
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

        # Create tables if they don't exist
        Base.metadata.create_all(self.engine)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        """Small SQLite migrations for persistent Railway databases."""
        migrations = {
            "restaurants": {
                "release_verified": "BOOLEAN NOT NULL DEFAULT 0",
                "release_source": "VARCHAR(500)",
                "release_note": "TEXT",
                "url_slug": "VARCHAR(255)",
                "provider": "VARCHAR(32) NOT NULL DEFAULT 'resy'",
                "provider_venue_id": "VARCHAR(255)",
                "provider_slug": "VARCHAR(255)",
                "city_slug": "VARCHAR(100)",
            },
            "monitored_reservations": {
                "watch_group_id": "VARCHAR(64)",
                "time_start": "VARCHAR(10)",
                "time_end": "VARCHAR(10)",
                "status_note": "TEXT",
            },
            "scheduled_reservations": {
                "watch_group_id": "VARCHAR(64)",
            },
            "reservation_history": {
                "cancelled_at": "DATETIME",
                "cancellation_message": "TEXT",
                "provider": "VARCHAR(32) NOT NULL DEFAULT 'resy'",
                "provider_confirmation": "VARCHAR(255)",
                "manage_reservation_url": "VARCHAR(1000)",
            },
        }
        with self.engine.begin() as conn:
            for table, columns in migrations.items():
                existing = {
                    row[1]
                    for row in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
                }
                for name, ddl in columns.items():
                    if name not in existing:
                        conn.exec_driver_sql(
                            f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                        )

            # Backfill provider identity for rows created before multi-provider support.
            conn.exec_driver_sql(
                "UPDATE restaurants SET provider = 'resy' "
                "WHERE provider IS NULL OR provider = ''"
            )
            conn.exec_driver_sql(
                "UPDATE restaurants SET provider_venue_id = CAST(venue_id AS TEXT) "
                "WHERE (provider_venue_id IS NULL OR provider_venue_id = '') "
                "AND provider = 'resy'"
            )
            conn.exec_driver_sql(
                "UPDATE restaurants SET provider_slug = url_slug "
                "WHERE provider_slug IS NULL AND provider = 'resy'"
            )

    def get_session(self) -> Session:
        """Get a new database session."""
        return self.SessionLocal()

    # ==================== App settings ====================

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.get_session() as session:
            row = session.query(AppSetting).filter_by(key=key).first()
            return row.value if row and row.value is not None else default

    def set_setting(self, key: str, value: Optional[str]) -> None:
        with self.get_session() as session:
            row = session.query(AppSetting).filter_by(key=key).first()
            if row:
                row.value = value
            else:
                session.add(AppSetting(key=key, value=value))
            session.commit()

    def get_flag(self, key: str, default: bool) -> bool:
        raw = self.get_setting(key)
        if raw is None:
            return default
        return raw == "1"

    def set_flag(self, key: str, value: bool) -> None:
        self.set_setting(key, "1" if value else "0")

    # ==================== Credentials ====================

    def get_credentials(self) -> Optional[Credentials]:
        """Get stored credentials."""
        with self.get_session() as session:
            return session.query(Credentials).first()

    def save_credentials(
        self,
        api_key: str,
        auth_token: str,
        payment_method_id: Optional[int] = None,
        email: Optional[str] = None,
    ) -> Credentials:
        """Save or update credentials."""
        with self.get_session() as session:
            creds = session.query(Credentials).first()
            if creds:
                creds.api_key = api_key
                creds.auth_token = auth_token
                creds.payment_method_id = payment_method_id
                creds.email = email
            else:
                creds = Credentials(
                    api_key=api_key,
                    auth_token=auth_token,
                    payment_method_id=payment_method_id,
                    email=email,
                )
                session.add(creds)
            session.commit()
            session.refresh(creds)
            return creds

    def delete_credentials(self) -> None:
        """Delete stored credentials."""
        with self.get_session() as session:
            session.query(Credentials).delete()
            session.commit()

    # ==================== Diner profile ====================

    def get_diner_profile(self) -> Optional[DinerProfile]:
        """Get the single checkout profile, if configured."""
        with self.get_session() as session:
            return session.query(DinerProfile).first()

    def save_diner_profile(
        self,
        first_name: str,
        last_name: str,
        email: str,
        phone: str,
    ) -> DinerProfile:
        """Save or update provider-neutral checkout details."""
        with self.get_session() as session:
            profile = session.query(DinerProfile).first()
            if profile:
                profile.first_name = first_name
                profile.last_name = last_name
                profile.email = email
                profile.phone = phone
            else:
                profile = DinerProfile(
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                    phone=phone,
                )
                session.add(profile)
            session.commit()
            session.refresh(profile)
            return profile

    # ==================== Restaurants ====================

    def get_restaurants(self) -> list[Restaurant]:
        """Get all restaurants."""
        with self.get_session() as session:
            return session.query(Restaurant).all()

    def get_restaurant(self, restaurant_id: int) -> Optional[Restaurant]:
        """Get a restaurant by ID."""
        with self.get_session() as session:
            return session.query(Restaurant).filter_by(id=restaurant_id).first()

    def get_restaurant_by_venue_id(self, venue_id: int) -> Optional[Restaurant]:
        """Get a restaurant by legacy venue ID."""
        with self.get_session() as session:
            return session.query(Restaurant).filter_by(venue_id=venue_id).first()

    def get_restaurant_by_provider(
        self,
        provider: str,
        provider_venue_id: str,
    ) -> Optional[Restaurant]:
        """Get a restaurant by provider-specific external ID."""
        with self.get_session() as session:
            return (
                session.query(Restaurant)
                .filter_by(
                    provider=(provider or "resy").lower(),
                    provider_venue_id=str(provider_venue_id),
                )
                .first()
            )

    def add_restaurant(
        self,
        venue_id: int,
        name: str,
        release_time: time,
        days_in_advance: int = 14,
        release_pattern: ReleasePattern = ReleasePattern.DAILY,
        release_day_of_week: Optional[int] = None,
        address: Optional[str] = None,
        city: Optional[str] = None,
        release_verified: bool = False,
        release_source: Optional[str] = None,
        release_note: Optional[str] = None,
        url_slug: Optional[str] = None,
        provider: str = "resy",
        provider_venue_id: Optional[str] = None,
        provider_slug: Optional[str] = None,
        city_slug: Optional[str] = None,
    ) -> Restaurant:
        """Add a new restaurant."""
        provider = (provider or "resy").lower()
        with self.get_session() as session:
            restaurant = Restaurant(
                venue_id=venue_id,
                provider=provider,
                provider_venue_id=(
                    str(provider_venue_id)
                    if provider_venue_id is not None
                    else str(venue_id)
                ),
                provider_slug=provider_slug or url_slug,
                name=name,
                release_time=release_time,
                days_in_advance=days_in_advance,
                release_pattern=release_pattern,
                release_day_of_week=release_day_of_week,
                address=address,
                city=city,
                release_verified=release_verified,
                release_source=release_source,
                release_note=release_note,
                url_slug=url_slug,
                city_slug=city_slug,
            )
            session.add(restaurant)
            session.commit()
            session.refresh(restaurant)
            return restaurant

    def update_restaurant(
        self,
        restaurant_id: int,
        **kwargs,
    ) -> Optional[Restaurant]:
        """Update a restaurant."""
        with self.get_session() as session:
            restaurant = session.query(Restaurant).filter_by(id=restaurant_id).first()
            if restaurant:
                for key, value in kwargs.items():
                    if hasattr(restaurant, key):
                        setattr(restaurant, key, value)
                session.commit()
                session.refresh(restaurant)
            return restaurant

    def delete_restaurant(self, restaurant_id: int) -> bool:
        """Delete a restaurant."""
        with self.get_session() as session:
            restaurant = session.query(Restaurant).filter_by(id=restaurant_id).first()
            if restaurant:
                session.query(RestaurantListItem).filter_by(restaurant_id=restaurant_id).delete()
                session.delete(restaurant)
                session.commit()
                return True
            return False

    # ==================== Restaurant lists ====================

    def get_lists(self) -> list[RestaurantList]:
        with self.get_session() as session:
            return session.query(RestaurantList).order_by(RestaurantList.created_at).all()

    def get_list(self, list_id: int) -> Optional[RestaurantList]:
        with self.get_session() as session:
            return session.query(RestaurantList).filter_by(id=list_id).first()

    def create_list(self, name: str) -> RestaurantList:
        with self.get_session() as session:
            row = RestaurantList(name=name)
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def rename_list(self, list_id: int, name: str) -> None:
        with self.get_session() as session:
            row = session.query(RestaurantList).filter_by(id=list_id).first()
            if row:
                row.name = name
                session.commit()

    def delete_list(self, list_id: int) -> None:
        """Delete a list. The restaurants themselves are kept."""
        with self.get_session() as session:
            session.query(RestaurantListItem).filter_by(list_id=list_id).delete()
            session.query(RestaurantList).filter_by(id=list_id).delete()
            session.commit()

    def get_list_restaurants(self, list_id: int) -> list[Restaurant]:
        with self.get_session() as session:
            return (
                session.query(Restaurant)
                .join(RestaurantListItem, RestaurantListItem.restaurant_id == Restaurant.id)
                .filter(RestaurantListItem.list_id == list_id)
                .order_by(Restaurant.name)
                .all()
            )

    def get_list_counts(self) -> dict[int, int]:
        with self.get_session() as session:
            counts: dict[int, int] = {}
            for item in session.query(RestaurantListItem).all():
                counts[item.list_id] = counts.get(item.list_id, 0) + 1
            return counts

    def add_to_list(self, list_id: int, restaurant_id: int) -> bool:
        """Add a restaurant to a list. Returns False if it was already there."""
        with self.get_session() as session:
            exists = (
                session.query(RestaurantListItem)
                .filter_by(list_id=list_id, restaurant_id=restaurant_id)
                .first()
            )
            if exists:
                return False
            session.add(RestaurantListItem(list_id=list_id, restaurant_id=restaurant_id))
            session.commit()
            return True

    def remove_from_list(self, list_id: int, restaurant_id: int) -> None:
        with self.get_session() as session:
            session.query(RestaurantListItem).filter_by(
                list_id=list_id, restaurant_id=restaurant_id
            ).delete()
            session.commit()

    # ==================== Scheduled Reservations ====================

    def get_scheduled_reservations(
        self,
        status: Optional[ReservationStatus] = None,
    ) -> list[ScheduledReservation]:
        """Get scheduled reservations, optionally filtered by status."""
        with self.get_session() as session:
            query = session.query(ScheduledReservation)
            if status:
                query = query.filter_by(status=status)
            return query.order_by(ScheduledReservation.snipe_at).all()

    def get_pending_reservations(self) -> list[ScheduledReservation]:
        """Get all pending reservations."""
        return self.get_scheduled_reservations(status=ReservationStatus.PENDING)

    def get_upcoming_snipes(self, hours_ahead: int = 24) -> list[ScheduledReservation]:
        """Get reservations that will snipe in the next N hours."""
        cutoff = now_local_naive() + timedelta(hours=hours_ahead)
        with self.get_session() as session:
            return (
                session.query(ScheduledReservation)
                .filter(
                    ScheduledReservation.status == ReservationStatus.PENDING,
                    ScheduledReservation.snipe_at <= cutoff,
                )
                .order_by(ScheduledReservation.snipe_at)
                .all()
            )

    def schedule_reservation(
        self,
        restaurant_id: int,
        target_date: date,
        party_size: int,
        snipe_at: datetime,
        preferred_times: Optional[list[dict]] = None,
        watch_group_id: Optional[str] = None,
    ) -> ScheduledReservation:
        """Schedule a new reservation attempt."""
        with self.get_session() as session:
            reservation = ScheduledReservation(
                restaurant_id=restaurant_id,
                target_date=target_date,
                party_size=party_size,
                snipe_at=snipe_at,
                preferred_times=json.dumps(preferred_times) if preferred_times else None,
                watch_group_id=watch_group_id,
                status=ReservationStatus.PENDING,
            )
            session.add(reservation)
            session.commit()
            session.refresh(reservation)
            return reservation

    def update_reservation_status(
        self,
        reservation_id: int,
        status: ReservationStatus,
        result_message: Optional[str] = None,
        booked_time: Optional[str] = None,
        resy_token: Optional[str] = None,
    ) -> Optional[ScheduledReservation]:
        """Update a reservation's status."""
        with self.get_session() as session:
            reservation = (
                session.query(ScheduledReservation)
                .filter_by(id=reservation_id)
                .first()
            )
            if reservation:
                reservation.status = status
                if result_message:
                    reservation.result_message = result_message
                if booked_time:
                    reservation.booked_time = booked_time
                if resy_token:
                    reservation.resy_token = resy_token
                session.commit()
                session.refresh(reservation)
            return reservation

    def update_reservation(
        self,
        reservation_id: int,
        target_date: date = None,
        party_size: int = None,
        snipe_at: datetime = None,
        preferred_times: list[dict] = None,
    ) -> Optional[ScheduledReservation]:
        """Update a pending reservation's details."""
        with self.get_session() as session:
            reservation = (
                session.query(ScheduledReservation)
                .filter_by(id=reservation_id)
                .first()
            )
            if reservation and reservation.status == ReservationStatus.PENDING:
                if target_date is not None:
                    reservation.target_date = target_date
                if party_size is not None:
                    reservation.party_size = party_size
                if snipe_at is not None:
                    reservation.snipe_at = snipe_at
                if preferred_times is not None:
                    reservation.preferred_times = json.dumps(preferred_times)
                session.commit()
                session.refresh(reservation)
            return reservation

    def delete_reservation(self, reservation_id: int) -> bool:
        """Delete a scheduled reservation."""
        with self.get_session() as session:
            reservation = (
                session.query(ScheduledReservation)
                .filter_by(id=reservation_id)
                .first()
            )
            if reservation:
                session.delete(reservation)
                session.commit()
                return True
            return False

    # ==================== Reservation History ====================

    def add_history(
        self,
        restaurant_name: str,
        venue_id: int,
        target_date: date,
        party_size: int,
        success: bool,
        booked_time: Optional[str] = None,
        resy_token: Optional[str] = None,
        error_message: Optional[str] = None,
        provider: str = "resy",
        provider_confirmation: Optional[str] = None,
        manage_reservation_url: Optional[str] = None,
    ) -> ReservationHistory:
        """Add a reservation attempt to history."""
        with self.get_session() as session:
            history = ReservationHistory(
                restaurant_name=restaurant_name,
                venue_id=venue_id,
                provider=(provider or "resy").lower(),
                provider_confirmation=provider_confirmation,
                manage_reservation_url=manage_reservation_url,
                target_date=target_date,
                party_size=party_size,
                attempted_at=now_local_naive(),
                success=success,
                booked_time=booked_time,
                resy_token=resy_token,
                error_message=error_message,
            )
            session.add(history)
            session.commit()
            session.refresh(history)
            return history

    def get_history(self, limit: int = 50) -> list[ReservationHistory]:
        """Get recent reservation history."""
        with self.get_session() as session:
            return (
                session.query(ReservationHistory)
                .order_by(ReservationHistory.attempted_at.desc())
                .limit(limit)
                .all()
            )

    def get_history_by_id(self, history_id: int) -> Optional[ReservationHistory]:
        """Get one booking-history row."""
        with self.get_session() as session:
            return (
                session.query(ReservationHistory)
                .filter(ReservationHistory.id == history_id)
                .first()
            )

    def mark_history_cancelled(
        self,
        history_id: int,
        message: Optional[str] = None,
    ) -> Optional[ReservationHistory]:
        """Record that a successfully booked Resy reservation was cancelled."""
        with self.get_session() as session:
            history = (
                session.query(ReservationHistory)
                .filter(ReservationHistory.id == history_id)
                .first()
            )
            if not history:
                return None
            history.cancelled_at = now_local_naive()
            history.cancellation_message = message or "Cancelled in Reservation Sniper"
            session.commit()
            session.refresh(history)
            return history

    def calculate_snipe_time(
        self,
        restaurant: Restaurant,
        target_date: date,
    ) -> datetime:
        """
        Calculate when to attempt the snipe based on restaurant's release pattern.

        For daily releases: snipe_time = target_date - days_in_advance + release_time
        For weekly releases: more complex calculation based on day of week
        """
        snipe_date = target_date - timedelta(days=restaurant.days_in_advance or 0)

        if (
            restaurant.release_pattern == ReleasePattern.WEEKLY
            and restaurant.release_day_of_week is not None
        ):
            # Weekly releases open a block of dates at once: the date becomes
            # bookable on the last release day on or before the daily horizon.
            days_back = (snipe_date.weekday() - restaurant.release_day_of_week) % 7
            snipe_date = snipe_date - timedelta(days=days_back)

        return datetime.combine(snipe_date, restaurant.release_time)

    # ==================== Cancellation Monitors ====================

    def get_active_monitors(self) -> list[MonitoredReservation]:
        """Get all active cancellation monitors."""
        with self.get_session() as session:
            return (
                session.query(MonitoredReservation)
                .filter_by(status=MonitorStatus.ACTIVE)
                .all()
            )

    def get_monitors(self, status: MonitorStatus = None) -> list[MonitoredReservation]:
        """Get monitors, optionally filtered by status."""
        with self.get_session() as session:
            query = session.query(MonitoredReservation)
            if status:
                query = query.filter_by(status=status)
            return query.order_by(MonitoredReservation.created_at.desc()).all()

    def get_monitor(self, monitor_id: int) -> Optional[MonitoredReservation]:
        with self.get_session() as session:
            return session.query(MonitoredReservation).filter_by(id=monitor_id).first()

    def get_group_monitors(self, group_id: str) -> list[MonitoredReservation]:
        """All date rows of one watch, oldest date first."""
        if not group_id:
            return []
        with self.get_session() as session:
            return (
                session.query(MonitoredReservation)
                .filter_by(watch_group_id=group_id)
                .order_by(MonitoredReservation.target_date)
                .all()
            )

    def add_monitor(
        self,
        restaurant_id: int,
        target_date: date,
        party_size: int,
        preferred_time: str = "19:00",
        time_window: int = 120,
        table_type: str = None,
        watch_group_id: str = None,
        time_start: str = None,
        time_end: str = None,
    ) -> MonitoredReservation:
        """Add a new cancellation monitor."""
        with self.get_session() as session:
            monitor = MonitoredReservation(
                restaurant_id=restaurant_id,
                target_date=target_date,
                party_size=party_size,
                preferred_time=preferred_time,
                time_window=time_window,
                table_type=table_type,
                watch_group_id=watch_group_id,
                time_start=time_start,
                time_end=time_end,
                status=MonitorStatus.ACTIVE,
            )
            session.add(monitor)
            session.commit()
            session.refresh(monitor)
            return monitor

    def update_monitor_checked(self, monitor_id: int) -> None:
        """Update the last_checked timestamp and increment check_count."""
        with self.get_session() as session:
            monitor = (
                session.query(MonitoredReservation)
                .filter_by(id=monitor_id)
                .first()
            )
            if monitor:
                monitor.last_checked = now_local_naive()
                monitor.check_count += 1
                session.commit()

    def update_monitor_success(
        self,
        monitor_id: int,
        booked_time: str,
        resy_token: str = None,
    ) -> None:
        """Mark a monitor as successfully booked."""
        with self.get_session() as session:
            monitor = (
                session.query(MonitoredReservation)
                .filter_by(id=monitor_id)
                .first()
            )
            if monitor:
                monitor.status = MonitorStatus.SUCCESS
                monitor.booked_time = booked_time
                monitor.resy_token = resy_token
                monitor.booked_at = now_local_naive()
                session.commit()

    def cancel_monitor(self, monitor_id: int, note: Optional[str] = None) -> bool:
        """Cancel a monitor."""
        with self.get_session() as session:
            monitor = (
                session.query(MonitoredReservation)
                .filter_by(id=monitor_id)
                .first()
            )
            if monitor and monitor.status == MonitorStatus.ACTIVE:
                monitor.status = MonitorStatus.CANCELLED
                if note:
                    monitor.status_note = note
                session.commit()
                return True
            return False

    def delete_monitor(self, monitor_id: int) -> bool:
        """Delete a monitor."""
        with self.get_session() as session:
            monitor = (
                session.query(MonitoredReservation)
                .filter_by(id=monitor_id)
                .first()
            )
            if monitor:
                session.delete(monitor)
                session.commit()
                return True
            return False

    def expire_old_monitors(self) -> int:
        """Mark monitors with past target dates as expired. Returns count."""
        with self.get_session() as session:
            today = now_local_naive().date()
            monitors = (
                session.query(MonitoredReservation)
                .filter_by(status=MonitorStatus.ACTIVE)
                .filter(MonitoredReservation.target_date < today)
                .all()
            )
            for monitor in monitors:
                monitor.status = MonitorStatus.EXPIRED
            session.commit()
            return len(monitors)

    # ==================== Snipe Logs ====================

    def add_snipe_log(
        self,
        restaurant_name: str,
        target_date: date,
        log_type: SnipeLogType,
        message: str,
        reservation_id: int = None,
        details: str = None,
        elapsed_ms: int = None,
    ) -> SnipeLog:
        """Add a snipe log entry."""
        with self.get_session() as session:
            log = SnipeLog(
                reservation_id=reservation_id,
                restaurant_name=restaurant_name,
                target_date=target_date,
                log_type=log_type,
                message=message,
                details=details,
                elapsed_ms=elapsed_ms,
            )
            session.add(log)
            session.commit()
            session.refresh(log)
            return log

    def get_snipe_logs(
        self,
        reservation_id: int = None,
        limit: int = 100,
    ) -> list[SnipeLog]:
        """Get snipe logs, optionally filtered by reservation."""
        with self.get_session() as session:
            query = session.query(SnipeLog)
            if reservation_id:
                query = query.filter_by(reservation_id=reservation_id)
            return (
                query.order_by(SnipeLog.timestamp.desc())
                .limit(limit)
                .all()
            )

    def get_snipe_logs_for_date(
        self,
        target_date: date,
        restaurant_name: str = None,
    ) -> list[SnipeLog]:
        """Get snipe logs for a specific target date."""
        with self.get_session() as session:
            query = session.query(SnipeLog).filter_by(target_date=target_date)
            if restaurant_name:
                query = query.filter_by(restaurant_name=restaurant_name)
            return query.order_by(SnipeLog.timestamp).all()

    def clear_old_snipe_logs(self, days: int = 7) -> int:
        """Delete snipe logs older than N days. Returns count deleted."""
        with self.get_session() as session:
            cutoff = now_local_naive() - timedelta(days=days)
            result = (
                session.query(SnipeLog)
                .filter(SnipeLog.timestamp < cutoff)
                .delete()
            )
            session.commit()
            return result
