"""Mobile-first FastAPI web app for Reservation Sniper."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
import time as time_module
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import notifications
from app_time import now_local_naive
from config import (
    APP_PASSWORD,
    APP_SECRET_KEY,
    APP_TIMEZONE,
    COOKIE_SECURE,
    DATA_DIR,
    SESSION_COOKIE_NAME,
    SIMULATION_MODE,
)
from providers.base import (
    BookingUnverified,
    ProviderActionRequired,
    ProviderError,
    ProviderUnavailable,
    SlotUnavailable,
)
from providers.registry import ProviderRegistry
from release_rules import ReleaseRule, resolve_release_rule
from resy.client import AuthenticationError, login as resy_login, lookup_venue_by_slug
from scheduler.daemon import MANUAL_RULE_SOURCE, SchedulerDaemon
from storage.database import Database
from storage.models import MonitorStatus, ReleasePattern, ReservationStatus

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"
logger = logging.getLogger(__name__)

MAX_WATCH_DATES = 14
ACCOUNT_CACHE_SECONDS = 45
LOOKUP_CACHE_SECONDS = 60
RESY_URL_RE = re.compile(
    r"resy\.com/cities/(?P<city>[a-z0-9-]+)/(?:venues/)?(?P<slug>[a-z0-9-]+)", re.IGNORECASE
)


def _session_secret() -> bytes:
    seed = APP_SECRET_KEY or APP_PASSWORD or "local-development-only"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _make_session_token() -> str:
    payload = "resybot:v2"
    sig = hmac.new(_session_secret(), payload.encode(), hashlib.sha256).digest()
    return f"{payload}.{base64.urlsafe_b64encode(sig).decode().rstrip('=')}"


def _valid_session(token: str | None) -> bool:
    if not token:
        return False
    return hmac.compare_digest(token, _make_session_token())


def _redirect(path: str, message: str | None = None, error: str | None = None) -> RedirectResponse:
    params = []
    if message:
        params.append(f"message={quote_plus(message)}")
    if error:
        params.append(f"error={quote_plus(error)}")
    if params:
        path = f"{path}?{'&'.join(params)}"
    return RedirectResponse(path, status_code=303)


def _minutes(value: str) -> int:
    parsed = datetime.strptime(value, "%H:%M")
    return parsed.hour * 60 + parsed.minute


def _hhmm(total: int) -> str:
    total = max(0, min(23 * 60 + 59, int(total)))
    return f"{total // 60:02d}:{total % 60:02d}"


def _clock_label(value) -> str:
    """'19:00', '19:00:00' or '2026-12-18 19:00:00' -> '7:00 PM'."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        raw = raw.replace("T", " ").split(" ")[-1][:5]
        return datetime.strptime(raw, "%H:%M").strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return str(value)


def _time_key(value) -> str:
    raw = str(value or "").strip().replace("T", " ")
    return raw.split(" ")[-1][:5] if raw else ""


def create_app(
    db: Database | None = None,
    daemon: SchedulerDaemon | None = None,
    *,
    require_login: bool = True,
) -> FastAPI:
    db = db or Database()
    daemon = daemon or SchedulerDaemon(db)
    providers: ProviderRegistry = daemon.providers
    account_cache: dict = {"at": 0.0, "items": [], "failed": []}
    login_failures: dict[str, list[float]] = {}
    lookup_cache: dict[tuple, tuple[float, list]] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not daemon.is_running():
            daemon.start()
        try:
            yield
        finally:
            if daemon.is_running():
                daemon.stop()

    app = FastAPI(title="Reservation Sniper", docs_url=None, redoc_url=None, lifespan=lifespan)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["clock"] = _clock_label
    asset_version = str(int(max(
        (p.stat().st_mtime for p in STATIC_DIR.glob("*") if p.is_file()), default=0
    )))

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        public = (
            path in {"/health", "/login", "/manifest.webmanifest"}
            or path.startswith("/static/")
        )
        if public or not require_login:
            return await call_next(request)
        wants_json = path.startswith("/api/")
        if not APP_PASSWORD:
            if wants_json:
                return JSONResponse({"detail": "App password is not configured."}, status_code=401)
            return RedirectResponse("/login?setup=1", status_code=303)
        if not _valid_session(request.cookies.get(SESSION_COOKIE_NAME)):
            if wants_json:
                return JSONResponse({"detail": "Session expired. Reload and unlock the app."}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    # ------------------------------------------------------------ helpers

    def provider_cards() -> list[dict]:
        cards = []
        for provider in providers.all():
            status = provider.status()
            enabled = getattr(provider, "enabled", lambda: True)()
            minutes_left = None
            if status.paused_until:
                minutes_left = max(1, int((status.paused_until - time_module.time()) // 60) + 1)
            cards.append({
                "name": provider.name,
                "label": provider.label,
                "ready": status.ready,
                "summary": status.summary,
                "detail": status.detail,
                "can_search": status.can_search,
                "enabled": enabled,
                "minutes_left": minutes_left,
                "uses_official_api": getattr(provider, "uses_official_api", False),
            })
        return cards

    def common_context(request: Request, page: str, **kwargs):
        return {
            "request": request,
            "page": page,
            "timezone": APP_TIMEZONE,
            "daemon_running": daemon.is_running(),
            "message": request.query_params.get("message"),
            "error": request.query_params.get("error"),
            "asset_version": asset_version,
            "simulation": SIMULATION_MODE,
            **kwargs,
        }

    def render(request: Request, name: str, page: str, **kwargs) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request, name=name, context=common_context(request, page, **kwargs)
        )

    def fetch_account_reservations(force: bool = False) -> tuple[list, list[str]]:
        """Reservations on connected provider accounts (cached briefly)."""
        if not force and time_module.time() - account_cache["at"] < ACCOUNT_CACHE_SECONDS:
            return account_cache["items"], account_cache["failed"]
        items, failed = [], []
        for provider in providers.all():
            if not provider.status().ready:
                continue
            try:
                items.extend(provider.list_reservations())
            except ProviderError as exc:
                failed.append(provider.label)
                logger.warning("Could not load %s reservations: %s", provider.label, exc)
        account_cache.update(at=time_module.time(), items=items, failed=failed)
        return items, failed

    def invalidate_account_cache() -> None:
        account_cache["at"] = 0.0

    def stop_group(group_id: str, note: str) -> bool:
        monitors = db.get_group_monitors(group_id)
        if not monitors:
            return False
        for monitor in monitors:
            if monitor.status == MonitorStatus.ACTIVE:
                db.cancel_monitor(monitor.id, note=note)
        daemon._cancel_group_snipes(monitors[0], "Cancelled with watch")
        return True

    # ------------------------------------------------------------ basics

    @app.get("/health")
    async def health():
        db.get_setting("health")
        return {
            "status": "ok",
            "scheduler": "running" if daemon.is_running() else "starting",
            "timezone": APP_TIMEZONE,
            "persistent_volume": bool(os.getenv("RAILWAY_VOLUME_MOUNT_PATH")),
        }

    @app.get("/manifest.webmanifest")
    async def manifest():
        return JSONResponse({
            "name": "Reservation Sniper",
            "short_name": "Sniper",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#f7f6f3",
            "theme_color": "#f7f6f3",
            "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
        }, media_type="application/manifest+json")

    @app.get("/login", response_class=HTMLResponse)
    async def app_login_page(request: Request):
        if APP_PASSWORD and _valid_session(request.cookies.get(SESSION_COOKIE_NAME)):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "request": request,
                "setup_required": not bool(APP_PASSWORD),
                "bad_password": request.query_params.get("bad") == "1",
                "locked": request.query_params.get("locked") == "1",
                "asset_version": asset_version,
            },
        )

    @app.post("/login")
    async def app_login(request: Request, password: str = Form(...)):
        if not APP_PASSWORD:
            return RedirectResponse("/login?setup=1", status_code=303)
        client_ip = request.client.host if request.client else "unknown"
        now = time_module.time()
        recent = [t for t in login_failures.get(client_ip, []) if now - t < 300]
        if len(recent) >= 8:
            login_failures[client_ip] = recent
            return RedirectResponse("/login?locked=1", status_code=303)
        if not hmac.compare_digest(password.encode(), APP_PASSWORD.encode()):
            recent.append(now)
            login_failures[client_ip] = recent
            return RedirectResponse("/login?bad=1", status_code=303)
        login_failures.pop(client_ip, None)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE_NAME,
            _make_session_token(),
            max_age=60 * 60 * 24 * 30,
            httponly=True,
            secure=COOKIE_SECURE,
            samesite="lax",
        )
        return response

    @app.post("/logout")
    async def app_logout():
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE_NAME)
        return response

    # ------------------------------------------------------------ dashboard

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        restaurants = db.get_restaurants()
        restaurant_map = {r.id: r for r in restaurants}
        today = now_local_naive().date()
        history = db.get_history(limit=200)
        successful = [h for h in history if h.success]

        live, failed_providers = await asyncio.to_thread(fetch_account_reservations)
        live_providers = {p.name for p in providers.all() if p.status().ready} - {
            p.name for p in providers.all() if p.label in failed_providers
        }

        def history_for(item):
            for h in successful:
                if (h.provider or "resy") != item.provider:
                    continue
                same_ref = item.reference and (
                    h.resy_token == item.reference or h.provider_confirmation == item.reference
                )
                same_slot = (
                    str(h.venue_id) == item.venue_id
                    and h.target_date == item.day
                    and _time_key(h.booked_time) == item.time
                )
                if same_ref or same_slot:
                    return h
            return None

        wallet = []
        matched_history_ids = set()
        for item in live:
            if item.day < today:
                continue
            match = history_for(item)
            if match:
                matched_history_ids.add(match.id)
            wallet.append({
                "provider": item.provider,
                "provider_label": providers.get(item.provider).label,
                "venue_name": item.venue_name,
                "neighborhood": item.neighborhood,
                "party_size": item.party_size,
                "table_type": item.table_type,
                "day": item.day,
                "time": item.time,
                "time_label": _clock_label(item.time),
                "booked_by_sniper": match is not None,
                "can_cancel": item.can_cancel and bool(item.reference),
                "reference": item.reference,
                "cancel_cutoff": item.cancel_cutoff,
                "manage_url": item.manage_url or (match.manage_reservation_url if match else None),
            })

        # Bookings this app made that the provider cannot list for us
        # (OpenTable guest checkout, or an account that failed to load).
        for h in successful:
            if h.id in matched_history_ids or h.cancelled_at or h.target_date < today:
                continue
            provider_name = h.provider or "resy"
            if provider_name in live_providers and provider_name != "opentable":
                continue  # the live account is the source of truth and no longer lists it
            provider = providers.get(provider_name)
            wallet.append({
                "provider": provider_name,
                "provider_label": provider.label if provider else provider_name.title(),
                "venue_name": h.restaurant_name,
                "neighborhood": "",
                "party_size": h.party_size,
                "table_type": "",
                "day": h.target_date,
                "time": _time_key(h.booked_time),
                "time_label": _clock_label(h.booked_time),
                "booked_by_sniper": True,
                "can_cancel": False,
                "reference": "",
                "cancel_cutoff": None,
                "manage_url": h.manage_reservation_url,
            })
        wallet.sort(key=lambda r: (r["day"], r["time"], r["venue_name"]))

        monitors = db.get_monitors()
        pending_snipes = [
            r for r in db.get_scheduled_reservations()
            if r.status in {ReservationStatus.PENDING, ReservationStatus.IN_PROGRESS}
        ]
        grouped: dict[str, list] = {}
        for monitor in monitors:
            if monitor.status == MonitorStatus.ACTIVE:
                grouped.setdefault(monitor.watch_group_id or f"legacy-{monitor.id}", []).append(monitor)

        watch_groups = []
        paired_snipe_ids = set()
        for group_id, rows in grouped.items():
            rows.sort(key=lambda m: m.target_date)
            first = rows[0]
            restaurant = restaurant_map.get(first.restaurant_id)
            dates = {m.target_date for m in rows}
            boosts = [
                r for r in pending_snipes
                if (r.watch_group_id == first.watch_group_id if r.watch_group_id else (
                    r.restaurant_id == first.restaurant_id
                    and r.party_size == first.party_size
                    and r.target_date in dates
                ))
            ]
            paired_snipe_ids.update(r.id for r in boosts)
            start, end = daemon._window(first)
            checked = [m.last_checked for m in rows if m.last_checked]
            provider = providers.get(restaurant.provider if restaurant else None)
            watch_groups.append({
                "id": group_id,
                "legacy_monitor_id": first.id if not first.watch_group_id else None,
                "restaurant": restaurant,
                "provider_label": provider.label if provider else "",
                "party_size": first.party_size,
                "date_start": rows[0].target_date,
                "date_end": rows[-1].target_date,
                "time_start_label": _clock_label(_hhmm(start)),
                "time_end_label": _clock_label(_hhmm(end)),
                "checks": sum(m.check_count or 0 for m in rows),
                "last_checked": max(checked) if checked else None,
                "boosts": sorted(boosts, key=lambda r: r.snipe_at),
                "date_count": len(rows),
            })
        watch_groups.sort(key=lambda g: (g["date_start"], g["restaurant"].name if g["restaurant"] else ""))

        # Finished watches, one row per watch rather than per date.
        finished: dict[str, dict] = {}
        for monitor in monitors:
            if monitor.status == MonitorStatus.ACTIVE:
                continue
            key = monitor.watch_group_id or f"legacy-{monitor.id}"
            if key in grouped:
                continue
            entry = finished.setdefault(key, {
                "restaurant": restaurant_map.get(monitor.restaurant_id),
                "party_size": monitor.party_size,
                "dates": [],
                "status": "stopped",
                "note": None,
                "booked": None,
                "updated": monitor.updated_at or monitor.created_at,
            })
            entry["dates"].append(monitor.target_date)
            entry["updated"] = max(entry["updated"], monitor.updated_at or monitor.created_at)
            if monitor.status == MonitorStatus.SUCCESS:
                entry["status"] = "booked"
                entry["booked"] = (monitor.target_date, _clock_label(monitor.booked_time))
            elif monitor.status == MonitorStatus.EXPIRED and entry["status"] != "booked":
                entry["status"] = "expired"
            if monitor.status_note and not entry["note"] and "Another date" not in monitor.status_note:
                entry["note"] = monitor.status_note
        watch_history = sorted(finished.values(), key=lambda e: e["updated"], reverse=True)[:8]
        for entry in watch_history:
            entry["date_start"], entry["date_end"] = min(entry["dates"]), max(entry["dates"])

        cards = provider_cards()
        return render(
            request,
            "dashboard.html",
            "home",
            wallet=wallet,
            failed_providers=failed_providers,
            watch_groups=watch_groups,
            watch_history=watch_history,
            orphan_snipes=[r for r in pending_snipes if r.id not in paired_snipe_ids],
            restaurant_map=restaurant_map,
            providers=cards,
            any_provider_ready=any(c["ready"] for c in cards),
            has_volume=bool(os.getenv("RAILWAY_VOLUME_MOUNT_PATH")),
        )

    # ------------------------------------------------------------ new watch

    @app.get("/new", response_class=HTMLResponse)
    async def new_watch(request: Request):
        cards = provider_cards()
        today = now_local_naive().date()
        return render(
            request,
            "new_snipe.html",
            "new",
            restaurants=sorted(db.get_restaurants(), key=lambda r: r.updated_at or r.created_at, reverse=True)[:8],
            today=today.isoformat(),
            max_date=(today + timedelta(days=365)).isoformat(),
            max_watch_dates=MAX_WATCH_DATES,
            providers=cards,
            search_providers=[c["name"] for c in cards if c["enabled"]],
            any_provider_ready=any(c["ready"] for c in cards),
        )

    @app.get("/api/venues/search")
    async def venue_search(q: str = "", provider: str = ""):
        """Search one provider (the page asks each provider in parallel)."""
        q = q.strip()
        target = providers.get(provider) if provider else None
        if provider and target is None:
            raise HTTPException(404, "Unknown provider")
        if len(q) < 2:
            return {"results": [], "notice": None}
        targets = [target] if target else providers.all()

        async def one(p) -> tuple[list, str | None]:
            # A pasted resy.com link resolves straight to that venue.
            match = RESY_URL_RE.search(q)
            if match:
                if p.name != "resy":
                    return [], None
                venue = await asyncio.to_thread(
                    lookup_venue_by_slug, match.group("slug").lower(), match.group("city").lower()
                )
                if not venue:
                    return [], "Could not find that Resy link."
                return [{
                    "provider": "resy", "id": str(venue["id"]), "name": venue["name"],
                    "neighborhood": venue["neighborhood"], "cuisine": venue["cuisine"],
                    "url_slug": venue["url_slug"], "city_slug": venue["city_slug"],
                }], None
            if "opentable." in q.lower() and p.name != "opentable":
                return [], None
            try:
                found = await asyncio.wait_for(asyncio.to_thread(p.search, q), timeout=45)
                return [v.as_dict() for v in found], None
            except ProviderUnavailable as exc:
                return [], f"{p.label} search is unavailable: {exc}"
            except asyncio.TimeoutError:
                return [], f"{p.label} search timed out."
            except Exception as exc:
                logger.warning("%s search failed: %s: %s", p.label, type(exc).__name__, str(exc)[:200])
                return [], f"{p.label} search failed."

        merged, notices = [], []
        for results, notice in await asyncio.gather(*(one(p) for p in targets)):
            merged.extend(results)
            if notice:
                notices.append(notice)
        q_lower = q.lower()
        merged.sort(key=lambda item: (
            0 if item["name"].lower() == q_lower else 1,
            0 if item["name"].lower().startswith(q_lower) else 1,
            item["name"].lower(),
        ))
        return {"results": merged[:10], "notice": " ".join(notices) or None}

    @app.get("/api/watch-groups/{group_id}/availability")
    async def watch_group_availability(group_id: str):
        monitors = db.get_group_monitors(group_id)
        if not any(m.status == MonitorStatus.ACTIVE for m in monitors):
            booked = next((m for m in monitors if m.status == MonitorStatus.SUCCESS), None)
            return {"status": "booked" if booked else "inactive", "slots": []}
        snapshot = daemon.get_watch_group_availability(group_id)
        checked_at = snapshot.get("checked_at")
        return {
            "status": "watching",
            "checked_at": checked_at.strftime("%I:%M:%S %p").lstrip("0") if checked_at else None,
            "slots": [
                {**slot, "label": _clock_label(slot.get("time"))} for slot in snapshot["slots"]
            ],
            "errors": snapshot["errors"],
            "action_url": snapshot.get("action_url"),
        }

    @app.post("/watches")
    @app.post("/snipes")
    async def create_watch(
        provider: str = Form("resy"),
        provider_venue_id: str = Form(""),
        restaurant_name: str = Form(""),
        venue_slug: str = Form(""),
        city_slug: str = Form(""),
        date_start: str = Form(""),
        date_end: str = Form(""),
        party_size: int = Form(2),
        time_start: str = Form(""),
        time_end: str = Form(""),
    ):
        provider_name = (provider or "resy").strip().lower()
        provider_venue_id = provider_venue_id.strip()
        restaurant_name = restaurant_name.strip()
        venue_slug = venue_slug.strip() or None
        city_slug = city_slug.strip() or None
        if not provider_venue_id or not restaurant_name:
            return _redirect("/new", error="Pick a restaurant from the search results first. No watch was created.")

        target = providers.get(provider_name)
        if target is None:
            return _redirect("/new", error="That reservation network is not supported.")
        if not getattr(target, "enabled", lambda: True)():
            return _redirect("/settings", error=f"{target.label} is switched off. Turn it on in Settings to watch this restaurant.")
        if provider_name == "resy" and not db.get_credentials():
            return _redirect("/settings", error="Connect your Resy account before watching a Resy restaurant.")
        if target.uses_diner_profile and not db.get_diner_profile():
            return _redirect("/settings", error=f"Add your diner details once so {target.label} tables can be booked for you.")
        if party_size < 1 or party_size > 20:
            return _redirect("/new", error="Party size must be between 1 and 20.")

        try:
            start_date = datetime.strptime(date_start, "%Y-%m-%d").date()
            end_date = datetime.strptime(date_end or date_start, "%Y-%m-%d").date()
            start_minutes = _minutes(time_start)
            end_minutes = _minutes(time_end)
        except ValueError:
            return _redirect("/new", error="Choose valid dates and times.")

        today = now_local_naive().date()
        if start_date < today:
            return _redirect("/new", error="The first date has already passed.")
        if end_date < start_date:
            return _redirect("/new", error="The end date must be on or after the start date.")
        if (end_date - start_date).days + 1 > MAX_WATCH_DATES:
            return _redirect("/new", error=f"One watch can cover up to {MAX_WATCH_DATES} consecutive dates.")
        if end_minutes < start_minutes:
            return _redirect("/new", error="The end time must be later than the start time.")

        midpoint = (start_minutes + end_minutes) // 2
        window = max(midpoint - start_minutes, end_minutes - midpoint)
        group_id = uuid.uuid4().hex[:16]

        restaurant = db.get_restaurant_by_provider(provider_name, provider_venue_id)
        updates = {"name": restaurant_name, "provider": provider_name, "provider_venue_id": provider_venue_id}
        if venue_slug:
            updates.update(provider_slug=venue_slug, url_slug=venue_slug)
        if city_slug:
            updates["city_slug"] = city_slug

        has_manual_rule = bool(restaurant and restaurant.release_source == MANUAL_RULE_SOURCE)
        if provider_name == "resy" and not has_manual_rule:
            try:
                rule = await asyncio.wait_for(
                    asyncio.to_thread(
                        resolve_release_rule,
                        restaurant_name,
                        venue_slug or (restaurant.url_slug if restaurant else None),
                        city_slug or (restaurant.city_slug if restaurant else None),
                    ),
                    timeout=8,
                )
            except Exception:
                rule = ReleaseRule(
                    verified=False, snipeable=False,
                    note="Exact release timing is not verified yet; continuous watch only.",
                )
            keep_existing = bool(restaurant and restaurant.release_verified and not rule.verified)
            if not keep_existing:
                updates.update(
                    release_verified=bool(rule.verified and rule.snipeable),
                    release_source=rule.source,
                    release_note=rule.note,
                )
                if rule.verified and rule.snipeable and rule.days_in_advance is not None and rule.release_time:
                    updates.update(
                        days_in_advance=rule.days_in_advance,
                        release_time=rule.release_time,
                        release_pattern=ReleasePattern.DAILY,
                    )
        elif provider_name != "resy" and not restaurant:
            updates.update(
                release_verified=False,
                release_source=None,
                release_note="Continuous watch. No release schedule is assumed.",
            )

        if restaurant:
            restaurant = db.update_restaurant(restaurant.id, **updates)
        else:
            if provider_name == "resy":
                try:
                    legacy_venue_id = int(provider_venue_id)
                except ValueError:
                    return _redirect("/new", error="That Resy restaurant could not be identified. Search again.")
                existing = db.get_restaurant_by_venue_id(legacy_venue_id)
            else:
                # venue_id is a legacy unique integer column; other providers
                # get a stable negative number derived from their real ID.
                digest = hashlib.sha256(f"{provider_name}:{provider_venue_id}".encode()).hexdigest()
                legacy_venue_id = -int(digest[:12], 16)
                existing = db.get_restaurant_by_venue_id(legacy_venue_id)
            if existing:
                restaurant = db.update_restaurant(existing.id, **updates)
            else:
                restaurant = db.add_restaurant(
                    venue_id=legacy_venue_id,
                    provider=provider_name,
                    provider_venue_id=provider_venue_id,
                    provider_slug=venue_slug,
                    url_slug=venue_slug,
                    city_slug=city_slug,
                    name=restaurant_name,
                    release_time=updates.get("release_time") or dt_time(0, 0),
                    days_in_advance=updates.get("days_in_advance") or 14,
                    release_pattern=ReleasePattern.DAILY,
                    release_verified=updates.get("release_verified", False),
                    release_source=updates.get("release_source"),
                    release_note=updates.get("release_note"),
                )

        current = start_date
        while current <= end_date:
            db.add_monitor(
                restaurant_id=restaurant.id,
                target_date=current,
                party_size=party_size,
                preferred_time=_hhmm(midpoint),
                time_window=window,
                watch_group_id=group_id,
                time_start=time_start,
                time_end=time_end,
            )
            current += timedelta(days=1)

        drop_count = daemon.arm_drop_jobs(restaurant.id) if provider_name == "resy" else 0

        # Check right away, but never make the user wait on a slow provider:
        # after a few seconds the check simply continues in the background.
        try:
            immediate = await asyncio.wait_for(
                asyncio.to_thread(daemon.check_watch_group_now, group_id), timeout=20
            )
        except asyncio.TimeoutError:
            immediate = {"status": "pending"}
        except Exception:
            logger.exception("Immediate watch check failed")
            immediate = {"status": "error", "message": "the first check hit an unexpected error"}

        date_label = (
            start_date.strftime("%b %-d")
            if start_date == end_date
            else f"{start_date.strftime('%b %-d')}–{end_date.strftime('%b %-d')}"
        )
        time_label = f"{_clock_label(time_start)}–{_clock_label(time_end)}"
        summary = f"{restaurant.name}, {date_label}, {time_label}"

        status = immediate.get("status")
        if status == "booked":
            invalidate_account_cache()
            booked_date = datetime.strptime(immediate["date"], "%Y-%m-%d").strftime("%a, %b %-d")
            return _redirect(
                "/",
                message=f"Booked! {restaurant.name}, {booked_date} at {_clock_label(immediate.get('time'))} for {party_size}.",
            )
        if status == "error":
            return _redirect(
                "/",
                error=f"Watch saved for {summary}, but the first check could not run: {immediate.get('message', 'unknown error')}",
            )
        if status == "action":
            return _redirect("/", message=f"A table is open for {summary}, but it needs you to finish. See the watch below.")
        if status == "pending":
            return _redirect("/", message=f"Watching {summary}. The first check is still running.")
        extra = (
            f" {drop_count} drop {'snipe is' if drop_count == 1 else 'snipes are'} also armed."
            if drop_count else ""
        )
        return _redirect("/", message=f"Nothing open right now for {summary}. Watching continuously.{extra}")

    # ------------------------------------------------------------ cancel / stop

    @app.post("/watch-groups/{group_id}/cancel")
    async def cancel_watch_group(group_id: str):
        stop_group(group_id, "Stopped by you.")
        return _redirect("/", message="Watch stopped.")

    @app.post("/monitors/{monitor_id}/cancel")
    async def cancel_monitor(monitor_id: int):
        monitor = db.get_monitor(monitor_id)
        if monitor:
            if monitor.watch_group_id:
                stop_group(monitor.watch_group_id, "Stopped by you.")
            else:
                db.cancel_monitor(monitor_id, note="Stopped by you.")
                daemon._cancel_group_snipes(monitor, "Cancelled with watch")
        return _redirect("/", message="Watch stopped.")

    @app.post("/snipes/{reservation_id}/cancel")
    async def cancel_snipe(reservation_id: int):
        db.update_reservation_status(
            reservation_id, ReservationStatus.CANCELLED, result_message="Cancelled by user"
        )
        daemon.cancel_job(reservation_id)
        return _redirect("/", message="Drop snipe cancelled.")

    @app.post("/snipes/{reservation_id}/delete")
    async def delete_snipe(reservation_id: int):
        daemon.cancel_job(reservation_id)
        db.delete_reservation(reservation_id)
        return _redirect("/", message="Removed.")

    @app.post("/reservations/cancel")
    async def cancel_reservation(provider: str = Form(...), reference: str = Form(...)):
        target = providers.get(provider)
        if target is None:
            return _redirect("/", error="Unknown reservation network.")

        def work() -> tuple[bool, str]:
            try:
                current = target.list_reservations()
            except ProviderError as exc:
                return False, f"Could not reach {target.label}: {exc}"
            live = next((r for r in current if r.reference == reference), None)
            if not live:
                return False, f"That reservation is no longer active on {target.label}."
            if not live.can_cancel:
                cutoff = f" Cancellation cutoff: {live.cancel_cutoff}." if live.cancel_cutoff else ""
                return False, f"{target.label} is not allowing cancellation for this reservation right now.{cutoff}"
            try:
                target.cancel(reference)
            except ProviderError as exc:
                return False, f"{target.label} cancellation failed: {exc}"
            for h in db.get_history(limit=200):
                if not h.success or h.cancelled_at or (h.provider or "resy") != target.name:
                    continue
                if h.resy_token == reference or h.provider_confirmation == reference or (
                    str(h.venue_id) == live.venue_id
                    and h.target_date == live.day
                    and _time_key(h.booked_time) == live.time
                ):
                    db.mark_history_cancelled(h.id, message="Cancelled from Reservation Sniper")
            return True, (
                f"Cancelled {live.venue_name} on {live.day.strftime('%b %-d')} at {_clock_label(live.time)}."
            )

        ok, text = await asyncio.to_thread(work)
        invalidate_account_cache()
        return _redirect("/", message=text if ok else None, error=None if ok else text)

    # ------------------------------------------------------------ lists

    def legacy_venue_id(provider_name: str, provider_venue_id: str) -> int:
        """Value for the legacy unique integer venue_id column."""
        if provider_name == "resy":
            return int(provider_venue_id)
        digest = hashlib.sha256(f"{provider_name}:{provider_venue_id}".encode()).hexdigest()
        return -int(digest[:12], 16)

    def ensure_restaurant(provider_name, provider_venue_id, name, venue_slug=None, city_slug=None):
        """Find or save a restaurant without creating a watch."""
        restaurant = db.get_restaurant_by_provider(provider_name, provider_venue_id)
        if restaurant:
            return restaurant
        venue_id = legacy_venue_id(provider_name, provider_venue_id)
        existing = db.get_restaurant_by_venue_id(venue_id)
        if existing:
            return existing
        return db.add_restaurant(
            venue_id=venue_id,
            provider=provider_name,
            provider_venue_id=provider_venue_id,
            provider_slug=venue_slug,
            url_slug=venue_slug,
            city_slug=city_slug,
            name=name,
            release_time=dt_time(0, 0),
            release_verified=False,
            release_note="Release schedule not checked yet; continuous watch only.",
        )

    def lookup_slots(restaurant, day, party_size: int, pivot: str):
        """Availability for one restaurant and day, cached for a minute."""
        key = (restaurant.id, day, party_size)
        cached = lookup_cache.get(key)
        if cached and time_module.time() - cached[0] < LOOKUP_CACHE_SECONDS:
            return cached[1]
        provider = providers.get(restaurant.provider)
        if provider is None:
            raise ProviderError("This reservation network is not supported.")
        status = provider.status()
        if not status.ready:
            raise ProviderUnavailable(f"{provider.label}: {status.detail or status.summary}")
        slots = provider.get_availability(restaurant, day, party_size, pivot_time=pivot)
        if len(lookup_cache) > 500:
            lookup_cache.clear()
        lookup_cache[key] = (time_module.time(), slots)
        return slots

    @app.get("/lists", response_class=HTMLResponse)
    async def lists_page(request: Request):
        return render(
            request, "lists.html", "lists", lists=db.get_lists(), counts=db.get_list_counts()
        )

    @app.post("/lists")
    async def create_list(name: str = Form("")):
        name = " ".join(name.split())[:60]
        if not name:
            return _redirect("/lists", error="Give the list a name.")
        if any(l.name.lower() == name.lower() for l in db.get_lists()):
            return _redirect("/lists", error=f"You already have a list called {name}.")
        created = db.create_list(name)
        return RedirectResponse(f"/lists/{created.id}", status_code=303)

    @app.get("/lists/{list_id}", response_class=HTMLResponse)
    async def list_detail(request: Request, list_id: int):
        current = db.get_list(list_id)
        if not current:
            return _redirect("/lists", error="That list no longer exists.")
        members = db.get_list_restaurants(list_id)
        member_ids = {r.id for r in members}
        today = now_local_naive().date()
        params = request.query_params
        cards = provider_cards()
        return render(
            request,
            "list_detail.html",
            "lists",
            current=current,
            members=members,
            others=[r for r in sorted(db.get_restaurants(), key=lambda r: r.name.lower()) if r.id not in member_ids][:12],
            provider_labels={c["name"]: c["label"] for c in cards},
            search_providers=[c["name"] for c in cards if c["enabled"]],
            today=today.isoformat(),
            max_date=(today + timedelta(days=365)).isoformat(),
            q_date=params.get("date", ""),
            q_time=params.get("time", "19:00"),
            q_party=params.get("party", "2"),
            q_flex=params.get("flex", "30"),
        )

    @app.post("/lists/{list_id}/rename")
    async def rename_list(list_id: int, name: str = Form("")):
        name = " ".join(name.split())[:60]
        if name and db.get_list(list_id):
            db.rename_list(list_id, name)
        return RedirectResponse(f"/lists/{list_id}", status_code=303)

    @app.post("/lists/{list_id}/delete")
    async def delete_list(list_id: int):
        db.delete_list(list_id)
        return _redirect("/lists", message="List deleted. Its restaurants are still saved.")

    @app.post("/lists/{list_id}/restaurants")
    async def add_list_restaurant(
        list_id: int,
        restaurant_id: str = Form(""),
        provider: str = Form("resy"),
        provider_venue_id: str = Form(""),
        restaurant_name: str = Form(""),
        venue_slug: str = Form(""),
        city_slug: str = Form(""),
    ):
        back = f"/lists/{list_id}"
        if not db.get_list(list_id):
            return _redirect("/lists", error="That list no longer exists.")
        if restaurant_id.strip().isdigit():
            restaurant = db.get_restaurant(int(restaurant_id))
        else:
            provider_name = (provider or "resy").strip().lower()
            provider_venue_id, restaurant_name = provider_venue_id.strip(), restaurant_name.strip()
            if not provider_venue_id or not restaurant_name or providers.get(provider_name) is None:
                return _redirect(back, error="Pick a restaurant from the search results.")
            try:
                restaurant = ensure_restaurant(
                    provider_name, provider_venue_id, restaurant_name,
                    venue_slug.strip() or None, city_slug.strip() or None,
                )
            except ValueError:
                return _redirect(back, error="That restaurant could not be identified. Search again.")
        if not restaurant:
            return _redirect(back, error="That restaurant could not be found.")
        added = db.add_to_list(list_id, restaurant.id)
        return _redirect(back, message=f"Added {restaurant.name}." if added else f"{restaurant.name} is already on this list.")

    @app.post("/lists/{list_id}/restaurants/{restaurant_id}/remove")
    async def remove_list_restaurant(list_id: int, restaurant_id: int):
        db.remove_from_list(list_id, restaurant_id)
        return RedirectResponse(f"/lists/{list_id}", status_code=303)

    @app.get("/api/restaurants/{restaurant_id}/availability")
    async def restaurant_availability(
        restaurant_id: int, date: str = "", time: str = "", party: int = 2, flex: int = 30
    ):
        """Tables at one restaurant near a time (the list page calls this per restaurant)."""
        restaurant = db.get_restaurant(restaurant_id)
        if not restaurant:
            raise HTTPException(404, "Restaurant not found")
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
            target = _minutes(time)
        except ValueError:
            raise HTTPException(400, "Choose a valid date and time.")
        if day < now_local_naive().date():
            raise HTTPException(400, "That date has already passed.")
        party = max(1, min(20, party))
        flex = max(0, min(180, flex))
        provider = providers.get(restaurant.provider)

        try:
            slots = await asyncio.wait_for(
                asyncio.to_thread(lookup_slots, restaurant, day, party, _hhmm(target)), timeout=90
            )
        except ProviderError as exc:
            return {"status": "error", "message": str(exc), "slots": []}
        except asyncio.TimeoutError:
            return {"status": "error", "message": "The check timed out.", "slots": []}
        except Exception as exc:
            logger.warning("Availability lookup failed: %s: %s", type(exc).__name__, str(exc)[:200])
            return {"status": "error", "message": "The check failed unexpectedly.", "slots": []}

        now = now_local_naive()
        found: dict[str, dict] = {}
        for slot in slots:
            when = slot.date_time
            if when.date() != day or when <= now:
                continue
            minutes = when.hour * 60 + when.minute
            if abs(minutes - target) > flex:
                continue
            clock = when.strftime("%H:%M")
            entry = found.setdefault(clock, {
                "time": clock,
                "label": _clock_label(clock),
                "exact": minutes == target,
                "distance": abs(minutes - target),
                "types": [],
                "needs_card": False,
                "url": provider.booking_url(restaurant, day, clock, party) if provider else None,
            })
            kind = slot.table_type or slot.dining_area_name
            if kind and kind not in entry["types"]:
                entry["types"].append(kind)
            entry["needs_card"] = entry["needs_card"] or bool(slot.requires_payment)
        ordered = sorted(found.values(), key=lambda s: (s["distance"], s["time"]))
        return {
            "status": "ok",
            "exact": any(s["exact"] for s in ordered),
            "slots": ordered[:10],
            "day_total": sum(1 for s in slots if s.date_time.date() == day and s.date_time > now),
        }

    @app.post("/restaurants/{restaurant_id}/book")
    async def book_restaurant_slot(
        restaurant_id: int,
        date: str = Form(""),
        time: str = Form(""),
        party: int = Form(2),
        back: str = Form("/lists"),
    ):
        """Book one specific table the user tapped on a list's results."""
        back = back if back.startswith("/lists") else "/lists"
        joiner = "&" if "?" in back else "?"

        def fail(text: str) -> RedirectResponse:
            return RedirectResponse(f"{back}{joiner}error={quote_plus(text)}", status_code=303)

        restaurant = db.get_restaurant(restaurant_id)
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
            _minutes(time)
        except ValueError:
            return fail("Choose a valid date and time.")
        provider = providers.get(restaurant.provider) if restaurant else None
        if not restaurant or provider is None:
            return fail("That restaurant could not be found.")
        party = max(1, min(20, party))

        def work() -> tuple[bool, str]:
            status = provider.status()
            if not status.ready:
                return False, f"{provider.label}: {status.detail or status.summary}"
            try:
                slots = provider.get_availability(restaurant, day, party, pivot_time=time)
            except ProviderError as exc:
                return False, str(exc)
            options = [
                s for s in slots
                if s.date_time.date() == day and s.date_time.strftime("%H:%M") == time
                and s.date_time > now_local_naive()
            ]
            if not options:
                return False, f"{_clock_label(time)} at {restaurant.name} was just taken."
            last = "That table was just taken."
            for slot in options[:3]:
                try:
                    result = provider.book(restaurant, slot, daemon._diner())
                except SlotUnavailable as exc:
                    last = str(exc)
                    continue
                except ProviderActionRequired as exc:
                    return False, f"{restaurant.name} at {_clock_label(time)} needs you to finish: {exc}"
                except BookingUnverified as exc:
                    db.add_history(
                        restaurant_name=restaurant.name, venue_id=restaurant.venue_id, target_date=day,
                        party_size=party, success=False, booked_time=time, provider=provider.name,
                        error_message=str(exc), manage_reservation_url=getattr(exc, "action_url", None),
                    )
                    return False, f"The booking was sent but not confirmed. {exc}"
                except ProviderError as exc:
                    return False, f"Booking failed: {exc}"
                confirmation = result.confirmation_number or ""
                db.add_history(
                    restaurant_name=restaurant.name, venue_id=restaurant.venue_id, target_date=day,
                    party_size=party, success=True, booked_time=time,
                    resy_token=confirmation if provider.name == "resy" else None,
                    provider=provider.name, provider_confirmation=confirmation or None,
                    manage_reservation_url=result.manage_reservation_url,
                )
                notifications.send(
                    db, f"Booked: {restaurant.name}",
                    f"{day.strftime('%a %b %d')} at {_clock_label(time)} for {party}.",
                    url=result.manage_reservation_url,
                )
                return True, f"Booked! {restaurant.name}, {day.strftime('%a, %b %-d')} at {_clock_label(time)} for {party}."
            return False, last

        ok, text = await asyncio.to_thread(work)
        lookup_cache.pop((restaurant.id, day, party), None)
        if ok:
            invalidate_account_cache()
            return _redirect("/", message=text)
        return fail(text)

    # ------------------------------------------------------------ activity

    @app.get("/activity", response_class=HTMLResponse)
    async def activity(request: Request):
        return render(
            request,
            "activity.html",
            "settings",
            history=db.get_history(limit=60),
            logs=db.get_snipe_logs(limit=120),
            provider_labels={p.name: p.label for p in providers.all()},
        )

    # ------------------------------------------------------------ settings

    @app.get("/settings", response_class=HTMLResponse)
    async def settings(request: Request):
        return render(
            request,
            "settings.html",
            "settings",
            credentials=db.get_credentials(),
            diner_profile=db.get_diner_profile(),
            providers={c["name"]: c for c in provider_cards()},
            restaurants=sorted(db.get_restaurants(), key=lambda r: r.name.lower()),
            notify_url=notifications.notify_url(db),
            data_dir=str(DATA_DIR),
            has_volume=bool(os.getenv("RAILWAY_VOLUME_MOUNT_PATH")),
            manual_source=MANUAL_RULE_SOURCE,
        )

    @app.post("/settings/diner-profile")
    async def settings_diner_profile(
        first_name: str = Form(""),
        last_name: str = Form(""),
        email: str = Form(""),
        phone: str = Form(""),
    ):
        first_name, last_name, email, phone = (v.strip() for v in (first_name, last_name, email, phone))
        if not all((first_name, last_name, email, phone)):
            return _redirect("/settings", error="Name, email, and phone are all required.")
        if "@" not in email or len(re.sub(r"\D", "", phone)) < 10:
            return _redirect("/settings", error="Enter a valid email and a phone number with area code.")
        db.save_diner_profile(first_name=first_name, last_name=last_name, email=email, phone=phone)
        return _redirect("/settings", message="Diner details saved.")

    @app.post("/settings/resy-login")
    async def settings_resy_login(email: str = Form(...), password: str = Form(...)):
        try:
            creds = await asyncio.to_thread(resy_login, email.strip(), password)
        except AuthenticationError as exc:
            return _redirect("/settings", error=str(exc))
        except Exception:
            return _redirect("/settings", error="Could not reach Resy to log in. Try again.")
        db.save_credentials(
            api_key=creds.api_key,
            auth_token=creds.auth_token,
            payment_method_id=creds.payment_method_id,
            email=email.strip(),
        )
        resy = providers.get("resy")
        resy.credentials_changed()
        resy.set_enabled(True)
        daemon.load_pending_jobs()
        daemon.arm_drop_jobs()
        invalidate_account_cache()
        return _redirect("/settings", message="Resy connected.")

    @app.post("/settings/resy-test")
    async def settings_resy_test():
        resy = providers.get("resy")
        if not db.get_credentials():
            return _redirect("/settings", error="No Resy account connected.")

        def work():
            resy.resume()
            resy.list_reservations()

        try:
            await asyncio.to_thread(work)
        except ProviderError as exc:
            return _redirect("/settings", error=f"Resy check failed: {exc}")
        return _redirect("/settings", message="Resy connection is healthy.")

    @app.post("/settings/resy-logout")
    async def settings_resy_logout():
        db.delete_credentials()
        providers.get("resy").credentials_changed()
        invalidate_account_cache()
        return _redirect("/settings", message="Resy disconnected.")

    @app.post("/settings/providers/{name}/toggle")
    async def settings_provider_toggle(name: str, enabled: str = Form("0")):
        target = providers.get(name)
        if target is None or not hasattr(target, "set_enabled"):
            raise HTTPException(404, "Unknown provider")
        turn_on = enabled == "1"
        target.set_enabled(turn_on)
        invalidate_account_cache()
        if turn_on:
            daemon.poll_monitors_now()
        return _redirect("/settings", message=f"{target.label} is now {'on' if turn_on else 'off'}.")

    @app.post("/settings/providers/{name}/resume")
    async def settings_provider_resume(name: str):
        target = providers.get(name)
        if target is None:
            raise HTTPException(404, "Unknown provider")
        target.resume()
        daemon.poll_monitors_now()
        return _redirect("/settings", message=f"{target.label} will be tried again on the next check.")

    @app.post("/settings/diagnostics")
    async def settings_diagnostics():
        target = providers.get("opentable")
        if target is None or not hasattr(target, "diagnose"):
            raise HTTPException(404, "Diagnostics unavailable")
        report = await asyncio.to_thread(target.diagnose)
        parts = [
            f"Browser: {'OK' if report.get('browser') else 'failed'}",
            f"Internet: {'OK' if report.get('internet') else 'failed'}",
            f"OpenTable: {'OK' if report.get('opentable') else 'not reachable'}",
        ]
        text = " · ".join(parts) + (f". {report['detail']}" if report.get("detail") else "")
        if report.get("opentable"):
            return _redirect("/settings", message=text)
        return _redirect("/settings", error=text)

    @app.post("/settings/notifications")
    async def settings_notifications(url: str = Form("")):
        url = url.strip()
        if url and not url.lower().startswith("https://"):
            return _redirect("/settings", error="The notification address must start with https://")
        db.set_setting(notifications.SETTING_URL, url)
        if url:
            notifications.send(db, "Reservation Sniper", "Notifications are on. You will hear about bookings and tables that need you.")
            return _redirect("/settings", message="Notifications saved. A test message was sent.")
        return _redirect("/settings", message="Notifications turned off.")

    @app.post("/restaurants/{restaurant_id}/rule")
    async def update_release_rule(
        restaurant_id: int,
        release_days: int = Form(...),
        release_time: str = Form(...),
    ):
        restaurant = db.get_restaurant(restaurant_id)
        if not restaurant:
            raise HTTPException(404, "Restaurant not found")
        try:
            release_clock = datetime.strptime(release_time, "%H:%M").time()
        except ValueError:
            return _redirect("/settings", error="Enter the release time as HH:MM.")
        if release_days < 0 or release_days > 365:
            return _redirect("/settings", error="Days in advance must be between 0 and 365.")
        db.update_restaurant(
            restaurant_id,
            days_in_advance=release_days,
            release_time=release_clock,
            release_pattern=ReleasePattern.DAILY,
            release_verified=True,
            release_source=MANUAL_RULE_SOURCE,
            release_note=f"Set by you: {release_days} days ahead at {_clock_label(release_time)}.",
        )
        daemon.load_pending_jobs()
        armed = daemon.arm_drop_jobs(restaurant_id)
        extra = f" {armed} drop {'snipe' if armed == 1 else 'snipes'} armed." if armed else ""
        return _redirect("/settings", message=f"Release rule saved for {restaurant.name}.{extra}")

    @app.post("/restaurants/{restaurant_id}/rule/clear")
    async def clear_release_rule(restaurant_id: int):
        restaurant = db.get_restaurant(restaurant_id)
        if not restaurant:
            raise HTTPException(404, "Restaurant not found")
        db.update_restaurant(
            restaurant_id,
            release_verified=False,
            release_source=None,
            release_note="Exact release timing is not verified; continuous watch only.",
        )
        daemon.reconcile_drop_jobs()
        return _redirect("/settings", message=f"Release rule cleared for {restaurant.name}.")

    @app.post("/restaurants/{restaurant_id}/delete")
    async def delete_restaurant(restaurant_id: int):
        restaurant = db.get_restaurant(restaurant_id)
        if not restaurant:
            raise HTTPException(404, "Restaurant not found")
        if any(m.restaurant_id == restaurant_id for m in db.get_active_monitors()):
            return _redirect("/settings", error=f"Stop the active watch for {restaurant.name} before removing it.")
        for monitor in db.get_monitors():
            if monitor.restaurant_id == restaurant_id:
                db.delete_monitor(monitor.id)
        db.delete_restaurant(restaurant_id)
        return _redirect("/settings", message=f"Removed {restaurant.name}.")

    return app
