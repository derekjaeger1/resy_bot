"""Drives the OpenTable browser transport against a local stand-in site.

This proves the mechanics (shared browser worker, slot reading, guest
checkout, confirmation checks, refusal handling). It cannot prove that
OpenTable's live pages match; that needs a machine OpenTable will serve.
"""
import http.server
import os
import shutil
import threading
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest

from providers.opentable_web import (
    OpenTableBookingUnverified,
    OpenTableChallenge,
    OpenTableSlotGone,
    OpenTableUserActionRequired,
    OpenTableWebClient,
    OpenTableWebConfig,
)

BROWSER = os.getenv("TEST_BROWSER_EXECUTABLE") or next(
    (p for p in ("/opt/pw-browsers/chromium", shutil.which("chromium") or "", shutil.which("google-chrome") or "")
     if p and os.path.isfile(p)),
    "",
)
pytestmark = pytest.mark.skipif(not BROWSER, reason="no Chromium binary available")

DAY = "2026-12-18"


class FakeOpenTable(http.server.BaseHTTPRequestHandler):
    submitted = []

    def log_message(self, *args):
        pass

    def _send(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        kind = url.path.split("/")[-1]
        if url.path.startswith("/r/blocked"):
            return self._send("<h1>Access Denied</h1>", 403)
        if url.path.startswith("/r/"):
            def link(when):
                return f'<a href="/booking/details?kind={kind}&dateTime={when}&rid=7">{datetime.fromisoformat(when).strftime("%-I:%M %p")}</a>'
            return self._send(
                "<h1>Fake Place</h1><button>Notify me</button>"
                + link(f"{DAY}T18:30") + link(f"{DAY}T19:00") + link("2026-12-19T19:00")
            )
        if url.path == "/booking/details":
            when = datetime.fromisoformat(query["dateTime"][0])
            kind = query["kind"][0]
            extra = "<p>Credit card required to hold this table.</p>" if kind == "card" else ""
            if kind == "gone":
                return self._send("<p>Sorry, this time is no longer available. Select another time.</p>")
            return self._send(f"""
                <p>Fake Place, {when.strftime('%a, %b %-d')} at {when.strftime('%-I:%M %p')} for 2</p>{extra}
                <form method="get" action="/booking/submit">
                  <input type="hidden" name="kind" value="{kind}">
                  <input name="firstName" autocomplete="given-name"><input name="lastName" autocomplete="family-name">
                  <input type="email" name="email"><input type="tel" name="phone">
                  <button type="submit">Complete reservation</button>
                </form>""")
        if url.path == "/booking/submit":
            FakeOpenTable.submitted.append(query)
            if query["kind"][0] == "silent":
                return self._send("<p>Something went wrong.</p>")
            return self._send("<h1>Reservation confirmed</h1><p>Confirmation #ABC123</p>")
        self._send("not found", 404)


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenTable)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def client(tmp_path):
    FakeOpenTable.submitted.clear()
    return OpenTableWebClient(OpenTableWebConfig(
        profile_dir=str(tmp_path / "profile"), executable_path=BROWSER, timeout_ms=8000, idle_close_seconds=2,
    ))


DINER = dict(first_name="Ada", last_name="Lovelace", email="ada@example.com", phone="2125550100")


def test_reads_only_the_requested_day_and_books_with_confirmation(site, client):
    ref = f"{site}/r/ok"
    availability = client.get_availability(ref, day=DAY, party_size=2)
    assert [s.date_time.strftime("%H:%M") for s in availability.slots] == ["18:30", "19:00"]

    slot = availability.slots[1]
    result = client.book_visible_slot(
        ref, day=DAY, time_24h="19:00", party_size=2, slot_href=slot.raw["href"], **DINER
    )
    assert result.confirmation_number == "ABC123"
    assert FakeOpenTable.submitted[0]["firstName"] == ["Ada"]
    assert FakeOpenTable.submitted[0]["phone"] == ["2125550100"]


def test_card_required_is_never_submitted(site, client):
    ref = f"{site}/r/card"
    slot = client.get_availability(ref, day=DAY, party_size=2).slots[0]
    with pytest.raises(OpenTableUserActionRequired) as info:
        client.book_visible_slot(ref, day=DAY, time_24h="18:30", party_size=2, slot_href=slot.raw["href"], **DINER)
    assert info.value.reason == "payment"
    assert FakeOpenTable.submitted == []


def test_taken_slot_and_missing_confirmation_are_distinguished(site, client):
    gone = client.get_availability(f"{site}/r/gone", day=DAY, party_size=2).slots[0]
    with pytest.raises(OpenTableSlotGone):
        client.book_visible_slot(f"{site}/r/gone", day=DAY, time_24h="18:30", party_size=2,
                                 slot_href=gone.raw["href"], **DINER)
    silent = client.get_availability(f"{site}/r/silent", day=DAY, party_size=2).slots[0]
    with pytest.raises(OpenTableBookingUnverified):
        client.book_visible_slot(f"{site}/r/silent", day=DAY, time_24h="18:30", party_size=2,
                                 slot_href=silent.raw["href"], **DINER)


def test_refusal_pauses_without_retrying(site, client):
    with pytest.raises(OpenTableChallenge):
        client.get_availability(f"{site}/r/blocked", day=DAY, party_size=2)
    assert client.pause_state() is not None
    with pytest.raises(OpenTableChallenge):  # refused locally, no second request
        client.get_availability(f"{site}/r/ok", day=DAY, party_size=2)
    client.resume()
    assert client.get_availability(f"{site}/r/ok", day=DAY, party_size=2).slots
