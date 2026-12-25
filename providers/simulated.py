"""Offline demo provider.

Enabled with SIMULATION_MODE=1. It never touches the network, so the whole
lifecycle (search, watch, book, duplicate prevention, cancel) can be
exercised end to end, in tests and by hand in the UI.

Each fake restaurant behaves differently on purpose:

* Demo Bistro         - tables always open, books first try.
* Demo Hard To Get    - nothing open until the third check (a cancellation).
* Demo Card Required  - tables open but booking needs a card (user action).
* Demo Contested      - the first table you try is always taken.
* Demo Fully Booked   - never has a table.
"""

from __future__ import annotations

import itertools
import threading
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Optional

from .base import (
    AccountReservation,
    Diner,
    ProviderActionRequired,
    ProviderError,
    ProviderStatus,
    ReservationProvider,
    SlotUnavailable,
    VenueResult,
)
from .models import BookingResult, ProviderSlot

VENUES = {
    "demo-bistro": "Demo Bistro",
    "demo-hard-to-get": "Demo Hard To Get",
    "demo-card-required": "Demo Card Required",
    "demo-contested": "Demo Contested",
    "demo-fully-booked": "Demo Fully Booked",
}


class SimulatedProvider(ReservationProvider):
    name = "demo"
    label = "Demo"

    def __init__(self, db=None):
        self.db = db
        self._lock = threading.Lock()
        self._checks: dict[tuple, int] = defaultdict(int)
        self._taken: set[tuple] = set()
        self._contested_tried: set[str] = set()
        self._reservations: dict[str, AccountReservation] = {}
        self._ids = itertools.count(1001)
        self.book_calls = 0

    def status(self) -> ProviderStatus:
        return ProviderStatus(ready=True, summary="Simulation", detail="Fake restaurants; nothing real is booked.")

    def search(self, query: str) -> list[VenueResult]:
        q = query.strip().lower()
        return [
            VenueResult(provider=self.name, id=venue_id, name=name, neighborhood="Simulation", cuisine="Demo")
            for venue_id, name in VENUES.items()
            if q in name.lower()
        ]

    @staticmethod
    def _venue(restaurant) -> str:
        return str(getattr(restaurant, "provider_venue_id", "") or "")

    def get_availability(self, restaurant, day, party_size, *, pivot_time="19:00"):
        venue = self._venue(restaurant)
        if venue not in VENUES:
            raise ProviderError("Unknown demo restaurant.")
        with self._lock:
            self._checks[(venue, day)] += 1
            checks = self._checks[(venue, day)]
        if venue == "demo-fully-booked":
            return []
        if venue == "demo-hard-to-get" and checks < 3:
            return []

        slots = []
        current = datetime.combine(day, time(17, 0))
        end = datetime.combine(day, time(22, 0))
        while current <= end:
            if (venue, current) not in self._taken:
                slots.append(
                    ProviderSlot(
                        provider=self.name,
                        restaurant_id=venue,
                        date_time=current,
                        party_size=party_size,
                        table_type="Dining Room",
                        requires_payment=venue == "demo-card-required",
                    )
                )
            current += timedelta(minutes=30)
        return slots

    def book(self, restaurant, slot: ProviderSlot, diner: Optional[Diner]) -> BookingResult:
        venue = self._venue(restaurant)
        with self._lock:
            self.book_calls += 1
            if venue == "demo-card-required":
                raise ProviderActionRequired(
                    "This table needs a card, which the app will not submit for you.",
                    reason="payment",
                    action_url="https://example.com/demo-checkout",
                )
            key = (venue, slot.date_time)
            if venue == "demo-contested" and venue not in self._contested_tried:
                self._contested_tried.add(venue)
                self._taken.add(key)
                raise SlotUnavailable("Someone else booked that table first.")
            if key in self._taken:
                raise SlotUnavailable("That table is no longer available.")
            self._taken.add(key)
            reference = f"DEMO-{next(self._ids)}"
            self._reservations[reference] = AccountReservation(
                provider=self.name,
                venue_name=VENUES[venue],
                day=slot.date_time.date(),
                time=slot.date_time.strftime("%H:%M"),
                party_size=slot.party_size,
                reference=reference,
                reservation_id=reference,
                venue_id=venue,
                neighborhood="Simulation",
                table_type=slot.table_type or "",
                can_cancel=True,
            )
        return BookingResult(
            provider=self.name,
            restaurant_id=venue,
            confirmation_number=reference,
            date_time=slot.date_time,
            party_size=slot.party_size,
            message="Simulated booking",
        )

    def list_reservations(self) -> list[AccountReservation]:
        with self._lock:
            return list(self._reservations.values())

    def cancel(self, reference: str) -> None:
        with self._lock:
            reservation = self._reservations.pop(reference, None)
            if not reservation:
                raise ProviderError("That demo reservation no longer exists.")
            self._taken.discard(
                (reservation.venue_id, datetime.combine(reservation.day, time.fromisoformat(reservation.time)))
            )
