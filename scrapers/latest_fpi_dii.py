#!/usr/bin/env python3
"""Scraper 1/4: Latest FPI & Latest DII -> data/latest_fpi_dii.json.

Extracts FPI and DII independently (never assumes identical reporting dates),
validates arithmetic and duplicates, preserves full daily history and revisions
inside the single JSON file using atomic writes.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup, Tag

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_JSON = PROJECT_ROOT / "data" / "latest_fpi_dii.json"
HOSTS = {
    "prod": "https://fpi.nsdl.co.in/web",
    "pilot": "https://pilot.fpi.nsdl.co.in",
}
USER_AGENT = "BharatnomyFinancialDataPipeline/1.0 (public NSDL report scraper)"
DATE_RE = re.compile(r"\b(\d{2}-[A-Za-z]{3}-\d{4})\b")
DII_DATE_RE = re.compile(r"DII\s+Report\s+on\s+(\d{2}-[A-Za-z]{3}-\d{4})", re.I)
DII_CONV_RE = re.compile(r"Conversion\s*\(\s*1\s*USD\s*TO\s*INR\s*\)\s*:?\s*(\d+(?:\.\d+)?)", re.I)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def norm_date(raw: str) -> str:
    return dt.datetime.strptime(raw.strip(), "%d-%b-%Y").date().isoformat()


def parse_num(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).replace("\xa0", " ").strip()
    if text.lower() in {"", "-", "--", "nil", "n/a", "na", "null", "none"}:
        return None
    neg = text.startswith("(") and text.endswith(")")
    text = re.sub(r"^(?:Rs\.?|INR|USD|\$|₹)\s*", "", text.strip("() "), flags=re.I)
    text = text.replace(",", "").replace(" ", "").rstrip("*")
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    return float(-abs(val) if neg else val)


def parse_fx(raw: str | None) -> float | None:
    if not raw:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", raw.replace(",", ""))
    return float(m.group(1)) if m else None


def record_hash(rec: dict[str, Any]) -> str:
    skip = {"extracted_at_utc", "first_seen_at_utc", "last_updated_at_utc", "revision", "record_hash", "source_url"}
    payload = {k: v for k, v in sorted(rec.items()) if k not in skip}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def expand_table(table: Tag) -> list[list[str]]:
    grid: list[list[str]] = []
    spans: dict[int, tuple[int, str]] = {}
    for tr in table.find_all("tr", recursive=True):
        if tr.find_parent("table") is not table:
            continue
        row: list[str] = []
        col = 0

        def fill() -> None:
            nonlocal col
            while col in spans:
                left, txt = spans[col]
                row.append(txt)
                if left <= 1:
                    del spans[col]
                else:
                    spans[col] = (left - 1, txt)
                col += 1

        cells = [c for c in tr.find_all(["th", "td"], recursive=False)]
        if not cells:
            cells = [c for c in tr.find_all(["th", "td"]) if c.find_parent("tr") is tr]
        for cell in cells:
            fill()
            txt = clean(cell.get_text(" ", strip=True))
            rs = max(1, int(cell.get("rowspan") or 1))
            cs = max(1, int(cell.get("colspan") or 1))
            for i in range(cs):
                row.append(txt)
                if rs > 1:
                    spans[col + i] = (rs - 1, txt)
            col += cs
        fill()
        if any(row):
            grid.append(row)
    width = max((len(r) for r in grid), default=0)
    for r in grid:
        if len(r) < width:
            r.extend([""] * (width - len(r)))
    return grid


def fetch_html(session: requests.Session, url: str) -> str:
    resp = session.get(url, timeout=(15, 60))
    resp.raise_for_status()
    if "request rejected" in resp.text.lower() and "support id" in resp.text.lower():
        raise RuntimeError(f"NSDL WAF rejected request to {url}")
    return resp.content.decode("utf-8-sig", errors="replace")


def parse_fpi(html: str, source_url: str, host_env: str, extracted_at: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    container = soup.find("div", id="rpt") or soup
    tables = [t for t in container.find_all("table") if t.find_parent("table") is None]
    inv_tbl = next((t for t in tables if "daily trends in fpi investments" in t.get_text(" ", strip=True).lower()), None)
    drv_tbl = next((t for t in tables if "daily trends in fpi derivative trades" in t.get_text(" ", strip=True).lower()), None)
    if inv_tbl is None:
        raise ValueError("Latest FPI Investments table not found")

    inv_grid = expand_table(inv_tbl)
    title_date = None
    for row in inv_grid[:5]:
        joined = " ".join(row)
        if "daily trends in fpi investments" in joined.lower():
            m = DATE_RE.search(joined)
            if m:
                title_date = norm_date(m.group(1))
                break
    if not title_date:
        raise ValueError("Could not extract Latest FPI reporting date")

    hdr_idx = next((i for i, r in enumerate(inv_grid) if r and r[0].lower() == "reporting date"), None)
    if hdr_idx is None:
        raise ValueError("Latest FPI missing 'Reporting Date' header row")
    headers = inv_grid[hdr_idx]

    records: list[dict[str, Any]] = []
    fx_rate: float | None = None
    current_cat = ""
    for row in inv_grid[hdr_idx + 1 :]:
        first = row[0].strip() if row else ""
        if not first or not DATE_RE.fullmatch(first):
            joined = " ".join(row).strip().lower()
            if joined.startswith("note") or "data presented for" in joined:
                break
            continue
        rdate = norm_date(first)
        cat_cell, route_cell = row[1].strip(), row[2].strip()
        conv_raw = row[7].strip() if len(row) > 7 else ""
        if conv_raw and fx_rate is None:
            fx_rate = parse_fx(conv_raw)

        if cat_cell.lower() in ("total", "grand total") or route_cell.lower() == "total":
            row_type, cat, route = "total", "TOTAL", "Total"
            nums = row[2:6] if parse_num(row[2]) is not None else row[3:7]
        elif route_cell.lower() in ("sub-total", "subtotal") or cat_cell.lower() in ("sub-total", "subtotal"):
            row_type, cat, route = "subtotal", current_cat or cat_cell, "Sub-total"
            nums = row[2:6] if parse_num(row[2]) is not None else row[3:7]
        else:
            row_type = "detail"
            cat = cat_cell or current_cat
            current_cat = cat
            route = route_cell
            nums = row[3:7]

        key = "|".join(p.casefold() for p in ("latest_fpi_investments", rdate, row_type, cat, route))
        records.append({
            "record_key": key,
            "source_table": "latest_fpi_investments",
            "row_type": row_type,
            "reporting_date": rdate,
            "instrument_category": cat,
            "investment_route": route,
            "derivative_product": None,
            "gross_purchases_inr_crore": parse_num(nums[0]),
            "gross_sales_inr_crore": parse_num(nums[1]),
            "net_investment_inr_crore": parse_num(nums[2]),
            "net_investment_usd_million": parse_num(nums[3]),
            "conversion_inr_per_usd": parse_fx(conv_raw) or fx_rate,
            "buy_contracts": None,
            "buy_amount_inr_crore": None,
            "sell_contracts": None,
            "sell_amount_inr_crore": None,
            "open_interest_contracts": None,
            "open_interest_amount_inr_crore": None,
            "source_url": source_url,
            "source_host": host_env,
            "extracted_at_utc": extracted_at,
            "source_values_json": json.dumps(dict(zip(headers, row)), ensure_ascii=False, separators=(",", ":")),
        })

    if drv_tbl is not None:
        drv_headers = [
            "Reporting Date", "Derivative Products",
            "Buy - No. of Contracts", "Buy - Amount in Crore",
            "Sell - No. of Contracts", "Sell - Amount in Crore",
            "Open Interest - No. of Contracts", "Open Interest - Amount in Crore",
        ]
        for row in expand_table(drv_tbl):
            if not row or not DATE_RE.fullmatch(row[0].strip()):
                continue
            rdate = norm_date(row[0])
            prod = row[1].strip()
            key = "|".join(p.casefold() for p in ("latest_fpi_derivatives", rdate, "detail", prod))
            records.append({
                "record_key": key,
                "source_table": "latest_fpi_derivatives",
                "row_type": "detail",
                "reporting_date": rdate,
                "instrument_category": None,
                "investment_route": None,
                "derivative_product": prod,
                "gross_purchases_inr_crore": None,
                "gross_sales_inr_crore": None,
                "net_investment_inr_crore": None,
                "net_investment_usd_million": None,
                "conversion_inr_per_usd": fx_rate,
                "buy_contracts": parse_num(row[2]),
                "buy_amount_inr_crore": parse_num(row[3]),
                "sell_contracts": parse_num(row[4]),
                "sell_amount_inr_crore": parse_num(row[5]),
                "open_interest_contracts": parse_num(row[6]),
                "open_interest_amount_inr_crore": parse_num(row[7]),
                "source_url": source_url,
                "source_host": host_env,
                "extracted_at_utc": extracted_at,
                "source_values_json": json.dumps(dict(zip(drv_headers, row[:8])), ensure_ascii=False, separators=(",", ":")),
            })

    errors = validate_records(records, net_tolerance=0.02, inv_filter=lambda r: r["source_table"] == "latest_fpi_investments")
    if errors:
        raise ValueError(f"Latest FPI validation failed: {errors}")

    return {
        "source_url": source_url,
        "source_host": host_env,
        "reporting_date": title_date,
        "extracted_at_utc": extracted_at,
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million",
        "conversion_inr_per_usd": fx_rate,
        "validation_status": "PASS",
        "record_count": len(records),
        "records": records,
    }


def parse_dii(html: str, source_url: str, host_env: str, extracted_at: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    page_text = clean(soup.get_text(" ", strip=True))
    dm = DII_DATE_RE.search(page_text)
    if not dm:
        raise ValueError("Could not find 'DII Report on DD-MMM-YYYY' header")
    report_date = norm_date(dm.group(1))
    cm = DII_CONV_RE.search(page_text)
    fx_rate = float(cm.group(1)) if cm else None

    container = soup.find("div", id="rpt") or soup
    candidates = [
        t for t in container.find_all("table")
        if any("type of dii" in tr.get_text(" ", strip=True).lower() for tr in t.find_all("tr") if tr.find_parent("table") is t)
    ]
    if not candidates:
        raise ValueError("Could not locate 'Type of DII' table")
    grid = expand_table(candidates[-1])
    hdr_idx = next((i for i, r in enumerate(grid) if r and "type of dii" in r[0].lower()), None)
    if hdr_idx is None:
        raise ValueError("DII table missing 'Type of DII' header")
    headers = grid[hdr_idx]

    records: list[dict[str, Any]] = []
    cur_dii = ""
    cur_inst = ""
    for row in grid[hdr_idx + 1 :]:
        joined = " ".join(row).strip()
        if not joined:
            continue
        if joined.lower().startswith("note"):
            break
        # NSDL declares rowspan=12 on 14/21-row blocks; restore shifted col 0
        if (
            cur_dii
            and len(row) >= 7
            and row[6].strip() == ""
            and row[0].strip().lower() not in ("grand-total", "grand total")
            and "total" not in row[0].strip().lower()
        ):
            row = [cur_dii, *row[:6]]
        if len(row) < 7:
            continue

        c0, c1, c2 = row[0].strip(), row[1].strip(), row[2].strip()
        c0_l, c2_l = c0.lower(), c2.lower()
        if "grand-total" in c0_l or "grand total" in c0_l or (c2_l == "total" and c0_l in ("", "grand-total", "grand total")):
            row_type, dii_type, inst, route = "total", "Grand-Total", "ALL", c2 or "Total"
        elif c2_l.endswith("-total") or c2_l.endswith(" total"):
            if c0 and "grand" not in c0_l:
                cur_dii = c0
            if c1:
                cur_inst = c1
            row_type = "subtotal"
            if c0_l == "total":
                dii_type, inst, route = "Total", cur_inst or c1, c2
            elif c2_l.startswith(cur_dii.lower()[:4]) and cur_dii:
                dii_type, inst, route = cur_dii, "ALL", c2
            else:
                dii_type, inst, route = cur_dii or c0, cur_inst or c1, c2
        else:
            row_type = "detail"
            if c0:
                cur_dii = c0
            if c1:
                cur_inst = c1
            dii_type, inst, route = cur_dii, cur_inst, c2

        if not any(parse_num(x) is not None for x in row[3:7]):
            continue
        key = "|".join(p.casefold() for p in ("latest_dii", report_date, row_type, dii_type, inst, route))
        records.append({
            "record_key": key,
            "row_type": row_type,
            "reporting_date": report_date,
            "dii_type": dii_type,
            "instrument_type": inst,
            "investment_route": route,
            "gross_purchases_inr_crore": parse_num(row[3]),
            "gross_sales_inr_crore": parse_num(row[4]),
            "net_investment_inr_crore": parse_num(row[5]),
            "net_investment_usd_million": parse_num(row[6]),
            "conversion_inr_per_usd": fx_rate,
            "source_url": source_url,
            "source_host": host_env,
            "extracted_at_utc": extracted_at,
            "source_values_json": json.dumps(dict(zip(headers[:7], row[:7])), ensure_ascii=False, separators=(",", ":")),
        })

    errors = validate_records(records, net_tolerance=0.05)
    if errors:
        raise ValueError(f"Latest DII validation failed: {errors}")

    return {
        "source_url": source_url,
        "source_host": host_env,
        "reporting_date": report_date,
        "extracted_at_utc": extracted_at,
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million",
        "conversion_inr_per_usd": fx_rate,
        "validation_status": "PASS",
        "record_count": len(records),
        "records": records,
    }


def validate_records(records: list[dict[str, Any]], *, net_tolerance: float, inv_filter: Any = None) -> list[str]:
    errors: list[str] = []
    if not records:
        return ["Zero records extracted"]
    seen: set[str] = set()
    for r in records:
        k = r["record_key"]
        if k in seen:
            errors.append(f"Duplicate key: {k}")
        seen.add(k)
        if inv_filter and not inv_filter(r):
            continue
        p, s, n = r.get("gross_purchases_inr_crore"), r.get("gross_sales_inr_crore"), r.get("net_investment_inr_crore")
        if p is not None and s is not None and n is not None and abs((p - s) - n) > net_tolerance:
            errors.append(f"Net mismatch for {k}: {p} - {s} != {n}")
    return errors


def merge_history(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    revisions: list[dict[str, Any]],
    now: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    index = {r["record_key"]: r for r in existing if r.get("record_key")}
    ins = rev = unch = 0
    for rec in incoming:
        k = rec["record_key"]
        h = record_hash(rec)
        if k not in index:
            index[k] = {**rec, "first_seen_at_utc": now, "last_updated_at_utc": now, "revision": 1, "record_hash": h}
            ins += 1
        else:
            cur = index[k]
            cur_h = cur.get("record_hash") or record_hash(cur)
            if cur_h == h:
                unch += 1
            else:
                revisions.append({
                    "record_key": k,
                    "superseded_revision": int(cur.get("revision") or 1),
                    "superseded_at_utc": now,
                    "previous_record": cur,
                })
                index[k] = {
                    **rec,
                    "first_seen_at_utc": cur.get("first_seen_at_utc", now),
                    "last_updated_at_utc": now,
                    "revision": int(cur.get("revision") or 1) + 1,
                    "record_hash": h,
                }
                rev += 1
    merged = sorted(index.values(), key=lambda r: (str(r.get("reporting_date") or ""), r["record_key"]))
    return merged, revisions, {"inserted": ins, "updated_revisions": rev, "unchanged": unch}


def optional_write_csv(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    cols = list(records[0].keys())
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(records)


def run(host_env: str = "prod", output_path: Path = OUTPUT_JSON, write_csv: bool = False) -> dict[str, Any]:
    if host_env not in HOSTS:
        raise ValueError(f"Unsupported host {host_env!r}. Use 'prod' or 'pilot'.")
    base = HOSTS[host_env]
    fpi_url = f"{base}/Reports/Latest.aspx"
    dii_url = f"{base}/Users/DIIGenerateReport.aspx?Rep=L"
    now = utc_now()

    existing = json.loads(output_path.read_text(encoding="utf-8")) if output_path.exists() else {}
    fpi_section: dict[str, Any] | None = None
    dii_section: dict[str, Any] | None = None
    errors: dict[str, str] = {}

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT})
        try:
            fpi_section = parse_fpi(fetch_html(session, fpi_url), fpi_url, host_env, now)
        except Exception as exc:
            errors["fpi"] = f"{type(exc).__name__}: {exc}"
        time.sleep(1.0)
        try:
            dii_section = parse_dii(fetch_html(session, dii_url), dii_url, host_env, now)
        except Exception as exc:
            errors["dii"] = f"{type(exc).__name__}: {exc}"

    if not fpi_section and not dii_section:
        raise RuntimeError(f"Both FPI and DII scrapers failed: {errors}")

    def build_section(name: str, fresh: dict[str, Any] | None) -> dict[str, Any]:
        prev = existing.get(name) or {}
        prev_hist = prev.get("history") or prev.get("records") or []
        prev_revs = prev.get("revisions") or []
        if fresh is None:
            return {**prev, "last_error": errors.get(name)}
        merged, revs, stats = merge_history(prev_hist, fresh["records"], list(prev_revs), now)
        dates = sorted({r["reporting_date"] for r in merged if r.get("reporting_date")})
        return {
            "source_url": fresh["source_url"],
            "source_host": fresh["source_host"],
            "reporting_date": fresh["reporting_date"],
            "extracted_at_utc": now,
            "currency": fresh["currency"],
            "unit": fresh["unit"],
            "conversion_inr_per_usd": fresh["conversion_inr_per_usd"],
            "validation_status": fresh["validation_status"],
            "latest_record_count": len(fresh["records"]),
            "total_history_records": len(merged),
            "date_coverage": {"min_date": dates[0] if dates else None, "max_date": dates[-1] if dates else None, "unique_dates": len(dates)},
            "last_update_stats": stats,
            "latest": fresh["records"],
            "history": merged,
            "revisions": revs,
        }

    doc = {
        "dataset": "latest_fpi_dii",
        "last_updated_at_utc": now,
        "note": "FPI and DII are extracted independently; reporting dates may differ.",
        "fpi": build_section("fpi", fpi_section),
        "dii": build_section("dii", dii_section),
    }
    if errors:
        doc["partial_errors"] = errors
    atomic_write_json(output_path, doc)
    if write_csv:
        optional_write_csv(output_path.with_name("latest_fpi.csv"), doc["fpi"]["latest"])
        optional_write_csv(output_path.with_name("latest_dii.csv"), doc["dii"]["latest"])

    print(
        f"[latest_fpi_dii] OK -> {output_path} | "
        f"FPI: date={doc['fpi'].get('reporting_date')} latest={doc['fpi'].get('latest_record_count')} hist={doc['fpi'].get('total_history_records')} | "
        f"DII: date={doc['dii'].get('reporting_date')} latest={doc['dii'].get('latest_record_count')} hist={doc['dii'].get('total_history_records')}"
        + (f" | partial_errors={errors}" if errors else "")
    )
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("prod", "pilot"), default="prod")
    parser.add_argument("--output", type=Path, default=OUTPUT_JSON)
    parser.add_argument("--csv", action="store_true", help="Also write optional CSV copies")
    args = parser.parse_args()
    try:
        run(host_env=args.host, output_path=args.output.resolve(), write_csv=args.csv)
        return 0
    except Exception as exc:
        print(f"[latest_fpi_dii] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
