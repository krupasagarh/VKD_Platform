"""Public 1–5 star rating a customer gives after a complaint is fixed (link in the WhatsApp)."""
from __future__ import annotations

import json
import re

from fastapi import APIRouter, Form, Request

from .. import auth, brand, public_pay
from ..config import settings
from ..db import connection, log_activity, transaction
from ..money import now_iso
from .pages import _render

router = APIRouter()

RATING_WORDS = {1: "Very bad", 2: "Bad", 3: "Okay", 4: "Good", 5: "Excellent"}
_DIGITS = re.compile(r"\D+")


def _complaint(conn, token: str):
    if not token or len(token) > 32:
        return None
    return conn.execute(
        "SELECT cp.id, cp.title, cp.resolved_by, cp.rating, cp.customer_id, "
        "c.name AS customer_name, c.phone, c.alt_phone "
        "FROM complaints cp JOIN customers c ON c.id = cp.customer_id WHERE cp.rating_token = ?",
        (token,),
    ).fetchone()


def _registered_mobiles(row) -> set[str]:
    found: set[str] = set()
    for raw in (row["phone"] or "", row["alt_phone"] or ""):
        last10 = public_pay.normalize_phone(raw)
        if last10:
            found.add(last10)
    return found


def _mobile_matches(row, typed: str) -> bool:
    """Customer must type last 4 or the full 10-digit number on the complaint."""
    digits = _DIGITS.sub("", typed or "")
    if digits.startswith("91") and len(digits) >= 12:
        digits = digits[-10:]
    mobiles = _registered_mobiles(row)
    if not mobiles:
        return False
    if not digits:
        return False
    if len(digits) == 4:
        return digits in {m[-4:] for m in mobiles}
    if len(digits) == 10:
        return digits in mobiles
    return False


def _staff_on_page(request: Request) -> dict | None:
    """Rating URLs are public, but a logged-in agent cookie still counts as staff."""
    agent_id = auth.read_token(request.cookies.get(auth.COOKIE_NAME))
    if not agent_id:
        return None
    cached = auth.cached_agent(agent_id)
    if cached:
        return cached
    with connection() as conn:
        return auth.load_agent(conn, agent_id)


def _page(request: Request, **context) -> object:
    context.setdefault("operator", settings.operator)
    context.setdefault("flash", "")
    context.setdefault("words", RATING_WORDS)
    context.setdefault("staff_blocked", False)
    if "google_review_url" not in context:
        with connection() as conn:
            context["google_review_url"] = brand.google_review_url(conn)
    return _render(request, "pay/rate.html", **context)


@router.get("/rate/{token}")
def rate_page(request: Request, token: str):
    staff = _staff_on_page(request)
    with connection() as conn:
        row = _complaint(conn, token)
    return _page(
        request,
        c=row,
        token=token,
        done=bool(row and row["rating"]),
        staff_blocked=bool(staff and row and not row["rating"]),
        staff_name=(staff or {}).get("name") or "",
    )


@router.post("/rate/{token}")
def rate_submit(
    request: Request,
    token: str,
    rating: str = Form(""),
    comment: str = Form(""),
    mobile_pin: str = Form(""),
):
    staff = _staff_on_page(request)
    stars = int(rating) if rating.strip().isdigit() else 0
    with transaction() as conn:
        row = _complaint(conn, token)
        if row is None:
            return _page(request, c=None, token=token, done=False)
        if row["rating"]:
            return _page(request, c=row, token=token, done=True)
        if staff:
            return _page(
                request,
                c=row,
                token=token,
                done=False,
                staff_blocked=True,
                staff_name=staff.get("name") or "",
                flash="Staff cannot rate. Send the WhatsApp to the customer — they tap the link.",
                flash_level="err",
            )
        if not _mobile_matches(row, mobile_pin):
            return _page(
                request,
                c=row,
                token=token,
                done=False,
                flash="Enter the last 4 digits of your registered mobile to rate.",
                flash_level="err",
            )
        if stars not in RATING_WORDS:
            return _page(request, c=row, token=token, done=False, flash="Tap a star to rate.",
                         flash_level="err")
        conn.execute(
            "UPDATE complaints SET rating = ?, rating_comment = ?, rated_at = ? WHERE id = ?",
            (stars, comment.strip()[:500], now_iso(), row["id"]),
        )
        log_activity(
            conn, "complaint_rated",
            f"Complaint #{row['id']} rated {stars}/5 by the customer"
            + (f": {comment.strip()[:120]}" if comment.strip() else ""),
            customer_id=int(row["customer_id"]),
            actor="customer",
            agent_id=None,
            meta_json=json.dumps(
                {
                    "ip": auth.request_ip(request),
                    "ua": (request.headers.get("user-agent") or "")[:180],
                },
                ensure_ascii=False,
            ),
        )
        row = _complaint(conn, token)
    return _page(request, c=row, token=token, done=True, just_rated=True)
