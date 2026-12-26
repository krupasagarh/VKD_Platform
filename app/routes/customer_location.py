"""Public customer page to save a house pin from the phone."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth, customer_location, public_pay
from ..config import settings
from ..db import connection, transaction
from .pages import _render, parse_geo

router = APIRouter()


def _client_ip(request: Request) -> str:
    return auth.request_ip(request)


def _staff_actor(request: Request) -> str:
    agent_id = auth.read_token(request.cookies.get(auth.COOKIE_NAME))
    if not agent_id:
        return "customer"
    cached = auth.cached_agent(agent_id)
    agent = cached
    if agent is None:
        with connection() as conn:
            agent = auth.load_agent(conn, agent_id)
    name = ((agent or {}).get("name") or "").strip()
    return name or "customer"


def _brand_context(providers=None) -> dict:
    return {
        "brand_name": customer_location.brand_name(),
        "partner_line": customer_location.partner_line(providers, in_tiptur=True),
        "service_phrase": customer_location.service_phrase(providers),
    }


def _page(request: Request, template: str, **context) -> HTMLResponse:
    context.setdefault("operator", settings.operator)
    context.setdefault("flash", request.query_params.get("flash", ""))
    context.setdefault("flash_level", request.query_params.get("level", "ok"))
    context.setdefault("saved", request.query_params.get("saved", "") == "1")
    providers = context.pop("providers", None)
    for key, value in _brand_context(providers).items():
        context.setdefault(key, value)
    return _render(request, template, **context)


def _form_page(
    request: Request,
    *,
    phone: str = "",
    error: str = "",
    token: str = "",
    customer=None,
    providers=None,
    lat: str = "",
    lng: str = "",
    accuracy: str = "",
) -> HTMLResponse:
    return _page(
        request,
        "pay/location.html",
        mode="thanks" if request.query_params.get("saved") == "1" and customer is not None else "form",
        phone=phone,
        error=error,
        customer=customer,
        token=token,
        providers=providers,
        lat=lat,
        lng=lng,
        accuracy=accuracy,
    )


def _read_coords(lat: str, lng: str, paste: str) -> tuple[float, float] | None:
    parsed = customer_location.parse_coords(lat, lng)
    if parsed is None:
        parsed = parse_geo(paste)
    return parsed


@router.get("/loc", response_class=HTMLResponse)
def location_form(request: Request):
    return _form_page(request)


@router.post("/loc")
def location_submit(
    request: Request,
    phone: str = Form(""),
    customer_id: str = Form(""),
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    paste: str = Form(""),
):
    if not public_pay.check_lookup_rate_limit(_client_ip(request)):
        return _form_page(
            request,
            phone=phone,
            error="Too many tries. Wait a few minutes and try again.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    last10 = public_pay.normalize_phone(phone)
    if not last10:
        return _form_page(
            request,
            phone=phone,
            error="Enter the phone number used for the connection/service.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    parsed = _read_coords(lat, lng, paste)
    if parsed is None:
        return _form_page(
            request,
            phone=phone,
            error="Tap Capture my location, then submit.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    cid = int(customer_id) if customer_id.strip().isdigit() else 0
    with connection() as conn:
        matches = public_pay.find_customers_by_phone(conn, last10)
    if cid:
        matches = [m for m in matches if int(m["id"]) == cid]
    if not matches:
        return _form_page(
            request,
            phone=phone,
            error="No account found for this number. Check the phone used for the connection/service.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    if len(matches) > 1 and not cid:
        choices = [
            {
                "id": int(row["id"]),
                "label": public_pay.mask_name(row["name"]),
                "phone_hint": public_pay.mask_phone_last4(row["phone"] or row["alt_phone"]),
            }
            for row in matches
        ]
        return _page(
            request,
            "pay/location_pick.html",
            phone=last10,
            choices=choices,
            lat=f"{parsed[0]:.6f}",
            lng=f"{parsed[1]:.6f}",
            accuracy=accuracy,
        )
    chosen_id = int(matches[0]["id"])
    actor = _staff_actor(request)
    with transaction() as conn:
        token = customer_location.ensure_location_token(conn, chosen_id)
        customer_location.save_house_location(
            conn,
            chosen_id,
            parsed[0],
            parsed[1],
            customer_location.parse_accuracy(accuracy),
            actor=actor,
        )
    if not token:
        return _form_page(request, phone=phone, error="Could not open this account. Please call the office.")
    return RedirectResponse(f"/loc/{token}?saved=1", status_code=303)


@router.get("/loc/{token}", response_class=HTMLResponse)
def location_capture(request: Request, token: str):
    with connection() as conn:
        row = customer_location.customer_by_token(conn, token)
        providers = customer_location.customer_providers(conn, int(row["id"])) if row else set()
    if row is None:
        return _page(
            request,
            "pay/location.html",
            mode="missing",
            customer=None,
            token=token,
            error="",
            phone="",
        )
    phone = public_pay.normalize_phone(row["phone"] or row["alt_phone"] or "")
    return _form_page(
        request,
        phone=phone,
        token=token,
        customer=row,
        providers=providers,
    )


@router.post("/loc/{token}")
def location_save(
    request: Request,
    token: str,
    phone: str = Form(""),
    lat: str = Form(""),
    lng: str = Form(""),
    accuracy: str = Form(""),
    paste: str = Form(""),
):
    with connection() as conn:
        row = customer_location.customer_by_token(conn, token)
        providers = customer_location.customer_providers(conn, int(row["id"])) if row else set()
    if row is None:
        return _page(
            request,
            "pay/location.html",
            mode="missing",
            customer=None,
            token=token,
            error="",
            phone="",
        )
    if not public_pay.check_lookup_rate_limit(_client_ip(request)):
        return _form_page(
            request,
            phone=phone,
            token=token,
            customer=row,
            providers=providers,
            error="Too many tries. Wait a few minutes and try again.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    if not customer_location.phone_matches_customer(row, phone):
        return _form_page(
            request,
            phone=phone,
            token=token,
            customer=row,
            providers=providers,
            error="Enter the phone number used for this connection/service.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    parsed = _read_coords(lat, lng, paste)
    if parsed is None:
        return _form_page(
            request,
            phone=phone,
            token=token,
            customer=row,
            providers=providers,
            error="Tap Capture my location, then submit.",
            lat=lat,
            lng=lng,
            accuracy=accuracy,
        )
    actor = _staff_actor(request)
    with transaction() as conn:
        customer_location.save_house_location(
            conn,
            int(row["id"]),
            parsed[0],
            parsed[1],
            customer_location.parse_accuracy(accuracy),
            actor=actor,
        )
    return RedirectResponse(f"/loc/{token}?saved=1", status_code=303)
