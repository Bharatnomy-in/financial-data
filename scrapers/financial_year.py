#!/usr/bin/env python3
"""Scraper 4/4: Financial Year FPI (INR & USD) -> data/financial_year.json.

Fetches INR and switches currency dropdown via ASP.NET postback for USD,
downloads official Excel exports when accepted, handles modern 14-column and
legacy 6-column schemas, and tracks revisions inside the single JSON file.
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
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup, Tag

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_JSON = PROJECT_ROOT / "data" / "financial_year.json"
HOSTS = {
    "prod": "https://fpi.nsdl.co.in/web",
    "pilot": "https://pilot.fpi.nsdl.co.in",
}
USER_AGENT = "BharatnomyFinancialDataPipeline/1.0 (public NSDL report scraper)"
FY_RE = re.compile(r"^(\d{4}-\d{2})")
UP_TO_RE = re.compile(r"up\s+to\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})", re.I)


class RawRptExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.in_rpt = False
        self.depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.in_rpt and tag == "div" and dict(attrs).get("id") == "rpt":
            self.in_rpt, self.depth = True, 1
            return
        if self.in_rpt:
            if tag == "div":
                self.depth += 1
            self.parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if not self.in_rpt:
            return
        if tag == "div":
            self.depth -= 1
            if self.depth <= 0:
                self.in_rpt = False
                return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self.in_rpt:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if self.in_rpt:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self.in_rpt:
            self.parts.append(f"&#{name};")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def parse_num(raw: Any) -> float | None:
    if raw is None:
        return None
    text = str(raw).replace("\xa0", " ").strip()
    if text.lower() in {"", "-", "--", "nil", "n/a", "na", "null", "none"}:
        return None
    neg = text.startswith("(") and text.endswith(")")
    text = text.strip("() ").replace(",", "").rstrip("*")
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    return float(-abs(val) if neg else val)


def norm_date(raw: str) -> str | None:
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return dt.datetime.strptime(clean(raw), fmt).date().isoformat()
        except ValueError:
            continue
    return None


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


def get_form_inputs(html: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "lxml")
    form = soup.find("form")
    if not isinstance(form, Tag):
        return {}
    return {
        inp["name"]: inp.get("value") or ""
        for inp in form.find_all("input")
        if inp.get("name") and (inp.get("type") or "text").lower() not in ("submit", "button", "image", "reset")
    }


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


def try_excel_export(session: requests.Session, url: str, page_html: str, currency: str) -> tuple[str, str]:
    try:
        inputs = get_form_inputs(page_html)
        if "__VIEWSTATE" not in inputs or "__EVENTVALIDATION" not in inputs:
            return "html_direct", page_html
        ext = RawRptExtractor()
        ext.feed(page_html)
        inner = "".join(ext.parts).strip().replace("Currency:", "")
        inner = re.sub(r'<select[^>]*id="ddlCurr"[^>]*>.*?</select>', "", inner, flags=re.I | re.S)
        inputs["hdnCurr"] = currency.upper()
        inputs["HdnValexceldata"] = inner.replace(">", "&gt;").replace("<", "&lt;")
        inputs["Button1"] = "Export To Excel"
        time.sleep(0.8)
        resp = session.post(url, data=inputs, headers={"Referer": url}, timeout=(15, 60))
        resp.raise_for_status()
        if "xls" in resp.headers.get("Content-Type", "").lower() and "attachment" in resp.headers.get("Content-Disposition", "").lower():
            return "excel_attachment", resp.content.decode("utf-8-sig", errors="replace")
    except Exception:
        pass
    return "html_direct", page_html


def parse_fy(html: str, currency: str, source_url: str, host_env: str, extracted_at: str) -> tuple[list[dict[str, Any]], str | None]:
    soup = BeautifulSoup(html, "lxml")
    container = soup.find("div", id="rpt") or soup
    tables = [t for t in container.find_all("table") if t.find_parent("table") is None]
    tbl = next((t for t in tables if "financial year" in t.get_text(" ", strip=True).lower()), tables[0])
    grid = expand_table(tbl)

    as_of = None
    for row in reversed(grid[-5:]):
        m = UP_TO_RE.search(" ".join(row))
        if m:
            as_of = norm_date(m.group(1))
            break

    start = next((i for i, r in enumerate(grid) if r and FY_RE.match(r[0].strip())), None)
    if start is None:
        raise ValueError(f"No YYYY-YY rows found in {currency} table")
    modern = len(grid[start - 1]) >= 12
    unit = "crore" if currency == "INR" else "million"

    records: list[dict[str, Any]] = []
    for row in grid[start:]:
        first = row[0].strip() if row else ""
        if not first or first.startswith("**") or "up to" in first.lower():
            continue
        if first.lower() == "total":
            row_type, fy_label, partial = "total", "TOTAL", False
        else:
            m = FY_RE.match(first)
            if not m:
                continue
            row_type, fy_label, partial = "detail", m.group(1), "*" in first

        if modern:
            eq, dg, dv, df, hyb = (parse_num(row[i]) for i in range(1, 6))
            mf_eq, mf_d, mf_h, mf_s, mf_o, aif = (parse_num(row[i]) for i in range(6, 12))
            tot_fy, cum_tot = parse_num(row[12]), parse_num(row[13])
            cols = ["Financial Year", "Equity", "Debt-General Limit", "Debt-VRR", "Debt-FAR", "Hybrid",
                    "MF-Equity", "MF-Debt", "MF-Hybrid", "MF-Solution Oriented", "MF-Other", "AIF", "Total for FY", "Cumulative Total"]
            src_vals = dict(zip(cols, row[:14]))
        else:
            eq, dg, dv, df, hyb = parse_num(row[1]), parse_num(row[2]), parse_num(row[3]), None, parse_num(row[4])
            mf_eq = mf_d = mf_h = mf_s = mf_o = aif = cum_tot = None
            tot_fy = parse_num(row[5])
            cols = ["Financial Year", "Equity", "Debt", "Debt-VRR", "Hybrid", "Total"]
            src_vals = dict(zip(cols, row[:6]))

        debt_total = sum(v for v in (dg, dv, df) if v is not None)
        key = "|".join(p.casefold() for p in ("financial_year", fy_label, currency, row_type))
        records.append({
            "record_key": key,
            "row_type": row_type,
            "financial_year": fy_label,
            "is_partial_fy": partial,
            "as_of_date": as_of,
            "currency": currency,
            "unit": unit,
            "equity": eq,
            "debt_general_limit": dg,
            "debt_vrr": dv,
            "debt_far": df,
            "debt_total": debt_total,
            "hybrid": hyb,
            "mf_equity": mf_eq,
            "mf_debt": mf_d,
            "mf_hybrid": mf_h,
            "mf_solution_oriented": mf_s,
            "mf_other": mf_o,
            "aif": aif,
            "total_for_fy": tot_fy,
            "cumulative_total": cum_tot,
            "source_url": source_url,
            "source_host": host_env,
            "extracted_at_utc": extracted_at,
            "source_values_json": json.dumps(src_vals, ensure_ascii=False, separators=(",", ":")),
        })
    return records, as_of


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
    merged = sorted(index.values(), key=lambda r: (str(r.get("currency") or ""), str(r.get("financial_year") or "")))
    return merged, revisions, {"inserted": ins, "updated_revisions": rev, "unchanged": unch}


def optional_write_csv(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(records[0].keys()), extrasaction="ignore")
        w.writeheader()
        w.writerows(records)


NUMERIC_VALUE_FIELDS = (
    "equity", "debt_general_limit", "debt_vrr", "debt_far", "debt_total", "hybrid",
    "mf_equity", "mf_debt", "mf_hybrid", "mf_solution_oriented", "mf_other",
    "aif", "total_for_fy", "cumulative_total",
)
# Fields actually published in both legacy 6-col and modern 14-col schemas
CORE_NUMERIC_FIELDS = ("equity", "debt_general_limit", "debt_vrr", "hybrid", "total_for_fy")


def _all_core_null(rec: dict[str, Any]) -> bool:
    return all(rec.get(f) is None for f in CORE_NUMERIC_FIELDS)


def _has_modern_fields(records: list[dict[str, Any]]) -> bool:
    return any(
        r.get("debt_far") is not None or r.get("cumulative_total") is not None or r.get("mf_equity") is not None
        for r in records
    )


def deduplicate_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve upstream NSDL duplicate rows explicitly without silently dropping conflicts.

    Rules:
      * Exact duplicate rows (identical source values) -> keep 1 copy & log explicitly.
      * Blank placeholder row (all core values NULL/'-') vs populated row -> keep populated row & log.
      * Conflicting populated rows sharing the same record_key -> raise ValueError loudly.
    """
    kept: dict[str, dict[str, Any]] = {}
    dup_events: list[dict[str, Any]] = []

    for rec in records:
        k = rec["record_key"]
        if k not in kept:
            kept[k] = rec
            continue

        prev = kept[k]
        prev_vals = tuple(prev.get(f) for f in NUMERIC_VALUE_FIELDS)
        curr_vals = tuple(rec.get(f) for f in NUMERIC_VALUE_FIELDS)

        if prev_vals == curr_vals:
            msg = f"exact_duplicate"
            dup_events.append({"record_key": k, "reason": msg, "source_values": rec.get("source_values_json")})
            print(f"[financial_year] WARNING: Upstream NSDL exact duplicate row for {k}; keeping single copy.", file=sys.stderr)
            continue

        prev_blank = _all_core_null(prev)
        curr_blank = _all_core_null(rec)
        if prev_blank and not curr_blank:
            dup_events.append({"record_key": k, "reason": "replaced_blank_placeholder", "dropped": prev.get("source_values_json"), "kept": rec.get("source_values_json")})
            print(f"[financial_year] WARNING: Upstream NSDL blank placeholder duplicate for {k}; keeping populated row.", file=sys.stderr)
            kept[k] = rec
            continue
        if curr_blank and not prev_blank:
            dup_events.append({"record_key": k, "reason": "dropped_blank_placeholder", "dropped": rec.get("source_values_json"), "kept": prev.get("source_values_json")})
            print(f"[financial_year] WARNING: Upstream NSDL blank placeholder duplicate for {k}; keeping populated row.", file=sys.stderr)
            continue

        raise ValueError(
            f"Conflicting duplicate FY rows for {k}: "
            f"existing={prev.get('source_values_json')} vs incoming={rec.get('source_values_json')}"
        )

    return list(kept.values()), dup_events


def run(host_env: str = "prod", output_path: Path = OUTPUT_JSON, write_csv: bool = False) -> dict[str, Any]:
    if host_env not in HOSTS:
        raise ValueError(f"Unsupported host {host_env!r}. Use 'prod' or 'pilot'.")
    url = f"{HOSTS[host_env]}/Reports/Yearwise.aspx?RptType=5"
    now = utc_now()
    existing = json.loads(output_path.read_text(encoding="utf-8")) if output_path.exists() else {}
    existing_records = existing.get("records") or []

    raw_records: list[dict[str, Any]] = []
    methods: dict[str, str] = {}
    as_of_date: str | None = None

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT})
        inr_resp = session.get(url, timeout=(15, 60))
        inr_resp.raise_for_status()
        inr_html = inr_resp.content.decode("utf-8-sig", errors="replace")

        pages: dict[str, str] = {"INR": inr_html}
        usd_form = get_form_inputs(inr_html)
        usd_form["hdnCurr"] = "USD"
        usd_form["__EVENTTARGET"] = ""
        usd_form["__EVENTARGUMENT"] = ""
        time.sleep(0.8)
        usd_resp = session.post(url, data=usd_form, headers={"Referer": url}, timeout=(15, 60))
        usd_resp.raise_for_status()
        usd_html = usd_resp.content.decode("utf-8-sig", errors="replace")
        if usd_html and "financial year" in usd_html.lower():
            pages["USD"] = usd_html

        for curr, page_html in pages.items():
            method, parse_html = try_excel_export(session, url, page_html, curr)
            methods[curr] = method
            recs, as_of = parse_fy(parse_html, curr, url, host_env, now)
            raw_records.extend(recs)
            as_of_date = as_of_date or as_of

    if not raw_records:
        raise ValueError("Financial Year scraper extracted zero records")

    records, dup_events = deduplicate_records(raw_records)

    # Guard against NSDL serving a regressed legacy 6-col view (which also inflates
    # INR Total by double-counting 1992-98) over richer 14-col historical records.
    existing_is_modern = _has_modern_fields(existing_records)
    incoming_is_modern = _has_modern_fields(records)
    if existing_records and existing_is_modern and not incoming_is_modern:
        existing_fys = {r["financial_year"] for r in existing_records if r.get("row_type") == "detail"}
        incoming_fys = {r["financial_year"] for r in records if r.get("row_type") == "detail"}
        new_fys = sorted(incoming_fys - existing_fys)
        if not new_fys:
            print(
                f"[financial_year] WARNING: NSDL returned regressed legacy 6-col table "
                f"(raw={len(raw_records)}, deduped={len(records)}, dups_resolved={len(dup_events)}) "
                f"while {output_path.name} holds modern 14-col data ({len(existing_records)} records, "
                f"{len(existing.get('revisions') or [])} revisions). Preserving existing file unchanged.",
                file=sys.stderr,
            )
            return existing
        raise RuntimeError(
            f"NSDL returned regressed legacy 6-col table containing new FY(s) {new_fys}; "
            f"refusing to overwrite modern 14-col history automatically."
        )

    merged, revs, stats = merge_history(existing_records, records, list(existing.get("revisions") or []), now)
    fys = sorted({r["financial_year"] for r in merged if r["row_type"] == "detail"})

    doc = {
        "dataset": "financial_year",
        "source_url": url,
        "source_host": host_env,
        "reporting_date": as_of_date,
        "reporting_period": f"{fys[0]} to {fys[-1]}" if fys else None,
        "extracted_at_utc": now,
        "last_updated_at_utc": now,
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million",
        "export_methods": methods,
        "validation_status": "PASS",
        "record_count": len(merged),
        "financial_year_count": len(fys),
        "last_update_stats": stats,
        "upstream_duplicates_resolved": dup_events,
        "records": merged,
        "revisions": revs,
    }
    atomic_write_json(output_path, doc)
    if write_csv:
        optional_write_csv(output_path.with_suffix(".csv"), merged)

    print(
        f"[financial_year] OK -> {output_path} | as_of={as_of_date} | "
        f"range={doc['reporting_period']} | methods={methods} | "
        f"records={len(merged)} ({stats}) | dups_resolved={len(dup_events)}"
    )
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("prod", "pilot"), default="prod")
    parser.add_argument("--output", type=Path, default=OUTPUT_JSON)
    parser.add_argument("--csv", action="store_true", help="Also write optional CSV copy")
    args = parser.parse_args()
    try:
        run(host_env=args.host, output_path=args.output.resolve(), write_csv=args.csv)
        return 0
    except Exception as exc:
        print(f"[financial_year] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
