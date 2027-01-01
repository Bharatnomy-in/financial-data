#!/usr/bin/env python3
"""Bharatnomy Financial Data API — ONE FastAPI app serving four NSDL JSON files.

Primary endpoints:
    GET /api/latest
    GET /api/current-month
    GET /api/fortnightly-sector
    GET /api/financial-year
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent / "data")))

FILES = {
    "latest": "latest_fpi_dii.json",
    "current_month": "current_month.json",
    "fortnightly_sector": "fortnightly_sector.json",
    "financial_year": "financial_year.json",
}

app = FastAPI(
    title="Bharatnomy Financial Data API",
    version="1.0.0",
    description=(
        "Serves Bharatnomy's four NSDL institutional datasets from persistent "
        "JSON files (no live scraping during API requests)."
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


def _read_json(key: str) -> dict[str, Any]:
    path = DATA_DIR / FILES[key]
    if not path.exists():
        raise HTTPException(status_code=503, detail=f"Dataset file not found: {path.name}. Run the scraper first.")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail=f"Corrupt JSON in {path.name}: {exc}") from exc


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


@app.get("/", summary="API overview")
def root() -> dict[str, Any]:
    return {
        "service": "Bharatnomy Financial Data API",
        "docs": "/docs",
        "datasets": {k: (DATA_DIR / v).exists() for k, v in FILES.items()},
        "endpoints": [
            "/api/latest",
            "/api/current-month",
            "/api/fortnightly-sector",
            "/api/financial-year",
        ],
    }


@app.get("/api/latest", summary="Latest FPI and DII (separate sections)")
def get_latest(
    include_history: bool = Query(False, description="Include full daily history arrays alongside latest snapshot"),
    reporting_date: str | None = Query(None, description="Filter history by exact reporting date (YYYY-MM-DD)"),
    start_date: str | None = Query(None, description="Filter history from start date (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="Filter history up to end date (YYYY-MM-DD)"),
) -> dict[str, Any]:
    doc = _read_json("latest")
    date_filtered = any((reporting_date, start_date, end_date))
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


@app.get("/api/current-month", summary="Current Month FPI investments & derivatives (separate sections)")
def get_current_month(
    reporting_date: str | None = Query(None, description="Exact reporting date (YYYY-MM-DD)"),
    start_date: str | None = Query(None, description="Inclusive start date (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    category: str | None = Query(None, description="Investment category filter (e.g. Equity, Debt-FAR)"),
    product: str | None = Query(None, description="Derivative product filter (e.g. Index Futures)"),
) -> dict[str, Any]:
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


@app.get("/api/financial-year", summary="Financial Year FPI net investments (INR & USD)")
def get_financial_year(
    financial_year: str | None = Query(None, description="Exact FY e.g. 2025-26 or 2026-27"),
    start_fy: str | None = Query(None, description="Inclusive start FY e.g. 2015-16"),
    end_fy: str | None = Query(None, description="Inclusive end FY e.g. 2026-27"),
    currency: str | None = Query(None, description="INR or USD"),
    row_type: str | None = Query(None, description="detail or total"),
) -> dict[str, Any]:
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
