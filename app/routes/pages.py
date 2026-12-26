"""Server-rendered pages and form handlers."""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, unquote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import auth, billing, bix_history, bix_schedule, bix_sync, brand, customer_estimate, customer_location, field, hathway_billing, hathway_expiry_sync, hathway_finance, hathway_network, inventory, iptv_plans, line_check, list_exports, ott_plans, public_pay, railtel_finance, repo, service_notices, settlements
from ..csv_export import EXPORT_ROW_LIMIT, export_url, wants_csv
from ..config import settings
from ..db import connection, get_setting, is_fetch_request, log_activity, set_setting, transaction
from ..money import (
    add_days,
    fmt_date_display,
    fmt_rupees,
    normalise_expiry_input,
    now_iso,
    parse_date,
    to_paise,
    today,
)
from ..plans import price_plan
from ..operator_profile import default_pincode, default_town
from ..provider_modules import (
    MODULES,
    disabled_message,
    enabled_providers,
    filter_providers,
    provider_enabled,
    providers_with_connections,
    save_enabled_providers,
)
from ..upstream import jobs as job_queue
from ..upstream.providers import (
    ACCOUNT_ACTIONS,
    ACTION_LABELS,
    DESTRUCTIVE_ACTIONS,
    PROVIDER_ACTIONS,
    PROVIDER_LABELS,
    PROVIDER_LABELS_VIEW,
    PROVIDERS,
    provider_label,
    id_problem,
    normalise_upstream_id,
)

router = APIRouter()


def _job_by(request: Request) -> str:
    return auth.job_requested_by(getattr(request.state, "agent", None))

PAYMENT_MODES = ("cash", "upi", "scanner", "owner_upi", "bank", "gateway", "cheque")
CONNECTION_STATUSES = ("active", "suspended", "inactive", "terminated")
PLAN_TERMS = (
    (30, "30 days (1 month)"),
    (100, "100 days (x3)"),
    (180, "180 days (6 months, no free month)"),
    (210, "210 days (6 months + 1 month free)"),
    (360, "360 days (x10 / year)"),
)


def _parse_term_days(raw: str) -> int:
    text = (raw or "").strip().lower()
    if not text or text in {"0", "catalog", "default"}:
        return 0
    if text.isdigit():
        return max(0, int(text))
    return 0

_GEO_AT = re.compile(r"@(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)")
_GEO_PAIR = re.compile(r"(-?\d{1,2}\.\d+)\s*[, ]\s*(-?\d{1,3}\.\d+)")


def parse_geo(text: str) -> tuple[float, float] | None:
    """Read lat,lng from typed coordinates or a Google Maps link."""
    raw = unquote((text or "").strip())
    if not raw:
        return None
    match = _GEO_AT.search(raw) or _GEO_PAIR.search(raw)
    if not match:
        return None
    lat, lng = float(match.group(1)), float(match.group(2))
    if abs(lat) > 90 or abs(lng) > 180:
        return None
    if abs(lat) < 0.001 and abs(lng) < 0.001:
        return None
    return lat, lng


def maps_nav_url(lat, lng) -> str:
    return f"https://www.google.com/maps/dir/?api=1&destination={lat},{lng}"


def maps_view_url(lat, lng) -> str:
    return f"https://www.google.com/maps?q={lat},{lng}"


def maps_search_url(
    *,
    name: str = "",
    sub_area: str = "",
    area: str = "",
) -> str:
    """Open Google Maps search — for houses not geo-tagged yet."""
    parts = [p.strip() for p in (name, sub_area, area or default_town()) if (p or "").strip()]
    if not parts:
        return "https://www.google.com/maps"
    return f"https://www.google.com/maps/search/?api=1&query={quote(', '.join(parts))}"


def _redirect_target(next_url: str, fallback: str) -> str:
    target = (next_url or "").strip()
    if target.startswith("/") and not target.startswith("//"):
        return target
    return fallback


def _resolve_package_id(conn, provider: str, name: str) -> tuple[int | None, bool]:
    """Look a plan up by name. Returns (package_id, name_was_given_but_unknown)."""
    name = (name or "").strip()
    if not name:
        return None, False
    row = conn.execute(
        "SELECT id FROM packages WHERE provider = ? AND lower(name) = lower(?) LIMIT 1",
        (provider, name),
    ).fetchone()
    return (int(row["id"]), False) if row else (None, True)


def _templates():
    from ..main import templates
    from ..repo import job_created_by_label

    if "job_created_by" not in templates.env.filters:
        templates.env.filters["job_created_by"] = job_created_by_label
    return templates


def _with_job_creator(rows):
    """Attach Created-by text so job tables work even if a Jinja filter is missing."""
    out = []
    for row in rows or []:
        item = dict(row)
        item["created_by_label"] = repo.job_created_by_label(item)
        out.append(item)
    return out


def _strip_flash_params(path: str) -> str:
    base, _, query = path.partition("?")
    if not query:
        return path
    pairs = [
        (key, value)
        for key, value in parse_qsl(query, keep_blank_values=True)
        if key not in {"flash", "level", "wa", "wa_open"}
    ]
    clean = urlencode(pairs)
    return f"{base}?{clean}" if clean else base


def _redirect(
    path: str, *, flash: str = "", level: str = "ok", whatsapp_url: str = "",
    open_whatsapp: bool = False,
) -> RedirectResponse | JSONResponse:
    path, hash_mark, fragment = path.partition("#")
    path = _strip_flash_params(path)
    params = {}
    if flash:
        params["flash"] = flash
        params["level"] = level
    if whatsapp_url:
        params["wa"] = whatsapp_url
        if open_whatsapp:
            params["wa_open"] = "1"
    if params:
        path = f"{path}{'&' if '?' in path else '?'}{urlencode(params)}"
    loc = path + hash_mark + fragment
    # field.js POSTs with fetch so it does not sit on the heavy follow-up GET.
    # 303 Location is opaque to fetch(redirect=manual); send the dest as JSON.
    if is_fetch_request():
        return JSONResponse({"ok": True, "redirect": loc})
    return RedirectResponse(loc, status_code=303)


def _csv_cell(value) -> str:
    text = str(value or "")
    if any(ch in text for ch in ",\"\n\r"):
        return '"' + text.replace('"', '""') + '"'
    return text


def _collect_paid_at(raw: str, *, can_set_date: bool) -> str:
    """Use now unless the agent may backdate, then keep today's time on the chosen day."""
    stamp = now_iso()
    if not can_set_date:
        return stamp
    day = parse_date((raw or "").strip())
    if day is None:
        return stamp
    if day > today():
        return stamp
    clock = stamp.split(" ", 1)[-1] if " " in stamp else "12:00:00"
    return f"{day.isoformat()} {clock}"


def _safe_next(next_url: str, fallback: str) -> str:
    path = (next_url or "").strip()
    if path in {"/", "/jobs", "/providers", "/iptv", "/ott", "/payments", "/complaints"}:
        return path
    if path.startswith("/complaints?"):
        return path.split("#")[0][:180]
    if path.startswith(("/iptv", "/ott", "/customers/", "/field", "/jobs", "/providers", "/payments")):
        base, _, query = path.partition("?")
        if base == "/payments/follow-up" and query in {"kind=manual", "kind=renew"}:
            return f"{base}?{query}"
        if base.startswith("/customers/") and query:
            qs = parse_qs(query)
            keep = {}
            tab = (qs.get("tab") or [""])[0]
            if tab in {"connections", "statement", "complaints", "jobs", "plan"}:
                keep["tab"] = tab
            if (qs.get("filter") or [""])[0] == "payments":
                keep["filter"] = "payments"
            watch = (qs.get("watch_job") or [""])[0]
            if watch.isdigit():
                keep["watch_job"] = watch
            if keep:
                return f"{base}?{urlencode(keep)}"
        return base
    return fallback


def _job_flash(action: str, job_id: int, provider: str, *, busy_note: str = "") -> str:
    label = ACTION_LABELS.get(action, action)
    if (provider or "").lower() == "iptv":
        if settings.is_live:
            msg = (
                f"{label} started as job #{job_id}. Stay on this page — "
                f"the yellow bar will ask for the ANT login phone, then the WhatsApp OTP."
            )
        else:
            msg = f"{label} started as job #{job_id} (simulate — no portal, no OTP)."
    elif (provider or "").lower() == "ott":
        if settings.is_live:
            if action == "renew":
                msg = (
                    f"{label} started as job #{job_id}. "
                    "SmartPlay cash Pay will debit the dealer wallet."
                )
            else:
                msg = f"{label} started as job #{job_id}."
        else:
            msg = f"{label} started as job #{job_id} (simulate — no portal)."
    elif action == "package_list":
        msg = f"{label} started as job #{job_id}."
    else:
        msg = f"{label} queued as job #{job_id}. Confirm it to run."
    return msg + (busy_note or "")


def _exclusive_busy_note(conn, action: str, job_id: int) -> str:
    """If a renew/sync is already on the portal, say the new one will wait."""
    if action not in job_queue.EXCLUSIVE_PORTAL_ACTIONS:
        return ""
    other = job_queue.blocking_exclusive_job(conn, except_job_id=job_id)
    if not other:
        return ""
    who = (other["upstream_id"] or other["customer_name"] or other["provider"] or "").strip()
    label = ACTION_LABELS.get(other["action"], other["action"])
    bit = f"{label} {who}".strip()
    return (
        f" It waits until job #{other['id']} ({bit}) finishes — "
        f"only renewals and portal sync share that login."
    )


def _forbidden(message: str = "You do not have access to that."):
    return _redirect("/", flash=message, level="err")


def _parse_late_sort(params) -> tuple[str, int | None]:
    sort = (params.get("sort") or "").strip()
    if sort != "late":
        return "", None
    raw = (params.get("late_days") or "").strip()
    late_days = int(raw) if raw.isdigit() and int(raw) > 0 else None
    return "late", late_days


def _list_qs(**params) -> str:
    return urlencode({k: str(v) for k, v in params.items() if v not in (None, "", [])})


_NAV_CACHE: dict[tuple, tuple[float, dict]] = {}
_NAV_TTL = 2.5
_nav_lock = threading.Lock()


def _nav_cache_key(request: Request, agent) -> tuple:
    aid = int(agent["id"]) if agent and agent.get("id") else 0
    path = request.url.path or ""
    if path.startswith("/jobs") or path.startswith("/v2/jobs"):
        bucket = "jobs"
    else:
        match = re.match(r"^/(?:v2/)?customers/(\d+)$", path)
        bucket = f"c{match.group(1)}" if match else "-"
    return (
        aid,
        bucket,
        1 if agent and auth.can(agent, "portal_actions") else 0,
        1 if agent and auth.can(agent, "payments") else 0,
        auth.agent_provider_scope(agent) or "",
        int(auth.collector_id_for(agent) or 0),
    )


def _nav_from_cache(key: tuple) -> dict | None:
    now = time.monotonic()
    with _nav_lock:
        hit = _NAV_CACHE.get(key)
        if not hit or now - hit[0] > _NAV_TTL:
            return None
        payload = hit[1]
    return {
        "nav": dict(payload["nav"]),
        "otp_jobs": list(payload["otp_jobs"]),
        "iptv_progress": list(payload["iptv_progress"]),
        "running_jobs": list(payload["running_jobs"]),
    }


def _store_nav(key: tuple, payload: dict) -> None:
    with _nav_lock:
        _NAV_CACHE[key] = (time.monotonic(), payload)
        if len(_NAV_CACHE) > 64:
            oldest = min(_NAV_CACHE, key=lambda item: _NAV_CACHE[item][0])
            _NAV_CACHE.pop(oldest, None)


def _load_nav(conn: sqlite3.Connection, request: Request, agent) -> dict:
    nav = {
        "jobs_awaiting": 0,
        "jobs_otp": 0,
        "jobs_iptv_pending": 0,
        "jobs_failed": 0,
        "jobs_running": 0,
        "jobs_queued": 0,
        "complaints_open": 0,
        "complaints_fixed_new": 0,
        "followups": 0,
        "pay_portal_open": 0,
        "unpaid_renewals": 0,
        "wa_confirms": 0,
        "expiry_reminders": 0,
        "todos_open": 0,
    }
    otp_jobs: list[dict] = []
    iptv_progress: list[dict] = []
    running_jobs: list[dict] = []
    see_jobs = bool(agent and auth.can(agent, "portal_actions"))
    if see_jobs:
        row = conn.execute(
            "SELECT "
            "SUM(CASE WHEN status = 'awaiting_confirm' THEN 1 ELSE 0 END) AS jobs_awaiting, "
            "SUM(CASE WHEN status = 'awaiting_otp' THEN 1 ELSE 0 END) AS jobs_otp, "
            "SUM(CASE WHEN provider = 'iptv' AND status IN ('queued', 'running', 'awaiting_otp') "
            "THEN 1 ELSE 0 END) AS jobs_iptv_pending, "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS jobs_failed, "
            "SUM(CASE WHEN status = 'running' AND "
            f"{job_queue.exclusive_job_sql()} THEN 1 ELSE 0 END) AS jobs_running, "
            "SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS jobs_queued "
            "FROM upstream_jobs"
        ).fetchone()
        if row:
            for key in (
                "jobs_awaiting",
                "jobs_otp",
                "jobs_iptv_pending",
                "jobs_failed",
                "jobs_running",
                "jobs_queued",
            ):
                nav[key] = int(row[key] or 0)
        otp_jobs = [
            dict(item)
            for item in conn.execute(
                "SELECT j.id, j.action, j.provider, j.error, c.name AS customer_name, "
                "cn.upstream_id FROM upstream_jobs j "
                "LEFT JOIN customers c ON c.id = j.customer_id "
                "LEFT JOIN connections cn ON cn.id = j.connection_id "
                "WHERE j.status = 'awaiting_otp' ORDER BY j.id"
            ).fetchall()
        ]
        running_jobs = [
            dict(item)
            for item in conn.execute(
                "SELECT j.id, j.action, j.provider, j.status, c.name AS customer_name, "
                "cn.upstream_id FROM upstream_jobs j "
                "LEFT JOIN customers c ON c.id = j.customer_id "
                "LEFT JOIN connections cn ON cn.id = j.connection_id "
                f"WHERE j.status = 'running' AND {job_queue.exclusive_job_sql('j')} "
                "ORDER BY j.id"
            ).fetchall()
        ]
        path = request.url.path or ""
        progress_sql = (
            "SELECT j.id, j.action, j.status, j.error, c.name AS customer_name, "
            "cn.upstream_id FROM upstream_jobs j "
            "LEFT JOIN customers c ON c.id = j.customer_id "
            "LEFT JOIN connections cn ON cn.id = j.connection_id "
            "WHERE j.provider = 'iptv' AND j.status IN ('queued', 'running') "
        )
        progress_args: tuple = ()
        if path.startswith("/jobs") or path.startswith("/v2/jobs"):
            progress_sql += "ORDER BY j.id"
        else:
            cust_m = re.match(r"^/(?:v2/)?customers/(\d+)$", path)
            if cust_m:
                progress_sql += "AND j.customer_id = ? ORDER BY j.id"
                progress_args = (int(cust_m.group(1)),)
            else:
                progress_sql = ""
        if progress_sql:
            iptv_progress = [
                dict(item) for item in conn.execute(progress_sql, progress_args).fetchall()
            ]
    try:
        home = repo.complaint_home_stats(conn, agent)
        nav["complaints_open"] = home["open"]
        nav["complaints_fixed_new"] = home["new_fixed"] if home.get("led_fixed") else 0
    except Exception:
        pass
    try:
        scope = auth.agent_provider_scope(agent) or ""
        collector_id = auth.collector_id_for(agent) if agent else None
        nav["followups"] = repo.collect_later_stats(
            conn, provider=scope, collector_id=collector_id
        )["count"]
        month_start = today().replace(day=1).strftime("%Y-%m-%d")
        nav["unpaid_renewals"] = repo.collect_later_stats(
            conn,
            kind="renew",
            since=month_start,
            provider=scope,
            collector_id=collector_id,
        )["customers"]
    except Exception:
        pass
    try:
        if agent and auth.can(agent, "payments"):
            nav["pay_portal_open"] = public_pay.count_open_pay_intents(conn)
    except Exception:
        pass
    try:
        if agent and auth.is_admin(agent):
            from ..whatsapp_notify import pending_wa_confirm_count

            nav["wa_confirms"] = pending_wa_confirm_count(conn)
            from ..expiry_reminders import pending_count as expiry_reminder_count

            nav["expiry_reminders"] = expiry_reminder_count(conn)
            from ..todo import open_count as todo_open_count

            nav["todos_open"] = todo_open_count(conn)
    except Exception:
        pass
    return {
        "nav": nav,
        "otp_jobs": otp_jobs,
        "iptv_progress": iptv_progress,
        "running_jobs": running_jobs,
    }


def _render(request: Request, template: str, **context) -> HTMLResponse:
    agent = getattr(request.state, "agent", None)
    nav_key = _nav_cache_key(request, agent)
    chrome = _nav_from_cache(nav_key)
    if chrome is None:
        with connection() as conn:
            chrome = _load_nav(conn, request, agent)
        _store_nav(nav_key, chrome)
    context.setdefault("otp_jobs", chrome["otp_jobs"])
    context.setdefault("iptv_progress", chrome["iptv_progress"])
    context.setdefault("running_jobs", chrome["running_jobs"])
    context.setdefault("flash", request.query_params.get("flash", ""))
    context.setdefault("flash_level", request.query_params.get("level", "ok"))
    context.setdefault("whatsapp_open_url", request.query_params.get("wa", ""))
    context.setdefault("whatsapp_auto_open", request.query_params.get("wa_open", "") == "1")
    context.setdefault("nav", chrome["nav"])
    context.setdefault("provider_labels", PROVIDER_LABELS_VIEW)
    enabled_now = enabled_providers()
    enabled_set = set(enabled_now)
    context.setdefault("enabled_providers", enabled_now)
    context.setdefault("filter_providers", filter_providers())
    context.setdefault("provider_on", lambda key: (key or "").strip().lower() in enabled_set)
    from ..railtel_accounts import (
        RAILTEL_DEALER_LABELS,
        RAILTEL_DEALER_SHORT,
        RAILTEL_DEALERS,
        get_railtel_portal_override,
    )

    context.setdefault("railtel_dealers", RAILTEL_DEALERS)
    context.setdefault("railtel_dealer_labels", RAILTEL_DEALER_LABELS)
    context.setdefault("railtel_dealer_short", RAILTEL_DEALER_SHORT)
    if "railtel_portal_override" not in context:
        with connection() as conn:
            context["railtel_portal_override"] = get_railtel_portal_override(conn)
    context.setdefault("fixed_provider", auth.agent_provider_scope(agent))
    context.setdefault("action_labels", ACTION_LABELS)
    context.setdefault("live_mode", settings.is_live)
    context.setdefault("owner_name", settings.operator or "Owner")
    context["current_agent"] = agent
    context["is_admin"] = auth.is_admin(agent)
    from ..platform_features import enabled_features, permission_allowed

    features_now = set(enabled_features())
    context["feature_on"] = lambda key: (key or "").strip().lower() in features_now
    def _can(perm):
        if not auth.can(agent, perm):
            return False
        if perm == "portal_actions":
            return "portal" in features_now or "connection_check" in features_now
        return permission_allowed(perm)

    context["can"] = _can
    context["can_portal"] = auth.can(agent, "portal_actions") and "portal" in features_now
    context["can_check"] = auth.can(agent, "portal_actions") and "connection_check" in features_now
    context["can_settlements"] = auth.can_use_settlements(agent) and "settlements" in features_now
    field_on = "field" in features_now
    context["needs_field_duty"] = field.needs_field_duty(agent) and field_on
    context["field_duty_on"] = field.is_field_duty_on(agent) and field_on
    context["ui_v2"] = request.cookies.get("vk_ui") == "v2"
    context["request"] = request
    return _templates().TemplateResponse(request, template, context)


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #

@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if auth.is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return _templates().TemplateResponse(
        request,
        "login.html",
        {"error": "", "next": request.query_params.get("next", "/"), "settings": settings},
    )


@router.post("/login")
def login_submit(
    request: Request,
    password: str = Form(...),
    username: str = Form(""),
    next: str = Form("/"),
):
    ip = auth.request_ip(request)
    locked = auth.login_lock_message(ip, username)
    if locked:
        return _templates().TemplateResponse(
            request,
            "login.html",
            {"error": locked, "next": next, "settings": settings},
            status_code=429,
        )
    with transaction() as conn:
        agent = auth.authenticate(conn, username, password)
        if agent is not None:
            auth.mark_agent_login(conn, agent["id"])
    if agent is None:
        auth.record_login_failure(ip, username)
        again = auth.login_lock_message(ip, username)
        return _templates().TemplateResponse(
            request,
            "login.html",
            {"error": again or "Wrong username or password.", "next": next, "settings": settings},
            status_code=401,
        )
    auth.clear_login_failures(ip, username)
    from .pages_v2 import UI_COOKIE, UI_COOKIE_MAX_AGE
    from .pay_portal import _mobile_client

    target = next if next.startswith("/") else "/"
    mobile = _mobile_client(request) and target in ("/", "")
    response = RedirectResponse("/v2/" if mobile else target, status_code=303)
    auth.set_login_cookie(response, agent["id"])
    if mobile:
        response.set_cookie(
            UI_COOKIE, "v2", max_age=UI_COOKIE_MAX_AGE, httponly=False, samesite="lax", path="/",
        )
    return response


@router.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    auth.clear_login_cookie(response)
    return response


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #

@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    collector_id = auth.collector_id_for(request.state.agent)
    with connection() as conn:
        stats = repo.dashboard_stats(
            conn,
            agent_scope=auth.agent_provider_scope(request.state.agent) or "",
            collector_id=collector_id,
        )
        due_scale = auth.showcase_due_scale(conn, request.state.agent)
        if due_scale < 1:
            stats = auth.apply_showcase_dues(stats, due_scale)
        expiring = repo.expiring_connections(
            conn,
            limit=15,
            provider=auth.agent_provider_scope(request.state.agent) or "",
        )
        job_provider = auth.agent_provider_scope(request.state.agent) or ""
        awaiting = _with_job_creator(repo.list_jobs(
            conn, status="awaiting_confirm", limit=10, provider=job_provider
        ))
        awaiting_otp = _with_job_creator(repo.list_jobs(
            conn, status="awaiting_otp", limit=10, provider=job_provider
        ))
        failed = _with_job_creator(repo.list_jobs(
            conn, status="failed", limit=5, provider=job_provider
        ))
        activity = repo.recent_activity(
            conn,
            limit=12,
            provider=auth.agent_provider_scope(request.state.agent) or "",
        )
        if collector_id:
            hidden = repo.owner_customer_ids(conn)
            expiring = [r for r in expiring if int(r["customer_id"] or 0) not in hidden]
            activity = [r for r in activity if int(r["customer_id"] or 0) not in hidden]
        recent_fixed = repo.recent_fixed_complaints(
            conn,
            limit=8,
            provider=auth.agent_provider_scope(request.state.agent) or "",
            viewer_agent_id=(request.state.agent or {}).get("id"),
        )
    return _render(
        request,
        "dashboard.html",
        stats=stats,
        expiring=expiring,
        awaiting=awaiting,
        awaiting_otp=awaiting_otp,
        failed=failed,
        activity=activity,
        recent_fixed=recent_fixed,
    )


# --------------------------------------------------------------------------- #
# Field agents
# --------------------------------------------------------------------------- #

def _forbid_field(request: Request, target_id: int | None = None):
    if not auth.is_admin(request.state.agent):
        return _forbidden("Only admin can see field tracking.")
    return None


def _forbid_settlement(request: Request):
    """Collectors keep Settlements / cash collect; field GPS stays admin-only."""
    if not auth.can_use_settlements(getattr(request.state, "agent", None)):
        return _forbidden("You cannot open settlements.")
    return None


@router.get("/field", response_class=HTMLResponse)
def field_roster(request: Request):
    blocked = _forbid_field(request)
    if blocked:
        return blocked
    day = (request.query_params.get("day") or today().strftime("%Y-%m-%d")).strip()
    viewer = request.state.agent
    only = None if field.sees_everyone(viewer) else int(viewer["id"])
    today_s = today().strftime("%Y-%m-%d")
    if day == today_s:
        with transaction() as conn:
            field.expire_idle_duties(conn)
    with connection() as conn:
        rows = field.agent_summaries(conn, day=day, only_agent_id=only)
        office = field.office_summary(conn, day, only_agent_id=only)
    map_pins = []
    for row in rows:
        if (row.get("role") or "") == "admin":
            continue
        if row.get("lat") is None or row.get("lng") is None:
            continue
        last_at = row.get("last_at") or ""
        if day == today_s:
            if not row.get("field_duty_on"):
                continue
            if not field.gps_is_fresh(last_at, hours=24):
                continue
        elif last_at[:10] != day:
            continue
        map_pins.append(
            {
                "id": row["id"],
                "name": row["name"],
                "lat": row["lat"],
                "lng": row["lng"],
                "last_at": last_at,
                "in_app": row.get("in_app"),
                "gps_live": row.get("gps_live"),
                "source": field.SOURCE_LABELS.get(
                    row.get("last_source") or "", row.get("last_source") or ""
                ),
                "maps_view": row.get("maps_view") or "",
            }
        )
    idle_agents = [row for row in rows if row.get("idle")]
    return _render(
        request,
        "field.html",
        rows=rows,
        day=day,
        office=office,
        everyone=field.sees_everyone(viewer),
        self_id=int(viewer["id"]),
        map_pins=map_pins,
        source_labels=field.SOURCE_LABELS,
        idle_agents=idle_agents,
    )


def _require_field_duty(request: Request, next_url: str):
    agent = request.state.agent
    if not field.needs_field_duty(agent):
        return None
    if field.is_field_duty_on(agent):
        return None
    return _redirect(next_url, flash="Turn on Field login first.", level="err")


@router.post("/field/duty")
def field_duty_toggle(
    request: Request,
    on: str = Form("1"),
    next: str = Form(""),
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
):
    agent = request.state.agent or {}
    agent_id = agent.get("id")
    if not agent_id:
        return _forbidden()
    enable = (on or "").strip().lower() not in {"0", "off", "false", "no"}
    coords = field.parse_coords(lat, lng)
    with transaction() as conn:
        stamp = field.set_field_duty(conn, int(agent_id), enable)
        if enable and coords:
            field.record_location(
                conn,
                agent_id=int(agent_id),
                lat=coords[0],
                lng=coords[1],
                accuracy=field.parse_accuracy(accuracy),
                source="ping",
            )
    fallback = "/field" if auth.is_admin(agent) else "/v2/"
    dest = (next or "").strip() or fallback
    if not dest.startswith("/"):
        dest = fallback
    return _redirect(dest)


@router.post("/field/ping")
def field_ping(
    request: Request,
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    source: str = Form("ping"),
    customer_id: str = Form(""),
):
    agent = request.state.agent or {}
    agent_id = agent.get("id")
    if not agent_id:
        return JSONResponse({"ok": False, "error": "not signed in"}, status_code=401)
    if (agent.get("role") or "") == "admin":
        return JSONResponse({"ok": False, "error": "admin does not ping"}, status_code=403)
    if field.needs_field_duty(agent) and not field.is_field_duty_on(agent):
        return JSONResponse({"ok": False, "error": "field login off"}, status_code=403)
    coords = field.parse_coords(lat, lng)
    if coords is None:
        return JSONResponse({"ok": False, "error": "no coordinates"}, status_code=400)
    cid = int(customer_id) if customer_id.strip().isdigit() else None
    src = (source or "ping").strip().lower()
    if src not in field.SOURCE_LABELS:
        src = "ping"
    with transaction() as conn:
        loc_id = field.record_location(
            conn,
            agent_id=int(agent_id),
            lat=coords[0],
            lng=coords[1],
            accuracy=field.parse_accuracy(accuracy),
            source=src,
            customer_id=cid,
        )
    return JSONResponse({"ok": True, "id": loc_id})


@router.get("/field/{agent_id}", response_class=HTMLResponse)
def field_agent(request: Request, agent_id: int):
    blocked = _forbid_field(request, agent_id)
    if blocked:
        return blocked
    day = (request.query_params.get("day") or today().strftime("%Y-%m-%d")).strip()
    today_s = today().strftime("%Y-%m-%d")
    if day == today_s:
        with transaction() as conn:
            field.expire_idle_duties(conn)
    with connection() as conn:
        detail = field.agent_day(conn, agent_id, day=day)
    if detail is None:
        return _redirect("/field", flash="Agent not found.", level="err")
    return _render(
        request,
        "field_agent.html",
        detail=detail,
        day=day,
        is_self=int((request.state.agent or {}).get("id") or 0) == agent_id,
        everyone=field.sees_everyone(request.state.agent),
        source_labels=field.SOURCE_LABELS,
    )


@router.post("/field/{agent_id}/location")
def field_share_location(
    request: Request,
    agent_id: int,
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    paste: str = Form(""),
):
    blocked = _forbid_field(request, agent_id)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    if int(viewer.get("id") or 0) != agent_id:
        return _forbidden("You can only share your own location.")
    coords = field.parse_coords(lat, lng)
    if coords is None:
        coords = parse_geo(paste)
    if coords is None:
        return _redirect(
            f"/field/{agent_id}",
            flash="Could not read a location. Allow GPS, or paste coordinates / a Google Maps link.",
            level="err",
        )
    with transaction() as conn:
        field.record_location(
            conn,
            agent_id=agent_id,
            lat=coords[0],
            lng=coords[1],
            accuracy=field.parse_accuracy(accuracy),
            source="manual",
        )
    return _redirect(f"/field/{agent_id}", flash="Location saved.")


def _settlement_range(request: Request) -> tuple[str, str]:
    params = request.query_params
    day = (params.get("day") or "").strip()
    raw_from = (params.get("from") or "").strip()
    raw_to = (params.get("to") or "").strip()
    if day and not raw_from and not raw_to:
        raw_from = raw_to = day
    today_s = today().strftime("%Y-%m-%d")
    month_start = today().replace(day=1).strftime("%Y-%m-%d")
    start = parse_date(raw_from)
    end = parse_date(raw_to)
    day_from = start.strftime("%Y-%m-%d") if start else month_start
    day_to = end.strftime("%Y-%m-%d") if end else today_s
    if day_from > day_to:
        day_from, day_to = day_to, day_from
    return day_from, day_to


def _settlement_month(request: Request) -> dict:
    params = request.query_params
    month = settlements.parse_month_key(params.get("month"))
    if not month:
        month = settlements.parse_month_key(params.get("from") or params.get("day"))
    if not month:
        month = settlements.default_settle_month()
    return settlements.month_context(month)


def _settlement_agent_id(request: Request, raw: str = "") -> int | None:
    viewer = request.state.agent or {}
    if not auth.sees_all_settlements(viewer):
        return int(viewer["id"]) if viewer.get("id") else None
    text = (raw or "").strip()
    if text.isdigit():
        return int(text)
    if viewer.get("id"):
        return int(viewer["id"])
    return None


def _proof_save_flash(*, created: bool, attached: int, skipped: int, removed: int = 0) -> str:
    parts = ["Settlement report saved." if created else "Settlement report updated."]
    if attached:
        parts.append(f"{attached} proof photo{'s' if attached != 1 else ''} attached.")
    if removed:
        parts.append(f"Removed {removed} photo{'s' if removed != 1 else ''}.")
    if skipped:
        parts.append(f"{skipped} file(s) skipped (use a JPG/PNG/WebP under 8 MB).")
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# Agent settlements
# --------------------------------------------------------------------------- #

@router.get("/settlements", response_class=HTMLResponse)
def settlements_list(request: Request):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent
    everyone = auth.sees_all_settlements(viewer)
    month = _settlement_month(request)
    day_from, day_to = month["day_from"], month["day_to"]
    selected = None
    raw_agent = (request.query_params.get("agent_id") or "").strip()
    if raw_agent.isdigit():
        selected = int(raw_agent)
        if not field.can_see_agent(viewer, selected):
            return _forbidden("You can only see your own settlements.")
    only = selected if everyone else int(viewer["id"])
    if not everyone:
        selected = only
    with connection() as conn:
        summary = settlements.live_summaries(
            conn,
            day_from=day_from,
            day_to=day_to,
            only_agent_id=only,
            reports_by_period=True,
        )
        handovers = settlements.handover_statement(
            conn,
            day_from=month["period_from"],
            day_to=month["period_to"],
            agent_id=only,
            by_period=True,
        )
        collecting = None
        if month["is_settle_month"]:
            collecting = settlements.live_summaries(
                conn,
                day_from=settlements.month_range(month["current_month"])[0],
                day_to=settlements.month_context(month["current_month"])["day_to"],
                only_agent_id=only,
                reports_by_period=True,
            )
        agents = settlements.active_agents(conn) if everyone else []
    my_row = None
    if not everyone:
        my_row = next((row for row in summary["rows"] if int(row.get("id") or 0) == int(only or 0)), None)
        if my_row is None:
            my_row = summary["office"]
    return _render(
        request,
        "settlements.html",
        rows=summary["rows"],
        office=summary["office"],
        my_row=my_row,
        handovers=handovers,
        collecting=collecting,
        everyone=everyone,
        agents=agents,
        selected_agent_id=selected,
        payment_mode_labels=settlements.payment_mode_labels(),
        viewer_is_owner=everyone,
        **month,
    )


@router.get("/settlements/new", response_class=HTMLResponse)
def settlements_new(request: Request):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent
    everyone = auth.sees_all_settlements(viewer)
    today_s = today().strftime("%Y-%m-%d")
    month = _settlement_month(request)
    period_from, period_to = month["period_from"], month["period_to"]
    selected = _settlement_agent_id(request, request.query_params.get("agent_id") or "")
    if selected and not field.can_see_agent(viewer, selected):
        selected = int(viewer["id"])
    agent_id = selected or int(viewer["id"])
    with connection() as conn:
        agents = settlements.active_agents(conn) if everyone else []
        if everyone and not (request.query_params.get("agent_id") or "").strip() and agents:
            agent_id = int(agents[0]["id"])
            selected = agent_id
        collection = settlements.collection_for_agent(
            conn, agent_id=agent_id, day_from=month["day_from"], day_to=month["day_to"]
        )
        summary = settlements.live_summaries(
            conn,
            day_from=month["day_from"],
            day_to=month["day_to"],
            only_agent_id=agent_id,
            reports_by_period=True,
        )
        cash_recipients = settlements.cash_recipient_options(conn, settings.operator)
    due_row = next((row for row in summary["rows"] if int(row.get("id") or 0) == int(agent_id)), None)
    if due_row is None:
        due_row = summary["office"]
    due_paise = 0 if due_row.get("is_owner") else max(0, int(due_row.get("balance_paise") or 0))
    return _render(
        request,
        "settlement_form.html",
        report=None,
        collection=collection,
        due_row=due_row,
        due_paise=due_paise,
        everyone=everyone,
        agents=agents,
        selected_agent_id=agent_id,
        self_id=int(viewer["id"]),
        settled_on=today_s,
        cash_recipients=cash_recipients,
        expense_kinds=settlements.EXPENSE_KINDS,
        proof_kinds=settlements.proof_kinds(),
        proof_labels=dict(settlements.proof_kinds()),
        payment_mode_labels=settlements.payment_mode_labels(),
        form_action="/settlements/new",
        default_upi_vpa=_owner_upi_default(),
        **month,
    )


@router.post("/settlements/new")
async def settlements_create(request: Request):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    form = await request.form()
    try:
        payload = settlements.parse_form(form)
    except settlements.SettlementError as exc:
        month_q = (form.get("collect_month") or "").strip()
        back = "/settlements/new" + (f"?month={month_q}" if month_q else "")
        return _redirect(back, flash=str(exc), level="err")
    agent_id = _settlement_agent_id(request, str(form.get("agent_id") or ""))
    if not agent_id or not field.can_see_agent(viewer, agent_id):
        return _forbidden("You can only submit your own settlement.")
    actor = viewer.get("name") or ""
    uploads, skipped = await settlements.read_proof_uploads(form)
    try:
        with transaction() as conn:
            sid = settlements.save(conn, agent_id=agent_id, payload=payload, actor=actor)
            attached = settlements.save_proofs(conn, sid, uploads, actor=actor)
            log_activity(
                conn,
                "agent_settlement",
                f"{actor} submitted settlement #{sid} "
                f"({payload['period_from']} to {payload['period_to']})",
                actor=actor,
                meta_json=json.dumps({"settlement_id": sid, "agent_id": agent_id, "proofs": attached}),
            )
    except settlements.SettlementError as exc:
        month_q = (form.get("collect_month") or "").strip()
        back = "/settlements/new" + (f"?month={month_q}" if month_q else "")
        return _redirect(back, flash=str(exc), level="err")
    return _redirect(
        f"/settlements/{sid}",
        flash=_proof_save_flash(created=True, attached=attached, skipped=skipped),
    )


@router.get("/settlements/search-customers")
def settlements_search_customers(request: Request):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    q = (request.query_params.get("q") or "").strip()
    with connection() as conn:
        rows = settlements.search_cash_customers(conn, q)
    return JSONResponse({"customers": rows})


@router.get("/settlements/{settlement_id}", response_class=HTMLResponse)
def settlements_detail(request: Request, settlement_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
    if report is None:
        return _redirect("/settlements", flash="Settlement not found.", level="err")
    if not field.can_see_agent(request.state.agent, int(report["agent_id"])):
        return _forbidden("You can only see your own settlements.")
    return _render(
        request,
        "settlement_detail.html",
        report=report,
        can_edit=settlements.can_edit(request.state.agent, report),
        expense_labels=dict(settlements.EXPENSE_KINDS),
        proof_labels=dict(settlements.proof_kinds()),
        proof_kinds=settlements.proof_kinds(),
        payment_mode_labels=settlements.payment_mode_labels(),
        viewer_is_owner=auth.sees_all_settlements(request.state.agent),
    )


@router.get("/settlements/{settlement_id}/edit", response_class=HTMLResponse)
def settlements_edit_form(request: Request, settlement_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
        agents = settlements.active_agents(conn) if auth.sees_all_settlements(viewer) else []
    if report is None:
        return _redirect("/settlements", flash="Settlement not found.", level="err")
    if not settlements.can_edit(viewer, report):
        return _forbidden("You cannot edit this settlement.")
    period_from = report["period_from"]
    period_to = report["period_to"]
    month_key = settlements.parse_month_key(request.query_params.get("month")) or settlements.parse_month_key(
        period_from
    )
    month = settlements.month_context(month_key or settlements.default_settle_month())
    cash_recipients: list[str] = []
    if (request.query_params.get("month") or "").strip():
        period_from, period_to = month["period_from"], month["period_to"]
        with connection() as conn:
            report["collection"] = settlements.collection_for_agent(
                conn,
                agent_id=int(report["agent_id"]),
                day_from=month["day_from"],
                day_to=month["day_to"],
            )
            cash_recipients = settlements.cash_recipient_options(conn, settings.operator)
    elif (request.query_params.get("from") or "").strip() or (request.query_params.get("to") or "").strip():
        period_from, period_to = _settlement_range(request)
        with connection() as conn:
            report["collection"] = settlements.collection_for_agent(
                conn,
                agent_id=int(report["agent_id"]),
                day_from=period_from,
                day_to=period_to,
            )
            cash_recipients = settlements.cash_recipient_options(conn, settings.operator)
    else:
        with connection() as conn:
            cash_recipients = settlements.cash_recipient_options(conn, settings.operator)
    due_paise = max(0, int(report.get("balance_paise") or 0))
    return _render(
        request,
        "settlement_form.html",
        report=report,
        collection=report.get("collection"),
        due_row=report,
        due_paise=due_paise,
        everyone=auth.sees_all_settlements(viewer),
        agents=agents,
        selected_agent_id=int(report["agent_id"]),
        self_id=int(viewer["id"]),
        settled_on=report["settled_on"],
        cash_recipients=cash_recipients,
        expense_kinds=settlements.EXPENSE_KINDS,
        proof_kinds=settlements.proof_kinds(),
        proof_labels=dict(settlements.proof_kinds()),
        payment_mode_labels=settlements.payment_mode_labels(),
        form_action=f"/settlements/{settlement_id}/edit",
        default_upi_vpa=_owner_upi_default(str(report.get("owner_upi_vpa") or "")),
        **{**month, "period_from": period_from, "period_to": period_to},
    )


@router.post("/settlements/{settlement_id}/edit")
async def settlements_edit_save(request: Request, settlement_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
    if report is None:
        return _redirect("/settlements", flash="Settlement not found.", level="err")
    if not settlements.can_edit(viewer, report):
        return _forbidden("You cannot edit this settlement.")
    form = await request.form()
    try:
        payload = settlements.parse_form(form)
    except settlements.SettlementError as exc:
        return _redirect(f"/settlements/{settlement_id}/edit", flash=str(exc), level="err")
    agent_id = _settlement_agent_id(request, str(form.get("agent_id") or "")) or int(report["agent_id"])
    if not field.can_see_agent(viewer, agent_id):
        agent_id = int(report["agent_id"])
    actor = viewer.get("name") or ""
    uploads, skipped = await settlements.read_proof_uploads(form)
    remove_ids = settlements.parse_remove_proof_ids(form)
    try:
        with transaction() as conn:
            settlements.save(
                conn,
                agent_id=agent_id,
                payload=payload,
                actor=actor,
                settlement_id=settlement_id,
            )
            removed = settlements.delete_proofs(conn, settlement_id, remove_ids)
            attached = settlements.save_proofs(conn, settlement_id, uploads, actor=actor)
            log_activity(
                conn,
                "agent_settlement",
                f"{actor} updated settlement #{settlement_id}",
                actor=actor,
                meta_json=json.dumps(
                    {
                        "settlement_id": settlement_id,
                        "agent_id": agent_id,
                        "proofs": attached,
                        "removed_proofs": removed,
                    }
                ),
            )
    except settlements.SettlementError as exc:
        return _redirect(f"/settlements/{settlement_id}/edit", flash=str(exc), level="err")
    return _redirect(
        f"/settlements/{settlement_id}",
        flash=_proof_save_flash(
            created=False, attached=attached, skipped=skipped, removed=removed
        ),
    )


@router.post("/settlements/{settlement_id}/delete")
async def settlements_delete(request: Request, settlement_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
    if report is None:
        return _redirect("/settlements", flash="Settlement not found.", level="err")
    if not settlements.can_edit(viewer, report):
        return _forbidden("You cannot delete this settlement.")
    actor = viewer.get("name") or ""
    with transaction() as conn:
        settlements.delete(conn, settlement_id)
        log_activity(
            conn,
            "agent_settlement",
            f"{actor} deleted settlement #{settlement_id} for {report.get('agent_name')}",
            actor=actor,
            meta_json=json.dumps({"settlement_id": settlement_id, "agent_id": report["agent_id"]}),
        )
    form = await request.form()
    back = str(form.get("next") or "")
    if not back.startswith("/settlements") or back.startswith(f"/settlements/{settlement_id}"):
        back = "/settlements"
    return _redirect(back, flash=f"Settlement #{settlement_id} by {report.get('agent_name')} deleted.")


@router.get("/settlements/{settlement_id}/proofs/{proof_id}")
def settlements_proof_file(request: Request, settlement_id: int, proof_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
        proof = settlements.get_proof(conn, settlement_id, proof_id) if report else None
    if report is None or proof is None:
        return _redirect("/settlements", flash="Proof photo not found.", level="err")
    if not field.can_see_agent(request.state.agent, int(report["agent_id"])):
        return _forbidden("You can only see your own settlements.")
    path = settlements.proof_file_path(proof["stored_name"])
    if not path.is_file():
        return _redirect(
            f"/settlements/{settlement_id}",
            flash="That proof photo is missing on disk.",
            level="err",
        )
    return FileResponse(
        path,
        media_type=proof.get("content_type") or "image/jpeg",
        filename=proof.get("original_name") or path.name,
        content_disposition_type="inline",
    )


@router.post("/settlements/{settlement_id}/proofs")
async def settlements_add_proofs(request: Request, settlement_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
    if report is None:
        return _redirect("/settlements", flash="Settlement not found.", level="err")
    if not settlements.can_edit(viewer, report):
        return _forbidden("You cannot add proof to this settlement.")
    form = await request.form()
    uploads, skipped = await settlements.read_proof_uploads(form)
    actor = viewer.get("name") or ""
    with transaction() as conn:
        attached = settlements.save_proofs(conn, settlement_id, uploads, actor=actor)
    if not attached and skipped:
        return _redirect(
            f"/settlements/{settlement_id}",
            flash="Could not attach those files. Use a JPG, PNG or WebP under 8 MB.",
            level="err",
        )
    if not attached:
        return _redirect(f"/settlements/{settlement_id}", flash="Choose a photo to attach.", level="err")
    return _redirect(
        f"/settlements/{settlement_id}",
        flash=_proof_save_flash(created=False, attached=attached, skipped=skipped).replace(
            "Settlement report updated. ", ""
        ),
    )


@router.post("/settlements/{settlement_id}/proofs/{proof_id}/delete")
def settlements_delete_proof(request: Request, settlement_id: int, proof_id: int):
    blocked = _forbid_settlement(request)
    if blocked:
        return blocked
    viewer = request.state.agent or {}
    with connection() as conn:
        report = settlements.get(conn, settlement_id)
    if report is None:
        return _redirect("/settlements", flash="Settlement not found.", level="err")
    if not settlements.can_edit(viewer, report):
        return _forbidden("You cannot remove proof from this settlement.")
    with transaction() as conn:
        ok = settlements.delete_proof(conn, settlement_id, proof_id)
    if not ok:
        return _redirect(f"/settlements/{settlement_id}", flash="Proof photo not found.", level="err")
    return _redirect(f"/settlements/{settlement_id}", flash="Proof photo removed.")


# --------------------------------------------------------------------------- #
# Inventory
# --------------------------------------------------------------------------- #

def _inventory_scope(request: Request) -> str | None:
    return auth.agent_provider_scope(request.state.agent)


@router.get("/inventory", response_class=HTMLResponse)
def inventory_page(request: Request):
    if not auth.can(request.state.agent, "inventory"):
        return _forbidden()
    scope = _inventory_scope(request)
    with connection() as conn:
        items = inventory.list_stock(conn, scope=scope)
        usage = inventory.recent_usage(conn, limit=25, scope=scope)
        receipts = inventory.recent_receipts(conn, limit=12) if inventory.can_receive(request.state.agent) else []
    v2 = request.cookies.get("vk_ui") == "v2"
    return _render(
        request,
        "v2/inventory.html" if v2 else "inventory.html",
        items=items,
        groups=inventory.grouped_stock(items),
        usage=usage,
        receipts=receipts,
        kinds=inventory.USAGE_KINDS,
        can_receive=inventory.can_receive(request.state.agent),
        today=today().strftime("%Y-%m-%d"),
    )


@router.get("/inventory/search-customers")
def inventory_search_customers(request: Request):
    if not auth.can(request.state.agent, "inventory"):
        return JSONResponse({"customers": []}, status_code=403)
    q = (request.query_params.get("q") or "").strip()
    with connection() as conn:
        rows = settlements.search_cash_customers(conn, q)
    return JSONResponse({"customers": rows})


@router.post("/inventory/receive")
def inventory_receive(
    request: Request,
    item_id: int = Form(...),
    qty: str = Form(...),
    amount: str = Form(""),
    received_on: str = Form(""),
    note: str = Form(""),
):
    if not inventory.can_receive(request.state.agent):
        return _forbidden("Only admin can add stock from an order.")
    actor = (request.state.agent or {}).get("name")
    try:
        with transaction() as conn:
            result = inventory.receive(
                conn,
                item_id=item_id,
                qty_raw=qty,
                amount_raw=amount,
                received_on=received_on,
                note=note,
                actor=actor,
            )
    except inventory.InventoryError as exc:
        return _redirect("/inventory", flash=str(exc), level="err")
    return _redirect(
        "/inventory",
        flash=f"Added {inventory.qty_label(result['qty'], result['item']['unit'])} of {result['item']['name']}.",
    )


@router.post("/inventory/receive-file")
async def inventory_receive_file(request: Request, file: UploadFile = File(...)):
    if not inventory.can_receive(request.state.agent):
        return _forbidden("Only admin can add stock from an order.")
    raw = await file.read()
    actor = (request.state.agent or {}).get("name")
    try:
        with transaction() as conn:
            rows = inventory.parse_receive_file(conn, raw)
            summary = inventory.apply_receive_rows(conn, rows, actor=actor)
    except inventory.InventoryError as exc:
        return _redirect("/inventory", flash=str(exc), level="err")
    extra = ""
    if summary["errors"]:
        extra = " " + "; ".join(summary["errors"][:3])
    level = "ok" if summary["ok"] else "err"
    return _redirect(
        "/inventory",
        flash=f"Order file: {summary['ok']} line(s) added, {summary['skipped']} skipped.{extra}",
        level=level,
    )


@router.post("/inventory/use")
def inventory_use(
    request: Request,
    item_id: int = Form(...),
    qty: str = Form(...),
    kind: str = Form(...),
    customer_id: str = Form(""),
    note: str = Form(""),
):
    if not auth.can(request.state.agent, "inventory"):
        return _forbidden()
    cid = int(customer_id) if str(customer_id).strip().isdigit() else None
    try:
        with transaction() as conn:
            item = inventory.get_item(conn, item_id)
            if item is None:
                raise inventory.InventoryError("That item is not in the list.")
            if not inventory.item_visible(item, _inventory_scope(request)):
                raise inventory.InventoryError("That item is not in your stock list.")
            result = inventory.use_item(
                conn,
                item_id=item_id,
                qty_raw=qty,
                kind=kind,
                customer_id=cid,
                note=note,
                agent=request.state.agent,
            )
    except inventory.InventoryError as exc:
        return _redirect("/inventory", flash=str(exc), level="err")
    return _redirect(
        "/inventory",
        flash=f"Logged {inventory.qty_label(result['qty'], result['item']['unit'])} {result['item']['name']} · {result['who']}.",
    )


@router.get("/inventory/items/{item_id}", response_class=HTMLResponse)
def inventory_item_page(request: Request, item_id: int):
    if not auth.can(request.state.agent, "inventory"):
        return _forbidden()
    with connection() as conn:
        item = inventory.get_item(conn, item_id)
        if item is None or not inventory.item_visible(item, _inventory_scope(request)):
            return _redirect("/inventory", flash="That item is not in your list.", level="err")
        receipts = (
            inventory.recent_receipts(conn, limit=40, item_id=item_id)
            if inventory.can_receive(request.state.agent)
            else []
        )
        usage = inventory.recent_usage(conn, limit=60, item_id=item_id)
    v2 = request.cookies.get("vk_ui") == "v2"
    return _render(
        request,
        "v2/inventory_item.html" if v2 else "inventory_item.html",
        item=item,
        receipts=receipts,
        usage=usage,
        kinds=inventory.USAGE_KINDS,
        can_receive=inventory.can_receive(request.state.agent),
    )


# --------------------------------------------------------------------------- #
# Customers
# --------------------------------------------------------------------------- #

@router.get("/customers")
def customers_list(request: Request):
    params = request.query_params
    q = params.get("q", "")
    provider = auth.scoped_provider(request.state.agent, params.get("provider", ""))
    status = params.get("status", "")
    area = params.get("area", "")
    view = params.get("view", "")
    # Name/login search must find the same people as the owner, not stay on Expired.
    if (q or "").strip() and view in ("expired", "expiring"):
        view = ""
    railtel_account = params.get("railtel_account", "")
    sort, late_days = _parse_late_sort(params)
    export = wants_csv(request)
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
            sort=sort,
            late_days=late_days,
            export_all=export,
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
    if export:
        return list_exports.customers_csv(
            result["rows"], scope=auth.agent_provider_scope(request.state.agent) or ""
        )
    list_params = {
        "q": q,
        "provider": provider,
        "status": status,
        "area": area,
        "view": view,
        "railtel_account": railtel_account,
        "sort": sort,
        "late_days": late_days or "",
    }
    list_qs = _list_qs(**list_params)
    filter_q = _list_qs(
        q=q, provider=provider, status=status, area=area, railtel_account=railtel_account, sort=sort,
        late_days=late_days or "",
    )
    dealer_filter_q = _list_qs(
        q=q, provider=provider, status=status, area=area, sort=sort, late_days=late_days or "",
    )
    return _render(
        request,
        "customers.html",
        result=result,
        q=q,
        provider=provider,
        status=status,
        area=area,
        view=view,
        railtel_account=railtel_account,
        sort=sort,
        late_days=late_days,
        providers=filter_providers(),
        areas=areas,
        none_area=repo.NONE_AREA,
        filter_q=filter_q,
        dealer_filter_q=dealer_filter_q,
        list_qs=list_qs,
        export_href=export_url("/customers", **list_params),
        fixed_provider=auth.agent_provider_scope(request.state.agent),
    )


@router.get("/stbs")
def hathway_stbs(request: Request):
    params = request.query_params
    q = params.get("q", "")
    view = params.get("view", "running")
    export = wants_csv(request)
    with connection() as conn:
        mapping = repo.hathway_mapping_stats(conn)
        result = repo.list_hathway_stbs(
            conn,
            query=q,
            view=view,
            page=int(params.get("page", 1) or 1),
            export_all=export,
        )
    if export:
        return list_exports.stbs_csv(result["rows"])
    return _render(
        request,
        "stbs.html",
        result=result,
        mapping=mapping,
        q=q,
        view=result["view"],
        providers_tab="hathway",
        export_href=export_url("/stbs", q=q, view=result["view"]),
    )


def _stb_lookup_allowed(request: Request) -> bool:
    agent = request.state.agent
    return auth.can(agent, "customers_view") and auth.agent_provider_scope(agent) in (
        None,
        "hathway",
    )


@router.get("/stbs/lookup")
def stb_lookup_page(request: Request):
    if not _stb_lookup_allowed(request):
        return _forbidden()
    return _render(
        request,
        "stb_lookup.html",
        ids_text="",
        rows=None,
        max_ids=repo.STB_BULK_LOOKUP_MAX,
        providers_tab="hathway",
    )


@router.post("/stbs/lookup")
def stb_lookup_run(request: Request, ids: str = Form(""), export: str = Form("")):
    if not _stb_lookup_allowed(request):
        return _forbidden()
    wanted = repo.parse_stb_ids(ids)
    with connection() as conn:
        rows = repo.stb_bulk_lookup(
            conn, wanted, hide_owner=bool(auth.collector_id_for(request.state.agent))
        )
    if export == "csv":
        return list_exports.stb_lookup_csv(rows)
    found_ids = {r["input_id"] for r in rows if r.get("found")}
    return _render(
        request,
        "stb_lookup.html",
        ids_text=ids,
        rows=rows,
        searched=len(wanted[: repo.STB_BULK_LOOKUP_MAX]),
        truncated=len(wanted) > repo.STB_BULK_LOOKUP_MAX,
        found_count=len(found_ids),
        customer_count=len({r["customer_id"] for r in rows if r.get("found")}),
        max_ids=repo.STB_BULK_LOOKUP_MAX,
        providers_tab="hathway",
    )


@router.get("/stbs/expiry-report")
def hathway_expiry_report(request: Request):
    if not auth.can(request.state.agent, "customers_view"):
        return _forbidden()
    params = request.query_params
    date_from = (params.get("from") or "").strip()
    date_to = (params.get("to") or "").strip()
    on_day = (params.get("on") or "").strip()
    if not date_from and not date_to and not on_day:
        date_from = add_days(today(), -2).strftime("%Y-%m-%d")
        date_to = add_days(today(), 14).strftime("%Y-%m-%d")
    day_rows = []
    with connection() as conn:
        buckets = hathway_expiry_sync.expiry_report_buckets(
            conn, date_from=date_from, date_to=date_to
        )
        if on_day:
            day_rows = hathway_expiry_sync.expiry_report_day(conn, on_day)
    return _render(
        request,
        "hathway_expiry_report.html",
        buckets=buckets,
        day_rows=day_rows,
        date_from=date_from,
        date_to=date_to,
        on_day=on_day,
        providers_tab="hathway",
    )


@router.get("/iptv")
def iptv_page(request: Request):
    params = request.query_params
    q = params.get("q", "")
    view = params.get("view", "all")
    sort, late_days = _parse_late_sort(params)
    export = wants_csv(request)
    with connection() as conn:
        stats = repo.iptv_stats(conn)
        result = repo.list_iptv_subscriptions(
            conn,
            query=q,
            view=view,
            page=int(params.get("page", 1) or 1),
            sort=sort,
            late_days=late_days,
            export_all=export,
        )
        packages = repo.list_packages(conn, provider="iptv", only_active=True)
    if export:
        return list_exports.prepaid_csv(result["rows"], filename="iptv.csv", provider="iptv")
    list_params = {"q": q, "view": result["view"], "sort": sort, "late_days": late_days or ""}
    return _render(
        request,
        "iptv.html",
        result=result,
        stats=stats,
        q=q,
        view=result["view"],
        sort=sort,
        late_days=late_days,
        list_qs=_list_qs(**list_params),
        packages=packages,
        providers_tab="iptv",
        provider_actions=PROVIDER_ACTIONS.get("iptv", ()),
        export_href=export_url("/iptv", **list_params),
    )


@router.post("/iptv/subscribe")
def iptv_subscribe(
    request: Request,
    package_name: str = Form(...),
    phone: str = Form(...),
    name: str = Form(...),
    state: str = Form("Karnataka"),
    city: str = Form(""),
    address: str = Form(""),
    pincode: str = Form(""),
    expiry_date: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden("You cannot add IPTV subscriptions.")
    expiry_norm, expiry_err = normalise_expiry_input(expiry_date)
    if expiry_err:
        return _redirect("/iptv", flash=expiry_err, level="err")
    job_id = None
    try:
        with transaction() as conn:
            result = iptv_plans.subscribe_iptv(
                conn,
                name=name,
                phone=phone,
                pack=package_name,
                expiry=expiry_norm,
                address=address,
                city=city,
                state=state,
                pincode=pincode,
            )
            log_activity(
                conn,
                "iptv_subscribed",
                f"ANT IPTV {package_name} for {phone.strip()}",
                customer_id=result["customer_id"],
                connection_id=result["connection_id"],
            )
            if not result["updated"] and auth.can(request.state.agent, "portal_actions"):
                job_id = job_queue.enqueue_job(
                    conn,
                    connection_id=result["connection_id"],
                    action="subscribe",
                    requested_by=_job_by(request),
                    needs_confirmation=False,
                )
    except ValueError as exc:
        return _redirect("/iptv", flash=str(exc), level="err")
    except Exception as exc:
        return _redirect("/iptv", flash=f"Could not add subscription: {exc}", level="err")
    verb = "updated" if result["updated"] else "added"
    extra = ""
    if job_id:
        extra = " " + _job_flash("subscribe", job_id, "iptv")
    return _redirect(
        f"/customers/{result['customer_id']}",
        flash=f"IPTV subscription {verb}.{extra}",
    )


@router.get("/ott")
def ott_page(request: Request):
    params = request.query_params
    q = params.get("q", "")
    view = params.get("view", "all")
    sort, late_days = _parse_late_sort(params)
    export = wants_csv(request)
    with connection() as conn:
        stats = repo.ott_stats(conn)
        result = repo.list_ott_subscriptions(
            conn,
            query=q,
            view=view,
            page=int(params.get("page", 1) or 1),
            sort=sort,
            late_days=late_days,
            export_all=export,
        )
        packages = repo.list_packages(conn, provider="ott", only_active=True)
    if export:
        return list_exports.prepaid_csv(result["rows"], filename="ott.csv", provider="ott")
    list_params = {"q": q, "view": result["view"], "sort": sort, "late_days": late_days or ""}
    return _render(
        request,
        "ott.html",
        result=result,
        stats=stats,
        q=q,
        view=result["view"],
        sort=sort,
        late_days=late_days,
        list_qs=_list_qs(**list_params),
        packages=packages,
        providers_tab="ott",
        provider_actions=PROVIDER_ACTIONS.get("ott", ()),
        export_href=export_url("/ott", **list_params),
    )


@router.post("/ott/sync")
def ott_sync(request: Request):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot sync the SmartPlay portal.")
    with transaction() as conn:
        job_id = job_queue.enqueue_provider_job(
            conn, provider="ott", action="sync", requested_by=_job_by(request)
        )
        busy_note = _exclusive_busy_note(conn, "sync", job_id)
    return _redirect(
        "/ott",
        flash=_job_flash("sync", job_id, "ott", busy_note=busy_note)
        + " The page will fill once the worker finishes (one SmartPlay login).",
    )


@router.post("/ott/subscribe")
def ott_subscribe(
    request: Request,
    package_name: str = Form(...),
    phone: str = Form(...),
    name: str = Form(...),
    state: str = Form("Karnataka"),
    city: str = Form(""),
    address: str = Form(""),
    pincode: str = Form(""),
    expiry_date: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden("You cannot add OTT subscriptions.")
    expiry_norm, expiry_err = normalise_expiry_input(expiry_date)
    if expiry_err:
        return _redirect("/ott", flash=expiry_err, level="err")
    try:
        with transaction() as conn:
            result = ott_plans.subscribe_ott(
                conn,
                name=name,
                phone=phone,
                pack=package_name,
                expiry=expiry_norm,
                address=address,
                city=city,
                state=state,
                pincode=pincode,
            )
            log_activity(
                conn,
                "ott_subscribed",
                f"SmartPlay OTT {package_name} for {phone.strip()}",
                customer_id=result["customer_id"],
                connection_id=result["connection_id"],
            )
    except ValueError as exc:
        return _redirect("/ott", flash=str(exc), level="err")
    except Exception as exc:
        return _redirect("/ott", flash=f"Could not add subscription: {exc}", level="err")
    verb = "updated" if result["updated"] else "added"
    return _redirect(
        f"/customers/{result['customer_id']}",
        flash=f"OTT subscription {verb}.",
    )


@router.get("/customers/new", response_class=HTMLResponse)
def customer_new_form(request: Request):
    with connection() as conn:
        packages = repo.list_packages(conn, only_active=True)
        areas = repo.list_area_options(conn)
    return _render(request, "customer_form.html", customer=None, packages=packages,
                   providers=enabled_providers(), areas=areas)


@router.post("/customers/new")
def customer_create(
    request: Request,
    name: str = Form(...),
    code: str = Form(""),
    phone: str = Form(""),
    alt_phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    area: str = Form(""),
    sub_area: str = Form(""),
    pincode: str = Form(""),
    notes: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    stamp = now_iso()
    with transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO customers(code, name, phone, alt_phone, email, address, area, sub_area, "
            "pincode, status, notes, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
            (
                code.strip() or None,
                name.strip(),
                phone.strip(),
                alt_phone.strip(),
                email.strip(),
                address.strip(),
                area.strip() or default_town(),
                sub_area.strip(),
                pincode.strip(),
                notes.strip(),
                stamp,
                stamp,
            ),
        )
        customer_id = int(cursor.lastrowid)
        log_activity(conn, "customer_created", f"Customer '{name.strip()}' added",
                     customer_id=customer_id)
    return _redirect(f"/customers/{customer_id}", flash="Customer added. Now add a connection.")


@router.get("/customers/{customer_id}", response_class=HTMLResponse)
def customer_detail(request: Request, customer_id: int):
    bix_kind = (request.query_params.get("bix") or "").strip()
    if bix_kind not in {"payment", "bill", "adjustment", "other"}:
        bix_kind = ""
    with connection() as conn:
        customer = repo.get_customer(conn, customer_id)
        if customer is None:
            return _render(request, "not_found.html", what="Customer")
        if not auth.customer_accessible(conn, request.state.agent, customer):
            return _forbidden("This customer is outside your access.")
        connections = auth.scoped_connections(
            request.state.agent, repo.customer_connections(conn, customer_id)
        )
        ledger = billing.customer_ledger(conn, customer_id)
        due_scale = auth.showcase_due_scale(conn, request.state.agent)
        if due_scale < 1:
            ledger = auth.apply_showcase_dues(
                dict(ledger), due_scale, keys=("due_paise", "outstanding_paise", "net_due_paise")
            )
        bills = repo.customer_bills(conn, customer_id)
        payments = repo.customer_payments(conn, customer_id)
        jobs = _with_job_creator(repo.customer_jobs(conn, customer_id))
        packages = repo.list_packages(conn, only_active=True)
        statement = repo.customer_statement(conn, customer_id)
        this_month = today().strftime("%Y-%m")
        money_month = {
            "billed_paise": sum(
                e["debit_paise"] for e in statement
                if e["tag"] == "bill" and (e["at"] or "")[:7] == this_month
            ),
            "collected_paise": sum(
                e["credit_paise"] for e in statement
                if e["tag"] == "paid" and (e["at"] or "")[:7] == this_month
            ),
        }
        complaints = repo.attach_tagged_customers(
            conn, repo.list_complaints(conn, customer_id=customer_id, limit=20)
        )
        agents = repo.list_agents(conn)
        history = bix_history.customer_history(conn, customer_id, kind=bix_kind)
        followups = repo.customer_collect_later(conn, customer_id)
        railtel_invoices = repo.customer_railtel_invoices(conn, customer_id)
        portal_bill_by_conn = {}
        for inv in railtel_invoices:
            conn_id = inv["connection_id"]
            if conn_id and int(conn_id) not in portal_bill_by_conn:
                portal_bill_by_conn[int(conn_id)] = inv
        custom_plan = billing.customer_custom_plan(conn, customer_id)
        hathway_billing_settings = hathway_billing.customer_settings(conn, customer_id)
        plan_paise = int((custom_plan or {}).get("amount_paise") or 0)
        collect_quotes = {}
        for cn in connections:
            pkg = {
                "price_paise": cn["package_price_paise"],
                "gst_percentage": cn["package_gst"] if "package_gst" in cn.keys() else 0,
            }
            quote = billing.quoted_charge(cn, pkg)
            exp = parse_date(cn["effective_expiry"] or "")
            collect_quotes[int(cn["id"])] = {
                "provider": cn["provider"],
                "label": f"{PROVIDER_LABELS_VIEW.get(cn['provider'], cn['provider'])} · {cn['upstream_id'] or ''}",
                "total": quote["total_paise"],
                "base": quote["base_paise"],
                "gst": quote["gst_paise"],
                "rate": quote["gst_percentage"],
                "exclusive": quote["exclusive"],
                "expiry": fmt_date_display(exp) if exp else "",
                "days": (exp - today()).days if exp else None,
                "in_plan": bool(plan_paise) and billing.custom_plan_covers(custom_plan, cn["provider"]),
                "terminated": (cn["status"] or "") == "terminated",
            }
        usual_collect_paise = billing.customer_collect_paise(
            conn, customer_id, connections=connections,
        )
        default_collect_paise = billing.default_collect_amount_paise(
            conn, customer_id, connections=connections,
        )
        connection_charges = billing.connection_collect_lines(
            conn, customer_id, connections=connections,
        )
        connections_collect_total = sum(int(r["amount_paise"]) for r in connection_charges)
        plan_cover = billing.customer_cover(
            conn, customer_id, connections=connections, custom_plan=custom_plan
        )
        paid_through = billing.soonest_paid_through(connections)
        areas = repo.list_area_options(conn)
        pay_intents = public_pay.customer_pay_intents(conn, customer_id)
        pay_intents_open = [
            pi for pi in pay_intents if (pi["status"] or "") in {"pending", "customer_marked"}
        ]
        hw_ids = [int(c["id"]) for c in connections if c["provider"] == "hathway"]
        hw_placed = hathway_network.placements(conn, hw_ids)
        hw_choices = hathway_network.node_choices(conn) if hw_ids else []
        location_token = customer_location.ensure_location_token(conn, customer_id)
        from ..gtpl_packages import load_catalog

        gtpl_packages = load_catalog(conn)

    location_url = customer_location.public_customer_url(location_token, request)
    location_providers = customer["providers"] if "providers" in customer.keys() else ""
    from ..brand import google_review_url

    with connection() as conn:
        review_url = google_review_url(conn)
    location_share_text = customer_location.share_message(
        customer["name"], location_url, location_providers, review_url
    )
    location_wa = customer_location.whatsapp_share_url(
        customer["name"], customer["phone"], location_url, location_providers, review_url
    )

    # One datalist per provider, rendered once and shared by every form on the page.
    plan_names: dict[str, list[str]] = {p: [] for p in PROVIDERS}
    for row in packages:
        plan_names.setdefault(row["provider"], []).append(row["name"])

    # Portal buttons are hidden for ids the provider could never match.
    id_problems = {
        int(row["id"]): id_problem(row["provider"], row["upstream_id"] or "")
        for row in connections
    }

    return _render(
        request,
        "customer_detail.html",
        customer=customer,
        connections=connections,
        ledger=ledger,
        bills=bills,
        payments=payments,
        jobs=jobs,
        statement=list(reversed(statement)),
        money_month=money_month,
        plan_names=plan_names,
        providers=enabled_providers(),
        provider_actions={
            key: actions for key, actions in PROVIDER_ACTIONS.items() if provider_enabled(key)
        },
        gtpl_packages=gtpl_packages,
        destructive_actions=DESTRUCTIVE_ACTIONS,
        id_problems=id_problems,
        payment_modes=PAYMENT_MODES,
        connection_statuses=CONNECTION_STATUSES,
        complaints=complaints,
        complaint_groups=repo.complaint_groups_for(connections),
        complaint_types=repo.COMPLAINT_TYPES,
        complaint_group_labels=repo.COMPLAINT_GROUP_LABELS,
        hw_placed=hw_placed,
        hw_choices=hw_choices,
        agents=agents,
        bix_history=history,
        bix_kind=bix_kind,
        followups=followups,
        railtel_invoices=railtel_invoices,
        portal_bill_by_conn=portal_bill_by_conn,
        public_base_url=settings.public_base_url or str(request.base_url).rstrip("/"),
        collect_quotes=collect_quotes,
        usual_collect_paise=usual_collect_paise,
        default_collect_paise=default_collect_paise,
        connection_charges=connection_charges,
        connections_collect_total=connections_collect_total,
        custom_plan=custom_plan,
        hathway_billing=hathway_billing_settings,
        plan_cover=plan_cover,
        paid_through=paid_through,
        plan_bundles=billing.plan_bundles_for(enabled_providers()),
        plan_example=billing.plan_example_for(enabled_providers()),
        plan_terms=PLAN_TERMS,
        free_reasons=billing.FREE_REASONS,
        owner_reasons=billing.OWNER_REASONS,
        maps_nav=maps_nav_url(customer["lat"], customer["lng"])
        if customer["lat"] is not None and customer["lng"] is not None else "",
        maps_view=maps_view_url(customer["lat"], customer["lng"])
        if customer["lat"] is not None and customer["lng"] is not None else "",
        location_url=location_url,
        location_wa=location_wa,
        location_share_text=location_share_text,
        areas=areas,
        pay_intents=pay_intents,
        pay_intents_open=pay_intents_open,
    )


@router.post("/customers/{customer_id}/whatsapp")
def customer_send_whatsapp(
    request: Request,
    customer_id: int,
    kind: str = Form(...),
    connection_id: str = Form(""),
):
    if not auth.can(request.state.agent, "customer_whatsapp"):
        return _forbidden("You cannot send WhatsApp to customers.")
    from ..messaging import (
        expired_whatsapp_url,
        payment_received_whatsapp_url,
        renewed_whatsapp_url,
    )

    conn_id = int(connection_id) if connection_id.strip().isdigit() else None
    with connection() as conn:
        cust = repo.get_customer(conn, customer_id)
        if cust is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        provider = None
        upstream_id = None
        if conn_id:
            cn = conn.execute(
                "SELECT provider, upstream_id FROM connections WHERE id = ? AND customer_id = ?",
                (conn_id, customer_id),
            ).fetchone()
            provider = cn["provider"] if cn else None
            upstream_id = cn["upstream_id"] if cn else None
        expiry = repo.customer_renewal_expiry(
            conn, customer_id, connection_id=conn_id, provider=provider or ""
        )
    csv = None if provider else (cust["providers"] or None)
    kind = (kind or "").strip().lower()
    if kind == "payment":
        wa = payment_received_whatsapp_url(cust["name"], cust["phone"], provider, csv)
    elif kind == "renewed":
        wa = renewed_whatsapp_url(
            cust["name"],
            cust["phone"],
            provider,
            csv,
            connection_id=conn_id,
            upstream_id=upstream_id,
        )
    elif kind == "expired":
        wa = expired_whatsapp_url(
            cust["name"], cust["phone"], provider, csv, expiry=expiry or None
        )
    else:
        return _redirect(
            f"/customers/{customer_id}", flash="Unknown WhatsApp message.", level="err"
        )
    if not wa:
        return _redirect(
            f"/customers/{customer_id}",
            flash="Add a phone number on this customer first.",
            level="err",
        )
    return RedirectResponse(wa, status_code=303)


@router.post("/customers/{customer_id}/whatsapp/send")
def customer_send_whatsapp_now(
    request: Request,
    customer_id: int,
    kind: str = Form(...),
    connection_id: str = Form(""),
    next: str = Form(""),
):
    """Send a ready-made message from the office WhatsApp — no editing on the phone."""
    if not auth.can(request.state.agent, "customer_whatsapp"):
        return _forbidden("You cannot send WhatsApp to customers.")
    from ..whatsapp_notify import SEND_NOW_KINDS, queue_customer_message

    dest = _redirect_target(next, f"/customers/{customer_id}")
    conn_id = int(connection_id) if connection_id.strip().isdigit() else None
    provider = None
    with connection() as conn:
        cust = repo.get_customer(conn, customer_id)
        if cust is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        if not auth.customer_accessible(conn, request.state.agent, cust):
            return _forbidden("This customer is outside your access.")
        if conn_id:
            cn = conn.execute(
                "SELECT provider FROM connections WHERE id = ? AND customer_id = ?",
                (conn_id, customer_id),
            ).fetchone()
            provider = cn["provider"] if cn else None
            if cn is None:
                conn_id = None
    agent = request.state.agent or {}
    reason = queue_customer_message(
        customer_id=customer_id,
        kind=kind,
        connection_id=conn_id,
        provider=provider,
        agent_id=int(agent["id"]) if agent.get("id") else None,
    )
    label = SEND_NOW_KINDS.get((kind or "").strip().lower(), "WhatsApp")
    if reason:
        return _redirect(dest, flash=f"{label} not sent: {reason}", level="err")
    return _redirect(
        dest,
        flash=f"{label} is being sent to {cust['name']} from the office WhatsApp.",
    )


@router.post("/customers/{customer_id}/area")
def customer_set_area(
    request: Request,
    customer_id: int,
    sub_area: str = Form(""),
    sub_area_new: str = Form(""),
    next: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    value = (sub_area_new or sub_area or "").strip()
    if not value:
        return _redirect(
            _redirect_target(next, f"/customers/{customer_id}"),
            flash="Pick an area or type a new one (e.g. CN Road, BH Road).",
            level="err",
        )
    with transaction() as conn:
        if repo.get_customer(conn, customer_id) is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        conn.execute(
            "UPDATE customers SET sub_area = ?, "
            "area = COALESCE(NULLIF(trim(area), ''), ?), updated_at = ? WHERE id = ?",
            (value, default_town(), now_iso(), customer_id),
        )
        log_activity(conn, "area_set", f"Area set to {value}", customer_id=customer_id)
    return _redirect(
        _redirect_target(next, f"/customers/{customer_id}"),
        flash=f"Area set to {value}.",
    )


@router.post("/customers/{customer_id}/edit")
def customer_edit(
    request: Request,
    customer_id: int,
    name: str = Form(...),
    code: str = Form(""),
    phone: str = Form(""),
    alt_phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    area: str = Form(""),
    sub_area: str = Form(""),
    pincode: str = Form(""),
    status: str = Form("active"),
    notes: str = Form(""),
    collect_amount: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    with transaction() as conn:
        conn.execute(
            "UPDATE customers SET code = ?, name = ?, phone = ?, alt_phone = ?, email = ?, "
            "address = ?, area = ?, sub_area = ?, pincode = ?, status = ?, notes = ?, "
            "collect_paise = ?, custom_plan_amount_paise = ?, updated_at = ? "
            "WHERE id = ?",
            (
                code.strip() or None,
                name.strip(),
                phone.strip(),
                alt_phone.strip(),
                email.strip(),
                address.strip(),
                area.strip(),
                sub_area.strip(),
                pincode.strip(),
                status.strip() or "active",
                notes.strip(),
                to_paise(collect_amount) if (collect_amount or "").strip() else 0,
                to_paise(collect_amount) if (collect_amount or "").strip() else 0,
                now_iso(),
                customer_id,
            ),
        )
    return _redirect(f"/customers/{customer_id}", flash="Customer details saved.")


@router.post("/customers/{customer_id}/assigned-agent")
def customer_assigned_agent(
    request: Request,
    customer_id: int,
    assigned_agent_id: str = Form(""),
):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden("Only admins can override collector assignment.")
    raw = assigned_agent_id.strip()
    agent_id = int(raw) if raw.isdigit() else None
    with transaction() as conn:
        customer = repo.get_customer(conn, customer_id)
        if customer is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        if agent_id:
            row = conn.execute("SELECT id, name FROM agents WHERE id = ? AND active = 1", (agent_id,)).fetchone()
            if row is None:
                return _redirect(
                    f"/customers/{customer_id}",
                    flash="Agent not found.",
                    level="err",
                )
            repo.set_customer_assigned_agent(conn, customer_id, agent_id)
            log_activity(
                conn,
                "customer_agent_override",
                f"Collector override set to {row['name']}",
                customer_id=customer_id,
                actor=(request.state.agent or {}).get("name"),
            )
            flash = f"Customer assigned to {row['name']} (override area)."
        else:
            repo.set_customer_assigned_agent(conn, customer_id, None)
            log_activity(
                conn,
                "customer_agent_override",
                "Collector override cleared — area assignment applies",
                customer_id=customer_id,
                actor=(request.state.agent or {}).get("name"),
            )
            flash = "Override cleared — customer follows area assignment."
    return _redirect(f"/customers/{customer_id}", flash=flash)


@router.post("/customers/{customer_id}/custom-plan")
def customer_custom_plan_save(
    request: Request,
    customer_id: int,
    plan_name: str = Form(""),
    amount: str = Form(""),
    validity_days: str = Form(""),
    details: str = Form(""),
    bundle: str = Form(""),
):
    if not (
        auth.can(request.state.agent, "customers_edit")
        or auth.can(request.state.agent, "payments")
    ):
        return _forbidden("You cannot change this customer's plan.")
    with transaction() as conn:
        if repo.get_customer(conn, customer_id) is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        kind = (bundle or "").strip()
        allowed = {key for key, _label in billing.plan_bundles_for(enabled_providers(conn))}
        if kind and kind not in allowed:
            return _redirect(
                f"/customers/{customer_id}?tab=plan",
                flash="That service combination is not enabled for this operator.",
                level="err",
            )
        billing.set_customer_custom_plan(
            conn,
            customer_id,
            name=plan_name,
            amount_paise=to_paise(amount) if (amount or "").strip() else 0,
            validity_days=_parse_term_days(validity_days),
            details=details,
            bundle=bundle,
        )
        log_activity(conn, "custom_plan", "Customer plan saved", customer_id=customer_id)
    return _redirect(f"/customers/{customer_id}?tab=plan", flash="Customer plan saved. Collection and printed bills use this.")


@router.post("/customers/{customer_id}/hathway-billing")
def customer_hathway_billing_save(
    request: Request,
    customer_id: int,
    billing_type: str = Form("postpaid"),
    bill_frequency: str = Form("end_of_month"),
    bill_days: str = Form("30"),
    bill_day: str = Form("1"),
):
    if not (
        auth.can(request.state.agent, "customers_edit")
        or auth.can(request.state.agent, "payments")
    ):
        return _forbidden("You cannot change Hathway billing.")
    with transaction() as conn:
        if repo.get_customer(conn, customer_id) is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        try:
            saved = hathway_billing.save_customer_settings(
                conn,
                customer_id,
                billing_type=billing_type,
                frequency=bill_frequency,
                days=bill_days,
                month_day=bill_day,
            )
        except ValueError as exc:
            return _redirect(
                f"/customers/{customer_id}?tab=plan",
                flash=str(exc),
                level="err",
            )
        freq_label = {
            "end_of_month": "end of month",
            "days": f"every {saved['days']} days",
            "month_date": f"day {saved['month_day']} of the month",
        }.get(saved["frequency"], saved["frequency"])
        log_activity(
            conn,
            "hathway_billing",
            f"Hathway billing set to {saved['billing_type']}, {freq_label}",
            customer_id=customer_id,
        )
    return _redirect(
        f"/customers/{customer_id}?tab=plan",
        flash=f"Hathway billing saved: {saved['billing_type']}, {freq_label}.",
    )


@router.post("/customers/{customer_id}/location")
def customer_save_location(
    request: Request,
    customer_id: int,
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    paste: str = Form(""),
    next: str = Form(""),
):
    if not (auth.can(request.state.agent, "customers_view") or auth.can(request.state.agent, "customers_edit")):
        return _forbidden("You cannot save a house location.")
    parsed = None
    try:
        if lat.strip() and lng.strip():
            parsed = (float(lat.strip()), float(lng.strip()))
            if abs(parsed[0]) > 90 or abs(parsed[1]) > 180:
                parsed = None
    except ValueError:
        parsed = None
    if parsed is None:
        parsed = parse_geo(paste)
    if parsed is None:
        return _redirect(
            _redirect_target(next, f"/customers/{customer_id}"),
            flash="Could not read a location. Allow GPS, or paste coordinates / a Google Maps link.",
            level="err",
        )
    acc = None
    try:
        if accuracy.strip():
            acc = float(accuracy.strip())
    except ValueError:
        acc = None
    agent = request.state.agent or {}
    actor = agent.get("name") or settings.operator
    with transaction() as conn:
        if repo.get_customer(conn, customer_id) is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        conn.execute(
            "UPDATE customers SET lat = ?, lng = ?, geo_accuracy = ?, geo_at = ?, geo_by = ?, "
            "updated_at = ? WHERE id = ?",
            (parsed[0], parsed[1], acc, now_iso(), actor, now_iso(), customer_id),
        )
        agent_id = (request.state.agent or {}).get("id")
        if agent_id:
            field.record_location(
                conn,
                agent_id=int(agent_id),
                lat=parsed[0],
                lng=parsed[1],
                accuracy=acc,
                source="house",
                customer_id=customer_id,
            )
        log_activity(
            conn,
            "location_saved",
            f"House location saved ({parsed[0]:.5f}, {parsed[1]:.5f})",
            customer_id=customer_id,
        )
    return _redirect(
        _redirect_target(next, f"/customers/{customer_id}"),
        flash="House location saved. The next agent can open it in Google Maps.",
    )


@router.post("/customers/{customer_id}/location/clear")
def customer_clear_location(request: Request, customer_id: int):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden("You cannot remove a house location.")
    with transaction() as conn:
        conn.execute(
            "UPDATE customers SET lat = NULL, lng = NULL, geo_accuracy = NULL, "
            "geo_at = NULL, geo_by = NULL, updated_at = ? WHERE id = ?",
            (now_iso(), customer_id),
        )
        log_activity(conn, "location_cleared", "House location removed", customer_id=customer_id)
    return _redirect(f"/customers/{customer_id}", flash="House location removed.")


@router.post("/customers/{customer_id}/delete")
def customer_delete(request: Request, customer_id: int):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    with transaction() as conn:
        row = conn.execute("SELECT name FROM customers WHERE id = ?", (customer_id,)).fetchone()
        conn.execute("DELETE FROM customers WHERE id = ?", (customer_id,))
        if row:
            log_activity(conn, "customer_deleted", f"Customer '{row['name']}' deleted")
    return _redirect("/customers", flash="Customer deleted.")


# --------------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------------- #

@router.post("/customers/{customer_id}/connections")
def connection_add(
    request: Request,
    customer_id: int,
    provider: str = Form(...),
    upstream_id: str = Form(...),
    card_number: str = Form(""),
    package_name: str = Form(""),
    label: str = Form(""),
    amount: str = Form(""),
    validity_days: str = Form(""),
    expiry_date: str = Form(""),
    notes: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    provider = provider.strip().lower()
    if provider not in PROVIDERS:
        return _redirect(f"/customers/{customer_id}", flash="Unknown provider.", level="err")
    if not provider_enabled(provider):
        return _redirect(f"/customers/{customer_id}", flash=disabled_message(provider), level="err")
    stb = normalise_upstream_id(provider, upstream_id)
    if not stb:
        return _redirect(
            f"/customers/{customer_id}",
            flash="Enter the OTT/IPTV phone, Railtel login, or Hathway STB.",
            level="err",
        )
    expiry_norm, expiry_err = normalise_expiry_input(expiry_date)
    if expiry_err:
        return _redirect(f"/customers/{customer_id}", flash=expiry_err, level="err")

    stamp = now_iso()
    try:
        with transaction() as conn:
            existing = conn.execute(
                "SELECT cn.customer_id, cn.upstream_id, c.name AS customer_name "
                "FROM connections cn JOIN customers c ON c.id = cn.customer_id "
                "WHERE cn.provider = ? AND lower(trim(cn.upstream_id)) = lower(?)",
                (provider, stb),
            ).fetchone()
            if existing:
                if int(existing["customer_id"]) == customer_id:
                    return _redirect(
                        f"/customers/{customer_id}",
                        flash=(
                            f"{stb} is already on this customer. A second {PROVIDER_LABELS[provider]} "
                            f"line needs a different login. Household collect amount is the "
                            f"Custom plan on the Plan tab — not a second copy of the same login."
                        ),
                        level="err",
                    )
                return _redirect(
                    f"/customers/{customer_id}",
                    flash=(
                        f"{stb} is already on {existing['customer_name']} "
                        f"(#{existing['customer_id']}). Each {PROVIDER_LABELS[provider]} "
                        f"login can only exist once."
                    ),
                    level="err",
                )
            pkg_id, unknown_plan = _resolve_package_id(conn, provider, package_name)
            billing_type = billing.billing_type_for(provider)
            conn.execute(
                "INSERT INTO connections(customer_id, provider, upstream_id, card_number, "
                "package_id, label, status, billing_type, amount_paise, validity_days, "
                "expiry_date, upstream_plan_name, notes, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    customer_id,
                    provider,
                    stb,
                    card_number.strip(),
                    pkg_id,
                    label.strip(),
                    billing_type,
                    to_paise(amount),
                    _parse_term_days(validity_days),
                    expiry_norm,
                    package_name.strip(),
                    notes.strip(),
                    stamp,
                    stamp,
                ),
            )
            log_activity(
                conn,
                "connection_added",
                f"{PROVIDER_LABELS[provider]} connection {stb} added",
                customer_id=customer_id,
            )
    except sqlite3.IntegrityError:
        return _redirect(
            f"/customers/{customer_id}",
            flash=f"{stb} is already on the platform. Use a different login for a second line.",
            level="err",
        )
    except Exception as exc:
        return _redirect(
            f"/customers/{customer_id}",
            flash=f"Could not add connection: {exc}",
            level="err",
        )
    if unknown_plan:
        return _redirect(
            f"/customers/{customer_id}",
            flash=f"Connection added. Plan '{package_name.strip()}' is not in the catalog yet — "
                  f"add it under Plans if you want automatic billing amounts.",
        )
    return _redirect(f"/customers/{customer_id}", flash="Connection added.")


@router.post("/connections/{connection_id}/edit")
def connection_edit(
    request: Request,
    connection_id: int,
    upstream_id: str = Form(...),
    card_number: str = Form(""),
    package_name: str = Form(""),
    label: str = Form(""),
    status: str = Form("active"),
    amount: str = Form(""),
    validity_days: str = Form(""),
    expiry_date: str = Form(""),
    notes: str = Form(""),
    discount: str | None = Form(None),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    try:
        with transaction() as conn:
            row = conn.execute(
                "SELECT customer_id, provider, upstream_id, discount_paise FROM connections WHERE id = ?",
                (connection_id,),
            ).fetchone()
            if row is None:
                return _redirect("/customers", flash="Connection not found.", level="err")
            customer_id = int(row["customer_id"])
            provider = (row["provider"] or "").strip().lower()
            stb = normalise_upstream_id(provider, upstream_id)
            if not stb:
                return _redirect(
                    f"/customers/{customer_id}",
                    flash="Enter the OTT/IPTV phone, Railtel login, or Hathway STB.",
                    level="err",
                )
            if stb.lower() != str(row["upstream_id"] or "").strip().lower():
                existing = conn.execute(
                    "SELECT cn.id, cn.customer_id, cn.upstream_id, c.name AS customer_name "
                    "FROM connections cn JOIN customers c ON c.id = cn.customer_id "
                    "WHERE cn.provider = ? AND lower(trim(cn.upstream_id)) = lower(?) "
                    "AND cn.id != ?",
                    (provider, stb, connection_id),
                ).fetchone()
                if existing:
                    return _redirect(
                        f"/customers/{customer_id}",
                        flash=(
                            f"{stb} is already on {existing['customer_name']} "
                            f"(#{existing['customer_id']}). Each {PROVIDER_LABELS.get(provider, provider)} "
                            f"login can only exist once — open that customer instead of renaming this line."
                        ),
                        level="err",
                    )
            pkg_id, unknown_plan = _resolve_package_id(conn, provider, package_name)
            expiry_norm, expiry_err = normalise_expiry_input(expiry_date)
            if expiry_err:
                return _redirect(f"/customers/{customer_id}", flash=expiry_err, level="err")
            conn.execute(
                "UPDATE connections SET upstream_id = ?, card_number = ?, package_id = ?, label = ?, "
                "status = ?, billing_type = ?, amount_paise = ?, validity_days = ?, expiry_date = ?, "
                "upstream_plan_name = ?, notes = ?, updated_at = ? WHERE id = ?",
                (
                    stb,
                    card_number.strip(),
                    pkg_id,
                    label.strip(),
                    status.strip() or "active",
                    billing.billing_type_for(provider),
                    to_paise(amount),
                    _parse_term_days(validity_days),
                    expiry_norm,
                    package_name.strip(),
                    notes.strip(),
                    now_iso(),
                    connection_id,
                ),
            )
            if discount is not None:
                old_discount = int(row["discount_paise"] or 0)
                new_discount = max(0, to_paise(discount) or 0)
                if new_discount != old_discount:
                    conn.execute(
                        "UPDATE connections SET discount_paise = ? WHERE id = ?",
                        (new_discount, connection_id),
                    )
                    log_activity(
                        conn,
                        "connection_discount",
                        f"{row['upstream_id']} monthly discount ₹{old_discount / 100:g} → ₹{new_discount / 100:g}",
                        actor=(request.state.agent or {}).get("name") or "",
                        customer_id=customer_id,
                        connection_id=connection_id,
                    )
    except sqlite3.IntegrityError:
        return _redirect(
            f"/customers/{customer_id}" if "customer_id" in locals() else "/customers",
            flash=f"{upstream_id.strip()} is already on the platform. Use a different login.",
            level="err",
        )
    except Exception as exc:
        return _redirect(
            f"/customers/{customer_id}" if "customer_id" in locals() else "/customers",
            flash=f"Could not save connection: {exc}",
            level="err",
        )
    if unknown_plan:
        return _redirect(
            f"/customers/{customer_id}",
            flash=f"Saved. Plan '{package_name.strip()}' is not in the catalog — "
                  f"add it under Plans for catalog pricing.",
        )
    return _redirect(f"/customers/{customer_id}", flash="Connection saved.")


@router.post("/connections/{connection_id}/owner")
def connection_owner(
    request: Request,
    connection_id: int,
    owner_reason: str = Form(""),
    owner_note: str = Form(""),
):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, upstream_id FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if row is None:
            return _redirect("/customers", flash="Connection not found.", level="err")
        customer_id = int(row["customer_id"])
        reason = (owner_reason or "").strip().lower()
        billing.set_connection_owner(conn, connection_id, reason, owner_note)
        label = billing.OWNER_REASONS.get(reason, "")
        log_activity(
            conn,
            "owner_collected",
            f"{row['upstream_id']} marked owner collected ({label})" if label
            else f"{row['upstream_id']} is no longer owner collected",
            actor=(request.state.agent or {}).get("name") or "",
            customer_id=customer_id,
            connection_id=connection_id,
        )
    if not label:
        return _redirect(f"/customers/{customer_id}", flash="Owner collected removed — agents will see this customer again.")
    return _redirect(
        f"/customers/{customer_id}",
        flash=f"Marked owner collected ({label}). Hidden from collection agents.",
    )


@router.post("/connections/{connection_id}/free")
def connection_free(
    request: Request,
    connection_id: int,
    free_reason: str = Form(""),
    free_note: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, upstream_id FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if row is None:
            return _redirect("/customers", flash="Connection not found.", level="err")
        customer_id = int(row["customer_id"])
        reason = (free_reason or "").strip().lower()
        cancelled = billing.set_connection_free(conn, connection_id, reason, free_note)
        billing.reconcile_customer(conn, customer_id)
        label = billing.FREE_REASONS.get(reason, "")
        log_activity(
            conn,
            "free_stb",
            f"{row['upstream_id']} marked free STB ({label})" if label
            else f"{row['upstream_id']} is no longer a free STB",
            actor=(request.state.agent or {}).get("name") or "",
            customer_id=customer_id,
            connection_id=connection_id,
        )
    if not label:
        return _redirect(f"/customers/{customer_id}", flash="Free STB removed — renewals will be charged again.")
    msg = f"Marked as free STB ({label}). Renewals will not be charged."
    if cancelled:
        msg += f" {cancelled} unpaid bill{'s' if cancelled != 1 else ''} cancelled."
    return _redirect(f"/customers/{customer_id}", flash=msg)


@router.post("/connections/{connection_id}/delete")
def connection_delete(request: Request, connection_id: int):
    if not auth.can(request.state.agent, "customers_edit"):
        return _forbidden()
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, upstream_id FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        if row is None:
            return _redirect("/customers", flash="Connection not found.", level="err")
        customer_id = int(row["customer_id"])
        conn.execute("DELETE FROM connections WHERE id = ?", (connection_id,))
        log_activity(
            conn, "connection_deleted", f"Connection {row['upstream_id']} removed",
            customer_id=customer_id,
        )
    return _redirect(f"/customers/{customer_id}", flash="Connection removed.")


@router.post("/connections/{connection_id}/action")
def connection_action(
    request: Request,
    connection_id: int,
    action: str = Form(...),
    next: str = Form(""),
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot run provider portal actions.")
    action = action.strip().lower()
    from ..platform_features import disabled_message as feature_disabled_message, feature_enabled

    needed_feature = "connection_check" if action in {"status", "package_list"} else "portal"
    if not feature_enabled(needed_feature):
        return _redirect(
            _safe_next(next, "/customers"),
            flash=feature_disabled_message(needed_feature),
            level="err",
        )
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, provider, upstream_id FROM connections WHERE id = ?",
            (connection_id,),
        ).fetchone()
        if row is None:
            return _redirect("/customers", flash="Connection not found.", level="err")
        provider = row["provider"]
        customer_id = int(row["customer_id"])
        if action not in PROVIDER_ACTIONS.get(provider, ()):
            return _redirect(
                f"/customers/{customer_id}",
                flash=f"{PROVIDER_LABELS.get(provider, provider)} does not support that action.",
                level="err",
            )
        if action == "change_package":
            return _redirect(
                f"/customers/{customer_id}",
                flash="Choose the new GTPL package first.",
                level="err",
            )
        problem = id_problem(provider, row["upstream_id"] or "")
        if problem:
            return _redirect(
                f"/customers/{customer_id}",
                flash=f"Not queued — {problem}",
                level="err",
            )
        try:
            job_id = job_queue.enqueue_job(
                conn,
                connection_id=connection_id,
                action=action,
                requested_by=_job_by(request),
                needs_confirmation=action not in ("status", "download_bill", "package_list"),
            )
        except job_queue.RenewNotAllowed as exc:
            return _redirect(
                _safe_next(next, f"/customers/{customer_id}"),
                flash=str(exc),
                level="err",
            )
        except ValueError as exc:
            return _redirect(
                _safe_next(next, f"/customers/{customer_id}"),
                flash=str(exc),
                level="err",
            )
        if action in ("renew", "activate"):
            agent = request.state.agent or {}
            agent_id = int(agent["id"]) if agent.get("id") else None
            coords = field.parse_coords(lat, lng)
            if agent_id and coords:
                field.record_visit(
                    conn,
                    agent_id=agent_id,
                    customer_id=customer_id,
                    lat=coords[0],
                    lng=coords[1],
                    accuracy=field.parse_accuracy(accuracy),
                    source="renewal",
                )
        busy_note = _exclusive_busy_note(conn, action, job_id)
    if action == "download_bill":
        return _redirect(
            f"/customers/{customer_id}?watch_job={job_id}&watch_kind=bill",
            flash="Downloading the latest Railtel bill. Stay on this page — Download PDF and Share bill appear when the file is ready.",
        )
    dest = _safe_next(next, f"/customers/{customer_id}")
    return _redirect(
        dest,
        flash=_job_flash(action, job_id, provider, busy_note=busy_note),
    )


@router.post("/connections/{connection_id}/change-package")
def connection_change_package(
    request: Request,
    connection_id: int,
    package_code: str = Form(""),
    next: str = Form(""),
):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot run provider portal actions.")
    from ..platform_features import disabled_message as feature_disabled_message, feature_enabled

    if not feature_enabled("portal"):
        return _redirect(
            _safe_next(next, "/customers"),
            flash=feature_disabled_message("portal"),
            level="err",
        )
    from ..gtpl_packages import load_catalog, package_by_code

    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, provider, upstream_id, upstream_plan_name FROM connections WHERE id = ?",
            (connection_id,),
        ).fetchone()
        if row is None:
            return _redirect("/customers", flash="Connection not found.", level="err")
        customer_id = int(row["customer_id"])
        dest = _safe_next(next, f"/customers/{customer_id}")
        if (row["provider"] or "").lower() != "gtpl":
            return _redirect(dest, flash="Package change is wired for GTPL first.", level="err")
        chosen = package_by_code(load_catalog(conn), package_code)
        if chosen is None:
            return _redirect(dest, flash="That GTPL package is not in the saved list.", level="err")
        current = (row["upstream_plan_name"] or "").strip()
        if current and current.upper() == chosen["name"].upper():
            return _redirect(dest, flash=f"This STB is already on {chosen['name']}.", level="err")
        try:
            job_id = job_queue.enqueue_job(
                conn,
                connection_id=connection_id,
                action="change_package",
                requested_by=_job_by(request),
                needs_confirmation=True,
                payload={"package_code": chosen["code"], "package_name": chosen["name"]},
            )
        except (job_queue.RenewNotAllowed, ValueError) as exc:
            return _redirect(dest, flash=str(exc), level="err")
        busy_note = _exclusive_busy_note(conn, "change_package", job_id)
    return _redirect(
        dest,
        flash=_job_flash("change_package", job_id, "gtpl", busy_note=busy_note),
    )


def _promise_day(raw: str) -> str:
    """Promised pay date from the Later form; past or unreadable dates are dropped."""
    day = parse_date((raw or "").strip())
    if day is None or day < today():
        return ""
    return day.strftime("%Y-%m-%d")


@router.post("/connections/{connection_id}/collect-later")
def connection_collect_later(
    request: Request,
    connection_id: int,
    action: str = Form(""),
    promise_date: str = Form(""),
    next: str = Form(""),
):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot run provider portal actions.")
    from ..platform_features import disabled_message as feature_disabled_message, feature_enabled

    if not feature_enabled("portal"):
        return _redirect(
            _safe_next(next, "/customers"),
            flash=feature_disabled_message("portal"),
            level="err",
        )
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, provider, upstream_id, status FROM connections WHERE id = ?",
            (connection_id,),
        ).fetchone()
        if row is None:
            return _redirect("/customers", flash="Connection not found.", level="err")
        customer_id = int(row["customer_id"])
        action = (action or "").strip().lower()
        if action not in ("renew", "activate"):
            off = (row["status"] or "").lower() in {"suspended", "inactive"}
            action = "activate" if row["provider"] == "hathway" and off else "renew"
        if action not in PROVIDER_ACTIONS.get(row["provider"], ()):
            return _redirect(
                f"/customers/{customer_id}",
                flash=f"{PROVIDER_LABELS.get(row['provider'], row['provider'])} does not support that.",
                level="err",
            )
        problem = id_problem(row["provider"], row["upstream_id"] or "")
        if problem:
            return _redirect(f"/customers/{customer_id}", flash=f"Not queued — {problem}", level="err")
        try:
            job_id = job_queue.enqueue_job(
                conn,
                connection_id=connection_id,
                action=action,
                requested_by=_job_by(request),
                collect_later=True,
                needs_confirmation=True,
                promise_date=_promise_day(promise_date),
            )
        except job_queue.RenewNotAllowed as exc:
            return _redirect(
                _safe_next(next, f"/customers/{customer_id}"),
                flash=str(exc),
                level="err",
            )
        promised = _promise_day(promise_date)
        log_activity(
            conn,
            "collect_later",
            f"{ACTION_LABELS.get(action, action)} now, collect later"
            + (f" — promised {fmt_date_display(promised)}" if promised else ""),
            customer_id=customer_id,
            connection_id=connection_id,
        )
        busy_note = _exclusive_busy_note(conn, action, job_id)
    later_note = (
        " Approve the renewal first. The confirmation will wait in WhatsApp confirmation."
        if auth.is_admin(request.state.agent)
        else " Approve the renewal first. Office WhatsApp sends the confirmation after it succeeds."
    )
    later_note += f" Promised {fmt_date_display(promised)}." if promised else ""
    dest = _safe_next(next, f"/customers/{customer_id}")
    if dest.startswith(f"/customers/{customer_id}"):
        dest = dest.split("#")[0]
    return _redirect(
        dest,
        flash=_job_flash(action, job_id, row["provider"], busy_note=busy_note) + later_note,
    )


# --------------------------------------------------------------------------- #
# Collect payment
# --------------------------------------------------------------------------- #

@router.post("/customers/{customer_id}/check-all")
def customer_check_all(
    request: Request,
    customer_id: int,
    next: str = Form(""),
):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot run provider portal actions.")
    from ..platform_features import disabled_message as feature_disabled_message, feature_enabled

    if not feature_enabled("connection_check"):
        return _redirect(
            _safe_next(next, f"/customers/{customer_id}"),
            flash=feature_disabled_message("connection_check"),
            level="err",
        )
    with transaction() as conn:
        job_ids, skipped = job_queue.enqueue_customer_status(conn, customer_id)

    dest = _safe_next(next, f"/customers/{customer_id}")
    if not job_ids:
        detail = skipped[0] if len(skipped) == 1 else f"{len(skipped)} connection(s) skipped"
        return _redirect(
            dest,
            flash=f"Nothing to check — {detail}." if skipped else "This customer has no connections.",
            level="err",
        )

    note = f"Checking {len(job_ids)} connection(s) against the provider portals now."
    if skipped:
        note += f" Skipped {len(skipped)}: {skipped[0]}"
    return _redirect(dest, flash=note)


@router.post("/customers/{customer_id}/collect")
def collect_payment(
    request: Request,
    customer_id: int,
    amount: str = Form(""),
    mode: str = Form("cash"),
    connection_id: str = Form(""),
    reference: str = Form(""),
    paid_at: str = Form(""),
    notes: str = Form(""),
    remember_collect: str = Form(""),
    renew: str = Form(""),
    renew_ids: list[str] = Form([]),
    whatsapp: str = Form(""),
    whatsapp_shown: str = Form(""),
    whatsapp_via: str = Form(""),
    promise_date: str = Form(""),
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    next: str = Form(""),
):
    if not auth.can(request.state.agent, "payments"):
        return _forbidden("You cannot collect payments.")
    dest = (next or "").strip() or f"/customers/{customer_id}"
    blocked = _require_field_duty(request, dest)
    if blocked:
        return blocked

    conn_id = int(connection_id) if connection_id.strip() else None
    wants_renew = (renew or "").strip().lower() in {"1", "on", "true", "yes"}
    wants_wa = (whatsapp or "").strip().lower() in {"1", "on", "true", "yes"}
    if wants_wa and not auth.can(request.state.agent, "customer_whatsapp"):
        wants_wa = False
    from ..platform_features import feature_enabled

    if wants_wa and not feature_enabled("whatsapp"):
        wants_wa = False
    if wants_renew and not feature_enabled("portal"):
        wants_renew = False
    via = (whatsapp_via or "").strip().lower()
    admin_wa = auth.is_admin(request.state.agent)
    wants_manual_wa = False
    if not admin_wa:
        # Agents always confirm from the office laptop. They cannot turn this off.
        wants_phone_wa = False
        wants_office_wa = True
    else:
        # One admin flow: combined confirmation waits in WhatsApp confirmation.
        # Chrome is not opened, and the laptop does not send it.
        wants_phone_wa = False
        wants_office_wa = False
        wants_manual_wa = True
    if (mode or "").strip().lower() == "adjustment":
        wants_phone_wa = False
        wants_office_wa = False
        wants_manual_wa = False
    later = (mode or "").strip().lower() in {"collect_later", "renew_collect_later"}

    if later:
        if not auth.can(request.state.agent, "portal_actions"):
            return _forbidden("You cannot run provider portal actions.")
        if not feature_enabled("portal"):
            return _redirect(dest, flash="Portal activation / deactivation is turned off for this operator. Turn it on in Settings → Features.", level="err")
        if not conn_id:
            return _redirect(
                f"/customers/{customer_id}",
                flash="Pick a connection for renew and collect later.",
                level="err",
            )
        with transaction() as conn:
            row = conn.execute(
                "SELECT customer_id, provider, upstream_id FROM connections WHERE id = ?",
                (conn_id,),
            ).fetchone()
            if row is None or int(row["customer_id"]) != customer_id:
                return _redirect(
                    f"/customers/{customer_id}",
                    flash="That connection is not on this customer.",
                    level="err",
                )
            problem = id_problem(row["provider"], row["upstream_id"] or "")
            if problem:
                return _redirect(
                    f"/customers/{customer_id}",
                    flash=f"Not queued — {problem}",
                    level="err",
                )
            try:
                job_id = job_queue.enqueue_job(
                    conn,
                    connection_id=conn_id,
                    action="renew",
                    requested_by=_job_by(request),
                    collect_later=True,
                    needs_confirmation=True,
                    promise_date=_promise_day(promise_date),
                )
            except job_queue.RenewNotAllowed as exc:
                return _redirect(f"/customers/{customer_id}", flash=str(exc), level="err")
            promised = _promise_day(promise_date)
            log_activity(
                conn,
                "collect_later",
                "Renew and collect later"
                + (f" — promised {fmt_date_display(promised)}" if promised else ""),
                customer_id=customer_id,
                connection_id=conn_id,
            )
        return _redirect(
            f"/customers/{customer_id}",
            flash=_job_flash("renew", job_id, row["provider"])
            + (
                " Approve the renewal first. The confirmation will wait in WhatsApp confirmation."
                if admin_wa
                else " Approve the renewal first. Office WhatsApp sends the confirmation after it succeeds."
            )
            + (f" Promised {fmt_date_display(promised)}." if promised else ""),
        )

    amount_paise = to_paise(amount)
    if amount_paise <= 0:
        return _redirect(f"/customers/{customer_id}", flash="Enter an amount above zero.",
                         level="err")
    remember = (remember_collect or "").strip().lower() in {"1", "on", "true", "yes"}
    if (mode or "").strip() and (mode.strip().lower() not in PAYMENT_MODES):
        mode = "cash"
    coords = field.parse_coords(lat, lng)
    acc = field.parse_accuracy(accuracy)
    paid_stamp = _collect_paid_at(
        paid_at, can_set_date=auth.can(request.state.agent, "payment_date")
    )
    renew_list: list[int] = []
    for raw_id in renew_ids or []:
        if str(raw_id).strip().isdigit() and int(raw_id) not in renew_list:
            renew_list.append(int(raw_id))
    if wants_renew and conn_id and conn_id not in renew_list:
        renew_list.insert(0, conn_id)
    if renew_list:
        wants_renew = True
        if not conn_id and len(renew_list) == 1:
            conn_id = renew_list[0]

    with transaction() as conn:
        if renew_list:
            own = {
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM connections WHERE customer_id = ?", (customer_id,)
                ).fetchall()
            }
            renew_list = [cid for cid in renew_list if cid in own]
        agent = request.state.agent or {}
        agent_id = int(agent["id"]) if agent.get("id") else None
        dup_since = (datetime.now() - timedelta(seconds=25)).strftime("%Y-%m-%d %H:%M:%S")
        dup = conn.execute(
            "SELECT id, receipt_no FROM payments WHERE customer_id = ? AND amount_paise = ? "
            "AND ifnull(connection_id, 0) = ? AND ifnull(collected_agent_id, 0) = ? "
            "AND created_at >= ? ORDER BY id DESC LIMIT 1",
            (customer_id, amount_paise, conn_id or 0, agent_id or 0, dup_since),
        ).fetchone()
        if dup:
            return _redirect(
                _safe_next(dest, f"/customers/{customer_id}"),
                flash=f"Already recorded as {dup['receipt_no']} — not entered twice.",
            )
        billing.ensure_custom_plan_bill(conn, customer_id, connection_id=conn_id)
        payment_id = billing.record_payment(
            conn,
            customer_id=customer_id,
            connection_id=conn_id,
            amount_paise=amount_paise,
            mode=mode.strip() or "cash",
            reference=reference.strip(),
            collected_by=agent.get("name") or settings.operator,
            collected_agent_id=agent_id,
            paid_at=paid_stamp,
            notes=notes.strip(),
        )
        field.record_visit(
            conn,
            agent_id=agent_id,
            customer_id=customer_id,
            lat=coords[0] if coords else None,
            lng=coords[1] if coords else None,
            accuracy=acc,
            source="payment",
        )
        billing.reconcile_customer(conn, customer_id)
        remaining = int(billing.customer_ledger(conn, customer_id)["net_due_paise"])
        receipt = conn.execute(
            "SELECT receipt_no FROM payments WHERE id = ?", (payment_id,)
        ).fetchone()["receipt_no"]
        log_activity(
            conn,
            "payment_recorded",
            f"Payment {receipt} received",
            customer_id=customer_id,
            connection_id=conn_id,
            meta_json=json.dumps({"payment_id": payment_id, "amount_paise": amount_paise}),
            lat=coords[0] if coords else None,
            lng=coords[1] if coords else None,
            loc_accuracy=acc,
        )
        if (remember_collect or "").strip().lower() in {"1", "on", "true", "yes"}:
            billing.set_customer_collect_paise(conn, customer_id, amount_paise)

        job_id = None
        job_ids: list[int] = []
        renew_names: list[str] = []
        renew_provider = ""
        renew_blocked = None
        busy_note = ""
        advance_note = ""
        from ..platform_features import feature_enabled

        can_portal = auth.can(request.state.agent, "portal_actions") and feature_enabled("portal")
        if wants_manual_wa:
            wa_mode = "phone"
        elif wants_phone_wa:
            wa_mode = "phone"
        elif wants_office_wa:
            wa_mode = "office"
        else:
            wa_mode = "off"
        for renew_cid in renew_list if can_portal else []:
            cn = conn.execute(
                "SELECT provider, upstream_id FROM connections WHERE id = ?", (renew_cid,)
            ).fetchone()
            if cn is None:
                continue
            label = f"{PROVIDER_LABELS.get(cn['provider'], cn['provider'])} {cn['upstream_id'] or ''}".strip()
            paid_through = repo.connection_paid_through(conn, renew_cid)
            if paid_through and paid_through > today().strftime("%Y-%m-%d"):
                advance_note += (
                    f" Saved as advance — {cn['upstream_id'] or 'this connection'} "
                    f"is active until {fmt_date_display(paid_through)}, so it was not renewed."
                )
                continue
            try:
                new_job = job_queue.enqueue_job(
                    conn,
                    connection_id=renew_cid,
                    action="renew",
                    payment_id=payment_id,
                    requested_by=_job_by(request),
                    needs_confirmation=True,
                    wa_mode=wa_mode,
                )
            except job_queue.RenewNotAllowed as exc:
                renew_blocked = f"{label}: {exc}" if len(renew_list) > 1 else str(exc)
                continue
            job_ids.append(new_job)
            renew_names.append(label)
            if job_id is None:
                job_id = new_job
                renew_provider = cn["provider"] or ""
                busy_note = _exclusive_busy_note(conn, "renew", new_job)
        if advance_note and not job_ids:
            advance_note += " It will show under Home → Advance paid when it expires."
        if len(job_ids) > 1:
            renew_provider = ""

    wa_url = ""
    auto_wa_note = ""
    open_wa = False
    # Collect + renew: wait for approval and a successful portal renew, then one WhatsApp.
    defer_wa = bool(job_ids)
    if defer_wa:
        if wants_manual_wa:
            auto_wa_note = " After the renewal succeeds, the payment and renewal message will wait in WhatsApp confirmation."
        elif wants_phone_wa:
            auto_wa_note = " WhatsApp will open on this phone after the renewal is approved and succeeds."
        elif wants_office_wa:
            auto_wa_note = " Office WhatsApp will send the payment and renewal confirmation after the portal renew succeeds."
    elif wants_manual_wa:
        from ..whatsapp_notify import hold_admin_payment_confirm

        held = hold_admin_payment_confirm(
            customer_id=customer_id,
            payment_id=payment_id,
            requested_by=_job_by(request),
            connection_id=conn_id,
            provider=renew_provider or None,
        )
        auto_wa_note = (
            " Payment confirmation is waiting in WhatsApp confirmation."
            if held else " WhatsApp confirmation could not be queued."
        )
    elif wants_office_wa and settings.whatsapp_web_auto_send:
        from ..whatsapp_notify import queue_customer_message

        reason = queue_customer_message(
            customer_id=customer_id,
            kind="payment",
            connection_id=conn_id,
            provider=renew_provider or None,
            agent_id=agent_id,
            amount_paise=amount_paise,
            remaining_paise=remaining,
            renew_queued=False,
        )
        auto_wa_note = (
            " WhatsApp confirmation is being sent from the office number."
            if not reason else f" WhatsApp not sent: {reason}"
        )
    elif wants_phone_wa:
        from ..messaging import payment_received_whatsapp_url

        with connection() as conn:
            cust = repo.get_customer(conn, customer_id)
        if cust is not None:
            wa_url = (
                payment_received_whatsapp_url(
                    cust["name"],
                    cust["phone"],
                    provider=renew_provider or None,
                    providers_csv=None if renew_provider else (cust["providers"] or None),
                    amount_paise=amount_paise,
                    remaining_paise=remaining,
                    renew_queued=False,
                )
                or ""
            )
        open_wa = bool(wa_url)
    collected = f"Collected ₹{fmt_rupees(amount_paise)}"
    if remaining <= 0:
        due_line = "Nothing outstanding."
    else:
        due_line = f"Due now ₹{fmt_rupees(remaining)}."
    customer_page = f"/customers/{customer_id}"
    # POST from #collect can keep that hash; an explicit # replaces it so the
    # sheet does not stay open after Collect.
    def _after_collect(url: str) -> str:
        return url if "#" in url else f"{url}#"

    if renew_blocked:
        dest = _after_collect(customer_page if job_ids else _redirect_target(next, customer_page))
        return _redirect(
            dest,
            flash=f"{collected}. {due_line} Receipt {receipt}. Renew was blocked — {renew_blocked}"
            + (f" Renewal queued for {', '.join(renew_names)}." if renew_names else "")
            + auto_wa_note,
            level="err",
            whatsapp_url=wa_url,
            open_whatsapp=open_wa,
        )

    flash = f"{collected}. {due_line} Receipt {receipt}."
    if len(job_ids) > 1:
        flash += (
            f" {len(job_ids)} renewals queued ({', '.join(renew_names)}). "
            + (
                "Approve the renewal first. The payment and renewal message will wait in WhatsApp confirmation."
                if admin_wa
                else "Approve the renewal first. Office WhatsApp sends the confirmation after it succeeds."
            )
        )
        if busy_note:
            flash += busy_note
    elif job_id:
        flash += (
            " Approve the renewal first. The payment and renewal message will wait in WhatsApp confirmation."
            if admin_wa
            else " Approve the renewal first. Office WhatsApp sends the confirmation after it succeeds."
        )
        if busy_note:
            flash += busy_note
    elif wants_renew:
        flash += " Pick a connection if they also need a portal recharge."
    flash += advance_note
    if not defer_wa and wants_phone_wa and wa_url:
        flash += " Opening WhatsApp on this phone."
    elif not defer_wa and wants_phone_wa:
        flash += " No customer phone for WhatsApp."
    flash += auto_wa_note
    if job_id:
        target = customer_page
    else:
        target = _redirect_target(next, customer_page)
    return _redirect(
        _after_collect(target),
        flash=flash,
        whatsapp_url=wa_url,
        open_whatsapp=open_wa,
    )


@router.post("/customers/{customer_id}/balance")
def customer_set_balance(
    request: Request,
    customer_id: int,
    amount: str = Form(...),
    reason: str = Form(""),
):
    if not auth.can(request.state.agent, "change_due"):
        return _forbidden("You cannot change a customer's due amount.")
    target = to_paise(amount)
    if target < 0:
        return _redirect(
            f"/customers/{customer_id}",
            flash="Balance cannot be negative. Use Collect payment if they overpaid.",
            level="err",
        )
    with transaction() as conn:
        if repo.get_customer(conn, customer_id) is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        agent = request.state.agent or {}
        result = billing.set_customer_due(
            conn,
            customer_id,
            target,
            actor=agent.get("name") or settings.operator,
            reason=reason.strip(),
        )
        if result["changed"]:
            log_activity(
                conn,
                "balance_set",
                f"Balance set to ₹{fmt_rupees(target)} "
                f"(was ₹{fmt_rupees(result['from_paise'])})"
                + (f" — {reason.strip()}" if reason.strip() else ""),
                customer_id=customer_id,
            )
    if not result["changed"]:
        return _redirect(f"/customers/{customer_id}", flash="Balance is already that amount.")
    return _redirect(
        f"/customers/{customer_id}",
        flash=f"Balance changed from ₹{fmt_rupees(result['from_paise'])} "
              f"to ₹{fmt_rupees(result['to_paise'])}. It is on the statement.",
    )


def _find_followup_customer(conn, raw: str):
    text = (raw or "").strip()
    if not text:
        return None, "Enter a customer name, phone, or code."
    if text.isdigit():
        row = repo.get_customer(conn, int(text))
        if row is not None:
            return row, ""
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 10:
        phone_conds, phone_params = repo.phone_search_or_columns(["phone", "alt_phone"], text)
        if phone_conds:
            rows = conn.execute(
                f"SELECT * FROM customers WHERE {' OR '.join(phone_conds)} LIMIT 2",
                phone_params,
            ).fetchall()
            if len(rows) == 1:
                return rows[0], ""
            if len(rows) > 1:
                return None, "More than one customer has that phone. Use the customer page."
    like = f"%{text}%"
    rows = conn.execute(
        "SELECT * FROM customers WHERE name LIKE ? OR code LIKE ? "
        "ORDER BY name COLLATE NOCASE LIMIT 6",
        (like, like),
    ).fetchall()
    if len(rows) == 1:
        return rows[0], ""
    if not rows:
        return None, f"No customer matches '{text}'."
    names = ", ".join(r["name"] for r in rows[:5])
    return None, f"Several customers match — be more specific ({names})."


@router.get("/payments/follow-up")
def payments_followup(request: Request):
    kind = (request.query_params.get("kind") or "").strip().lower()
    if kind not in {"", "manual", "renew"}:
        kind = ""
    period = (request.query_params.get("period") or "").strip().lower()
    if kind == "renew" and not period:
        period = "month"
    provider = auth.scoped_provider(request.state.agent, request.query_params.get("provider", ""))
    if provider and provider not in PROVIDERS:
        provider = auth.scoped_provider(request.state.agent, "")
    since, until = repo.followup_period_bounds(period)
    collector_id = auth.collector_id_for(request.state.agent)
    export = wants_csv(request)
    with connection() as conn:
        rows = repo.list_collect_later(
            conn,
            kind=kind,
            since=since,
            until=until,
            provider=provider,
            limit=EXPORT_ROW_LIMIT if export else 200,
            collector_id=collector_id,
        )
        if collector_id:
            rows = repo.without_owner_customers(conn, rows)
        stats = repo.dashboard_stats(
            conn,
            agent_scope=auth.agent_provider_scope(request.state.agent) or "",
            collector_id=collector_id,
        )
        filtered_stats = repo.collect_later_stats(
            conn,
            kind=kind or "",
            since=since,
            until=until,
            provider=provider,
            collector_id=collector_id,
        )
        due_scale = auth.showcase_due_scale(conn, request.state.agent)
        if due_scale < 1:
            stats = auth.apply_showcase_dues(stats, due_scale)
            filtered_stats = auth.apply_showcase_dues(dict(filtered_stats), due_scale)
            scaled_rows = []
            for row in rows:
                item = dict(row)
                raw_due = item.get("due_paise")
                if raw_due is None:
                    raw_due = int(item.get("total_paise") or 0) - int(item.get("paid_paise") or 0)
                item["due_paise"] = auth.scale_due_paise(raw_due, due_scale)
                scaled_rows.append(item)
            rows = scaled_rows
    if export:
        return list_exports.followup_csv(rows)
    qs_bits = []
    if kind:
        qs_bits.append(f"kind={kind}")
    if period:
        qs_bits.append(f"period={period}")
    if provider:
        qs_bits.append(f"provider={provider}")
    list_next = "/payments/follow-up" + ("?" + "&".join(qs_bits) if qs_bits else "")
    return _render(
        request,
        "payments_followup.html",
        rows=rows,
        stats=stats,
        filtered_stats=filtered_stats,
        payments_tab="followup",
        followup_kind=kind,
        followup_period=period,
        provider=provider,
        providers=filter_providers(),
        list_next=list_next,
        export_href=export_url("/payments/follow-up", kind=kind, period=period, provider=provider),
        fixed_provider=auth.agent_provider_scope(request.state.agent),
    )


@router.post("/payments/follow-up")
def payments_followup_add(
    request: Request,
    customer: str = Form(...),
    connection_id: str = Form(""),
    amount: str = Form(""),
    notes: str = Form(""),
):
    if not auth.can(request.state.agent, "payments"):
        return _forbidden("You cannot add payment follow-ups.")
    try:
        with transaction() as conn:
            row, problem = _find_followup_customer(conn, customer)
            if row is None:
                return _redirect("/payments/follow-up?kind=manual", flash=problem, level="err")
            conn_id = int(connection_id) if (connection_id or "").strip().isdigit() else None
            amount_paise = to_paise(amount) if (amount or "").strip() else 0
            result = billing.add_manual_followup(
                conn,
                customer_id=int(row["id"]),
                connection_id=conn_id,
                amount_paise=amount_paise,
                notes=notes.strip(),
            )
            log_activity(
                conn,
                "followup_added",
                "Manual payment follow-up added",
                customer_id=int(row["id"]),
                connection_id=conn_id,
            )
    except ValueError as exc:
        return _redirect("/payments/follow-up?kind=manual", flash=str(exc), level="err")
    if result["created"]:
        flash = f"{row['name']} added to manual follow-up with a new amount."
    else:
        flash = f"{row['name']} added to manual follow-up (existing unpaid bills)."
    return _redirect("/payments/follow-up?kind=manual", flash=flash)


@router.post("/customers/{customer_id}/follow-up")
def customer_followup_add(
    request: Request,
    customer_id: int,
    connection_id: str = Form(""),
    amount: str = Form(""),
    notes: str = Form(""),
):
    if not auth.can(request.state.agent, "payments"):
        return _forbidden("You cannot add payment follow-ups.")
    try:
        with transaction() as conn:
            conn_id = int(connection_id) if (connection_id or "").strip().isdigit() else None
            amount_paise = to_paise(amount) if (amount or "").strip() else 0
            result = billing.add_manual_followup(
                conn,
                customer_id=customer_id,
                connection_id=conn_id,
                amount_paise=amount_paise,
                notes=notes.strip(),
            )
            log_activity(
                conn,
                "followup_added",
                "Manual payment follow-up added",
                customer_id=customer_id,
                connection_id=conn_id,
            )
    except ValueError as exc:
        return _redirect(f"/customers/{customer_id}", flash=str(exc), level="err")
    if result["created"]:
        flash = "Added to manual follow-up with a new amount."
    else:
        flash = "Added to manual follow-up."
    return _redirect(f"/customers/{customer_id}", flash=flash)


@router.post("/bills/{bill_id}/drop-followup")
def bill_drop_followup(request: Request, bill_id: int, next: str = Form("")):
    if not auth.can(request.state.agent, "payments"):
        return _forbidden("You cannot change payment follow-ups.")
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, bill_no FROM bills WHERE id = ?", (bill_id,)
        ).fetchone()
        if row is None:
            return _redirect("/payments/follow-up", flash="Follow-up not found.", level="err")
        if not billing.drop_followup(conn, bill_id):
            return _redirect(
                _safe_next(next, "/payments/follow-up"),
                flash="That item is not on the follow-up list.",
                level="err",
            )
        log_activity(
            conn,
            "followup_dropped",
            f"Follow-up {row['bill_no']} removed from the list",
            customer_id=int(row["customer_id"]),
        )
    return _redirect(
        _safe_next(next, "/payments/follow-up"),
        flash=f"{row['bill_no']} taken off the follow-up list. The bill is still there.",
    )


@router.get("/payments/bix", response_class=HTMLResponse)
def payments_bix_list(request: Request):
    params = request.query_params
    date_from = (params.get("from") or "").strip()
    date_to = (params.get("to") or "").strip()
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    with connection() as conn:
        result = bix_history.list_archive_payments(
            conn, date_from=date_from, date_to=date_to, limit=150
        )
        imported = bix_history.imported_stats(conn)
    return _render(
        request,
        "payments_bix.html",
        rows=result["rows"],
        range_total_paise=result["total_paise"],
        range_count=result["count"],
        date_from=date_from,
        date_to=date_to,
        stats=imported,
    )


@router.post("/railtel-invoices/{invoice_id}/whatsapp")
async def railtel_invoice_whatsapp(request: Request, invoice_id: int, next: str = Form("")):
    if not auth.can(request.state.agent, "customer_whatsapp"):
        return _forbidden("You cannot send WhatsApp to customers.")
    from .. import railtel_invoices as rt_inv

    with connection() as conn:
        inv = repo.get_railtel_invoice(conn, invoice_id)
        if inv is None:
            return _redirect("/customers", flash="Invoice not found.", level="err")
        cust = conn.execute(
            "SELECT name, phone FROM customers WHERE id = ?", (inv["customer_id"],)
        ).fetchone()
        customer_id = int(inv["customer_id"])
        connection_id = int(inv["connection_id"]) if inv["connection_id"] else None

    # Playwright sync API must not run on the asyncio event loop.
    result = await asyncio.to_thread(
        rt_inv.send_invoice_whatsapp_work,
        invoice_id,
        customer_name=cust["name"] if cust else "",
        customer_phone=cust["phone"] if cust else "",
    )
    with transaction() as conn:
        log_activity(
            conn,
            "whatsapp_sent" if result.get("ok") else "whatsapp_failed",
            result.get("message") or result.get("error") or "WhatsApp send",
            customer_id=customer_id,
            connection_id=connection_id,
        )
    flash = result.get("message") if result.get("ok") else result.get("error")
    return _redirect(
        _safe_next(next, f"/customers/{inv['customer_id']}"),
        flash=flash or "WhatsApp send attempted.",
        level="ok" if result.get("ok") else "err",
    )


@router.get("/railtel-invoices/{invoice_id}/pdf")
def railtel_invoice_pdf(request: Request, invoice_id: int):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot download portal bills.")
    with connection() as conn:
        inv = repo.get_railtel_invoice(conn, invoice_id)
        if inv is None:
            return _render(request, "not_found.html", what="Railtel invoice")
        path = Path(inv["file_path"])
        if not path.is_file():
            return _redirect(
                f"/customers/{inv['customer_id']}",
                flash="Portal bill file is missing on disk — download again.",
                level="err",
            )
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=inv["file_name"] or path.name,
    )


def _truthy_flag(raw: str) -> bool:
    return (raw or "").strip().lower() in {"1", "yes", "true", "on"}


def _extra_particulars(request: Request) -> list[dict]:
    return customer_estimate.parse_extra_particulars(
        request.query_params.getlist("xname"),
        request.query_params.getlist("xamt"),
        request.query_params.getlist("xdesc"),
    )


def _old_months(request: Request) -> list[dict]:
    return customer_estimate.parse_old_months(
        request.query_params.getlist("omonth"),
        request.query_params.getlist("oamt"),
        request.query_params.getlist("oplan"),
        request.query_params.getlist("okind"),
        request.query_params.getlist("ofrom"),
        request.query_params.getlist("oto"),
        request.query_params.getlist("oconn"),
    )


def _estimate_plan_opts(request: Request) -> dict:
    return {
        "plan_kind": request.query_params.get("ptype") or "",
        "period_from": customer_estimate.parse_iso_day(request.query_params.get("pfrom")),
        "period_to": customer_estimate.parse_iso_day(request.query_params.get("pto")),
        "connection_id": (request.query_params.get("pconn") or "").strip(),
        "line_text": customer_estimate.parse_line_text(
            request.query_params.getlist("lpart"),
            request.query_params.getlist("ldesc"),
        ),
    }


def _walkin_office():
    return customer_estimate.payment_details()


def _owner_upi_default(saved: str = "") -> str:
    """Owner UPI shown on a settlement. Operator copies never inherit VK Digital's UPI."""
    from ..operator_profile import is_operator_instance

    text = (saved or "").strip()
    if text:
        return text
    if is_operator_instance():
        return (customer_estimate.payment_details().get("upi_id") or "").strip()
    return "7259316656-3@ibl"


def _save_operator_payment(form) -> str:
    from ..operator_profile import is_operator_instance

    if not is_operator_instance():
        return ""
    include_bank = _truthy_flag(str(form.get("bank") or ""))
    # Print and PDF links do not resubmit the payment fields. Keep the saved details.
    submitted = any(key in form for key in ("bank_name", "bank_account", "bank_ifsc", "upi_id", "upi_name"))
    if submitted:
        with transaction() as conn:
            details = customer_estimate.save_payment_details(
                conn,
                bank_name=str(form.get("bank_name") or ""),
                bank_account=str(form.get("bank_account") or ""),
                bank_ifsc=str(form.get("bank_ifsc") or ""),
                upi_id=str(form.get("upi_id") or ""),
                upi_name=str(form.get("upi_name") or ""),
            )
    else:
        details = customer_estimate.payment_details()
    return customer_estimate.payment_details_error(details, include_bank=include_bank)


def _parse_lead_id(raw) -> int | None:
    text = (raw or "").strip()
    return int(text) if text.isdigit() else None


def _save_walkin_estimate(
    request: Request,
    *,
    name: str,
    phone: str = "",
    service: str = "railtel",
    amount: str = "",
    description: str = "",
    address: str = "",
    bank: str = "",
    extras: list | None = None,
    lead_id: int | None = None,
):
    with transaction() as conn:
        return customer_estimate.save_walkin_estimate(
            conn,
            name=name,
            phone=phone,
            address=address,
            service=service,
            amount=amount,
            description=description,
            include_bank=_truthy_flag(bank),
            extras=extras,
            lead_id=lead_id,
            created_by=_job_by(request),
        )


def _walkin_print_path(estimate: dict) -> str:
    return f"/estimates/{estimate['lead_id']}/v/{estimate['version']}/print"


def _require_estimate_admin(request: Request):
    return _admin_only(request, "Estimates and invoices are only for an admin.")


def _customer_estimate_or_error(
    request: Request,
    customer_id: int,
    *,
    include_bank: bool = False,
    kind: str = "invoice",
    date_mode: str = "today",
    include_arrears: bool = False,
    bill_scope: str = "month",
    extras: list | None = None,
    old_months: list | None = None,
    merge_months: bool = False,
    plan_kind: str = "",
    period_from=None,
    period_to=None,
    connection_id: str = "",
    line_text: list | None = None,
):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return None, denied
    with connection() as conn:
        customer = repo.get_customer(conn, customer_id)
        if customer is None:
            return None, _render(request, "not_found.html", what="Customer")
        if not auth.customer_accessible(conn, request.state.agent, customer):
            return None, _forbidden("This customer is outside your access.")
        estimate = customer_estimate.build_estimate(
            conn,
            customer_id,
            include_bank=include_bank,
            kind=kind,
            date_mode=date_mode,
            include_arrears=include_arrears,
            bill_scope=bill_scope,
            extras=extras,
            old_months=old_months,
            merge_months=merge_months,
            plan_kind=plan_kind,
            period_from=period_from,
            period_to=period_to,
            connection_id=connection_id,
            line_text=line_text,
        )
    if estimate is None:
        return None, _render(request, "not_found.html", what="Customer")
    return estimate, None


@router.get("/customers/{customer_id}/estimate", response_class=HTMLResponse)
def customer_estimate_ask(request: Request, customer_id: int):
    qp = request.query_params
    restore = any(
        key in qp
        for key in (
            "kind",
            "date",
            "scope",
            "bank",
            "ptype",
            "pfrom",
            "pto",
            "pconn",
            "omonth",
            "ofrom",
            "xname",
            "merge",
            "lpart",
            "ldesc",
        )
    )
    if restore:
        estimate, error = _customer_estimate_or_error(
            request,
            customer_id,
            include_bank=_truthy_flag(qp.get("bank") or ""),
            kind=qp.get("kind") or "invoice",
            date_mode=qp.get("date") or "today",
            bill_scope=qp.get("scope") or "month",
            extras=_extra_particulars(request),
            old_months=_old_months(request),
            merge_months=customer_estimate.parse_merge_months(qp.get("merge")),
            **_estimate_plan_opts(request),
        )
    else:
        estimate, error = _customer_estimate_or_error(request, customer_id)
    if error is not None:
        return error
    return _render(
        request,
        "customer_estimate.html",
        estimate=estimate,
        extra_rows=customer_estimate.extras_form_rows(estimate.get("extra_lines")),
        old_month_rows=customer_estimate.old_months_form_rows(estimate.get("old_months")),
        form_restored=restore,
    )


@router.get("/customers/{customer_id}/estimate/print", response_class=HTMLResponse)
def customer_estimate_print(
    request: Request,
    customer_id: int,
    bank: str = "",
    kind: str = "invoice",
    date: str = "today",
    arrears: str = "",
    scope: str = "",
    merge: str = "",
):
    include_bank = _truthy_flag(bank)
    pay_error = _save_operator_payment(request.query_params)
    if pay_error:
        return _redirect(f"/customers/{customer_id}/estimate", flash=pay_error, level="err")
    estimate, error = _customer_estimate_or_error(
        request,
        customer_id,
        include_bank=include_bank,
        kind=kind,
        date_mode=date,
        include_arrears=_truthy_flag(arrears),
        bill_scope=scope,
        extras=_extra_particulars(request),
        old_months=_old_months(request),
        merge_months=customer_estimate.parse_merge_months(merge),
        **_estimate_plan_opts(request),
    )
    if error is not None:
        return error
    return _templates().TemplateResponse(
        request,
        "customer_estimate_print.html",
        {"estimate": estimate},
    )


async def _estimate_pdf_response(request: Request, estimate: dict, print_path: str):
    html = _templates().env.get_template("customer_estimate_print.html").render(
        request=request, estimate=estimate
    )
    pdf = await asyncio.to_thread(customer_estimate.html_to_pdf, html)
    filename = customer_estimate.pdf_filename(estimate)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/customers/{customer_id}/estimate/pdf")
async def customer_estimate_pdf(
    request: Request,
    customer_id: int,
    bank: str = "",
    kind: str = "invoice",
    date: str = "today",
    arrears: str = "",
    scope: str = "",
    merge: str = "",
):
    include_bank = _truthy_flag(bank)
    pay_error = _save_operator_payment(request.query_params)
    if pay_error:
        return _redirect(f"/customers/{customer_id}/estimate", flash=pay_error, level="err")
    estimate, error = _customer_estimate_or_error(
        request,
        customer_id,
        include_bank=include_bank,
        kind=kind,
        date_mode=date,
        include_arrears=_truthy_flag(arrears),
        bill_scope=scope,
        extras=_extra_particulars(request),
        old_months=_old_months(request),
        merge_months=customer_estimate.parse_merge_months(merge),
        **_estimate_plan_opts(request),
    )
    if error is not None:
        return error
    return await _estimate_pdf_response(
        request, estimate, f"/customers/{customer_id}/estimate/print",
    )


@router.get("/estimates", response_class=HTMLResponse)
def walkin_estimate_form(request: Request):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    q = (request.query_params.get("q") or "").strip()
    with connection() as conn:
        leads = customer_estimate.list_walkin_leads(conn, q)
    return _render(
        request,
        "walkin_estimate.html",
        form={
            "name": (request.query_params.get("name") or "").strip(),
            "phone": (request.query_params.get("phone") or "").strip(),
            "service": (request.query_params.get("service") or (enabled_providers()[0] if enabled_providers() else "railtel")).strip(),
            "amount": (request.query_params.get("amount") or "").strip(),
            "description": (request.query_params.get("description") or "").strip(),
            "address": (request.query_params.get("address") or "").strip(),
            "bank": (request.query_params.get("bank") or "").strip(),
        },
        extra_rows=[],
        lead=None,
        leads=leads,
        q=q,
        **_walkin_office(),
    )


@router.post("/estimates")
async def walkin_estimate_save(
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    service: str = Form("railtel"),
    amount: str = Form(""),
    description: str = Form(""),
    address: str = Form(""),
    bank: str = Form(""),
    lead_id: str = Form(""),
):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    if not (name or "").strip():
        return _redirect("/estimates", flash="Enter the customer name for this estimate.", level="err")
    form = await request.form()
    pay_error = _save_operator_payment(form)
    if pay_error:
        return _redirect("/estimates", flash=pay_error, level="err")
    extras = customer_estimate.parse_extra_particulars(
        form.getlist("xname"),
        form.getlist("xamt"),
        form.getlist("xdesc"),
    )
    estimate = _save_walkin_estimate(
        request,
        name=name,
        phone=phone,
        service=service,
        amount=amount,
        description=description,
        address=address,
        bank=bank,
        extras=extras,
        lead_id=_parse_lead_id(lead_id),
    )
    return _redirect(_walkin_print_path(estimate))


@router.get("/estimates/print", response_class=HTMLResponse)
def walkin_estimate_print(
    request: Request,
    name: str = "",
    phone: str = "",
    service: str = "railtel",
    amount: str = "",
    description: str = "",
    address: str = "",
    bank: str = "",
    lead_id: str = "",
):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    if not (name or "").strip():
        return _redirect("/estimates", flash="Enter the customer name for this estimate.", level="err")
    estimate = _save_walkin_estimate(
        request,
        name=name,
        phone=phone,
        service=service,
        amount=amount,
        description=description,
        address=address,
        bank=bank,
        extras=_extra_particulars(request),
        lead_id=_parse_lead_id(lead_id),
    )
    return _redirect(_walkin_print_path(estimate))


@router.get("/estimates/pdf")
def walkin_estimate_pdf(
    request: Request,
    name: str = "",
    phone: str = "",
    service: str = "railtel",
    amount: str = "",
    description: str = "",
    address: str = "",
    bank: str = "",
    lead_id: str = "",
):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    if not (name or "").strip():
        return _redirect("/estimates", flash="Enter the customer name for this estimate.", level="err")
    estimate = _save_walkin_estimate(
        request,
        name=name,
        phone=phone,
        service=service,
        amount=amount,
        description=description,
        address=address,
        bank=bank,
        extras=_extra_particulars(request),
        lead_id=_parse_lead_id(lead_id),
    )
    return _redirect(f"/estimates/{estimate['lead_id']}/v/{estimate['version']}/pdf")


@router.get("/estimates/{lead_id}", response_class=HTMLResponse)
def walkin_lead_detail(request: Request, lead_id: int):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    with connection() as conn:
        lead = customer_estimate.get_walkin_lead(conn, lead_id)
        if lead is None:
            return _render(request, "not_found.html", what="Estimate")
        versions = customer_estimate.list_walkin_versions(conn, lead_id)
    return _render(
        request,
        "walkin_lead.html",
        lead=lead,
        versions=versions,
        tracker_label=customer_estimate.tracker_label(lead_id),
        service_label=customer_estimate._service_label(
            customer_estimate.parse_services(lead.get("service")) or ["railtel"]
        ),
    )


@router.get("/estimates/{lead_id}/revise", response_class=HTMLResponse)
def walkin_lead_revise(request: Request, lead_id: int, v: int = 0):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    with connection() as conn:
        lead = customer_estimate.get_walkin_lead(conn, lead_id)
        if lead is None:
            return _render(request, "not_found.html", what="Estimate")
        row = (
            customer_estimate.get_walkin_version(conn, lead_id, v)
            if v
            else customer_estimate.latest_walkin_version(conn, lead_id)
        )
        if row is None:
            return _redirect("/estimates", flash="No estimate to revise.", level="err")
        next_rev = int(
            conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM walkin_estimates WHERE lead_id = ?",
                (lead_id,),
            ).fetchone()[0]
            or 0
        ) + 1
        form = customer_estimate.version_form_values(row, lead)
    return _render(
        request,
        "walkin_estimate.html",
        form=form,
        extra_rows=form["extra_rows"],
        lead=lead,
        next_rev=next_rev,
        from_version=int(row["version"]),
        tracker_label=customer_estimate.tracker_label(lead_id),
        leads=[],
        q="",
        **_walkin_office(),
    )


@router.get("/estimates/{lead_id}/v/{version}/print", response_class=HTMLResponse)
def walkin_saved_print(request: Request, lead_id: int, version: int):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    with connection() as conn:
        lead = customer_estimate.get_walkin_lead(conn, lead_id)
        row = customer_estimate.get_walkin_version(conn, lead_id, version)
        if lead is None or row is None:
            return _render(request, "not_found.html", what="Estimate")
        estimate = customer_estimate.build_saved_walkin_estimate(conn, row, lead)
    return _templates().TemplateResponse(
        request,
        "customer_estimate_print.html",
        {"estimate": estimate},
    )


@router.get("/estimates/{lead_id}/v/{version}/pdf")
async def walkin_saved_pdf(request: Request, lead_id: int, version: int):
    denied = _require_estimate_admin(request)
    if denied is not None:
        return denied
    with connection() as conn:
        lead = customer_estimate.get_walkin_lead(conn, lead_id)
        row = customer_estimate.get_walkin_version(conn, lead_id, version)
        if lead is None or row is None:
            return _render(request, "not_found.html", what="Estimate")
        estimate = customer_estimate.build_saved_walkin_estimate(conn, row, lead)
    return await _estimate_pdf_response(
        request, estimate, f"/estimates/{lead_id}/v/{version}/print",
    )


@router.get("/bills/{bill_id}/print", response_class=HTMLResponse)
def bill_print(request: Request, bill_id: int):
    with connection() as conn:
        bill = repo.get_bill(conn, bill_id)
        if bill is None:
            return _render(request, "not_found.html", what="Bill")
        connections = repo.customer_connections(conn, int(bill["customer_id"]))
        ledger = billing.customer_ledger(conn, int(bill["customer_id"]))
    return _templates().TemplateResponse(
        request,
        "bill_print.html",
        {
            "bill": bill,
            "connections": connections,
            "ledger": ledger,
            "provider_labels": PROVIDER_LABELS_VIEW,
        },
    )


@router.get("/payments/{payment_id}/receipt", response_class=HTMLResponse)
def payment_receipt(request: Request, payment_id: int):
    collector_id = auth.collector_id_for(request.state.agent)
    with connection() as conn:
        payment = repo.get_payment(conn, payment_id)
        if payment is None:
            return _render(request, "not_found.html", what="Payment")
        if collector_id and int(payment["collected_agent_id"] or 0) != int(collector_id):
            return _forbidden("You can only view receipts for payments you collected.")
        allocations = repo.payment_allocations(conn, payment_id)
        ledger = billing.customer_ledger(conn, int(payment["customer_id"]))
    return _templates().TemplateResponse(
        request,
        "receipt.html",
        {
            "payment": payment,
            "allocations": allocations,
            "ledger": ledger,
        },
    )


@router.post("/payments/{payment_id}/delete")
def payment_delete(
    request: Request,
    payment_id: int,
    next: str = Form(""),
):
    if not (
        auth.can(request.state.agent, "payments")
        or auth.can(request.state.agent, "customers_edit")
    ):
        return _forbidden("You cannot delete payments.")
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, receipt_no, collected_agent_id FROM payments WHERE id = ?",
            (payment_id,),
        ).fetchone()
        if row is None:
            return _redirect("/payments", flash="Payment not found.", level="err")
        collector_id = auth.collector_id_for(request.state.agent)
        if collector_id and int(row["collected_agent_id"] or 0) != int(collector_id):
            return _forbidden("You can only delete payments you collected.")
        customer_id = int(row["customer_id"])
        billing.delete_payment(conn, payment_id)
        billing.reconcile_customer(conn, customer_id)
        log_activity(conn, "payment_deleted", f"Payment {row['receipt_no']} deleted",
                     customer_id=customer_id)
    dest = _safe_next(next, f"/customers/{customer_id}")
    return _redirect(dest, flash=f"Payment {row['receipt_no']} deleted. The ledger was rebuilt.")


# --------------------------------------------------------------------------- #
# Providers (dealer accounts)
# --------------------------------------------------------------------------- #

@router.get("/providers", response_class=HTMLResponse)
def providers_page(request: Request):
    if auth.agent_provider_scope(request.state.agent) == "hathway":
        return _forbidden("The providers page is not available for Hathway-only agents.")
    with connection() as conn:
        overview = repo.provider_overview(conn)
        broken = repo.unusable_connections(conn)
        schedule = job_queue.sync_schedule(conn)
        current = job_queue.active_sweep(conn)
        progress = job_queue.sweep_progress(conn, int(current["id"])) if current else None
        recent_sweeps = repo.recent_sweeps(conn)
        pending_counts = {
            p: len(job_queue.sweep_candidates(
                conn, providers=p, stale_days=int(schedule["sync_schedule_stale_days"])))
            for p in enabled_providers(conn)
        }
        from ..gtpl_credentials import gtpl_login_view
        gtpl_login = gtpl_login_view()
        leftover_providers = [
            p for p in providers_with_connections(conn) if not provider_enabled(p, conn)
        ]
    problems = {int(row["id"]): id_problem(row["provider"], row["upstream_id"] or "")
                for row in broken}
    return _render(
        request,
        "providers.html",
        overview=overview,
        broken=broken,
        problems=problems,
        account_actions=ACCOUNT_ACTIONS,
        schedule=schedule,
        progress=progress,
        recent_sweeps=recent_sweeps,
        pending_counts=pending_counts,
        sweep_hours=range(24),
        providers_tab="overview",
        gtpl_login=gtpl_login,
        leftover_providers=leftover_providers,
    )


@router.get("/providers/online")
def providers_online(request: Request):
    if auth.agent_provider_scope(request.state.agent) == "hathway":
        return _forbidden("The Railtel online list is not available for Hathway-only agents.")
    q = (request.query_params.get("q") or "").strip()
    view = (request.query_params.get("view") or "all").strip()
    if view not in ("all", "known", "unknown"):
        view = "all"
    export = wants_csv(request)
    with connection() as conn:
        snapshot = repo.latest_railtel_online(conn)
        rows = repo.railtel_online_rows(conn, int(snapshot["id"]), q=q, view=view) if snapshot else []
        missing = repo.railtel_online_local_offline(conn, int(snapshot["id"])) if snapshot else []
        open_job = conn.execute(
            "SELECT id, status, created_at FROM upstream_jobs "
            "WHERE provider = 'railtel' AND action = 'online' "
            "AND status IN ('awaiting_confirm', 'queued', 'running') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        last_job = conn.execute(
            "SELECT id, status, error, completed_at FROM upstream_jobs "
            "WHERE provider = 'railtel' AND action = 'online' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        local_railtel = int(conn.execute(
            "SELECT COUNT(*) AS n FROM connections WHERE provider = 'railtel' "
            "AND status IN ('active', 'suspended')"
        ).fetchone()["n"])
    matched = sum(1 for row in rows if row.get("customer_id"))
    unknown = sum(1 for row in rows if not row.get("customer_id"))
    if export:
        return list_exports.railtel_online_csv(rows)
    return _render(
        request,
        "providers_online.html",
        snapshot=snapshot,
        rows=rows,
        missing=missing,
        q=q,
        view=view,
        open_job=open_job,
        last_job=last_job,
        matched=matched,
        unknown=unknown,
        local_railtel=local_railtel,
        providers_tab="online",
        export_href=export_url("/providers/online", q=q, view=view),
    )


@router.post("/sync/start")
def sync_start(
    request: Request,
    providers: str = Form("both"),
    stale_days: str = Form("7"),
    limit: str = Form("700"),
):
    if auth.agent_provider_scope(request.state.agent):
        return _forbidden("Bulk status sweeps are not available for single-provider agents.")
    try:
        stale = max(0, int(stale_days))
        cap = max(1, int(limit))
    except ValueError:
        return _redirect("/providers", flash="Days and limit must be numbers.", level="err")

    with transaction() as conn:
        sweep_id, queued, note = job_queue.start_sweep(
            conn, providers=providers, stale_days=stale, limit=cap, trigger="manual"
        )
    return _redirect("/providers", flash=note, level="ok" if sweep_id else "err")


@router.post("/sync/{sweep_id}/cancel")
def sync_cancel(request: Request, sweep_id: int):
    if auth.agent_provider_scope(request.state.agent):
        return _forbidden("Bulk status sweeps are not available for single-provider agents.")
    with transaction() as conn:
        dropped = job_queue.cancel_sweep(conn, sweep_id)
    return _redirect(
        "/providers",
        flash=f"Sweep #{sweep_id} stopped. {dropped} pending check(s) dropped; "
              f"anything already running will finish.",
    )


@router.post("/sync/schedule")
def sync_schedule_save(
    request: Request,
    enabled: str = Form(""),
    hour: str = Form("2"),
    providers: str = Form("both"),
    stale_days: str = Form("7"),
    limit: str = Form("700"),
):
    if auth.agent_provider_scope(request.state.agent):
        return _forbidden("Bulk status sweeps are not available for single-provider agents.")
    with transaction() as conn:
        job_queue.save_sync_schedule(conn, {
            "sync_schedule_enabled": "1" if enabled else "0",
            "sync_schedule_hour": hour,
            "sync_schedule_providers": providers,
            "sync_schedule_stale_days": stale_days,
            "sync_schedule_limit": limit,
        })
    state = "on" if enabled else "off"
    return _redirect("/providers", flash=f"Schedule saved and turned {state}.")


@router.post("/providers/gtpl/credentials")
async def gtpl_credentials_save(request: Request):
    """Save GTPL dealer login fields. Does not open the GTPL portal."""
    if not auth.can(request.state.agent, "providers"):
        return _forbidden("Provider settings need the providers permission.")
    if auth.agent_provider_scope(request.state.agent) == "hathway":
        return _forbidden("The providers page is not available for Hathway-only agents.")
    if not provider_enabled("gtpl"):
        return _redirect("/settings/providers", flash=disabled_message("gtpl"), level="err")
    form = await request.form()
    from ..gtpl_credentials import save_gtpl_login

    try:
        save_gtpl_login(
            portal_url=str(form.get("portal_url") or ""),
            username=str(form.get("username") or ""),
            password=str(form.get("password") or ""),
            account_id=str(form.get("account_id") or ""),
        )
    except ValueError as exc:
        return _redirect("/providers", flash=str(exc), level="err")
    return _redirect("/providers", flash="GTPL login saved. Refresh wallet to sync the portal automatically.")


@router.post("/providers/{provider}/{action}")
def provider_action(request: Request, provider: str, action: str):
    provider = provider.strip().lower()
    action = action.strip().lower()
    if action not in ACCOUNT_ACTIONS.get(provider, ()):
        return _redirect("/providers", flash="Unknown provider action.", level="err")
    if not provider_enabled(provider):
        return _redirect("/providers", flash=disabled_message(provider), level="err")
    scope = auth.agent_provider_scope(request.state.agent)
    if scope and provider != scope:
        return _forbidden(f"{PROVIDER_LABELS.get(provider, provider)} is outside your access.")

    try:
        with transaction() as conn:
            job_id = job_queue.enqueue_provider_job(
                conn, provider=provider, action=action, requested_by=_job_by(request)
            )
            busy_note = _exclusive_busy_note(conn, action, job_id)
    except ValueError as exc:
        return _redirect("/providers", flash=str(exc), level="err")
    dest = "/providers/online" if action == "online" else "/providers"
    return _redirect(
        dest,
        flash=f"{ACTION_LABELS.get(action, action)} queued as job #{job_id} for "
              f"{PROVIDER_LABELS.get(provider, provider)}.{busy_note}",
    )


@router.post("/settings/railtel-portal-override")
async def railtel_portal_override_save(request: Request):
    """Temporary Speedfirst login for wallet/sync/online. Default remains VK Digital."""
    if not auth.can(request.state.agent, "providers"):
        return _forbidden("Provider settings need the providers permission.")
    form = await request.form()
    use_speedfirst = str(form.get("speedfirst") or form.get("kalpataru") or "").strip() in (
        "1",
        "on",
        "true",
        "yes",
    )
    next_url = (str(form.get("next") or "") or "/providers").strip() or "/providers"
    if not next_url.startswith("/"):
        next_url = "/providers"

    from ..railtel_accounts import RAILTEL_DEALER_LABELS, set_railtel_portal_override

    with transaction() as conn:
        stored = set_railtel_portal_override(conn, "speedfirst" if use_speedfirst else "")
        label = RAILTEL_DEALER_LABELS.get(stored, "VK Digital") if stored else "VK Digital"
        log_activity(
            conn,
            "railtel_portal_override",
            f"Railtel dealer login set to {label} (temporary)",
            actor=_job_by(request),
        )
    if stored:
        flash = "Speedfirst login on — wallet, sync and online use Speedfirst until you turn this off."
    else:
        flash = "Back to VK Digital login (default)."
    return _redirect(next_url, flash=flash)


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #

@router.get("/jobs")
def jobs_list(request: Request):
    status = request.query_params.get("status", "")
    export = wants_csv(request)
    job_provider = auth.agent_provider_scope(request.state.agent) or ""
    with connection() as conn:
        rows = _with_job_creator(repo.list_jobs(
            conn,
            status=status,
            limit=EXPORT_ROW_LIMIT if export else 200,
            provider=job_provider,
        ))
        stats = repo.dashboard_stats(conn, agent_scope=job_provider)
    if export:
        return list_exports.jobs_csv(rows)
    return _render(
        request,
        "jobs.html",
        rows=rows,
        status=status,
        stats=stats,
        export_href=export_url("/jobs", status=status),
    )


@router.post("/jobs/{job_id}/otp")
def job_submit_otp(
    request: Request,
    job_id: int,
    otp: str = Form(...),
    next: str = Form(""),
):
    if not auth.can(request.state.agent, "portal_actions"):
        return _forbidden("You cannot run provider portal actions.")
    dest = _safe_next(next, f"/jobs/{job_id}")
    with transaction() as conn:
        ok = job_queue.submit_otp(conn, job_id, otp)
    if not ok:
        return _redirect(
            dest,
            flash="Enter 6 digits (OTP) or 10 digits (WhatsApp number), and job #{0} must be waiting.".format(job_id),
            level="err",
        )
    return _redirect(dest, flash=f"OTP submitted for job #{job_id}. ANT will continue.")


@router.post("/jobs/{job_id}/{operation}")
def job_operation(job_id: int, operation: str, next: str = Form("")):
    handlers = {
        "confirm": job_queue.confirm_job,
        "cancel": job_queue.cancel_job,
        "retry": job_queue.retry_job,
    }
    handler = handlers.get(operation)
    if handler is None:
        return _redirect("/jobs", flash="Unknown job operation.", level="err")

    with connection() as conn:
        job_row = repo.get_job(conn, job_id)
    with transaction() as conn:
        changed = handler(conn, job_id)

    if not changed:
        return _redirect("/jobs", flash=f"Job #{job_id} could not be {operation}ed in its current state.",
                         level="err")
    verb = {"confirm": "confirmed and queued", "cancel": "cancelled", "retry": "queued again"}[operation]
    dest = f"/jobs/{job_id}" if operation == "confirm" else "/jobs"
    paid_renew = bool(
        job_row
        and job_row.get("payment_id")
        and job_row.get("customer_id")
        and (job_row.get("action") or "") in ("renew", "activate")
    )
    later = bool(job_row and job_row.get("collect_later") and job_row.get("customer_id"))
    watch = later or paid_renew
    if watch and operation == "confirm":
        dest = f"/customers/{int(job_row['customer_id'])}?watch_job={job_id}"
        return _redirect(
            dest,
            flash=(
                "Renewal approved. The confirmation will wait in WhatsApp confirmation when the portal renew succeeds."
                if auth.is_admin(request.state.agent)
                else "Renewal approved. Office WhatsApp will send the confirmation when the portal renew succeeds."
            ),
        )
    if watch and operation == "cancel" and job_row.get("customer_id"):
        dest = f"/customers/{int(job_row['customer_id'])}"
        if paid_renew:
            try:
                from ..upstream.jobs import _auto_send_collect_renew_whatsapp

                cancelled = dict(job_row)
                cancelled["status"] = "cancelled"
                _auto_send_collect_renew_whatsapp(cancelled)
            except Exception:
                pass
        return _redirect(_safe_next(next, dest), flash=f"Job #{job_id} cancelled.")
    return _redirect(_safe_next(next, dest), flash=f"Job #{job_id} {verb}.")


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int):
    with connection() as conn:
        job = repo.get_job(conn, job_id)
        if job is None:
            return _render(request, "not_found.html", what="Job")
        job = _with_job_creator([job])[0]
    pretty = ""
    if job["result_json"]:
        try:
            pretty = json.dumps(json.loads(job["result_json"]), indent=2)
        except Exception:
            pretty = job["result_json"]
    return _render(request, "job_detail.html", job=job, result_pretty=pretty)


# --------------------------------------------------------------------------- #
# Railtel status check (every signed-in agent, even Hathway-only)
# --------------------------------------------------------------------------- #

def railtel_check_context(request: Request) -> dict:
    q = (request.query_params.get("q") or "").strip()[:60]
    rows: list[dict] = []
    if q:
        with connection() as conn:
            rows = repo.railtel_status_lookup(
                conn, q, hide_owner=bool(auth.collector_id_for(request.state.agent))
            )
    return {
        "q": q,
        "rows": rows,
        "any_pending": any(r["pending_job_id"] for r in rows),
        "stale_minutes": repo.RAILTEL_STATUS_STALE_MINUTES,
    }


@router.get("/railtel-check", response_class=HTMLResponse)
def railtel_check(request: Request):
    return _render(request, "railtel_check.html", **railtel_check_context(request))


@router.post("/railtel-check/refresh")
def railtel_check_refresh(
    request: Request,
    connection_id: int = Form(...),
    q: str = Form(""),
    ui: str = Form(""),
):
    base = "/v2/railtel-check" if ui == "v2" else "/railtel-check"
    dest = f"{base}?{urlencode({'q': q.strip()[:60]})}"
    with transaction() as conn:
        row = conn.execute(
            "SELECT id, upstream_id, owner_reason FROM connections "
            "WHERE id = ? AND provider = 'railtel'",
            (connection_id,),
        ).fetchone()
        if row is None or (
            auth.collector_id_for(request.state.agent) and (row["owner_reason"] or "").strip()
        ):
            return _redirect(dest, flash="Railtel connection not found.", level="err")
        problem = id_problem("railtel", row["upstream_id"] or "")
        if problem:
            return _redirect(dest, flash=f"Not checked — {problem}", level="err")
        pending = conn.execute(
            "SELECT id FROM upstream_jobs WHERE connection_id = ? AND action = 'status' "
            "AND status IN ('awaiting_confirm', 'queued', 'running', 'awaiting_otp') "
            "ORDER BY id DESC LIMIT 1",
            (connection_id,),
        ).fetchone()
        if pending:
            return _redirect(dest, flash=f"Already checking {row['upstream_id']} with Railtel.")
        job_queue.enqueue_job(
            conn,
            connection_id=connection_id,
            action="status",
            requested_by=_job_by(request),
            needs_confirmation=False,
        )
    return _redirect(
        dest,
        flash=f"Checking {row['upstream_id']} with Railtel — this page updates when it's done.",
    )


# --------------------------------------------------------------------------- #
# Bills & payments
# --------------------------------------------------------------------------- #

@router.get("/bills")
def bills_list(request: Request):
    status = request.query_params.get("status", "open")
    export = wants_csv(request)
    with connection() as conn:
        rows = repo.list_bills(
            conn,
            status=status,
            limit=EXPORT_ROW_LIMIT if export else 200,
            provider=auth.agent_provider_scope(request.state.agent) or "",
        )
    if export:
        return list_exports.bills_csv(rows)
    return _render(
        request,
        "bills.html",
        rows=rows,
        status=status,
        export_href=export_url("/bills", status=status),
    )


@router.post("/bills/run-checker")
def bills_run_checker(request: Request):
    if not auth.can(request.state.agent, "bills"):
        return _forbidden()
    with transaction() as conn:
        summary = billing.run_bill_checker(conn)
        log_activity(
            conn,
            "bill_checker",
            f"Bill checker generated {summary['generated']} bill(s)",
            meta_json=json.dumps(summary["skipped"]),
        )
    reasons = ", ".join(f"{k}: {v}" for k, v in sorted(summary["skipped"].items())) or "none"
    return _redirect(
        "/bills",
        flash=f"Generated {summary['generated']} bill(s). Skipped — {reasons}.",
    )


@router.post("/bills/{bill_id}/cancel")
def bill_cancel(request: Request, bill_id: int, next: str = Form("")):
    if not (
        auth.can(request.state.agent, "bills")
        or auth.can(request.state.agent, "customers_edit")
    ):
        return _forbidden("You cannot cancel bills.")
    with transaction() as conn:
        row = conn.execute("SELECT customer_id, bill_no FROM bills WHERE id = ?", (bill_id,)).fetchone()
        if row is None:
            return _redirect("/bills", flash="Bill not found.", level="err")
        billing.cancel_bill(conn, bill_id)
        billing.reconcile_customer(conn, int(row["customer_id"]))
        log_activity(conn, "bill_cancelled", f"Bill {row['bill_no']} cancelled",
                     customer_id=int(row["customer_id"]))
    dest = _safe_next(next, "/bills")
    return _redirect(dest, flash=f"Bill {row['bill_no']} cancelled. The ledger was rebuilt.")


@router.get("/payments")
def payments_list(request: Request):
    params = request.query_params
    date_from = (params.get("from") or "").strip()
    date_to = (params.get("to") or "").strip()
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    collector_id = auth.collector_id_for(request.state.agent)
    is_admin = (request.state.agent or {}).get("role") == "admin"
    provider = (params.get("provider") or "").strip().lower() if is_admin else ""
    if provider not in PROVIDERS:
        provider = ""
    raw_agent = (params.get("agent") or "").strip() if is_admin else ""
    agent_id = int(raw_agent) if raw_agent.isdigit() else None
    export = wants_csv(request)
    with connection() as conn:
        result = repo.list_payments(
            conn,
            date_from=date_from,
            date_to=date_to,
            limit=EXPORT_ROW_LIMIT if export else 500,
            collector_id=collector_id,
            provider=provider,
            agent_id=agent_id,
        )
        stats = repo.dashboard_stats(conn, collector_id=collector_id)
        agents = repo.list_agents(conn, active_only=False) if is_admin else []
    if export:
        return list_exports.payments_csv(result["rows"])
    filter_params = {"provider": provider, "agent": str(agent_id) if agent_id else ""}
    return _render(
        request,
        "payments.html",
        rows=result["rows"],
        range_total_paise=result["total_paise"],
        range_count=result["count"],
        range_customers=result["customers"],
        summary=result["summary"],
        date_from=date_from,
        date_to=date_to,
        stats=stats,
        is_admin=is_admin,
        provider=provider,
        providers=filter_providers(),
        agents=agents,
        agent_id=agent_id,
        filter_qs="".join(f"&{k}={v}" for k, v in filter_params.items() if v),
        export_href=export_url(
            "/payments", **{"from": date_from, "to": date_to, **filter_params}
        ),
    )


# --------------------------------------------------------------------------- #
# Complaints
# --------------------------------------------------------------------------- #

def _agent_name_for(conn, agent_id: int | None) -> str:
    if not agent_id:
        return ""
    row = conn.execute("SELECT name FROM agents WHERE id = ?", (agent_id,)).fetchone()
    return row["name"] if row else ""


@router.get("/complaints")
def complaints_page(request: Request):
    params = request.query_params
    status = (params.get("status") or "").strip()
    if status not in repo.COMPLAINT_STATUSES:
        status = ""
    mine = (params.get("mine") or "").strip() in {"1", "on", "yes"}
    me = request.state.agent or {}
    agent_id = int(me["id"]) if mine and me.get("id") else None
    assigned = (params.get("agent") or "").strip()
    if assigned.isdigit() and not agent_id:
        agent_id = int(assigned)
    category = (params.get("type") or "").strip()
    if category not in repo.COMPLAINT_TYPES and category not in repo.COMPLAINT_TYPE_LABELS:
        category = ""
    export = wants_csv(request)
    with connection() as conn:
        scope = auth.agent_provider_scope(me) or ""
        rows = repo.list_complaints(
            conn,
            status=status,
            agent_id=agent_id,
            limit=EXPORT_ROW_LIMIT if export else 200,
            provider=scope,
            viewer_agent_id=me.get("id"),
            category=category,
        )
        agents = repo.list_agents(conn)
        recent_fixed = repo.recent_fixed_complaints(
            conn, limit=6, provider=scope, viewer_agent_id=me.get("id")
        )
        complaint_group = get_setting(conn, "complaint_whatsapp_group", "")
        rows = repo.attach_tagged_customers(conn, rows)
        line_checks = line_check.latest_checks(conn, [int(r["id"]) for r in rows])
        is_admin = me.get("role") == "admin"
        ratings = repo.complaint_ratings(conn) if is_admin and not export else None
        suspects = (
            service_notices.suspected_outages(conn) if scope != "railtel" and not export else []
        )
        network_lines = [] if export else line_check.list_lines(conn)
    if export:
        return list_exports.complaints_csv(rows)
    export_params = {"status": status}
    if mine:
        export_params["mine"] = "1"
    elif assigned:
        export_params["agent"] = assigned
    if category:
        export_params["type"] = category
    return _render(
        request,
        "complaints.html",
        rows=rows,
        agents=agents,
        status=status,
        mine=mine,
        assigned=assigned,
        category=category,
        complaint_types=repo.COMPLAINT_TYPES,
        complaint_group_labels=repo.COMPLAINT_GROUP_LABELS,
        line_checks=line_checks,
        verdict_labels=line_check.VERDICT_LABELS,
        complaint_fixes=repo.COMPLAINT_FIXES,
        network_lines=network_lines,
        recent_fixed=recent_fixed,
        ratings=ratings,
        suspects=suspects,
        statuses=repo.COMPLAINT_STATUSES,
        complaint_whatsapp_group=complaint_group or settings.complaint_whatsapp_group,
        export_href=export_url("/complaints", **export_params),
    )


@router.post("/customers/{customer_id}/complaints")
def complaint_create(
    request: Request,
    customer_id: int,
    title: str = Form(""),
    category: str = Form(""),
    details: str = Form(""),
    assigned_agent_id: str = Form(""),
):
    if not auth.can(request.state.agent, "complaints"):
        return _forbidden()
    category = category.strip()
    if category not in repo.COMPLAINT_TYPE_LABELS:
        category = ""
    title = repo.COMPLAINT_TYPE_LABELS.get(category) or title.strip()
    if not title:
        return _redirect(
            f"/customers/{customer_id}?tab=complaints",
            flash="Pick the problem, or choose Other and write it.",
            level="err",
        )
    actor = (request.state.agent or {}).get("name")
    stamp = now_iso()
    raw_agent = assigned_agent_id.strip()
    agent_id = int(raw_agent) if raw_agent.isdigit() else None
    with transaction() as conn:
        exists = conn.execute("SELECT id FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if exists is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        assigned_to = _agent_name_for(conn, agent_id)
        status = "in_progress" if agent_id else "open"
        conn.execute(
            "INSERT INTO complaints(customer_id, title, category, details, status, assigned_agent_id, "
            "assigned_to, created_by, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (customer_id, title, category, details.strip(), status, agent_id, assigned_to,
             actor, stamp, stamp),
        )
        complaint_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        repo.set_complaint_customers(conn, complaint_id, [customer_id])
        who = f" → {assigned_to}" if assigned_to else ""
        log_activity(conn, "complaint_opened", f"Complaint: {title}{who}",
                     customer_id=customer_id, actor=actor)
        check = (
            line_check.start_check(conn, complaint_id, actor=actor)
            if category in line_check.TRIGGER_CATEGORIES else None
        )
    from ..whatsapp_notify import complaint_whatsapp_primary_url

    wa_url = complaint_whatsapp_primary_url(
        complaint_id,
        assigned_agent_id=agent_id,
        event="opened",
        actor_agent_id=(request.state.agent or {}).get("id"),
    ) or ""
    flash = f"Complaint logged{who}."
    if check:
        flash += f" Line check: {check['message']}"
    if wa_url:
        flash += " WhatsApp is opening on this phone."
    return _redirect("/complaints", flash=flash, whatsapp_url=wa_url, open_whatsapp=bool(wa_url))


@router.post("/complaints/{complaint_id}/line-check")
def complaint_line_check(request: Request, complaint_id: int):
    if not auth.can(request.state.agent, "complaints"):
        return _forbidden()
    actor = (request.state.agent or {}).get("name")
    with transaction() as conn:
        result = line_check.start_check(conn, complaint_id, actor=actor)
    level = "err" if result["status"] in ("error", "no_line") else "ok"
    return _redirect(f"/complaints#complaint-{complaint_id}", flash=result["message"], level=level)


@router.post("/complaints/{complaint_id}/assign")
def complaint_assign(
    request: Request,
    complaint_id: int,
    assigned_agent_id: str = Form(""),
):
    if not auth.can(request.state.agent, "complaints"):
        return _forbidden()
    actor = (request.state.agent or {}).get("name")
    raw = assigned_agent_id.strip()
    agent_id = int(raw) if raw.isdigit() else None
    stamp = now_iso()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM complaints WHERE id = ?", (complaint_id,)).fetchone()
        if row is None:
            return _redirect("/complaints", flash="Complaint not found.", level="err")
        assigned_to = _agent_name_for(conn, agent_id)
        status = "in_progress" if agent_id else "open"
        if row["status"] == "fixed":
            status = "fixed"
        conn.execute(
            "UPDATE complaints SET assigned_agent_id = ?, assigned_to = ?, status = ?, "
            "updated_at = ? WHERE id = ?",
            (agent_id, assigned_to, status, stamp, complaint_id),
        )
        log_activity(
            conn, "complaint_assigned",
            f"Complaint #{complaint_id} assigned to {assigned_to or 'nobody'}",
            customer_id=int(row["customer_id"]), actor=actor,
        )
    from ..whatsapp_notify import complaint_whatsapp_primary_url

    wa_url = ""
    if assigned_to:
        wa_url = complaint_whatsapp_primary_url(
            complaint_id,
            assigned_agent_id=agent_id,
            event="assigned",
            actor_agent_id=(request.state.agent or {}).get("id"),
        ) or ""
    flash = f"Assigned to {assigned_to}." if assigned_to else "Assignment cleared."
    if wa_url:
        flash += " WhatsApp is opening on this phone."
    return _redirect("/complaints", flash=flash, whatsapp_url=wa_url, open_whatsapp=bool(wa_url))


@router.post("/complaints/{complaint_id}/note")
def complaint_note(
    request: Request,
    complaint_id: int,
    last_note: str = Form(...),
):
    if not auth.can(request.state.agent, "complaints"):
        return _forbidden()
    note = last_note.strip()
    if not note:
        return _redirect("/complaints", flash="Write a follow-up note.", level="err")
    actor = (request.state.agent or {}).get("name")
    stamp = now_iso()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM complaints WHERE id = ?", (complaint_id,)).fetchone()
        if row is None:
            return _redirect("/complaints", flash="Complaint not found.", level="err")
        conn.execute(
            "UPDATE complaints SET last_note = ?, status = CASE WHEN status = 'fixed' "
            "THEN status ELSE 'in_progress' END, updated_at = ? WHERE id = ?",
            (note, stamp, complaint_id),
        )
        log_activity(conn, "complaint_note", f"Follow-up on complaint #{complaint_id}",
                     customer_id=int(row["customer_id"]), actor=actor)
    return _redirect("/complaints", flash="Follow-up saved.")


@router.post("/complaints/{complaint_id}/fix")
def complaint_fix(
    request: Request,
    complaint_id: int,
    resolution: str = Form(""),
    resolution_category: str = Form(""),
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    pole_tag: str = Form(""),
    line_id: str = Form(""),
):
    if not auth.can(request.state.agent, "complaints"):
        return _forbidden()
    blocked = _require_field_duty(request, "/complaints")
    if blocked:
        return blocked
    fix_code = resolution_category.strip()
    if fix_code not in repo.COMPLAINT_FIX_LABELS:
        fix_code = ""
    note = resolution.strip()
    if fix_code == "other" and not note:
        return _redirect(f"/complaints#complaint-{complaint_id}",
                         flash="For Others, write what was done.", level="err")
    actor = (request.state.agent or {}).get("name") or "agent"
    agent_id = (request.state.agent or {}).get("id")
    stamp = now_iso()
    coords = field.parse_coords(lat, lng)
    acc = field.parse_accuracy(accuracy)
    pole = pole_tag.strip()[:80]
    mapped_line_id = int(line_id) if (line_id or "").strip().isdigit() else None
    with transaction() as conn:
        row = conn.execute("SELECT * FROM complaints WHERE id = ?", (complaint_id,)).fetchone()
        if row is None:
            return _redirect("/complaints", flash="Complaint not found.", level="err")
        fix_label = repo.COMPLAINT_FIX_LABELS.get(fix_code, "") if fix_code != "other" else ""
        resolution = " — ".join(x for x in (fix_label, note) if x) or row["last_note"] or "Fixed"
        mapped_name = line_check.map_on_close(
            conn,
            customer_id=int(row["customer_id"]),
            line_id=mapped_line_id,
            pole_tag=pole,
        )
        conn.execute(
            "UPDATE complaints SET status = 'fixed', resolution = ?, resolution_category = ?, "
            "resolved_by = ?, resolved_agent_id = ?, resolved_at = ?, updated_at = ?, "
            "rating_token = COALESCE(rating_token, ?), pole_tag = ?, line_id = ?, "
            "fix_lat = ?, fix_lng = ? WHERE id = ?",
            (
                resolution,
                fix_code,
                actor,
                int(agent_id) if agent_id else None,
                stamp,
                stamp,
                secrets.token_urlsafe(6),
                pole,
                mapped_line_id,
                coords[0] if coords else None,
                coords[1] if coords else None,
                complaint_id,
            ),
        )
        field.record_visit(
            conn,
            agent_id=int(agent_id) if agent_id else None,
            customer_id=int(row["customer_id"]),
            lat=coords[0] if coords else None,
            lng=coords[1] if coords else None,
            accuracy=acc,
            source="complaint",
        )
        extra = []
        if pole:
            extra.append(f"pole {pole}")
        if mapped_name:
            extra.append(f"line {mapped_name}")
        where = f" ({', '.join(extra)})" if extra else ""
        log_activity(
            conn, "complaint_fixed",
            f"Complaint #{complaint_id} fixed by {actor}: {row['title']}{where}",
            customer_id=int(row["customer_id"]), actor=actor,
            lat=coords[0] if coords else None,
            lng=coords[1] if coords else None,
            loc_accuracy=acc,
        )
    flash = f"Marked fixed by {actor}. Office will send the completion WhatsApp to the customer."
    return _redirect(
        f"/complaints#complaint-{complaint_id}",
        flash=flash,
    )


@router.post("/complaints/{complaint_id}/delete")
def complaint_delete(
    request: Request,
    complaint_id: int,
    next: str = Form(""),
):
    if not auth.is_admin(request.state.agent):
        return _forbidden("Only admin can delete complaints.")
    actor = (request.state.agent or {}).get("name") or "admin"
    with transaction() as conn:
        row = conn.execute("SELECT * FROM complaints WHERE id = ?", (complaint_id,)).fetchone()
        if row is None:
            return _redirect("/complaints", flash="Complaint not found.", level="err")
        customer_id = int(row["customer_id"])
        title = (row["title"] or "").strip() or "complaint"
        conn.execute("DELETE FROM line_checks WHERE complaint_id = ?", (complaint_id,))
        conn.execute("DELETE FROM complaints WHERE id = ?", (complaint_id,))
        log_activity(
            conn,
            "complaint_deleted",
            f"Complaint #{complaint_id} deleted: {title}",
            customer_id=customer_id,
            actor=actor,
        )
    dest = _safe_next(next, "/complaints")
    return _redirect(dest, flash=f"Complaint #{complaint_id} deleted.")


# --------------------------------------------------------------------------- #
# Packages
# --------------------------------------------------------------------------- #

PACKAGE_LIST_LIMIT = 250


@router.get("/packages")
def packages_list(request: Request):
    params = request.query_params
    view = params.get("view", "in_use")
    in_use = {"in_use": True, "unused": False}.get(view)
    query = params.get("q", "")
    provider = params.get("provider", "")
    export = wants_csv(request)
    allowed = enabled_providers()
    if provider and provider not in allowed:
        provider = ""

    with connection() as conn:
        rows = repo.list_packages(
            conn,
            provider=provider,
            query=query,
            in_use=in_use,
            limit=None if export else PACKAGE_LIST_LIMIT,
            providers=allowed,
        )
        counts = repo.count_packages(conn, allowed)

    if export:
        return list_exports.packages_csv(rows)
    return _render(
        request,
        "packages.html",
        rows=rows,
        counts=counts,
        view=view,
        provider=provider,
        q=query,
        providers=filter_providers(),
        truncated=len(rows) >= PACKAGE_LIST_LIMIT,
        limit=PACKAGE_LIST_LIMIT,
        export_href=export_url("/packages", q=query, provider=provider, view=view),
    )


@router.post("/packages/new")
def package_create(
    provider: str = Form(...),
    name: str = Form(...),
    price: str = Form("0"),
    validity_days: str = Form(""),
    gst_percentage: str = Form("0"),
    notes: str = Form(""),
):
    provider = provider.strip().lower()
    if not provider_enabled(provider):
        return _redirect("/packages", flash=disabled_message(provider), level="err")
    plan_name = name.strip()
    price_paise = to_paise(price)
    validity = int(validity_days) if validity_days.strip().isdigit() else 0
    if not validity:
        # Derive the term from the plan name (Railtel " x6" style suffixes).
        validity = price_plan(plan_name, price)["validity_days"]

    try:
        with transaction() as conn:
            conn.execute(
                "INSERT INTO packages(provider, name, price_paise, validity_days, billing_type, "
                "gst_percentage, active, notes, created_at) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (
                    provider,
                    plan_name,
                    price_paise,
                    validity,
                    billing.billing_type_for(provider),
                    float(gst_percentage or 0),
                    notes.strip(),
                    now_iso(),
                ),
            )
    except Exception as exc:
        return _redirect("/packages", flash=f"Could not add plan: {exc}", level="err")
    return _redirect("/packages", flash=f"Plan '{plan_name}' added.")


@router.post("/packages/{package_id}/edit")
def package_edit(
    package_id: int,
    name: str = Form(...),
    price: str = Form("0"),
    validity_days: str = Form("30"),
    gst_percentage: str = Form("0"),
    active: str = Form(""),
    notes: str = Form(""),
):
    with transaction() as conn:
        conn.execute(
            "UPDATE packages SET name = ?, price_paise = ?, validity_days = ?, gst_percentage = ?, "
            "active = ?, notes = ? WHERE id = ?",
            (
                name.strip(),
                to_paise(price),
                int(validity_days) if validity_days.strip().isdigit() else 30,
                float(gst_percentage or 0),
                1 if (active or "").strip().lower() in {"1", "on", "true", "yes"} else 0,
                notes.strip(),
                package_id,
            ),
        )
    return _redirect("/packages", flash="Plan saved.")


@router.post("/packages/{package_id}/delete")
def package_delete(package_id: int):
    with transaction() as conn:
        used = conn.execute(
            "SELECT COUNT(*) AS n FROM connections WHERE package_id = ?", (package_id,)
        ).fetchone()["n"]
        if used:
            return _redirect(
                "/packages",
                flash=f"{used} connection(s) still use this plan. Move them first.",
                level="err",
            )
        conn.execute("DELETE FROM packages WHERE id = ?", (package_id,))
    return _redirect("/packages", flash="Plan deleted.")


# --------------------------------------------------------------------------- #
# Reports hub
# --------------------------------------------------------------------------- #

@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request):
    if not auth.can(request.state.agent, "activity"):
        return _forbidden()
    params = request.query_params
    viewer = request.state.agent or {}
    is_owner = auth.sees_all_settlements(viewer)
    day_to = (params.get("to") or "").strip() or today().strftime("%Y-%m-%d")
    day_from = (params.get("from") or "").strip() or add_days(today(), -6).strftime("%Y-%m-%d")
    try:
        agent_filter = int(params.get("agent_id") or 0) or None
    except ValueError:
        agent_filter = None
    if not is_owner:
        agent_filter = int(viewer.get("id") or 0) or None
    with connection() as conn:
        wa = repo.reports_whatsapp_summary(
            conn, agent_id=agent_filter, day_from=day_from, day_to=day_to
        )
        money = repo.reports_money_snapshot(
            conn, agent_id=agent_filter, day_from=day_from, day_to=day_to
        )
        outside = repo.reports_outside_renewals(
            conn, day_from=day_from, day_to=day_to, limit=80
        )
        agents = repo.list_agents(conn, active_only=False) if is_owner else []
    outside_needs = sum(1 for row in outside if row.get("needs_followup"))
    return _render(
        request,
        "reports.html",
        wa=wa,
        money=money,
        outside=outside,
        outside_needs=outside_needs,
        agents=agents,
        is_owner=is_owner,
        agent_filter=agent_filter,
        day_from=day_from,
        day_to=day_to,
    )


def _finance_month(params) -> str:
    raw = (params.get("month") or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", raw):
        year, month = int(raw[:4]), int(raw[5:7])
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
    return today().strftime("%Y-%m")


def _month_bounds(month: str) -> tuple:
    from datetime import date, timedelta

    year, mon = int(month[:4]), int(month[5:7])
    start = date(year, mon, 1)
    end = date(year + 1, 1, 1) - timedelta(days=1) if mon == 12 else date(year, mon + 1, 1) - timedelta(days=1)
    return start, end


def _month_choices() -> list[dict]:
    import calendar

    year, mon = today().year, today().month
    choices = []
    for _ in range(14):
        choices.append({"value": f"{year:04d}-{mon:02d}", "label": f"{calendar.month_name[mon]} {year}"})
        mon -= 1
        if mon == 0:
            mon = 12
            year -= 1
    return choices


def _admin_only(request: Request, message: str = "Finance analysis is only for an admin."):
    if not auth.is_admin(request.state.agent):
        return _forbidden(message)
    return None


def _finance_page(request: Request, month: str, summary: dict):
    collections = summary.get("collections") or {
        "count": 0, "railtel_count": 0, "hathway_count": 0,
        "total_paise": 0, "railtel_paise": 0, "hathway_paise": 0, "other_paise": 0,
    }
    return _render(
        request,
        "fin_analysis.html",
        month=month,
        month_options=_month_choices(),
        error=summary.get("error") or "",
        ready=bool(summary.get("ready")),
        online_topup=summary.get("online_topup") or {"count": 0, "amount_paise": 0},
        anp_share=summary.get("anp_share") or {"count": 0, "amount_paise": 0},
        transfer=summary.get("transfer") or {"count": 0, "amount_paise": 0},
        termplan=summary.get("termplan") or {"count": 0, "amount_paise": 0},
        net_paise=summary.get("net_paise") or 0,
        collections=collections,
        wallet=summary.get("wallet") or {
            "raw": "", "amount_paise": 0, "checked_at": "", "error": "", "ready": False,
        },
        notes=summary.get("notes") or [],
        lines=summary.get("lines") or [],
        saved_from=summary.get("saved_from") or "",
        saved_to=summary.get("saved_to") or "",
        saved_at=summary.get("saved_at") or "",
        saved_rows=summary.get("saved_rows") or 0,
        saved_complete=bool(summary.get("saved_complete")),
        month_label=next((i["label"] for i in _month_choices() if i["value"] == month), month),
        hathway=summary.get("hathway") or {"ready": False, "error": "", "notes": [], "wallet": {}},
        hathway_saved=bool(
            (summary.get("hathway") or {}).get("saved_complete")
            and hathway_finance.month_ledger_span(month)[1] < today()
        ),
    )


def _finance_summary(month: str, hathway_error: str = "") -> dict:
    start, end = _month_bounds(month)
    summary = railtel_finance.summarize_file(railtel_finance.statement_path(month), start, end)
    span = railtel_finance.saved_span(month)
    summary["saved_rows"] = span.get("rows") or 0
    summary["saved_complete"] = bool(span.get("ready") and span.get("complete"))
    summary["saved_from"] = span.get("day_from") or ""
    summary["saved_to"] = span.get("day_to") or ""
    summary["saved_at"] = span.get("fetched_at") or ""
    with connection() as conn:
        wallet = railtel_finance.wallet_snapshot(conn)
        hw_wallet = hathway_finance.wallet_snapshot(conn)
        collections = railtel_finance.collection_snapshot(conn, start.isoformat(), end.isoformat())
    summary["wallet"] = wallet
    summary["collections"] = collections
    if summary.get("ready"):
        summary["notes"] = railtel_finance.analysis_notes(summary, collections, wallet)
    summary["hathway"] = hathway_finance.decorate(month, collections, hw_wallet, error=hathway_error)
    return summary


@router.get("/reports/railtel-wallet")
def railtel_wallet_retired():
    return RedirectResponse("/fin_analysis", status_code=303)


@router.get("/fin_analysis", response_class=HTMLResponse)
def fin_analysis_page(request: Request):
    denied = _admin_only(request)
    if denied:
        return denied
    month = _finance_month(request.query_params)
    return _finance_page(request, month, _finance_summary(month))


@router.post("/fin_analysis", response_class=HTMLResponse)
async def fin_analysis_submit(request: Request):
    denied = _admin_only(request)
    if denied:
        return denied
    form = await request.form()
    month = _finance_month(form)
    action = str(form.get("action") or "saved")
    upload = form.get("csv_file")
    if upload is not None and getattr(upload, "filename", ""):
        raw = await upload.read()
        if raw:
            railtel_finance.save_upload(raw, month)
    hathway_error = ""
    if action == "portal":
        span = railtel_finance.saved_span(month)
        if not (span.get("ready") and span.get("complete")):
            fetched = await asyncio.to_thread(railtel_finance.fetch_portal_statement, month)
            if not fetched.get("ok"):
                summary = _finance_summary(month)
                summary["error"] = fetched.get("error") or "Could not read the finance page."
                summary["ready"] = False
                return _finance_page(request, month, summary)
    elif action == "hathway":
        start, end = hathway_finance.month_ledger_span(month)
        saved = hathway_finance.load_saved(month)
        is_current = end >= today()
        if not saved.get("saved_complete") or is_current:
            fetched = await asyncio.to_thread(hathway_finance.fetch_portal_ledger, month)
            if not fetched.get("ok"):
                hathway_error = fetched.get("error") or "Could not read the Hathway party ledger."
    summary = _finance_summary(month, hathway_error=hathway_error)
    return _finance_page(request, month, summary)


# --------------------------------------------------------------------------- #
# Activity
# --------------------------------------------------------------------------- #

@router.get("/activity")
def activity_page(request: Request):
    export = wants_csv(request)
    params = request.query_params
    viewer = request.state.agent or {}
    is_owner = auth.sees_all_settlements(viewer)
    day_to = (params.get("to") or "").strip() or today().strftime("%Y-%m-%d")
    day_from = (params.get("from") or "").strip() or add_days(today(), -6).strftime("%Y-%m-%d")
    group = (params.get("group") or "").strip()
    try:
        agent_filter = int(params.get("agent_id") or 0) or None
    except ValueError:
        agent_filter = None
    if not is_owner:
        agent_filter = int(viewer.get("id") or 0) or None
    with connection() as conn:
        rows = repo.activity_log_rows(
            conn,
            agent_id=agent_filter,
            group=group,
            day_from=day_from,
            day_to=day_to,
            limit=EXPORT_ROW_LIMIT if export else 500,
        )
        agents = repo.list_agents(conn, active_only=False) if is_owner else []
    if export:
        return list_exports.activity_csv(rows, with_location=is_owner)
    return _render(
        request,
        "activity.html",
        rows=rows,
        agents=agents,
        groups=repo.ACTIVITY_GROUPS,
        is_owner=is_owner,
        agent_filter=agent_filter,
        group=group,
        day_from=day_from,
        day_to=day_to,
        export_href=export_url(
            "/activity", agent_id=agent_filter if is_owner else None,
            group=group, **{"from": day_from, "to": day_to},
        ),
    )


# --------------------------------------------------------------------------- #
# Settings: agents + Bix sync
# --------------------------------------------------------------------------- #

@router.get("/settings")
def settings_home(request: Request):
    dest = "/settings/agents" if auth.can(request.state.agent, "agents") else "/settings/bix"
    if not auth.can(request.state.agent, "agents") and not auth.can(request.state.agent, "bix_sync"):
        if auth.is_admin(request.state.agent):
            return RedirectResponse("/settings/providers", status_code=303)
        return _forbidden()
    return RedirectResponse(dest, status_code=303)


@router.get("/settings/providers", response_class=HTMLResponse)
def settings_providers_page(request: Request):
    if not auth.is_admin(request.state.agent):
        return _forbidden("Only an admin can choose which providers this operator uses.")
    with connection() as conn:
        enabled = set(enabled_providers(conn))
        present = set(providers_with_connections(conn))
    from ..operator_profile import is_operator_instance

    modules = MODULES
    if is_operator_instance():
        modules = tuple(module for module in MODULES if module["key"] in enabled)
    return _render(
        request,
        "settings_providers.html",
        settings_tab="providers",
        modules=modules,
        enabled=enabled,
        present=present,
    )


@router.post("/settings/providers")
async def settings_providers_save(request: Request):
    if not auth.is_admin(request.state.agent):
        return _forbidden("Only an admin can choose which providers this operator uses.")
    form = await request.form()
    chosen = [str(value) for value in form.getlist("provider")]
    try:
        with transaction() as conn:
            enabled = save_enabled_providers(conn, chosen)
            labels = ", ".join(
                next(module["label"] for module in MODULES if module["key"] == key)
                for key in enabled
            ) or "none"
            log_activity(
                conn,
                "providers_enabled",
                f"Enabled providers set to {labels}",
                actor=auth.job_requested_by(request.state.agent),
            )
    except ValueError as exc:
        return _redirect("/settings/providers", flash=str(exc), level="err")
    return _redirect("/settings/providers", flash=f"Providers saved: {labels}.")


@router.get("/settings/features", response_class=HTMLResponse)
def settings_features_page(request: Request):
    if not auth.is_admin(request.state.agent):
        return _forbidden("Only an admin can turn platform features on or off.")
    from ..operator_profile import is_operator_instance
    from ..platform_features import FEATURES, enabled_features, feature_groups

    if not is_operator_instance():
        return _redirect("/settings/providers", flash="VK Digital keeps every platform feature on.")
    with connection() as conn:
        enabled = set(enabled_features(conn))
    return _render(
        request,
        "settings_features.html",
        settings_tab="features",
        features=FEATURES,
        feature_groups=feature_groups(),
        enabled=enabled,
    )


@router.post("/settings/features")
async def settings_features_save(request: Request):
    if not auth.is_admin(request.state.agent):
        return _forbidden("Only an admin can turn platform features on or off.")
    from ..operator_profile import is_operator_instance
    from ..platform_features import FEATURES, save_features

    if not is_operator_instance():
        return _redirect("/settings/providers", flash="VK Digital keeps every platform feature on.", level="err")
    form = await request.form()
    chosen = [str(value) for value in form.getlist("feature")]
    with transaction() as conn:
        enabled = save_features(conn, chosen)
        labels = ", ".join(
            next(item["label"] for item in FEATURES if item["key"] == key) for key in enabled
        ) or "none"
        log_activity(
            conn,
            "features_enabled",
            f"Enabled features set to {labels}",
            actor=auth.job_requested_by(request.state.agent),
        )
    return _redirect("/settings/features", flash=f"Features saved: {labels}.")


@router.get("/settings/agents", response_class=HTMLResponse)
def agents_page(request: Request):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    with connection() as conn:
        agents = [auth.agent_from_row(row)
                  for row in conn.execute("SELECT * FROM agents ORDER BY role, name")]
        complaint_group = get_setting(conn, "complaint_whatsapp_group", "")
        area_options = repo.agent_area_options(conn)
        agent_areas = repo.list_all_agent_areas(conn)
    return _render(
        request,
        "settings_agents.html",
        agents=agents,
        permissions=auth.PERMISSIONS,
        provider_scopes=auth.PROVIDER_SCOPES,
        settings_tab="agents",
        complaint_whatsapp_group=complaint_group or settings.complaint_whatsapp_group,
        area_options=area_options,
        agent_areas=agent_areas,
    )


@router.get("/settings/whatsapp-screen")
def settings_whatsapp_screen(request: Request):
    if (request.state.agent or {}).get("role") != "admin":
        return _forbidden()
    return _render(request, "settings_whatsapp_screen.html", settings_tab="wa_screen")


@router.get("/settings/whatsapp-screen.png")
async def settings_whatsapp_screen_png(request: Request):
    if (request.state.agent or {}).get("role") != "admin":
        return _forbidden()
    from ..whatsapp_send import whatsapp_screen_png

    try:
        png = await asyncio.to_thread(whatsapp_screen_png)
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"WhatsApp browser not available: {exc}", status_code=503)
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/settings/complaint-whatsapp")
def settings_complaint_whatsapp(request: Request, group_name: str = Form("")):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    with transaction() as conn:
        set_setting(conn, "complaint_whatsapp_group", group_name.strip())
        log_activity(
            conn,
            "settings_updated",
            "Complaint WhatsApp group updated",
            actor=(request.state.agent or {}).get("name"),
        )
    return _redirect("/complaints", flash="Complaint WhatsApp group saved.")


def _checked_permissions(form) -> list[str]:
    return [str(value) for value in form.getlist("perm") if str(value) in auth.PERM_KEYS]


def _checked_areas(form) -> list[str]:
    return [str(value).strip() for value in form.getlist("area") if str(value).strip()]


@router.post("/settings/agents/new")
async def agent_create(
    request: Request,
    name: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form("collector"),
    phone: str = Form(""),
):
    name = name.strip()
    username = username.strip()
    role = role.strip() if role.strip() in ("admin", "collector") else "collector"
    if not name or not username or not password:
        return _redirect("/settings/agents", flash="Name, username and password are required.", level="err")
    policy = auth.password_policy_error(password)
    if policy:
        return _redirect("/settings/agents", flash=policy, level="err")
    form = await request.form()
    extra = _checked_permissions(form)
    perms = list(auth.PERM_KEYS) if role == "admin" else auth.permissions_for_role(role, extra)
    provider_scope = auth.parse_provider_scope(form.get("provider_scope"))
    stamp = now_iso()
    areas = _checked_areas(form)
    limit_to_areas = 1 if form.get("limit_to_areas") in {"1", "on", "true", "yes"} else 0
    if limit_to_areas and not areas:
        return _redirect(
            "/settings/agents",
            flash="Area-limited accounts need at least one locality ticked.",
            level="err",
        )
    try:
        with transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO agents(name, username, password_hash, role, permissions, phone, "
                "provider_scope, limit_to_areas, active, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (
                    name,
                    username,
                    auth.hash_password(password),
                    role,
                    json.dumps(perms),
                    phone.strip(),
                    provider_scope,
                    limit_to_areas,
                    stamp,
                    stamp,
                ),
            )
            repo.set_agent_areas(conn, int(cursor.lastrowid), areas)
            log_activity(conn, "agent_created", f"Agent {username} created ({role})",
                         actor=(request.state.agent or {}).get("name"))
    except Exception:
        return _redirect("/settings/agents", flash="That username is already taken.", level="err")
    return _redirect("/settings/agents", flash=f"Agent {username} created.")


@router.post("/settings/agents/{agent_id}/edit")
async def agent_edit(
    request: Request,
    agent_id: int,
    name: str = Form(...),
    role: str = Form("collector"),
    active: str = Form(""),
    password: str = Form(""),
    phone: str = Form(""),
):
    me = request.state.agent or {}
    role = role.strip() if role.strip() in ("admin", "collector") else "collector"
    form = await request.form()
    extra = _checked_permissions(form)
    perms = list(auth.PERM_KEYS) if role == "admin" else extra
    if not perms and role != "admin":
        perms = auth.ROLE_DEFAULTS["collector"]
    is_active = 1 if active in {"1", "on", "true", "yes"} else 0
    if me.get("id") == agent_id:
        is_active = 1
        role = "admin" if me.get("role") == "admin" else role
    provider_scope = auth.parse_provider_scope(form.get("provider_scope"))
    limit_to_areas = 1 if form.get("limit_to_areas") in {"1", "on", "true", "yes"} else 0
    # Owner cannot lock themselves out of the full platform.
    if me.get("id") == agent_id:
        limit_to_areas = 0
    areas = _checked_areas(form)
    if limit_to_areas and not areas:
        return _redirect(
            "/settings/agents",
            flash="Area-limited accounts need at least one locality ticked.",
            level="err",
        )
    stamp = now_iso()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            return _redirect("/settings/agents", flash="Agent not found.", level="err")
        fields = (
            "name = ?, role = ?, permissions = ?, phone = ?, provider_scope = ?, "
            "limit_to_areas = ?, active = ?, updated_at = ?"
        )
        values = [
            name.strip() or row["name"],
            role,
            json.dumps(perms),
            phone.strip(),
            provider_scope,
            limit_to_areas,
            is_active,
            stamp,
        ]
        if password.strip():
            policy = auth.password_policy_error(password.strip())
            if policy:
                return _redirect("/settings/agents", flash=policy, level="err")
            fields += ", password_hash = ?"
            values.append(auth.hash_password(password.strip()))
        values.append(agent_id)
        conn.execute(f"UPDATE agents SET {fields} WHERE id = ?", values)
        auth.invalidate_agent_cache(agent_id)
        repo.set_agent_areas(conn, agent_id, areas)
        log_activity(conn, "agent_updated", f"Agent {row['username']} updated",
                     actor=me.get("name"))
    scope_label = next(
        (label for key, label in auth.PROVIDER_SCOPES if key == provider_scope),
        provider_scope,
    )
    limit_note = " · areas only" if limit_to_areas else ""
    return _redirect(
        "/settings/agents",
        flash=f"Agent saved — customer access: {scope_label}{limit_note}.",
    )


@router.get("/settings/upi", response_class=HTMLResponse)
def settings_upi_page(request: Request):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    with connection() as conn:
        vpa = public_pay.effective_upi_vpa(conn)
        payee = public_pay.effective_payee_name(conn)
        enabled = public_pay.public_pay_enabled(conn)
        review_url = brand.google_review_url(conn)
    if settings.public_base_url:
        public_url = f"{settings.public_base_url.rstrip('/')}/pay"
    else:
        public_url = f"{str(request.base_url).rstrip('/')}/pay"
    public_qr_url = (
        "https://api.qrserver.com/v1/create-qr-code/?size=280x280&margin=10&data="
        + quote(public_url, safe="")
    )
    review_qr_url = (
        "https://api.qrserver.com/v1/create-qr-code/?size=280x280&margin=10&data="
        + quote(review_url, safe="")
    )
    return _render(
        request,
        "settings_upi.html",
        settings_tab="upi",
        vpa=vpa,
        payee=payee,
        enabled=enabled,
        public_url=public_url,
        public_qr_url=public_qr_url,
        google_review_url=review_url,
        google_review_qr_url=review_qr_url,
    )


@router.post("/settings/upi")
def settings_upi_save(
    request: Request,
    upi_vpa: str = Form(""),
    upi_payee: str = Form(""),
    enabled: str = Form(""),
    google_review_url: str = Form(""),
):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    portal_on = (enabled or "").strip().lower() not in {"", "0", "false", "off", "no"}
    review = (google_review_url or "").strip() or brand.DEFAULT_GOOGLE_REVIEW_URL
    if not brand.is_google_review_url(review):
        return _redirect(
            "/settings/upi",
            flash="Google review link must be an https:// Google Maps or share.google URL.",
            level="err",
        )
    with transaction() as conn:
        public_pay.save_public_pay_settings(
            conn,
            upi_vpa=upi_vpa,
            upi_payee=upi_payee,
            enabled=portal_on,
        )
        set_setting(conn, "google_review_url", review)
        log_activity(
            conn,
            "settings_updated",
            "Customer pay UPI settings updated",
            actor=(request.state.agent or {}).get("name"),
        )
    return _redirect("/settings/upi", flash="UPI, pay portal and Google review settings saved.")


@router.get("/settings/whatsapp-templates", response_class=HTMLResponse)
def settings_wa_templates_page(request: Request):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    from .. import wa_templates

    groups = []
    for group_key, group_label in wa_templates.GROUP_LABELS.items():
        items = [
            {
                **spec,
                "text": wa_templates.get_template(spec["key"]),
                "customised": wa_templates.is_customised(spec["key"]),
                "preview": wa_templates.preview(spec["key"]),
            }
            for spec in wa_templates.TEMPLATES
            if spec["group"] == group_key
        ]
        groups.append({"key": group_key, "label": group_label, "templates": items})
    return _render(
        request,
        "settings_whatsapp_templates.html",
        settings_tab="wa_templates",
        groups=groups,
        sample_values=wa_templates.SAMPLE_VALUES,
    )


@router.post("/settings/whatsapp-templates")
async def settings_wa_templates_save(request: Request):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    from .. import wa_templates

    form = await request.form()
    action = str(form.get("action") or "save")
    actor = (request.state.agent or {}).get("name")
    dest = "/settings/whatsapp-templates"

    if action.startswith("reset:"):
        key = action.split(":", 1)[1]
        if key not in wa_templates.TEMPLATES_BY_KEY:
            return _redirect(dest, flash="Unknown template.", level="err")
        label = wa_templates.TEMPLATES_BY_KEY[key]["label"]
        with transaction() as conn:
            wa_templates.reset_template(conn, key)
            log_activity(conn, "settings_updated", f"WhatsApp template reset: {label}", actor=actor)
        wa_templates.clear_cache()
        return _redirect(dest, flash=f"“{label}” restored to the default text.")

    changed: list[str] = []
    warnings: list[str] = []
    with transaction() as conn:
        for spec in wa_templates.TEMPLATES:
            field = f"tpl__{spec['key']}"
            if field not in form:
                continue
            text = str(form.get(field) or "")
            if wa_templates._normalise(text) == wa_templates._normalise(
                wa_templates.get_template(spec["key"])
            ):
                continue
            bad = wa_templates.unknown_placeholders(spec["key"], text)
            if bad:
                warnings.append(
                    f"“{spec['label']}” not saved — unknown "
                    + ", ".join("{" + b + "}" for b in bad)
                )
                continue
            wa_templates.save_template(conn, spec["key"], text)
            changed.append(spec["label"])
        if changed:
            log_activity(
                conn,
                "settings_updated",
                "WhatsApp templates updated: " + ", ".join(changed),
                actor=actor,
            )
    wa_templates.clear_cache()
    if warnings:
        msg = "; ".join(warnings)
        if changed:
            msg = "Saved " + ", ".join(changed) + ". " + msg
        return _redirect(dest, flash=msg, level="err")
    if not changed:
        return _redirect(dest, flash="No changes to save.")
    return _redirect(dest, flash="Saved: " + ", ".join(changed) + ".")


@router.get("/settings/hathway-expiry", response_class=HTMLResponse)
def hathway_expiry_page(request: Request):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    with connection() as conn:
        batches = conn.execute(
            "SELECT id, filename, status, row_count, created_by, created_at, applied_at, summary_json "
            "FROM hathway_expiry_batches ORDER BY id DESC LIMIT 12"
        ).fetchall()
        latest = conn.execute(
            "SELECT * FROM hathway_expiry_batches WHERE status = 'preview' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        preview_rows = []
        if latest:
            try:
                preview_rows = json.loads(latest["payload_json"] or "[]")
            except ValueError:
                preview_rows = []
        preview_summary = hathway_expiry_sync.summarize(preview_rows) if preview_rows else None
        applied_summaries = []
        for batch in batches:
            extra = {}
            if batch["summary_json"]:
                try:
                    extra = json.loads(batch["summary_json"])
                except ValueError:
                    extra = {}
            applied_summaries.append({**dict(batch), "summary": extra})
    return _render(
        request,
        "settings_hathway_expiry.html",
        batches=applied_summaries,
        preview=latest,
        preview_rows=preview_rows[:80],
        preview_total=len(preview_rows),
        preview_summary=preview_summary,
        settings_tab="hathway_expiry",
    )


@router.post("/settings/hathway-expiry/upload")
async def hathway_expiry_upload(request: Request, file: UploadFile = File(...)):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    filename = (file.filename or "PlanExpiry.xls").strip()
    suffix = Path(filename).suffix.lower() or ".xls"
    raw = await file.read()
    if not raw:
        return _redirect("/settings/hathway-expiry", flash="The file was empty.", level="err")
    tmp = Path(tempfile.mkdtemp(prefix="vkp_hwexp_")) / f"upload{suffix}"
    tmp.write_bytes(raw)
    try:
        items = hathway_expiry_sync.parse_plan_expiry_file(tmp)
    except ValueError as exc:
        return _redirect("/settings/hathway-expiry", flash=str(exc), level="err")
    except Exception as exc:
        return _redirect("/settings/hathway-expiry", flash=f"Could not read that file: {exc}", level="err")

    with transaction() as conn:
        preview_rows = hathway_expiry_sync.preview(conn, items)
        conn.execute(
            "INSERT INTO hathway_expiry_batches(filename, status, row_count, payload_json, "
            "created_by, created_at) VALUES(?, 'preview', ?, ?, ?, ?)",
            (
                filename,
                len(preview_rows),
                json.dumps(preview_rows),
                (request.state.agent or {}).get("name"),
                now_iso(),
            ),
        )
    counts = hathway_expiry_sync.summarize(preview_rows)
    return _redirect(
        "/settings/hathway-expiry",
        flash=(
            f"Read {counts['total']} STB(s): {counts['expiry_change']} expiry to update, "
            f"{counts['pack_change']} pack(s) to set, {counts['unchanged']} already matching, "
            f"{counts['unmatched']} not on this platform. Al-la-carte ignored. "
            "Bix billing plans are not changed."
        ),
    )


@router.post("/settings/hathway-expiry/{batch_id}/apply")
def hathway_expiry_apply(request: Request, batch_id: int):
    if not auth.can(request.state.agent, "agents"):
        return _forbidden()
    actor = (request.state.agent or {}).get("name")
    with transaction() as conn:
        batch = conn.execute(
            "SELECT * FROM hathway_expiry_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if batch is None or batch["status"] != "preview":
            return _redirect(
                "/settings/hathway-expiry",
                flash="That preview is no longer waiting.",
                level="err",
            )
        try:
            rows = json.loads(batch["payload_json"] or "[]")
        except ValueError:
            return _redirect(
                "/settings/hathway-expiry",
                flash="The preview data is damaged.",
                level="err",
            )
        summary = hathway_expiry_sync.apply_preview(conn, rows, actor=actor)
        conn.execute(
            "UPDATE hathway_expiry_batches SET status = 'applied', applied_at = ?, summary_json = ? "
            "WHERE id = ?",
            (now_iso(), json.dumps(summary), batch_id),
        )
    return _redirect(
        "/settings/hathway-expiry",
        flash=(
            f"Hathway expiry: {summary['updated']} STB(s) updated "
            f"({summary['expiry_change']} expiry, {summary['pack_change']} pack). "
            f"{summary['unmatched']} left unmatched. Customer plans and bills were not changed."
        ),
    )


@router.get("/settings/bix", response_class=HTMLResponse)
def bix_page(request: Request):
    master_path = bix_sync.master_accounts_path()
    master_exists = master_path.is_file()
    master_count = 0
    if master_exists:
        try:
            master_count = len(bix_sync.load_master_items())
        except Exception:
            master_count = 0
    with connection() as conn:
        batches = conn.execute(
            "SELECT id, filename, status, row_count, created_by, created_at, applied_at, summary_json "
            "FROM bix_sync_batches ORDER BY id DESC LIMIT 12"
        ).fetchall()
        latest = conn.execute(
            "SELECT * FROM bix_sync_batches WHERE status = 'preview' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        preview_rows = []
        if latest:
            try:
                preview_rows = json.loads(latest["payload_json"] or "[]")
            except ValueError:
                preview_rows = []
    return _render(
        request,
        "settings_bix.html",
        batches=batches,
        preview=latest,
        preview_rows=preview_rows[:80],
        preview_total=len(preview_rows),
        settings_tab="bix",
        master_path=str(master_path),
        master_exists=master_exists,
        master_count=master_count,
    )


@router.post("/settings/bix/upload")
async def bix_upload(request: Request, file: UploadFile = File(...)):
    filename = (file.filename or "bix.xls").strip()
    suffix = Path(filename).suffix.lower() or ".xls"
    raw = await file.read()
    if not raw:
        return _redirect("/settings/bix", flash="The file was empty.", level="err")
    tmp = Path(tempfile.mkdtemp(prefix="vkp_bix_")) / f"upload{suffix}"
    tmp.write_bytes(raw)
    try:
        items = bix_sync.parse_bix_customers(tmp)
    except ValueError as exc:
        return _redirect("/settings/bix", flash=str(exc), level="err")
    except Exception as exc:
        return _redirect("/settings/bix", flash=f"Could not read that file: {exc}", level="err")

    with transaction() as conn:
        preview_rows = bix_sync.preview(conn, items)
        conn.execute(
            "INSERT INTO bix_sync_batches(filename, status, row_count, payload_json, "
            "created_by, created_at) VALUES(?, 'preview', ?, ?, ?, ?)",
            (
                filename,
                len(preview_rows),
                json.dumps(preview_rows),
                (request.state.agent or {}).get("name"),
                now_iso(),
            ),
        )
    adjust = sum(1 for r in preview_rows if r["action"] == "adjust")
    create = sum(1 for r in preview_rows if r["action"] == "create")
    same = sum(1 for r in preview_rows if r["action"] == "unchanged")
    return _redirect(
        "/settings/bix",
        flash=f"Read {len(preview_rows)} Bix customer(s): {adjust} due to update, "
              f"{same} already matching, {create} not in this platform.",
    )


@router.post("/settings/bix/{batch_id}/apply")
def bix_apply(
    request: Request,
    batch_id: int,
    create_missing: str = Form(""),
):
    create = create_missing in {"1", "on", "true", "yes"}
    actor = (request.state.agent or {}).get("name")
    with transaction() as conn:
        batch = conn.execute(
            "SELECT * FROM bix_sync_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if batch is None or batch["status"] != "preview":
            return _redirect("/settings/bix", flash="That preview is no longer waiting.", level="err")
        try:
            rows = json.loads(batch["payload_json"] or "[]")
        except ValueError:
            return _redirect("/settings/bix", flash="The preview data is damaged.", level="err")
        summary = bix_sync.apply_preview(conn, rows, create_missing=create, actor=actor)
        conn.execute(
            "UPDATE bix_sync_batches SET status = 'applied', applied_at = ?, summary_json = ? "
            "WHERE id = ?",
            (now_iso(), json.dumps(summary), batch_id),
        )
    return _redirect(
        "/settings/bix",
        flash=(
            f"Bix dues: {summary['adjusted']} updated, {summary['unchanged']} already matching, "
            f"{summary['skipped']} left out. Hathway boxes were not added or removed. "
            f"History linked for {summary.get('history_matched', 0)}."
        ),
    )


@router.post("/settings/bix/sync-master/preview")
def bix_sync_master_preview(request: Request):
    try:
        items = bix_sync.load_master_items()
    except FileNotFoundError as exc:
        return _redirect("/settings/bix", flash=str(exc), level="err")
    with transaction() as conn:
        preview_rows = bix_sync.preview(conn, items)
        conn.execute(
            "INSERT INTO bix_sync_batches(filename, status, row_count, payload_json, "
            "created_by, created_at) VALUES(?, 'preview', ?, ?, ?, ?)",
            (
                "bix_accounts.csv (master)",
                len(preview_rows),
                json.dumps(preview_rows),
                (request.state.agent or {}).get("name"),
                now_iso(),
            ),
        )
    adjust = sum(1 for r in preview_rows if r["action"] == "adjust")
    create = sum(1 for r in preview_rows if r["action"] == "create")
    same = sum(1 for r in preview_rows if r["action"] == "unchanged")
    return _redirect(
        "/settings/bix",
        flash=f"Master file: {len(preview_rows)} household(s) — {adjust} due update, "
              f"{same} same, {create} not on platform.",
    )


@router.post("/settings/bix/sync-master/apply")
def bix_sync_master_apply(
    request: Request,
    create_missing: str = Form(""),
):
    create = create_missing in {"1", "on", "true", "yes"}
    actor = (request.state.agent or {}).get("name")
    with transaction() as conn:
        batch = conn.execute(
            "SELECT * FROM bix_sync_batches WHERE filename = ? AND status = 'preview' "
            "ORDER BY id DESC LIMIT 1",
            ("bix_accounts.csv (master)",),
        ).fetchone()
        if batch is None:
            return _redirect(
                "/settings/bix",
                flash="Preview the master file first.",
                level="err",
            )
        try:
            rows = json.loads(batch["payload_json"] or "[]")
        except ValueError:
            return _redirect("/settings/bix", flash="The preview data is damaged.", level="err")
        summary = bix_sync.apply_preview(conn, rows, create_missing=create, actor=actor)
        conn.execute(
            "UPDATE bix_sync_batches SET status = 'applied', applied_at = ?, summary_json = ? "
            "WHERE id = ?",
            (now_iso(), json.dumps(summary), batch["id"]),
        )
    return _redirect(
        "/settings/bix",
        flash=(
            f"Master dues: {summary['adjusted']} updated, {summary['skipped']} left out. "
            f"Hathway boxes were not added or removed. "
            f"History linked for {summary.get('history_matched', 0)}."
        ),
    )


@router.post("/settings/bix/sync-master/now")
def bix_sync_master_now(
    request: Request,
    create_missing: str = Form(""),
):
    """Preview + apply the on-disk Bix master in one step."""
    create = create_missing in {"1", "on", "true", "yes"}
    actor = (request.state.agent or {}).get("name")
    try:
        items = bix_sync.load_master_items()
    except FileNotFoundError as exc:
        return _redirect("/settings/bix", flash=str(exc), level="err")
    with transaction() as conn:
        preview_rows = bix_sync.preview(conn, items)
        summary = bix_sync.apply_preview(conn, preview_rows, create_missing=create, actor=actor)
        conn.execute(
            "INSERT INTO bix_sync_batches(filename, status, row_count, payload_json, "
            "summary_json, created_by, created_at, applied_at) "
            "VALUES(?, 'applied', ?, ?, ?, ?, ?, ?)",
            (
                "bix_accounts.csv (master)",
                len(preview_rows),
                json.dumps(preview_rows),
                json.dumps(summary),
                actor,
                now_iso(),
                now_iso(),
            ),
        )
    return _redirect(
        "/settings/bix",
        flash=(
            f"Bix dues for households already here: {summary['adjusted']} updated, "
            f"{summary['skipped']} left out. Hathway boxes were not added or removed."
        ),
    )


@router.get("/settings/bix-history", response_class=HTMLResponse)
def bix_history_page(request: Request):
    cookies_path = settings.bix_history_db.parent / "cookies.json"
    with connection() as conn:
        stats = bix_history.imported_stats(conn)
        unmatched = bix_history.unmatched_customers(conn)
        schedule = bix_schedule.history_schedule(conn)
        last_new = bix_history.last_import_new_customers(conn)
        missing = bix_history.preview_missing_ledger(conn)
    return _render(
        request,
        "settings_bix_history.html",
        archive=bix_history.archive_peek(),
        stats=stats,
        unmatched=unmatched,
        last_new=last_new,
        missing=missing,
        schedule=schedule,
        cookies_exists=cookies_path.is_file(),
        cookies_path=str(cookies_path),
        extract_job=bix_schedule.extract_job_status(),
        settings_tab="bix_history",
    )


@router.get("/settings/bix-history/last-import.csv")
def bix_history_last_import_csv(request: Request):
    with connection() as conn:
        rows = bix_history.last_import_new_customers(conn)
    lines = [
        "code,platform_name,customer_id,bix_name,phone,new_rows,new_payments,new_bills,new_paid,first,last"
    ]
    for row in rows:
        lines.append(
            ",".join(
                [
                    _csv_cell(row.get("code")),
                    _csv_cell(row.get("platform_name")),
                    str(row.get("platform_customer_id") or ""),
                    _csv_cell(row.get("bix_name")),
                    _csv_cell(row.get("phone")),
                    str(row.get("new_rows") or 0),
                    str(row.get("new_payments") or 0),
                    str(row.get("new_bills") or 0),
                    str(int(row.get("paid_paise") or 0) // 100),
                    _csv_cell((row.get("first_at") or "")[:10]),
                    _csv_cell((row.get("last_at") or "")[:10]),
                ]
            )
        )
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=bix-last-import.csv"},
    )


def _import_history(path: Path, actor: str) -> RedirectResponse:
    try:
        with transaction() as conn:
            summary = bix_history.import_archive(conn, path, actor=actor)
    except FileNotFoundError as exc:
        return _redirect("/settings/bix-history", flash=str(exc), level="err")
    except ValueError as exc:
        return _redirect("/settings/bix-history", flash=str(exc), level="err")
    except Exception as exc:
        return _redirect("/settings/bix-history", flash=f"Could not import: {exc}", level="err")
    return _redirect(
        "/settings/bix-history",
        flash=(
            f"Imported {summary['txns_new']} new row(s) of {summary['txns_seen']} in the file. "
            f"{summary['matched']} customer(s) matched by phone, "
            f"{summary['unmatched']} not on this platform."
        ),
    )


@router.post("/settings/bix-history/apply-missing")
def bix_history_apply_missing(request: Request):
    actor = (request.state.agent or {}).get("name") or ""
    with transaction() as conn:
        summary = bix_history.apply_missing_ledger(conn, actor=actor)
    return _redirect(
        "/settings/bix-history",
        flash=(
            f"Added {summary['posted_payments']} Bix collection(s) "
            f"for {summary['customers']} customer(s) where due did not already match. "
            f"Billing was not changed. Matching dues were skipped."
        ),
    )


@router.post("/settings/bix-history/import")
def bix_history_import(request: Request):
    actor = (request.state.agent or {}).get("name") or ""
    return _import_history(bix_history.default_archive_path(), actor)


@router.post("/settings/bix-history/upload")
async def bix_history_upload(request: Request, file: UploadFile = File(...)):
    filename = (file.filename or "vk_digital_history.db").strip()
    suffix = Path(filename).suffix.lower()
    if suffix not in {".db", ".sqlite", ".sqlite3"}:
        return _redirect("/settings/bix-history", flash="Upload the Bix history .db file.", level="err")
    raw = await file.read()
    if not raw:
        return _redirect("/settings/bix-history", flash="The file was empty.", level="err")
    tmp = Path(tempfile.mkdtemp(prefix="vkp_bixh_")) / f"upload{suffix}"
    tmp.write_bytes(raw)
    actor = (request.state.agent or {}).get("name") or ""
    return _import_history(tmp, actor)


@router.post("/settings/bix-history/schedule")
def bix_history_schedule_save(
    request: Request,
    enabled: str = Form(""),
    hour: str = Form("4"),
    auto_extract: str = Form(""),
):
    with transaction() as conn:
        bix_schedule.save_history_schedule(conn, {
            "bix_history_schedule_enabled": "1" if enabled else "0",
            "bix_history_schedule_hour": hour.strip() or "4",
            "bix_history_auto_extract": "1" if auto_extract else "0",
        })
    return _redirect("/settings/bix-history", flash="Bix history schedule saved.")


@router.post("/settings/bix-history/run-now")
def bix_history_run_now(
    request: Request,
    extract: str = Form(""),
):
    actor = (request.state.agent or {}).get("name") or "manual"
    do_extract = extract in {"1", "on", "true", "yes"}
    if do_extract:
        started = bix_schedule.start_history_extract(actor=actor)
        return _redirect(
            "/settings/bix-history",
            flash=started.get("message") or "Bix extract started.",
            level="ok" if started.get("ok") else "err",
        )
    summary = bix_schedule.run_history_sync(actor=actor, force_extract=False)
    parts = []
    ext = summary.get("extract") or {}
    if do_extract:
        if ext.get("ok"):
            parts.append(
                f"Extracted {ext.get('customers', 0)} customer(s), "
                f"{ext.get('new_rows', 0)} new row(s)"
            )
        else:
            return _redirect(
                "/settings/bix-history",
                flash=f"Extract failed: {ext.get('error', 'unknown error')}",
                level="err",
            )
    imp = summary.get("import") or {}
    if imp.get("skipped"):
        parts.append("Platform copy already up to date")
    elif imp:
        parts.append(
            f"Imported {imp.get('txns_new', 0)} new row(s), "
            f"{imp.get('matched', 0)} matched by phone"
        )
    return _redirect(
        "/settings/bix-history",
        flash=" · ".join(parts) if parts else "Nothing to do.",
    )
