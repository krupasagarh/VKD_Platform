"""Cable lines: customers and junctions in the order the cable runs."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request

from .. import auth, line_check, offline_analyzer, repo
from ..csv_export import csv_response
from ..db import connection, log_activity, transaction
from ..money import now_iso
from ..upstream import jobs as job_queue
from .pages import _agent_name_for, _forbidden, _redirect, _render

router = APIRouter()


def _allowed(request: Request) -> bool:
    return auth.can(request.state.agent, "complaints")


def _actor(request: Request) -> str | None:
    return (request.state.agent or {}).get("name")


@router.get("/lines")
def lines_page(request: Request):
    if not _allowed(request):
        return _forbidden()
    with connection() as conn:
        lines = line_check.list_lines(conn)
    return _render(request, "lines.html", lines=lines)


@router.post("/lines")
def line_create(request: Request, name: str = Form(""), area: str = Form(""), notes: str = Form("")):
    if not _allowed(request):
        return _forbidden()
    if not name.strip():
        return _redirect("/lines", flash="Give the line a name, e.g. Kote line 1.", level="err")
    with transaction() as conn:
        line_id = line_check.create_line(conn, name=name, area=area, notes=notes, actor=_actor(request))
        log_activity(conn, "line_created", f"Line “{name.strip()}” created", actor=_actor(request))
    return _redirect(f"/lines/{line_id}", flash="Line created. Add the points in cable order.")


@router.get("/lines/{line_id}")
def line_detail(request: Request, line_id: int):
    if not _allowed(request):
        return _forbidden()
    with connection() as conn:
        line = line_check.get_line(conn, line_id)
        if line is None:
            return _redirect("/lines", flash="Line not found.", level="err")
        points = line_check.line_points(conn, line_id)
        checks = conn.execute(
            "SELECT lc.*, cp.title FROM line_checks lc LEFT JOIN complaints cp ON cp.id = lc.complaint_id "
            "WHERE lc.line_id = ? ORDER BY lc.id DESC LIMIT 5",
            (line_id,),
        ).fetchall()
    for p in points:
        p["usable"] = line_check._usable(p)
    return _render(
        request, "line_detail.html", line=line, points=points, checks=checks,
        verdict_labels=line_check.VERDICT_LABELS,
    )


@router.post("/lines/{line_id}/edit")
def line_edit(request: Request, line_id: int, name: str = Form(""), area: str = Form(""),
                    notes: str = Form("")):
    if not _allowed(request):
        return _forbidden()
    if not name.strip():
        return _redirect(f"/lines/{line_id}", flash="The line needs a name.", level="err")
    with transaction() as conn:
        line_check.update_line(conn, line_id, name=name, area=area, notes=notes)
    return _redirect(f"/lines/{line_id}", flash="Line saved.")


@router.post("/lines/{line_id}/delete")
def line_delete(request: Request, line_id: int):
    if not _allowed(request):
        return _forbidden()
    with transaction() as conn:
        line = line_check.get_line(conn, line_id)
        if line is None:
            return _redirect("/lines", flash="Line not found.", level="err")
        conn.execute("DELETE FROM network_lines WHERE id = ?", (line_id,))
        log_activity(conn, "line_deleted", f"Line “{line['name']}” deleted", actor=_actor(request))
    return _redirect("/lines", flash="Line deleted.")


@router.post("/lines/{line_id}/points")
def line_add_point(
    request: Request,
    line_id: int,
    kind: str = Form("connection"),
    who: str = Form(""),
    label: str = Form(""),
    after: str = Form(""),
):
    if not _allowed(request):
        return _forbidden()
    after_position = int(after) if after.strip().lstrip("-").isdigit() else None
    with transaction() as conn:
        if line_check.get_line(conn, line_id) is None:
            return _redirect("/lines", flash="Line not found.", level="err")
        connection_id = None
        if kind == "connection":
            row, error = line_check.find_connection(conn, who)
            if row is None:
                return _redirect(f"/lines/{line_id}", flash=error, level="err")
            connection_id = int(row["id"])
            added = f"{row['name']} ({row['upstream_id']})"
        else:
            added = label.strip()
        try:
            line_check.add_point(conn, line_id, kind=kind, label=label,
                                 connection_id=connection_id, after_position=after_position)
        except ValueError as exc:
            return _redirect(f"/lines/{line_id}", flash=str(exc), level="err")
    return _redirect(f"/lines/{line_id}", flash=f"Added {added}.")


@router.post("/lines/points/{point_id}/move")
def line_move_point(request: Request, point_id: int, direction: str = Form("up")):
    if not _allowed(request):
        return _forbidden()
    with transaction() as conn:
        line_id = line_check.move_point(conn, point_id, "up" if direction == "up" else "down")
    return _redirect(f"/lines/{line_id}" if line_id else "/lines")


@router.post("/lines/points/{point_id}/delete")
def line_remove_point(request: Request, point_id: int):
    if not _allowed(request):
        return _forbidden()
    with transaction() as conn:
        line_id = line_check.remove_point(conn, point_id)
    return _redirect(f"/lines/{line_id}" if line_id else "/lines", flash="Removed from the line.")


@router.post("/lines/{line_id}/refresh")
def line_refresh(request: Request, line_id: int):
    """Status-check every live Railtel line on this cable in one portal login."""
    if not _allowed(request):
        return _forbidden()
    with transaction() as conn:
        points = line_check.line_points(conn, line_id)
        ids = [p["connection_id"] for p in points if p["kind"] == "connection" and line_check._usable(p)]
        job_id = job_queue.enqueue_status_batch(
            conn, provider="railtel", connection_ids=ids,
            requested_by=f"Line refresh · {_actor(request) or 'system'}",
            priority=job_queue.PRIORITY_INTERACTIVE, allow_parallel=True,
        ) if ids else None
    if not job_id:
        return _redirect(f"/lines/{line_id}", flash="No live Railtel connections on this line to check.",
                         level="err")
    return _redirect(f"/lines/{line_id}",
                     flash=f"Checking {len(ids)} Railtel connection(s). Refresh in a minute.")


# --------------------------------------------------------------------------- #
# Offline AI analyzer
# --------------------------------------------------------------------------- #

def _offline_allowed(request: Request) -> bool:
    agent = request.state.agent or {}
    return bool(agent.get("active")) and agent.get("role") == "admin"


@router.get("/offline")
def offline_page(request: Request, verdict: str = ""):
    if not _offline_allowed(request):
        return _forbidden()
    with connection() as conn:
        report = offline_analyzer.build_report(conn)
        scan = offline_analyzer.latest_scan(conn)
        open_complaints = repo.open_complaint_by_customer(conn)
        agents = repo.list_agents(conn)
    rows = report["rows"]
    if verdict in offline_analyzer.VERDICTS:
        rows = [r for r in rows if r["verdict"] == verdict]
    copy_list = "\n".join(
        f"{r['upstream_id'] or '—'} {r['customer_name'] or '—'}" for r in rows
    )
    with connection() as conn:
        area_complaint = repo.overlapping_open_area_complaint(
            conn, [int(r["customer_id"]) for r in rows]
        )
    default_category = {
        "power": "internet_area_power",
        "line": "internet_red_light",
        "house_power": "internet_modem_off",
        "ont_off": "internet_modem_off",
    }.get(verdict, "internet_intermittent")
    if request.query_params.get("format") == "csv":
        return csv_response(
            "offline_customers.csv",
            ["Customer ID", "Railtel login", "Name", "Phone", "Offline since", "Offline for",
             "Last seen online", "Prediction", "Confidence", "Why"],
            [[r["customer_id"], r["upstream_id"], r["customer_name"] or "", r["customer_phone"] or "",
              r["off_since"].strftime("%Y-%m-%d %H:%M") if r["off_since"] else "",
              r["off_for"],
              r["last_seen"].strftime("%Y-%m-%d %H:%M") if r["last_seen"] else "",
              r["verdict_label"], r["confidence"], r["reason"]] for r in rows],
        )
    return _render(
        request, "offline.html", report=report, rows=rows, scan=scan, verdict=verdict,
        verdicts=offline_analyzer.VERDICTS, open_complaints=open_complaints,
        copy_list=copy_list, agents=agents, area_complaint=area_complaint,
        default_category=default_category,
        complaint_types=repo.COMPLAINT_TYPES["internet"],
        complaint_type_labels=repo.COMPLAINT_TYPE_LABELS,
    )


@router.post("/offline/complaints")
async def offline_complaint_create(request: Request):
    if not _offline_allowed(request):
        return _forbidden()
    form = await request.form()
    raw_next = str(form.get("next") or "/offline").strip()
    next_url = raw_next.split("#")[0][:180] if raw_next.startswith("/offline") and "://" not in raw_next else "/offline"
    ids: list[int] = []
    seen: set[int] = set()
    for raw in form.getlist("customer_ids"):
        if str(raw).isdigit():
            cid = int(raw)
            if cid not in seen:
                seen.add(cid)
                ids.append(cid)
    if not ids:
        return _redirect(next_url, flash="Tick at least one customer.", level="err")
    category = str(form.get("category") or "").strip()
    if category not in repo.COMPLAINT_TYPE_LABELS:
        category = "internet_area_power"
    title = repo.COMPLAINT_TYPE_LABELS.get(category) or str(form.get("title") or "").strip()
    details = str(form.get("details") or "").strip()
    raw_agent = str(form.get("assigned_agent_id") or "").strip()
    agent_id = int(raw_agent) if raw_agent.isdigit() else None
    actor = (request.state.agent or {}).get("name")
    stamp = now_iso()
    with transaction() as conn:
        live = [
            int(r["id"])
            for r in conn.execute(
                f"SELECT id FROM customers WHERE id IN ({','.join('?' * len(ids))})",
                ids,
            )
        ]
        live_set = set(live)
        ids = [cid for cid in ids if cid in live_set]
        if not ids:
            return _redirect(next_url, flash="Those customers were not found.", level="err")
        assigned_to = _agent_name_for(conn, agent_id)
        status = "in_progress" if agent_id else "open"
        if not details:
            details = f"{len(ids)} customers tagged from the Offline analyzer."
        conn.execute(
            "INSERT INTO complaints(customer_id, title, category, details, status, assigned_agent_id, "
            "assigned_to, created_by, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ids[0], title, category, details, status, agent_id, assigned_to,
             actor, stamp, stamp),
        )
        complaint_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        repo.set_complaint_customers(conn, complaint_id, ids)
        log_activity(
            conn, "complaint_opened",
            f"Area complaint: {title} · {len(ids)} customers",
            customer_id=ids[0], actor=actor,
        )
    from ..whatsapp_notify import complaint_whatsapp_primary_url

    who = f" → {assigned_to}" if assigned_to else ""
    wa_url = complaint_whatsapp_primary_url(
        complaint_id,
        assigned_agent_id=agent_id,
        event="opened",
        actor_agent_id=(request.state.agent or {}).get("id"),
    ) or ""
    flash = (
        f"Complaint #{complaint_id} logged for {len(ids)} customer"
        f"{'s' if len(ids) != 1 else ''}{who}. "
        "Close that one complaint when the area is back — every tagged customer gets the resolution message."
    )
    if wa_url:
        flash += " WhatsApp is opening on this phone."
    return _redirect(
        f"/complaints#complaint-{complaint_id}",
        flash=flash,
        whatsapp_url=wa_url,
        open_whatsapp=bool(wa_url),
    )


@router.post("/offline/scan")
def offline_scan(request: Request):
    if not _offline_allowed(request):
        return _forbidden()
    with transaction() as conn:
        scan_id, err = offline_analyzer.start_scan(conn, actor=auth.job_requested_by(request.state.agent))
    if err:
        return _redirect("/offline", flash=err, level="err")
    return _redirect("/offline", flash=(
        "Scan started: fetching the Railtel online list, then checking when each offline line "
        "went down. This page refreshes by itself."
    ))
