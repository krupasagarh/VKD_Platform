"""Aggregate a Railtel finpfinance CSV export by description and date.

The dealer downloads the statement from
https://ka.railwire.co.in/anpcntl/finpfinance and uploads it here.
Rows are matched on Description, summed from Amount, and limited to the
selected date range.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date
from pathlib import Path

from .config import settings
from .money import fmt_rupees, now_iso, parse_date, to_paise

_DATE_HEADERS = ("date", "txn date", "transaction date", "value date", "trans date")
_DESC_HEADERS = ("description", "particulars", "narration", "remarks", "details")
_AMOUNT_HEADERS = ("amount", "amt", "credit", "cr amount")

_ANP = re.compile(r"anp\s*share|partner\s*share|offline\s*share", re.I)
_ONLINE_TOPUP = re.compile(r"online\s*(top[\s\-]*up|transfer)", re.I)
_TERM_TRANSFER = re.compile(r"transfer to subscriber-termplan", re.I)
_SUBSCRIBER_TRANSFER = re.compile(r"transfer to subscriber\b", re.I)


def statement_path(month: str) -> Path:
    return settings.db_path.parent / "railtel_finance" / f"{month[:7]}.csv"


def latest_csv_path() -> Path:
    return statement_path(date.today().strftime("%Y-%m"))


def _meta_path(month: str | None = None) -> Path:
    target = statement_path(month) if month else latest_csv_path()
    return target.with_suffix(".meta.json")


def save_portal_rows(rows: list[dict]) -> Path:
    """Store rows read from the finance page in the same CSV shape as an export."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=["Date", "Description", "Amount"])
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                "Date": row.get("date") or "",
                "Description": row.get("description") or "",
                "Amount": row.get("amount") or "",
            }
        )
    return save_upload(buffer.getvalue().encode("utf-8"), None)


def save_portal_rows_for(rows: list[dict], month: str) -> Path:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=["Date", "Description", "Amount"])
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                "Date": row.get("date") or "",
                "Description": row.get("description") or "",
                "Amount": row.get("amount") or "",
            }
        )
    return save_upload(buffer.getvalue().encode("utf-8"), month)


def fetch_portal_statement(month: str) -> dict:
    """Log in, open that finance month, and search Online Transfer plus Offline Share."""
    from .upstream.providers import _load

    year_s, month_s = month[:7].split("-")
    result = _load("portal", "check_railtel_finance_statement")(
        year=int(year_s), month=int(month_s)
    )
    if not result.get("success"):
        return {"ok": False, "error": result.get("error") or "Could not read the finance page.", "count": 0}
    raw = result.get("csv") or b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    rows, error = parse_rows(raw.decode("utf-8-sig", errors="replace"))
    if error:
        return {"ok": False, "error": error, "count": 0}
    save_upload(raw, month)
    mark_saved(True, 1, month)
    return {"ok": True, "error": "", "count": len(rows)}


def save_upload(raw: bytes, month: str | None = None) -> Path:
    path = statement_path(month) if month else latest_csv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def _header_index(headers: list[str], names: tuple[str, ...]) -> int | None:
    folded = [re.sub(r"\s+", " ", (h or "").strip().lower()) for h in headers]
    for name in names:
        if name in folded:
            return folded.index(name)
    for name in names:
        for i, header in enumerate(folded):
            if name in header:
                return i
    return None


def _kind(description: str) -> str:
    if _TERM_TRANSFER.search(description):
        return "termplan"
    if _SUBSCRIBER_TRANSFER.search(description):
        return "transfer"
    if _ANP.search(description):
        return "anp_share"
    if _ONLINE_TOPUP.search(description):
        return "online_topup"
    return "other"


def parse_rows(text: str) -> tuple[list[dict], str]:
    sample = text.lstrip("\ufeff")
    lines = sample.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    sample = "\n".join(lines)
    if not sample.strip():
        return [], "The CSV file is empty."
    try:
        dialect = csv.Sniffer().sniff(sample[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(sample), dialect)
    try:
        headers = next(reader)
    except StopIteration:
        return [], "The CSV file is empty."
    date_i = _header_index(headers, _DATE_HEADERS)
    desc_i = _header_index(headers, _DESC_HEADERS)
    amt_i = _header_index(headers, _AMOUNT_HEADERS)
    if desc_i is None or amt_i is None:
        return [], "The CSV needs a Description column and an Amount column."
    rows: list[dict] = []
    for cells in reader:
        if not cells or not any(c.strip() for c in cells):
            continue
        description = cells[desc_i].strip() if desc_i < len(cells) else ""
        amount_raw = cells[amt_i].strip() if amt_i < len(cells) else ""
        if not description and not amount_raw:
            continue
        when = None
        if date_i is not None and date_i < len(cells):
            when = parse_date(cells[date_i].strip())
        rows.append(
            {
                "on": when,
                "description": description,
                "amount_paise": to_paise(amount_raw),
                "kind": _kind(description),
            }
        )
    if not rows:
        return [], "No data rows were found in the CSV."
    return rows, ""


def aggregate(rows: list[dict], day_from: date, day_to: date) -> dict:
    buckets = {
        "online_topup": {"label": "Online top up", "count": 0, "amount_paise": 0},
        "anp_share": {"label": "ANP share", "count": 0, "amount_paise": 0},
        "transfer": {"label": "Transfer to subscriber", "count": 0, "amount_paise": 0},
        "termplan": {"label": "Transfer to subscriber-termplan", "count": 0, "amount_paise": 0},
        "other": {"label": "Other descriptions", "count": 0, "amount_paise": 0},
    }
    by_desc: dict[str, dict] = {}
    skipped_no_date = 0
    for row in rows:
        when = row.get("on")
        if when is None:
            skipped_no_date += 1
            continue
        if when < day_from or when > day_to:
            continue
        kind = row["kind"]
        buckets[kind]["count"] += 1
        amount = int(row["amount_paise"])
        if kind in {"transfer", "termplan"}:
            amount = abs(amount)
        buckets[kind]["amount_paise"] += amount
        key = row["description"] or "(blank)"
        slot = by_desc.setdefault(
            key, {"description": key, "kind": kind, "count": 0, "amount_paise": 0}
        )
        slot["count"] += 1
        slot["amount_paise"] += int(row["amount_paise"])
    lines = sorted(by_desc.values(), key=lambda item: (-item["amount_paise"], item["description"]))
    net = buckets["online_topup"]["amount_paise"] - buckets["anp_share"]["amount_paise"]
    return {
        "online_topup": buckets["online_topup"],
        "anp_share": buckets["anp_share"],
        "transfer": buckets["transfer"],
        "termplan": buckets["termplan"],
        "net_paise": net,
        "other": buckets["other"],
        "lines": lines,
        "matched": sum(b["count"] for b in buckets.values()),
        "skipped_no_date": skipped_no_date,
        "row_count": len(rows),
    }


def wallet_snapshot(conn) -> dict:
    """Live Railtel wallet from the last provider_status refresh, not month-end close."""
    row = conn.execute(
        "SELECT wallet_balance, checked_at, error FROM provider_status WHERE provider = 'railtel'"
    ).fetchone()
    raw = ((row["wallet_balance"] if row else "") or "").strip()
    checked_at = ((row["checked_at"] if row else "") or "").strip()
    error = ((row["error"] if row else "") or "").strip()
    return {
        "raw": raw,
        "amount_paise": to_paise(raw) if raw else 0,
        "checked_at": checked_at,
        "error": error,
        "ready": bool(raw),
    }


# This-app receipts: use the payment's box when set, otherwise the customer's
# Hathway/Railtel box. OTT/IPTV boxes are ignored so a Railtel+OTT customer
# still counts as Railtel. Dual Hathway+Railtel with no box stays unassigned.
_PAY_ISP = (
    "COALESCE("
    "(SELECT x.provider FROM connections x WHERE x.id = p.connection_id "
    " AND x.provider IN ('hathway', 'railtel')), "
    "CASE WHEN (SELECT COUNT(DISTINCT x.provider) FROM connections x "
    "           WHERE x.customer_id = p.customer_id "
    "           AND x.provider IN ('hathway', 'railtel')) = 1 "
    "     THEN (SELECT MIN(x.provider) FROM connections x "
    "           WHERE x.customer_id = p.customer_id "
    "           AND x.provider IN ('hathway', 'railtel')) "
    "     ELSE '' END)"
)


def collection_snapshot(conn, day_from: str, day_to: str) -> dict:
    """This-app receipts in the same dates, split by Hathway / Railtel."""
    row = conn.execute(
        f"SELECT COUNT(*) AS n, COALESCE(SUM(amount_paise), 0) AS total, "
        f"COALESCE(SUM(CASE WHEN isp = 'railtel' THEN 1 ELSE 0 END), 0) AS railtel_n, "
        f"COALESCE(SUM(CASE WHEN isp = 'railtel' THEN amount_paise ELSE 0 END), 0) AS railtel, "
        f"COALESCE(SUM(CASE WHEN isp = 'hathway' THEN 1 ELSE 0 END), 0) AS hathway_n, "
        f"COALESCE(SUM(CASE WHEN isp = 'hathway' THEN amount_paise ELSE 0 END), 0) AS hathway "
        f"FROM (SELECT p.amount_paise, {_PAY_ISP} AS isp FROM payments p "
        f"WHERE lower(COALESCE(p.mode, '')) != 'adjustment' "
        f"AND substr(p.paid_at, 1, 10) >= ? AND substr(p.paid_at, 1, 10) <= ?)",
        (day_from[:10], day_to[:10]),
    ).fetchone()
    total = int(row["total"] or 0)
    railtel = int(row["railtel"] or 0)
    hathway = int(row["hathway"] or 0)
    return {
        "count": int(row["n"] or 0),
        "railtel_count": int(row["railtel_n"] or 0),
        "hathway_count": int(row["hathway_n"] or 0),
        "total_paise": total,
        "railtel_paise": railtel,
        "hathway_paise": hathway,
        "other_paise": total - railtel - hathway,
    }


def analysis_notes(summary: dict, collections: dict, wallet: dict | None = None) -> list[str]:
    topup = int(summary["online_topup"]["amount_paise"])
    anp = int(summary["anp_share"]["amount_paise"])
    renewed_count = int(summary["transfer"]["count"]) + int(summary["termplan"]["count"])
    renewed = int(summary["transfer"]["amount_paise"]) + int(summary["termplan"]["amount_paise"])
    railtel_in = int(collections["railtel_paise"])
    wallet = wallet or {}
    notes = [
        f"You added ₹{fmt_rupees(topup)} to the Railtel wallet.",
        f"Railtel added ₹{fmt_rupees(anp)} as your service share.",
        f"₹{fmt_rupees(renewed)} left the wallet for {renewed_count} customer renewals, "
        "including regular and term-plan transfers.",
        f"This app collected ₹{fmt_rupees(railtel_in)} from Railtel customers this month.",
    ]
    if wallet.get("ready"):
        when = wallet.get("checked_at") or ""
        shown = (wallet.get("raw") or "").strip() or fmt_rupees(int(wallet.get("amount_paise") or 0))
        notes.append(
            f"Current Railtel wallet is ₹{shown}"
            + (f" (last read {when})." if when else ".")
            + " This is the live portal balance, not the month-end close."
        )
    else:
        notes.append(
            "Current wallet has not been read yet. Open Providers and click Refresh wallet."
        )
    if railtel_in and renewed:
        gap = railtel_in - renewed
        if gap >= 0:
            notes.append(
                f"Railtel collections are ₹{fmt_rupees(gap)} above the amount deducted from the wallet for renewals."
            )
        else:
            notes.append(
                f"The wallet deduction for renewals is ₹{fmt_rupees(-gap)} above what Railtel customers paid this month."
            )
    if not topup and not anp:
        notes.append(
            "No Online top up or ANP share rows fell in this date range. "
            "Widen the dates, or read the finance page again if the statement is newer."
        )
    return notes


def saved_span(month: str | None = None) -> dict:
    """Earliest and latest dated rows in the saved statement for one month."""
    path = statement_path(month) if month else latest_csv_path()
    if not path.is_file():
        return {"ready": False, "day_from": "", "day_to": "", "rows": 0}
    rows, error = parse_rows(path.read_bytes().decode("utf-8-sig", errors="replace"))
    if error:
        return {"ready": False, "day_from": "", "day_to": "", "rows": 0}
    dated = [row["on"] for row in rows if row.get("on")]
    if not dated:
        return {"ready": False, "day_from": "", "day_to": "", "rows": len(rows)}
    return {
        "ready": True,
        "day_from": min(dated).isoformat(),
        "day_to": max(dated).isoformat(),
        "rows": len(rows),
        "complete": _save_is_complete(month),
        "fetched_at": _pulled_at(month),
    }


def mark_saved(complete: bool, pages: int, month: str | None = None) -> None:
    import json

    path = _meta_path(month)
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = _read_meta(month)
    meta["complete"] = bool(complete)
    meta["pages"] = int(pages)
    meta["fetched_at"] = now_iso()
    path.write_text(json.dumps(meta), encoding="utf-8")


def _read_meta(month: str | None = None) -> dict:
    import json

    meta_path = _meta_path(month)
    if not meta_path.is_file():
        return {}
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _pulled_at(month: str | None = None) -> str:
    from datetime import datetime

    stamp = str(_read_meta(month).get("fetched_at") or "").strip()
    if stamp:
        return stamp
    path = statement_path(month) if month else latest_csv_path()
    if not path.is_file():
        return ""
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")


def _save_is_complete(month: str | None = None) -> bool:
    return bool(_read_meta(month).get("complete"))


def range_is_covered(day_from: str, day_to: str, span: dict) -> bool:
    if not span.get("ready") or not span.get("complete"):
        return False
    return span["day_from"] <= day_from[:10] <= span["day_to"] and span["day_from"] <= day_to[:10] <= span["day_to"]


def summarize_file(path: Path, day_from: date, day_to: date) -> dict:
    if not path.is_file():
        return {"error": "Read the Railtel finance page, or upload the finance CSV.", "ready": False}
    text = path.read_bytes().decode("utf-8-sig", errors="replace")
    rows, error = parse_rows(text)
    if error:
        return {"error": error, "ready": False}
    summary = aggregate(rows, day_from, day_to)
    summary["error"] = ""
    summary["ready"] = True
    summary["file_name"] = path.name
    return summary
