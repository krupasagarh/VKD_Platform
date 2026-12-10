"""Auto-renew Hathway connections that already have advance credit.

After expiry (from midnight onward), eligible boxes are queued as renew jobs with
no human confirm. On success the existing renewed WhatsApp path runs.
"""
from __future__ import annotations

import json
import logging
import threading

from .db import connection, log_activity, transaction
from .money import add_days, today
from .upstream import jobs as job_queue

log = logging.getLogger("vk_platform.advance_auto_renew")

REQUESTED_BY = "advance-auto"
# How far back an expired-but-still-unrenewed advance can be picked up.
LOOKBACK_DAYS = 3
# Poll often enough that soon after midnight jobs appear.
_POLL_SECONDS = 60
# After a failed auto-renew, wait before retrying the same connection.
_FAIL_BACKOFF_MINUTES = 45

_scheduler_thread: threading.Thread | None = None
_stop_event = threading.Event()


def eligible_advance_renewals(conn, *, limit: int = 100) -> list:
    """Hathway connections expired (today back LOOKBACK_DAYS) with unspent advance."""
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL, _CUSTOMER_CREDIT_SQL

    ref = today()
    start = add_days(ref, -LOOKBACK_DAYS).strftime("%Y-%m-%d")
    end = ref.strftime("%Y-%m-%d")
    return conn.execute(
        "SELECT cn.id AS connection_id, cn.customer_id, cn.provider, cn.upstream_id, "
        f"       ({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry, "
        "       COALESCE(p.price_paise, 0) AS package_price_paise, "
        "       COALESCE(p.name, cn.upstream_plan_name, '') AS package_name, "
        "       c.name AS customer_name, c.phone, "
        f"      {_CUSTOMER_CREDIT_SQL} AS credit_paise "
        "FROM connections cn "
        "JOIN customers c ON c.id = cn.customer_id "
        "LEFT JOIN packages p ON p.id = cn.package_id "
        "WHERE cn.provider = 'hathway' "
        "  AND COALESCE(cn.free_reason, '') = '' "
        "  AND lower(COALESCE(cn.status, '')) NOT IN ('terminated', 'inactive') "
        f" AND ({CONNECTION_EFFECTIVE_EXPIRY_SQL}) BETWEEN ? AND ? "
        f" AND {_CUSTOMER_CREDIT_SQL} > 0 "
        # Enough advance to cover the catalog plan (skip shortfalls).
        "  AND ("
        "        COALESCE(p.price_paise, 0) <= 0 "
        f"     OR {_CUSTOMER_CREDIT_SQL} >= COALESCE(p.price_paise, 0)"
        "      ) "
        "  AND NOT EXISTS ("
        "        SELECT 1 FROM upstream_jobs j "
        "        WHERE j.connection_id = cn.id AND j.action = 'renew' "
        "          AND j.status IN ('awaiting_confirm', 'queued', 'running', 'awaiting_otp')"
        "      ) "
        "  AND NOT EXISTS ("
        "        SELECT 1 FROM upstream_jobs j "
        "        WHERE j.connection_id = cn.id AND j.action = 'renew' "
        "          AND j.requested_by = ? AND j.status = 'done' "
        f"         AND date(substr(COALESCE(j.completed_at, j.updated_at), 1, 10)) >= "
        f"             date({CONNECTION_EFFECTIVE_EXPIRY_SQL})"
        "      ) "
        "  AND NOT EXISTS ("
        "        SELECT 1 FROM upstream_jobs j "
        "        WHERE j.connection_id = cn.id AND j.action = 'renew' "
        "          AND j.requested_by = ? AND j.status = 'failed' "
        "          AND datetime(COALESCE(j.completed_at, j.updated_at)) > datetime('now', ?)"
        "      ) "
        f"ORDER BY ({CONNECTION_EFFECTIVE_EXPIRY_SQL}), c.name COLLATE NOCASE "
        "LIMIT ?",
        (
            start,
            end,
            REQUESTED_BY,
            REQUESTED_BY,
            f"-{_FAIL_BACKOFF_MINUTES} minutes",
            limit,
        ),
    ).fetchall()


def list_advance_auto_renewals(
    conn,
    *,
    since: str = "",
    until: str = "",
    limit: int = 200,
) -> list:
    """Recent advance-auto renew jobs for the ops list."""
    clauses = ["j.requested_by = ?", "j.action = 'renew'"]
    params: list = [REQUESTED_BY]
    if since:
        clauses.append("substr(COALESCE(j.completed_at, j.created_at), 1, 10) >= ?")
        params.append(since[:10])
    if until:
        clauses.append("substr(COALESCE(j.completed_at, j.created_at), 1, 10) <= ?")
        params.append(until[:10])
    params.append(limit)
    return conn.execute(
        "SELECT j.id, j.status, j.error, j.created_at, j.started_at, j.completed_at, "
        "       j.connection_id, j.customer_id, j.provider, "
        "       c.name AS customer_name, c.phone, cn.upstream_id "
        "FROM upstream_jobs j "
        "JOIN customers c ON c.id = j.customer_id "
        "LEFT JOIN connections cn ON cn.id = j.connection_id "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY COALESCE(j.completed_at, j.created_at) DESC, j.id DESC "
        "LIMIT ?",
        params,
    ).fetchall()


def advance_auto_renew_stats(conn) -> dict:
    """Counts for home / menu badges."""
    today_s = today().strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT "
        "  SUM(CASE WHEN j.status = 'done' AND substr(COALESCE(j.completed_at, ''), 1, 10) = ? THEN 1 ELSE 0 END) AS done_today, "
        "  SUM(CASE WHEN j.status = 'failed' AND substr(COALESCE(j.completed_at, j.updated_at), 1, 10) = ? THEN 1 ELSE 0 END) AS failed_today, "
        "  SUM(CASE WHEN j.status IN ('queued', 'running') THEN 1 ELSE 0 END) AS in_flight "
        "FROM upstream_jobs j "
        "WHERE j.requested_by = ? AND j.action = 'renew'",
        (today_s, today_s, REQUESTED_BY),
    ).fetchone()
    pending = eligible_advance_renewals(conn, limit=500)
    return {
        "done_today": int((row["done_today"] if row else 0) or 0),
        "failed_today": int((row["failed_today"] if row else 0) or 0),
        "in_flight": int((row["in_flight"] if row else 0) or 0),
        "pending": len(pending),
    }


def run_once(*, limit: int = 40) -> dict:
    """Enqueue auto renews for eligible advance-paid Hathway connections."""
    queued = 0
    skipped = 0
    errors: list[str] = []
    with connection() as conn:
        rows = [dict(r) for r in eligible_advance_renewals(conn, limit=limit)]
    for row in rows:
        cid = int(row["connection_id"])
        try:
            with transaction() as conn:
                open_job = conn.execute(
                    "SELECT id FROM upstream_jobs WHERE connection_id = ? AND action = 'renew' "
                    "AND status IN ('awaiting_confirm', 'queued', 'running', 'awaiting_otp') "
                    "LIMIT 1",
                    (cid,),
                ).fetchone()
                if open_job:
                    skipped += 1
                    continue
                job_id = job_queue.enqueue_job(
                    conn,
                    connection_id=cid,
                    action="renew",
                    requested_by=REQUESTED_BY,
                    needs_confirmation=False,
                    priority=job_queue.PRIORITY_INTERACTIVE,
                    quiet=True,
                )
                log_activity(
                    conn,
                    "advance_auto_renew_queued",
                    f"Advance auto-renew queued for {row.get('customer_name') or 'customer'}",
                    actor=REQUESTED_BY,
                    customer_id=int(row["customer_id"]),
                    connection_id=cid,
                    meta_json=json.dumps(
                        {
                            "job_id": job_id,
                            "credit_paise": int(row.get("credit_paise") or 0),
                            "effective_expiry": row.get("effective_expiry"),
                        }
                    ),
                )
            queued += 1
            log.info(
                "Advance auto-renew queued connection=%s customer=%s",
                cid,
                row["customer_id"],
            )
        except job_queue.RenewNotAllowed as exc:
            skipped += 1
            errors.append(f"{cid}: {exc}")
        except Exception as exc:  # noqa: BLE001
            log.exception("Advance auto-renew enqueue failed for connection %s", cid)
            errors.append(f"{cid}: {exc}")
    return {"queued": queued, "skipped": skipped, "errors": errors, "seen": len(rows)}


def _loop() -> None:
    log.info("Advance auto-renew scanner started (every %ss)", _POLL_SECONDS)
    _stop_event.wait(15)
    while not _stop_event.is_set():
        try:
            result = run_once()
            if result.get("queued"):
                log.info("Advance auto-renew: %s", result)
        except Exception:  # noqa: BLE001
            log.exception("Advance auto-renew scan failed")
        _stop_event.wait(_POLL_SECONDS)
    log.info("Advance auto-renew scanner stopped")


def start_scheduler() -> None:
    global _scheduler_thread
    if _scheduler_thread and _scheduler_thread.is_alive():
        return
    _stop_event.clear()
    _scheduler_thread = threading.Thread(
        target=_loop, name="advance-auto-renew", daemon=True
    )
    _scheduler_thread.start()


def stop_scheduler() -> None:
    _stop_event.set()
    thread = _scheduler_thread
    if thread and thread.is_alive():
        thread.join(timeout=5)
