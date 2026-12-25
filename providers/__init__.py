"""Reservation provider abstractions.

The app UI and watch engine consume the normalized models and the
``ReservationProvider`` interface rather than provider-specific payloads.
"""

from .base import (
    AccountReservation,
    BookingUnverified,
    Diner,
    ExistingReservation,
    ProviderActionRequired,
    ProviderAuthRequired,
    ProviderError,
    ProviderStatus,
    ProviderUnavailable,
    ReservationProvider,
    SlotUnavailable,
    VenueResult,
)
from .models import BookingResult, ProviderAvailability, ProviderSlot, SlotLock

__all__ = [
    "AccountReservation",
    "BookingResult",
    "BookingUnverified",
    "Diner",
    "ExistingReservation",
    "ProviderActionRequired",
    "ProviderAuthRequired",
    "ProviderAvailability",
    "ProviderError",
    "ProviderSlot",
    "ProviderStatus",
    "ProviderUnavailable",
    "ReservationProvider",
    "SlotLock",
    "SlotUnavailable",
    "VenueResult",
]
