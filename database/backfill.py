#!/usr/bin/env python3
"""Repeatable, idempotent backfill & upsert loader: data/*.json -> Neon PostgreSQL.

Maps the 4 source JSON files to the 4 primary PostgreSQL tables:
    1. data/latest_fpi_dii.json     -> latest_fpi_dii      (fpi.history + dii.history)
    2. data/current_month.json      -> current_month       (investments + derivatives)
    3. data/fortnightly_sector.json -> fortnightly_sector  (records)
    4. data/financial_year.json     -> financial_year      (records)
    + all revisions[] arrays        -> record_revisions    (supporting audit table)

Safety guarantees:
    * Original data/*.json files are opened read-only and never modified.
    * Uses DATABASE_URL from the environment (no hardcoded credentials).
    * Uses Decimal for NUMERIC columns and exact int for BIGINT columns; preserves NULLs.
    * Upserts compare record_hash and transactionally archive superseded rows into
      record_revisions before updating primary rows.
    * Supports --dry-run to validate all 2,153+ rows and types without a DB connection.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
SCHEMA_PATH = PROJECT_ROOT / "database" / "schema.sql"


# -----------------------------------------------------------------------------
# Type conversion helpers (NEVER turn None into 0)
# -----------------------------------------------------------------------------

def to_decimal(value: Any, *, field: str, record_key: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Boolean value passed for numeric field {field} in {record_key}")
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid NUMERIC value {value!r} for {field} in {record_key}") from exc


def to_bigint(value: Any, *, field: str, record_key: str) -> int | None:
    if value is None:
        return None
    dec = to_decimal(value, field=field, record_key=record_key)
    assert dec is not None
    if dec != dec.to_integral_value():
        raise ValueError(f"Non-integer value {value!r} for BIGINT field {field} in {record_key}")
    return int(dec)


def to_int(value: Any, *, field: str, record_key: str) -> int:
    if value is None:
        raise ValueError(f"NULL value passed for required INTEGER field {field} in {record_key}")
    return int(value)


def to_date(value: Any, *, field: str, record_key: str, required: bool = False) -> dt.date | None:
    if value is None:
        if required:
            raise ValueError(f"Missing required DATE field {field} in {record_key}")
        return None
    return dt.date.fromisoformat(str(value))


def to_timestamptz(value: Any, *, field: str, record_key: str) -> dt.datetime:
    if value is None:
        raise ValueError(f"Missing required TIMESTAMPTZ field {field} in {record_key}")
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def parse_json_value(value: Any, *, field: str, record_key: str) -> Any | None:
    """Parse JSON-encoded strings into native Python objects for JSONB columns."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {field} for {record_key}: {exc}") from exc
    raise ValueError(f"Unexpected type {type(value).__name__} for JSONB field {field} in {record_key}")


def jsonb_param(value: Any) -> Any:
    """Wrap Python object for psycopg JSONB binding when psycopg is imported."""
    if value is None:
        return None
    from psycopg.types.json import Jsonb
    return Jsonb(value)


# -----------------------------------------------------------------------------
# Row builders for each of the 4 primary tables
# -----------------------------------------------------------------------------

LATEST_FPI_DII_COLS = [
    "record_key", "data_type", "row_type", "reporting_date",
    "source_table", "instrument_category", "derivative_product",
    "dii_type", "instrument_type",
    "investment_route", "gross_purchases_inr_crore", "gross_sales_inr_crore",
    "net_investment_inr_crore", "net_investment_usd_million", "conversion_inr_per_usd",
    "buy_contracts", "buy_amount_inr_crore", "sell_contracts", "sell_amount_inr_crore",
    "open_interest_contracts", "open_interest_amount_inr_crore",
    "source_url", "source_host", "source_values_json",
    "extracted_at_utc", "first_seen_at_utc", "last_updated_at_utc",
    "revision", "record_hash", "raw_record",
]

CURRENT_MONTH_COLS = [
    "record_key", "data_type", "source_table", "reporting_date",
    "instrument_category", "investment_route",
    "gross_purchases_inr_crore", "gross_sales_inr_crore",
    "net_investment_inr_crore", "net_investment_usd_million", "conversion_inr_per_usd",
    "derivative_product", "buy_contracts", "buy_amount_inr_crore",
    "sell_contracts", "sell_amount_inr_crore",
    "open_interest_contracts", "open_interest_amount_inr_crore",
    "source_url", "source_host", "source_values_json",
    "extracted_at_utc", "first_seen_at_utc", "last_updated_at_utc",
    "revision", "record_hash", "raw_record",
]

FORTNIGHTLY_SECTOR_COLS = [
    "record_key", "reporting_period", "period_end_date",
    "metric_group", "metric_type", "metric_window", "auc_as_of_date",
    "currency", "unit", "exchange_rate_inr_per_usd",
    "sr_no", "sector", "row_type",
    "equity", "debt_general_limit", "debt_vrr", "debt_far", "hybrid",
    "mf_equity", "mf_debt", "mf_hybrid", "mf_solution_oriented", "mf_other",
    "aif", "total", "extra_columns_json",
    "source_url", "selection_url", "source_host",
    "extracted_at_utc", "first_seen_at_utc", "last_updated_at_utc",
    "revision", "record_hash", "raw_record",
]

FINANCIAL_YEAR_COLS = [
    "record_key", "row_type", "financial_year", "is_partial_fy", "as_of_date",
    "currency", "unit",
    "equity", "debt_general_limit", "debt_vrr", "debt_far", "debt_total", "hybrid",
    "mf_equity", "mf_debt", "mf_hybrid", "mf_solution_oriented", "mf_other",
    "aif", "total_for_fy", "cumulative_total",
    "source_url", "source_host", "source_values_json",
    "extracted_at_utc", "first_seen_at_utc", "last_updated_at_utc",
    "revision", "record_hash", "raw_record",
]


def load_json_datasets(data_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], dict[str, Any]]:
    """Read and validate all 4 JSON files into typed row dicts + audit revisions."""
    stats: dict[str, Any] = {}
    revisions: list[dict[str, Any]] = []

    def _collect_revisions(table_name: str, rev_list: list[dict[str, Any]]) -> None:
        for rv in rev_list:
            prev = rv.get("previous_record") or {}
            rk = rv.get("record_key") or prev.get("record_key")
            if not rk:
                raise ValueError(f"Revision entry missing record_key in {table_name}")
            revisions.append({
                "table_name": table_name,
                "record_key": rk,
                "superseded_revision": int(rv["superseded_revision"]),
                "superseded_at_utc": to_timestamptz(rv["superseded_at_utc"], field="superseded_at_utc", record_key=rk),
                "previous_record_hash": prev.get("record_hash"),
                "previous_record": prev,
                "source_dataset": rv.get("dataset") or table_name,
            })

    # 1. latest_fpi_dii.json -> canonical source is history[] (no double-import with latest[])
    lp_doc = json.loads((data_dir / "latest_fpi_dii.json").read_text(encoding="utf-8"))
    lp_rows: list[dict[str, Any]] = []
    lp_seen: set[str] = set()
    lp_warnings: list[str] = []
    for data_type in ("fpi", "dii"):
        sec = lp_doc[data_type]
        history = sec.get("history") or []
        latest = sec.get("latest") or []
        hist_keys = {r["record_key"] for r in history}
        latest_keys = {r["record_key"] for r in latest}
        missing_in_history = latest_keys - hist_keys
        if missing_in_history:
            lp_warnings.append(f"{data_type}.latest has {len(missing_in_history)} keys absent from history[]")
        for r in history:
            rk = r["record_key"]
            if rk in lp_seen:
                raise ValueError(f"Duplicate record_key in latest_fpi_dii: {rk}")
            lp_seen.add(rk)
            lp_rows.append({
                "record_key": rk,
                "data_type": data_type,
                "row_type": r["row_type"],
                "reporting_date": to_date(r["reporting_date"], field="reporting_date", record_key=rk, required=True),
                "source_table": r.get("source_table"),
                "instrument_category": r.get("instrument_category"),
                "derivative_product": r.get("derivative_product"),
                "dii_type": r.get("dii_type"),
                "instrument_type": r.get("instrument_type"),
                "investment_route": r.get("investment_route"),
                "gross_purchases_inr_crore": to_decimal(r.get("gross_purchases_inr_crore"), field="gross_purchases_inr_crore", record_key=rk),
                "gross_sales_inr_crore": to_decimal(r.get("gross_sales_inr_crore"), field="gross_sales_inr_crore", record_key=rk),
                "net_investment_inr_crore": to_decimal(r.get("net_investment_inr_crore"), field="net_investment_inr_crore", record_key=rk),
                "net_investment_usd_million": to_decimal(r.get("net_investment_usd_million"), field="net_investment_usd_million", record_key=rk),
                "conversion_inr_per_usd": to_decimal(r.get("conversion_inr_per_usd"), field="conversion_inr_per_usd", record_key=rk),
                "buy_contracts": to_bigint(r.get("buy_contracts"), field="buy_contracts", record_key=rk),
                "buy_amount_inr_crore": to_decimal(r.get("buy_amount_inr_crore"), field="buy_amount_inr_crore", record_key=rk),
                "sell_contracts": to_bigint(r.get("sell_contracts"), field="sell_contracts", record_key=rk),
                "sell_amount_inr_crore": to_decimal(r.get("sell_amount_inr_crore"), field="sell_amount_inr_crore", record_key=rk),
                "open_interest_contracts": to_bigint(r.get("open_interest_contracts"), field="open_interest_contracts", record_key=rk),
                "open_interest_amount_inr_crore": to_decimal(r.get("open_interest_amount_inr_crore"), field="open_interest_amount_inr_crore", record_key=rk),
                "source_url": r["source_url"],
                "source_host": r["source_host"],
                "source_values_json": parse_json_value(r.get("source_values_json"), field="source_values_json", record_key=rk),
                "extracted_at_utc": to_timestamptz(r["extracted_at_utc"], field="extracted_at_utc", record_key=rk),
                "first_seen_at_utc": to_timestamptz(r["first_seen_at_utc"], field="first_seen_at_utc", record_key=rk),
                "last_updated_at_utc": to_timestamptz(r["last_updated_at_utc"], field="last_updated_at_utc", record_key=rk),
                "revision": to_int(r["revision"], field="revision", record_key=rk),
                "record_hash": r["record_hash"],
                "raw_record": r,
            })
        _collect_revisions("latest_fpi_dii", sec.get("revisions") or [])
    stats["latest_fpi_dii"] = {
        "total": len(lp_rows),
        "fpi": sum(1 for r in lp_rows if r["data_type"] == "fpi"),
        "dii": sum(1 for r in lp_rows if r["data_type"] == "dii"),
        "revisions": len(lp_doc["fpi"].get("revisions") or []) + len(lp_doc["dii"].get("revisions") or []),
        "warnings": lp_warnings,
    }

    # 2. current_month.json
    cm_doc = json.loads((data_dir / "current_month.json").read_text(encoding="utf-8"))
    cm_rows: list[dict[str, Any]] = []
    cm_seen: set[str] = set()
    for sec_key, data_type in (("investments", "investment"), ("derivatives", "derivative")):
        sec = cm_doc[sec_key]
        for r in sec.get("records") or []:
            rk = r["record_key"]
            if rk in cm_seen:
                raise ValueError(f"Duplicate record_key in current_month: {rk}")
            cm_seen.add(rk)
            cm_rows.append({
                "record_key": rk,
                "data_type": data_type,
                "source_table": r["source_table"],
                "reporting_date": to_date(r["reporting_date"], field="reporting_date", record_key=rk, required=True),
                "instrument_category": r.get("instrument_category"),
                "investment_route": r.get("investment_route"),
                "gross_purchases_inr_crore": to_decimal(r.get("gross_purchases_inr_crore"), field="gross_purchases_inr_crore", record_key=rk),
                "gross_sales_inr_crore": to_decimal(r.get("gross_sales_inr_crore"), field="gross_sales_inr_crore", record_key=rk),
                "net_investment_inr_crore": to_decimal(r.get("net_investment_inr_crore"), field="net_investment_inr_crore", record_key=rk),
                "net_investment_usd_million": to_decimal(r.get("net_investment_usd_million"), field="net_investment_usd_million", record_key=rk),
                "conversion_inr_per_usd": to_decimal(r.get("conversion_inr_per_usd"), field="conversion_inr_per_usd", record_key=rk),
                "derivative_product": r.get("derivative_product"),
                "buy_contracts": to_bigint(r.get("buy_contracts"), field="buy_contracts", record_key=rk),
                "buy_amount_inr_crore": to_decimal(r.get("buy_amount_inr_crore"), field="buy_amount_inr_crore", record_key=rk),
                "sell_contracts": to_bigint(r.get("sell_contracts"), field="sell_contracts", record_key=rk),
                "sell_amount_inr_crore": to_decimal(r.get("sell_amount_inr_crore"), field="sell_amount_inr_crore", record_key=rk),
                "open_interest_contracts": to_bigint(r.get("open_interest_contracts"), field="open_interest_contracts", record_key=rk),
                "open_interest_amount_inr_crore": to_decimal(r.get("open_interest_amount_inr_crore"), field="open_interest_amount_inr_crore", record_key=rk),
                "source_url": r["source_url"],
                "source_host": r["source_host"],
                "source_values_json": parse_json_value(r.get("source_values_json"), field="source_values_json", record_key=rk),
                "extracted_at_utc": to_timestamptz(r["extracted_at_utc"], field="extracted_at_utc", record_key=rk),
                "first_seen_at_utc": to_timestamptz(r["first_seen_at_utc"], field="first_seen_at_utc", record_key=rk),
                "last_updated_at_utc": to_timestamptz(r["last_updated_at_utc"], field="last_updated_at_utc", record_key=rk),
                "revision": to_int(r["revision"], field="revision", record_key=rk),
                "record_hash": r["record_hash"],
                "raw_record": r,
            })
        _collect_revisions("current_month", sec.get("revisions") or [])
    stats["current_month"] = {
        "total": len(cm_rows),
        "investment": sum(1 for r in cm_rows if r["data_type"] == "investment"),
        "derivative": sum(1 for r in cm_rows if r["data_type"] == "derivative"),
        "revisions": len(cm_doc["investments"].get("revisions") or []) + len(cm_doc["derivatives"].get("revisions") or []),
    }

    # 3. fortnightly_sector.json
    fs_doc = json.loads((data_dir / "fortnightly_sector.json").read_text(encoding="utf-8"))
    fs_rows: list[dict[str, Any]] = []
    fs_seen: set[str] = set()
    for r in fs_doc.get("records") or []:
        rk = r["record_key"]
        if rk in fs_seen:
            raise ValueError(f"Duplicate record_key in fortnightly_sector: {rk}")
        fs_seen.add(rk)
        fs_rows.append({
            "record_key": rk,
            "reporting_period": r["reporting_period"],
            "period_end_date": to_date(r["period_end_date"], field="period_end_date", record_key=rk, required=True),
            "metric_group": r.get("metric_group"),
            "metric_type": r["metric_type"],
            "metric_window": r["metric_window"],
            "auc_as_of_date": to_date(r.get("auc_as_of_date"), field="auc_as_of_date", record_key=rk, required=False),
            "currency": r["currency"],
            "unit": r["unit"],
            "exchange_rate_inr_per_usd": to_decimal(r.get("exchange_rate_inr_per_usd"), field="exchange_rate_inr_per_usd", record_key=rk),
            "sr_no": r.get("sr_no"),
            "sector": r["sector"],
            "row_type": r["row_type"],
            "equity": to_decimal(r.get("equity"), field="equity", record_key=rk),
            "debt_general_limit": to_decimal(r.get("debt_general_limit"), field="debt_general_limit", record_key=rk),
            "debt_vrr": to_decimal(r.get("debt_vrr"), field="debt_vrr", record_key=rk),
            "debt_far": to_decimal(r.get("debt_far"), field="debt_far", record_key=rk),
            "hybrid": to_decimal(r.get("hybrid"), field="hybrid", record_key=rk),
            "mf_equity": to_decimal(r.get("mf_equity"), field="mf_equity", record_key=rk),
            "mf_debt": to_decimal(r.get("mf_debt"), field="mf_debt", record_key=rk),
            "mf_hybrid": to_decimal(r.get("mf_hybrid"), field="mf_hybrid", record_key=rk),
            "mf_solution_oriented": to_decimal(r.get("mf_solution_oriented"), field="mf_solution_oriented", record_key=rk),
            "mf_other": to_decimal(r.get("mf_other"), field="mf_other", record_key=rk),
            "aif": to_decimal(r.get("aif"), field="aif", record_key=rk),
            "total": to_decimal(r.get("total"), field="total", record_key=rk),
            "extra_columns_json": parse_json_value(r.get("extra_columns_json"), field="extra_columns_json", record_key=rk),
            "source_url": r["source_url"],
            "selection_url": r["selection_url"],
            "source_host": r["source_host"],
            "extracted_at_utc": to_timestamptz(r["extracted_at_utc"], field="extracted_at_utc", record_key=rk),
            "first_seen_at_utc": to_timestamptz(r["first_seen_at_utc"], field="first_seen_at_utc", record_key=rk),
            "last_updated_at_utc": to_timestamptz(r["last_updated_at_utc"], field="last_updated_at_utc", record_key=rk),
            "revision": to_int(r["revision"], field="revision", record_key=rk),
            "record_hash": r["record_hash"],
            "raw_record": r,
        })
    _collect_revisions("fortnightly_sector", fs_doc.get("revisions") or [])
    stats["fortnightly_sector"] = {
        "total": len(fs_rows),
        "periods": len({r["period_end_date"] for r in fs_rows}),
        "revisions": len(fs_doc.get("revisions") or []),
    }

    # 4. financial_year.json
    fy_doc = json.loads((data_dir / "financial_year.json").read_text(encoding="utf-8"))
    fy_rows: list[dict[str, Any]] = []
    fy_seen: set[str] = set()
    for r in fy_doc.get("records") or []:
        rk = r["record_key"]
        if rk in fy_seen:
            raise ValueError(f"Duplicate record_key in financial_year: {rk}")
        fy_seen.add(rk)
        fy_rows.append({
            "record_key": rk,
            "row_type": r["row_type"],
            "financial_year": r["financial_year"],
            "is_partial_fy": bool(r["is_partial_fy"]),
            "as_of_date": to_date(r.get("as_of_date"), field="as_of_date", record_key=rk, required=False),
            "currency": r["currency"],
            "unit": r["unit"],
            "equity": to_decimal(r.get("equity"), field="equity", record_key=rk),
            "debt_general_limit": to_decimal(r.get("debt_general_limit"), field="debt_general_limit", record_key=rk),
            "debt_vrr": to_decimal(r.get("debt_vrr"), field="debt_vrr", record_key=rk),
            "debt_far": to_decimal(r.get("debt_far"), field="debt_far", record_key=rk),
            "debt_total": to_decimal(r.get("debt_total"), field="debt_total", record_key=rk),
            "hybrid": to_decimal(r.get("hybrid"), field="hybrid", record_key=rk),
            "mf_equity": to_decimal(r.get("mf_equity"), field="mf_equity", record_key=rk),
            "mf_debt": to_decimal(r.get("mf_debt"), field="mf_debt", record_key=rk),
            "mf_hybrid": to_decimal(r.get("mf_hybrid"), field="mf_hybrid", record_key=rk),
            "mf_solution_oriented": to_decimal(r.get("mf_solution_oriented"), field="mf_solution_oriented", record_key=rk),
            "mf_other": to_decimal(r.get("mf_other"), field="mf_other", record_key=rk),
            "aif": to_decimal(r.get("aif"), field="aif", record_key=rk),
            "total_for_fy": to_decimal(r.get("total_for_fy"), field="total_for_fy", record_key=rk),
            "cumulative_total": to_decimal(r.get("cumulative_total"), field="cumulative_total", record_key=rk),
            "source_url": r["source_url"],
            "source_host": r["source_host"],
            "source_values_json": parse_json_value(r.get("source_values_json"), field="source_values_json", record_key=rk),
            "extracted_at_utc": to_timestamptz(r["extracted_at_utc"], field="extracted_at_utc", record_key=rk),
            "first_seen_at_utc": to_timestamptz(r["first_seen_at_utc"], field="first_seen_at_utc", record_key=rk),
            "last_updated_at_utc": to_timestamptz(r["last_updated_at_utc"], field="last_updated_at_utc", record_key=rk),
            "revision": to_int(r["revision"], field="revision", record_key=rk),
            "record_hash": r["record_hash"],
            "raw_record": r,
        })
    _collect_revisions("financial_year", fy_doc.get("revisions") or [])
    stats["financial_year"] = {
        "total": len(fy_rows),
        "revisions": len(fy_doc.get("revisions") or []),
    }

    datasets = {
        "latest_fpi_dii": lp_rows,
        "current_month": cm_rows,
        "fortnightly_sector": fs_rows,
        "financial_year": fy_rows,
    }
    return datasets, revisions, stats


# -----------------------------------------------------------------------------
# Transactional PostgreSQL upsert engine
# -----------------------------------------------------------------------------

TABLE_COLUMNS = {
    "latest_fpi_dii": LATEST_FPI_DII_COLS,
    "current_month": CURRENT_MONTH_COLS,
    "fortnightly_sector": FORTNIGHTLY_SECTOR_COLS,
    "financial_year": FINANCIAL_YEAR_COLS,
}

JSONB_COLS = {"source_values_json", "extra_columns_json", "raw_record"}


def upsert_table(cur: Any, table_name: str, rows: list[dict[str, Any]]) -> dict[str, int]:
    """Insert new rows, skip unchanged hashes, archive & update revised rows."""
    cols = TABLE_COLUMNS[table_name]
    col_list = ", ".join(cols)
    placeholders = ", ".join(f"%({c})s" for c in cols)
    update_cols = [c for c in cols if c not in ("record_key", "first_seen_at_utc")]
    update_set = ", ".join(f"{c} = %({c})s" for c in update_cols)

    # Fetch existing hashes & snapshots in one query for safe change detection
    cur.execute(f"SELECT record_key, record_hash, revision, raw_record FROM {table_name}")
    existing = {row[0]: (row[1], row[2], row[3]) for row in cur.fetchall()}

    inserted = updated = unchanged = archived = 0
    for row in rows:
        params = {
            c: (jsonb_param(row[c]) if c in JSONB_COLS else row[c])
            for c in cols
        }
        rk = row["record_key"]
        if rk not in existing:
            cur.execute(
                f"INSERT INTO {table_name} ({col_list}) VALUES ({placeholders})",
                params,
            )
            inserted += 1
        else:
            old_hash, old_rev, old_raw = existing[rk]
            if old_hash == row["record_hash"]:
                unchanged += 1
            else:
                # Preserve superseded record in record_revisions transactionally
                cur.execute(
                    """
                    INSERT INTO record_revisions (
                        table_name, record_key, superseded_revision,
                        superseded_at_utc, previous_record_hash, previous_record, source_dataset
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (table_name, record_key, superseded_revision) DO NOTHING
                    """,
                    (
                        table_name,
                        rk,
                        old_rev,
                        row["last_updated_at_utc"],
                        old_hash,
                        jsonb_param(old_raw),
                        table_name,
                    ),
                )
                archived += cur.rowcount
                cur.execute(
                    f"UPDATE {table_name} SET {update_set} WHERE record_key = %(record_key)s",
                    params,
                )
                updated += 1

    return {
        "inserted": inserted,
        "updated": updated,
        "unchanged": unchanged,
        "revisions_archived": archived,
    }


def load_revisions(cur: Any, revisions: list[dict[str, Any]]) -> int:
    """Idempotently seed historical revisions[] arrays into record_revisions."""
    inserted = 0
    for rv in revisions:
        cur.execute(
            """
            INSERT INTO record_revisions (
                table_name, record_key, superseded_revision,
                superseded_at_utc, previous_record_hash, previous_record, source_dataset
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (table_name, record_key, superseded_revision) DO NOTHING
            """,
            (
                rv["table_name"],
                rv["record_key"],
                rv["superseded_revision"],
                rv["superseded_at_utc"],
                rv["previous_record_hash"],
                jsonb_param(rv["previous_record"]),
                rv["source_dataset"],
            ),
        )
        inserted += cur.rowcount
    return inserted


def load_dotenv_if_present(env_path: Path) -> None:
    """Minimal .env reader for local runs without extra dependencies."""
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def run(
    *,
    data_dir: Path = DATA_DIR,
    schema_path: Path = SCHEMA_PATH,
    apply_schema: bool = True,
    dry_run: bool = False,
) -> int:
    datasets, revisions, input_stats = load_json_datasets(data_dir)
    total_primary = sum(len(v) for v in datasets.values())

    print("=== Input JSON Validation ===")
    for name, st in input_stats.items():
        print(f"  {name:20s}: {st}")
    print(f"  TOTAL PRIMARY ROWS  : {total_primary}")
    print(f"  TOTAL REVISIONS     : {len(revisions)}")

    if dry_run:
        print("\nDRY RUN PASSED: all records parsed cleanly to exact PostgreSQL types (no DB connection made).")
        return 0

    load_dotenv_if_present(PROJECT_ROOT / ".env")
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        print(
            "\nERROR: DATABASE_URL is not set. Provide your Neon PostgreSQL connection string "
            "via environment variable or local .env (or run with --dry-run).",
            file=sys.stderr,
        )
        return 2

    import psycopg

    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            if apply_schema:
                cur.execute(schema_path.read_text(encoding="utf-8"))
                print(f"\nApplied schema: {schema_path}")

            print("\n=== Upsert Results ===")
            for table_name in ("latest_fpi_dii", "current_month", "fortnightly_sector", "financial_year"):
                res = upsert_table(cur, table_name, datasets[table_name])
                print(f"  {table_name:20s}: {res}")

            rev_ins = load_revisions(cur, revisions)
            print(f"  {'record_revisions':20s}: {{'seeded_from_json': {rev_ins}}}")

            # Verify counts & hash parity inside the same transaction before commit
            print("\n=== Database Count & Hash Verification ===")
            mismatches: list[str] = []
            db_total = 0
            for table_name, rows in datasets.items():
                cur.execute(f"SELECT record_key, record_hash FROM {table_name}")
                db_map = {r[0]: r[1] for r in cur.fetchall()}
                db_count = len(db_map)
                expected = len(rows)
                db_total += db_count
                missing = sum(1 for r in rows if r["record_key"] not in db_map)
                hash_diff = sum(
                    1 for r in rows
                    if r["record_key"] in db_map and db_map[r["record_key"]] != r["record_hash"]
                )
                ok = db_count >= expected and missing == 0 and hash_diff == 0
                print(
                    f"  {table_name:20s}: db={db_count} incoming={expected} "
                    f"missing={missing} hash_diff={hash_diff} [{'OK' if ok else 'MISMATCH'}]"
                )
                if not ok:
                    mismatches.append(
                        f"{table_name}: db={db_count}, incoming={expected}, missing={missing}, hash_diff={hash_diff}"
                    )

            cur.execute("SELECT data_type, COUNT(*) FROM latest_fpi_dii GROUP BY data_type ORDER BY data_type")
            print(f"  latest_fpi_dii split: {dict(cur.fetchall())}")
            cur.execute("SELECT data_type, COUNT(*) FROM current_month GROUP BY data_type ORDER BY data_type")
            print(f"  current_month split : {dict(cur.fetchall())}")
            cur.execute("SELECT COUNT(*) FROM record_revisions")
            rev_db = cur.fetchone()[0]
            print(f"  record_revisions    : db={rev_db} json_seed={len(revisions)}")
            print(f"  TOTAL PRIMARY ROWS  : db={db_total} incoming={total_primary}")

            if mismatches:
                raise RuntimeError(f"Count verification failed (transaction rolled back): {mismatches}")

        conn.commit()
    print("\nSUCCESS: Transaction committed and all 4 table counts verified.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--schema", type=Path, default=SCHEMA_PATH)
    parser.add_argument("--no-schema", action="store_true", help="Skip executing database/schema.sql")
    parser.add_argument("--dry-run", action="store_true", help="Validate JSON -> DB row mapping without connecting")
    args = parser.parse_args()
    return run(
        data_dir=args.data_dir.resolve(),
        schema_path=args.schema.resolve(),
        apply_schema=not args.no_schema,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
