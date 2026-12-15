"""Railtel dealer account ids (multi-login) for filters and UI tags."""
from __future__ import annotations

import sqlite3

RAILTEL_DEALERS: tuple[tuple[str, str], ...] = (
    ("default", "VK Digital"),
    ("speedfirst", "Speedfirst"),
)

RAILTEL_DEALER_LABELS: dict[str, str] = dict(RAILTEL_DEALERS)

RAILTEL_DEALER_SHORT: dict[str, str] = {
    "default": "VK",
    "speedfirst": "SFB",
}

# Temporary dealer login for wallet / sync / online (not per-customer jobs).
RAILTEL_PORTAL_OVERRIDE_KEY = "railtel_portal_override"
RAILTEL_PORTAL_OVERRIDE_ALLOWED = frozenset({"speedfirst"})


def normalize_railtel_account_id(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    if not value:
        return ""
    if value in ("default", "vk_digital", "vk digital"):
        return "default"
    # Older imports used kalpataru; those customers belong under Speedfirst.
    if value == "kalpataru":
        return "speedfirst"
    return value


def get_railtel_portal_override(conn: sqlite3.Connection) -> str:
    """Active temporary Railtel dealer login, or '' for VK Digital default."""
    from .db import get_setting

    raw = normalize_railtel_account_id(get_setting(conn, RAILTEL_PORTAL_OVERRIDE_KEY, ""))
    if raw in ("", "default"):
        return ""
    if raw in RAILTEL_PORTAL_OVERRIDE_ALLOWED:
        return raw
    return ""


def set_railtel_portal_override(conn: sqlite3.Connection, account_id: str | None) -> str:
    """Set or clear the temporary dealer login. Returns the stored value ('' = default)."""
    from .db import set_setting

    raw = normalize_railtel_account_id(account_id)
    if raw in ("", "default") or raw not in RAILTEL_PORTAL_OVERRIDE_ALLOWED:
        set_setting(conn, RAILTEL_PORTAL_OVERRIDE_KEY, "")
        return ""
    set_setting(conn, RAILTEL_PORTAL_OVERRIDE_KEY, raw)
    return raw


def railtel_account_filter_sql(
    portal_account_col: str = "cn.portal_account_id",
) -> tuple[str, list]:
    """Return (SQL fragment, params) for filtering connections by dealer account."""
    return f"COALESCE({portal_account_col}, '') IN ('', 'default')", []


def railtel_account_filter_sql_for(account_id: str, *, portal_account_col: str = "cn.portal_account_id") -> tuple[str, list]:
    acc = normalize_railtel_account_id(account_id)
    if acc == "default":
        return railtel_account_filter_sql(portal_account_col)
    if acc == "speedfirst":
        # Include legacy kalpataru tags if any remain.
        return f"lower({portal_account_col}) IN ('speedfirst', 'kalpataru')", []
    return f"lower({portal_account_col}) = ?", [acc]
