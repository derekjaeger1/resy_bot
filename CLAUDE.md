# Resy Bot - Project Context

## Overview
A Python-based Resy reservation sniper with web UI for sniping hard-to-get restaurant reservations.

## Development Setup

```bash
# Always activate the virtual environment first
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Run the web server
python main.py

# Run tests
python -m pytest tests -q
```

## IMPORTANT: Running Python Commands

When running Python scripts or one-liners from the command line, ALWAYS use the venv Python:

```bash
# Correct - use venv python
./venv/bin/python -c "from storage.database import Database; ..."
./venv/bin/python main.py

# Wrong - will fail with missing modules
python3 -c "from storage.database import Database; ..."
poetry run python ...  # No poetry in this project
```

## Project Structure

See README.md ("How it is built"). Key points:

- All provider access goes through `providers/base.py::ReservationProvider`
  (Resy, OpenTable, and the offline Demo provider enabled by `SIMULATION_MODE=1`).
- `scheduler/daemon.py` is the single watcher path for every provider; a per-watch
  lock plus a status re-read prevents double booking.
- `scheduler/sniper.py` is the Resy-only drop sniper (verified release rules only).
- The OpenTable browser transport must never gain stealth / anti-bot bypass code.
  On a refusal or challenge it pauses with a cooldown and reports it.
- Resy wire calls in `resy/client.py` (find/details/book) are known to work; do not
  change their request shapes without a live check.

## Tests

```bash
./venv/bin/python -m pytest tests -q    # no real provider is contacted
```

Run the app offline: `APP_PASSWORD=x COOKIE_SECURE=false SIMULATION_MODE=1 ./venv/bin/python main.py`
