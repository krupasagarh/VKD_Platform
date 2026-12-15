"""Line-down helper: live status → red light? → reboot → ticket if still down."""
from __future__ import annotations

import logging
import re
import secrets
import sqlite3
from datetime import datetime, timedelta

from . import line_check, offline_analyzer, public_pay, repo
from .config import settings
from .db import get_setting, log_activity, set_setting
from .money import (
    fmt_date_display,
    fmt_datetime_human,
    fmt_relative,
    now_iso,
    parse_date,
    parse_datetime,
    today,
)
from .upstream.jobs import enqueue_job

log = logging.getLogger("vk_platform.line_help")

STALE_MINUTES = 15
WAIT_JOB_SECONDS = 180
REUSE_HOURS = 48
RR_KEY = "line_help_rr_agent_id"
PUBLIC_PREFIX = "/help"

TERMINAL_STEPS = frozenset({"online", "up", "ticket", "no_railtel"})
SPEED_OK_RATIO = 0.8
_PLAN_SPEED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[Mm](?:bps|pbs)", re.I)


def plan_speed_mbps(*names: str | None) -> int | None:
    """Allocated Mbps from a Railtel plan name (first Mbps figure)."""
    for raw in names:
        text = (raw or "").strip()
        if not text:
            continue
        if text.replace(".", "", 1).isdigit():
            n = int(float(text))
            if n > 0:
                return n
            continue
        match = _PLAN_SPEED_RE.search(text)
        if match:
            n = int(float(match.group(1)))
            if n > 0:
                return n
    return None


def parse_tested_mbps(raw: str) -> float | None:
    text = (raw or "").strip().lower().replace(",", "")
    text = re.sub(r"\s*m(?:bps|b|bits)?\s*$", "", text)
    try:
        n = float(text)
    except ValueError:
        return None
    if n <= 0 or n > 10000:
        return None
    return n


def fmt_mbps(n: float | int | None) -> str:
    if n is None:
        return ""
    value = float(n)
    if abs(value - round(value)) < 0.05:
        return str(int(round(value)))
    return f"{value:.1f}"


def public_url() -> str:
    base = (settings.public_base_url or "https://vkdigital.tipturbroadband.in").rstrip("/")
    return f"{base}{PUBLIC_PREFIX}/railtel_check"


def session_kind(sess: sqlite3.Row | None) -> str:
    if sess is None:
        return ""
    if "kind" in sess.keys() and (sess["kind"] or "").strip():
        return str(sess["kind"]).strip()
    return "railtel"


def session_url(token: str) -> str:
    base = (settings.public_base_url or "https://vkdigital.tipturbroadband.in").rstrip("/")
    return f"{base}{PUBLIC_PREFIX}/s/{token}"


def _get(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM line_help_sessions WHERE token = ?", (token,)
    ).fetchone()


def pick_railtel_connection(
    conn: sqlite3.Connection, customer_id: int, connection_id: int | None = None
) -> sqlite3.Row | None:
    if connection_id:
        row = conn.execute(
            "SELECT * FROM connections WHERE id = ? AND customer_id = ? AND provider = 'railtel'",
            (int(connection_id), int(customer_id)),
        ).fetchone()
        if row:
            return row
    rows = conn.execute(
        "SELECT * FROM connections WHERE customer_id = ? AND provider = 'railtel' "
        "ORDER BY id",
        (int(customer_id),),
    ).fetchall()
    if not rows:
        return None
    offline = [r for r in rows if (r["link_state"] or "") == "offline"]
    return offline[0] if offline else rows[0]


def live_status(conn: sqlite3.Connection, connection: sqlite3.Row) -> dict:
    """Best current Railtel online/offline reading (portal check + bulk snapshot)."""
    from .money import parse_datetime as _parse

    cid = int(connection["id"])
    last = conn.execute(
        "SELECT completed_at FROM upstream_jobs WHERE connection_id = ? "
        "AND action = 'status' AND status = 'done' ORDER BY id DESC LIMIT 1",
        (cid,),
    ).fetchone()
    checked = _parse((last["completed_at"] if last else "") or connection["last_synced_at"] or "")
    state = (connection["link_state"] or "") if last else ""
    since = (connection["link_since"] or "") if last else ""
    snapshot = repo.latest_railtel_online(conn)
    snap_at = _parse(snapshot["fetched_at"]) if snapshot else None
    if snap_at and (checked is None or snap_at > checked):
        session = conn.execute(
            "SELECT start_at, start_time, total_time FROM railtel_online_rows "
            "WHERE snapshot_id = ? AND lower(username) = lower(?) LIMIT 1",
            (int(snapshot["id"]), connection["upstream_id"] or ""),
        ).fetchone()
        if session is not None:
            state, checked = "online", snap_at
            since = session["start_at"] or session["start_time"] or since
        elif not int(snapshot["partial"] or 0):
            state, since, checked = "offline", since or "", snap_at
    now = datetime.now()
    age_min = int((now - checked).total_seconds() // 60) if checked else None
    return {
        "state": state if state in ("online", "offline") else "",
        "since": since or "",
        "checked_at": checked.strftime("%Y-%m-%d %H:%M:%S") if checked else "",
        "stale": checked is None or (age_min is not None and age_min >= STALE_MINUTES),
        "upstream_id": connection["upstream_id"] or "",
        "expiry_date": repo.connection_paid_through(conn, cid)
        or (connection["expiry_date"] or ""),
        "pending": bool(
            conn.execute(
                "SELECT id FROM upstream_jobs WHERE connection_id = ? AND action = 'status' "
                "AND status IN ('queued', 'running', 'awaiting_otp', 'awaiting_confirm') "
                "LIMIT 1",
                (cid,),
            ).fetchone()
        ),
    }


def _enqueue_status(conn: sqlite3.Connection, connection_id: int, actor: str) -> int | None:
    pending = conn.execute(
        "SELECT id FROM upstream_jobs WHERE connection_id = ? AND action = 'status' "
        "AND status IN ('queued', 'running', 'awaiting_otp', 'awaiting_confirm') "
        "ORDER BY id DESC LIMIT 1",
        (int(connection_id),),
    ).fetchone()
    if pending:
        return int(pending["id"])
    try:
        return int(
            enqueue_job(
                conn,
                connection_id=int(connection_id),
                action="status",
                requested_by=actor,
                needs_confirmation=False,
            )
        )
    except Exception:
        log.exception("Line-help status enqueue failed for connection %s", connection_id)
        return None


def pick_ticket_agent(conn: sqlite3.Connection, customer_id: int) -> int | None:
    row = conn.execute(
        "SELECT assigned_agent_id FROM customers WHERE id = ?", (int(customer_id),)
    ).fetchone()
    aid = int(row["assigned_agent_id"] or 0) if row else 0
    if aid:
        active = conn.execute(
            "SELECT id FROM agents WHERE id = ? AND active = 1", (aid,)
        ).fetchone()
        if active:
            return aid
    collectors = conn.execute(
        "SELECT id FROM agents WHERE active = 1 AND role = 'collector' ORDER BY id"
    ).fetchall()
    if not collectors:
        collectors = conn.execute(
            "SELECT id FROM agents WHERE active = 1 AND role != 'admin' ORDER BY id"
        ).fetchall()
    if not collectors:
        return None
    ids = [int(r["id"]) for r in collectors]
    last = int((get_setting(conn, RR_KEY, "0") or "0") or 0)
    nxt = ids[0]
    for x in ids:
        if x > last:
            nxt = x
            break
    set_setting(conn, RR_KEY, str(nxt))
    return nxt


def _agent_name(conn: sqlite3.Connection, agent_id: int | None) -> str:
    if not agent_id:
        return ""
    row = conn.execute("SELECT name FROM agents WHERE id = ?", (int(agent_id),)).fetchone()
    return (row["name"] if row else "") or ""


def _find_open_complaint(
    conn: sqlite3.Connection, customer_id: int, category: str
) -> sqlite3.Row | None:
    cutoff = (datetime.now() - timedelta(hours=REUSE_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    return conn.execute(
        "SELECT id, status, assigned_agent_id, assigned_to FROM complaints "
        "WHERE customer_id = ? AND category = ? "
        "AND status IN ('open', 'in_progress') AND created_at >= ? "
        "ORDER BY id DESC LIMIT 1",
        (int(customer_id), category, cutoff),
    ).fetchone()


def _open_ticket(
    conn: sqlite3.Connection,
    sess: sqlite3.Row,
    *,
    category: str,
    details: str,
    actor: str,
) -> tuple[int, bool]:
    existing = _find_open_complaint(conn, int(sess["customer_id"]), category)
    if existing:
        agent_id = int(existing["assigned_agent_id"] or 0) or pick_ticket_agent(
            conn, int(sess["customer_id"])
        )
        if agent_id and not existing["assigned_agent_id"]:
            name = _agent_name(conn, agent_id)
            conn.execute(
                "UPDATE complaints SET assigned_agent_id = ?, assigned_to = ?, "
                "status = 'in_progress', updated_at = ? WHERE id = ?",
                (agent_id, name, now_iso(), int(existing["id"])),
            )
        conn.execute(
            "UPDATE line_help_sessions SET step = 'ticket', complaint_id = ?, "
            "updated_at = ? WHERE id = ?",
            (int(existing["id"]), now_iso(), int(sess["id"])),
        )
        return int(existing["id"]), False

    agent_id = pick_ticket_agent(conn, int(sess["customer_id"]))
    assigned_to = _agent_name(conn, agent_id)
    stamp = now_iso()
    title = repo.COMPLAINT_TYPE_LABELS.get(category) or "Link down"
    status = "in_progress" if agent_id else "open"
    conn.execute(
        "INSERT INTO complaints(customer_id, title, category, details, status, "
        "assigned_agent_id, assigned_to, created_by, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            int(sess["customer_id"]),
            title,
            category,
            details.strip(),
            status,
            agent_id,
            assigned_to,
            actor,
            stamp,
            stamp,
        ),
    )
    complaint_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    repo.set_complaint_customers(conn, complaint_id, [int(sess["customer_id"])])
    who = f" → {assigned_to}" if assigned_to else ""
    log_activity(
        conn,
        "complaint_opened",
        f"Complaint: {title}{who}",
        customer_id=int(sess["customer_id"]),
        actor=actor,
    )
    if category in line_check.TRIGGER_CATEGORIES:
        try:
            line_check.start_check(conn, complaint_id, actor=actor)
        except Exception:
            log.exception("Line check after line-help ticket %s failed", complaint_id)
    conn.execute(
        "UPDATE line_help_sessions SET step = 'ticket', complaint_id = ?, updated_at = ? "
        "WHERE id = ?",
        (complaint_id, stamp, int(sess["id"])),
    )
    return complaint_id, True


def _set_step(
    conn: sqlite3.Connection,
    sess: sqlite3.Row,
    step: str,
    **fields,
) -> None:
    sets = ["step = ?", "updated_at = ?"]
    params: list = [step, now_iso()]
    for key, value in fields.items():
        sets.append(f"{key} = ?")
        params.append(value)
    params.append(int(sess["id"]))
    conn.execute(f"UPDATE line_help_sessions SET {', '.join(sets)} WHERE id = ?", params)


def _apply_area_if_outage(conn: sqlite3.Connection, sess: sqlite3.Row) -> bool:
    """If neighbours are also down, tell the customer it is an area fault — no house Q&A."""
    if not sess["connection_id"]:
        return False
    hint = offline_analyzer.area_status_for(
        conn, int(sess["connection_id"]), int(sess["customer_id"])
    )
    if not hint:
        return False
    fields: dict = {}
    if hint.get("complaint_id"):
        cid = int(hint["complaint_id"])
        conn.execute(
            "INSERT OR IGNORE INTO complaint_customers(complaint_id, customer_id) VALUES(?, ?)",
            (cid, int(sess["customer_id"])),
        )
        fields["complaint_id"] = cid
    _set_step(conn, sess, "area", **fields)
    return True


def _job_timed_out(sess: sqlite3.Row) -> bool:
    started = parse_datetime(sess["wait_started_at"] or sess["updated_at"] or "")
    if not started:
        return False
    return (datetime.now() - started).total_seconds() >= WAIT_JOB_SECONDS


def _advance(conn: sqlite3.Connection, sess: sqlite3.Row) -> tuple[sqlite3.Row, int]:
    step = sess["step"]
    if step not in ("checking", "waiting"):
        return sess, 0
    cn = conn.execute(
        "SELECT * FROM connections WHERE id = ?", (int(sess["connection_id"] or 0),)
    ).fetchone()
    if cn is None:
        _set_step(conn, sess, "no_railtel")
        return _get(conn, sess["token"]) or sess, 0

    job_id = int(sess["job_id"] or 0)
    job = None
    if job_id:
        job = conn.execute(
            "SELECT status, error FROM upstream_jobs WHERE id = ?", (job_id,)
        ).fetchone()
    live = live_status(conn, cn)
    open_job = job and job["status"] in (
        "queued",
        "running",
        "awaiting_otp",
        "awaiting_confirm",
    )
    if open_job and not _job_timed_out(sess):
        return sess, 0

    online = live["state"] == "online"
    notify_id = 0
    if step == "checking":
        if online:
            _set_step(conn, sess, "online", job_id=job_id or None)
        elif _apply_area_if_outage(conn, sess):
            pass
        else:
            _set_step(conn, sess, "ask", job_id=job_id or None)
    else:
        if online:
            _set_step(conn, sess, "up")
        elif _apply_area_if_outage(conn, sess):
            pass
        else:
            since = live["since"] or ""
            down = f"Down since {fmt_datetime_human(since)}." if since else "Line still down."
            cid, created = _open_ticket(
                conn,
                sess,
                category="internet_no_red_light",
                details=(
                    "Logged from line-down helper. Link down, no red light. "
                    "Customer switched the modem off for 2 minutes and back on. "
                    f"{down} Recheck did not bring the line online. Arrange callback and visit."
                ),
                actor="customer" if sess["source"] == "customer" else (sess["source"] or "staff"),
            )
            if created:
                notify_id = cid
    return _get(conn, sess["token"]) or sess, notify_id


def notify_new_ticket(complaint_id: int) -> None:
    """Call after the write transaction commits."""
    if not complaint_id:
        return
    try:
        from .whatsapp_notify import notify_complaint

        agent_id = None
        from .db import connection as db_connection

        with db_connection() as conn:
            row = conn.execute(
                "SELECT assigned_agent_id FROM complaints WHERE id = ?", (complaint_id,)
            ).fetchone()
            agent_id = int(row["assigned_agent_id"] or 0) if row else 0
        notify_complaint(
            "opened",
            complaint_id=complaint_id,
            actor="line-help",
            assigned_agent_id=agent_id or None,
        )
    except Exception:
        log.exception("Line-help complaint WhatsApp failed for %s", complaint_id)


def start_session(
    conn: sqlite3.Connection,
    *,
    customer_id: int,
    connection_id: int | None = None,
    source: str = "customer",
    actor: str = "customer",
) -> dict:
    cn = pick_railtel_connection(conn, customer_id, connection_id)
    token = secrets.token_urlsafe(12)
    stamp = now_iso()
    if cn is None:
        conn.execute(
            "INSERT INTO line_help_sessions(token, customer_id, connection_id, step, source, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (token, int(customer_id), None, "no_railtel", source[:40], stamp, stamp),
        )
        return {"token": token, "step": "no_railtel"}

    live = live_status(conn, cn)
    job_id = _enqueue_status(conn, int(cn["id"]), actor)
    wait_at = stamp if job_id else ""
    step = "checking" if job_id else ("ask" if live["state"] != "online" else "online")
    conn.execute(
        "INSERT INTO line_help_sessions(token, customer_id, connection_id, step, job_id, "
        "source, wait_started_at, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            token,
            int(customer_id),
            int(cn["id"]),
            step,
            job_id,
            source[:40],
            wait_at,
            stamp,
            stamp,
        ),
    )
    return {"token": token, "step": step}


def session_view(conn: sqlite3.Connection, token: str) -> dict | None:
    sess = _get(conn, token)
    if not sess:
        return None
    sess, notify_id = _advance(conn, sess)
    view = _view(conn, sess)
    if notify_id:
        view["notify_complaint_id"] = notify_id
    return view


def _view(conn: sqlite3.Connection, sess: sqlite3.Row) -> dict:
    cust = conn.execute(
        "SELECT id, name, phone FROM customers WHERE id = ?", (int(sess["customer_id"]),)
    ).fetchone()
    cn = None
    live = {
        "state": "",
        "since": "",
        "checked_at": "",
        "stale": True,
        "upstream_id": "",
        "expiry_date": "",
    }
    if sess["connection_id"]:
        cn = conn.execute(
            "SELECT cn.*, p.name AS package_name, p.speed_mbps "
            "FROM connections cn LEFT JOIN packages p ON p.id = cn.package_id "
            "WHERE cn.id = ?",
            (int(sess["connection_id"]),),
        ).fetchone()
        if cn:
            live = live_status(conn, cn)
    complaint = None
    agent_name = ""
    if sess["complaint_id"]:
        complaint = conn.execute(
            "SELECT id, title, category, status, assigned_to FROM complaints WHERE id = ?",
            (int(sess["complaint_id"]),),
        ).fetchone()
        agent_name = (complaint["assigned_to"] if complaint else "") or ""
    area = None
    if sess["step"] == "area" and sess["connection_id"]:
        area = offline_analyzer.area_status_for(
            conn, int(sess["connection_id"]), int(sess["customer_id"])
        )
        if area and area.get("agent_name") and not agent_name:
            agent_name = area["agent_name"]
    since_human = fmt_datetime_human(live["since"]) if live["since"] else ""
    down_for = ""
    up_for = ""
    if live["since"]:
        elapsed = fmt_relative(live["since"])
        if elapsed.endswith(" ago"):
            elapsed = elapsed[:-4].strip()
        elif elapsed in ("just now", "in a moment"):
            elapsed = "just now"
        if live["state"] == "offline":
            down_for = elapsed
        elif live["state"] == "online":
            up_for = elapsed
    pay_url = ""
    if settings.public_base_url:
        pay_url = f"{settings.public_base_url.rstrip('/')}/pay"
    else:
        pay_url = "/pay"
    expiry_day = parse_date(live["expiry_date"]) if live["expiry_date"] else None
    expired = bool(expiry_day and expiry_day < today())
    expiry_label = fmt_date_display(expiry_day) if expiry_day else ""
    plan_name = ""
    plan = None
    if cn:
        plan_name = (cn["upstream_plan_name"] or cn["package_name"] or "").strip()
        plan = plan_speed_mbps(cn["speed_mbps"] if "speed_mbps" in cn.keys() else None, plan_name)
    tested = None
    if "tested_mbps" in sess.keys() and sess["tested_mbps"] is not None:
        try:
            tested = float(sess["tested_mbps"])
        except (TypeError, ValueError):
            tested = None
    speed_ok = None
    need = None
    if plan and tested is not None:
        need = plan * SPEED_OK_RATIO
        speed_ok = tested + 1e-9 >= need
    return {
        "token": sess["token"],
        "step": sess["step"],
        "red_light": sess["red_light"],
        "customer_id": int(sess["customer_id"]),
        "connection_id": int(sess["connection_id"] or 0) or None,
        "name": (cust["name"] if cust else "") or "Customer",
        "phone": (cust["phone"] if cust else "") or "",
        "upstream_id": live["upstream_id"],
        "link_state": live["state"],
        "link_since": live["since"],
        "link_since_human": since_human,
        "down_for": down_for,
        "up_for": up_for,
        "checked_at": live["checked_at"],
        "checked_human": fmt_datetime_human(live["checked_at"]) if live["checked_at"] else "",
        "expired": expired,
        "expiry_date": live["expiry_date"],
        "expiry_label": expiry_label,
        "pay_url": pay_url,
        "complaint_id": int(sess["complaint_id"] or 0) or None,
        "complaint_title": (complaint["title"] if complaint else "") or "",
        "complaint_category": (complaint["category"] if complaint else "") or "",
        "agent_name": agent_name,
        "poll": sess["step"] in ("checking", "waiting"),
        "source": sess["source"] or "customer",
        "plan_name": plan_name,
        "plan_mbps": plan,
        "plan_mbps_label": fmt_mbps(plan),
        "tested_mbps": tested,
        "tested_mbps_label": fmt_mbps(tested),
        "tested_before_label": fmt_mbps(
            sess["tested_before"] if "tested_before" in sess.keys() else None
        ),
        "need_mbps_label": fmt_mbps(need),
        "speed_ok": speed_ok,
        "speed_rebooted": bool(
            int(sess["speed_rebooted"] or 0) if "speed_rebooted" in sess.keys() else 0
        ),
    }


def answer_light(conn: sqlite3.Connection, token: str, red: bool, *, actor: str = "customer") -> dict | None:
    sess = _get(conn, token)
    if not sess or sess["step"] not in ("ask",):
        return session_view(conn, token)
    _set_step(conn, sess, sess["step"], red_light=1 if red else 0)
    sess = _get(conn, token) or sess
    if red:
        live = {}
        if sess["connection_id"]:
            cn = conn.execute(
                "SELECT * FROM connections WHERE id = ?", (int(sess["connection_id"]),)
            ).fetchone()
            live = live_status(conn, cn) if cn else {}
        since = live.get("since") or ""
        down = f"Down since {fmt_datetime_human(since)}." if since else "Line is down."
        complaint_id, created = _open_ticket(
            conn,
            sess,
            category="internet_red_light",
            details=f"Logged from line-down helper. Link down, red light. {down} Arrange visit.",
            actor=actor,
        )
        view = session_view(conn, token)
        if view and created:
            view["notify_complaint_id"] = complaint_id
        return view
    _set_step(conn, sess, "reboot", red_light=0)
    return session_view(conn, token)


def mark_rebooted(conn: sqlite3.Connection, token: str, *, actor: str = "customer") -> dict | None:
    sess = _get(conn, token)
    if not sess or sess["step"] not in ("reboot", "waiting"):
        return session_view(conn, token)
    job_id = None
    if sess["connection_id"]:
        job_id = _enqueue_status(conn, int(sess["connection_id"]), actor)
    stamp = now_iso()
    _set_step(conn, sess, "waiting", job_id=job_id, wait_started_at=stamp)
    return session_view(conn, token)


def record_speed(conn: sqlite3.Connection, token: str, mbps: float) -> dict | None:
    sess = _get(conn, token)
    if not sess or sess["step"] not in ("online", "up"):
        return session_view(conn, token)
    conn.execute(
        "UPDATE line_help_sessions SET tested_mbps = ?, updated_at = ? WHERE id = ?",
        (float(mbps), now_iso(), int(sess["id"])),
    )
    return session_view(conn, token)


def start_speed_reboot(conn: sqlite3.Connection, token: str) -> dict | None:
    sess = _get(conn, token)
    if not sess or sess["step"] not in ("online", "up"):
        return session_view(conn, token)
    view = _view(conn, sess)
    if view.get("speed_ok") is not False or view.get("speed_rebooted"):
        return session_view(conn, token)
    _set_step(
        conn,
        sess,
        "reboot",
        speed_rebooted=1,
        tested_before=sess["tested_mbps"],
        tested_mbps=None,
    )
    return session_view(conn, token)


def raise_slow_speed(conn: sqlite3.Connection, token: str, *, actor: str = "customer") -> dict | None:
    sess = _get(conn, token)
    if not sess or sess["step"] not in ("online", "up"):
        return session_view(conn, token)
    view = _view(conn, sess)
    if not view.get("plan_mbps") or view.get("speed_ok") is not False:
        return session_view(conn, token)
    if not view.get("speed_rebooted"):
        return start_speed_reboot(conn, token)
    before = view.get("tested_before_label") or "—"
    complaint_id, created = _open_ticket(
        conn,
        sess,
        category="internet_speed",
        details=(
            "Logged from line-down helper. Speed still low after one modem restart. "
            f"Plan {view['plan_mbps_label']} Mbps (need {view['need_mbps_label']} Mbps = 80%). "
            f"Speed test before reboot {before} Mbps, after reboot "
            f"{view['tested_mbps_label']} Mbps. Assign technician visit."
        ),
        actor=actor,
    )
    out = session_view(conn, token)
    if out and created:
        out["notify_complaint_id"] = complaint_id
    return out


def lookup_customers(conn: sqlite3.Connection, phone: str) -> list[dict]:
    rows = public_pay.find_customers_by_phone(conn, phone)
    out: list[dict] = []
    for row in rows:
        has_rt = conn.execute(
            "SELECT id FROM connections WHERE customer_id = ? AND provider = 'railtel' LIMIT 1",
            (int(row["id"]),),
        ).fetchone()
        out.append(
            {
                "id": int(row["id"]),
                "name": row["name"] or "",
                "label": public_pay.mask_name(row["name"]),
                "phone_hint": public_pay.mask_phone_last4(row["phone"] or row["alt_phone"]),
                "has_railtel": bool(has_rt),
            }
        )
    return out
