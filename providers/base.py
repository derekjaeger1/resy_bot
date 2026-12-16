"""The contract every reservation provider implements.

The web app and the watcher only ever talk to this interface. Adding a new
network (SevenRooms, Tock, ...) means writing one class with these methods
and registering it in ``providers/registry.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

from .models import BookingResult, ProviderSlot


class ProviderError(Exception):
    """Base error. ``str(exc)`` is always safe to show to the user."""


class ProviderUnavailable(ProviderError):
    """The provider cannot be used right now (not connected, paused, blocked)."""

    def __init__(self, message: str, *, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderAuthRequired(ProviderUnavailable):
    """The user has to (re)connect their account."""


class ProviderActionRequired(ProviderError):
    """A table exists but the provider needs a human step (card, login, check)."""

    def __init__(self, message: str, *, reason: str = "action", action_url: Optional[str] = None):
        super().__init__(message)
        self.reason = reason
        self.action_url = action_url


class SlotUnavailable(ProviderError):
    """The specific table was taken before we could book it. Try another."""


class ExistingReservation(ProviderError):
    """The account already holds a reservation that blocks this booking."""


class BookingUnverified(ProviderError):
    """The booking was submitted but no confirmation could be read back.

    The reservation may or may not exist, so the watch must stop and the user
    must check, otherwise a retry could double-book.
    """

    def __init__(self, message: str, *, action_url: Optional[str] = None):
        super().__init__(message)
        self.action_url = action_url


@dataclass
class ProviderStatus:
    ready: bool
    summary: str
    detail: str = ""
    can_search: bool = True
    paused_until: Optional[float] = None  # epoch seconds


@dataclass
class VenueResult:
    provider: str
    id: str
    name: str
    neighborhood: str = ""
    cuisine: str = ""
    url_slug: str = ""
    city_slug: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "id": str(self.id),
            "name": self.name,
            "neighborhood": self.neighborhood,
            "cuisine": self.cuisine,
            "url_slug": self.url_slug,
            "city_slug": self.city_slug,
        }


@dataclass
class Diner:
    first_name: str
    last_name: str
    email: str
    phone: str


@dataclass
class AccountReservation:
    """A reservation that exists on the user's provider account."""

    provider: str
    venue_name: str
    day: date
    time: str  # HH:MM (24h)
    party_size: int
    reference: str = ""  # provider token used for cancelling
    reservation_id: str = ""
    venue_id: str = ""
    neighborhood: str = ""
    table_type: str = ""
    can_cancel: bool = False
    cancel_cutoff: Optional[str] = None
    manage_url: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)


class ReservationProvider:
    """Base class. Subclasses override what they support."""

    name: str = ""
    label: str = ""
    # Minimum seconds between availability checks of one date, on top of the
    # watcher's distance-based cadence.
    min_check_interval: int = 0
    # Most date checks per watcher tick (None = unlimited).
    max_checks_per_tick: Optional[int] = None
    # Whether bookings are made with the saved diner details (guest checkout)
    # instead of a connected account.
    uses_diner_profile: bool = False

    def status(self) -> ProviderStatus:
        return ProviderStatus(ready=True, summary="Ready")

    def search(self, query: str) -> list[VenueResult]:
        return []

    def get_availability(
        self,
        restaurant,
        day: date,
        party_size: int,
        *,
        pivot_time: str = "19:00",
    ) -> list[ProviderSlot]:
        raise NotImplementedError

    def book(self, restaurant, slot: ProviderSlot, diner: Optional[Diner]) -> BookingResult:
        raise NotImplementedError

    def booking_url(self, restaurant, day: date, time_24h: str, party_size: int) -> Optional[str]:
        """Link the user can tap to finish a booking by hand."""
        return None

    def list_reservations(self) -> list[AccountReservation]:
        return []

    def cancel(self, reference: str) -> None:
        raise ProviderError(f"Cancel this reservation directly with {self.label}.")

    def resume(self) -> None:
        """Clear any pause/cooldown so the next check tries again."""

    def close(self) -> None:
        pass
