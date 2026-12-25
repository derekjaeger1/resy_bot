# Reservation Sniper

One mobile-first app that watches restaurants on **Resy** and **OpenTable** and books the first table that fits.

Pick a restaurant, a date or a range of dates, a party size and a time window. The app checks immediately, keeps checking around the clock, books one table, and then closes the rest of that watch so you never end up with duplicates.

![Dashboard](docs/dashboard.png)

## What it does

- **Universal search** – type a name and Resy and OpenTable are searched side by side, or paste a restaurant's Resy / OpenTable link.
- **Watches over date ranges** – up to 14 nights in one watch; one booking satisfies the whole watch.
- **Drop snipes (Resy)** – when a restaurant's release schedule is confirmed (published by the restaurant, or entered by you in Settings), the app also fires at the exact release moment. Schedules are never guessed.
- **Reservation wallet** – upcoming reservations from your connected accounts plus everything the app booked, with cancel where the provider allows it.
- **Safe booking** – a table is only reported as booked when the provider confirms it. If a booking was submitted but could not be confirmed, the watch stops and tells you, instead of trying again. Tables that need a card or deposit are never submitted; you get a link.
- **Lists** – group restaurants into named lists (for example “Short list”), pick a date, time and party size, and see every restaurant on the list that has a table then. Tap a time to book it.
- **Notifications** – optional push through an [ntfy](https://ntfy.sh) topic when a table is booked or needs you.
- **Demo mode** – `SIMULATION_MODE=1` adds fake restaurants so the whole flow can be tried without touching a real provider.

## Run it

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/playwright install chromium        # only needed for OpenTable browser mode

APP_PASSWORD=choose-one COOKIE_SECURE=false ./venv/bin/python main.py
# open http://127.0.0.1:8080
```

Try it offline first: add `SIMULATION_MODE=1` and search for "demo".

On Railway the start command and health check are in `railway.json`; attach a volume so the database survives deploys.

## Settings (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `APP_PASSWORD` | – | Required. Password for the web app. |
| `APP_SECRET_KEY` | – | Signs the session cookie (falls back to the password). |
| `APP_TIMEZONE` | `America/New_York` | Timezone for dates and release times. |
| `COOKIE_SECURE` | `true` | Set `false` when running on plain http locally. |
| `DATA_DIR` | Railway volume or `./data` | Where the database lives. |
| `RESY_AUTOMATION_ENABLED` | `true` | Initial state of the Resy switch (afterwards it lives in Settings). |
| `POLL_INTERVAL_SECONDS` | `0.5` | Drop sniper poll interval during the release window. |
| `SNIPE_WINDOW_SECONDS` | `10` | How long a drop snipe keeps trying after release. |
| `RESY_GLOBAL_MIN_REQUEST_INTERVAL_SECONDS` | `2.0` | Minimum gap between watcher requests to Resy. |
| `OPENTABLE_API_ACCESS_TOKEN`, `OPENTABLE_API_BASE_URL` | – | Official OpenTable partner API. Used instead of the browser when set. |
| `OPENTABLE_WEB_HEADLESS` | `true` | Run the OpenTable browser without a window. |
| `OPENTABLE_BROWSER_CHANNEL` | – | Drive an installed browser, e.g. `chrome`. |
| `OPENTABLE_BROWSER_EXECUTABLE` | – | Explicit browser binary path. |
| `OPENTABLE_MIN_CHECK_INTERVAL_SECONDS` | `120` | Minimum gap between checks of one OpenTable date. |
| `NOTIFY_URL` | – | ntfy topic address (can also be set in Settings). |
| `SIMULATION_MODE` | `false` | Adds the offline Demo provider. |

## Provider notes — read this

**Resy.** Works through the same API the Resy site uses, with your own account. Resy does not permit automated booking and has warned accounts that use it; the switch in Settings stops every Resy request. On a rate-limit response the app stops and waits rather than pushing through.

**OpenTable.** Two ways in:

1. *Official partner API* – set the two `OPENTABLE_API_*` variables. Requires OpenTable partner approval. Add restaurants by pasting a link that contains `rid=`.
2. *Browser mode* – drives the normal OpenTable website and guest checkout with your diner details.

OpenTable refuses connections from most cloud servers before any page loads (in the browser this shows as `ERR_HTTP2_PROTOCOL_ERROR`). That is OpenTable's own blocking, and this app does not try to get around it: no stealth patches, CAPTCHA solving, fingerprint spoofing or proxy rotation. When it happens OpenTable is paused with a growing cooldown and Settings says so; "Test OpenTable access" in Settings tells you whether the machine you are running on is served. In practice browser mode needs to run from a network OpenTable serves normally, such as a computer at home.

## How it is built

```
main.py                 entry point
config.py               environment configuration
providers/
  base.py               the interface every provider implements
  registry.py           which providers are active
  resy_provider.py      Resy adapter (uses resy/client.py)
  opentable_provider.py OpenTable adapter (official API or browser)
  opentable_web.py      browser transport
  opentable.py          official partner API client
  simulated.py          offline Demo provider
scheduler/
  daemon.py             the watcher loop, drop-snipe scheduling, duplicate prevention
  sniper.py             Resy drop sniper
storage/                SQLite models and queries (self-migrating)
web/                    FastAPI routes, templates, CSS, JS
notifications.py        ntfy push
release_rules.py        confirmed release schedules
tests/                  pytest suite (no real provider is contacted)
```

Adding a provider means implementing `ReservationProvider` in `providers/base.py` and registering it in `providers/registry.py`; search, watching, booking, the wallet and Settings pick it up from there.

## Tests

```bash
./venv/bin/pip install pytest
./venv/bin/python -m pytest tests -q
```

## Disclaimer

For personal use. Automated booking may be against a provider's terms of service; you are responsible for how you use it.
