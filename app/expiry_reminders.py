"""Expiry WhatsApp list — send one by one from the phone.

Tonight / in 1 day / in 2 days. Auto-blast is off while the office uses a
personal WhatsApp number.
"""
from __future__ import annotations

import sqlite3

from .db import log_activity
from .messaging import (
    expiring_soon_whatsapp_url,
    expiring_tonight_whatsapp_url,
    expiring_tomorrow_whatsapp_url,
    normalize_wa_phone,
)
from .money import add_days, fmt_date_display, now_iso, today

# Chip key -> (days from today, log kind, label)
WHEN_CHOICES: tuple[tuple[str, int, str, str], ...] = (
    ("tonight", 0, "tonight", "Tonight"),
    ("1d", 1, "d1", "1 day"),
    ("2d", 2, "d2", "2 days"),
)
WHEN_KEYS = {key for key, *_ in WHEN_CHOICES}
KIND_BY_WHEN = {key: kind for key, _days, kind, _label in WHEN_CHOICES}
WHEN_BY_KIND = {kind: key for key, _days, kind, _label in WHEN_CHOICES}
LABEL_BY_WHEN = {key: label for key, _days, _kind, label in WHEN_CHOICES}


def _today() -> str:
    return today().strftime("%Y-%m-%d")


def _dates() -> dict[str, str]:
    ref = today()
    return {key: add_days(ref, days).strftime("%Y-%m-%d") for key, days, _kind, _label in WHEN_CHOICES}


def _kind_for(expiry: str, dates: dict[str, str] | None = None) -> str:
    dates = dates or _dates()
    if expiry == dates["tonight"]:
        return "tonight"
    if expiry == dates["1d"]:
        return "d1"
    return "d2"


def _wa_url(kind: str, name, phone, provider, expiry: str) -> str:
    if kind == "tonight":
        fn = expiring_tonight_whatsapp_url
    elif kind == "d1":
        fn = expiring_tomorrow_whatsapp_url
    else:
        fn = expiring_soon_whatsapp_url
    return fn(name, phone, provider, expiry=expiry) or ""


def _not_sent_sql(exp: str) -> str:
    return (
        "NOT EXISTS ("
        "  SELECT 1 FROM expiry_wa_log e "
        "  WHERE e.connection_id = cn.id "
        f"   AND e.expiry_date = ({exp}) "
        f"   AND e.kind = CASE"
        f"     WHEN ({exp}) = ? THEN 'tonight'"
        f"     WHEN ({exp}) = ? THEN 'd1'"
        f"     ELSE 'd2' END "
        "    AND e.status IN ('sent', 'skipped')"
        ")"
    )


def pending(
    conn: sqlite3.Connection,
    *,
    when: str = "",
    provider: str = "",
) -> list[dict]:
    """Active connections in the reminder window that have not been messaged."""
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL

    dates = _dates()
    when = (when or "").strip().lower()
    if when and when not in WHEN_KEYS:
        when = "tonight"
    provider = (provider or "").strip().lower()
    targets = [dates[when]] if when else [dates[k] for k, *_ in WHEN_CHOICES]
    exp = CONNECTION_EFFECTIVE_EXPIRY_SQL
    marks = ",".join("?" * len(targets))
    sql = (
        "SELECT cn.id AS connection_id, cn.customer_id, cn.provider, cn.upstream_id, "
        "       c.name AS customer_name, c.phone, "
        "       COALESCE(p.name, cn.upstream_plan_name, '') AS package_name, "
        f"       ({exp}) AS expiry_date "
        "FROM connections cn "
        "JOIN customers c ON c.id = cn.customer_id "
        "LEFT JOIN packages p ON p.id = cn.package_id "
        "WHERE lower(COALESCE(cn.status, '')) NOT IN ('terminated', 'inactive') "
        "  AND COALESCE(cn.free_reason, '') = '' "
        f" AND ({exp}) IN ({marks}) "
        f" AND {_not_sent_sql(exp)} "
    )
    params: list = [*targets, dates["tonight"], dates["1d"]]
    if provider:
        sql += " AND cn.provider = ?"
        params.append(provider)
    sql += (
        f" ORDER BY CASE WHEN ({exp}) = ? THEN 0 WHEN ({exp}) = ? THEN 1 ELSE 2 END, "
        "c.name COLLATE NOCASE"
    )
    params.extend([dates["tonight"], dates["1d"]])
    out: list[dict] = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        expiry = str(item.get("expiry_date") or "")[:10]
        kind = _kind_for(expiry, dates)
        when_key = WHEN_BY_KIND.get(kind, "2d")
        item["kind"] = kind
        item["when"] = when_key
        item["expiry_date"] = expiry
        item["expiry_label"] = fmt_date_display(expiry)
        item["when_label"] = LABEL_BY_WHEN[when_key]
        phone = item.get("phone")
        item["wa_url"] = _wa_url(kind, item.get("customer_name"), phone, item.get("provider"), expiry)
        item["has_phone"] = bool(normalize_wa_phone(phone) and item["wa_url"])
        out.append(item)
    return out


def pending_count(conn: sqlite3.Connection) -> int:
    return len(pending(conn))


def get_one(conn: sqlite3.Connection, connection_id: int, kind: str, expiry_date: str) -> dict | None:
    kind = (kind or "").strip().lower()
    expiry = (expiry_date or "")[:10]
    if kind not in WHEN_BY_KIND or not expiry:
        return None
    when = WHEN_BY_KIND[kind]
    for item in pending(conn, when=when):
        if int(item["connection_id"]) == int(connection_id) and item["expiry_date"] == expiry:
            return item
    return None


def mark(
    conn: sqlite3.Connection,
    *,
    connection_id: int,
    customer_id: int,
    kind: str,
    expiry_date: str,
    status: str,
    actor: str | None = None,
) -> None:
    status = (status or "").strip().lower()
    if status not in ("sent", "skipped"):
        return
    kind = (kind or "").strip().lower()
    expiry = (expiry_date or "")[:10]
    conn.execute(
        "INSERT INTO expiry_wa_log(connection_id, customer_id, kind, expiry_date, status, sent_at) "
        "VALUES(?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(connection_id, kind, expiry_date) DO UPDATE SET "
        "status = excluded.status, sent_at = excluded.sent_at, customer_id = excluded.customer_id",
        (int(connection_id), int(customer_id), kind, expiry, status, now_iso()),
    )
    verb = "sent from this phone" if status == "sent" else "skipped"
    log_activity(
        conn,
        "whatsapp_sent" if status == "sent" else "whatsapp_skipped",
        f"Expiry reminder ({kind}) {verb}",
        actor=actor,
        customer_id=int(customer_id),
        connection_id=int(connection_id),
    )
