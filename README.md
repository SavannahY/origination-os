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

## Deploy so others can access it

### Option A: Render (recommended for fastest public URL)

1. Push this repo to GitHub.
2. In Render, create a new **Web Service** from the GitHub repo.
3. Render will auto-detect `render.yaml` in this repo.
4. Deploy and share the generated `https://...onrender.com` URL.

Manual settings (if needed):

- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`

### Option B: Railway / other Procfile-based platforms

This repo includes a `Procfile`:

```text
web: uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

Most platforms that support Procfile can run it directly.

### Important production notes

- Uploaded files and generated outputs are stored in `/tmp` in this app. On many cloud platforms this is ephemeral and can be cleared on restart.
- The Excel model template path defaults to a local machine path. For cloud use, set `MODEL_TEMPLATE_XLSX` to a file path that exists in the deployed environment.
