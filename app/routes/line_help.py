"""Public help: Railtel (/help/railtel_check) and Hathway (/help/cable_tv_check)."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import auth, cable_help, line_help, public_pay, repo
from ..config import settings
from ..db import connection, transaction
from .pages import _forbidden, _redirect, _render

router = APIRouter()

RAILTEL_PATH = "/help/railtel_check"
CABLE_PATH = "/help/cable_tv_check"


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


def _expired_redirect(kind: str = "") -> RedirectResponse:
    if kind == "hathway":
        dest = CABLE_PATH
    elif kind == "railtel":
        dest = RAILTEL_PATH
    else:
        dest = "/help"
    return _redirect(dest, flash="That help link expired. Enter your number again.", level="err")


def _load_view(token: str) -> tuple[dict | None, str]:
    with transaction() as conn:
        sess = line_help._get(conn, token)
        kind = line_help.session_kind(sess)
        if sess is None:
            return None, ""
        if kind == "hathway":
            return cable_help.session_view(conn, token), kind
        return line_help.session_view(conn, token), kind


@router.get("/help", response_class=HTMLResponse)
def help_home(request: Request):
    return _help_render(request, "help/chooser.html", help_brand="chooser")


@router.get("/help/line")
def help_line_legacy(request: Request):
    qs = str(request.query_params)
    dest = RAILTEL_PATH + (f"?{qs}" if qs else "")
    return RedirectResponse(dest, status_code=303)


@router.get(RAILTEL_PATH, response_class=HTMLResponse)
def railtel_home(request: Request):
    return _help_render(request, "help/lookup.html", phone="", error="", help_brand="railtel")


@router.post(RAILTEL_PATH)
@router.post("/help/line")
def railtel_lookup(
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
            help_brand="railtel",
        )
    last10 = public_pay.normalize_phone(phone)
    if not last10:
        return _help_render(
            request,
            "help/lookup.html",
            phone=phone,
            error="Enter the 10-digit registered mobile number.",
            help_brand="railtel",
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
            help_brand="railtel",
        )
    railtel = [m for m in matches if m["has_railtel"]]
    if not railtel:
        return _help_render(
            request,
            "help/lookup.html",
            phone=phone,
            error="This helper is for Railtel internet.",
            other_href=CABLE_PATH,
            other_label="STB / cable TV not working?",
            help_brand="railtel",
        )
    if len(railtel) > 1 and not cid:
        return _help_render(
            request,
            "help/pick.html",
            phone=last10 or phone,
            choices=railtel,
            help_brand="railtel",
        )
    chosen = railtel[0]
    with transaction() as conn:
        started = line_help.start_session(
            conn, customer_id=chosen["id"], source="customer", actor="customer"
        )
    return _flow_redirect(started["token"])


@router.get(CABLE_PATH, response_class=HTMLResponse)
def cable_home(request: Request):
    return _help_render(request, "help/cable_lookup.html", phone="", error="", help_brand="hathway")


@router.post(CABLE_PATH)
def cable_lookup(
    request: Request,
    phone: str = Form(""),
    customer_id: str = Form(""),
):
    if not public_pay.check_lookup_rate_limit(_client_ip(request)):
        return _help_render(
            request,
            "help/cable_lookup.html",
            phone=phone,
            error="Too many tries. Wait a few minutes and try again.",
            help_brand="hathway",
        )
    last10 = public_pay.normalize_phone(phone)
    if not last10:
        return _help_render(
            request,
            "help/cable_lookup.html",
            phone=phone,
            error="Enter the 10-digit registered mobile number.",
            help_brand="hathway",
        )
    cid = int(customer_id) if customer_id.strip().isdigit() else 0
    with connection() as conn:
        matches = cable_help.lookup_customers(conn, last10 or phone)
    if cid:
        matches = [m for m in matches if m["id"] == cid]
    if not matches:
        return _help_render(
            request,
            "help/cable_lookup.html",
            phone=phone,
            error="No account found for this number. Check the registered mobile.",
            help_brand="hathway",
        )
    hathway = [m for m in matches if m["has_hathway"]]
    if not hathway:
        return _help_render(
            request,
            "help/cable_lookup.html",
            phone=phone,
            error="This helper is for Hathway cable TV.",
            other_href=RAILTEL_PATH,
            other_label="Internet not working?",
            help_brand="hathway",
        )
    if len(hathway) > 1 and not cid:
        return _help_render(
            request,
            "help/cable_pick.html",
            phone=last10 or phone,
            choices=hathway,
            help_brand="hathway",
        )
    chosen = hathway[0]
    with transaction() as conn:
        started = cable_help.start_session(
            conn, customer_id=chosen["id"], source="customer", actor="customer"
        )
    return _flow_redirect(started["token"])


@router.get("/help/s/{token}", response_class=HTMLResponse)
def help_flow(request: Request, token: str):
    view, kind = _load_view(token)
    if view is None:
        return _expired_redirect(kind)
    _notify_if_needed(view)
    template = "help/cable_flow.html" if kind == "hathway" else "help/flow.html"
    brand = "hathway" if kind == "hathway" else "railtel"
    return _help_render(request, template, s=view, help_brand=brand)


@router.get("/help/s/{token}/status")
def help_status(token: str):
    view, _kind = _load_view(token)
    if view is None:
        return JSONResponse({"ok": False, "step": ""}, status_code=404)
    _notify_if_needed(view)
    return JSONResponse(
        {
            "ok": True,
            "step": view["step"],
            "link_state": view.get("link_state") or "",
            "complaint_id": view["complaint_id"],
        }
    )


@router.post("/help/s/{token}/light")
def help_light(token: str, red: str = Form("")):
    yes = (red or "").strip().lower() in {"1", "yes", "y", "red"}
    with transaction() as conn:
        view = line_help.answer_light(conn, token, yes, actor="customer")
    if view is None:
        return _expired_redirect("railtel")
    _notify_if_needed(view)
    return _flow_redirect(token)


@router.post("/help/s/{token}/rebooted")
def help_rebooted(token: str):
    with transaction() as conn:
        sess = line_help._get(conn, token)
        kind = line_help.session_kind(sess)
        if kind == "hathway":
            view = cable_help.mark_rebooted(conn, token)
        else:
            view = line_help.mark_rebooted(conn, token, actor="customer")
    if view is None:
        return _expired_redirect(kind)
    return _flow_redirect(token)


@router.post("/help/s/{token}/speed-reboot")
def help_speed_reboot(token: str):
    with transaction() as conn:
        view = line_help.start_speed_reboot(conn, token)
    if view is None:
        return _expired_redirect("railtel")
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
        return _expired_redirect("railtel")
    return _flow_redirect(token)


@router.post("/help/s/{token}/slow")
def help_slow(token: str):
    with transaction() as conn:
        view = line_help.raise_slow_speed(conn, token, actor="customer")
    if view is None:
        return _expired_redirect("railtel")
    _notify_if_needed(view)
    return _flow_redirect(token)


@router.post("/help/s/{token}/continue")
def cable_continue(token: str):
    with transaction() as conn:
        view = cable_help.continue_from_plan(conn, token)
    if view is None:
        return _expired_redirect("hathway")
    return _flow_redirect(token)


@router.post("/help/s/{token}/screen")
def cable_screen(token: str, screen: str = Form("")):
    with transaction() as conn:
        view = cable_help.answer_screen(conn, token, screen)
    if view is None:
        return _expired_redirect("hathway")
    return _flow_redirect(token)


@router.post("/help/s/{token}/led")
def cable_led(token: str, led: str = Form("")):
    with transaction() as conn:
        view = cable_help.answer_led(conn, token, led)
    if view is None:
        return _expired_redirect("hathway")
    return _flow_redirect(token)


@router.post("/help/s/{token}/powered")
def cable_powered(token: str, working: str = Form("")):
    yes = (working or "").strip().lower() in {"1", "yes", "y"}
    with transaction() as conn:
        view = cable_help.answer_powered(conn, token, yes)
    if view is None:
        return _expired_redirect("hathway")
    return _flow_redirect(token)


@router.post("/help/s/{token}/hdmi")
def cable_hdmi(token: str, working: str = Form("")):
    yes = (working or "").strip().lower() in {"1", "yes", "y"}
    with transaction() as conn:
        view = cable_help.answer_hdmi(conn, token, yes, actor="customer")
    if view is None:
        return _expired_redirect("hathway")
    _notify_if_needed(view)
    return _flow_redirect(token)


@router.post("/help/s/{token}/working")
def cable_working(token: str, working: str = Form("")):
    yes = (working or "").strip().lower() in {"1", "yes", "y"}
    with transaction() as conn:
        view = cable_help.answer_working(conn, token, yes, actor="customer")
    if view is None:
        return _expired_redirect("hathway")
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


@router.post("/customers/{customer_id}/cable-help")
def staff_cable_start(
    request: Request,
    customer_id: int,
    connection_id: str = Form(""),
):
    if not auth.can(request.state.agent, "customers_view") and not auth.can(
        request.state.agent, "complaints"
    ):
        return _forbidden("You cannot start the cable TV helper.")
    conn_id = int(connection_id) if connection_id.strip().isdigit() else None
    actor = (request.state.agent or {}).get("name") or "staff"
    with transaction() as conn:
        cust = repo.get_customer(conn, customer_id)
        if cust is None:
            return _redirect("/customers", flash="Customer not found.", level="err")
        if not auth.customer_accessible(conn, request.state.agent, cust):
            return _forbidden("This customer is outside your access.")
        started = cable_help.start_session(
            conn,
            customer_id=customer_id,
            connection_id=conn_id,
            source=actor[:40],
            actor=actor,
        )
    return _redirect(f"{line_help.PUBLIC_PREFIX}/s/{started['token']}")
