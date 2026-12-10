"""Public 1–5 star rating a customer gives after a complaint is fixed (link in the WhatsApp)."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request

from ..config import settings
from ..db import connection, log_activity, transaction
from ..money import now_iso
from .pages import _render

router = APIRouter()

RATING_WORDS = {1: "Very bad", 2: "Bad", 3: "Okay", 4: "Good", 5: "Excellent"}


def _complaint(conn, token: str):
    if not token or len(token) > 32:
        return None
    return conn.execute(
        "SELECT cp.id, cp.title, cp.resolved_by, cp.rating, cp.customer_id, c.name AS customer_name "
        "FROM complaints cp JOIN customers c ON c.id = cp.customer_id WHERE cp.rating_token = ?",
        (token,),
    ).fetchone()


def _page(request: Request, **context):
    context.setdefault("operator", settings.operator)
    context.setdefault("flash", "")
    context.setdefault("words", RATING_WORDS)
    return _render(request, "pay/rate.html", **context)


@router.get("/rate/{token}")
def rate_page(request: Request, token: str):
    with connection() as conn:
        row = _complaint(conn, token)
    return _page(request, c=row, token=token, done=bool(row and row["rating"]))


@router.post("/rate/{token}")
def rate_submit(request: Request, token: str, rating: str = Form(""), comment: str = Form("")):
    stars = int(rating) if rating.strip().isdigit() else 0
    with transaction() as conn:
        row = _complaint(conn, token)
        if row is None:
            return _page(request, c=None, token=token, done=False)
        if row["rating"]:
            return _page(request, c=row, token=token, done=True)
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
        )
        row = _complaint(conn, token)
    return _page(request, c=row, token=token, done=True, just_rated=True)
