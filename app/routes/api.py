"""JSON API.

Mirrors the web actions so the Telegram bot (or any script) can drive the platform
later without scraping HTML.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import auth, billing, repo
from ..db import connection, log_activity, transaction
from ..money import from_paise, now_iso, to_paise
from ..upstream import jobs as job_queue
from ..upstream.providers import PROVIDER_ACTIONS

router = APIRouter(prefix="/api")


def _require(request: Request, permission: str) -> dict:
    agent = getattr(request.state, "agent", None)
    if not auth.can(agent, permission):
        raise HTTPException(status_code=403, detail="Not allowed")
    return agent or {}


def _rows(rows) -> list[dict]:
    return [dict(row) for row in rows]


def _money(row: dict, *keys: str) -> dict:
    for key in keys:
        if key in row and row[key] is not None:
            row[key.replace("_paise", "_rupees")] = float(from_paise(row[key]))
    return row


# --------------------------------------------------------------------------- #
# Read
# --------------------------------------------------------------------------- #

@router.get("/stats")
def api_stats(request: Request):
    agent = getattr(request.state, "agent", None)
    collector_id = auth.collector_id_for(agent)
    with connection() as conn:
        stats = repo.dashboard_stats(
            conn,
            agent_scope=auth.agent_provider_scope(agent) or "",
            collector_id=collector_id,
        )
        due_scale = auth.showcase_due_scale(conn, agent)
        if due_scale < 1:
            stats = auth.apply_showcase_dues(stats, due_scale)
    stats["by_provider"] = _rows(stats["by_provider"])
    return _money(stats, "outstanding_paise", "collected_today_paise", "collected_month_paise")


@router.get("/customers")
def api_customers(request: Request, q: str = "", provider: str = "", view: str = "", area: str = "", page: int = 1):
    agent = getattr(request.state, "agent", None)
    with connection() as conn:
        result = repo.search_customers(
            conn,
            query=q,
            provider=provider,
            area=area,
            view=view,
            page=page,
            agent_scope=auth.agent_provider_scope(agent) or "",
            hide_owner=bool(auth.collector_id_for(agent)),
        )
    return {
        "total": result["total"],
        "page": result["page"],
        "pages": result["pages"],
        "customers": [_money(dict(r), "outstanding_paise", "collected_paise") for r in result["rows"]],
    }


@router.get("/customers/{customer_id}")
def api_customer(request: Request, customer_id: int):
    agent = getattr(request.state, "agent", None)
    with connection() as conn:
        customer = repo.get_customer(conn, customer_id)
        if customer is None:
            raise HTTPException(status_code=404, detail="Customer not found")
        if not auth.customer_accessible(conn, agent, customer):
            raise HTTPException(status_code=403, detail="Customer outside access")
        payload = {
            "customer": _money(dict(customer), "outstanding_paise", "collected_paise"),
            "ledger": _money(billing.customer_ledger(conn, customer_id),
                             "outstanding_paise", "credit_paise", "net_due_paise", "billed_paise",
                             "collected_paise"),
            "connections": _rows(repo.customer_connections(conn, customer_id)),
            "bills": _rows(repo.customer_bills(conn, customer_id)),
            "payments": _rows(repo.customer_payments(conn, customer_id)),
            "jobs": _rows(repo.customer_jobs(conn, customer_id)),
        }
    return payload


@router.get("/lookup")
def api_lookup(request: Request, q: str):
    """Find a connection by STB number, Railtel login, VC number or phone."""
    agent = _require(request, "customers_view")
    text = (q or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="q is required")
    like = f"%{text}%"
    phone_conds, phone_params = repo.phone_search_or_columns(["c.phone", "c.alt_phone"], text)
    phone_part = "(" + " OR ".join(phone_conds) + ")" if phone_conds else "0"
    scope = auth.agent_provider_scope(agent) or ""
    scope_sql = "AND cn.provider = ? " if scope else ""
    owner_sql = "AND COALESCE(cn.owner_reason, '') = '' " if auth.collector_id_for(agent) else ""
    with connection() as conn:
        rows = conn.execute(
            "SELECT cn.*, c.name AS customer_name, c.code AS customer_code, c.phone, "
            "       p.name AS package_name, p.price_paise AS package_price_paise "
            "FROM connections cn JOIN customers c ON c.id = cn.customer_id "
            "LEFT JOIN packages p ON p.id = cn.package_id "
            f"WHERE (cn.upstream_id LIKE ? OR cn.card_number LIKE ? OR {phone_part} "
            f"   OR c.name LIKE ? OR c.code LIKE ?) {scope_sql}{owner_sql}LIMIT 25",
            [like, like, *phone_params, like, like, *([scope] if scope else [])],
        ).fetchall()
    return {"matches": _rows(rows)}


@router.get("/jobs")
def api_jobs(request: Request, status: str = "", limit: int = 100):
    agent = _require(request, "portal_actions")
    with connection() as conn:
        rows = repo.list_jobs(
            conn, status=status, limit=limit, provider=auth.agent_provider_scope(agent) or ""
        )
    return {"jobs": _rows(rows)}


@router.get("/bills")
def api_bills(request: Request, status: str = "open", limit: int = 100):
    agent = _require(request, "bills")
    with connection() as conn:
        rows = repo.list_bills(
            conn, status=status, limit=limit, provider=auth.agent_provider_scope(agent) or ""
        )
    return {"bills": [_money(dict(r), "total_paise", "paid_paise") for r in rows]}


# --------------------------------------------------------------------------- #
# Write
# --------------------------------------------------------------------------- #

class PaymentIn(BaseModel):
    amount: float = Field(gt=0)
    connection_id: int | None = None
    mode: str = "cash"
    reference: str = ""
    notes: str = ""
    paid_at: str | None = None
    renew: bool = False
    auto_confirm: bool = False
    whatsapp: bool = False


@router.post("/customers/{customer_id}/payments")
def api_record_payment(request: Request, customer_id: int, body: PaymentIn):
    agent = _require(request, "payments")
    if body.renew:
        _require(request, "portal_actions")
    with transaction() as conn:
        exists = conn.execute("SELECT id FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="Customer not found")

        amount_paise = to_paise(body.amount)
        agent_id = int(agent["id"]) if agent.get("id") else None
        dup_since = (datetime.now() - timedelta(seconds=25)).strftime("%Y-%m-%d %H:%M:%S")
        dup = conn.execute(
            "SELECT id, receipt_no FROM payments WHERE customer_id = ? AND amount_paise = ? "
            "AND ifnull(connection_id, 0) = ? AND ifnull(collected_agent_id, 0) = ? "
            "AND created_at >= ? ORDER BY id DESC LIMIT 1",
            (customer_id, amount_paise, body.connection_id or 0, agent_id or 0, dup_since),
        ).fetchone()
        if dup:
            raise HTTPException(
                status_code=409,
                detail=f"Already recorded as {dup['receipt_no']} — not entered twice.",
            )

        payment_id = billing.record_payment(
            conn,
            customer_id=customer_id,
            connection_id=body.connection_id,
            amount_paise=amount_paise,
            mode=body.mode,
            reference=body.reference,
            collected_by=agent.get("name"),
            collected_agent_id=agent_id,
            paid_at=body.paid_at or now_iso(),
            notes=body.notes,
        )
        billing.reconcile_customer(conn, customer_id)
        receipt = conn.execute(
            "SELECT receipt_no FROM payments WHERE id = ?", (payment_id,)
        ).fetchone()["receipt_no"]
        log_activity(conn, "payment_recorded", f"Payment {receipt} received (API)",
                     customer_id=customer_id, connection_id=body.connection_id)

        job_id = None
        if body.renew and body.connection_id:
            try:
                job_id = job_queue.enqueue_job(
                    conn,
                    connection_id=body.connection_id,
                    action="renew",
                    payment_id=payment_id,
                    requested_by=auth.job_requested_by(agent),
                    needs_confirmation=not body.auto_confirm,
                )
            except job_queue.RenewNotAllowed as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        ledger = billing.customer_ledger(conn, customer_id)

    wa_url = None
    if body.whatsapp and not job_id:
        if not auth.can(agent, "customer_whatsapp"):
            raise HTTPException(status_code=403, detail="WhatsApp not allowed")
        from ..messaging import payment_received_whatsapp_url

        with connection() as conn:
            cust = repo.get_customer(conn, customer_id)
            provider = None
            if body.connection_id:
                cn = conn.execute(
                    "SELECT provider FROM connections WHERE id = ? AND customer_id = ?",
                    (body.connection_id, customer_id),
                ).fetchone()
                provider = cn["provider"] if cn else None
        if cust is not None:
            wa_url = payment_received_whatsapp_url(
                cust["name"],
                cust["phone"],
                provider,
                providers_csv=None if provider else (cust["providers"] or None),
                amount_paise=to_paise(body.amount),
                remaining_paise=int(ledger["net_due_paise"] or 0),
                renew_queued=False,
            )

    return {
        "payment_id": payment_id,
        "receipt_no": receipt,
        "job_id": job_id,
        "ledger": _money(ledger, "outstanding_paise", "credit_paise", "net_due_paise"),
        "whatsapp_url": wa_url,
    }


class JobIn(BaseModel):
    action: str
    auto_confirm: bool = False


@router.post("/connections/{connection_id}/jobs")
def api_create_job(request: Request, connection_id: int, body: JobIn):
    _require(request, "portal_actions")
    with transaction() as conn:
        row = conn.execute(
            "SELECT provider FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        if body.action not in PROVIDER_ACTIONS.get(row["provider"], ()):
            raise HTTPException(
                status_code=400,
                detail=f"{row['provider']} does not support action '{body.action}'",
            )
        if body.action == "change_package":
            raise HTTPException(
                status_code=400,
                detail="Choose the new GTPL package on the customer page.",
            )
        needs = (not body.auto_confirm) and row["provider"] not in ("iptv", "ott")
        try:
            job_id = job_queue.enqueue_job(
                conn,
                connection_id=connection_id,
                action=body.action,
                requested_by=auth.job_requested_by(getattr(request.state, "agent", None)),
                needs_confirmation=needs,
            )
        except job_queue.RenewNotAllowed as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job_id": job_id, "status": "awaiting_confirm" if needs else "queued"}


@router.get("/jobs/{job_id}")
def api_job_status(request: Request, job_id: int):
    agent = _require(request, "portal_actions")
    from ..messaging import (
        payment_and_renewed_whatsapp_url,
        payment_received_whatsapp_url,
        renewed_whatsapp_url,
    )
    from ..whatsapp_notify import pending_wa_confirm_id_for_job

    with connection() as conn:
        job = repo.get_job(conn, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        customer = None
        if job.get("customer_id"):
            customer = repo.get_customer(conn, int(job["customer_id"]))
            if customer is not None and not auth.customer_accessible(conn, agent, customer):
                raise HTTPException(status_code=403, detail="Customer outside access")
        collect_later = bool(job.get("collect_later"))
        payment_id = job.get("payment_id")
        wa_mode = (job.get("wa_mode") or "").strip().lower()
        phone_wa = collect_later or (
            bool(payment_id) and wa_mode in {"", "phone"}
        )
        wa_url = ""
        wa_confirm_id = None
        status = job.get("status") or ""
        if (
            phone_wa
            and status in {"done", "failed", "cancelled"}
            and (job.get("action") or "") in ("renew", "activate")
            and auth.is_admin(agent)
            and auth.can(agent, "customer_whatsapp")
            and customer is not None
        ):
            if payment_id and status == "done":
                amount = None
                pay = conn.execute(
                    "SELECT amount_paise FROM payments WHERE id = ?",
                    (int(payment_id),),
                ).fetchone()
                if pay is not None:
                    amount = int(pay["amount_paise"] or 0)
                wa_url = (
                    payment_and_renewed_whatsapp_url(
                        customer["name"],
                        customer["phone"],
                        job.get("provider"),
                        amount_paise=amount,
                    )
                    or ""
                )
            elif payment_id and status in {"failed", "cancelled"}:
                amount = None
                pay = conn.execute(
                    "SELECT amount_paise FROM payments WHERE id = ?",
                    (int(payment_id),),
                ).fetchone()
                if pay is not None:
                    amount = int(pay["amount_paise"] or 0)
                wa_url = (
                    payment_received_whatsapp_url(
                        customer["name"],
                        customer["phone"],
                        job.get("provider"),
                        amount_paise=amount,
                    )
                    or ""
                )
            elif collect_later and status == "done":
                wa_url = (
                    renewed_whatsapp_url(
                        customer["name"],
                        customer["phone"],
                        job.get("provider"),
                        connection_id=job.get("connection_id"),
                        upstream_id=job.get("upstream_id"),
                    )
                    or ""
                )
            wa_confirm_id = pending_wa_confirm_id_for_job(conn, job_id)
    return {
        "job_id": job_id,
        "status": job.get("status") or "",
        "action": job.get("action") or "",
        "collect_later": collect_later,
        "payment_id": payment_id,
        "wa_mode": wa_mode,
        "customer_id": job.get("customer_id"),
        "error": job.get("error") or "",
        "wa_url": wa_url,
        "wa_confirm_id": wa_confirm_id,
    }


@router.post("/jobs/{job_id}/renewed-whatsapp-opened")
def api_renewed_whatsapp_opened(request: Request, job_id: int):
    agent = _require(request, "customer_whatsapp")
    from ..whatsapp_notify import mark_wa_confirm, pending_wa_confirm_id_for_job

    if not auth.is_admin(agent):
        raise HTTPException(status_code=403, detail="Not allowed")
    with transaction() as conn:
        item_id = pending_wa_confirm_id_for_job(conn, job_id)
        if item_id:
            mark_wa_confirm(conn, item_id, "phone")
    return {"ok": True, "job_id": job_id}


@router.post("/jobs/{job_id}/otp")
async def api_submit_otp(request: Request, job_id: int):
    _require(request, "portal_actions")
    body = await request.json()
    code = str((body or {}).get("otp") or (body or {}).get("code") or "")
    with transaction() as conn:
        if not job_queue.submit_otp(conn, job_id, code):
            raise HTTPException(
                status_code=409,
                detail="OTP must be 6 digits and the job must be waiting for it",
            )
    return {"job_id": job_id, "status": "running"}


@router.post("/jobs/{job_id}/confirm")
def api_confirm_job(request: Request, job_id: int):
    _require(request, "portal_actions")
    with transaction() as conn:
        if not job_queue.confirm_job(conn, job_id):
            raise HTTPException(status_code=409, detail="Job is not awaiting confirmation")
    return {"job_id": job_id, "status": "queued"}


@router.post("/jobs/{job_id}/cancel")
def api_cancel_job(request: Request, job_id: int):
    _require(request, "portal_actions")
    with transaction() as conn:
        if not job_queue.cancel_job(conn, job_id):
            raise HTTPException(status_code=409, detail="Job cannot be cancelled now")
    return {"job_id": job_id, "status": "cancelled"}


@router.post("/jobs/{job_id}/retry")
def api_retry_job(request: Request, job_id: int):
    _require(request, "portal_actions")
    with transaction() as conn:
        if not job_queue.retry_job(conn, job_id):
            raise HTTPException(status_code=409, detail="Job cannot be retried now")
    return {"job_id": job_id, "status": "queued"}


@router.post("/bills/run-checker")
def api_run_bill_checker(request: Request):
    _require(request, "bills")
    with transaction() as conn:
        summary = billing.run_bill_checker(conn)
    return summary
