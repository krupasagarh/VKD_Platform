"""Hathway LCO Party Ledger totals for /fin_analysis.

After login the portal report is
https://hathway-connect.com/hathwayN/Reports/rptPrePartyLedgerLCO.aspx

Debit = renewed. Credit = online topup plus other Hathway credits
(package cancel or change). Closing = wallet at the To date.
There is no ANP share.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from .config import settings
from .money import fmt_rupees, now_iso, to_paise, today

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def statement_path(month: str) -> Path:
    return settings.db_path.parent / "hathway_finance" / f"{month[:7]}.json"


def month_ledger_span(month: str) -> tuple[date, date]:
    year, mon = int(month[:4]), int(month[5:7])
    start = date(year, mon, 1)
    end = date(year + 1, 1, 1) - timedelta(days=1) if mon == 12 else date(year, mon + 1, 1) - timedelta(days=1)
    cap = today()
    if end > cap:
        end = cap
    return start, end


def portal_date_text(day: date) -> str:
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def wallet_snapshot(conn) -> dict:
    row = conn.execute(
        "SELECT wallet_balance, checked_at, error FROM provider_status WHERE provider = 'hathway'"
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
        "source": "live",
    }


def _empty() -> dict:
    return {
        "ready": False,
        "error": "",
        "saved_complete": False,
        "lco_code": "",
        "lco_name": "",
        "day_from": "",
        "day_to": "",
        "opening_raw": "",
        "debit_raw": "",
        "credit_raw": "",
        "closing_raw": "",
        "opening_paise": 0,
        "debit_paise": 0,
        "credit_paise": 0,
        "closing_paise": 0,
        "fetched_at": "",
    }


def _with_paise(row: dict) -> dict:
    out = _empty()
    out.update(row or {})
    for key in ("opening", "debit", "credit", "closing"):
        raw = (out.get(f"{key}_raw") or "").strip()
        out[f"{key}_raw"] = raw
        out[f"{key}_paise"] = to_paise(raw) if raw else 0
    out["ready"] = bool(out.get("debit_raw") or out.get("credit_raw") or out.get("closing_raw"))
    out["saved_complete"] = bool(out.get("ready") and out.get("fetched_at"))
    return out


def load_saved(month: str) -> dict:
    path = statement_path(month)
    if not path.is_file():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    return _with_paise(data)


def save_ledger(month: str, row: dict) -> Path:
    path = statement_path(month)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _with_paise(row)
    payload["fetched_at"] = payload.get("fetched_at") or now_iso()
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def fetch_portal_ledger(month: str) -> dict:
    from .upstream.providers import _load

    start, end = month_ledger_span(month)
    result = _load("hathway_portal", "check_hathway_party_ledger")(
        day_from=start.isoformat(),
        day_to=end.isoformat(),
    )
    if not result.get("success"):
        return {
            "ok": False,
            "error": result.get("error") or "Could not read the Hathway party ledger.",
        }
    row = {
        "lco_code": result.get("lco_code") or "",
        "lco_name": result.get("lco_name") or "",
        "day_from": start.isoformat(),
        "day_to": end.isoformat(),
        "opening_raw": result.get("opening_raw") or "",
        "debit_raw": result.get("debit_raw") or "",
        "credit_raw": result.get("credit_raw") or "",
        "closing_raw": result.get("closing_raw") or "",
        "fetched_at": now_iso(),
    }
    save_ledger(month, row)
    return {"ok": True, "error": "", "row": _with_paise(row)}


def display_wallet(live: dict, ledger: dict) -> dict:
    """Prefer the ledger close when that report ends today; otherwise the live dashboard wallet."""
    live = live or {}
    ledger = ledger or {}
    closing_raw = (ledger.get("closing_raw") or "").strip()
    day_to = (ledger.get("day_to") or "")[:10]
    if ledger.get("ready") and closing_raw and day_to and day_to >= today().isoformat():
        return {
            "raw": closing_raw,
            "amount_paise": int(ledger.get("closing_paise") or 0),
            "checked_at": ledger.get("fetched_at") or "",
            "error": "",
            "ready": True,
            "source": "ledger",
        }
    if live.get("ready"):
        out = dict(live)
        out["source"] = "live"
        return out
    if closing_raw:
        return {
            "raw": closing_raw,
            "amount_paise": int(ledger.get("closing_paise") or 0),
            "checked_at": ledger.get("fetched_at") or day_to,
            "error": "",
            "ready": True,
            "source": "ledger",
        }
    return {
        "raw": "",
        "amount_paise": 0,
        "checked_at": "",
        "error": "",
        "ready": False,
        "source": "",
    }


def analysis_notes(ledger: dict, collections: dict, wallet: dict | None = None) -> list[str]:
    credit = int(ledger.get("credit_paise") or 0)
    debit = int(ledger.get("debit_paise") or 0)
    collected = int((collections or {}).get("hathway_paise") or 0)
    count = int((collections or {}).get("hathway_count") or 0)
    wallet = wallet or {}
    span = ""
    if ledger.get("day_from") and ledger.get("day_to"):
        span = f" ({ledger['day_from']} to {ledger['day_to']})"
    notes = [
        f"Hathway credited ₹{ledger.get('credit_raw') or fmt_rupees(credit)}{span}. "
        "That is online topup plus other credits such as package cancel or change.",
        f"₹{ledger.get('debit_raw') or fmt_rupees(debit)} left the wallet as renewals (ledger debit).",
        f"This app collected ₹{fmt_rupees(collected)} from Hathway customers this month"
        + (f" ({count} receipt{'s' if count != 1 else ''})." if count else "."),
    ]
    if wallet.get("ready"):
        when = wallet.get("checked_at") or ""
        source = "ledger close at the To date" if wallet.get("source") == "ledger" else "live portal"
        notes.append(
            f"Current Hathway wallet is ₹{wallet.get('raw') or fmt_rupees(int(wallet.get('amount_paise') or 0))}"
            + (f" ({source}, last read {when})." if when else f" ({source}).")
        )
    else:
        notes.append("Current wallet has not been read yet. Open Providers and click Refresh wallet.")
    if collected and debit:
        gap = collected - debit
        if gap >= 0:
            notes.append(
                f"Hathway collections are ₹{fmt_rupees(gap)} above the amount renewed from the wallet."
            )
        else:
            notes.append(
                f"Wallet renewals are ₹{fmt_rupees(-gap)} above what Hathway customers paid this month."
            )
    return notes


def decorate(month: str, collections: dict, live_wallet: dict, error: str = "") -> dict:
    ledger = load_saved(month)
    if error:
        ledger["error"] = error
    wallet = display_wallet(live_wallet, ledger)
    ledger["wallet"] = wallet
    if ledger.get("ready"):
        ledger["notes"] = analysis_notes(ledger, collections, wallet)
    else:
        ledger["notes"] = []
    return ledger
