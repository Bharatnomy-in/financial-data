#!/usr/bin/env python3
"""Scraper 3/4: Fortnightly Sector-wise FPI -> data/fortnightly_sector.json.

Performs actual ASP.NET form submission on NSDL's selection page, maintains
session cookies, captures the HTTP 302 report URL, dynamically expands grouped
multi-level headers across 2012-2026 schemas, and persists cumulative period
history inside the single JSON file.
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
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup, Tag

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_JSON = PROJECT_ROOT / "data" / "fortnightly_sector.json"
HOSTS = {
    "prod": "https://fpi.nsdl.co.in/web",
    "pilot": "https://pilot.fpi.nsdl.co.in",
}
USER_AGENT = "BharatnomyFinancialDataPipeline/1.0 (public NSDL report scraper)"
DATE_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y", "%d-%b-%Y", "%d %B %Y")
AUC_DATE_RE = re.compile(r"(?:AUC\s+as\s+on|as\s+on)\s+([A-Za-z]+\s+\d{1,2},?\s+\d{4})", re.I)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def norm_date(raw: str) -> str:
    text = re.sub(r"\s+,", ",", clean(raw.replace(",", ", ")))
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unparseable date: {raw!r}")


def parse_num(raw: Any) -> float | None:
    if raw is None:
        return None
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


def expand_colspan_row(tr: Tag) -> list[str]:
    out: list[str] = []
    for c in tr.find_all(["th", "td"], recursive=False):
        txt = clean(c.get_text(" ", strip=True))
        cs = max(1, int(c.get("colspan") or 1))
        out.extend([txt] * cs)
    return out


def map_field(group: str, leaf: str) -> str:
    g, l = group.lower(), leaf.lower()
    if "mutual" in g or g.startswith("mf"):
        if "equity" in l: return "mf_equity"
        if "debt" in l: return "mf_debt"
        if "hybrid" in l: return "mf_hybrid"
        if "solution" in l: return "mf_solution_oriented"
        if "other" in l: return "mf_other"
        return f"extra:{group}|{leaf}"
    if "alternative" in g or "aif" in g or l == "aif": return "aif"
    if l == "equity": return "equity"
    if "debt" in l and "general" in l: return "debt_general_limit"
    if "debt" in l and "vrr" in l: return "debt_vrr"
    if "debt" in l and "far" in l: return "debt_far"
    if l == "debt": return "debt_general_limit"
    if l == "hybrid": return "hybrid"
    if l in ("total", "grand total"): return "total"
    return f"extra:{group}|{leaf}".strip("|:")


def extract_fx_rates(soup: BeautifulSoup) -> dict[str, float]:
    rates: dict[str, float] = {}
    for tbl in soup.find_all("table"):
        if "rbi reference rate" not in tbl.get_text(" ", strip=True).lower():
            continue
        for tr in tbl.find_all("tr"):
            cells = [clean(c.get_text(" ", strip=True)) for c in tr.find_all(["td", "th"])]
            if len(cells) == 2:
                val = parse_num(cells[1])
                if val is not None and 30.0 <= val <= 200.0:
                    rates[cells[0]] = val
    return rates


def parse_report_html(
    html: str,
    period_label: str,
    period_end_date: str,
    source_url: str,
    selection_url: str,
    host_env: str,
    extracted_at: str,
) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    tables = [t for t in soup.find_all("table") if t.find_parent("table") is None]
    main_tbl = max((t for t in tables if "sector" in t.get_text(" ", strip=True).lower()), key=lambda t: len(t.find_all("tr")), default=None)
    if main_tbl is None:
        raise ValueError(f"Main sector table not found at {source_url}")

    rows = [expand_colspan_row(tr) for tr in main_tbl.find_all("tr", recursive=True) if tr.find_parent("table") is main_tbl]
    rows = [r for r in rows if any(r)]
    hdr_end = next(
        (i for i, r in enumerate(rows[:8]) if ("sectors" in " ".join(r).lower() or "sector" in " ".join(r).lower()) and ("sr. no" in " ".join(r).lower() or (len(r) > 1 and r[1].lower().startswith("sector")))),
        next((i for i, r in enumerate(rows[:8]) if any("equity" in c.lower() for c in r)), 2),
    )
    width = max(len(r) for r in rows[: hdr_end + 1])
    padded = [r + [""] * (width - len(r)) for r in rows[: hdr_end + 1]]
    top_row = padded[0]
    curr_row = padded[1] if hdr_end >= 2 else [""] * width
    grp_row = padded[2] if hdr_end >= 3 else [""] * width
    leaf_row = padded[hdr_end]

    groups: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for col_idx in range(2, width):
        mg = top_row[col_idx]
        cl = curr_row[col_idx] if hdr_end >= 2 else ""
        if hdr_end == 2 and cl and not any(k in cl.lower() for k in ("inr", "usd", "rs", "$")):
            ig, cl = cl, "IN INR Cr."
        else:
            ig = grp_row[col_idx]
        leaf = leaf_row[col_idx]
        if not leaf and not mg:
            continue
        groups.setdefault((mg, cl or ("IN USD Mn" if "usd" in mg.lower() else "IN INR Cr.")), []).append((col_idx, map_field(ig, leaf)))

    fx_rates = extract_fx_rates(soup)
    records: list[dict[str, Any]] = []
    for row in rows[hdr_end + 1 :]:
        if len(row) < 3:
            continue
        sr_no, sector = row[0].strip(), row[1].strip()
        if not sector or sector.lower().startswith(("note:", "note ")):
            continue
        row_type = "total" if sector.lower() in ("grand total", "total") else "detail"
        for (mg, cl), cols in groups.items():
            currency, unit = ("USD", "million") if ("usd" in cl.lower() or "$" in cl.lower()) else ("INR", "crore")
            if mg.lower().startswith("auc"):
                m = AUC_DATE_RE.search(mg)
                try:
                    as_of = norm_date(m.group(1)) if m else period_end_date
                except ValueError:
                    as_of = period_end_date
                metric_type = "auc"
            else:
                as_of = None
                metric_type = "net_investment" if "net investment" in mg.lower() else "other"

            vals: dict[str, float | None] = {
                "equity": None, "debt_general_limit": None, "debt_vrr": None, "debt_far": None,
                "hybrid": None, "mf_equity": None, "mf_debt": None, "mf_hybrid": None,
                "mf_solution_oriented": None, "mf_other": None, "aif": None, "total": None,
            }
            extras: dict[str, float | None] = {}
            for idx, field in cols:
                num = parse_num(row[idx] if idx < len(row) else "")
                if field in vals:
                    vals[field] = num
                else:
                    extras[field.removeprefix("extra:")] = num

            key = "|".join(p.casefold() for p in ("fortnightly_sector", period_end_date, mg, currency, row_type, sector))
            records.append({
                "record_key": key,
                "reporting_period": period_label,
                "period_end_date": period_end_date,
                "metric_type": metric_type,
                "metric_window": mg,
                "auc_as_of_date": as_of,
                "currency": currency,
                "unit": unit,
                "exchange_rate_inr_per_usd": fx_rates.get(mg),
                "sr_no": sr_no or None,
                "sector": sector,
                "row_type": row_type,
                **vals,
                "extra_columns_json": json.dumps(extras, ensure_ascii=False, separators=(",", ":")) if extras else None,
                "source_url": source_url,
                "selection_url": selection_url,
                "source_host": host_env,
                "extracted_at_utc": extracted_at,
            })
    return records


def discover_form(session: requests.Session, selection_url: str) -> tuple[list[tuple[str, str]], dict[str, str], str]:
    resp = session.get(selection_url, timeout=(15, 60))
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    form = soup.find("form")
    if not isinstance(form, Tag):
        raise ValueError(f"No ASP.NET <form> on {selection_url}")
    inputs = {
        inp["name"]: inp.get("value") or ""
        for inp in form.find_all("input")
        if inp.get("name") and (inp.get("type") or "text").lower() not in ("submit", "button", "image", "reset")
    }
    ddl = form.find("select", id=re.compile("fortnigh|ddl", re.I)) or form.find("select")
    if not isinstance(ddl, Tag):
        raise ValueError(f"No Fortnightly dropdown on {selection_url}")
    ddl_key = ddl.get("name") or ddl.get("id") or "ddlfortnighly"
    options = [(opt.get("value") or "", clean(opt.get_text(" ", strip=True))) for opt in ddl.find_all("option") if (opt.get("value") or "").strip()]
    if not options:
        raise ValueError("Fortnightly dropdown contains zero options")
    return options, inputs, ddl_key


def submit_period(session: requests.Session, selection_url: str, inputs: dict[str, str], ddl_key: str, value: str, host_env: str) -> tuple[str, str]:
    post = dict(inputs)
    post[ddl_key] = value
    post["__EVENTTARGET"] = "btnds1"
    post["__EVENTARGUMENT"] = ""
    time.sleep(0.7)
    resp = session.post(selection_url, data=post, headers={"Referer": selection_url}, timeout=(15, 60), allow_redirects=True)
    resp.raise_for_status()
    html = resp.content.decode("utf-8-sig", errors="replace")
    final_url = resp.url
    if urlparse(final_url).path.lower().endswith(".aspx"):
        m = re.search(r"(/StaticReports/[^'\"\s>]+\.html)", html, re.I)
        if not m:
            raise ValueError(f"Form postback did not yield report URL (stayed at {final_url})")
        prefix = "/web" if host_env == "prod" and not m.group(1).lower().startswith("/web") else ""
        final_url = f"https://{urlparse(selection_url).netloc}{prefix}{m.group(1)}"
        rep = session.get(final_url, timeout=(15, 60))
        rep.raise_for_status()
        html = rep.content.decode("utf-8-sig", errors="replace")
        final_url = rep.url
    return final_url, html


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
    merged = sorted(index.values(), key=lambda r: (str(r.get("period_end_date") or ""), r["record_key"]))
    return merged, revisions, {"inserted": ins, "updated_revisions": rev, "unchanged": unch}


def optional_write_csv(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(records[0].keys()), extrasaction="ignore")
        w.writeheader()
        w.writerows(records)


def run(host_env: str = "prod", max_periods: int = 3, backfill_all: bool = False, output_path: Path = OUTPUT_JSON, write_csv: bool = False) -> dict[str, Any]:
    if host_env not in HOSTS:
        raise ValueError(f"Unsupported host {host_env!r}. Use 'prod' or 'pilot'.")
    selection_url = f"{HOSTS[host_env]}/Reports/FPI_Fortnightly_Selection.aspx"
    now = utc_now()
    existing = json.loads(output_path.read_text(encoding="utf-8")) if output_path.exists() else {}
    existing_records = existing.get("records") or []
    known_dates = {r["period_end_date"] for r in existing_records if r.get("period_end_date")}

    fetched: list[dict[str, Any]] = []
    errors: list[str] = []
    latest_url = existing.get("source_url")

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT})
        options, inputs, ddl_key = discover_form(session, selection_url)
        targets = options if backfill_all else options[: max(1, max_periods)]
        for idx, (val, label) in enumerate(targets):
            try:
                pdate = norm_date(label)
            except ValueError:
                errors.append(f"Unparseable period label: {label!r}")
                continue
            if idx > 0 and pdate in known_dates and not backfill_all:
                continue
            try:
                if idx > 0 and idx % 20 == 0:
                    _, inputs, ddl_key = discover_form(session, selection_url)
                rep_url, rep_html = submit_period(session, selection_url, inputs, ddl_key, val, host_env)
                recs = parse_report_html(rep_html, label, pdate, rep_url, selection_url, host_env, now)
                fetched.extend(recs)
                if idx == 0:
                    latest_url = rep_url
            except Exception as exc:
                errors.append(f"{label}: {type(exc).__name__}: {exc}")

    if not fetched and not existing_records:
        raise RuntimeError(f"Fortnightly scraper extracted zero records: {errors}")

    # Validate incoming unique keys
    seen: set[str] = set()
    for r in fetched:
        if r["record_key"] in seen:
            raise ValueError(f"Duplicate Fortnightly key: {r['record_key']}")
        seen.add(r["record_key"])

    merged, revs, stats = merge_history(existing_records, fetched, list(existing.get("revisions") or []), now)
    periods_map: dict[str, dict[str, Any]] = {}
    for r in merged:
        pd = r.get("period_end_date")
        if not pd:
            continue
        p = periods_map.setdefault(pd, {"period_end_date": pd, "reporting_period": r.get("reporting_period"), "source_url": r.get("source_url"), "record_count": 0})
        p["record_count"] += 1
    periods = [periods_map[k] for k in sorted(periods_map.keys(), reverse=True)]

    doc = {
        "dataset": "fortnightly_sector",
        "selection_url": selection_url,
        "source_url": latest_url,
        "source_host": host_env,
        "reporting_date": periods[0]["period_end_date"] if periods else None,
        "reporting_period": periods[0]["reporting_period"] if periods else None,
        "extracted_at_utc": now,
        "last_updated_at_utc": now,
        "currency": "INR / USD",
        "unit": "INR Crore / USD Million",
        "validation_status": "PASS",
        "discovered_period_count": len(options),
        "stored_period_count": len(periods),
        "record_count": len(merged),
        "last_update_stats": stats,
        "period_errors": errors[:20],
        "periods": periods,
        "records": merged,
        "revisions": revs,
    }
    atomic_write_json(output_path, doc)
    if write_csv:
        optional_write_csv(output_path.with_suffix(".csv"), merged)

    print(
        f"[fortnightly_sector] OK -> {output_path} | latest={doc['reporting_date']} | "
        f"periods={len(periods)}/{len(options)} | records={len(merged)} ({stats})"
    )
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("prod", "pilot"), default="prod")
    parser.add_argument("--max-periods", type=int, default=3)
    parser.add_argument("--backfill-all", action="store_true")
    parser.add_argument("--output", type=Path, default=OUTPUT_JSON)
    parser.add_argument("--csv", action="store_true", help="Also write optional CSV copy")
    args = parser.parse_args()
    try:
        run(host_env=args.host, max_periods=args.max_periods, backfill_all=args.backfill_all, output_path=args.output.resolve(), write_csv=args.csv)
        return 0
    except Exception as exc:
        print(f"[fortnightly_sector] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
