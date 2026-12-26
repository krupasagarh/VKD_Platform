"""Mobile v2 UI — parallel to classic server-rendered pages."""
from __future__ import annotations

import json
import time
from urllib.parse import quote

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import auth, field, repo, settlements
from ..config import settings
from ..db import connection, log_activity, transaction
from ..money import fmt_rupees, today
from ..upstream import jobs as job_queue
from ..provider_modules import filter_providers
from ..upstream.providers import PROVIDERS
from .pages import _forbid_settlement, _list_qs, _redirect, _render, _settlement_agent_id, railtel_check_context
from .pay_portal import pay_admin_context

router = APIRouter(prefix="/v2", redirect_slashes=True)

UI_COOKIE = "vk_ui"
UI_COOKIE_MAX_AGE = 60 * 60 * 24 * 365
_COMPLAINTS_SEEN: dict[int, float] = {}


def _render_v2(request: Request, template: str, **context) -> HTMLResponse:
    return _render(request, f"v2/{template}", **context)


@router.get("/switch")
def switch_to_v2(request: Request):
    """Open the mobile v2 home screen."""
    response = RedirectResponse("/v2/", status_code=303)
    response.set_cookie(
        UI_COOKIE, "v2", max_age=UI_COOKIE_MAX_AGE, httponly=False, samesite="lax", path="/",
    )
    return response


@router.get("/classic")
def switch_to_classic(request: Request):
    """Return to classic desktop UI."""
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(UI_COOKIE, path="/")
    response.set_cookie(UI_COOKIE, "", max_age=0, path="/", samesite="lax")
    return response


@router.get("/", response_class=HTMLResponse)
def v2_home(request: Request):
    fixed = auth.agent_provider_scope(request.state.agent)
    collector_id = auth.collector_id_for(request.state.agent)
    with connection() as conn:
        stats = repo.dashboard_stats(
            conn, agent_scope=fixed or "", collector_id=collector_id
        )
        due_scale = auth.showcase_due_scale(conn, request.state.agent)
        if due_scale < 1:
            stats = auth.apply_showcase_dues(stats, due_scale)
        collector_stats = (
            repo.agent_collection_stats(conn, collector_id) if collector_id else None
        )
        advance_paid = repo.advance_paid_expired_stats(
            conn, provider=fixed or "", hide_owner=bool(collector_id)
        )
        from ..advance_auto_renew import advance_auto_renew_stats

        advance_auto = advance_auto_renew_stats(conn)
        expired_all = repo.expiry_window_stats(
            conn, when="all", provider=fixed or "", collector_id=collector_id
        )
        is_owner = (request.state.agent or {}).get("role") == "admin"
        free_month = 0
        if is_owner:
            since, until = repo.followup_period_bounds("month")
            free_month = len(repo.free_renewals(conn, since=since, until=until))
        complaint_stats = repo.complaint_home_stats(conn, request.state.agent)
        wa_confirms = 0
        expiry_reminders = 0
        if is_owner:
            from ..whatsapp_notify import pending_wa_confirm_count
            from ..expiry_reminders import pending_count as expiry_reminder_count

            wa_confirms = pending_wa_confirm_count(conn)
            expiry_reminders = expiry_reminder_count(conn)
    stats = dict(stats)
    stats["advance_paid"] = advance_paid
    stats["advance_auto"] = advance_auto
    stats["expired_all"] = expired_all
    stats["show_free_renewals"] = is_owner
    stats["free_renewals_month"] = free_month
    stats["complaints"] = complaint_stats
    stats["wa_confirms"] = wa_confirms
    stats["expiry_reminders"] = expiry_reminders
    if is_owner and (request.state.agent or {}).get("id"):
        aid = int(request.state.agent["id"])
        last = _COMPLAINTS_SEEN.get(aid, 0)
        now = time.monotonic()
        if now - last > 45:
            _COMPLAINTS_SEEN[aid] = now
            with transaction() as write:
                repo.mark_complaints_seen(write, aid)

    return _render_v2(
        request,
        "home.html",
        stats=stats,
        fixed_provider=fixed,
        collector_stats=collector_stats,
        hide_collection=bool(collector_stats),
    )


@router.get("/customers", response_class=HTMLResponse)
def v2_customers(request: Request):
    if not (
        auth.can(request.state.agent, "customers_view")
        or auth.can(request.state.agent, "payments")
    ):
        return RedirectResponse("/", status_code=303)

    params = request.query_params
    q = params.get("q", "")
    view = params.get("view", "")
    if (q or "").strip() and view in ("expired", "expiring"):
        view = ""
    provider = auth.scoped_provider(request.state.agent, params.get("provider", ""))
    area = params.get("area", "")
    status = params.get("status", "")
    railtel_account = params.get("railtel_account", "")
    fixed = auth.agent_provider_scope(request.state.agent)

    with connection() as conn:
        result = repo.search_customers(
            conn,
            query=q,
            provider=provider,
            status=status,
            area=area,
            view=view,
            railtel_account=railtel_account,
            page=int(params.get("page", 1) or 1),
            agent_scope=auth.agent_provider_scope(request.state.agent) or "",
            collector_id=auth.area_limit_id(request.state.agent),
            hide_owner=bool(auth.collector_id_for(request.state.agent)),
        )
        due_scale = auth.showcase_due_scale(conn, request.state.agent)
        if due_scale < 1:
            scaled_rows = []
            for row in result["rows"]:
                item = dict(row)
                item["outstanding_paise"] = auth.scale_due_paise(
                    item.get("outstanding_paise"), due_scale
                )
                scaled_rows.append(item)
            result = {**result, "rows": scaled_rows}
        areas = repo.list_area_options(conn)
        if auth.area_limit_id(request.state.agent):
            allowed = {a.lower() for a in repo.list_agent_areas(conn, int(request.state.agent["id"]))}
            areas = [a for a in areas if a.lower() in allowed]

    filter_q = _list_qs(q=q, provider=provider, status=status, area=area, railtel_account=railtel_account)
    dealer_filter_q = _list_qs(q=q, provider=provider, status=status, area=area)
    list_next = "/v2/customers"
    list_bits = []
    if view:
        list_bits.append(f"view={view}")
    if filter_q:
        list_bits.append(filter_q)
    if list_bits:
        list_next += "?" + "&".join(list_bits)

    return _render_v2(
        request,
        "customers.html",
        result=result,
        q=q,
        view=view,
        provider=provider,
        area=area,
        status=status,
        filter_q=filter_q,
        dealer_filter_q=dealer_filter_q,
        railtel_account=railtel_account,
        providers=filter_providers(),
        areas=areas,
        none_area=repo.NONE_AREA,
        list_next=list_next,
        fixed_provider=auth.agent_provider_scope(request.state.agent),
    )


@router.get("/collect-cash", response_class=HTMLResponse)
def v2_collect_cash(request: Request):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    today_s = today().strftime("%Y-%m-%d")
    return _render_v2(
        request,
        "collect_cash.html",
        settled_on=today_s,
        period_from=today_s,
        period_to=today_s,
        selected_agent_id=int((request.state.agent or {}).get("id") or 0),
    )


@router.post("/collect-cash")
async def v2_collect_cash_save(request: Request):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    form = await request.form()
    try:
        payload = settlements.parse_form(form)
    except settlements.SettlementError as exc:
        return _redirect("/v2/collect-cash", flash=str(exc), level="err")
    agent_id = _settlement_agent_id(request, str(form.get("agent_id") or ""))
    if not agent_id or not field.can_see_agent(viewer, agent_id):
        return auth.redirect_forbidden("You can only record your own cash collection.")
    actor = viewer.get("name") or ""
    lines = payload.get("lines") or []
    cash_lines = [ln for ln in lines if ln.get("kind") == settlements.LINE_CUSTOMER_CASH]
    if not cash_lines:
        return _redirect("/v2/collect-cash", flash="Search and pick the customer, then enter the amount.", level="err")
    try:
        with transaction() as conn:
            sid = settlements.save(conn, agent_id=agent_id, payload=payload, actor=actor)
            log_activity(
                conn,
                "agent_settlement",
                f"{actor} recorded cash collect #{sid}",
                actor=actor,
                meta_json=json.dumps({"settlement_id": sid, "agent_id": agent_id, "cash": True}),
            )
    except settlements.SettlementError as exc:
        return _redirect("/v2/collect-cash", flash=str(exc), level="err")
    first = cash_lines[0]
    amount = fmt_rupees(int(first.get("amount_paise") or 0))
    name = first.get("customer_name") or "customer"
    extra = f" and {len(cash_lines) - 1} more" if len(cash_lines) > 1 else ""
    return _redirect(
        "/v2/collect-cash",
        flash=f"Recorded ₹{amount} from {name}{extra}.",
    )


@router.get("/menu", response_class=HTMLResponse)
def v2_menu(request: Request):
    return _render_v2(request, "menu.html")


@router.get("/pay-qr", response_class=HTMLResponse)
def v2_pay_qr(request: Request):
    if not auth.can(request.state.agent, "payments"):
        return auth.redirect_forbidden("Payments access is required for Pay QR.")
    ctx = pay_admin_context(request)
    return _render_v2(
        request,
        "pay_qr.html",
        active="pay_qr",
        **ctx,
    )


@router.get("/expired-yesterday", response_class=HTMLResponse)
def v2_expired_yesterday(request: Request):
    provider = (request.query_params.get("provider") or "").strip().lower()
    target = "/v2/expiring-today?when=1d"
    if provider and provider in PROVIDERS:
        target += f"&provider={provider}"
    return RedirectResponse(target, status_code=303)


@router.get("/expiring-today", response_class=HTMLResponse)
def v2_expiring_today(request: Request):
    if not (
        auth.can(request.state.agent, "customers_view")
        or auth.can(request.state.agent, "payments")
        or auth.can(request.state.agent, "portal_actions")
    ):
        return RedirectResponse("/v2/", status_code=303)

    provider = auth.scoped_provider(request.state.agent, request.query_params.get("provider", ""))
    if provider and provider not in PROVIDERS:
        provider = auth.scoped_provider(request.state.agent, "")
    fixed = auth.agent_provider_scope(request.state.agent)

    when, _window = repo.parse_expiry_when(request.query_params.get("when") or "")
    q = (request.query_params.get("q") or "").strip()
    sort = (request.query_params.get("sort") or "").strip().lower()
    if sort not in ("new", "old") or when == "tonight":
        sort = ""

    if when == "term_month" and fixed == "hathway":
        when = "tonight"
        provider = "hathway"
    elif when == "term_month":
        provider = "railtel"

    collector_id = auth.collector_id_for(request.state.agent)
    with connection() as conn:
        rows = repo.expiry_window_connections(
            conn,
            when=when,
            provider=provider,
            q=q,
            limit=1500 if when == "all" else 500,
            collector_id=collector_id,
            sort=sort,
        )
        stats = repo.expiry_window_stats(
            conn, when=when, provider=provider, collector_id=collector_id
        )
        areas = repo.list_area_options(conn)
        found_customers = []
        if q and not rows:
            found = repo.search_customers(
                conn,
                query=q,
                provider=provider if when != "term_month" else "",
                page=1,
                agent_scope=fixed or "",
                hide_owner=bool(auth.collector_id_for(request.state.agent)),
            )
            found_customers = found.get("rows") or []

    list_next = f"/v2/expiring-today?when={when}"
    if provider:
        list_next += f"&provider={provider}"
    if q:
        list_next += f"&q={quote(q)}"
    if sort:
        list_next += f"&sort={sort}"

    return _render_v2(
        request,
        "expiring_today.html",
        sort=sort,
        rows=rows,
        stats=stats,
        provider=provider,
        providers=filter_providers(),
        areas=areas,
        list_next=list_next,
        when=when,
        when_label=repo.EXPIRY_WHEN_LABELS.get(when, "Expiring tonight"),
        when_choices=repo.EXPIRY_WHEN_WINDOWS,
        fixed_provider=fixed,
        q=q,
        found_customers=found_customers,
    )


@router.get("/api/expiry-verification")
def v2_expiry_verification_api(request: Request):
    """Poll verification badges on expired lists without reloading the page."""
    if not auth.is_authenticated(request):
        return JSONResponse({"ok": False, "error": "not signed in"}, status_code=401)

    raw = (request.query_params.get("ids") or "").strip()
    ids = [int(x) for x in raw.split(",") if x.strip().isdigit()][:100]
    if not ids:
        return JSONResponse({"ok": True, "items": {}})

    with connection() as conn:
        items = repo.connection_verification_status(conn, ids)
    return JSONResponse(
        {
            "ok": True,
            "items": {str(k): v for k, v in items.items()},
            "pending": any(v.get("pending") for v in items.values()),
        }
    )


@router.get("/unpaid-renewals", response_class=HTMLResponse)
def v2_unpaid_renewals(request: Request):
    if not (
        auth.can(request.state.agent, "payments")
        or auth.can(request.state.agent, "customers_view")
    ):
        return RedirectResponse("/v2/", status_code=303)

    params = request.query_params
    period = (params.get("period") or "month").strip().lower()
    provider = auth.scoped_provider(request.state.agent, params.get("provider", ""))
    if provider and provider not in PROVIDERS:
        provider = auth.scoped_provider(request.state.agent, "")
    fixed = auth.agent_provider_scope(request.state.agent)
    since, until = repo.followup_period_bounds(period)
    collector_id = auth.collector_id_for(request.state.agent)

    with connection() as conn:
        rows = repo.list_collect_later(
            conn,
            kind="renew",
            since=since,
            until=until,
            provider=provider,
            limit=500,
            collector_id=collector_id,
        )
        grouped = repo.group_followup_by_customer(rows)
        stats = repo.collect_later_stats(
            conn, kind="renew", since=since, until=until, provider=provider,
            collector_id=collector_id,
        )
        areas = repo.list_area_options(conn)

    qs_bits = [f"period={period}"]
    if provider:
        qs_bits.append(f"provider={provider}")
    list_next = "/v2/unpaid-renewals?" + "&".join(qs_bits)

    return _render_v2(
        request,
        "unpaid_renewals.html",
        grouped=grouped,
        stats=stats,
        period=period,
        provider=provider,
        providers=filter_providers(),
        areas=areas,
        list_next=list_next,
        payment_modes=("cash", "upi", "scanner", "owner_upi", "bank"),
        fixed_provider=fixed,
    )


@router.get("/advance-paid", response_class=HTMLResponse)
def v2_advance_paid(request: Request):
    if not (
        auth.can(request.state.agent, "customers_view")
        or auth.can(request.state.agent, "payments")
        or auth.can(request.state.agent, "portal_actions")
    ):
        return RedirectResponse("/v2/", status_code=303)
    fixed = auth.agent_provider_scope(request.state.agent)
    with connection() as conn:
        rows = repo.advance_paid_expired(
            conn,
            provider=fixed or "",
            hide_owner=bool(auth.collector_id_for(request.state.agent)),
        )
    return _render_v2(request, "advance_paid.html", rows=rows)


@router.get("/advance-renewals", response_class=HTMLResponse)
def v2_advance_renewals(request: Request):
    """Advance-paid Hathway auto-renews: done, failed, in flight, waiting."""
    if not (
        auth.can(request.state.agent, "customers_view")
        or auth.can(request.state.agent, "payments")
        or auth.can(request.state.agent, "portal_actions")
    ):
        return RedirectResponse("/v2/", status_code=303)
    period = (request.query_params.get("period") or "month").strip().lower()
    if period not in ("today", "month", "last", "all"):
        period = "month"
    from ..advance_auto_renew import (
        advance_auto_renew_stats,
        eligible_advance_renewals,
        list_advance_auto_renewals,
        run_once,
    )

    if period == "today":
        from ..money import today as _today

        day = _today().strftime("%Y-%m-%d")
        since, until = day, day
    elif period == "all":
        since, until = "", ""
    else:
        since, until = repo.followup_period_bounds(
            "last" if period == "last" else "month"
        )

    # Manual refresh for admins / portal agents.
    if request.query_params.get("run") == "1" and (
        auth.can(request.state.agent, "portal_actions")
        or (request.state.agent or {}).get("role") == "admin"
    ):
        run_once()
        return RedirectResponse("/v2/advance-renewals?period=" + period, status_code=303)

    with connection() as conn:
        jobs = list_advance_auto_renewals(conn, since=since, until=until)
        pending = eligible_advance_renewals(conn, limit=200)
        stats = advance_auto_renew_stats(conn)
    return _render_v2(
        request,
        "advance_renewals.html",
        jobs=jobs,
        pending=pending,
        stats=stats,
        period=period,
    )


@router.get("/free-renewals", response_class=HTMLResponse)
def v2_free_renewals(request: Request):
    agent = request.state.agent or {}
    if agent.get("role") != "admin":
        return RedirectResponse("/v2/", status_code=303)
    period = (request.query_params.get("period") or "month").strip().lower()
    if period not in ("month", "last", "all"):
        period = "month"
    since, until = repo.followup_period_bounds(period)
    with connection() as conn:
        rows = repo.free_renewals(conn, since=since, until=until)
    return _render_v2(request, "free_renewals.html", rows=rows, period=period)


def _railtel_online_job_row(conn, job_id: int | None = None):
    if job_id:
        return conn.execute(
            "SELECT id, status, error, created_at, completed_at FROM upstream_jobs "
            "WHERE id = ? AND provider = 'railtel' AND action = 'online'",
            (job_id,),
        ).fetchone()
    return conn.execute(
        "SELECT id, status, error, created_at, completed_at FROM upstream_jobs "
        "WHERE provider = 'railtel' AND action = 'online' "
        "AND status IN ('awaiting_confirm', 'queued', 'running') "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()


@router.get("/railtel-online", response_class=HTMLResponse)
def v2_railtel_online(request: Request):
    if not auth.can(request.state.agent, "providers"):
        return RedirectResponse("/v2/", status_code=303)
    if auth.agent_provider_scope(request.state.agent) == "hathway":
        return RedirectResponse("/v2/", status_code=303)

    params = request.query_params
    watch_job = int(params.get("job") or 0) or None
    q = (params.get("q") or "").strip()

    with connection() as conn:
        snapshot = repo.latest_railtel_online(conn)
        open_job = _railtel_online_job_row(conn, watch_job)
        if open_job is None and watch_job:
            open_job = _railtel_online_job_row(conn)
        rows = (
            repo.railtel_online_rows(conn, int(snapshot["id"]), q=q, view="known")
            if snapshot
            else []
        )
        rows.sort(key=lambda r: (r.get("customer_name") or r.get("username") or "").lower())

    return _render_v2(
        request,
        "railtel_online.html",
        snapshot=snapshot,
        rows=rows,
        q=q,
        open_job=open_job,
        watch_job_id=watch_job or (int(open_job["id"]) if open_job else None),
        live_mode=settings.is_live,
    )


@router.post("/railtel-online/refresh")
def v2_railtel_online_refresh(request: Request):
    if not auth.can(request.state.agent, "providers"):
        return RedirectResponse("/v2/", status_code=303)
    if auth.agent_provider_scope(request.state.agent) == "hathway":
        return RedirectResponse("/v2/", status_code=303)
    actor = None
    if request.state.agent:
        actor = auth.job_requested_by(request.state.agent)
    with transaction() as conn:
        job_id = job_queue.enqueue_provider_job(
            conn,
            provider="railtel",
            action="online",
            requested_by=actor or settings.operator,
        )
    return RedirectResponse(f"/v2/railtel-online?job={job_id}", status_code=303)


@router.get("/railtel-check", response_class=HTMLResponse)
def v2_railtel_check(request: Request):
    return _render_v2(request, "railtel_check.html", **railtel_check_context(request))


@router.get("/api/railtel-online")
def v2_railtel_online_api(request: Request):
    if not auth.is_authenticated(request):
        return JSONResponse({"ok": False, "error": "not signed in"}, status_code=401)
    if not auth.can(request.state.agent, "providers"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    if auth.agent_provider_scope(request.state.agent) == "hathway":
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    job_id = int(request.query_params.get("job") or 0) or None
    with connection() as conn:
        job = _railtel_online_job_row(conn, job_id) if job_id else _railtel_online_job_row(conn)
        snapshot = repo.latest_railtel_online(conn)
        rows = []
        if snapshot:
            rows = repo.railtel_online_rows(conn, int(snapshot["id"]), view="known")
            rows.sort(key=lambda r: (r.get("customer_name") or r.get("username") or "").lower())

    pending = bool(job and job["status"] in ("awaiting_confirm", "queued", "running"))
    payload = {
        "ok": True,
        "pending": pending,
        "job": dict(job) if job else None,
        "snapshot": {
            "fetched_at": snapshot["fetched_at"] if snapshot else "",
            "row_count": int(snapshot["row_count"] or 0) if snapshot else 0,
            "online_count": int(snapshot["online_count"] or 0) if snapshot else 0,
        }
        if snapshot
        else None,
        "rows": [
            {
                "customer_id": r.get("customer_id"),
                "customer_name": r.get("customer_name") or "",
                "username": r.get("username") or "",
                "online_duration": r.get("total_time") or "",
                "start_at": r.get("start_at") or r.get("start_time") or "",
            }
            for r in rows
        ],
    }
    return JSONResponse(payload)


def _require_admin_wa(request: Request):
    if not auth.is_admin(request.state.agent):
        return RedirectResponse("/v2/", status_code=303)
    if not auth.can(request.state.agent, "customer_whatsapp"):
        return _redirect("/v2/", flash="You cannot send WhatsApp to customers.", level="err")
    return None


@router.get("/wa-confirmations", response_class=HTMLResponse)
def v2_wa_confirmations(request: Request):
    blocked = _require_admin_wa(request)
    if blocked:
        return blocked
    from ..messaging import confirm_queue_kind, confirm_queue_whatsapp_text, confirm_queue_whatsapp_url
    from ..whatsapp_notify import list_pending_wa_confirms

    with connection() as conn:
        rows = list_pending_wa_confirms(conn)
    for row in rows:
        row["send_kind"] = confirm_queue_kind(row)
        row["wa_text"] = confirm_queue_whatsapp_text(row)
        row["wa_url"] = confirm_queue_whatsapp_url(row) or ""
    return _render_v2(request, "wa_confirmations.html", rows=rows)


@router.post("/wa-confirmations/{item_id}/phone")
def v2_wa_confirm_phone(request: Request, item_id: int):
    blocked = _require_admin_wa(request)
    if blocked:
        return blocked
    from ..messaging import confirm_queue_whatsapp_url
    from ..whatsapp_notify import get_pending_wa_confirm, mark_wa_confirm

    with transaction() as conn:
        item = get_pending_wa_confirm(conn, item_id)
        if item is None:
            return _redirect(
                "/v2/wa-confirmations",
                flash="That confirmation is no longer pending.",
                level="err",
            )
        wa = confirm_queue_whatsapp_url(item)
        if not wa:
            return _redirect(
                "/v2/wa-confirmations",
                flash=f"No phone on {item.get('customer_name') or 'this customer'}.",
                level="err",
            )
        mark_wa_confirm(conn, item_id, "phone")
    from ..db import is_fetch_request

    if is_fetch_request():
        return JSONResponse({"ok": True})
    return _redirect(
        "/v2/wa-confirmations",
        flash="Opening WhatsApp on this phone.",
        whatsapp_url=wa,
        open_whatsapp=True,
    )


@router.post("/wa-confirmations/{item_id}/office")
def v2_wa_confirm_office(request: Request, item_id: int):
    blocked = _require_admin_wa(request)
    if blocked:
        return blocked
    from ..whatsapp_notify import get_pending_wa_confirm, mark_wa_confirm, queue_customer_message

    agent = request.state.agent or {}
    with transaction() as conn:
        item = get_pending_wa_confirm(conn, item_id)
        if item is None:
            return _redirect(
                "/v2/wa-confirmations",
                flash="That confirmation is no longer pending.",
                level="err",
            )
    from ..messaging import confirm_queue_kind

    kind = confirm_queue_kind(item)
    extra = {}
    if item.get("amount_paise") is not None:
        extra["amount_paise"] = int(item["amount_paise"] or 0)
    reason = queue_customer_message(
        customer_id=int(item["customer_id"]),
        kind=kind if kind in {"renewed", "payment", "payment_and_renewed"} else "renewed",
        connection_id=int(item["connection_id"]) if item.get("connection_id") else None,
        provider=item.get("provider") or None,
        agent_id=int(agent["id"]) if agent.get("id") else None,
        **extra,
    )
    if reason:
        return _redirect(
            "/v2/wa-confirmations",
            flash=f"Office WhatsApp not sent: {reason}",
            level="err",
        )
    with transaction() as conn:
        mark_wa_confirm(conn, item_id, "office")
    return _redirect(
        "/v2/wa-confirmations",
        flash=(
            f"Payment and renewal confirmation is being sent to {item.get('customer_name')} from the office WhatsApp."
            if kind == "payment_and_renewed"
            else f"Renewal confirmation is being sent to {item.get('customer_name')} from the office WhatsApp."
        ),
    )


@router.post("/wa-confirmations/{item_id}/skip")
def v2_wa_confirm_skip(request: Request, item_id: int):
    blocked = _require_admin_wa(request)
    if blocked:
        return blocked
    from ..whatsapp_notify import mark_wa_confirm

    with transaction() as conn:
        ok = mark_wa_confirm(conn, item_id, "skipped")
    if not ok:
        return _redirect(
            "/v2/wa-confirmations",
            flash="That confirmation is no longer pending.",
            level="err",
        )
    return _redirect("/v2/wa-confirmations", flash="Skipped — no WhatsApp sent.")


def _expiry_reminder_list_url(when: str = "", provider: str = "") -> str:
    from ..expiry_reminders import WHEN_KEYS

    parts = []
    when = (when or "").strip().lower()
    if when in WHEN_KEYS:
        parts.append(f"when={when}")
    provider = (provider or "").strip().lower()
    if provider and provider in PROVIDERS:
        parts.append(f"provider={provider}")
    return "/v2/expiry-reminders" + (("?" + "&".join(parts)) if parts else "")


@router.get("/expiry-reminders", response_class=HTMLResponse)
def v2_expiry_reminders(request: Request):
    blocked = _require_admin_wa(request)
    if blocked:
        return blocked
    from ..expiry_reminders import LABEL_BY_WHEN, WHEN_CHOICES, pending as pending_expiry_reminders

    when = (request.query_params.get("when") or "tonight").strip().lower()
    if when not in {key for key, *_ in WHEN_CHOICES}:
        when = "tonight"
    provider = auth.scoped_provider(request.state.agent, request.query_params.get("provider", ""))
    if provider and provider not in PROVIDERS:
        provider = ""
    with connection() as conn:
        rows = pending_expiry_reminders(conn, when=when, provider=provider)
        when_rows = pending_expiry_reminders(conn, provider=provider)
        provider_rows = pending_expiry_reminders(conn, when=when)
    when_counts = {key: 0 for key, *_ in WHEN_CHOICES}
    for item in when_rows:
        when_counts[item["when"]] = when_counts.get(item["when"], 0) + 1
    provider_counts: dict[str, int] = {}
    for item in provider_rows:
        key = item.get("provider") or ""
        provider_counts[key] = provider_counts.get(key, 0) + 1
    return _render_v2(
        request,
        "expiry_reminders.html",
        rows=rows,
        when=when,
        provider=provider,
        when_choices=WHEN_CHOICES,
        when_labels=LABEL_BY_WHEN,
        when_counts=when_counts,
        provider_counts=provider_counts,
        providers=filter_providers(),
    )


def _expiry_reminder_mark(
    request: Request,
    connection_id: int,
    status: str,
    kind: str,
    expiry: str,
    when: str = "",
    provider: str = "",
):
    blocked = _require_admin_wa(request)
    if blocked:
        return blocked
    from ..db import is_fetch_request
    from ..expiry_reminders import get_one, mark

    kind = (kind or "").strip().lower()
    expiry = (expiry or "")[:10]
    back = _expiry_reminder_list_url(when, provider)
    actor = (request.state.agent or {}).get("name") or "admin"
    with transaction() as conn:
        item = get_one(conn, connection_id, kind, expiry)
        if item is None:
            if is_fetch_request():
                return JSONResponse({"ok": False, "error": "gone"}, status_code=404)
            return _redirect(
                back,
                flash="That reminder is no longer on the list.",
                level="err",
            )
        mark(
            conn,
            connection_id=int(item["connection_id"]),
            customer_id=int(item["customer_id"]),
            kind=item["kind"],
            expiry_date=item["expiry_date"],
            status=status,
            actor=actor,
        )
        wa = item.get("wa_url") or ""
    if status == "sent" and not is_fetch_request() and wa:
        return RedirectResponse(wa, status_code=303)
    if is_fetch_request():
        return JSONResponse({"ok": True})
    flash = (
        f"Opened WhatsApp for {item.get('customer_name')}."
        if status == "sent"
        else f"Skipped {item.get('customer_name')}."
    )
    return _redirect(back, flash=flash)


@router.post("/expiry-reminders/{connection_id}/phone")
def v2_expiry_reminder_phone(
    request: Request,
    connection_id: int,
    kind: str = Query(""),
    expiry: str = Query(""),
    when: str = Query(""),
    provider: str = Query(""),
):
    return _expiry_reminder_mark(request, connection_id, "sent", kind, expiry, when, provider)


@router.post("/expiry-reminders/{connection_id}/skip")
def v2_expiry_reminder_skip(
    request: Request,
    connection_id: int,
    kind: str = Query(""),
    expiry: str = Query(""),
    when: str = Query(""),
    provider: str = Query(""),
):
    return _expiry_reminder_mark(request, connection_id, "skipped", kind, expiry, when, provider)
