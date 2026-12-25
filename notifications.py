"""Optional push notifications through an ntfy topic.

Set a topic URL (for example https://ntfy.sh/your-private-topic) in Settings
or the NOTIFY_URL environment variable, then subscribe to that topic in the
ntfy phone app. With no URL configured this module does nothing.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

import httpx

from config import NOTIFY_URL

logger = logging.getLogger(__name__)

SETTING_URL = "notify_url"
_recent: dict[str, float] = {}
_recent_lock = threading.Lock()


def notify_url(db) -> str:
    return (db.get_setting(SETTING_URL) or NOTIFY_URL or "").strip()


def _header_safe(value: str) -> str:
    return value.encode("ascii", "ignore").decode("ascii").replace("\n", " ").strip()


def send(db, title: str, message: str, *, url: Optional[str] = None,
         dedupe_key: Optional[str] = None, dedupe_seconds: int = 3600) -> bool:
    """Send one notification in the background. Returns False when skipped."""
    target = notify_url(db)
    if not target:
        return False
    if dedupe_key:
        now = time.time()
        with _recent_lock:
            if now - _recent.get(dedupe_key, 0) < dedupe_seconds:
                return False
            _recent[dedupe_key] = now

    headers = {"Title": _header_safe(title) or "Reservation Sniper"}
    if url:
        headers["Click"] = url

    def _post() -> None:
        try:
            httpx.post(target, content=message.encode("utf-8"), headers=headers, timeout=10)
        except Exception as exc:
            logger.warning("Notification failed: %s", type(exc).__name__)

    threading.Thread(target=_post, name="notify", daemon=True).start()
    return True
