"""OpenTable behind the provider interface.

Transport is chosen automatically:

1. the official partner API when OPENTABLE_API_ACCESS_TOKEN and
   OPENTABLE_API_BASE_URL are set (needs OpenTable partner approval);
2. otherwise the ordinary consumer website through a browser.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Optional

from config import (
    OPENTABLE_API_ACCESS_TOKEN,
    OPENTABLE_API_BASE_URL,
    OPENTABLE_BROWSER_CHANNEL,
    OPENTABLE_BROWSER_EXECUTABLE,
    OPENTABLE_COOLDOWN_BASE_SECONDS,
    OPENTABLE_COOLDOWN_MAX_SECONDS,
    OPENTABLE_MIN_CHECK_INTERVAL_SECONDS,
    OPENTABLE_WEB_ENABLED,
    OPENTABLE_WEB_HEADLESS,
    OPENTABLE_WEB_PROFILE_DIR,
)

from .base import (
    BookingUnverified,
    Diner,
    ProviderActionRequired,
    ProviderError,
    ProviderStatus,
    ProviderUnavailable,
    ReservationProvider,
    SlotUnavailable,
    VenueResult,
)
from .models import BookingResult, ProviderSlot
from .opentable import OpenTableClient, OpenTableError
from .opentable_web import (
    OpenTableBookingUnverified,
    OpenTableChallenge,
    OpenTableSlotGone,
    OpenTableUserActionRequired,
    OpenTableWebClient,
    OpenTableWebConfig,
    OpenTableWebError,
    parse_restaurant_ref,
)

logger = logging.getLogger(__name__)

SETTING_ENABLED = "opentable_enabled"


def _phone_payload(phone: str) -> dict:
    digits = re.sub(r"\D", "", phone or "")
    country = "1"
    if len(digits) > 10:
        country, digits = digits[:-10], digits[-10:]
    return {"number": digits, "country_code": country, "phone_type": "mobile"}


class OpenTableProvider(ReservationProvider):
    name = "opentable"
    label = "OpenTable"
    min_check_interval = OPENTABLE_MIN_CHECK_INTERVAL_SECONDS
    max_checks_per_tick = 4
    uses_diner_profile = True

    def __init__(self, db):
        self.db = db
        self.web = OpenTableWebClient(
            OpenTableWebConfig(
                profile_dir=OPENTABLE_WEB_PROFILE_DIR,
                headless=OPENTABLE_WEB_HEADLESS,
                channel=OPENTABLE_BROWSER_CHANNEL,
                executable_path=OPENTABLE_BROWSER_EXECUTABLE,
                cooldown_base_seconds=OPENTABLE_COOLDOWN_BASE_SECONDS,
                cooldown_max_seconds=OPENTABLE_COOLDOWN_MAX_SECONDS,
            )
        )
        self._api: Optional[OpenTableClient] = None

    # ------------------------------------------------------------ state

    @property
    def uses_official_api(self) -> bool:
        return bool(OPENTABLE_API_ACCESS_TOKEN and OPENTABLE_API_BASE_URL)

    def enabled(self) -> bool:
        return self.db.get_flag(SETTING_ENABLED, OPENTABLE_WEB_ENABLED or self.uses_official_api)

    def set_enabled(self, value: bool) -> None:
        self.db.set_flag(SETTING_ENABLED, value)

    def _api_client(self) -> OpenTableClient:
        if self._api is None:
            self._api = OpenTableClient(
                access_token=OPENTABLE_API_ACCESS_TOKEN, base_url=OPENTABLE_API_BASE_URL
            )
        return self._api

    def status(self) -> ProviderStatus:
        if not self.enabled():
            return ProviderStatus(
                ready=False, summary="Off", detail="OpenTable is switched off in Settings.", can_search=False
            )
        if self.uses_official_api:
            return ProviderStatus(ready=True, summary="Official API")
        state = self.web.pause_state()
        if state:
            return ProviderStatus(
                ready=False,
                summary="Blocked by OpenTable",
                detail=state["reason"],
                can_search=False,
                paused_until=state["until"],
            )
        if not self.db.get_diner_profile():
            return ProviderStatus(
                ready=False,
                summary="Needs diner details",
                detail="Diner details (name, email, phone) are missing, so tables cannot be booked yet.",
            )
        return ProviderStatus(ready=True, summary="Browser mode")

    def resume(self) -> None:
        self.web.resume()

    def _require_enabled(self) -> None:
        if not self.enabled():
            raise ProviderUnavailable("OpenTable is switched off in Settings.")

    @staticmethod
    def _translate(exc: Exception) -> ProviderError:
        if isinstance(exc, OpenTableChallenge):
            return ProviderUnavailable(str(exc))
        if isinstance(exc, OpenTableUserActionRequired):
            return ProviderActionRequired(str(exc), reason=exc.reason, action_url=exc.url)
        if isinstance(exc, OpenTableSlotGone):
            return SlotUnavailable(str(exc))
        if isinstance(exc, OpenTableBookingUnverified):
            return BookingUnverified(str(exc), action_url=exc.url)
        return ProviderError(str(exc)[:300])

    @staticmethod
    def _ref(restaurant) -> str:
        ref = getattr(restaurant, "provider_venue_id", None)
        if not ref:
            raise ProviderError("This restaurant has no OpenTable reference. Add it again from search.")
        return str(ref)

    # ------------------------------------------------------------ interface

    def search(self, query: str) -> list[VenueResult]:
        self._require_enabled()
        # A pasted OpenTable link identifies the restaurant with no lookup.
        pasted = parse_restaurant_ref(query)
        if pasted:
            return [
                VenueResult(
                    provider=self.name,
                    id=pasted["id"],
                    name=pasted["name"] or f"OpenTable restaurant {pasted['id']}",
                    neighborhood="From link",
                    url_slug=pasted["url_slug"],
                )
            ]
        if self.uses_official_api:
            # The partner booking API has no name search; restaurants are
            # added by pasting their OpenTable link.
            return []
        if len(query.strip()) < 3:
            return []
        try:
            rows = self.web.search_restaurants(query)
        except OpenTableWebError as exc:
            raise self._translate(exc) from exc
        return [
            VenueResult(
                provider=self.name,
                id=str(row["id"]),
                name=row.get("name") or "Unknown",
                neighborhood=row.get("neighborhood") or "",
                cuisine=row.get("cuisine") or "",
                url_slug=row.get("url_slug") or "",
            )
            for row in rows
            if row.get("id")
        ]

    def get_availability(self, restaurant, day, party_size, *, pivot_time="19:00"):
        self._require_enabled()
        ref = self._ref(restaurant)
        day_str = day.strftime("%Y-%m-%d")

        if self.uses_official_api:
            if not ref.isdigit():
                raise ProviderError(
                    "The official OpenTable API needs the restaurant's numeric ID. "
                    "Add it again using a link that contains rid=."
                )
            try:
                availability = self._api_client().get_availability(
                    ref,
                    start_date_time=f"{day_str}T{pivot_time}",
                    party_size=party_size,
                    forward_minutes=720,
                    backward_minutes=720,
                )
            except OpenTableError as exc:
                raise ProviderError(str(exc)[:300]) from exc
            return [s for s in availability.slots if s.date_time.date() == day]

        try:
            availability = self.web.get_availability(
                ref, day=day_str, party_size=party_size, pivot_time=pivot_time
            )
        except OpenTableWebError as exc:
            raise self._translate(exc) from exc
        return availability.slots

    def book(self, restaurant, slot: ProviderSlot, diner: Optional[Diner]) -> BookingResult:
        self._require_enabled()
        if diner is None:
            raise ProviderActionRequired(
                "Add your diner details in Settings so OpenTable tables can be booked.",
                reason="profile",
            )
        ref = self._ref(restaurant)

        if self.uses_official_api:
            return self._book_via_api(ref, slot, diner)

        if slot.requires_payment:
            raise ProviderActionRequired(
                "This table needs a card, which the app will not submit for you.",
                reason="payment",
                action_url=self.booking_url(
                    restaurant, slot.date_time.date(), slot.date_time.strftime("%H:%M"), slot.party_size
                ),
            )
        try:
            return self.web.book_visible_slot(
                ref,
                day=slot.date_time.strftime("%Y-%m-%d"),
                time_24h=slot.date_time.strftime("%H:%M"),
                party_size=slot.party_size,
                first_name=diner.first_name,
                last_name=diner.last_name,
                email=diner.email,
                phone=diner.phone,
                slot_href=str(slot.raw.get("href") or ""),
            )
        except OpenTableWebError as exc:
            raise self._translate(exc) from exc

    def _book_via_api(self, rid: str, slot: ProviderSlot, diner: Diner) -> BookingResult:
        if slot.requires_payment:
            raise ProviderActionRequired(
                "This table needs a card, which the app will not submit for you.", reason="payment"
            )
        api = self._api_client()
        when = slot.date_time.strftime("%Y-%m-%dT%H:%M")
        try:
            lock = api.create_slot_lock(
                rid,
                party_size=slot.party_size,
                date_time=when,
                reservation_attribute=slot.table_type or "default",
                dining_area_id=slot.dining_area_id,
                environment=slot.environment,
            )
        except OpenTableError as exc:
            raise SlotUnavailable(str(exc)[:300]) from exc
        if not lock.reservation_token:
            raise SlotUnavailable("OpenTable did not hold the table.")
        try:
            result = api.make_reservation(
                rid,
                reservation_token=lock.reservation_token,
                first_name=diner.first_name,
                last_name=diner.last_name,
                email_address=diner.email,
                phone=_phone_payload(diner.phone),
                reservation_attribute=slot.table_type or "default",
                dining_area_id=slot.dining_area_id,
                environment=slot.environment,
            )
        except OpenTableError as exc:
            try:
                api.release_slot_lock(rid, lock.reservation_token)
            except OpenTableError:
                pass
            raise SlotUnavailable(str(exc)[:300]) from exc
        if not result.confirmation_number:
            raise BookingUnverified(
                "OpenTable accepted the booking but returned no confirmation number."
            )
        if result.date_time is None:
            result.date_time = slot.date_time
        return result

    def booking_url(self, restaurant, day: date, time_24h: str, party_size: int) -> Optional[str]:
        try:
            ref = self._ref(restaurant)
        except ProviderError:
            return None
        return self.web.booking_url(
            ref, day=day.strftime("%Y-%m-%d"), time_24h=time_24h, party_size=party_size
        )

    def diagnose(self) -> dict:
        return self.web.diagnose()

    def close(self) -> None:
        if self._api is not None:
            self._api.close()
            self._api = None
