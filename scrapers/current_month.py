#!/usr/bin/env python3
"""Scraper 2/4: Current Month FPI & Derivatives -> data/current_month.json.

Preserves NSDL's working ASP.NET Excel attachment download & parsing logic
(previously in scraper/nsdl_current_month.py) while keeping investments and
derivatives in separate sections with cumulative history & revision tracking so
monthly resets NEVER delete earlier months' data.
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
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_JSON = PROJECT_ROOT / "data" / "current_month.json"
HOSTS = {
    "prod": "https://fpi.nsdl.co.in/web/Reports/Monthly.aspx",
    "pilot": "https://pilot.fpi.nsdl.co.in/Reports/Monthly.aspx",
}
USER_AGENT = "BharatnomyFinancialDataPipeline/1.0 (public NSDL report scraper)"
TIMEOUT = (15, 60)
DATE_RE = re.compile(r"^\d{2}-[A-Za-z]{3}-\d{4}$")
INVESTMENT_COLUMNS = [
    "Reporting Date", "Debt/Debt-VRR/Equity/Hybrid", "Investment Route",
    "Gross Purchases(Rs. Crore)", "Gross Sales (Rs. Crore)",
    "Net Investment (Rs. Crore)", "Net Investment US($) million", "Conversion (1 USD TO INR)*",
]
DERIVATIVE_COLUMNS = [
    "Reporting Date", "Derivative Products",
    "Buy - No. of Contracts", "Buy - Amount in Crore",
    "Sell - No. of Contracts", "Sell - Amount in Crore",
    "Open Interest at the end of the date - No. of Contracts",
    "Open Interest at the end of the date - Amount in Crore",
]


@dataclass
class Cell:
    tag: str
    rowspan: int
    colspan: int
    value: str


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.form_fields: dict[str, str] = {}
        self.in_report = False
        self.report_depth = 0
        self.report_html_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "input" and attributes.get("name"):
            self.form_fields[attributes["name"]] = attributes.get("value") or ""
        if tag == "div" and attributes.get("id") == "rpt":
            self.in_report = True
            self.report_depth = 1
        elif self.in_report and tag == "div":
            self.report_depth += 1
        if self.in_report:
            self.report_html_parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if self.in_report:
            self.report_html_parts.append(f"</{tag}>")
        if self.in_report and tag == "div":
            self.report_depth -= 1
            if self.report_depth <= 0:
                self.in_report = False

    def handle_data(self, data: str) -> None:
        if self.in_report:
            self.report_html_parts.append(data)


class WorkbookParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[Cell]]] = []
        self.table_texts: list[str] = []
        self.table_depth = 0
        self.table: list[list[Cell]] | None = None
        self.table_text: list[str] | None = None
        self.row: list[Cell] | None = None
        self.cell_text: list[str] | None = None
        self.cell_tag = ""
        self.rowspan = 1
        self.colspan = 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "table":
            if self.table_depth == 0:
                self.table = []
                self.table_text = []
            self.table_depth += 1
        elif self.table_depth and tag == "tr":
            self.row = []
        elif self.table_depth and tag in ("td", "th"):
            self.cell_text = []
            self.cell_tag = tag
            self.rowspan = int(attributes.get("rowspan") or "1")
            self.colspan = int(attributes.get("colspan") or "1")
        elif self.table_depth and tag == "br" and self.cell_text is not None:
            self.cell_text.append(" ")

    def handle_data(self, data: str) -> None:
        if self.cell_text is not None:
            self.cell_text.append(data)
        if self.table_depth and self.table_text is not None:
            self.table_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self.table_depth and self.cell_text is not None:
            if self.row is not None:
                self.row.append(Cell(self.cell_tag, self.rowspan, self.colspan, " ".join("".join(self.cell_text).split())))
            self.cell_text = None
        elif tag == "tr" and self.table_depth and self.row is not None:
            if self.table is not None:
                self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table_depth:
            self.table_depth -= 1
            if self.table_depth == 0 and self.table is not None:
                self.tables.append(self.table)
                self.table_texts.append(" ".join("".join(self.table_text or []).split()))
                self.table = None
                self.table_text = None


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def decode_html(payload: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return payload.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("NSDL response could not be decoded as UTF-8 or Windows-1252")


def expand_rowspans(rows: list[list[Cell]]) -> list[list[str]]:
    carry: dict[int, tuple[int, str]] = {}
    expanded: list[list[str]] = []
    for row in rows:
        values: list[str] = []
        col = 0
        for cell in row:
            while col in carry:
                left, val = carry[col]
                values.append(val)
                if left <= 1:
                    del carry[col]
                else:
                    carry[col] = (left - 1, val)
                col += 1
            values.extend([cell.value] + [""] * (cell.colspan - 1))
            if cell.rowspan > 1:
                carry[col] = (cell.rowspan - 1, cell.value)
            col += cell.colspan
        while col in carry:
            left, val = carry[col]
            values.append(val)
            if left <= 1:
                del carry[col]
            else:
                carry[col] = (left - 1, val)
            col += 1
        expanded.append(values)
    return expanded


def parse_decimal(raw: str, *, field: str, context: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    neg = text.startswith("(") and text.endswith(")")
    text = re.sub(r"^Rs\.\s*", "", text.strip("() ").replace(",", ""), flags=re.I)
    try:
        val = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Unparseable {field} value {raw!r} in {context}") from exc
    return float(-val if neg else val)


def parse_date(raw: str) -> str:
    return dt.datetime.strptime(raw.strip(), "%d-%b-%Y").date().isoformat()


def table_title(rows: list[list[Cell]], table_text: str) -> str:
    for row in rows[:6]:
        for cell in row:
            if "Daily Trends in FPI" in cell.value:
                return cell.value
    m = re.search(r"Daily Trends in FPI [^<]*?on\s+\d{2}-[A-Za-z]{3}-\d{4}", table_text)
    return m.group(0) if m else ""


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


def fetch_excel(url: str, retries: int = 3) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with requests.Session() as session:
                session.headers.update({"User-Agent": USER_AGENT})
                resp = session.get(url, timeout=TIMEOUT)
                resp.raise_for_status()
                parser = PageParser()
                parser.feed(resp.text)
                if not parser.report_html_parts:
                    raise ValueError(f"No Current Month report container found at {url}")
                form = dict(parser.form_fields)
                form["HdnValexceldata"] = "".join(parser.report_html_parts).strip().replace(">", "&gt;").replace("<", "&lt;")
                form["__EVENTTARGET"] = "btnExcel"
                form["__EVENTARGUMENT"] = ""
                time.sleep(1.0)
                xls = session.post(
                    url,
                    data=form,
                    headers={"Referer": url, "Content-Type": "application/x-www-form-urlencoded"},
                    timeout=TIMEOUT,
                )
                xls.raise_for_status()
                ct = xls.headers.get("Content-Type", "").lower()
                cd = xls.headers.get("Content-Disposition", "").lower()
                if "xls" not in ct or "attachment" not in cd:
                    raise ValueError(f"Expected XLS attachment from {url}, got {ct!r} / {cd!r}")
                return xls.content
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    assert last_exc is not None
    raise last_exc


def parse_workbook(payload: bytes, source_url: str, host_env: str, extracted_at: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    doc = WorkbookParser()
    doc.feed(decode_html(payload))
    titles = [table_title(t, txt) for t, txt in zip(doc.tables, doc.table_texts)]
    inv_idx = next((i for i, t in enumerate(titles) if "Investments on" in t), None)
    drv_idx = next((i for i, t in enumerate(titles) if "Derivative Trades on" in t), None)
    if inv_idx is None or drv_idx is None:
        raise ValueError(f"Could not identify both Current Month tables; titles={titles!r}")

    investments: list[dict[str, Any]] = []
    inv_grid = expand_rowspans(doc.tables[inv_idx])
    hdr_idx = next((i for i, r in enumerate(inv_grid) if r and r[0].strip() == "Reporting Date"), None)
    if hdr_idx is None or inv_grid[hdr_idx] != INVESTMENT_COLUMNS:
        raise ValueError("Unexpected Current Month investment headers")
    for row_num, row in enumerate(inv_grid[hdr_idx + 1 :], start=hdr_idx + 2):
        if not row or not DATE_RE.fullmatch(row[0].strip()):
            continue
        rdate = parse_date(row[0])
        cat, route = row[1].strip(), row[2].strip()
        key = "|".join(p.casefold() for p in ("current_month_investments", rdate, cat, route))
        ctx = f"investment row {row_num}"
        investments.append({
            "record_key": key,
            "source_table": "current_month_investments",
            "reporting_date": rdate,
            "instrument_category": cat,
            "investment_route": route,
            "gross_purchases_inr_crore": parse_decimal(row[3], field="gross_purchases_inr_crore", context=ctx),
            "gross_sales_inr_crore": parse_decimal(row[4], field="gross_sales_inr_crore", context=ctx),
            "net_investment_inr_crore": parse_decimal(row[5], field="net_investment_inr_crore", context=ctx),
            "net_investment_usd_million": parse_decimal(row[6], field="net_investment_usd_million", context=ctx),
            "conversion_inr_per_usd": parse_decimal(row[7], field="conversion_inr_per_usd", context=ctx),
            "source_url": source_url,
            "source_host": host_env,
            "extracted_at_utc": extracted_at,
            "source_values_json": json.dumps(dict(zip(INVESTMENT_COLUMNS, row)), ensure_ascii=False, separators=(",", ":")),
        })

    derivatives: list[dict[str, Any]] = []
    drv_grid = expand_rowspans(doc.tables[drv_idx])
    for row_num, row in enumerate(drv_grid, start=1):
        if not row or not DATE_RE.fullmatch(row[0].strip()):
            continue
        rdate = parse_date(row[0])
        prod = row[1].strip()
        key = "|".join(p.casefold() for p in ("current_month_derivatives", rdate, prod))
        ctx = f"derivative row {row_num}"
        derivatives.append({
            "record_key": key,
            "source_table": "current_month_derivatives",
            "reporting_date": rdate,
            "derivative_product": prod,
            "buy_contracts": parse_decimal(row[2], field="buy_contracts", context=ctx),
            "buy_amount_inr_crore": parse_decimal(row[3], field="buy_amount_inr_crore", context=ctx),
            "sell_contracts": parse_decimal(row[4], field="sell_contracts", context=ctx),
            "sell_amount_inr_crore": parse_decimal(row[5], field="sell_amount_inr_crore", context=ctx),
            "open_interest_contracts": parse_decimal(row[6], field="open_interest_contracts", context=ctx),
            "open_interest_amount_inr_crore": parse_decimal(row[7], field="open_interest_amount_inr_crore", context=ctx),
            "source_url": source_url,
            "source_host": host_env,
            "extracted_at_utc": extracted_at,
            "source_values_json": json.dumps(dict(zip(DERIVATIVE_COLUMNS, row)), ensure_ascii=False, separators=(",", ":")),
        })

    # Validation: unique keys + net investment arithmetic
    errors: list[str] = []
    for label, group in (("investments", investments), ("derivatives", derivatives)):
        if not group:
            errors.append(f"Zero {label} records extracted")
        seen: set[str] = set()
        for r in group:
            if r["record_key"] in seen:
                errors.append(f"Duplicate {label} key: {r['record_key']}")
            seen.add(r["record_key"])
            if label == "investments":
                p, s, n = r["gross_purchases_inr_crore"], r["gross_sales_inr_crore"], r["net_investment_inr_crore"]
                if p is not None and s is not None and n is not None and abs(p - s - n) > 0.011:
                    errors.append(f"Net mismatch {r['record_key']}: {p} - {s} != {n}")
    if errors:
        raise ValueError(f"Current Month validation failed: {errors}")
    return investments, derivatives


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
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(records[0].keys()), extrasaction="ignore")
        w.writeheader()
        w.writerows(records)


def run(host_env: str = "prod", output_path: Path = OUTPUT_JSON, write_csv: bool = False) -> dict[str, Any]:
    if host_env not in HOSTS:
        raise ValueError(f"Unsupported host {host_env!r}. Use 'prod' or 'pilot'.")
    url = HOSTS[host_env]
    now = utc_now()
    existing = json.loads(output_path.read_text(encoding="utf-8")) if output_path.exists() else {}

    payload = fetch_excel(url)
    investments, derivatives = parse_workbook(payload, url, host_env, now)

    prev_inv = existing.get("investments") or {}
    prev_drv = existing.get("derivatives") or {}
    merged_inv, inv_revs, inv_stats = merge_history(prev_inv.get("records") or [], investments, list(prev_inv.get("revisions") or []), now)
    merged_drv, drv_revs, drv_stats = merge_history(prev_drv.get("records") or [], derivatives, list(prev_drv.get("revisions") or []), now)

    inv_dates = sorted({r["reporting_date"] for r in merged_inv if r.get("reporting_date")})
    drv_dates = sorted({r["reporting_date"] for r in merged_drv if r.get("reporting_date")})

    doc = {
        "dataset": "current_month",
        "source_url": url,
        "source_host": host_env,
        "reporting_date": max(inv_dates[-1] if inv_dates else "", drv_dates[-1] if drv_dates else "") or None,
        "extracted_at_utc": now,
        "last_updated_at_utc": now,
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million / Contracts",
        "validation_status": "PASS",
        "investments": {
            "record_count": len(merged_inv),
            "date_coverage": {"min_date": inv_dates[0] if inv_dates else None, "max_date": inv_dates[-1] if inv_dates else None, "unique_dates": len(inv_dates)},
            "last_update_stats": inv_stats,
            "categories": sorted({r["instrument_category"] for r in merged_inv if r.get("instrument_category")}),
            "routes": sorted({r["investment_route"] for r in merged_inv if r.get("investment_route")}),
            "records": merged_inv,
            "revisions": inv_revs,
        },
        "derivatives": {
            "record_count": len(merged_drv),
            "date_coverage": {"min_date": drv_dates[0] if drv_dates else None, "max_date": drv_dates[-1] if drv_dates else None, "unique_dates": len(drv_dates)},
            "last_update_stats": drv_stats,
            "products": sorted({r["derivative_product"] for r in merged_drv if r.get("derivative_product")}),
            "records": merged_drv,
            "revisions": drv_revs,
        },
    }
    atomic_write_json(output_path, doc)
    if write_csv:
        optional_write_csv(output_path.with_name("current_month_investments.csv"), merged_inv)
        optional_write_csv(output_path.with_name("current_month_derivatives.csv"), merged_drv)

    print(
        f"[current_month] OK -> {output_path} | date={doc['reporting_date']} | "
        f"inv={len(merged_inv)} ({inv_stats}) | drv={len(merged_drv)} ({drv_stats})"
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
        print(f"[current_month] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
