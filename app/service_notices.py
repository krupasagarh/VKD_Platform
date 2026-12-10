"""Hathway area notices: spot a node that is down, tell its customers, tell them when it is back.

A node is *suspected* down when several customers placed after it complain within a few
hours. The office confirms it as an outage (or plans maintenance ahead of time) and
every active customer after that node gets one WhatsApp; closing the notice sends a
"restored" WhatsApp. Messages go out one by one in the background through the office
WhatsApp, and each customer's result is stored so a restart can resume without repeats.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta

from . import hathway_network as hw
from .config import settings
from .db import connection, log_activity, transaction
from .messaging import area_notice_whatsapp_text, normalize_wa_phone
from .money import now_iso

log = logging.getLogger("vk_platform.notices")

SUSPECT_MIN = 3            # distinct customers complaining on one node...
SUSPECT_HOURS = 12         # ...within this many hours
SEND_GAP_SECONDS = 3
STOP_AFTER_FAILURES = 3    # WhatsApp Web logged out or stuck: stop instead of failing everyone

KINDS = {"outage": "Outage", "maintenance": "Planned maintenance"}

_running: set[tuple[int, str]] = set()
_running_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# Suspected node faults
# --------------------------------------------------------------------------- #

def suspected_outages(conn: sqlite3.Connection) -> list[dict]:
    """Nodes where SUSPECT_MIN+ customers after it have open complaints from the last hours.

    The node reported is the furthest one that still covers every complaint, so three
    complaints under Node-4 point at Node-4, while complaints split between Node-4 and
    Node-5 point at the node feeding both.
    """
    cutoff = (datetime.now() - timedelta(hours=SUSPECT_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        "SELECT DISTINCT hc.node_id, cp.customer_id, cp.created_at FROM complaints cp "
        "JOIN connections cn ON cn.customer_id = cp.customer_id AND cn.provider = 'hathway' "
        "JOIN hw_connections hc ON hc.connection_id = cn.id "
        "WHERE cp.status != 'fixed' AND cp.created_at >= ?",
        (cutoff,),
    ).fetchall()
    if not rows:
        return []
    nodes = hw._all_nodes(conn)
    direct: dict[int, dict[int, str]] = {}
    for r in rows:
        seen = direct.setdefault(int(r["node_id"]), {})
        cid = int(r["customer_id"])
        seen[cid] = min(seen.get(cid) or r["created_at"], r["created_at"])

    under: dict[int, dict[int, str]] = {}

    def collect(n: dict) -> dict[int, str]:
        out = dict(direct.get(n["id"], {}))
        for child in n["children"]:
            for cid, at in collect(child).items():
                out[cid] = min(out.get(cid) or at, at)
        under[n["id"]] = out
        return out

    for n in nodes.values():
        if not n["parent_id"]:
            collect(n)

    covered = _nodes_under_open_notice(conn)
    labels = {c["id"]: c for c in hw.node_choices(conn)}
    out = []
    for nid, who in under.items():
        n = nodes[nid]
        if n["kind"] == "office" or len(who) < SUSPECT_MIN or nid in covered:
            continue
        if any(len(under.get(c["id"], {})) == len(who) for c in n["children"]):
            continue
        choice = labels.get(nid, {})
        out.append({
            "node_id": nid,
            "label": f"{choice.get('path', '')} › {choice.get('label', n['name'])}".strip(" ›"),
            "complaints": len(who),
            "first_at": min(who.values()),
            "customers": len(recipients(conn, nid)),
        })
    out.sort(key=lambda s: -s["complaints"])
    return out


def _nodes_under_open_notice(conn: sqlite3.Connection) -> set[int]:
    out: set[int] = set()
    for r in conn.execute("SELECT node_id FROM hw_notices WHERE status = 'open' AND node_id IS NOT NULL"):
        out.add(int(r["node_id"]))
        out |= hw.downstream_ids(conn, int(r["node_id"]))
    return out


# --------------------------------------------------------------------------- #
# Notices
# --------------------------------------------------------------------------- #

def recipients(conn: sqlite3.Connection, node_id: int) -> list[dict]:
    """Active Hathway customers on this node and every node after it, one row per customer."""
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL

    ids = [node_id, *hw.downstream_ids(conn, node_id)]
    marks = ",".join("?" * len(ids))
    out: dict[int, dict] = {}
    for r in conn.execute(
        "SELECT c.id AS customer_id, c.name, c.phone, cn.status, "
        f"({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry "
        "FROM hw_connections hc JOIN connections cn ON cn.id = hc.connection_id "
        "JOIN customers c ON c.id = cn.customer_id LEFT JOIN packages p ON p.id = cn.package_id "
        f"WHERE hc.node_id IN ({marks})",
        ids,
    ):
        if hw._status(r["status"], r["effective_expiry"]) != "active":
            continue
        out.setdefault(int(r["customer_id"]), {"customer_id": int(r["customer_id"]),
                                               "name": r["name"], "phone": r["phone"] or ""})
    return list(out.values())


def node_label(conn: sqlite3.Connection, node_id: int) -> str:
    choice = next((c for c in hw.node_choices(conn) if c["id"] == node_id), None)
    return f"{choice['path']} › {choice['label']}" if choice else ""


def create_notice(conn: sqlite3.Connection, *, kind: str, node_id: int, area: str, reason: str,
                  eta: str = "", starts_at: str = "", ends_at: str = "",
                  actor: str | None) -> tuple[int | None, str]:
    """Returns (notice id, error). Stages one WhatsApp per active customer after the node."""
    if kind not in KINDS:
        return None, "Pick outage or maintenance."
    node = hw.get_node(conn, node_id)
    if node is None or node["kind"] == "office":
        return None, "Pick a node."
    if kind == "maintenance" and not starts_at.strip():
        return None, "Give the maintenance date and time."
    label = node_label(conn, node_id)
    area = area.strip() or (node["landmark"] or "").strip() or label
    nid = int(conn.execute(
        "INSERT INTO hw_notices(kind, node_id, node_label, area, reason, eta, starts_at, ends_at, "
        "created_by, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (kind, node_id, label, area, reason.strip(), eta.strip(), starts_at.strip(), ends_at.strip(),
         actor, now_iso()),
    ).lastrowid)
    _stage(conn, nid, "notice", recipients(conn, node_id))
    log_activity(conn, f"hw_{kind}", f"{KINDS[kind]} on {label}: {reason.strip() or '—'}", actor=actor)
    return nid, ""


def close_notice(conn: sqlite3.Connection, notice_id: int, *, actor: str | None,
                 tell_customers: bool, fix_complaints: bool) -> dict:
    notice = get_notice(conn, notice_id)
    if notice is None or notice["status"] != "open":
        return {"error": "This notice is already closed."}
    conn.execute(
        "UPDATE hw_notices SET status = 'closed', closed_by = ?, closed_at = ? WHERE id = ?",
        (actor, now_iso(), notice_id),
    )
    # Pending notice messages are pointless once the area is back.
    conn.execute(
        "UPDATE hw_notice_sends SET status = 'skipped', error = 'closed before sending' "
        "WHERE notice_id = ? AND stage = 'notice' AND status = 'pending'",
        (notice_id,),
    )
    people = recipients(conn, int(notice["node_id"])) if notice["node_id"] else []
    if tell_customers:
        # Only people who heard about the problem, plus anyone who complained.
        told = {int(r["customer_id"]) for r in conn.execute(
            "SELECT customer_id FROM hw_notice_sends WHERE notice_id = ? AND stage = 'notice' "
            "AND status = 'sent'", (notice_id,))}
        complained = _open_complaint_customers(conn, [p["customer_id"] for p in people])
        _stage(conn, notice_id, "restored",
               [p for p in people if p["customer_id"] in told or p["customer_id"] in complained])
    fixed = _fix_complaints(conn, notice, people, actor) if fix_complaints else 0
    log_activity(conn, "hw_notice_closed",
                 f"{KINDS.get(notice['kind'], 'Notice')} on {notice['node_label']} closed"
                 + (f"; {fixed} complaint(s) closed" if fixed else ""), actor=actor)
    return {"error": "", "fixed": fixed}


def _open_complaint_customers(conn: sqlite3.Connection, customer_ids: list[int]) -> set[int]:
    if not customer_ids:
        return set()
    marks = ",".join("?" * len(customer_ids))
    return {int(r[0]) for r in conn.execute(
        f"SELECT DISTINCT customer_id FROM complaints WHERE status != 'fixed' AND customer_id IN ({marks})",
        customer_ids)}


def _fix_complaints(conn: sqlite3.Connection, notice: sqlite3.Row, people: list[dict],
                    actor: str | None) -> int:
    """Close the open complaints of customers after the node; the restored message covers them."""
    ids = [p["customer_id"] for p in people]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    stamp = now_iso()
    since = (datetime.strptime(notice["created_at"], "%Y-%m-%d %H:%M:%S")
             - timedelta(hours=SUSPECT_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    what = "Area maintenance finished" if notice["kind"] == "maintenance" else "Area outage restored"
    resolution = f"{what} ({notice['node_label']})"
    cur = conn.execute(
        "UPDATE complaints SET status = 'fixed', resolution = ?, resolution_category = 'main_wire_cut', "
        "resolved_by = ?, resolved_at = ?, updated_at = ? "
        f"WHERE status != 'fixed' AND created_at >= ? AND customer_id IN ({marks})",
        [resolution, actor, stamp, stamp, since, *ids],
    )
    return int(cur.rowcount or 0)


def _stage(conn: sqlite3.Connection, notice_id: int, stage: str, people: list[dict]) -> None:
    for p in people:
        ok = bool(normalize_wa_phone(p["phone"]))
        conn.execute(
            "INSERT OR IGNORE INTO hw_notice_sends(notice_id, stage, customer_id, phone, status, error) "
            "VALUES(?,?,?,?,?,?)",
            (notice_id, stage, p["customer_id"], p["phone"], "pending" if ok else "skipped",
             None if ok else "no WhatsApp number"),
        )


def get_notice(conn: sqlite3.Connection, notice_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM hw_notices WHERE id = ?", (notice_id,)).fetchone()


def list_notices(conn: sqlite3.Connection, *, limit: int = 12) -> list[dict]:
    """Open notices first, then the latest closed ones, each with send progress."""
    rows = conn.execute(
        "SELECT * FROM hw_notices ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["kind_label"] = KINDS.get(r["kind"], r["kind"])
        for stage in ("notice", "restored"):
            counts = {s: 0 for s in ("pending", "sent", "failed", "skipped")}
            for c in conn.execute(
                "SELECT status, COUNT(*) AS n FROM hw_notice_sends WHERE notice_id = ? AND stage = ? "
                "GROUP BY status", (r["id"], stage)):
                counts[c["status"]] = int(c["n"])
            counts["total"] = sum(counts.values())
            counts["sending"] = (int(r["id"]), stage) in _running
            item[stage] = counts
        out.append(item)
    return out


def open_notice_for_node(conn: sqlite3.Connection, node_id: int) -> sqlite3.Row | None:
    """An open notice on this node or on any node before it."""
    ids = [int(c["id"]) for c in hw.chain_to(conn, node_id)]
    if not ids:
        return None
    marks = ",".join("?" * len(ids))
    return conn.execute(
        f"SELECT * FROM hw_notices WHERE status = 'open' AND node_id IN ({marks}) ORDER BY id DESC LIMIT 1",
        ids,
    ).fetchone()


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #

def start_sending(notice_id: int, stage: str) -> str:
    """Send the pending messages of one notice in the background. Returns "" or why not."""
    if not settings.whatsapp_web_auto_send:
        return "Office WhatsApp auto-send is off, so nothing was sent."
    key = (int(notice_id), stage)
    with _running_lock:
        if key in _running:
            return ""
        _running.add(key)
    threading.Thread(target=_send_loop, args=key, name=f"hw-notice-{notice_id}", daemon=True).start()
    return ""


def _send_loop(notice_id: int, stage: str) -> None:
    from .whatsapp_send import send_whatsapp_text

    failures = 0
    try:
        while True:
            with connection() as conn:
                notice = get_notice(conn, notice_id)
                row = conn.execute(
                    "SELECT s.customer_id, s.phone, c.name FROM hw_notice_sends s "
                    "JOIN customers c ON c.id = s.customer_id "
                    "WHERE s.notice_id = ? AND s.stage = ? AND s.status = 'pending' "
                    "ORDER BY s.customer_id LIMIT 1",
                    (notice_id, stage),
                ).fetchone()
            if notice is None or row is None:
                return
            if stage == "notice" and notice["status"] != "open":
                return
            text = message_text(notice, stage, row["name"])
            try:
                result = send_whatsapp_text(row["phone"], text)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive, record the reason
                result = {"ok": False, "error": str(exc)[:200]}
            ok = bool(result.get("ok"))
            failures = 0 if ok else failures + 1
            what = "restored" if stage == "restored" else KINDS.get(notice["kind"], "notice").lower()
            with transaction() as conn:
                conn.execute(
                    "UPDATE hw_notice_sends SET status = ?, error = ?, sent_at = ? "
                    "WHERE notice_id = ? AND stage = ? AND customer_id = ?",
                    ("sent" if ok else "failed", None if ok else (result.get("error") or "send failed"),
                     now_iso(), notice_id, stage, row["customer_id"]),
                )
                log_activity(
                    conn, "whatsapp_sent" if ok else "whatsapp_failed",
                    f"Area {what} WhatsApp {'sent to ' + str(row['phone'])[-10:] if ok else 'failed'}",
                    customer_id=int(row["customer_id"]),
                )
            if failures >= STOP_AFTER_FAILURES:
                log.warning("Notice %s: stopped after %s failed sends in a row", notice_id, failures)
                return
            time.sleep(SEND_GAP_SECONDS)
    except Exception:
        log.exception("Notice %s send loop failed", notice_id)
    finally:
        with _running_lock:
            _running.discard((notice_id, stage))


def message_text(notice: sqlite3.Row, stage: str, name: str | None) -> str:
    if stage == "restored":
        return area_notice_whatsapp_text("restored", name, area=notice["area"])
    if notice["kind"] == "maintenance":
        when = notice["starts_at"] + (f" – {notice['ends_at']}" if notice["ends_at"] else "")
        return area_notice_whatsapp_text("maintenance", name, area=notice["area"], when=when,
                                         reason=notice["reason"])
    return area_notice_whatsapp_text("outage", name, area=notice["area"], reason=notice["reason"],
                                     eta=notice["eta"])


def resume_pending() -> None:
    """After a restart, carry on with messages that were still waiting."""
    with connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT s.notice_id, s.stage FROM hw_notice_sends s "
            "JOIN hw_notices n ON n.id = s.notice_id "
            "WHERE s.status = 'pending' AND (s.stage = 'restored' OR n.status = 'open')"
        ).fetchall()
    for r in rows:
        start_sending(int(r["notice_id"]), r["stage"])
