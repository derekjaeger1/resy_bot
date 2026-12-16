"""Resy API client for making reservation requests."""

import httpx
import threading
import time as time_module
from typing import Optional
from datetime import datetime, time

from .models import (
    ResyCredentials,
    Slot,
    ReservationDetails,
    ReservationRequest,
    TimePreference,
)
from config import (
    RESY_API_BASE,
    REQUEST_TIMEOUT_SECONDS,
    USER_AGENT,
    RESY_API_KEY,
    RESY_GLOBAL_MIN_REQUEST_INTERVAL_SECONDS,
    RESY_FIND_CACHE_SECONDS,
    RESY_BACKOFF_BASE_SECONDS,
    RESY_MAX_BACKOFF_SECONDS,
)


class ResyClientError(Exception):
    """Base exception for Resy client errors."""
    pass


class AuthenticationError(ResyClientError):
    """Raised when authentication fails."""
    pass


class BookingError(ResyClientError):
    """Raised when booking fails."""
    pass


class ExistingReservationConflict(BookingError):
    """Resy refused because the account already holds a table there that day."""
    pass


class ResyProtectionTriggered(ResyClientError):
    """Raised when Resy signals that automation should stop/back off."""
    pass


def login(email: str, password: str) -> ResyCredentials:
    """
    Log in to Resy with email/password and return credentials.

    Args:
        email: Resy account email
        password: Resy account password

    Returns:
        ResyCredentials with api_key and auth_token

    Raises:
        AuthenticationError: If login fails
    """
    headers = {
        "Authorization": f'ResyAPI api_key="{RESY_API_KEY}"',
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://resy.com",
        "Referer": "https://resy.com/",
    }

    data = {
        "email": email,
        "password": password,
    }

    with httpx.Client(base_url=RESY_API_BASE, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        response = client.post("/3/auth/password", data=data, headers=headers)

        if response.status_code != 200:
            error_msg = "Invalid email or password"
            try:
                error_data = response.json()
                error_msg = error_data.get("message", error_msg)
            except Exception:
                pass
            raise AuthenticationError(error_msg)

        result = response.json()
        auth_token = result.get("token")

        if not auth_token:
            raise AuthenticationError("No auth token in response")

        # Get payment method ID if available
        payment_method_id = result.get("payment_method_id")

        return ResyCredentials(
            api_key=RESY_API_KEY,
            auth_token=auth_token,
            payment_method_id=payment_method_id,
        )


def search_venues(query: str, location: str = "new york") -> list[dict]:
    """
    Search for venues by name (no authentication required).

    Args:
        query: Restaurant name to search for
        location: City to search in (default: new york)

    Returns:
        List of venue dicts with id, name, neighborhood, cuisine
    """
    headers = {
        "Authorization": f'ResyAPI api_key="{RESY_API_KEY}"',
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://resy.com",
        "Referer": "https://resy.com/",
    }

    # Use the venue search endpoint with POST
    json_data = {
        "query": query,
        "geo": {"latitude": 40.7128, "longitude": -74.0060},
        "types": ["venue"],
        "per_page": 10,
    }

    with httpx.Client(base_url=RESY_API_BASE, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        response = client.post("/3/venuesearch/search", json=json_data, headers=headers)

        if response.status_code != 200:
            # Try alternative endpoint
            params = {"query": query, "lat": "40.7128", "long": "-74.0060"}
            response = client.get("/2/search", params=params, headers=headers)

            if response.status_code != 200:
                return []

            data = response.json()
            venues = []
            for venue in data.get("search", {}).get("venues", []):
                venues.append({
                    "id": venue.get("venue_id") or venue.get("id"),
                    "name": venue.get("name"),
                    "neighborhood": venue.get("neighborhood") or venue.get("location", {}).get("name", ""),
                    "cuisine": venue.get("cuisine", ""),
                    "url_slug": venue.get("url_slug", ""),
                })
            return venues

        data = response.json()
        venues = []

        for hit in data.get("search", {}).get("hits", []):
            # Data is directly in hit, not in _source
            venue_id = hit.get("id", {})
            if isinstance(venue_id, dict):
                venue_id = venue_id.get("resy")

            cuisine = hit.get("cuisine", [])
            if isinstance(cuisine, list) and cuisine:
                cuisine = cuisine[0]
            else:
                cuisine = ""

            venues.append({
                "id": venue_id,
                "name": hit.get("name"),
                "neighborhood": hit.get("neighborhood", ""),
                "cuisine": cuisine,
                "url_slug": hit.get("url_slug", ""),
                "city_slug": (hit.get("location") or {}).get("url_slug", "")
                if isinstance(hit.get("location"), dict) else "",
            })

        return venues


def lookup_venue_by_slug(url_slug: str, location: str = "new-york-ny") -> Optional[dict]:
    """Resolve a resy.com venue URL (city slug + venue slug) to a venue record."""
    headers = {
        "Authorization": f'ResyAPI api_key="{RESY_API_KEY}"',
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Origin": "https://resy.com",
        "Referer": "https://resy.com/",
    }
    with httpx.Client(base_url=RESY_API_BASE, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        response = client.get(
            "/3/venue", params={"url_slug": url_slug, "location": location}, headers=headers
        )
        if response.status_code != 200:
            return None
        data = response.json()
    venue_id = data.get("id")
    if isinstance(venue_id, dict):
        venue_id = venue_id.get("resy")
    if not venue_id:
        return None
    location_info = data.get("location") or {}
    return {
        "id": venue_id,
        "name": data.get("name") or url_slug.replace("-", " ").title(),
        "neighborhood": location_info.get("neighborhood") or "",
        "cuisine": data.get("type") or "",
        "url_slug": data.get("url_slug") or url_slug,
        "city_slug": location,
    }


class ResyClient:
    """Client for interacting with the Resy API.

    Two pacing profiles share one class:

    * the continuous watcher uses the defaults: a global minimum gap between
      requests, a short availability cache, and a cooldown on server errors;
    * the drop sniper passes its own ``min_interval`` and disables the cache,
      because it only runs for a few seconds around a verified release.

    Booking calls (details + book) are never delayed by pacing: once a table
    is found, waiting only loses it. A 403/429 from Resy stops everything for
    a cooldown in both profiles.
    """

    # One gate per process/account so multiple watches cannot create bursts.
    _request_lock = threading.Lock()
    _last_request_monotonic = 0.0
    _cooldown_until_monotonic = 0.0
    _backoff_level = 0

    def __init__(
        self,
        credentials: ResyCredentials,
        *,
        min_interval: Optional[float] = None,
        find_cache_seconds: Optional[float] = None,
        cooldown_on_server_error: bool = True,
    ):
        self.credentials = credentials
        self.min_interval = (
            RESY_GLOBAL_MIN_REQUEST_INTERVAL_SECONDS if min_interval is None else min_interval
        )
        self.find_cache_seconds = (
            RESY_FIND_CACHE_SECONDS if find_cache_seconds is None else find_cache_seconds
        )
        self.cooldown_on_server_error = cooldown_on_server_error
        self._client: Optional[httpx.Client] = None
        self._find_cache: dict[tuple, tuple[float, list[Slot]]] = {}

    @property
    def client(self) -> httpx.Client:
        """Get or create the HTTP client."""
        if self._client is None:
            self._client = httpx.Client(
                base_url=RESY_API_BASE,
                timeout=REQUEST_TIMEOUT_SECONDS,
                headers=self._get_headers(),
            )
        return self._client

    def _get_headers(self) -> dict:
        """Get headers for API requests."""
        return {
            "Authorization": f'ResyAPI api_key="{self.credentials.api_key}"',
            "X-Resy-Auth-Token": self.credentials.auth_token,
            "X-Resy-Universal-Auth": self.credentials.auth_token,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://resy.com",
            "Referer": "https://resy.com/",
        }

    @classmethod
    def cooldown_remaining(cls) -> float:
        """Seconds left on the rate-limit cooldown (0 when requests may flow)."""
        return max(0.0, cls._cooldown_until_monotonic - time_module.monotonic())

    @classmethod
    def clear_cooldown(cls) -> None:
        cls._cooldown_until_monotonic = 0.0
        cls._backoff_level = 0

    def _before_request(self, urgent: bool = False) -> None:
        """Honor any active cooldown, then pace non-urgent requests."""
        cls = type(self)
        remaining = cls.cooldown_remaining()
        if remaining > 0:
            raise ResyProtectionTriggered(
                f"Resy requests are paused for {remaining:.0f}s after a rate-limit signal."
            )
        if urgent or self.min_interval <= 0:
            cls._last_request_monotonic = time_module.monotonic()
            return
        with cls._request_lock:
            wait_for = self.min_interval - (
                time_module.monotonic() - cls._last_request_monotonic
            )
            if wait_for > 0:
                time_module.sleep(wait_for)
            cls._last_request_monotonic = time_module.monotonic()

    def _start_cooldown(self, response: httpx.Response, max_level: int) -> float:
        cls = type(self)
        cls._backoff_level = min(cls._backoff_level + 1, max_level)
        cooldown = min(
            RESY_BACKOFF_BASE_SECONDS * (2 ** (cls._backoff_level - 1)),
            RESY_MAX_BACKOFF_SECONDS,
        )
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                cooldown = max(cooldown, float(retry_after))
            except (TypeError, ValueError):
                pass
        cls._cooldown_until_monotonic = time_module.monotonic() + cooldown
        return cooldown

    def _record_response(self, response: httpx.Response) -> None:
        """Translate Resy status codes into the right kind of stop."""
        cls = type(self)
        status = response.status_code

        # An expired or revoked login is not a rate limit: waiting will not
        # fix it, the user has to reconnect.
        if status in {401, 419}:
            raise AuthenticationError(
                "Resy session expired. Reconnect your Resy account in Settings."
            )

        if status in {403, 429}:
            cooldown = self._start_cooldown(response, max_level=8)
            raise ResyProtectionTriggered(
                f"Resy returned HTTP {status}; requests paused for {cooldown:.0f}s."
            )

        if 500 <= status <= 599:
            if self.cooldown_on_server_error:
                cooldown = self._start_cooldown(response, max_level=3)
                raise ResyProtectionTriggered(
                    f"Resy returned HTTP {status}; backing off for {cooldown:.0f}s."
                )
            raise ResyClientError(f"Resy returned HTTP {status}")

        if 200 <= status < 400:
            cls._backoff_level = 0

    def _request(self, method: str, path: str, *, urgent: bool = False, **kwargs) -> httpx.Response:
        self._before_request(urgent=urgent)
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ResyClientError(f"Could not reach Resy: {type(exc).__name__}") from exc
        self._record_response(response)
        return response

    def test_credentials(self) -> bool:
        """Test if the credentials are valid by making a simple API call."""
        try:
            response = self._request("GET", "/2/user")
            return response.status_code == 200
        except Exception:
            return False

    def get_user_info(self) -> dict:
        """Get information about the authenticated user."""
        response = self._request("GET", "/2/user")
        if response.status_code != 200:
            raise AuthenticationError(f"Failed to get user info: {response.text}")
        return response.json()

    def find_slots(
        self,
        venue_id: int,
        party_size: int,
        date: str,
    ) -> list[Slot]:
        """
        Find available reservation slots for a venue.

        Args:
            venue_id: The venue's unique identifier
            party_size: Number of guests
            date: Date in YYYY-MM-DD format

        Returns:
            List of available slots
        """
        params = {
            "lat": "0",
            "long": "0",
            "day": date,
            "party_size": str(party_size),
            "venue_id": str(venue_id),
        }

        cache_key = (str(venue_id), int(party_size), str(date))
        cached = self._find_cache.get(cache_key)
        now_mono = time_module.monotonic()
        if cached and (now_mono - cached[0]) <= self.find_cache_seconds:
            return list(cached[1])

        response = self._request("GET", "/4/find", params=params)

        if response.status_code != 200:
            raise ResyClientError(f"Failed to find slots: {response.text}")

        data = response.json()
        slots = []

        # Parse the response structure
        results = data.get("results", {})
        venues = results.get("venues", [])

        for venue in venues:
            for slot_data in venue.get("slots", []):
                try:
                    config = slot_data.get("config", {})
                    slot = Slot(
                        config_id=str(config.get("id", "")),
                        token=config.get("token", ""),
                        date=date,
                        time_slot=slot_data.get("date", {}).get("start", ""),
                        party_size=party_size,
                        table_type=config.get("type", ""),
                        venue_id=venue_id,
                    )
                    slots.append(slot)
                except Exception:
                    continue

        if self.find_cache_seconds > 0:
            self._find_cache[cache_key] = (time_module.monotonic(), list(slots))
        return slots

    def get_slot_details(self, slot: Slot) -> ReservationDetails:
        """
        Get details for a specific slot needed to complete booking.

        Args:
            slot: The slot to get details for

        Returns:
            Reservation details including book token
        """
        # API requires POST with JSON body and the full token as config_id
        data = {
            "config_id": slot.token,  # Use the full rgs:// token, not the numeric ID
            "day": slot.date,
            "party_size": slot.party_size,
        }

        response = self._request("POST", "/3/details", urgent=True, json=data)

        if response.status_code not in (200, 201):
            raise ResyClientError(f"Failed to get slot details: {response.text}")

        data = response.json()
        book_token = data.get("book_token", {}).get("value", "")

        if not book_token:
            raise ResyClientError("No book token in response")

        # Get payment method if required
        payment_method_id = None
        payment_methods = data.get("user", {}).get("payment_methods", [])
        if payment_methods:
            payment_method_id = payment_methods[0].get("id")

        return ReservationDetails(
            book_token=book_token,
            payment_method_id=payment_method_id or self.credentials.payment_method_id,
        )

    def book_reservation(self, details: ReservationDetails) -> dict:
        """
        Book a reservation using the book token.

        Args:
            details: Reservation details with book token

        Returns:
            Booking confirmation response
        """
        import json as json_module

        data = {
            "book_token": details.book_token,
            "source_id": "resy.com-venue-details",
        }

        if details.payment_method_id:
            data["struct_payment_method"] = json_module.dumps({"id": details.payment_method_id})

        # Book endpoint requires form data, not JSON
        headers = self._get_headers().copy()
        headers["Content-Type"] = "application/x-www-form-urlencoded"

        response = self._request("POST", "/3/book", urgent=True, data=data, headers=headers)

        if response.status_code == 412:
            # Already have a reservation at this restaurant on this date
            try:
                existing = response.json()
            except Exception:
                existing = {}
            raise ExistingReservationConflict(
                f"Conflict: You already have a reservation at {existing.get('venue', {}).get('name', 'this restaurant')} "
                f"on {existing.get('specs', {}).get('day', 'this date')} at {existing.get('specs', {}).get('time_slot', 'another time')}"
            )

        if response.status_code not in (200, 201):
            raise BookingError(f"Failed to book reservation: {response.text[:300]}")

        try:
            return response.json()
        except Exception:
            return {}

    def find_best_slot(
        self,
        venue_id: int,
        party_size: int,
        date: str,
        preferred_times: list[TimePreference],
    ) -> Optional[Slot]:
        """
        Find the best available slot based on time preferences.

        Uses fuzzy matching within each preference's time window (default ±60 min).
        Returns the slot closest to the preferred time.

        Args:
            venue_id: Venue identifier
            party_size: Number of guests
            date: Date in YYYY-MM-DD format
            preferred_times: List of time preferences in priority order

        Returns:
            Best matching slot or None if no slots available
        """
        slots = self.find_slots(venue_id, party_size, date)

        if not slots:
            return None

        # If no preferences, return first available
        if not preferred_times:
            return slots[0]

        # Find the best match across all preferences
        # Score by: (preference priority * 1000) + time difference
        # This ensures earlier preferences win ties
        best_slot = None
        best_score = float('inf')

        for pref_index, pref in enumerate(preferred_times):
            for slot in slots:
                if pref.matches(slot):  # Within time window AND matches table type
                    diff = pref.time_difference_minutes(slot)
                    if diff is not None:
                        score = (pref_index * 1000) + diff
                        if score < best_score:
                            best_score = score
                            best_slot = slot

        # Safety: never return a slot outside the user's requested windows.
        return best_slot

    def get_reservations(self) -> list[dict]:
        """
        Get all upcoming reservations for the authenticated user.

        Returns:
            List of reservation dicts with details
        """
        import re

        response = self._request("GET", "/3/user/reservations")

        if response.status_code != 200:
            raise ResyClientError(f"Failed to get reservations: {response.text}")

        data = response.json()
        reservations = []

        for res in data.get("reservations", []):
            venue = res.get("venue", {})
            config = res.get("config", {})

            # Prefer structured venue data; fall back to the share message.
            venue_name = (
                venue.get("name")
                or venue.get("venue_name")
                or "Unknown"
            )
            share = res.get("share", {})
            generic_msg = share.get("generic_message", "")
            if venue_name == "Unknown" and generic_msg:
                match = re.search(r"for (.+?) on ", generic_msg)
                if match:
                    venue_name = match.group(1)

            # Get cancellation cutoff date
            cancellation = res.get("cancellation", {})
            cutoff = cancellation.get("date_refund_cut_off")
            if cutoff:
                # Format: "2026-02-08T18:00:00Z" -> "Feb 8 at 1:00 PM"
                try:
                    from datetime import datetime as dt
                    cutoff_dt = dt.fromisoformat(cutoff.replace("Z", "+00:00"))
                    cutoff = cutoff_dt.strftime("%b %d at %I:%M %p")
                except Exception:
                    pass

            reservations.append({
                "resy_token": res.get("resy_token"),
                "venue_name": venue_name,
                "venue_id": venue.get("id"),
                "date": res.get("day"),
                "time": res.get("time_slot"),
                "party_size": res.get("num_seats"),
                "table_type": config.get("type", ""),
                "neighborhood": venue.get("neighborhood") or venue.get("location", {}).get("name", ""),
                "reservation_id": res.get("reservation_id"),
                "cancellation_allowed": cancellation.get("allowed", False),
                "cancellation_cutoff": cutoff,
            })

        return reservations

    def cancel_reservation(self, resy_token: str) -> bool:
        """
        Cancel a reservation by its resy_token.

        Args:
            resy_token: The unique token for the reservation

        Returns:
            True if cancellation was successful

        Raises:
            ResyClientError: If cancellation fails
        """
        # Cancel endpoint requires form data
        headers = self._get_headers().copy()
        headers["Content-Type"] = "application/x-www-form-urlencoded"

        data = {"resy_token": resy_token}

        response = self._request("POST", "/3/cancel", data=data, headers=headers)

        if response.status_code not in (200, 201, 204):
            error_msg = f"Failed to cancel reservation: {response.text}"
            try:
                error_data = response.json()
                error_msg = error_data.get("message", error_msg)
            except Exception:
                pass
            raise ResyClientError(error_msg)

        return True

    def close(self):
        """Close the HTTP client."""
        if self._client:
            self._client.close()
            self._client = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
