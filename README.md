# Bharatnomy Financial Data Platform

Simple, automated NSDL financial data platform:

- **4 scraper Python files** (`scrapers/`)
- **4 persistent JSON files** (`data/`) with cumulative history & revision tracking inside
- **1 FastAPI backend** (`api.py`) serving 4 primary endpoints
- **1 GitHub Actions workflow** (`.github/workflows/finance-data-update.yml`)

> **Database:** Neon PostgreSQL is intentionally postponed. JSON is the primary dashboard data source; pass `--csv` to any scraper if you want optional CSV copies.

## Structure

```
financedataset/
  scrapers/
    latest_fpi_dii.py       -> data/latest_fpi_dii.json       (separate fpi & dii sections)
    current_month.py        -> data/current_month.json        (separate investments & derivatives sections)
    fortnightly_sector.py   -> data/fortnightly_sector.json   (all historical periods inside)
    financial_year.py       -> data/financial_year.json       (INR + USD + revisions inside)
  data/
    latest_fpi_dii.json
    current_month.json
    fortnightly_sector.json
    financial_year.json
  api.py
  .github/workflows/finance-data-update.yml
  requirements.txt
  render.yaml
  .env.example
```

## Official NSDL Sources

All scrapers default to production (`https://fpi.nsdl.co.in/web`) and accept `--host prod|pilot` explicitly (never silently switching hosts, because `pilot` serves stale reports).

| Scraper | Source URL |
|---|---|
| `scrapers/latest_fpi_dii.py` | `https://fpi.nsdl.co.in/web/Reports/Latest.aspx` & `https://fpi.nsdl.co.in/web/Users/DIIGenerateReport.aspx?Rep=L` |
| `scrapers/current_month.py` | `https://fpi.nsdl.co.in/web/Reports/Monthly.aspx` |
| `scrapers/fortnightly_sector.py` | `https://fpi.nsdl.co.in/web/Reports/FPI_Fortnightly_Selection.aspx` |
| `scrapers/financial_year.py` | `https://fpi.nsdl.co.in/web/Reports/Yearwise.aspx?RptType=5` |

## API Endpoints

- `GET /api/latest` — Latest FPI & DII snapshots (pass `?include_history=true` or date filters for history)
- `GET /api/current-month` — Cumulative Current Month investments & derivatives (`?reporting_date=`, `?start_date=`, `?end_date=`, `?category=`, `?product=`)
- `GET /api/fortnightly-sector` — Fortnightly sector-wise FPI AUC & net flows (`?period_end_date=`, `?start_date=`, `?end_date=`, `?sector=`, `?metric_type=`, `?currency=`, `?row_type=`)
- `GET /api/financial-year` — Annual FY net flows INR & USD (`?financial_year=`, `?start_fy=`, `?end_fy=`, `?currency=`, `?row_type=`)
- Interactive Swagger docs: `/docs`

## Run Locally

```powershell
python -m pip install -r requirements.txt

python scrapers/latest_fpi_dii.py
python scrapers/current_month.py
python scrapers/fortnightly_sector.py --max-periods 6
python scrapers/financial_year.py

# Optional full fortnightly backfill (358+ periods back to Jan 2012):
python scrapers/fortnightly_sector.py --backfill-all

# Optional CSV copies:
python scrapers/latest_fpi_dii.py --csv

# Start API:
uvicorn api:app --reload --host 0.0.0.0 --port 8000
```

## Deploy on Render

Connect this GitHub repo to Render using `render.yaml`:
- Start command: `uvicorn api:app --host 0.0.0.0 --port $PORT`
- Health check: `/`
- GitHub Actions runs Monday–Friday at 15:00 UTC (20:30 IST), commits updated `data/*.json` with `[skip ci]`, and Render auto-deploys.
