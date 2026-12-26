"""Hathway-only billing settings and scheduled bill generation.

STB expiry stays on the Hathway box. This module only decides when a Hathway
bill is raised: end of month, every N days, or a particular date, postpaid or
prepaid. Railtel / IPTV / OTT billing is unchanged.
"""
from __future__ import annotations

import calendar
import logging
import threading
from datetime import date

from .billing import (
    bundle_providers,
    create_bill,
    customer_custom_plan,
    custom_plan_covers,
    free_reason_of,
    quoted_charge,
    reconcile_customer,
)
from .db import connection, get_setting, log_activity, set_setting, transaction
from .money import add_days, fmt_date, parse_date, today

log = logging.getLogger("vk_platform.hathway_billing")

BILLING_TYPES = ("postpaid", "prepaid")
FREQUENCIES = ("end_of_month", "days", "month_date")
SOURCE = "hathway_month"
SEED_SETTING = "hathway_month_billing_seeded"
LIVE_FROM_SETTING = "hathway_billing_live_from"
LOOKBACK_MONTHS = 3
_POLL_SECONDS = 60

_scheduler_thread: threading.Thread | None = None
_stop_event = threading.Event()


def _row_get(row, key, default=None):
    if row is None:
        return default
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def customer_has_hathway(conn, customer_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM connections WHERE customer_id = ? "
        "AND lower(COALESCE(provider, '')) = 'hathway' LIMIT 1",
        (int(customer_id),),
    ).fetchone()
    return row is not None


def uses_scheduled_hathway_billing(conn, customer_id: int) -> bool:
    """True when this household has Hathway and the new billing columns exist."""
    try:
        row = conn.execute(
            "SELECT hathway_bill_frequency FROM customers WHERE id = ?",
            (int(customer_id),),
        ).fetchone()
    except Exception:
        return False
    if row is None:
        return False
    return customer_has_hathway(conn, customer_id)


def default_settings() -> dict:
    return {
        "billing_type": "postpaid",
        "frequency": "end_of_month",
        "days": 30,
        "month_day": 1,
        "has_hathway": False,
    }


def customer_settings(conn, customer_id: int) -> dict:
    """Hathway billing settings for the Plan tab. Safe if columns are missing."""
    out = default_settings()
    out["has_hathway"] = customer_has_hathway(conn, customer_id)
    try:
        row = conn.execute(
            "SELECT hathway_billing_type, hathway_bill_frequency, "
            "hathway_bill_days, hathway_bill_day FROM customers WHERE id = ?",
            (int(customer_id),),
        ).fetchone()
    except Exception:
        return out
    if row is None:
        return out
    billing_type = str(_row_get(row, "hathway_billing_type") or "postpaid").strip().lower()
    frequency = str(_row_get(row, "hathway_bill_frequency") or "end_of_month").strip().lower()
    days = int(_row_get(row, "hathway_bill_days") or 30)
    month_day = int(_row_get(row, "hathway_bill_day") or 1)
    out["billing_type"] = billing_type if billing_type in BILLING_TYPES else "postpaid"
    out["frequency"] = frequency if frequency in FREQUENCIES else "end_of_month"
    out["days"] = min(365, max(1, days or 30))
    out["month_day"] = min(31, max(1, month_day or 1))
    return out


def save_customer_settings(
    conn,
    customer_id: int,
    *,
    billing_type: str,
    frequency: str,
    days: int | str = 30,
    month_day: int | str = 1,
) -> dict:
    if not customer_has_hathway(conn, customer_id):
        raise ValueError("Hathway billing settings apply only to Hathway customers.")
    billing_type = (billing_type or "postpaid").strip().lower()
    frequency = (frequency or "end_of_month").strip().lower()
    if billing_type not in BILLING_TYPES:
        raise ValueError("Billing type must be postpaid or prepaid.")
    if frequency not in FREQUENCIES:
        raise ValueError("Bill frequency must be end of month, days, or a particular date.")
    try:
        days_n = int(days or 30)
    except (TypeError, ValueError):
        days_n = 30
    try:
        day_n = int(month_day or 1)
    except (TypeError, ValueError):
        day_n = 1
    days_n = min(365, max(1, days_n))
    day_n = min(31, max(1, day_n))
    conn.execute(
        "UPDATE customers SET hathway_billing_type = ?, hathway_bill_frequency = ?, "
        "hathway_bill_days = ?, hathway_bill_day = ?, updated_at = datetime('now') "
        "WHERE id = ?",
        (billing_type, frequency, days_n, day_n, int(customer_id)),
    )
    conn.execute(
        "UPDATE connections SET billing_type = ?, updated_at = datetime('now') "
        "WHERE customer_id = ? AND lower(COALESCE(provider, '')) = 'hathway'",
        (billing_type, int(customer_id)),
    )
    return customer_settings(conn, customer_id)


def seed_hathway_month_billing(conn) -> int:
    """Set every Hathway household to postpaid, end of month. Runs once."""
    if (get_setting(conn, SEED_SETTING, "") or "").strip() == "1":
        return 0
    try:
        conn.execute("SELECT hathway_bill_frequency FROM customers LIMIT 1")
    except Exception:
        return 0
    cur = conn.execute(
        "UPDATE customers SET hathway_billing_type = 'postpaid', "
        "hathway_bill_frequency = 'end_of_month', "
        "hathway_bill_days = CASE WHEN COALESCE(hathway_bill_days, 0) > 0 "
        "THEN hathway_bill_days ELSE 30 END, "
        "hathway_bill_day = CASE WHEN COALESCE(hathway_bill_day, 0) > 0 "
        "THEN hathway_bill_day ELSE 1 END "
        "WHERE id IN ("
        "  SELECT DISTINCT customer_id FROM connections "
        "  WHERE lower(COALESCE(provider, '')) = 'hathway'"
        ")"
    )
    conn.execute(
        "UPDATE connections SET billing_type = 'postpaid' "
        "WHERE lower(COALESCE(provider, '')) = 'hathway'"
    )
    set_setting(conn, SEED_SETTING, "1")
    if not (get_setting(conn, LIVE_FROM_SETTING, "") or "").strip():
        # First live month: do not back-bill months that ended before this feature.
        set_setting(conn, LIVE_FROM_SETTING, fmt_date(month_start(today())))
    changed = int(cur.rowcount or 0)
    if changed:
        log.info("Set %s Hathway customer(s) to postpaid end-of-month billing", changed)
    return changed


def month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def month_end(value: date) -> date:
    last = calendar.monthrange(value.year, value.month)[1]
    return date(value.year, value.month, last)


def clamp_month_day(year: int, month: int, day: int) -> date:
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(max(1, int(day)), last))


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last))


def _hathway_connections(conn, customer_id: int) -> list:
    return conn.execute(
        "SELECT c.*, p.price_paise AS package_price_paise, "
        "p.gst_percentage AS package_gst, p.name AS package_name "
        "FROM connections c LEFT JOIN packages p ON p.id = c.package_id "
        "WHERE c.customer_id = ? AND lower(COALESCE(c.provider, '')) = 'hathway' "
        "AND lower(COALESCE(c.status, '')) NOT IN ('terminated') "
        "ORDER BY c.id",
        (int(customer_id),),
    ).fetchall()


def hathway_bill_amount_paise(conn, customer_id: int) -> tuple[int, str, int | None]:
    """Charge, label, and a Hathway connection id for the month/cycle bill."""
    rows = [
        row for row in _hathway_connections(conn, customer_id)
        if not free_reason_of(row)
        and (row["status"] or "").lower() in ("active", "suspended", "inactive", "")
    ]
    if not rows:
        return 0, "", None
    connection_id = int(rows[0]["id"])
    plan = customer_custom_plan(conn, customer_id)
    other_paid = conn.execute(
        "SELECT 1 FROM connections WHERE customer_id = ? "
        "AND lower(COALESCE(provider, '')) != 'hathway' "
        "AND lower(COALESCE(status, '')) NOT IN ('terminated') "
        "AND COALESCE(free_reason, '') = '' LIMIT 1",
        (int(customer_id),),
    ).fetchone()
    if plan and int(plan.get("amount_paise") or 0) > 0 and custom_plan_covers(plan, "hathway"):
        covered = bundle_providers(plan.get("bundle") or "")
        hathway_only = covered == {"hathway"} or (covered is None and other_paid is None)
        if hathway_only:
            return int(plan["amount_paise"]), plan.get("name") or "Hathway", connection_id
    total = 0
    names = []
    for row in rows:
        pkg = {
            "price_paise": _row_get(row, "package_price_paise"),
            "gst_percentage": _row_get(row, "package_gst") or 0,
        }
        quote = quoted_charge(row, pkg)
        total += int(quote["total_paise"] or 0)
        label = (
            _row_get(row, "package_name")
            or _row_get(row, "upstream_plan_name")
            or _row_get(row, "hathway_pack_name")
            or ""
        )
        if label:
            names.append(str(label))
    title = names[0] if len(names) == 1 else ("Hathway" if not names else "Hathway cable TV")
    return total, title, connection_id


def _soonest_hathway_expiry(conn, customer_id: int) -> date | None:
    best = None
    for row in _hathway_connections(conn, customer_id):
        exp = parse_date(_row_get(row, "subscription_expiry") or "") or parse_date(
            _row_get(row, "expiry_date") or ""
        )
        if exp is None:
            continue
        if best is None or exp < best:
            best = exp
    return best


def period_already_billed(conn, customer_id: int, period_start: date, period_end: date) -> bool:
    """Skip when a live bill already covers this Hathway period."""
    start_s = fmt_date(period_start)
    end_s = fmt_date(period_end)
    hw_ids = [int(r["id"]) for r in _hathway_connections(conn, customer_id)]
    placeholders = ",".join("?" for _ in hw_ids) if hw_ids else "NULL"
    sql = (
        "SELECT id FROM bills WHERE customer_id = ? AND status != 'cancelled' "
        "AND period_start IS NOT NULL AND period_end IS NOT NULL "
        "AND period_start <= ? AND period_end >= ? AND ("
        "  source = ? "
        "  OR source IN ('custom_plan', 'custom_plan_hold')"
    )
    params: list = [int(customer_id), end_s, start_s, SOURCE]
    if hw_ids:
        sql += f"  OR connection_id IN ({placeholders})"
        params.extend(hw_ids)
    sql += ") LIMIT 1"
    return conn.execute(sql, params).fetchone() is not None


def _due_date_for(conn, customer_id: int, generated_on: date, period_end: date) -> date:
    expiry = _soonest_hathway_expiry(conn, customer_id)
    if expiry is not None and expiry >= generated_on:
        return expiry
    return period_end


def create_hathway_period_bill(
    conn,
    customer_id: int,
    *,
    period_start: date,
    period_end: date,
    generated_on: date | None = None,
) -> int | None:
    generated_on = generated_on or today()
    if period_already_billed(conn, customer_id, period_start, period_end):
        return None
    amount, package_name, connection_id = hathway_bill_amount_paise(conn, customer_id)
    if amount <= 0:
        return None
    settings = customer_settings(conn, customer_id)
    kind = "Postpaid" if settings["billing_type"] == "postpaid" else "Prepaid"
    notes = (
        f"Hathway {kind.lower()} bill for "
        f"{period_start.strftime('%d %b %Y')} – {period_end.strftime('%d %b %Y')}"
    )
    bill_id = create_bill(
        conn,
        customer_id=int(customer_id),
        connection_id=connection_id,
        package_id=None,
        package_name=package_name or "Hathway",
        amount_paise=amount,
        period_start=period_start,
        period_end=period_end,
        source=SOURCE,
        gst_percentage=0,
        notes=notes,
        due_date=_due_date_for(conn, customer_id, generated_on, period_end),
        collect_later=False,
        amount_exclusive=False,
    )
    log_activity(
        conn,
        "hathway_bill",
        f"{kind} Hathway bill ₹{amount / 100:.0f} for "
        f"{period_start.strftime('%d %b')} – {period_end.strftime('%d %b %Y')}",
        customer_id=int(customer_id),
        connection_id=connection_id,
        actor="hathway-billing",
    )
    reconcile_customer(conn, int(customer_id))
    return bill_id


def _month_periods_due(as_of: date, *, prepaid: bool) -> list[tuple[date, date]]:
    """Calendar months whose bill date has arrived."""
    out: list[tuple[date, date]] = []
    cursor = month_start(add_months(as_of, -LOOKBACK_MONTHS))
    while cursor <= as_of:
        start = month_start(cursor)
        end = month_end(cursor)
        if prepaid:
            ready = as_of >= start
        else:
            ready = as_of >= end
        if ready:
            out.append((start, end))
        cursor = add_months(start, 1)
    return out


def _month_date_periods_due(as_of: date, month_day: int, *, prepaid: bool) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    cursor = month_start(add_months(as_of, -LOOKBACK_MONTHS))
    while cursor <= as_of:
        gen = clamp_month_day(cursor.year, cursor.month, month_day)
        if prepaid:
            start = gen
            nxt = clamp_month_day(
                add_months(month_start(cursor), 1).year,
                add_months(month_start(cursor), 1).month,
                month_day,
            )
            end = add_days(nxt, -1)
            ready = as_of >= gen
        else:
            prev = add_months(month_start(cursor), -1)
            start = add_days(clamp_month_day(prev.year, prev.month, month_day), 1)
            end = gen
            ready = as_of >= gen
        if ready and start <= end:
            out.append((start, end))
        cursor = add_months(month_start(cursor), 1)
    return out


def _days_periods_due(
    conn,
    customer_id: int,
    as_of: date,
    days: int,
    *,
    prepaid: bool,
) -> list[tuple[date, date]]:
    days = min(365, max(1, int(days or 30)))
    last = conn.execute(
        "SELECT period_end FROM bills WHERE customer_id = ? AND source = ? "
        "AND status != 'cancelled' AND period_end IS NOT NULL "
        "ORDER BY period_end DESC, id DESC LIMIT 1",
        (int(customer_id), SOURCE),
    ).fetchone()
    if last and parse_date(last["period_end"]):
        start = add_days(parse_date(last["period_end"]), 1)
    else:
        covering = conn.execute(
            "SELECT MAX(period_end) AS period_end FROM bills "
            "WHERE customer_id = ? AND status != 'cancelled' "
            "AND period_end IS NOT NULL AND ("
            "  source IN ('custom_plan', 'renewal', 'cycle', 'portal_outside') "
            "  OR connection_id IN ("
            "    SELECT id FROM connections WHERE customer_id = ? "
            "    AND lower(COALESCE(provider, '')) = 'hathway'"
            "  )"
            ")",
            (int(customer_id), int(customer_id)),
        ).fetchone()
        cover_end = parse_date((covering["period_end"] if covering else None) or "")
        if cover_end is not None:
            start = add_days(cover_end, 1)
        else:
            start = add_days(as_of, -(days - 1) if prepaid else -days)
    out: list[tuple[date, date]] = []
    for _ in range(6):
        end = add_days(start, days - 1)
        ready = as_of >= start if prepaid else as_of >= end
        if not ready:
            break
        out.append((start, end))
        start = add_days(end, 1)
        if start > as_of and not prepaid:
            break
    return out


def periods_due_for_customer(conn, customer_id: int, as_of: date) -> list[tuple[date, date]]:
    settings = customer_settings(conn, customer_id)
    prepaid = settings["billing_type"] == "prepaid"
    frequency = settings["frequency"]
    if frequency == "days":
        return _days_periods_due(conn, customer_id, as_of, settings["days"], prepaid=prepaid)
    if frequency == "month_date":
        return _month_date_periods_due(as_of, settings["month_day"], prepaid=prepaid)
    return _month_periods_due(as_of, prepaid=prepaid)


def _generation_date(period_start: date, period_end: date, *, prepaid: bool) -> date:
    return period_start if prepaid else period_end


def _live_from(conn) -> date:
    raw = (get_setting(conn, LIVE_FROM_SETTING, "") or "").strip()
    parsed = parse_date(raw)
    return parsed or month_start(today())


def generate_due_hathway_bills(
    *,
    as_of: date | None = None,
    customer_id: int | None = None,
) -> dict:
    """Raise Hathway bills whose generation date has arrived. Catch up if missed."""
    as_of = as_of or today()
    generated: list[dict] = []
    skipped = 0
    with connection() as conn:
        try:
            rows = conn.execute(
                "SELECT DISTINCT c.id FROM customers c "
                "JOIN connections n ON n.customer_id = c.id "
                "WHERE lower(COALESCE(n.provider, '')) = 'hathway' "
                "AND lower(COALESCE(c.status, '')) NOT IN ('terminated')"
            ).fetchall()
        except Exception:
            return {"as_of": fmt_date(as_of), "generated": 0, "skipped": 0, "bills": []}
        customer_ids = [int(r["id"]) for r in rows]
        if customer_id is not None:
            customer_ids = [cid for cid in customer_ids if cid == int(customer_id)]
    for customer_id in customer_ids:
        with transaction() as conn:
            if not uses_scheduled_hathway_billing(conn, customer_id):
                skipped += 1
                continue
            prepaid = customer_settings(conn, customer_id)["billing_type"] == "prepaid"
            live_from = _live_from(conn)
            for period_start, period_end in periods_due_for_customer(conn, customer_id, as_of):
                if _generation_date(period_start, period_end, prepaid=prepaid) < live_from:
                    skipped += 1
                    continue
                bill_id = create_hathway_period_bill(
                    conn,
                    customer_id,
                    period_start=period_start,
                    period_end=period_end,
                    generated_on=as_of,
                )
                if bill_id:
                    generated.append(
                        {
                            "bill_id": bill_id,
                            "customer_id": customer_id,
                            "period_start": fmt_date(period_start),
                            "period_end": fmt_date(period_end),
                        }
                    )
                else:
                    skipped += 1
    if generated:
        log.info(
            "Hathway scheduled bills: %s generated as of %s",
            len(generated),
            fmt_date(as_of),
        )
    return {
        "as_of": fmt_date(as_of),
        "generated": len(generated),
        "skipped": skipped,
        "bills": generated,
    }


def flag_hathway_collect_later(
    conn,
    customer_id: int,
    *,
    promise_date: str = "",
    outside_portal: bool = False,
) -> int | None:
    """Put unpaid Hathway bills on Payment follow-up after a collect-later renew."""
    from .billing import _set_promise_date

    hw_ids = [int(r["id"]) for r in _hathway_connections(conn, customer_id)]
    placeholders = ",".join("?" for _ in hw_ids) if hw_ids else "NULL"
    sql = (
        "SELECT id FROM bills WHERE customer_id = ? AND status IN ('pending', 'partial') "
        "AND (source = ? OR source IN ('custom_plan', 'renewal', 'cycle', 'portal_outside')"
    )
    params: list = [int(customer_id), SOURCE]
    if hw_ids:
        sql += f" OR connection_id IN ({placeholders})"
        params.extend(hw_ids)
    sql += ") ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    first_id = None
    note = "Renewed on portal — payment not collected" if outside_portal else "Payment not collected"
    for row in rows:
        bill_id = int(row["id"])
        conn.execute(
            "UPDATE bills SET collect_later = 1, "
            "followup_kind = CASE WHEN followup_kind = 'manual' THEN followup_kind ELSE 'renew' END, "
            "source = CASE WHEN ? AND source != 'custom_plan' THEN 'portal_outside' ELSE source END, "
            "notes = CASE WHEN notes IS NULL OR notes = '' THEN ? ELSE notes END, "
            "updated_at = datetime('now') WHERE id = ?",
            (1 if outside_portal else 0, note, bill_id),
        )
        _set_promise_date(conn, bill_id, promise_date)
        if first_id is None:
            first_id = bill_id
    return first_id


def _loop() -> None:
    log.info("Hathway billing scheduler started (every %ss)", _POLL_SECONDS)
    _stop_event.wait(25)
    while not _stop_event.is_set():
        try:
            generate_due_hathway_bills()
        except Exception:
            log.exception("Hathway scheduled billing failed")
        _stop_event.wait(_POLL_SECONDS)
    log.info("Hathway billing scheduler stopped")


def start_scheduler() -> None:
    global _scheduler_thread
    if _scheduler_thread and _scheduler_thread.is_alive():
        return
    _stop_event.clear()
    _scheduler_thread = threading.Thread(target=_loop, name="hathway-billing", daemon=True)
    _scheduler_thread.start()


def stop_scheduler() -> None:
    _stop_event.set()
    thread = _scheduler_thread
    if thread and thread.is_alive():
        thread.join(timeout=5)
