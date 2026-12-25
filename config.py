"""Configuration settings for Reservation Sniper."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).parent.resolve()


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


_volume_path = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
DATA_DIR = Path(os.getenv("DATA_DIR") or _volume_path or BASE_DIR / "data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_PATH = Path(os.getenv("DATABASE_PATH") or DATA_DIR / "resy_bot.db")

APP_TIMEZONE = os.getenv("APP_TIMEZONE", "America/New_York")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
APP_SECRET_KEY = os.getenv("APP_SECRET_KEY", "")
COOKIE_SECURE = _flag("COOKIE_SECURE", True)
SESSION_COOKIE_NAME = "resybot_session"

# ---------------------------------------------------------------- Resy
RESY_API_BASE = "https://api.resy.com"
REQUEST_TIMEOUT_SECONDS = 15
USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"
RESY_API_KEY = "VbWk7s3L4KiK5fzlO7JD3Q5EYolJI7n5"

# Initial value of the Resy on/off switch. After first start the switch lives
# in Settings (stored in the database) so it can be flipped without a redeploy.
RESY_AUTOMATION_ENABLED = _flag("RESY_AUTOMATION_ENABLED", True)

# Pacing for the continuous watcher (not the drop sniper). These keep request
# volume low and stop on rate-limit signals; they do not disguise automation.
RESY_GLOBAL_MIN_REQUEST_INTERVAL_SECONDS = float(
    os.getenv("RESY_GLOBAL_MIN_REQUEST_INTERVAL_SECONDS", "2.0")
)
RESY_FIND_CACHE_SECONDS = float(os.getenv("RESY_FIND_CACHE_SECONDS", "10"))
RESY_BACKOFF_BASE_SECONDS = float(os.getenv("RESY_BACKOFF_BASE_SECONDS", "30"))
RESY_MAX_BACKOFF_SECONDS = float(os.getenv("RESY_MAX_BACKOFF_SECONDS", "900"))
# Most Resy date checks the watcher makes in one polling tick.
RESY_MAX_ACTIVE_WATCHES = int(os.getenv("RESY_MAX_ACTIVE_WATCHES", "5"))

# Drop sniper timing (used only in the short window around a verified release).
SNIPE_WINDOW_SECONDS = int(os.getenv("SNIPE_WINDOW_SECONDS", "10"))
SNIPE_EARLY_WAKE_SECONDS = int(os.getenv("SNIPE_EARLY_WAKE_SECONDS", "5"))
PRE_POLL_SECONDS = float(os.getenv("PRE_POLL_SECONDS", "1"))
POLL_INTERVAL_SECONDS = float(os.getenv("POLL_INTERVAL_SECONDS", "0.5"))

# Continuous watcher cadence.
MONITOR_POLL_TICK_SECONDS = int(os.getenv("MONITOR_POLL_TICK_SECONDS", "15"))
MONITOR_NEAR_INTERVAL_SECONDS = int(os.getenv("MONITOR_NEAR_INTERVAL_SECONDS", "15"))
MONITOR_WEEK_INTERVAL_SECONDS = int(os.getenv("MONITOR_WEEK_INTERVAL_SECONDS", "30"))
MONITOR_FAR_INTERVAL_SECONDS = int(os.getenv("MONITOR_FAR_INTERVAL_SECONDS", "60"))
# How many matching tables one check will try to book before giving up.
MAX_BOOKING_ATTEMPTS_PER_CHECK = int(os.getenv("MAX_BOOKING_ATTEMPTS_PER_CHECK", "3"))

# ---------------------------------------------------------------- OpenTable
# Official partner API credentials take priority over the browser transport.
OPENTABLE_API_ACCESS_TOKEN = os.getenv("OPENTABLE_API_ACCESS_TOKEN", "")
OPENTABLE_API_BASE_URL = os.getenv("OPENTABLE_API_BASE_URL", "")
OPENTABLE_WEB_ENABLED = _flag("OPENTABLE_WEB_ENABLED", True)
OPENTABLE_WEB_PROFILE_DIR = os.getenv(
    "OPENTABLE_WEB_PROFILE_DIR",
    str(DATA_DIR / "opentable-browser"),
)
OPENTABLE_WEB_HEADLESS = _flag("OPENTABLE_WEB_HEADLESS", True)
# Optional installed browser to drive instead of bundled Chromium, e.g. "chrome"
# when running the app on your own computer.
OPENTABLE_BROWSER_CHANNEL = os.getenv("OPENTABLE_BROWSER_CHANNEL", "").strip()
# Or an explicit browser binary path (overrides the channel).
OPENTABLE_BROWSER_EXECUTABLE = os.getenv("OPENTABLE_BROWSER_EXECUTABLE", "").strip()
# OpenTable pages are slow to check, so its watches poll less often than Resy.
OPENTABLE_MIN_CHECK_INTERVAL_SECONDS = int(
    os.getenv("OPENTABLE_MIN_CHECK_INTERVAL_SECONDS", "120")
)
# First pause after OpenTable refuses or challenges a request; doubles each time.
OPENTABLE_COOLDOWN_BASE_SECONDS = int(os.getenv("OPENTABLE_COOLDOWN_BASE_SECONDS", "900"))
OPENTABLE_COOLDOWN_MAX_SECONDS = int(os.getenv("OPENTABLE_COOLDOWN_MAX_SECONDS", "21600"))

# ---------------------------------------------------------------- Other
# Adds a built-in "Demo" provider with fake restaurants so the whole
# search -> watch -> book -> cancel lifecycle can be exercised offline.
SIMULATION_MODE = _flag("SIMULATION_MODE", False)

# Optional push notifications: an ntfy topic URL such as https://ntfy.sh/my-topic.
# Can also be set from Settings.
NOTIFY_URL = os.getenv("NOTIFY_URL", "").strip()
