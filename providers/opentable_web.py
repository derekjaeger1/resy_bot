"""Browser-backed OpenTable fallback for internal/private use.

This transport uses OpenTable's normal visible consumer reservation flow.
It deliberately does NOT implement stealth patches, CAPTCHA solving,
fingerprint spoofing, or other anti-bot bypasses. If OpenTable presents a
challenge, the caller receives OpenTableChallenge and should ask the user to
re-authenticate normally.

The browser dependency is imported lazily so the existing app can continue to
run without Playwright until this transport is explicitly enabled.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote_plus, urlencode

from .models import BookingResult, ProviderAvailability, ProviderSlot

logger = logging.getLogger(__name__)


class OpenTableWebError(RuntimeError):
    pass


class OpenTableChallenge(OpenTableWebError):
    pass


class OpenTableUserActionRequired(OpenTableWebError):
    """The normal consumer flow needs a user step we will not bypass."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class OpenTableWebConfig:
    profile_dir: str
    headless: bool = True
    timeout_ms: int = 15000


class OpenTableWebClient:
    provider = "opentable"
    base_url = "https://www.opentable.com"

    def __init__(self, config: OpenTableWebConfig):
        self.config = config

    def _pause_file(self) -> Path:
        return Path(self.config.profile_dir) / ".provider-paused"

    def _require_unpaused(self) -> None:
        if self._pause_file().exists():
            raise OpenTableChallenge(
                "OpenTable automation is paused after an access or verification signal. "
                "Use OpenTable directly until authorized access is available."
            )

    def _pause_on_challenge(self, message: str) -> None:
        marker = self._pause_file()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch(exist_ok=True)
        raise OpenTableChallenge(message)

    def _navigate(self, page, url: str) -> None:
        self._require_unpaused()
        response = page.goto(url, wait_until="domcontentloaded")
        if response and response.status in (401, 403, 429):
            self._pause_on_challenge(
                f"OpenTable returned HTTP {response.status}. Automated access paused."
            )

    @staticmethod
    def reservation_url(
        restaurant_ref: int | str,
        *,
        date_time: str,
        party_size: int,
    ) -> str:
        """Build a normal OpenTable consumer URL from either RID or /r/ profile."""
        ref = str(restaurant_ref or "").strip()

        # Current consumer search commonly exposes canonical /r/<slug> links
        # rather than a numeric RID. The browser fallback can use that profile
        # URL directly; no private endpoint is required.
        if ref.startswith("http://") or ref.startswith("https://"):
            base = ref
        elif ref.startswith("/r/"):
            base = f"{OpenTableWebClient.base_url}{ref}"
        elif ref.startswith("r/"):
            base = f"{OpenTableWebClient.base_url}/{ref}"
        elif ref and not ref.isdigit():
            base = f"{OpenTableWebClient.base_url}/r/{ref.lstrip('/')}"
        else:
            params = {
                "rid": ref,
                "datetime": date_time,
                "covers": str(party_size),
            }
            return (
                f"{OpenTableWebClient.base_url}/restref/client/?"
                f"{urlencode(params)}"
            )

        separator = "&" if "?" in base else "?"
        params = {
            "dateTime": date_time,
            "covers": str(party_size),
        }
        return f"{base}{separator}{urlencode(params)}"

    @staticmethod
    def _profile_slug_candidates(query: str) -> list[str]:
        """Best-effort canonical OpenTable /r/ slug candidates for NYC."""
        raw = (query or "").strip().lower()
        raw = raw.replace("’", "'")
        # OpenTable slugs generally drop apostrophes rather than replacing them.
        no_apostrophe = raw.replace("'", "")
        tokens = re.findall(r"[a-z0-9]+", raw)
        candidates = []

        def add(base: str):
            base = re.sub(r"[^a-z0-9-]+", "-", base).strip("-")
            if not base:
                return
            for slug in (f"{base}-new-york", base):
                if slug not in candidates:
                    candidates.append(slug)

        add(re.sub(r"\s+", "-", no_apostrophe))

        # If the user typed "d or" rather than "d'or", OpenTable commonly
        # canonicalizes that as "dor".
        merged = []
        i = 0
        while i < len(tokens):
            if (
                i + 1 < len(tokens)
                and len(tokens[i]) == 1
                and tokens[i] in {"d", "l"}
            ):
                merged.append(tokens[i] + tokens[i + 1])
                i += 2
            else:
                merged.append(tokens[i])
                i += 1
        add("-".join(merged))
        return candidates[:4]

    @staticmethod
    def _parse_time_label(label: str, day: str) -> Optional[datetime]:
        raw = " ".join((label or "").split()).upper()
        match = re.search(r"\b(\d{1,2}):(\d{2})\s*(AM|PM)\b", raw)
        if not match:
            return None
        try:
            return datetime.strptime(
                f"{day} {match.group(1)}:{match.group(2)} {match.group(3)}",
                "%Y-%m-%d %I:%M %p",
            )
        except ValueError:
            return None

    @staticmethod
    def _challenge_present(page) -> bool:
        """Detect visible challenge pages without attempting to bypass them."""
        checks = [
            "verify you are human",
            "are you a human",
            "captcha",
            "access denied",
            "unusual traffic",
            "security check",
        ]
        try:
            body = (page.locator("body").inner_text(timeout=1500) or "").lower()
        except Exception:
            return False
        return any(term in body for term in checks)

    def search_restaurants(
        self,
        query: str,
        *,
        latitude: float = 40.7128,
        longitude: float = -74.0060,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Search OpenTable's visible consumer results and return restaurant IDs."""
        q = (query or "").strip()
        if len(q) < 2:
            return []

        self._require_unpaused()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise OpenTableWebError("Playwright/Chromium is not installed.") from exc

        today = datetime.now().strftime("%Y-%m-%d")
        params = {
            "term": q,
            "covers": "2",
            "dateTime": f"{today}T19:00:00",
            "latitude": str(latitude),
            "longitude": str(longitude),
            "metroId": "8",
            "sortBy": "web_conversion",
        }
        url = f"{self.base_url}/s?{urlencode(params)}"

        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.config.headless)
            context = browser.new_context()
            page = context.new_page()
            page.set_default_timeout(self.config.timeout_ms)
            try:
                self._navigate(page, url)
                page.wait_for_timeout(1600)

                if self._challenge_present(page):
                    self._pause_on_challenge(
                        "OpenTable requires normal verification before search can continue."
                    )

                # Preferred path: restaurant result cards exposing a data-rid.
                cards = page.locator("[data-rid]")
                for idx in range(min(cards.count(), 60)):
                    card = cards.nth(idx)
                    rid = card.get_attribute("data-rid")
                    if not rid or not str(rid).isdigit() or str(rid) in seen:
                        continue
                    try:
                        text = " ".join((card.inner_text(timeout=400) or "").split())
                    except Exception:
                        text = ""
                    if not text:
                        continue
                    name = ""
                    try:
                        heading = card.locator("h1,h2,h3,[role='heading']").first
                        if heading.count():
                            name = " ".join((heading.inner_text(timeout=250) or "").split())
                    except Exception:
                        pass
                    if not name:
                        try:
                            first_link = card.locator("a").first
                            if first_link.count():
                                name = " ".join((first_link.inner_text(timeout=250) or "").split())
                        except Exception:
                            pass
                    name = (name or text)[:160]
                    if q.lower() not in text.lower() and q.lower() not in name.lower():
                        continue
                    seen.add(str(rid))
                    results.append({
                        "id": str(rid),
                        "name": name[:160],
                        "neighborhood": "",
                        "cuisine": "",
                        "url_slug": "",
                        "provider": self.provider,
                    })
                    if len(results) >= limit:
                        break

                # Current OpenTable consumer search commonly links restaurants as
                # /r/<slug>. Older/alternate flows may still expose ?rid=.
                if len(results) < limit:
                    anchors = page.locator("a[href]")
                    for idx in range(min(anchors.count(), 350)):
                        a = anchors.nth(idx)
                        href = (a.get_attribute("href") or "").strip()
                        rid_match = re.search(r"[?&]rid=(\d+)", href)
                        profile_match = re.search(r"(/r/[^?#]+)", href)

                        if rid_match:
                            restaurant_ref = rid_match.group(1)
                        elif profile_match:
                            restaurant_ref = profile_match.group(1)
                        else:
                            continue

                        if restaurant_ref in seen:
                            continue

                        text = ""
                        try:
                            text = " ".join((a.inner_text(timeout=250) or "").split())
                        except Exception:
                            pass

                        # Restaurant-name anchors can be nested around images;
                        # inspect the nearest result container for the heading/text.
                        container_text = ""
                        container_name = ""
                        try:
                            container = a.locator(
                                "xpath=ancestor::*[self::article or self::li or @data-testid][1]"
                            )
                            if container.count():
                                container_text = " ".join(
                                    (container.inner_text(timeout=350) or "").split()
                                )
                                heading = container.locator(
                                    "h1,h2,h3,[role='heading']"
                                ).first
                                if heading.count():
                                    container_name = " ".join(
                                        (heading.inner_text(timeout=250) or "").split()
                                    )
                        except Exception:
                            pass

                        haystack = f"{text} {container_name} {container_text}".lower()
                        if q.lower() not in haystack:
                            continue

                        name = (container_name or text).strip()
                        if not name and profile_match:
                            slug = profile_match.group(1).split("/r/", 1)[1]
                            name = slug.replace("-", " ").title()
                        if not name:
                            continue

                        seen.add(restaurant_ref)
                        results.append({
                            "id": restaurant_ref,
                            "name": name[:160],
                            "neighborhood": "",
                            "cuisine": "",
                            "url_slug": (
                                href if href.startswith("http")
                                else f"{self.base_url}{href}"
                            ),
                            "provider": self.provider,
                        })
                        if len(results) >= limit:
                            break
                # Last-resort normal-web fallback: probe likely canonical /r/ URLs.
                # This avoids depending on OpenTable's search result DOM for exact
                # restaurant-name searches while still using only visible public pages.
                if not results:
                    normalized_q = re.sub(r"[^a-z0-9]+", "", q.lower())
                    for slug in self._profile_slug_candidates(q):
                        profile_url = f"{self.base_url}/r/{slug}"
                        try:
                            self._navigate(page, profile_url)
                            page.wait_for_timeout(700)
                            if self._challenge_present(page):
                                self._pause_on_challenge("OpenTable verification required. Automated access paused.")

                            heading = ""
                            try:
                                h = page.locator("h1").first
                                if h.count():
                                    heading = " ".join(
                                        (h.inner_text(timeout=350) or "").split()
                                    )
                            except Exception:
                                pass

                            normalized_heading = re.sub(
                                r"[^a-z0-9]+", "", heading.lower()
                            )
                            if (
                                heading
                                and normalized_q
                                and (
                                    normalized_q == normalized_heading
                                    or normalized_q in normalized_heading
                                    or normalized_heading in normalized_q
                                )
                            ):
                                results.append({
                                    "id": f"/r/{slug}",
                                    "name": heading[:160],
                                    "neighborhood": "",
                                    "cuisine": "",
                                    "url_slug": page.url,
                                    "provider": self.provider,
                                })
                                break
                        except OpenTableChallenge:
                            raise
                        except Exception:
                            continue
            finally:
                context.close()
                browser.close()

        logger.info(
            "OpenTable search q=%r returned %d visible matches: %s",
            q,
            len(results),
            [item.get("id") for item in results[:5]],
        )
        return results

    @staticmethod
    def _fill_first(page, selectors: list[str], value: str) -> bool:
        for selector in selectors:
            try:
                node = page.locator(selector).first
                if node.count() and node.is_visible():
                    node.fill(value)
                    return True
            except Exception:
                continue
        return False

    def book_visible_slot(
        self,
        rid: int | str,
        *,
        day: str,
        time_24h: str,
        party_size: int,
        first_name: str,
        last_name: str,
        email: str,
        phone: str,
    ) -> BookingResult:
        """Book an ordinary table through OpenTable's visible consumer checkout.

        No anti-bot bypass is attempted. Secured/prepaid flows and verification
        challenges are surfaced as user-action-required so the watch can stay active.
        """
        self._require_unpaused()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise OpenTableWebError("Playwright/Chromium is not installed.") from exc

        profile = Path(self.config.profile_dir)
        profile.mkdir(parents=True, exist_ok=True)
        url = self.booking_url(
            rid,
            day=day,
            time_24h=time_24h,
            party_size=party_size,
        )
        target_label = datetime.strptime(time_24h, "%H:%M").strftime("%-I:%M %p")

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                headless=self.config.headless,
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(self.config.timeout_ms)

            try:
                self._navigate(page, url)
                page.wait_for_timeout(1200)

                if self._challenge_present(page):
                    self._pause_on_challenge(
                        "OpenTable requested human verification for this session."
                    )

                # If the hand-off lands on a slot list, select the exact requested time.
                time_re = re.compile(
                    rf"^\s*{re.escape(target_label)}(?:\s|$)",
                    re.IGNORECASE,
                )
                clicked_time = False
                for role in ("button", "link"):
                    try:
                        candidates = page.get_by_role(role, name=time_re)
                        if candidates.count():
                            candidates.first.click()
                            clicked_time = True
                            page.wait_for_timeout(900)
                            break
                    except Exception:
                        continue

                if self._challenge_present(page):
                    self._pause_on_challenge(
                        "OpenTable requested human verification during checkout."
                    )

                body = ""
                try:
                    body = (page.locator("body").inner_text(timeout=1500) or "").lower()
                except Exception:
                    pass

                # We deliberately do not auto-submit a financial commitment in the
                # browser fallback. Official API mode can support those later.
                payment_terms = (
                    "credit card required",
                    "card required",
                    "deposit",
                    "prepaid",
                    "pre-pay",
                    "non-refundable",
                )
                if any(term in body for term in payment_terms):
                    raise OpenTableUserActionRequired(
                        "payment",
                        "This OpenTable reservation requires a card, deposit, or prepayment.",
                    )

                # Prefer guest checkout when OpenTable offers it.
                for label in ("Continue as guest", "Book as guest", "Guest"):
                    try:
                        guest = page.get_by_role("button", name=re.compile(label, re.I))
                        if guest.count() and guest.first.is_visible():
                            guest.first.click()
                            page.wait_for_timeout(500)
                            break
                    except Exception:
                        continue

                filled_first = self._fill_first(page, [
                    "input[autocomplete='given-name']",
                    "input[name*='first' i]",
                    "input[id*='first' i]",
                ], first_name)
                filled_last = self._fill_first(page, [
                    "input[autocomplete='family-name']",
                    "input[name*='last' i]",
                    "input[id*='last' i]",
                ], last_name)
                filled_email = self._fill_first(page, [
                    "input[type='email']",
                    "input[autocomplete='email']",
                    "input[name*='email' i]",
                ], email)
                filled_phone = self._fill_first(page, [
                    "input[type='tel']",
                    "input[autocomplete='tel']",
                    "input[name*='phone' i]",
                ], phone)

                if not all((filled_first, filled_last, filled_email, filled_phone)):
                    body_now = ""
                    try:
                        body_now = (page.locator("body").inner_text(timeout=1000) or "").lower()
                    except Exception:
                        pass
                    if "sign in" in body_now or "log in" in body_now:
                        raise OpenTableUserActionRequired(
                            "login",
                            "OpenTable requires an authenticated session for this checkout.",
                        )
                    raise OpenTableWebError(
                        "OpenTable checkout fields were not available in the expected guest flow."
                    )

                confirm_re = re.compile(
                    r"(complete|confirm|make|book|reserve).*(reservation|table)|"
                    r"(reservation|table).*(complete|confirm|book|reserve)",
                    re.IGNORECASE,
                )
                confirm = page.get_by_role("button", name=confirm_re)
                if not confirm.count():
                    raise OpenTableWebError("Could not find OpenTable's confirmation button.")

                confirm.first.click()
                page.wait_for_timeout(2200)

                if self._challenge_present(page):
                    self._pause_on_challenge(
                        "OpenTable requested human verification when confirming the reservation."
                    )

                confirmation_text = ""
                try:
                    confirmation_text = page.locator("body").inner_text(timeout=1500) or ""
                except Exception:
                    pass

                lower = confirmation_text.lower()
                success_terms = (
                    "reservation confirmed",
                    "you're booked",
                    "you’re booked",
                    "booking confirmed",
                    "reservation is confirmed",
                )
                if not any(term in lower for term in success_terms):
                    raise OpenTableWebError(
                        "OpenTable did not return a visible booking confirmation; watch remains active."
                    )

                conf_match = re.search(
                    r"confirmation(?:\s+number)?\s*[:#]?\s*([A-Z0-9-]{4,})",
                    confirmation_text,
                    re.IGNORECASE,
                )
                confirmation = conf_match.group(1) if conf_match else None

                return BookingResult(
                    provider=self.provider,
                    restaurant_id=str(rid),
                    confirmation_number=confirmation,
                    date_time=datetime.strptime(
                        f"{day} {time_24h}", "%Y-%m-%d %H:%M"
                    ),
                    party_size=party_size,
                    manage_reservation_url=page.url,
                    message="Booked through OpenTable consumer checkout",
                    raw={
                        "source": "consumer-web",
                        "clicked_time": clicked_time,
                        "checkout_url": page.url,
                    },
                )
            finally:
                context.close()

    def get_availability(
        self,
        rid: int | str,
        *,
        day: str,
        party_size: int,
        pivot_time: str = "19:00",
    ) -> ProviderAvailability:
        """Read visible reservation-time buttons from the normal consumer page.

        This is intentionally a standard browser flow. It does not call or
        reverse-engineer OpenTable's private frontend APIs.
        """
        self._require_unpaused()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise OpenTableWebError(
                "Browser transport is not installed. Install Playwright and "
                "Chromium before enabling OpenTable web mode."
            ) from exc

        profile = Path(self.config.profile_dir)
        profile.mkdir(parents=True, exist_ok=True)
        url = self.reservation_url(
            rid,
            date_time=f"{day}T{pivot_time}",
            party_size=party_size,
        )

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                headless=self.config.headless,
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(self.config.timeout_ms)
            try:
                self._navigate(page, url)
                page.wait_for_timeout(1200)

                if self._challenge_present(page):
                    self._pause_on_challenge(
                        "OpenTable requires normal user verification or "
                        "re-authentication for this browser session."
                    )

                # OpenTable exposes bookable times as visible controls in its
                # consumer UI. Parse only visible text that looks like a time.
                candidates = page.locator("button:visible, a:visible")
                slots: list[ProviderSlot] = []
                seen: set[tuple[str, str]] = set()

                for idx in range(candidates.count()):
                    node = candidates.nth(idx)
                    try:
                        label = node.inner_text(timeout=500)
                    except Exception:
                        continue
                    parsed = self._parse_time_label(label, day)
                    if parsed is None:
                        continue
                    key = (parsed.isoformat(), label.strip())
                    if key in seen:
                        continue
                    seen.add(key)

                    slots.append(
                        ProviderSlot(
                            provider=self.provider,
                            restaurant_id=str(rid),
                            date_time=parsed,
                            party_size=party_size,
                            raw={
                                "source": "consumer-web",
                                "label": label.strip(),
                                "url": url,
                            },
                        )
                    )

                return ProviderAvailability(
                    provider=self.provider,
                    restaurant_id=str(rid),
                    slots=sorted(slots, key=lambda slot: slot.date_time),
                    raw={"source": "consumer-web", "url": url},
                )
            finally:
                context.close()

    def booking_url(
        self,
        rid: int | str,
        *,
        day: str,
        time_24h: str,
        party_size: int,
    ) -> str:
        """Return the normal OpenTable checkout hand-off for a chosen slot."""
        return self.reservation_url(
            rid,
            date_time=f"{day}T{time_24h}",
            party_size=party_size,
        )
