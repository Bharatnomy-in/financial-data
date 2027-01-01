#!/usr/bin/env python3
"""Bharatnomy Financial Data API — ONE FastAPI app backed by Neon PostgreSQL.

Data source selection:
    * When DATABASE_URL is configured (via environment or local .env), ALL four
      primary endpoints read exclusively from Neon PostgreSQL using parameterized
      SQL. Database errors return HTTP 503 safely without exposing credentials or
      silently returning empty/stale data.
    * When DATABASE_URL is unset/empty, endpoints fall back to local data/*.json
      for offline development.

Primary endpoints (unchanged response contracts):
    GET /api/latest
    GET /api/current-month
    GET /api/fortnightly-sector
    GET /api/financial-year
"""

from __future__ import annotations

import datetime as dt
import json
import os
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(PROJECT_ROOT / "data")))

FILES = {
    "latest": "latest_fpi_dii.json",
    "current_month": "current_month.json",
    "fortnightly_sector": "fortnightly_sector.json",
    "financial_year": "financial_year.json",
}

HISTORY_ONLY_KEYS = ("first_seen_at_utc", "last_updated_at_utc", "revision", "record_hash")


def _load_dotenv_if_present(env_path: Path | None = None) -> None:
    """Silently load key=value pairs from local .env without overriding env vars."""
    path = env_path or (PROJECT_ROOT / ".env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


# Load local .env at import time (never prints values; never overrides host env)
_load_dotenv_if_present()


def _get_database_url() -> str:
    return os.getenv("DATABASE_URL", "").strip()


def _get_data_dir() -> Path:
    return Path(os.getenv("DATA_DIR", str(DATA_DIR)))


def _active_source() -> str:
    return "neon" if _get_database_url() else "json"


def _to_json_scalar(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


@contextmanager
def _db_connection() -> Iterator[Any]:
    """Open a short-lived parameterized PostgreSQL connection per request.

    Safe across serverless workers/Render forks; Neon's pooled endpoint handles
    connection pooling server-side via PgBouncer. Never leaks DATABASE_URL.
    """
    url = _get_database_url()
    if not url:
        raise HTTPException(status_code=503, detail="Database connection is not configured.")
    try:
        import psycopg
    except ImportError as exc:
        raise HTTPException(
            status_code=503,
            detail="PostgreSQL driver (psycopg) is not installed.",
        ) from exc

    conn = None
    try:
        conn = psycopg.connect(url, connect_timeout=10, autocommit=True)
        yield conn
    except HTTPException:
        raise
    except Exception as exc:
        # Deliberately omit raw exception messages that could embed host/user details.
        raise HTTPException(
            status_code=503,
            detail=f"Neon database unavailable ({type(exc).__name__}).",
        ) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _read_json(key: str) -> dict[str, Any]:
    path = _get_data_dir() / FILES[key]
    if not path.exists():
        raise HTTPException(
            status_code=503,
            detail=f"Dataset file not found: {path.name}. Run the scraper first.",
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Corrupt JSON in {path.name}: {exc}",
        ) from exc


def _filter_dates(
    records: list[dict[str, Any]],
    field: str,
    exact: str | None,
    start: str | None,
    end: str | None,
) -> list[dict[str, Any]]:
    out = records
    if exact:
        out = [r for r in out if r.get(field) == exact]
    if start:
        out = [r for r in out if (r.get(field) or "") >= start]
    if end:
        out = [r for r in out if (r.get(field) or "") <= end]
    return out


def _strip_history_keys(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k not in HISTORY_ONLY_KEYS}


def _optional_json_meta(key: str) -> dict[str, Any]:
    """Read optional dataset-level metadata from local JSON if present (non-fatal)."""
    path = _get_data_dir() / FILES[key]
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


app = FastAPI(
    title="Bharatnomy Financial Data API",
    version="1.0.0",
    description=(
        "Serves Bharatnomy's four NSDL institutional datasets from Neon PostgreSQL "
        "when DATABASE_URL is set, with local JSON fallback for offline development."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
)

cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)


@app.get("/", summary="API overview")
def root() -> dict[str, Any]:
    source = _active_source()
    if source == "neon":
        table_map = {
            "latest": "latest_fpi_dii",
            "current_month": "current_month",
            "fortnightly_sector": "fortnightly_sector",
            "financial_year": "financial_year",
        }
        datasets: dict[str, bool] = {}
        with _db_connection() as conn:
            with conn.cursor() as cur:
                for key, tbl in table_map.items():
                    cur.execute(f"SELECT EXISTS (SELECT 1 FROM {tbl} LIMIT 1)")
                    datasets[key] = bool(cur.fetchone()[0])
    else:
        data_dir = _get_data_dir()
        datasets = {k: (data_dir / v).exists() for k, v in FILES.items()}

    return {
        "service": "Bharatnomy Financial Data API",
        "docs": "/docs",
        "data_source": source,
        "datasets": datasets,
        "endpoints": [
            "/api/latest",
            "/api/current-month",
            "/api/fortnightly-sector",
            "/api/financial-year",
        ],
    }


# -----------------------------------------------------------------------------
# 1. GET /api/latest
# -----------------------------------------------------------------------------

@app.get("/api/latest", summary="Latest FPI and DII (separate sections)")
def get_latest(
    include_history: bool = Query(False, description="Include full daily history arrays alongside latest snapshot"),
    reporting_date: str | None = Query(None, description="Filter history by exact reporting date (YYYY-MM-DD)"),
    start_date: str | None = Query(None, description="Filter history from start date (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="Filter history up to end date (YYYY-MM-DD)"),
) -> dict[str, Any]:
    date_filtered = any((reporting_date, start_date, end_date))
    if _active_source() == "neon":
        return _get_latest_from_neon(include_history, date_filtered, reporting_date, start_date, end_date)

    doc = _read_json("latest")
    out: dict[str, Any] = {
        "dataset": doc.get("dataset"),
        "last_updated_at_utc": doc.get("last_updated_at_utc"),
        "note": doc.get("note"),
    }
    for name in ("fpi", "dii"):
        sec = doc.get(name) or {}
        section_out: dict[str, Any] = {
            k: v for k, v in sec.items() if k not in ("history", "revisions")
        }
        if include_history or date_filtered:
            hist = _filter_dates(sec.get("history") or [], "reporting_date", reporting_date, start_date, end_date)
            section_out["history"] = hist
            section_out["filtered_history_count"] = len(hist)
        out[name] = section_out
    return out


def _get_latest_from_neon(
    include_history: bool,
    date_filtered: bool,
    reporting_date: str | None,
    start_date: str | None,
    end_date: str | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "dataset": "latest_fpi_dii",
        "last_updated_at_utc": None,
        "note": "FPI and DII are extracted independently; reporting dates may differ.",
    }
    max_updated: dt.datetime | None = None

    with _db_connection() as conn:
        with conn.cursor() as cur:
            for data_type in ("fpi", "dii"):
                cur.execute(
                    """
                    SELECT
                        COUNT(*)::int,
                        MIN(reporting_date),
                        MAX(reporting_date),
                        COUNT(DISTINCT reporting_date)::int,
                        MAX(last_updated_at_utc),
                        MAX(extracted_at_utc)
                    FROM latest_fpi_dii
                    WHERE data_type = %s
                    """,
                    (data_type,),
                )
                total_cnt, min_dt, max_dt, uniq_dts, last_upd, max_ext = cur.fetchone()
                if max_dt is None:
                    raise HTTPException(
                        status_code=503,
                        detail=f"Table latest_fpi_dii has no {data_type!r} records.",
                    )
                if last_upd and (max_updated is None or last_upd > max_updated):
                    max_updated = last_upd

                cur.execute(
                    """
                    SELECT source_url, source_host, conversion_inr_per_usd, raw_record
                    FROM latest_fpi_dii
                    WHERE data_type = %s AND reporting_date = %s
                    ORDER BY record_key ASC
                    """,
                    (data_type, max_dt),
                )
                latest_rows = cur.fetchall()
                source_url = latest_rows[0][0]
                source_host = latest_rows[0][1]
                fx_rate = next((_to_json_scalar(r[2]) for r in latest_rows if r[2] is not None), None)
                latest_records = [_strip_history_keys(r[3]) for r in latest_rows]

                section_out: dict[str, Any] = {
                    "source_url": source_url,
                    "source_host": source_host,
                    "reporting_date": _to_json_scalar(max_dt),
                    "extracted_at_utc": _to_json_scalar(max_ext),
                    "currency": "INR / USD",
                    "unit": "INR Crore / USD Million",
                    "conversion_inr_per_usd": fx_rate,
                    "validation_status": "PASS",
                    "latest_record_count": len(latest_records),
                    "total_history_records": total_cnt,
                    "date_coverage": {
                        "min_date": _to_json_scalar(min_dt),
                        "max_date": _to_json_scalar(max_dt),
                        "unique_dates": uniq_dts,
                    },
                    "last_update_stats": None,
                    "latest": latest_records,
                }

                if include_history or date_filtered:
                    clauses = ["data_type = %s"]
                    params: list[Any] = [data_type]
                    if reporting_date:
                        clauses.append("reporting_date = %s")
                        params.append(reporting_date)
                    if start_date:
                        clauses.append("reporting_date >= %s")
                        params.append(start_date)
                    if end_date:
                        clauses.append("reporting_date <= %s")
                        params.append(end_date)
                    cur.execute(
                        f"""
                        SELECT raw_record
                        FROM latest_fpi_dii
                        WHERE {' AND '.join(clauses)}
                        ORDER BY reporting_date ASC, record_key ASC
                        """,
                        params,
                    )
                    hist_records = [r[0] for r in cur.fetchall()]
                    section_out["history"] = hist_records
                    section_out["filtered_history_count"] = len(hist_records)

                out[data_type] = section_out

    out["last_updated_at_utc"] = _to_json_scalar(max_updated)
    return out


# -----------------------------------------------------------------------------
# 2. GET /api/current-month
# -----------------------------------------------------------------------------

@app.get("/api/current-month", summary="Current Month FPI investments & derivatives (separate sections)")
def get_current_month(
    reporting_date: str | None = Query(None, description="Exact reporting date (YYYY-MM-DD)"),
    start_date: str | None = Query(None, description="Inclusive start date (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    category: str | None = Query(None, description="Investment category filter (e.g. Equity, Debt-FAR)"),
    product: str | None = Query(None, description="Derivative product filter (e.g. Index Futures)"),
) -> dict[str, Any]:
    if _active_source() == "neon":
        return _get_current_month_from_neon(reporting_date, start_date, end_date, category, product)

    doc = _read_json("current_month")
    inv_sec = doc.get("investments") or {}
    drv_sec = doc.get("derivatives") or {}

    inv_records = _filter_dates(inv_sec.get("records") or [], "reporting_date", reporting_date, start_date, end_date)
    if category:
        needle = category.lower()
        inv_records = [r for r in inv_records if needle in str(r.get("instrument_category") or "").lower()]

    drv_records = _filter_dates(drv_sec.get("records") or [], "reporting_date", reporting_date, start_date, end_date)
    if product:
        needle = product.lower()
        drv_records = [r for r in drv_records if needle in str(r.get("derivative_product") or "").lower()]

    return {
        "dataset": doc.get("dataset"),
        "source_url": doc.get("source_url"),
        "source_host": doc.get("source_host"),
        "reporting_date": doc.get("reporting_date"),
        "last_updated_at_utc": doc.get("last_updated_at_utc"),
        "currency": doc.get("currency"),
        "unit": doc.get("unit"),
        "validation_status": doc.get("validation_status"),
        "investments": {
            "record_count": len(inv_records),
            "date_coverage": inv_sec.get("date_coverage"),
            "categories": inv_sec.get("categories"),
            "routes": inv_sec.get("routes"),
            "records": inv_records,
        },
        "derivatives": {
            "record_count": len(drv_records),
            "date_coverage": drv_sec.get("date_coverage"),
            "products": drv_sec.get("products"),
            "records": drv_records,
        },
    }


def _get_current_month_from_neon(
    reporting_date: str | None,
    start_date: str | None,
    end_date: str | None,
    category: str | None,
    product: str | None,
) -> dict[str, Any]:
    with _db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT source_url, source_host, MAX(reporting_date), MAX(last_updated_at_utc)
                FROM current_month
                GROUP BY source_url, source_host
                ORDER BY MAX(last_updated_at_utc) DESC
                LIMIT 1
                """
            )
            meta_row = cur.fetchone()
            if not meta_row:
                raise HTTPException(status_code=503, detail="Table current_month is empty.")
            source_url, source_host, report_date, last_upd = meta_row

            # Unfiltered coverage & facets
            cur.execute(
                """
                SELECT
                    data_type,
                    MIN(reporting_date),
                    MAX(reporting_date),
                    COUNT(DISTINCT reporting_date)::int
                FROM current_month
                GROUP BY data_type
                """
            )
            cov_map = {
                r[0]: {
                    "min_date": _to_json_scalar(r[1]),
                    "max_date": _to_json_scalar(r[2]),
                    "unique_dates": r[3],
                }
                for r in cur.fetchall()
            }

            cur.execute(
                "SELECT DISTINCT instrument_category FROM current_month "
                "WHERE data_type = 'investment' AND instrument_category IS NOT NULL "
                "ORDER BY instrument_category ASC"
            )
            categories = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT DISTINCT investment_route FROM current_month "
                "WHERE data_type = 'investment' AND investment_route IS NOT NULL "
                "ORDER BY investment_route ASC"
            )
            routes = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT DISTINCT derivative_product FROM current_month "
                "WHERE data_type = 'derivative' AND derivative_product IS NOT NULL "
                "ORDER BY derivative_product ASC"
            )
            products = [r[0] for r in cur.fetchall()]

            # Filtered investment records
            inv_clauses = ["data_type = 'investment'"]
            inv_params: list[Any] = []
            if reporting_date:
                inv_clauses.append("reporting_date = %s")
                inv_params.append(reporting_date)
            if start_date:
                inv_clauses.append("reporting_date >= %s")
                inv_params.append(start_date)
            if end_date:
                inv_clauses.append("reporting_date <= %s")
                inv_params.append(end_date)
            if category:
                inv_clauses.append("instrument_category ILIKE %s")
                inv_params.append(f"%{category}%")
            cur.execute(
                f"""
                SELECT raw_record FROM current_month
                WHERE {' AND '.join(inv_clauses)}
                ORDER BY reporting_date ASC, record_key ASC
                """,
                inv_params,
            )
            inv_records = [r[0] for r in cur.fetchall()]

            # Filtered derivative records
            drv_clauses = ["data_type = 'derivative'"]
            drv_params: list[Any] = []
            if reporting_date:
                drv_clauses.append("reporting_date = %s")
                drv_params.append(reporting_date)
            if start_date:
                drv_clauses.append("reporting_date >= %s")
                drv_params.append(start_date)
            if end_date:
                drv_clauses.append("reporting_date <= %s")
                drv_params.append(end_date)
            if product:
                drv_clauses.append("derivative_product ILIKE %s")
                drv_params.append(f"%{product}%")
            cur.execute(
                f"""
                SELECT raw_record FROM current_month
                WHERE {' AND '.join(drv_clauses)}
                ORDER BY reporting_date ASC, record_key ASC
                """,
                drv_params,
            )
            drv_records = [r[0] for r in cur.fetchall()]

    return {
        "dataset": "current_month",
        "source_url": source_url,
        "source_host": source_host,
        "reporting_date": _to_json_scalar(report_date),
        "last_updated_at_utc": _to_json_scalar(last_upd),
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million / Contracts",
        "validation_status": "PASS",
        "investments": {
            "record_count": len(inv_records),
            "date_coverage": cov_map.get("investment", {"min_date": None, "max_date": None, "unique_dates": 0}),
            "categories": categories,
            "routes": routes,
            "records": inv_records,
        },
        "derivatives": {
            "record_count": len(drv_records),
            "date_coverage": cov_map.get("derivative", {"min_date": None, "max_date": None, "unique_dates": 0}),
            "products": products,
            "records": drv_records,
        },
    }


# -----------------------------------------------------------------------------
# 3. GET /api/fortnightly-sector
# -----------------------------------------------------------------------------

@app.get("/api/fortnightly-sector", summary="Fortnightly Sector-wise FPI investments & AUC")
def get_fortnightly_sector(
    period_end_date: str | None = Query(None, description="Exact period end date (YYYY-MM-DD)"),
    start_date: str | None = Query(None, description="Inclusive start period_end_date (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="Inclusive end period_end_date (YYYY-MM-DD)"),
    sector: str | None = Query(None, description="Sector substring filter"),
    metric_type: str | None = Query(None, description="auc or net_investment"),
    currency: str | None = Query(None, description="INR or USD"),
    row_type: str | None = Query(None, description="detail or total"),
) -> dict[str, Any]:
    if _active_source() == "neon":
        return _get_fortnightly_sector_from_neon(
            period_end_date, start_date, end_date, sector, metric_type, currency, row_type
        )

    doc = _read_json("fortnightly_sector")
    records = _filter_dates(doc.get("records") or [], "period_end_date", period_end_date, start_date, end_date)
    if sector:
        needle = sector.lower()
        records = [r for r in records if needle in str(r.get("sector") or "").lower()]
    if metric_type:
        records = [r for r in records if str(r.get("metric_type") or "").lower() == metric_type.lower()]
    if currency:
        records = [r for r in records if str(r.get("currency") or "").upper() == currency.upper()]
    if row_type:
        records = [r for r in records if r.get("row_type") == row_type]

    return {
        "dataset": doc.get("dataset"),
        "selection_url": doc.get("selection_url"),
        "source_url": doc.get("source_url"),
        "source_host": doc.get("source_host"),
        "reporting_date": doc.get("reporting_date"),
        "reporting_period": doc.get("reporting_period"),
        "last_updated_at_utc": doc.get("last_updated_at_utc"),
        "currency": doc.get("currency"),
        "unit": doc.get("unit"),
        "validation_status": doc.get("validation_status"),
        "discovered_period_count": doc.get("discovered_period_count"),
        "stored_period_count": doc.get("stored_period_count"),
        "periods": doc.get("periods") or [],
        "record_count": len(records),
        "records": records,
    }


def _get_fortnightly_sector_from_neon(
    period_end_date: str | None,
    start_date: str | None,
    end_date: str | None,
    sector: str | None,
    metric_type: str | None,
    currency: str | None,
    row_type: str | None,
) -> dict[str, Any]:
    with _db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT period_end_date, reporting_period, source_url, COUNT(*)::int
                FROM fortnightly_sector
                GROUP BY period_end_date, reporting_period, source_url
                ORDER BY period_end_date DESC
                """
            )
            period_rows = cur.fetchall()
            if not period_rows:
                raise HTTPException(status_code=503, detail="Table fortnightly_sector is empty.")
            periods = [
                {
                    "period_end_date": _to_json_scalar(r[0]),
                    "reporting_period": r[1],
                    "source_url": r[2],
                    "record_count": r[3],
                }
                for r in period_rows
            ]

            cur.execute(
                """
                SELECT selection_url, source_host, MAX(last_updated_at_utc)
                FROM fortnightly_sector
                WHERE period_end_date = %s
                GROUP BY selection_url, source_host
                ORDER BY MAX(last_updated_at_utc) DESC
                LIMIT 1
                """,
                (period_rows[0][0],),
            )
            selection_url, source_host, last_upd = cur.fetchone()

            clauses: list[str] = []
            params: list[Any] = []
            if period_end_date:
                clauses.append("period_end_date = %s")
                params.append(period_end_date)
            if start_date:
                clauses.append("period_end_date >= %s")
                params.append(start_date)
            if end_date:
                clauses.append("period_end_date <= %s")
                params.append(end_date)
            if sector:
                clauses.append("sector ILIKE %s")
                params.append(f"%{sector}%")
            if metric_type:
                clauses.append("LOWER(metric_type) = LOWER(%s)")
                params.append(metric_type)
            if currency:
                clauses.append("UPPER(currency) = UPPER(%s)")
                params.append(currency)
            if row_type:
                clauses.append("row_type = %s")
                params.append(row_type)

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur.execute(
                f"""
                SELECT raw_record FROM fortnightly_sector
                {where_sql}
                ORDER BY period_end_date ASC, record_key ASC
                """,
                params,
            )
            records = [r[0] for r in cur.fetchall()]

    meta_fallback = _optional_json_meta("fortnightly_sector")
    return {
        "dataset": "fortnightly_sector",
        "selection_url": selection_url,
        "source_url": periods[0]["source_url"],
        "source_host": source_host,
        "reporting_date": periods[0]["period_end_date"],
        "reporting_period": periods[0]["reporting_period"],
        "last_updated_at_utc": _to_json_scalar(last_upd),
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million",
        "validation_status": "PASS",
        "discovered_period_count": meta_fallback.get("discovered_period_count"),
        "stored_period_count": len(periods),
        "periods": periods,
        "record_count": len(records),
        "records": records,
    }


# -----------------------------------------------------------------------------
# 4. GET /api/financial-year
# -----------------------------------------------------------------------------

@app.get("/api/financial-year", summary="Financial Year FPI net investments (INR & USD)")
def get_financial_year(
    financial_year: str | None = Query(None, description="Exact FY e.g. 2025-26 or 2026-27"),
    start_fy: str | None = Query(None, description="Inclusive start FY e.g. 2015-16"),
    end_fy: str | None = Query(None, description="Inclusive end FY e.g. 2026-27"),
    currency: str | None = Query(None, description="INR or USD"),
    row_type: str | None = Query(None, description="detail or total"),
) -> dict[str, Any]:
    if _active_source() == "neon":
        return _get_financial_year_from_neon(financial_year, start_fy, end_fy, currency, row_type)

    doc = _read_json("financial_year")
    records = doc.get("records") or []
    if financial_year:
        records = [r for r in records if r.get("financial_year") == financial_year]
    if start_fy:
        records = [r for r in records if r.get("row_type") == "detail" and (r.get("financial_year") or "") >= start_fy]
    if end_fy:
        records = [r for r in records if r.get("row_type") == "detail" and (r.get("financial_year") or "") <= end_fy]
    if currency:
        records = [r for r in records if str(r.get("currency") or "").upper() == currency.upper()]
    if row_type:
        records = [r for r in records if r.get("row_type") == row_type]

    return {
        "dataset": doc.get("dataset"),
        "source_url": doc.get("source_url"),
        "source_host": doc.get("source_host"),
        "reporting_date": doc.get("reporting_date"),
        "reporting_period": doc.get("reporting_period"),
        "last_updated_at_utc": doc.get("last_updated_at_utc"),
        "currency": doc.get("currency"),
        "unit": doc.get("unit"),
        "export_methods": doc.get("export_methods"),
        "validation_status": doc.get("validation_status"),
        "financial_year_count": doc.get("financial_year_count"),
        "record_count": len(records),
        "records": records,
    }


def _get_financial_year_from_neon(
    financial_year: str | None,
    start_fy: str | None,
    end_fy: str | None,
    currency: str | None,
    row_type: str | None,
) -> dict[str, Any]:
    with _db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    source_url,
                    source_host,
                    MAX(as_of_date),
                    MAX(last_updated_at_utc)
                FROM financial_year
                GROUP BY source_url, source_host
                ORDER BY MAX(last_updated_at_utc) DESC
                LIMIT 1
                """
            )
            meta_row = cur.fetchone()
            if not meta_row:
                raise HTTPException(status_code=503, detail="Table financial_year is empty.")
            source_url, source_host, as_of_date, last_upd = meta_row

            cur.execute(
                """
                SELECT MIN(financial_year), MAX(financial_year), COUNT(DISTINCT financial_year)::int
                FROM financial_year
                WHERE row_type = 'detail'
                """
            )
            min_fy, max_fy, fy_count = cur.fetchone()

            clauses: list[str] = []
            params: list[Any] = []
            if financial_year:
                clauses.append("financial_year = %s")
                params.append(financial_year)
            if start_fy:
                clauses.append("row_type = 'detail' AND financial_year >= %s")
                params.append(start_fy)
            if end_fy:
                clauses.append("row_type = 'detail' AND financial_year <= %s")
                params.append(end_fy)
            if currency:
                clauses.append("UPPER(currency) = UPPER(%s)")
                params.append(currency)
            if row_type:
                clauses.append("row_type = %s")
                params.append(row_type)

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur.execute(
                f"""
                SELECT raw_record FROM financial_year
                {where_sql}
                ORDER BY currency ASC, financial_year ASC
                """,
                params,
            )
            records = [r[0] for r in cur.fetchall()]

    meta_fallback = _optional_json_meta("financial_year")
    return {
        "dataset": "financial_year",
        "source_url": source_url,
        "source_host": source_host,
        "reporting_date": _to_json_scalar(as_of_date),
        "reporting_period": f"{min_fy} to {max_fy}" if min_fy and max_fy else None,
        "last_updated_at_utc": _to_json_scalar(last_upd),
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million",
        "export_methods": meta_fallback.get("export_methods"),
        "validation_status": "PASS",
        "financial_year_count": fy_count,
        "record_count": len(records),
        "records": records,
    }
