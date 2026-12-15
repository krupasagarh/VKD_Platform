"""Hathway STB helper: pack / postpaid bill → screen → LED → HDMI / reboot → ticket."""
from __future__ import annotations

import logging
import secrets
import sqlite3

from . import line_help, public_pay
from .config import settings
from .money import fmt_date_display, now_iso, parse_date, today

log = logging.getLogger("vk_platform.cable_help")

PUBLIC_PATH = "/help/cable_tv_check"
SCREEN_VALUES = frozenset({"channel", "nosignal", "blank"})
LED_VALUES = frozenset({"red", "green"})
SCREEN_LABELS = {
    "channel": "Channel not subscribed",
    "nosignal": "No signal",
    "blank": "Blank screen",
}
TICKET_FOR_SCREEN = {
    "channel": "cable_channel",
    "nosignal": "cable_no_signal",
    "blank": "cable_stb_off",
}


def public_url() -> str:
    base = (settings.public_base_url or "https://vkdigital.tipturbroadband.in").rstrip("/")
    return f"{base}{PUBLIC_PATH}"


def pick_hathway_connection(
    conn: sqlite3.Connection, customer_id: int, connection_id: int | None = None
) -> sqlite3.Row | None:
    if connection_id:
        row = conn.execute(
            "SELECT * FROM connections WHERE id = ? AND customer_id = ? AND provider = 'hathway'",
            (int(connection_id), int(customer_id)),
        ).fetchone()
        if row:
            return row
    rows = conn.execute(
        "SELECT * FROM connections WHERE customer_id = ? AND provider = 'hathway' ORDER BY id",
        (int(customer_id),),
    ).fetchall()
    return rows[0] if rows else None


def lookup_customers(conn: sqlite3.Connection, phone: str) -> list[dict]:
    rows = public_pay.find_customers_by_phone(conn, phone)
    out: list[dict] = []
    for row in rows:
        has_hw = conn.execute(
            "SELECT id FROM connections WHERE customer_id = ? AND provider = 'hathway' LIMIT 1",
            (int(row["id"]),),
        ).fetchone()
        out.append(
            {
                "id": int(row["id"]),
                "name": row["name"] or "",
                "label": public_pay.mask_name(row["name"]),
                "phone_hint": public_pay.mask_phone_last4(row["phone"] or row["alt_phone"]),
                "has_hathway": bool(has_hw),
            }
        )
    return out


def start_session(
    conn: sqlite3.Connection,
    *,
    customer_id: int,
    connection_id: int | None = None,
    source: str = "customer",
    actor: str = "customer",
) -> dict:
    del actor
    cn = pick_hathway_connection(conn, customer_id, connection_id)
    token = secrets.token_urlsafe(12)
    stamp = now_iso()
    if cn is None:
        conn.execute(
            "INSERT INTO line_help_sessions(token, customer_id, connection_id, step, source, "
            "kind, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (token, int(customer_id), None, "no_hathway", source[:40], "hathway", stamp, stamp),
        )
        return {"token": token, "step": "no_hathway"}
    conn.execute(
        "INSERT INTO line_help_sessions(token, customer_id, connection_id, step, source, "
        "kind, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            token,
            int(customer_id),
            int(cn["id"]),
            "plan",
            source[:40],
            "hathway",
            stamp,
            stamp,
        ),
    )
    return {"token": token, "step": "plan"}


def session_view(conn: sqlite3.Connection, token: str) -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or line_help.session_kind(sess) != "hathway":
        return None
    return _view(conn, sess)


def continue_from_plan(conn: sqlite3.Connection, token: str) -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] != "plan":
        return session_view(conn, token)
    line_help._set_step(conn, sess, "screen")
    return session_view(conn, token)


def answer_screen(conn: sqlite3.Connection, token: str, screen: str) -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] != "screen":
        return session_view(conn, token)
    value = (screen or "").strip().lower()
    if value not in SCREEN_VALUES:
        return session_view(conn, token)
    line_help._set_step(conn, sess, "led", screen=value)
    return session_view(conn, token)


def answer_led(conn: sqlite3.Connection, token: str, led: str) -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] != "led":
        return session_view(conn, token)
    value = (led or "").strip().lower()
    if value not in LED_VALUES:
        return session_view(conn, token)
    screen = _col(sess, "screen")
    if value == "red":
        line_help._set_step(conn, sess, "power", stb_led=value)
    elif screen == "channel":
        line_help._set_step(conn, sess, "pack", stb_led=value)
    else:
        line_help._set_step(conn, sess, "hdmi", stb_led=value)
    return session_view(conn, token)


def answer_powered(conn: sqlite3.Connection, token: str, working: bool) -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] != "power":
        return session_view(conn, token)
    if working:
        line_help._set_step(conn, sess, "fixed")
        return session_view(conn, token)
    line_help._set_step(conn, sess, "hdmi")
    return session_view(conn, token)


def answer_hdmi(conn: sqlite3.Connection, token: str, working: bool, *, actor: str = "customer") -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] != "hdmi":
        return session_view(conn, token)
    if working:
        line_help._set_step(conn, sess, "fixed")
        return session_view(conn, token)
    screen = _col(sess, "screen")
    led = _col(sess, "stb_led")
    if screen == "blank" and led == "green":
        line_help._set_step(conn, sess, "reboot")
        return session_view(conn, token)
    if screen == "channel":
        line_help._set_step(conn, sess, "pack")
        return session_view(conn, token)
    return _raise_ticket(conn, sess, actor=actor)


def mark_rebooted(conn: sqlite3.Connection, token: str) -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] != "reboot":
        return session_view(conn, token)
    line_help._set_step(conn, sess, "check")
    return session_view(conn, token)


def answer_working(conn: sqlite3.Connection, token: str, working: bool, *, actor: str = "customer") -> dict | None:
    sess = line_help._get(conn, token)
    if not sess or sess["step"] not in ("check", "pack"):
        return session_view(conn, token)
    if working:
        line_help._set_step(conn, sess, "fixed")
        return session_view(conn, token)
    if sess["step"] == "pack":
        return _raise_ticket(conn, sess, actor=actor, paid=True)
    return _raise_ticket(conn, sess, actor=actor)


def _col(sess: sqlite3.Row, key: str, default: str = "") -> str:
    if key in sess.keys() and sess[key] is not None:
        return str(sess[key]).strip()
    return default


def _raise_ticket(
    conn: sqlite3.Connection,
    sess: sqlite3.Row,
    *,
    actor: str,
    paid: bool = False,
) -> dict | None:
    screen = _col(sess, "screen")
    led = _col(sess, "stb_led")
    category = TICKET_FOR_SCREEN.get(screen, "cable_no_signal")
    if led == "red":
        category = "cable_stb_off"
    elif screen == "blank" and led == "green":
        category = "cable_no_signal"
    screen_label = SCREEN_LABELS.get(screen, screen or "unknown")
    paid_note = " Customer says last month's bill is already paid." if paid else ""
    details = (
        "Logged from Hathway STB helper. "
        f"TV screen: {screen_label}. STB LED: {led or 'unknown'}. "
        "Checked HDMI input on the TV."
        + (" Customer restarted the STB." if screen == "blank" and led == "green" else "")
        + (" Customer used the remote to turn the STB on." if led == "red" else "")
        + paid_note
        + " Picture still not working. Arrange callback and visit."
    )
    complaint_id, created = line_help._open_ticket(
        conn, sess, category=category, details=details, actor=actor
    )
    view = session_view(conn, sess["token"])
    if view and created:
        view["notify_complaint_id"] = complaint_id
    return view


def _view(conn: sqlite3.Connection, sess: sqlite3.Row) -> dict:
    cust = conn.execute(
        "SELECT id, name, phone FROM customers WHERE id = ?", (int(sess["customer_id"]),)
    ).fetchone()
    pack_name = ""
    expiry_date = ""
    stb_id = ""
    if sess["connection_id"]:
        cn = conn.execute(
            "SELECT cn.*, p.name AS package_name "
            "FROM connections cn LEFT JOIN packages p ON p.id = cn.package_id "
            "WHERE cn.id = ?",
            (int(sess["connection_id"]),),
        ).fetchone()
        if cn:
            pack_name = (
                (cn["hathway_pack_name"] or "")
                or (cn["upstream_plan_name"] or "")
                or (cn["package_name"] or "")
            ).strip()
            expiry_date = (cn["expiry_date"] or "").strip()
            stb_id = (cn["upstream_id"] or "").strip()
    complaint = None
    agent_name = ""
    if sess["complaint_id"]:
        complaint = conn.execute(
            "SELECT id, title, category, status, assigned_to FROM complaints WHERE id = ?",
            (int(sess["complaint_id"]),),
        ).fetchone()
        agent_name = (complaint["assigned_to"] if complaint else "") or ""
    pay_url = ""
    if settings.public_base_url:
        pay_url = f"{settings.public_base_url.rstrip('/')}/pay"
    else:
        pay_url = "/pay"
    day = parse_date(expiry_date) if expiry_date else None
    if day is None:
        bill_state = "unknown"
    elif day < today():
        bill_state = "held"
    elif day == today():
        bill_state = "due"
    else:
        bill_state = "ok"
    screen = _col(sess, "screen")
    led = _col(sess, "stb_led")
    return {
        "kind": "hathway",
        "token": sess["token"],
        "step": sess["step"],
        "screen": screen,
        "screen_label": SCREEN_LABELS.get(screen, ""),
        "stb_led": led,
        "customer_id": int(sess["customer_id"]),
        "connection_id": int(sess["connection_id"] or 0) or None,
        "name": (cust["name"] if cust else "") or "Customer",
        "phone": (cust["phone"] if cust else "") or "",
        "pack_name": pack_name,
        "expiry_date": expiry_date,
        "expiry_label": fmt_date_display(day) if day else "",
        "bill_state": bill_state,
        "stb_id": stb_id,
        "pay_url": pay_url,
        "complaint_id": int(sess["complaint_id"] or 0) or None,
        "complaint_title": (complaint["title"] if complaint else "") or "",
        "complaint_category": (complaint["category"] if complaint else "") or "",
        "agent_name": agent_name,
        "poll": False,
        "source": sess["source"] or "customer",
    }
