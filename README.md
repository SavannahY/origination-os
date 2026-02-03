# Origination OS (Energy Storage)

FastAPI-based intake app for US C&I energy storage origination.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000` in your browser.

## Minimal intake

Required inputs: location (single line) and electricity bill upload. Everything else is optional.

## Interval CSV format

To render hourly and seasonal curves, upload a CSV with a timestamp column and a kWh (or kW) column.
Example headers: `timestamp,kWh`

## Live incentives (optional)

Set these environment variables to enable live incentive lookups:

- `DSIRE_API_URL` (required for DSIRE lookups)
- `DSIRE_API_KEY` (optional, if your DSIRE endpoint requires auth)
- `OPENEI_API_KEY` (required for utility incentives via OpenEI)

Curated incentives in `app/data/incentives.py` are seed entries that should be verified.
