"""Bix Balance History archive, plus a confirm-to-post gap fill.

The file `vk_digital_history.db` is a copy of Bix's per-customer history page.
Monthly bills and collections sit in one table with a running Bix balance.
Import copies those rows for lookup. Posting to this app's ledger happens only
for Bix rows that have no matching collection/bill here — after you confirm.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from .money import fmt_date, now_iso, parse_date, parse_datetime, to_paise

_PHONE_DIGITS = re.compile(r"\D")
_BILL_PERIOD = re.compile(
    r"bill from\s+(\d{1,2}-[A-Za-z]{3}-\d{2})\s+to\s+(\d{1,2}-[A-Za-z]{3}-\d{2})",
    re.I,
)
BIX_LEDGER_REF = "bix_hist:"
PAY_MATCH_DAYS = 2
BILL_MATCH_DAYS = 21
MISSING_LOOKBACK_DAYS = 90
MISSING_FLOOR = date(2026, 10, 1)
RENEWAL_SOURCES = frozenset({"renewal", "custom_plan", "portal_outside"})


def norm_phone(value: str) -> str:
    digits = _PHONE_DIGITS.sub("", value or "")
    return digits[-10:] if len(digits) >= 10 else ""


def classify_label(label: str) -> str:
    text = (label or "").strip().lower()
    if text.startswith("payment") or text.startswith("online payment"):
        return "payment"
    if text.startswith("bill from") or text.startswith("initial bill"):
        return "bill"
    if "adjust" in text:
        return "adjustment"
    return "other"


def default_archive_path() -> Path:
    from .config import settings

    return settings.bix_history_db


def archive_peek(path: Path | None = None) -> dict:
    """Read-only summary of the extract file, if it is on disk."""
    path = Path(path) if path else default_archive_path()
    info = {
        "path": str(path),
        "exists": path.is_file(),
        "customers": 0,
        "txns": 0,
        "first_at": "",
        "last_at": "",
    }
    if not path.is_file():
        return info
    src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "balance_history" not in tables:
            return info
        info["txns"] = src.execute("SELECT COUNT(*) FROM balance_history").fetchone()[0]
        bounds = src.execute(
            "SELECT MIN(date) AS first_at, MAX(date) AS last_at FROM balance_history"
        ).fetchone()
        info["first_at"] = bounds["first_at"] or ""
        info["last_at"] = bounds["last_at"] or ""
        if "customers" in tables:
            info["customers"] = src.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        else:
            info["customers"] = src.execute(
                "SELECT COUNT(DISTINCT customer_id) FROM balance_history"
            ).fetchone()[0]
    finally:
        src.close()
    return info


def imported_stats(conn: sqlite3.Connection) -> dict:
    customers = conn.execute("SELECT COUNT(*) AS n FROM bix_history_customers").fetchone()["n"]
    matched = conn.execute(
        "SELECT COUNT(*) AS n FROM bix_history_customers WHERE platform_customer_id IS NOT NULL"
    ).fetchone()["n"]
    txns = conn.execute("SELECT COUNT(*) AS n FROM bix_history_txns").fetchone()["n"]
    payments = conn.execute(
        "SELECT COUNT(*) AS n FROM bix_history_txns WHERE kind = 'payment'"
    ).fetchone()["n"]
    bounds = conn.execute(
        "SELECT MIN(occurred_at) AS first_at, MAX(occurred_at) AS last_at FROM bix_history_txns"
    ).fetchone()
    latest = conn.execute(
        "SELECT * FROM bix_history_imports ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {
        "customers": customers,
        "matched": matched,
        "unmatched": customers - matched,
        "txns": txns,
        "payments": payments,
        "first_at": bounds["first_at"] or "",
        "last_at": bounds["last_at"] or "",
        "latest_import": latest,
    }


def last_import_new_customers(conn: sqlite3.Connection) -> list[dict]:
    """Customers who received new Bix history rows in the latest import."""
    latest = conn.execute(
        "SELECT txns_new FROM bix_history_imports ORDER BY id DESC LIMIT 1"
    ).fetchone()
    n = int((latest["txns_new"] if latest else 0) or 0)
    if n <= 0:
        return []
    max_id = conn.execute("SELECT MAX(id) AS n FROM bix_history_txns").fetchone()["n"]
    if not max_id:
        return []
    min_id = int(max_id) - n + 1
    rows = conn.execute(
        """
        SELECT t.bix_customer_id,
               hc.name AS bix_name,
               hc.phone,
               hc.platform_customer_id,
               hc.match_method,
               c.name AS platform_name,
               c.code,
               COUNT(*) AS new_rows,
               SUM(CASE WHEN t.kind = 'payment' THEN 1 ELSE 0 END) AS new_payments,
               SUM(CASE WHEN t.kind = 'bill' THEN 1 ELSE 0 END) AS new_bills,
               SUM(CASE WHEN t.kind = 'payment' THEN ABS(t.amount_paise) ELSE 0 END) AS paid_paise,
               MIN(t.occurred_at) AS first_at,
               MAX(t.occurred_at) AS last_at
        FROM bix_history_txns t
        JOIN bix_history_customers hc ON hc.bix_customer_id = t.bix_customer_id
        LEFT JOIN customers c ON c.id = hc.platform_customer_id
        WHERE t.id >= ?
        GROUP BY t.bix_customer_id
        ORDER BY CASE WHEN hc.platform_customer_id IS NULL THEN 1 ELSE 0 END,
                 COALESCE(c.name, hc.name) COLLATE NOCASE
        """,
        (min_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def customer_history(conn: sqlite3.Connection, customer_id: int, *, kind: str = "", limit: int = 400) -> dict:
    link = conn.execute(
        "SELECT * FROM bix_history_customers WHERE platform_customer_id = ? "
        "ORDER BY last_txn_at DESC",
        (customer_id,),
    ).fetchall()
    if not link:
        return {"accounts": [], "rows": [], "kind": kind}
    ids = [row["bix_customer_id"] for row in link]
    placeholders = ",".join("?" * len(ids))
    sql = (
        f"SELECT * FROM bix_history_txns WHERE bix_customer_id IN ({placeholders})"
    )
    args: list = list(ids)
    if kind in {"payment", "bill", "adjustment", "other"}:
        sql += " AND kind = ?"
        args.append(kind)
    sql += " ORDER BY occurred_at DESC, id DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    return {"accounts": link, "rows": rows, "kind": kind}


def list_archive_payments(
    conn: sqlite3.Connection,
    *,
    date_from: str = "",
    date_to: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    where = ["t.kind = 'payment'"]
    args: list = []
    if date_from:
        where.append("t.occurred_at >= ?")
        args.append(date_from)
    if date_to:
        where.append("t.occurred_at < ?")
        # Inclusive calendar day: next midnight is handled by appending time if needed.
        args.append(date_to if " " in date_to else f"{date_to} 23:59:59")
    clause = " AND ".join(where)
    total = conn.execute(
        f"SELECT COUNT(*) AS n, COALESCE(SUM(t.amount_paise), 0) AS total_paise "
        f"FROM bix_history_txns t WHERE {clause}",
        args,
    ).fetchone()
    rows = conn.execute(
        f"""
        SELECT t.*, c.name AS bix_name, c.phone AS bix_phone,
               c.platform_customer_id, p.name AS customer_name, p.code AS customer_code
        FROM bix_history_txns t
        JOIN bix_history_customers c ON c.bix_customer_id = t.bix_customer_id
        LEFT JOIN customers p ON p.id = c.platform_customer_id
        WHERE {clause}
        ORDER BY t.occurred_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
        [*args, limit, offset],
    ).fetchall()
    return {
        "rows": rows,
        "count": total["n"],
        "total_paise": total["total_paise"],
    }


def unmatched_customers(conn: sqlite3.Connection, limit: int = 40) -> list:
    return conn.execute(
        "SELECT * FROM bix_history_customers WHERE platform_customer_id IS NULL "
        "ORDER BY name LIMIT ?",
        (limit,),
    ).fetchall()


def rematch(conn: sqlite3.Connection) -> dict:
    """Link archive customers to platform households.

    Prefer Bix customer id / household code so last Bix due is the same person
    as the Customer Export align. Unique phone is only a fallback, and never
    overrides a code match (shared mobiles used to attach the wrong statement).
    """
    from . import bix_sync

    code_to_platform: dict[str, list[int]] = {}
    primary_to_platform: dict[str, list[int]] = {}
    alt_to_platform: dict[str, list[int]] = {}
    for row in conn.execute("SELECT id, code, phone, alt_phone FROM customers"):
        if not bix_sync._hathway_ok(conn, int(row["id"])):
            continue
        cid = int(row["id"])
        code = (row["code"] or "").strip().upper()
        if code:
            code_to_platform.setdefault(code, []).append(cid)
        primary = norm_phone(row["phone"] or "")
        alt = norm_phone(row["alt_phone"] or "")
        if primary:
            primary_to_platform.setdefault(primary, [])
            if cid not in primary_to_platform[primary]:
                primary_to_platform[primary].append(cid)
        if alt and alt != primary:
            alt_to_platform.setdefault(alt, [])
            if cid not in alt_to_platform[alt]:
                alt_to_platform[alt].append(cid)

    history_rows = conn.execute(
        "SELECT bix_customer_id, name, phone FROM bix_history_customers"
    ).fetchall()

    matched = 0
    ambiguous = 0
    taken_platform: set[int] = set()
    taken_bix: set[str] = set()

    def _claim(bix_id: str, platform_id: int, method: str) -> bool:
        nonlocal matched
        if bix_id in taken_bix or platform_id in taken_platform:
            return False
        conn.execute(
            "UPDATE bix_history_customers SET platform_customer_id = ?, match_method = ? "
            "WHERE bix_customer_id = ?",
            (platform_id, method, bix_id),
        )
        taken_bix.add(bix_id)
        taken_platform.add(platform_id)
        matched += 1
        return True

    def _unique_platform(code: str) -> int | None:
        ids = code_to_platform.get((code or "").strip().upper()) or []
        if len(ids) == 1:
            return ids[0]
        return None

    conn.execute("UPDATE bix_history_customers SET platform_customer_id = NULL, match_method = ''")

    for row in history_rows:
        bix_id = str(row["bix_customer_id"] or "").strip()
        if not bix_id:
            continue
        hit = _unique_platform(bix_id)
        if hit is not None:
            _claim(bix_id, hit, "id")

    for row in history_rows:
        bix_id = str(row["bix_customer_id"] or "").strip()
        if not bix_id or bix_id in taken_bix:
            continue
        codes = bix_sync._extract_codes(row["name"] or "")
        for code in codes:
            if code.upper() == bix_id.upper():
                continue
            hit = _unique_platform(code)
            if hit is None:
                continue
            if _claim(bix_id, hit, "code"):
                break

    phone_to_bix: dict[str, list[str]] = {}
    for row in history_rows:
        bix_id = str(row["bix_customer_id"] or "").strip()
        if not bix_id or bix_id in taken_bix:
            continue
        phone = norm_phone(row["phone"] or "")
        if phone:
            phone_to_bix.setdefault(phone, []).append(bix_id)

    for phone, bix_ids in phone_to_bix.items():
        unused = [bid for bid in bix_ids if bid not in taken_bix]
        if len(unused) != 1:
            if unused:
                ambiguous += 1
            continue
        platform_ids = [cid for cid in (primary_to_platform.get(phone) or []) if cid not in taken_platform]
        method = "phone"
        if len(platform_ids) != 1:
            platform_ids = [cid for cid in (alt_to_platform.get(phone) or []) if cid not in taken_platform]
            method = "alt_phone"
        if len(platform_ids) != 1:
            ambiguous += 1
            continue
        _claim(unused[0], platform_ids[0], method)

    return {"matched": matched, "ambiguous": ambiguous}


def import_archive(conn: sqlite3.Connection, path: Path, *, actor: str = "") -> dict:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Bix history file not found: {path}")

    src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "balance_history" not in tables:
            raise ValueError("That file has no balance_history table.")
        hist_cols = {row[1] for row in src.execute("PRAGMA table_info(balance_history)")}
        needed = {"customer_id", "date", "bill_name", "txn_amount", "balance"}
        missing = needed - hist_cols
        if missing:
            raise ValueError(f"balance_history is missing columns: {', '.join(sorted(missing))}")
        has_txn_id = "txn_id" in hist_cols

        customers_seen = _upsert_archive_customers(conn, src, tables)
        txns_seen, txns_new, touched = _copy_txns(conn, src, has_txn_id=has_txn_id)
    finally:
        src.close()

    _refresh_lasts(conn, touched)
    match = rematch(conn)
    unmatched = conn.execute(
        "SELECT COUNT(*) AS n FROM bix_history_customers WHERE platform_customer_id IS NULL"
    ).fetchone()["n"]
    stamp = now_iso()
    conn.execute(
        "INSERT INTO bix_history_imports("
        "source, imported_by, imported_at, customers_seen, txns_seen, txns_new, matched, unmatched) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(path),
            actor,
            stamp,
            customers_seen,
            txns_seen,
            txns_new,
            match["matched"],
            unmatched,
        ),
    )
    try:
        from .db import set_setting

        set_setting(conn, "bix_history_last_archive_mtime", str(path.stat().st_mtime))
    except OSError:
        pass
    return {
        "customers_seen": customers_seen,
        "txns_seen": txns_seen,
        "txns_new": txns_new,
        "matched": match["matched"],
        "unmatched": unmatched,
        "ambiguous": match["ambiguous"],
    }


def _upsert_archive_customers(conn: sqlite3.Connection, src: sqlite3.Connection, tables: set[str]) -> int:
    stamp = now_iso()
    if "customers" in tables:
        rows = src.execute(
            "SELECT customer_id, customer_name, phone, status FROM customers"
        ).fetchall()
        payloads = [
            (
                str(row["customer_id"] or "").strip(),
                (row["customer_name"] or "").strip(),
                (row["phone"] or "").strip(),
                (row["status"] or "").strip(),
                stamp,
            )
            for row in rows
            if str(row["customer_id"] or "").strip()
        ]
    else:
        rows = src.execute(
            "SELECT customer_id, MAX(customer_name) AS customer_name "
            "FROM balance_history GROUP BY customer_id"
            if "customer_name" in {r[1] for r in src.execute("PRAGMA table_info(balance_history)")}
            else "SELECT DISTINCT customer_id FROM balance_history"
        ).fetchall()
        payloads = []
        for row in rows:
            bid = str(row["customer_id"] or "").strip()
            if not bid:
                continue
            name = (row["customer_name"] if "customer_name" in row.keys() else "") or ""
            payloads.append((bid, name.strip(), "", "", stamp))

    conn.executemany(
        """
        INSERT INTO bix_history_customers(
            bix_customer_id, name, phone, status, updated_at)
        VALUES(?, ?, ?, ?, ?)
        ON CONFLICT(bix_customer_id) DO UPDATE SET
            name = excluded.name,
            phone = excluded.phone,
            status = excluded.status,
            updated_at = excluded.updated_at
        """,
        payloads,
    )
    return len(payloads)


def _copy_txns(conn: sqlite3.Connection, src: sqlite3.Connection, *, has_txn_id: bool) -> tuple[int, int, set[str]]:
    select = "SELECT customer_id, date, bill_name, txn_amount, balance"
    if has_txn_id:
        select += ", txn_id"
    select += " FROM balance_history"
    seen = 0
    before_count = conn.execute("SELECT COUNT(*) AS n FROM bix_history_txns").fetchone()["n"]
    touched: set[str] = set()
    batch: list[tuple] = []

    def flush() -> None:
        if not batch:
            return
        conn.executemany(
            """
            INSERT OR IGNORE INTO bix_history_txns(
                row_key, bix_customer_id, occurred_at, label, kind, amount_paise, balance_paise)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        batch.clear()

    for row in src.execute(select):
        bid = str(row["customer_id"] or "").strip()
        if not bid:
            continue
        label = (row["bill_name"] or "").strip() or "Bix entry"
        occurred = (row["date"] or "").strip()
        amount_paise = to_paise(row["txn_amount"])
        balance_paise = to_paise(row["balance"])
        if has_txn_id and row["txn_id"]:
            row_key = f"txn:{row['txn_id']}"
        else:
            raw = f"{bid}|{occurred}|{label}|{amount_paise}|{balance_paise}"
            row_key = hashlib.sha256(raw.encode()).hexdigest()
        batch.append(
            (
                row_key,
                bid,
                occurred,
                label,
                classify_label(label),
                amount_paise,
                balance_paise,
            )
        )
        touched.add(bid)
        seen += 1
        if len(batch) >= 500:
            flush()
    flush()
    after_count = conn.execute("SELECT COUNT(*) AS n FROM bix_history_txns").fetchone()["n"]
    return seen, after_count - before_count, touched


def _refresh_lasts(conn: sqlite3.Connection, bix_ids: set[str]) -> None:
    stamp = now_iso()
    for bid in bix_ids:
        row = conn.execute(
            "SELECT occurred_at, balance_paise FROM bix_history_txns "
            "WHERE bix_customer_id = ? ORDER BY occurred_at DESC, id DESC LIMIT 1",
            (bid,),
        ).fetchone()
        if row is None:
            continue
        conn.execute(
            "UPDATE bix_history_customers SET last_balance_paise = ?, last_txn_at = ?, updated_at = ? "
            "WHERE bix_customer_id = ?",
            (row["balance_paise"], row["occurred_at"], stamp, bid),
        )


def _as_day(stamp: str):
    parsed = parse_datetime((stamp or "").strip())
    return parsed.date() if parsed else None


def _pay_mode(label: str) -> str:
    text = (label or "").lower()
    if "online" in text:
        return "upi"
    return "cash"


def _bill_period(label: str) -> tuple[str, str]:
    match = _BILL_PERIOD.search(label or "")
    if not match:
        return "", ""
    start = parse_date(match.group(1))
    end = parse_date(match.group(2))
    return (fmt_date(start) if start else "", fmt_date(end) if end else "")


def _already_posted(conn: sqlite3.Connection, txn_id: int) -> bool:
    ref = f"{BIX_LEDGER_REF}{txn_id}"
    if conn.execute(
        "SELECT 1 FROM payments WHERE reference = ? LIMIT 1", (ref,)
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM bills WHERE notes LIKE ? LIMIT 1", (f"%{ref}%",)
    ).fetchone():
        return True
    return False


def preview_missing_ledger(conn: sqlite3.Connection, *, since: str | None = None) -> dict:
    """Bix bills/collections with no matching row on this app (last 90 days)."""
    if since:
        start = since
    else:
        lookback = date.today() - timedelta(days=MISSING_LOOKBACK_DAYS)
        start = max(lookback, MISSING_FLOOR).isoformat()
    bix_rows = conn.execute(
        """
        SELECT t.id, t.kind, t.occurred_at, t.amount_paise, t.label, t.balance_paise,
               hc.platform_customer_id, c.name, c.code, c.phone
        FROM bix_history_txns t
        JOIN bix_history_customers hc ON hc.bix_customer_id = t.bix_customer_id
        JOIN customers c ON c.id = hc.platform_customer_id
        WHERE hc.platform_customer_id IS NOT NULL
          AND t.kind IN ('payment', 'bill')
          AND t.occurred_at >= ?
        ORDER BY c.name COLLATE NOCASE, t.occurred_at, t.id
        """,
        (start,),
    ).fetchall()

    plat_pay: dict[int, list[dict]] = defaultdict(list)
    for row in conn.execute(
        """
        SELECT id, customer_id, paid_at, amount_paise, mode, reference
        FROM payments
        WHERE paid_at >= ? AND lower(COALESCE(mode, '')) != 'adjustment'
        """,
        (start,),
    ):
        plat_pay[int(row["customer_id"])].append(dict(row))

    plat_bill: dict[int, list[dict]] = defaultdict(list)
    bill_since = (parse_date(start) or date.today()) - timedelta(days=31)
    for row in conn.execute(
        """
        SELECT id, customer_id, created_at, period_start, total_paise, source, status
        FROM bills
        WHERE created_at >= ? AND status != 'cancelled'
        """,
        (bill_since.isoformat(),),
    ):
        plat_bill[int(row["customer_id"])].append(dict(row))

    used_pay: set[int] = set()
    used_bill: set[int] = set()
    missing: list[dict] = []
    skipped_pay = 0
    skipped_bill = 0
    already = 0

    for row in bix_rows:
        cid = int(row["platform_customer_id"])
        amt = abs(int(row["amount_paise"] or 0))
        when = _as_day(row["occurred_at"])
        if not when or amt <= 0:
            continue
        if _already_posted(conn, int(row["id"])):
            already += 1
            continue
        item = {
            "txn_id": int(row["id"]),
            "kind": row["kind"],
            "occurred_at": row["occurred_at"],
            "amount_paise": amt,
            "label": row["label"] or "",
            "customer_id": cid,
            "name": row["name"] or "",
            "code": row["code"] or "",
            "phone": row["phone"] or "",
        }
        if row["kind"] == "payment":
            found = None
            for pay in plat_pay.get(cid, []):
                if pay["id"] in used_pay:
                    continue
                if str(pay.get("reference") or "").startswith(BIX_LEDGER_REF):
                    continue
                paid_day = _as_day(pay["paid_at"])
                if (
                    paid_day
                    and abs(int(pay["amount_paise"])) == amt
                    and abs((paid_day - when).days) <= PAY_MATCH_DAYS
                ):
                    found = pay
                    break
            if found is None:
                same_day = [
                    pay
                    for pay in plat_pay.get(cid, [])
                    if pay["id"] not in used_pay
                    and not str(pay.get("reference") or "").startswith(BIX_LEDGER_REF)
                    and _as_day(pay["paid_at"]) == when
                ]
                if same_day and sum(abs(int(p["amount_paise"])) for p in same_day) == amt:
                    for pay in same_day:
                        used_pay.add(int(pay["id"]))
                    skipped_pay += 1
                    continue
            if found:
                used_pay.add(int(found["id"]))
                skipped_pay += 1
            else:
                missing.append(item)
            continue

        found = None
        month_billed = False
        for bill in plat_bill.get(cid, []):
            bill_day = _as_day(bill["created_at"]) or _as_day(bill["period_start"] or "")
            if not bill_day:
                continue
            if abs((bill_day - when).days) > BILL_MATCH_DAYS:
                continue
            src = (bill.get("source") or "").lower()
            if src in RENEWAL_SOURCES:
                month_billed = True
            if bill["id"] in used_bill:
                continue
            if int(bill["total_paise"] or 0) == amt:
                found = bill
                break
        if found:
            used_bill.add(int(found["id"]))
            skipped_bill += 1
        elif month_billed:
            skipped_bill += 1
        else:
            missing.append(item)

    payments = [row for row in missing if row["kind"] == "payment"]
    bills = [row for row in missing if row["kind"] == "bill"]
    from . import billing

    grouped: dict[int, dict] = {}
    for row in payments:
        cid = int(row["customer_id"])
        item = grouped.get(cid)
        if item is None:
            bix_row = conn.execute(
                "SELECT last_balance_paise FROM bix_history_customers "
                "WHERE platform_customer_id = ? ORDER BY last_txn_at DESC LIMIT 1",
                (cid,),
            ).fetchone()
            plat_due = int(billing.customer_ledger(conn, cid)["net_due_paise"])
            bix_due = int(bix_row["last_balance_paise"] or 0) if bix_row else 0
            item = {
                "customer_id": cid,
                "name": row["name"],
                "code": row["code"],
                "phone": row.get("phone") or "",
                "payments": [],
                "pay_paise": 0,
                "platform_due_paise": plat_due,
                "bix_due_paise": bix_due,
                "due_match": plat_due == bix_due,
            }
            grouped[cid] = item
        item["payments"].append(row)
        item["pay_paise"] += int(row["amount_paise"])
    customers = sorted(grouped.values(), key=lambda row: (row["name"] or "").lower())
    due_ok = [row for row in customers if row["due_match"]]
    due_gap = [row for row in customers if not row["due_match"]]
    return {
        "since": start,
        "missing": missing,
        "payments": payments,
        "bills": bills,
        "customers": customers,
        "due_gap_customers": due_gap,
        "due_ok_customers": due_ok,
        "pay_customers": len(customers),
        "skipped_payments": skipped_pay,
        "skipped_bills": skipped_bill,
        "already_posted": already,
        "pay_paise": sum(row["amount_paise"] for row in payments),
        "bill_paise": sum(row["amount_paise"] for row in bills),
        "gap_pay_paise": sum(row["pay_paise"] for row in due_gap),
    }


def apply_missing_ledger(conn: sqlite3.Connection, *, actor: str = "") -> dict:
    """Post Bix-only bills and collections. Matching platform rows are left alone."""
    from . import billing, bix_sync

    preview = preview_missing_ledger(conn)
    posted_pay = 0
    posted_bill = 0
    posted_pay_paise = 0
    posted_bill_paise = 0
    skipped = 0
    touched: set[int] = set()
    stamp = now_iso()
    for row in preview["missing"]:
        cid = int(row["customer_id"])
        if not bix_sync._hathway_ok(conn, cid):
            skipped += 1
            continue
        if _already_posted(conn, int(row["txn_id"])):
            skipped += 1
            continue
        ref = f"{BIX_LEDGER_REF}{row['txn_id']}"
        amt = int(row["amount_paise"])
        if row["kind"] != "payment":
            continue
        plat_due = int(billing.customer_ledger(conn, cid)["net_due_paise"])
        bix_row = conn.execute(
            "SELECT last_balance_paise FROM bix_history_customers "
            "WHERE platform_customer_id = ? ORDER BY last_txn_at DESC LIMIT 1",
            (cid,),
        ).fetchone()
        bix_due = int(bix_row["last_balance_paise"] or 0) if bix_row else 0
        if plat_due == bix_due:
            skipped += 1
            continue
        billing.record_payment(
            conn,
            customer_id=cid,
            amount_paise=amt,
            mode=_pay_mode(row["label"]),
            reference=ref,
            collected_by="Bix",
            paid_at=(row["occurred_at"] or "")[:19] or stamp,
            notes=f"Bix collection not on platform · {row['label']}",
        )
        posted_pay += 1
        posted_pay_paise += amt
        touched.add(cid)

    for cid in touched:
        billing.reconcile_customer(conn, cid)

    from .db import log_activity

    log_activity(
        conn,
        "bix_history_ledger",
        f"Bix-only collections posted — {posted_pay} on {len(touched)} customer(s). "
        f"Matching platform collections were not copied.",
        actor=actor,
    )
    return {
        "posted_payments": posted_pay,
        "posted_bills": posted_bill,
        "skipped": skipped,
        "customers": len(touched),
        "pay_paise": posted_pay_paise,
        "bill_paise": posted_bill_paise,
    }
