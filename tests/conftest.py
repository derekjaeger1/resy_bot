"""Shared fixtures. Nothing in this suite touches a real reservation provider."""
import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="sniper-tests-")
os.environ["DATA_DIR"] = _tmp
os.environ["DATABASE_PATH"] = str(Path(_tmp) / "unused.db")
os.environ["SIMULATION_MODE"] = "1"
os.environ["NOTIFY_URL"] = ""
os.environ.setdefault("APP_PASSWORD", "test-password")
os.environ["COOKIE_SECURE"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datetime import time, timedelta  # noqa: E402

import pytest  # noqa: E402

from app_time import now_local_naive  # noqa: E402
from providers.registry import ProviderRegistry  # noqa: E402
from providers.simulated import SimulatedProvider  # noqa: E402
from scheduler.daemon import SchedulerDaemon  # noqa: E402
from storage.database import Database  # noqa: E402


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "test.db"))


@pytest.fixture
def sim(db):
    return SimulatedProvider(db)


@pytest.fixture
def daemon(db, sim):
    return SchedulerDaemon(db, ProviderRegistry(db, [sim]))


@pytest.fixture
def tomorrow():
    return now_local_naive().date() + timedelta(days=1)


@pytest.fixture
def make_watch(db):
    """Create a watch (one row per date) against a demo restaurant."""

    def _make(venue="demo-bistro", *, start, days=1, party=2, time_start="18:00", time_end="21:00", group="g1"):
        restaurant = db.get_restaurant_by_provider("demo", venue)
        if not restaurant:
            restaurant = db.add_restaurant(
                venue_id=-abs(hash(venue)) % 10**9 - 1,
                name=venue.replace("-", " ").title(),
                release_time=time(0, 0),
                provider="demo",
                provider_venue_id=venue,
            )
        monitors = [
            db.add_monitor(
                restaurant_id=restaurant.id,
                target_date=start + timedelta(days=offset),
                party_size=party,
                preferred_time="19:30",
                time_window=90,
                watch_group_id=group,
                time_start=time_start,
                time_end=time_end,
            )
            for offset in range(days)
        ]
        return restaurant, monitors

    return _make
