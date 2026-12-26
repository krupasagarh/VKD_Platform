"""VK Digital office screens for creating another operator platform."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from .. import auth
from ..operator_instances import (
    create_operator,
    list_operators,
    save_operator_features,
    start_operator,
    stop_operator,
    verify_operator_ready,
)
from ..operator_profile import can_create_operators
from ..platform_features import FEATURES, FEATURE_KEYS, feature_groups
from ..provider_modules import MODULES

router = APIRouter()


def _forbidden():
    from .pages import _forbidden as pages_forbidden

    return pages_forbidden("Only the VK Digital admin can create another operator platform.")


def _render(request: Request, **context) -> HTMLResponse:
    from .pages import _render as pages_render

    context.setdefault("modules", MODULES)
    context.setdefault("features", FEATURES)
    context.setdefault("feature_groups", feature_groups())
    context.setdefault("feature_keys", FEATURE_KEYS)
    return pages_render(request, "settings_operators.html", settings_tab="operators", **context)


def _guard(request: Request):
    if not can_create_operators() or not auth.is_admin(request.state.agent):
        return _forbidden()
    return None


@router.get("/settings/operators", response_class=HTMLResponse)
def operators_page(request: Request):
    blocked = _guard(request)
    if blocked:
        return blocked
    return _render(request, operators=list_operators(), error="")


@router.post("/settings/operators")
async def operators_create(request: Request):
    blocked = _guard(request)
    if blocked:
        return blocked
    form = await request.form()
    network_name = str(form.get("network_name") or "")
    owner_name = str(form.get("owner_name") or "")
    phone = str(form.get("phone") or "")
    place = str(form.get("place") or "")
    providers = [str(value) for value in form.getlist("provider")]
    features = [str(value) for value in form.getlist("feature")]
    logo = form.get("logo")
    logo_bytes = None
    filename = getattr(logo, "filename", "") or ""
    if filename:
        logo_bytes = await logo.read()
        if len(logo_bytes) > 2_000_000:
            return _render(
                request,
                operators=list_operators(),
                error="Logo file is larger than 2 MB.",
            )
    profile = {}
    try:
        profile = create_operator(
            network_name=network_name,
            owner_name=owner_name,
            phone=phone,
            providers=providers,
            logo_bytes=logo_bytes,
            place=place,
            features=features,
        )
        start_operator(profile["slug"])
        verify_operator_ready(profile["slug"])
    except Exception as exc:
        slug = ""
        try:
            slug = str(profile.get("slug") or "")
        except Exception:
            slug = ""
        if slug:
            stop_operator(slug)
        return _render(
            request,
            operators=list_operators(),
            error=str(exc),
        )
    from .pages import _redirect

    return _redirect(
        "/settings/operators",
        flash=f"{profile['network_name']} is ready at {profile['url']}",
    )


@router.post("/settings/operators/{slug}/features")
async def operators_features(request: Request, slug: str):
    blocked = _guard(request)
    if blocked:
        return blocked
    from .pages import _redirect

    form = await request.form()
    chosen = [str(value) for value in form.getlist("feature")]
    try:
        saved = save_operator_features(slug, chosen)
    except Exception as exc:
        return _redirect("/settings/operators", flash=str(exc), level="err")
    labels = ", ".join(saved) or "none"
    return _redirect("/settings/operators", flash=f"Features saved for {slug}: {labels}.")


@router.post("/settings/operators/{slug}/start")
def operators_start(request: Request, slug: str):
    blocked = _guard(request)
    if blocked:
        return blocked
    from .pages import _redirect

    try:
        profile = start_operator(slug)
    except Exception as exc:
        return _redirect("/settings/operators", flash=str(exc), level="err")
    return _redirect("/settings/operators", flash=f"Started {profile.get('network_name') or slug}.")


@router.post("/settings/operators/{slug}/stop")
def operators_stop(request: Request, slug: str):
    blocked = _guard(request)
    if blocked:
        return blocked
    from .pages import _redirect

    stop_operator(slug)
    return _redirect("/settings/operators", flash="Operator platform stopped.")
