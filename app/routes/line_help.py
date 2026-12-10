"""Public line-down helper (/help) and staff start from a customer."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import auth, line_help, public_pay, repo
from ..config import settings
from ..db import connection, transaction
from .pages import _forbidden, _redirect, _render

router = APIRouter()


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    if request.client:
        return request.client.host or ""
    return ""


def _help_render(request: Request, template: str, **context) -> HTMLResponse:
    context.setdefault("operator", settings.operator)
    context.setdefault("flash", request.query_params.get("flash", ""))
    context.setdefault("flash_level", request.query_params.get("level", "ok"))
    return _render(request, template, **context)


def _notify_if_needed(view: dict | None) -> None:
    if view and view.get("notify_complaint_id"):
        line_help.notify_new_ticket(int(view["notify_complaint_id"]))


def _flow_redirect(token: str) -> RedirectResponse:
    return RedirectResponse(f"{line_help.PUBLIC_PREFIX}/s/{token}", status_code=303)


@router.get("/help", response_class=HTMLResponse)
@router.get("/help/line", response_class=HTMLResponse)
def help_home(request: Request):
    return _help_render(request, "help/lookup.html", phone="", error="")


@router.post("/help/line")
def help_lookup(
    request: Request,
    phone: str = Form(""),
    customer_id: str = Form(""),
):
    if not public_pay.check_lookup_rate_limit(_client_ip(request)):
        return _help_render(
            request,
            "help/lookup.html",
            phone=phone,
            error="Too many tries. Wait a few minutes and try again.",
        )
    last10 = public_pay.normalize_phone(phone)
    if not last10:
        return _help_render(
            request,
            "help/lookup.html",
            phone=phone,
            error="Enter the 10-digit registered mobile number.",
        )
    cid = int(customer_id) if customer_id.strip().isdigit() else 0
    with connection() as conn:
        matches = line_help.lookup_customers(conn, last10 or phone)
    if cid:
        matches = [m for m in matches if m["id"] == cid]
    if not matches:
        return _help_render(
            request,
            "help/lookup.html",
            phone=phone,
            error="No account found for this number. Check the registered mobile.",
        )
    railtel = [m for m in matches if m["has_railtel"]]
    if not railtel:
        return _help_render(
            request,
            "help/lookup.html",
            phone=phone,
            error="This helper is for Railtel internet. For cable TV please call us.",
        )
    if len(railtel) > 1 and not cid:
        return _help_render(
            request,
            "help/pick.html",
            phone=last10 or phone,
            choices=railtel,
        )
    chosen = railtel[0]
    with transaction() as conn:
        started = line_help.start_session(
            conn, customer_id=chosen["id"], source="customer", actor="customer"
        )
    return _flow_redirect(started["token"])


@router.get("/help/s/{token}", response_class=HTMLResponse)
def help_flow(request: Request, token: str):
    with transaction() as conn:
        view = line_help.session_view(conn, token)
    if view is None:
        return _redirect("/help/line", flash="That help link expired. Enter your number again.", level="err")
    _notify_if_needed(view)
    return _help_render(request, "help/flow.html", s=view)


@router.get("/help/s/{token}/status")
def help_status(token: str):
    with transaction() as conn:
        view = line_help.session_view(conn, token)
    if view is None:
        return JSONResponse({"ok": False, "step": ""}, status_code=404)
    _notify_if_needed(view)
    return JSONResponse(
        {
            "ok": True,
            "step": view["step"],
            "link_state": view["link_state"],
            "complaint_id": view["complaint_id"],
        }
    )


@router.post("/help/s/{token}/light")
def help_light(token: str, red: str = Form("")):
    yes = (red or "").strip().lower() in {"1", "yes", "y", "red"}
    with transaction() as conn:
        view = line_help.answer_light(conn, token, yes, actor="customer")
    if view is None:
        return _redirect("/help/line", flash="That help link expired.", level="err")
    _notify_if_needed(view)
    return _flow_redirect(token)


@router.post("/help/s/{token}/rebooted")
def help_rebooted(token: str):
    with transaction() as conn:
        view = line_help.mark_rebooted(conn, token, actor="customer")
    if view is None:
        return _redirect("/help/line", flash="That help link expired.", level="err")
    return _flow_redirect(token)


@router.post("/help/s/{token}/speed-reboot")
def help_speed_reboot(token: str):
    with transaction() as conn:
        view = line_help.start_speed_reboot(conn, token)
    if view is None:
        return _redirect("/help/line", flash="That help link expired.", level="err")
    return _flow_redirect(token)


@router.post("/help/s/{token}/speed")
def help_speed(token: str, mbps: str = Form("")):
    parsed = line_help.parse_tested_mbps(mbps)
    if parsed is None:
        return _redirect(
            f"{line_help.PUBLIC_PREFIX}/s/{token}",
            flash="Enter the download Mbps shown on the speed test.",
            level="err",
        )
    with transaction() as conn:
        view = line_help.record_speed(conn, token, parsed)
    if view is None:
        return _redirect("/help/line", flash="That help link expired.", level="err")
    return _flow_redirect(token)


@router.post("/help/s/{token}/slow")
def help_slow(token: str):
    with transaction() as conn:
        view = line_help.raise_slow_speed(conn, token, actor="customer")
    if view is None:
        return _redirect("/help/line", flash="That help link expired.", level="err")
    _notify_if_needed(view)
    return _flow_redirect(token)


@router.post("/customers/{customer_id}/line-help")
def staff_start(
    request: Request,
    customer_id: int,
    connection_id: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_view") and not auth.can(
        request.state.agent, "complaints"
    ):
        return _forbidden("You cannot start the line-down helper.")
    conn_id = int(connection_id) if connection_id.strip().isdigit() else None
    actor = (request.state.agent or {}).get("name") or "staff"
    with transaction() as conn:
        cust = repo.get_customer(conn, customer_id)
        if cust is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        if not auth.customer_accessible(conn, request.state.agent, cust):
            return _forbidden("This customer is outside your access.")
        started = line_help.start_session(
            conn,
            customer_id=customer_id,
            connection_id=conn_id,
            source=actor[:40],
            actor=actor,
        )
    return _redirect(f"{line_help.PUBLIC_PREFIX}/s/{started['token']}")
