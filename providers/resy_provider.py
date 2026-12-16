"""Resy behind the provider interface."""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Optional

from config import RESY_AUTOMATION_ENABLED, RESY_MAX_ACTIVE_WATCHES
from resy.client import (
    AuthenticationError,
    BookingError,
    ExistingReservationConflict,
    ResyClient,
    ResyClientError,
    ResyProtectionTriggered,
    search_venues,
)
from resy.models import ResyCredentials, Slot

from .base import (
    AccountReservation,
    BookingUnverified,
    Diner,
    ExistingReservation,
    ProviderAuthRequired,
    ProviderError,
    ProviderStatus,
    ProviderUnavailable,
    ReservationProvider,
    SlotUnavailable,
    VenueResult,
)
from .models import BookingResult, ProviderSlot

logger = logging.getLogger(__name__)

SETTING_ENABLED = "resy_enabled"


def parse_resy_time(value: str, day: date) -> Optional[datetime]:
    """Resy returns '2026-12-18 19:00:00'; tolerate 'HH:MM[:SS]' too."""
    raw = str(value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            pass
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p"):
        try:
            parsed = datetime.strptime(raw, fmt)
            return datetime.combine(day, parsed.time())
        except ValueError:
            pass
    return None


class ResyProvider(ReservationProvider):
    name = "resy"
    label = "Resy"
    max_checks_per_tick = RESY_MAX_ACTIVE_WATCHES

    def __init__(self, db):
        self.db = db
        self._lock = threading.Lock()
        self._client: Optional[ResyClient] = None
        self._client_token: Optional[str] = None
        self._auth_error: Optional[str] = None

    # ------------------------------------------------------------ state

    def enabled(self) -> bool:
        return self.db.get_flag(SETTING_ENABLED, RESY_AUTOMATION_ENABLED)

    def set_enabled(self, value: bool) -> None:
        self.db.set_flag(SETTING_ENABLED, value)
        if not value:
            self.close()

    def credentials(self) -> Optional[ResyCredentials]:
        stored = self.db.get_credentials()
        if not stored:
            return None
        return ResyCredentials(
            api_key=stored.api_key,
            auth_token=stored.auth_token,
            payment_method_id=stored.payment_method_id,
        )

    def credentials_changed(self) -> None:
        """Call after connect/disconnect so the next request uses fresh auth."""
        self._auth_error = None
        self.close()

    def status(self) -> ProviderStatus:
        if not self.enabled():
            return ProviderStatus(
                ready=False,
                summary="Paused",
                detail="Resy is switched off in Settings. Search still works; nothing is checked or booked.",
            )
        if not self.db.get_credentials():
            return ProviderStatus(
                ready=False, summary="Not connected", detail="No Resy account is connected yet."
            )
        if self._auth_error:
            return ProviderStatus(ready=False, summary="Reconnect needed", detail=self._auth_error)
        remaining = ResyClient.cooldown_remaining()
        if remaining > 0:
            return ProviderStatus(
                ready=False,
                summary="Cooling down",
                detail=f"Resy asked us to slow down. Checks resume in about {int(remaining // 60) + 1} min.",
            )
        return ProviderStatus(ready=True, summary="Connected")

    def resume(self) -> None:
        ResyClient.clear_cooldown()
        self._auth_error = None

    def _get_client(self) -> ResyClient:
        if not self.enabled():
            raise ProviderUnavailable("Resy is switched off in Settings.")
        creds = self.credentials()
        if not creds:
            raise ProviderAuthRequired("Connect your Resy account in Settings.")
        with self._lock:
            if self._client is None or self._client_token != creds.auth_token:
                if self._client is not None:
                    self._client.close()
                self._client = ResyClient(creds)
                self._client_token = creds.auth_token
            return self._client

    def _translate(self, exc: Exception) -> ProviderError:
        if isinstance(exc, AuthenticationError):
            self._auth_error = str(exc)
            return ProviderAuthRequired(str(exc))
        if isinstance(exc, ResyProtectionTriggered):
            return ProviderUnavailable(str(exc), retry_after=ResyClient.cooldown_remaining())
        return ProviderError(str(exc)[:300])

    # ------------------------------------------------------------ interface

    def search(self, query: str) -> list[VenueResult]:
        # Venue search is a public lookup and works even when booking is paused.
        results = []
        for item in search_venues(query) or []:
            if not item.get("id"):
                continue
            results.append(
                VenueResult(
                    provider=self.name,
                    id=str(item["id"]),
                    name=item.get("name") or "Unknown",
                    neighborhood=item.get("neighborhood") or "",
                    cuisine=item.get("cuisine") or "",
                    url_slug=item.get("url_slug") or "",
                    city_slug=item.get("city_slug") or "",
                )
            )
        return results

    def get_availability(self, restaurant, day, party_size, *, pivot_time="19:00"):
        client = self._get_client()
        day_str = day.strftime("%Y-%m-%d")
        try:
            slots = client.find_slots(
                venue_id=int(restaurant.venue_id), party_size=party_size, date=day_str
            )
        except (ResyClientError, ValueError) as exc:
            raise self._translate(exc) from exc
        self._auth_error = None

        normalized: list[ProviderSlot] = []
        for slot in slots:
            when = parse_resy_time(slot.time_slot, day)
            if when is None:
                continue
            normalized.append(
                ProviderSlot(
                    provider=self.name,
                    restaurant_id=str(restaurant.venue_id),
                    date_time=when,
                    party_size=party_size,
                    table_type=slot.table_type or None,
                    raw={"slot": slot},
                )
            )
        return normalized

    def book(self, restaurant, slot: ProviderSlot, diner: Optional[Diner]) -> BookingResult:
        client = self._get_client()
        resy_slot: Slot = slot.raw["slot"]
        try:
            details = client.get_slot_details(resy_slot)
            response = client.book_reservation(details)
        except ExistingReservationConflict as exc:
            raise ExistingReservation(str(exc)) from exc
        except BookingError as exc:
            raise SlotUnavailable(str(exc)[:300]) from exc
        except (AuthenticationError, ResyProtectionTriggered) as exc:
            raise self._translate(exc) from exc
        except ResyClientError as exc:
            # Details failed: the table was almost certainly taken.
            raise SlotUnavailable(str(exc)[:300]) from exc

        token = str(response.get("resy_token") or "")
        reservation_id = response.get("reservation_id")
        if not token and not reservation_id:
            # Resy accepted the request but did not hand back a reference.
            # Confirm against the account before calling it booked.
            token = self._find_token_on_account(restaurant, slot) or ""
            if not token:
                raise BookingUnverified(
                    "Resy accepted the booking request but returned no confirmation. "
                    "Check your Resy account before retrying."
                )
        return BookingResult(
            provider=self.name,
            restaurant_id=str(restaurant.venue_id),
            confirmation_number=token or str(reservation_id),
            date_time=slot.date_time,
            party_size=slot.party_size,
            manage_reservation_url="https://resy.com/account/reservations-and-notify",
            raw={"response": response, "resy_token": token},
        )

    def _find_token_on_account(self, restaurant, slot: ProviderSlot) -> Optional[str]:
        try:
            for item in self.list_reservations():
                if (
                    item.venue_id == str(restaurant.venue_id)
                    and item.day == slot.date_time.date()
                    and item.time == slot.date_time.strftime("%H:%M")
                ):
                    return item.reference or None
        except ProviderError:
            return None
        return None

    def booking_url(self, restaurant, day, time_24h, party_size):
        slug = getattr(restaurant, "provider_slug", None) or getattr(restaurant, "url_slug", None)
        if not slug:
            return "https://resy.com"
        city = _city_slug(restaurant)
        return (
            f"https://resy.com/cities/{city}/venues/{slug}"
            f"?date={day.isoformat()}&seats={party_size}"
        )

    def list_reservations(self) -> list[AccountReservation]:
        client = self._get_client()
        try:
            rows = client.get_reservations()
        except ResyClientError as exc:
            raise self._translate(exc) from exc
        self._auth_error = None

        reservations = []
        for row in rows:
            try:
                day = datetime.strptime(str(row.get("date")), "%Y-%m-%d").date()
            except ValueError:
                continue
            when = parse_resy_time(str(row.get("time") or ""), day)
            reservations.append(
                AccountReservation(
                    provider=self.name,
                    venue_name=row.get("venue_name") or "Reservation",
                    day=day,
                    time=when.strftime("%H:%M") if when else "",
                    party_size=int(row.get("party_size") or 0),
                    reference=str(row.get("resy_token") or ""),
                    reservation_id=str(row.get("reservation_id") or ""),
                    venue_id=str(row.get("venue_id") or ""),
                    neighborhood=row.get("neighborhood") or "",
                    table_type=row.get("table_type") or "",
                    can_cancel=bool(row.get("cancellation_allowed") and row.get("resy_token")),
                    cancel_cutoff=row.get("cancellation_cutoff"),
                    raw=row,
                )
            )
        return reservations

    def cancel(self, reference: str) -> None:
        client = self._get_client()
        try:
            client.cancel_reservation(reference)
        except ResyClientError as exc:
            raise self._translate(exc) from exc

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
            self._client = None
            self._client_token = None


def _city_slug(restaurant) -> str:
    """City part of a resy.com URL (defaults to New York for older rows)."""
    return getattr(restaurant, "city_slug", None) or "new-york-ny"
