"""Browser-backed OpenTable transport.

This drives OpenTable's normal consumer website the way a person would:
open the restaurant page, read the visible time buttons, and complete the
ordinary guest checkout.

It deliberately does NOT implement stealth patches, CAPTCHA solving,
fingerprint spoofing, proxy rotation, or any other anti-bot bypass. When
OpenTable refuses the connection or shows a verification page, the transport
stops, pauses itself for a growing cooldown, and reports why.

One Chromium instance is shared by every search, availability check and
booking, and is closed after a short idle period. Playwright's sync API is
bound to the thread that created it, so all browser work runs on one
dedicated worker thread.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time as time_module
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from .models import BookingResult, ProviderAvailability, ProviderSlot

logger = logging.getLogger(__name__)


class OpenTableWebError(RuntimeError):
    pass


class OpenTableChallenge(OpenTableWebError):
    """OpenTable refused or challenged the session; automation is paused."""

    def __init__(self, message: str, *, paused_until: Optional[float] = None):
        super().__init__(message)
        self.paused_until = paused_until


class OpenTableUserActionRequired(OpenTableWebError):
    """The normal consumer flow needs a user step we will not bypass."""

    def __init__(self, reason: str, message: str, *, url: Optional[str] = None):
        super().__init__(message)
        self.reason = reason
        self.url = url


class OpenTableSlotGone(OpenTableWebError):
    """The chosen time was taken before checkout completed."""


class OpenTableBookingUnverified(OpenTableWebError):
    """Checkout was submitted but no confirmation appeared."""

    def __init__(self, message: str, *, url: Optional[str] = None):
        super().__init__(message)
        self.url = url


@dataclass
class OpenTableWebConfig:
    profile_dir: str
    headless: bool = True
    timeout_ms: int = 15000
    channel: str = ""
    executable_path: str = ""
    cooldown_base_seconds: int = 900
    cooldown_max_seconds: int = 21600
    idle_close_seconds: int = 90


# Chromium network errors that mean OpenTable's edge dropped the connection,
# as opposed to a local DNS/timeout problem.
_EDGE_REFUSAL_ERRORS = (
    "ERR_HTTP2_PROTOCOL_ERROR",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_EMPTY_RESPONSE",
    "ERR_HTTP_RESPONSE_CODE_FAILURE",
)

_CHALLENGE_TERMS = (
    "verify you are human",
    "are you a human",
    "captcha",
    "access denied",
    "unusual traffic",
    "security check",
    "press & hold",
    "press and hold",
)

_PAYMENT_TERMS = (
    "credit card required",
    "card required",
    "credit card is required",
    "deposit",
    "prepaid",
    "pre-pay",
    "non-refundable",
)

_SUCCESS_TERMS = (
    "reservation confirmed",
    "you're booked",
    "you’re booked",
    "booking confirmed",
    "reservation is confirmed",
    "you're all set",
    "you’re all set",
)

_GONE_TERMS = (
    "no longer available",
    "is not available",
    "just booked",
    "already been booked",
    "select another time",
)

# Collects every visible control that is either a checkout link or looks like
# a time button, in one round trip.
_COLLECT_SLOTS_JS = r"""
() => {
  const out = [];
  const timeRe = /^\s*\d{1,2}:\d{2}\s*(AM|PM)\b/i;
  for (const el of document.querySelectorAll('a[href], button')) {
    const box = el.getBoundingClientRect();
    if (!box.width || !box.height) continue;
    const text = (el.innerText || el.textContent || '').trim().slice(0, 80);
    const href = el.getAttribute('href') || '';
    const checkout = href.includes('/booking/details');
    if (!checkout && !timeRe.test(text)) continue;
    out.push({ text, href, checkout });
  }
  return out;
}
"""


class _BrowserWorker:
    """Runs callables against one persistent Chromium context on one thread."""

    def __init__(self, config: OpenTableWebConfig):
        self.config = config
        self._queue: "queue.Queue[tuple[Callable, Future]]" = queue.Queue()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def submit(self, fn: Callable[[Any], Any], timeout: float = 120.0):
        future: Future = Future()
        with self._lock:
            self._queue.put((fn, future))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="opentable-browser", daemon=True
                )
                self._thread.start()
        return future.result(timeout=timeout)

    def _drain(self, exc: Exception) -> None:
        while True:
            try:
                _, future = self._queue.get_nowait()
            except queue.Empty:
                return
            if not future.done():
                future.set_exception(exc)

    def _run(self) -> None:
        playwright = None
        context = None
        try:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise OpenTableWebError(
                    "The browser runtime (Playwright/Chromium) is not installed."
                ) from exc

            profile = Path(self.config.profile_dir)
            profile.mkdir(parents=True, exist_ok=True)
            playwright = sync_playwright().start()
            launch_args: dict[str, Any] = {
                "user_data_dir": str(profile),
                "headless": self.config.headless,
            }
            if self.config.executable_path:
                launch_args["executable_path"] = self.config.executable_path
                if self.config.headless:
                    launch_args["args"] = ["--headless=new"]
            elif self.config.channel:
                launch_args["channel"] = self.config.channel
            context = playwright.chromium.launch_persistent_context(**launch_args)
            context.set_default_timeout(self.config.timeout_ms)
        except Exception as exc:
            first_line = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
            error = exc if isinstance(exc, OpenTableWebError) else OpenTableWebError(
                f"Could not start the browser: {first_line}"
            )
            with self._lock:
                self._drain(error)
                self._thread = None
            if playwright:
                try:
                    playwright.stop()
                except Exception:
                    pass
            return

        try:
            while True:
                try:
                    fn, future = self._queue.get(timeout=self.config.idle_close_seconds)
                except queue.Empty:
                    with self._lock:
                        if self._queue.empty():
                            self._thread = None
                            break
                    continue
                if future.cancelled():
                    continue
                page = None
                try:
                    page = context.new_page()
                    future.set_result(fn(page))
                except BaseException as exc:  # noqa: BLE001 - handed to the caller
                    future.set_exception(exc)
                finally:
                    if page is not None:
                        try:
                            page.close()
                        except Exception:
                            pass
        finally:
            try:
                context.close()
            except Exception:
                pass
            try:
                playwright.stop()
            except Exception:
                pass
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None


_workers: dict[tuple, _BrowserWorker] = {}
_workers_lock = threading.Lock()


def _worker_for(config: OpenTableWebConfig) -> _BrowserWorker:
    key = (config.profile_dir, config.headless, config.channel, config.executable_path)
    with _workers_lock:
        worker = _workers.get(key)
        if worker is None:
            worker = _workers[key] = _BrowserWorker(config)
        return worker


def parse_restaurant_ref(text: str) -> Optional[dict[str, str]]:
    """Recognise a pasted OpenTable link and return its restaurant reference.

    Supports profile links (opentable.com/r/<slug>) and widget/booking links
    that carry a numeric ``rid``. Returns None for anything else.
    """
    raw = (text or "").strip()
    if "opentable." not in raw.lower():
        return None
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not (host == "opentable.com" or host.endswith(".opentable.com")):
        return None

    rid = (parse_qs(parsed.query).get("rid") or parse_qs(parsed.query).get("restref") or [""])[0]
    if rid.isdigit():
        return {"id": rid, "name": "", "url_slug": ""}

    match = re.match(r"^/r/([a-z0-9][a-z0-9-]*)", parsed.path.lower())
    if match:
        slug = match.group(1)
        words = [w for w in slug.split("-") if w]
        return {
            "id": f"/r/{slug}",
            "name": " ".join(w.capitalize() for w in words),
            "url_slug": f"https://www.opentable.com/r/{slug}",
        }
    return None


class OpenTableWebClient:
    provider = "opentable"
    base_url = "https://www.opentable.com"

    def __init__(self, config: OpenTableWebConfig):
        self.config = config

    # ------------------------------------------------------------ cooldown

    def _pause_file(self) -> Path:
        return Path(self.config.profile_dir) / ".provider-paused"

    def pause_state(self) -> Optional[dict[str, Any]]:
        """Return the active pause ({until, level, reason}) or None."""
        marker = self._pause_file()
        if not marker.exists():
            return None
        try:
            state = json.loads(marker.read_text() or "{}")
        except (OSError, ValueError):
            state = {}
        until = float(state.get("until") or 0)
        if until <= time_module.time():
            return None
        return {
            "until": until,
            "level": int(state.get("level") or 1),
            "reason": str(state.get("reason") or "OpenTable paused automated access."),
        }

    def _last_level(self) -> int:
        try:
            return int(json.loads(self._pause_file().read_text() or "{}").get("level") or 0)
        except (OSError, ValueError):
            return 0

    def resume(self) -> None:
        """Forget the pause so the next request tries again."""
        try:
            self._pause_file().unlink()
        except FileNotFoundError:
            pass

    def _note_success(self) -> None:
        if self._pause_file().exists():
            self.resume()

    def _require_unpaused(self) -> None:
        state = self.pause_state()
        if state:
            raise OpenTableChallenge(state["reason"], paused_until=state["until"])

    def _pause(self, message: str) -> None:
        level = min(self._last_level() + 1, 8)
        seconds = min(
            self.config.cooldown_base_seconds * (2 ** (level - 1)),
            self.config.cooldown_max_seconds,
        )
        until = time_module.time() + seconds
        marker = self._pause_file()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"until": until, "level": level, "reason": message}))
        logger.warning("OpenTable paused for %ss: %s", seconds, message)
        raise OpenTableChallenge(message, paused_until=until)

    # ------------------------------------------------------------ plumbing

    def _run(self, fn: Callable[[Any], Any], timeout: float = 120.0):
        self._require_unpaused()
        worker = _worker_for(self.config)
        try:
            return worker.submit(fn, timeout=timeout)
        except TimeoutError as exc:
            raise OpenTableWebError("OpenTable took too long to respond.") from exc

    def _navigate(self, page, url: str) -> None:
        try:
            response = page.goto(url, wait_until="domcontentloaded")
        except OpenTableWebError:
            raise
        except Exception as exc:
            first_line = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
            if any(code in first_line for code in _EDGE_REFUSAL_ERRORS):
                self._pause(
                    "OpenTable is refusing connections from this server before any page "
                    "loads. That is a block on OpenTable's side; it usually applies to "
                    "cloud-hosted servers."
                )
            if "Timeout" in first_line:
                raise OpenTableWebError("OpenTable did not load in time.") from exc
            raise OpenTableWebError(f"Could not open OpenTable: {first_line}") from exc
        if response is not None and response.status in (401, 403, 429):
            self._pause(f"OpenTable returned HTTP {response.status} and paused automated access.")

    @staticmethod
    def _body_text(page, timeout: int = 1500) -> str:
        try:
            return page.locator("body").inner_text(timeout=timeout) or ""
        except Exception:
            return ""

    def _stop_on_challenge(self, page, where: str) -> None:
        body = self._body_text(page).lower()
        if any(term in body for term in _CHALLENGE_TERMS):
            self._pause(f"OpenTable asked for human verification {where}.")

    # ------------------------------------------------------------ URLs

    @staticmethod
    def reservation_url(restaurant_ref: int | str, *, date_time: str, party_size: int) -> str:
        """Build a normal OpenTable consumer URL from either RID or /r/ profile."""
        ref = str(restaurant_ref or "").strip()

        if ref.startswith(("http://", "https://")):
            base = ref
        elif ref.startswith("/r/"):
            base = f"{OpenTableWebClient.base_url}{ref}"
        elif ref.startswith("r/"):
            base = f"{OpenTableWebClient.base_url}/{ref}"
        elif ref and not ref.isdigit():
            base = f"{OpenTableWebClient.base_url}/r/{ref.lstrip('/')}"
        else:
            params = {"rid": ref, "datetime": date_time, "covers": str(party_size)}
            return f"{OpenTableWebClient.base_url}/restref/client/?{urlencode(params)}"

        separator = "&" if "?" in base else "?"
        params = {"dateTime": date_time, "covers": str(party_size)}
        return f"{base}{separator}{urlencode(params)}"

    def booking_url(self, rid: int | str, *, day: str, time_24h: str, party_size: int) -> str:
        """Return the normal OpenTable page for a chosen slot."""
        return self.reservation_url(rid, date_time=f"{day}T{time_24h}", party_size=party_size)

    @staticmethod
    def _profile_slug_candidates(query: str) -> list[str]:
        """Best-effort canonical OpenTable /r/ slug candidates for NYC."""
        raw = (query or "").strip().lower().replace("’", "'")
        no_apostrophe = raw.replace("'", "")
        tokens = re.findall(r"[a-z0-9]+", raw)
        candidates: list[str] = []

        def add(base: str):
            base = re.sub(r"[^a-z0-9-]+", "-", base).strip("-")
            if not base:
                return
            for slug in (f"{base}-new-york", base):
                if slug not in candidates:
                    candidates.append(slug)

        add(re.sub(r"\s+", "-", no_apostrophe))

        # "d or" typed for "d'or" is canonicalized by OpenTable as "dor".
        merged = []
        i = 0
        while i < len(tokens):
            if i + 1 < len(tokens) and tokens[i] in {"d", "l"}:
                merged.append(tokens[i] + tokens[i + 1])
                i += 2
            else:
                merged.append(tokens[i])
                i += 1
        add("-".join(merged))
        return candidates[:4]

    # ------------------------------------------------------------ parsing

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
    def _parse_href_datetime(href: str) -> Optional[datetime]:
        """Checkout links carry the exact slot as a dateTime query parameter."""
        try:
            query = parse_qs(urlparse(href).query)
        except ValueError:
            return None
        for key in ("dateTime", "datetime", "DateTime"):
            value = (query.get(key) or [""])[0]
            if not value:
                continue
            try:
                return datetime.fromisoformat(value[:16])
            except ValueError:
                continue
        return None

    @classmethod
    def parse_slot_controls(
        cls,
        controls: list[dict[str, Any]],
        *,
        rid: str,
        day: str,
        party_size: int,
        page_url: str,
    ) -> list[ProviderSlot]:
        """Turn visible controls into slots for exactly the requested day.

        Checkout links state their own date, so when the page has any, only
        those are trusted and other-day "next available" suggestions are
        dropped. Without them we fall back to time labels; those slots are
        flagged ``date_verified=False`` and re-checked at checkout.
        """
        dated: dict[datetime, ProviderSlot] = {}
        labelled: dict[datetime, ProviderSlot] = {}
        saw_checkout_link = False

        for control in controls:
            text = str(control.get("text") or "")
            href = str(control.get("href") or "")
            absolute = urljoin(page_url, href) if href else ""

            if control.get("checkout") and href:
                saw_checkout_link = True
                when = cls._parse_href_datetime(absolute)
                if when is None or when.strftime("%Y-%m-%d") != day:
                    continue
                dated.setdefault(
                    when,
                    ProviderSlot(
                        provider=cls.provider,
                        restaurant_id=str(rid),
                        date_time=when,
                        party_size=party_size,
                        requires_payment="creditcardrequired=true" in absolute.lower(),
                        raw={
                            "source": "consumer-web",
                            "label": text,
                            "href": absolute,
                            "date_verified": True,
                        },
                    ),
                )
                continue

            when = cls._parse_time_label(text, day)
            if when is None:
                continue
            labelled.setdefault(
                when,
                ProviderSlot(
                    provider=cls.provider,
                    restaurant_id=str(rid),
                    date_time=when,
                    party_size=party_size,
                    raw={
                        "source": "consumer-web",
                        "label": text,
                        "href": "",
                        "date_verified": False,
                    },
                ),
            )

        chosen = dated if saw_checkout_link else labelled
        return sorted(chosen.values(), key=lambda slot: slot.date_time)

    # ------------------------------------------------------------ search

    def search_restaurants(self, query: str, *, limit: int = 6) -> list[dict[str, Any]]:
        """Search OpenTable's visible consumer results."""
        q = (query or "").strip()
        if len(q) < 2:
            return []

        today = datetime.now().strftime("%Y-%m-%d")
        params = {"term": q, "covers": "2", "dateTime": f"{today}T19:00:00"}
        url = f"{self.base_url}/s?{urlencode(params)}"
        normalized_q = re.sub(r"[^a-z0-9]+", "", q.lower())

        def job(page) -> list[dict[str, Any]]:
            self._navigate(page, url)
            page.wait_for_timeout(1500)
            self._stop_on_challenge(page, "before search could run")

            anchors = page.evaluate(
                r"""
                () => [...document.querySelectorAll('a[href]')].map(a => {
                  const card = a.closest('[data-rid], article, li, [data-test], [data-testid]');
                  const heading = card && card.querySelector('h1,h2,h3,h6,[role="heading"]');
                  return {
                    href: a.getAttribute('href') || '',
                    text: (a.innerText || '').trim().slice(0, 160),
                    heading: heading ? (heading.innerText || '').trim().slice(0, 160) : '',
                    rid: card ? (card.getAttribute('data-rid') || '') : '',
                  };
                }).filter(a => a.href.includes('/r/') || /[?&]rid=\d+/.test(a.href))
                """
            )

            results: list[dict[str, Any]] = []
            seen: set[str] = set()
            for anchor in anchors[:400]:
                href = anchor.get("href") or ""
                profile = re.search(r"(/r/[a-z0-9][a-z0-9-]*)", href)
                rid_match = re.search(r"[?&]rid=(\d+)", href)
                rid = anchor.get("rid") if str(anchor.get("rid") or "").isdigit() else ""
                ref = profile.group(1) if profile else (rid or (rid_match.group(1) if rid_match else ""))
                if not ref or ref in seen:
                    continue
                name = (anchor.get("heading") or anchor.get("text") or "").strip()
                if not name and profile:
                    name = profile.group(1)[3:].replace("-", " ").title()
                haystack = re.sub(r"[^a-z0-9]+", "", f"{name} {ref}".lower())
                if not name or normalized_q not in haystack:
                    continue
                seen.add(ref)
                results.append({
                    "id": ref,
                    "name": name.splitlines()[0][:160],
                    "neighborhood": "",
                    "cuisine": "",
                    "url_slug": urljoin(self.base_url, href.split("?")[0]) if profile else "",
                    "provider": self.provider,
                })
                if len(results) >= limit:
                    break

            # Exact-name fallback: try the likely profile URLs directly.
            if not results:
                for slug in self._profile_slug_candidates(q):
                    try:
                        self._navigate(page, f"{self.base_url}/r/{slug}")
                    except OpenTableChallenge:
                        raise
                    except OpenTableWebError:
                        continue
                    page.wait_for_timeout(600)
                    self._stop_on_challenge(page, "while looking up the restaurant")
                    try:
                        heading = " ".join((page.locator("h1").first.inner_text(timeout=600) or "").split())
                    except Exception:
                        heading = ""
                    normalized_heading = re.sub(r"[^a-z0-9]+", "", heading.lower())
                    if heading and normalized_heading and (
                        normalized_q in normalized_heading or normalized_heading in normalized_q
                    ):
                        results.append({
                            "id": f"/r/{slug}",
                            "name": heading[:160],
                            "neighborhood": "",
                            "cuisine": "",
                            "url_slug": page.url.split("?")[0],
                            "provider": self.provider,
                        })
                        break
            return results

        results = self._run(job, timeout=60)
        self._note_success()
        logger.info("OpenTable search q=%r returned %d matches", q, len(results))
        return results

    # ------------------------------------------------------------ availability

    def get_availability(
        self,
        rid: int | str,
        *,
        day: str,
        party_size: int,
        pivot_time: str = "19:00",
    ) -> ProviderAvailability:
        """Read the visible reservation times for one day."""
        url = self.reservation_url(rid, date_time=f"{day}T{pivot_time}", party_size=party_size)

        def job(page) -> ProviderAvailability:
            self._navigate(page, url)
            # Time buttons are rendered client-side shortly after load.
            try:
                page.wait_for_function(
                    "() => /\\d{1,2}:\\d{2}\\s*(AM|PM)/i.test(document.body.innerText)",
                    timeout=4000,
                )
            except Exception:
                pass
            self._stop_on_challenge(page, "while checking availability")
            controls = page.evaluate(_COLLECT_SLOTS_JS)
            slots = self.parse_slot_controls(
                controls, rid=str(rid), day=day, party_size=party_size, page_url=page.url
            )
            return ProviderAvailability(
                provider=self.provider,
                restaurant_id=str(rid),
                slots=slots,
                raw={"source": "consumer-web", "url": url},
            )

        availability = self._run(job, timeout=75)
        self._note_success()
        return availability

    # ------------------------------------------------------------ booking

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

    @staticmethod
    def _page_shows_slot(body: str, when: datetime) -> bool:
        """True when the checkout page names the requested date and time."""
        lower = " ".join(body.lower().split())
        time_label = when.strftime("%I:%M %p").lstrip("0").lower()
        day_labels = {
            f"{when.strftime('%b').lower()} {when.day}",
            f"{when.strftime('%B').lower()} {when.day}",
            f"{when.month}/{when.day}",
        }
        has_day = any(
            re.search(rf"(?<![a-z0-9]){re.escape(label)}(?!\d)", lower) for label in day_labels
        )
        return has_day and time_label in lower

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
        slot_href: str = "",
    ) -> BookingResult:
        """Book an ordinary table through OpenTable's visible guest checkout.

        Nothing is submitted unless the checkout page shows the requested
        date and time. Card/deposit flows, logins and verification pages are
        handed back to the user instead of being automated.
        """
        when = datetime.strptime(f"{day} {time_24h}", "%Y-%m-%d %H:%M")
        target_label = when.strftime("%I:%M %p").lstrip("0")
        start_url = slot_href or self.booking_url(
            rid, day=day, time_24h=time_24h, party_size=party_size
        )
        handoff_url = self.booking_url(rid, day=day, time_24h=time_24h, party_size=party_size)

        def job(page) -> BookingResult:
            self._navigate(page, start_url)
            page.wait_for_timeout(1200)
            self._stop_on_challenge(page, "before checkout")

            clicked_time = False
            if not slot_href:
                time_re = re.compile(rf"^\s*{re.escape(target_label)}(?:\s|$)", re.IGNORECASE)
                for role in ("link", "button"):
                    try:
                        candidates = page.get_by_role(role, name=time_re)
                        if candidates.count():
                            candidates.first.click()
                            clicked_time = True
                            page.wait_for_timeout(1200)
                            break
                    except Exception:
                        continue
                if not clicked_time:
                    raise OpenTableSlotGone(f"{target_label} is no longer offered.")

            self._stop_on_challenge(page, "during checkout")
            body = self._body_text(page)
            lower = body.lower()

            if any(term in lower for term in _GONE_TERMS):
                raise OpenTableSlotGone(f"{target_label} was taken before checkout.")

            # Never auto-submit a financial commitment.
            if any(term in lower for term in _PAYMENT_TERMS):
                raise OpenTableUserActionRequired(
                    "payment",
                    "This table needs a card, deposit, or prepayment, which the app will not submit for you.",
                    url=handoff_url,
                )

            if not self._page_shows_slot(body, when):
                raise OpenTableWebError(
                    "The checkout page did not show the requested date and time, "
                    "so nothing was submitted."
                )

            for label in ("Continue as guest", "Book as guest", "Guest"):
                try:
                    guest = page.get_by_role("button", name=re.compile(label, re.I))
                    if guest.count() and guest.first.is_visible():
                        guest.first.click()
                        page.wait_for_timeout(500)
                        break
                except Exception:
                    continue

            filled = [
                self._fill_first(page, [
                    "input[autocomplete='given-name']",
                    "input[name*='first' i]",
                    "input[id*='first' i]",
                ], first_name),
                self._fill_first(page, [
                    "input[autocomplete='family-name']",
                    "input[name*='last' i]",
                    "input[id*='last' i]",
                ], last_name),
                self._fill_first(page, [
                    "input[type='email']",
                    "input[autocomplete='email']",
                    "input[name*='email' i]",
                ], email),
                self._fill_first(page, [
                    "input[type='tel']",
                    "input[autocomplete='tel']",
                    "input[name*='phone' i]",
                ], phone),
            ]
            if not all(filled):
                body_now = self._body_text(page, 1000).lower()
                if "sign in" in body_now or "log in" in body_now:
                    raise OpenTableUserActionRequired(
                        "login",
                        "OpenTable wants you to sign in to finish this booking.",
                        url=handoff_url,
                    )
                raise OpenTableWebError(
                    "OpenTable's checkout form did not match the expected guest flow, "
                    "so nothing was submitted."
                )

            confirm_re = re.compile(
                r"(complete|confirm|make|book|reserve).*(reservation|table)|"
                r"(reservation|table).*(complete|confirm|book|reserve)",
                re.IGNORECASE,
            )
            confirm = page.get_by_role("button", name=confirm_re)
            if not confirm.count():
                raise OpenTableWebError(
                    "Could not find OpenTable's confirmation button; nothing was submitted."
                )

            checkout_url = page.url
            confirm.first.click()

            # ---- from here the request may have been submitted ----
            confirmation_text = ""
            confirmed = False
            deadline = time_module.monotonic() + 15
            while time_module.monotonic() < deadline:
                page.wait_for_timeout(700)
                confirmation_text = self._body_text(page)
                lowered = confirmation_text.lower()
                if any(term in lowered for term in _SUCCESS_TERMS) or (
                    "/booking/confirmation" in page.url or "/booking/view" in page.url
                ):
                    confirmed = True
                    break
                if any(term in lowered for term in _GONE_TERMS):
                    raise OpenTableSlotGone(f"{target_label} was taken during checkout.")
                if any(term in lowered for term in _CHALLENGE_TERMS):
                    break

            if not confirmed:
                lowered = confirmation_text.lower()
                still_on_form = page.url == checkout_url and any(
                    term in lowered for term in ("is required", "please enter", "invalid", "enter a valid")
                )
                if still_on_form:
                    raise OpenTableWebError(
                        "OpenTable rejected the diner details (check the phone number and "
                        "email in Settings). Nothing was booked."
                    )
                raise OpenTableBookingUnverified(
                    "The booking was submitted to OpenTable but no confirmation appeared. "
                    "Check your email or OpenTable before trying again.",
                    url=page.url,
                )

            conf_match = re.search(
                r"confirmation(?:\s+number)?\s*[:#]?\s*#?\s*([A-Z0-9-]{4,})",
                confirmation_text,
                re.IGNORECASE,
            )
            return BookingResult(
                provider=self.provider,
                restaurant_id=str(rid),
                confirmation_number=conf_match.group(1) if conf_match else None,
                date_time=when,
                party_size=party_size,
                manage_reservation_url=page.url,
                message="Booked through OpenTable guest checkout",
                raw={"source": "consumer-web", "clicked_time": clicked_time},
            )

        result = self._run(job, timeout=120)
        self._note_success()
        return result

    # ------------------------------------------------------------ diagnostics

    def diagnose(self) -> dict[str, Any]:
        """Check the browser runtime and whether OpenTable serves this machine."""
        report: dict[str, Any] = {"browser": False, "internet": False, "opentable": False, "detail": ""}

        def job(page) -> dict[str, Any]:
            page.set_content("<title>Runtime check</title>")
            report["browser"] = page.title() == "Runtime check"
            try:
                response = page.goto("https://example.com/", wait_until="domcontentloaded", timeout=8000)
                report["internet"] = bool(response and response.ok)
            except Exception as exc:
                report["detail"] = f"No general internet access from the browser: {str(exc).splitlines()[0][:160]}"
                return report
            try:
                response = page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=12000)
                status = response.status if response else 0
                body = self._body_text(page).lower()
                if status in (401, 403, 429) or any(t in body for t in _CHALLENGE_TERMS):
                    report["detail"] = f"OpenTable answered with a block or verification page (HTTP {status})."
                else:
                    report["opentable"] = True
                    report["detail"] = "OpenTable loads normally from this machine."
            except Exception as exc:
                first_line = str(exc).splitlines()[0][:160]
                if any(code in first_line for code in _EDGE_REFUSAL_ERRORS):
                    report["detail"] = (
                        "OpenTable dropped the connection before sending a page. The browser and "
                        "internet work, so this is OpenTable blocking this server's network."
                    )
                else:
                    report["detail"] = f"OpenTable did not load: {first_line}"
            return report

        try:
            worker = _worker_for(self.config)
            return worker.submit(job, timeout=60)
        except Exception as exc:
            report["detail"] = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
            return report
