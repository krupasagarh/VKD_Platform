"""Hathway fibre network map: Office -> paths of nodes -> taps -> customers."""
from __future__ import annotations

from fastapi import APIRouter, File, Form, Request, Response, UploadFile

from .. import auth, field, repo
from .. import hathway_network as hw
from .. import service_notices as notices
from ..db import log_activity, transaction
from ..money import now_iso
from .pages import _forbidden, _redirect, _render

router = APIRouter()
BASE = "/hathway-network"


def _can_view(request: Request) -> bool:
    agent = request.state.agent
    return auth.can(agent, "complaints") and auth.agent_provider_scope(agent) != "railtel"


def _can_edit(request: Request) -> bool:
    agent = request.state.agent or {}
    return bool(agent.get("active")) and agent.get("role") == "admin"


def _actor(request: Request) -> str | None:
    return (request.state.agent or {}).get("name")


def _node_url(node_id: int | None) -> str:
    return f"{BASE}?node={node_id}#node-panel" if node_id else BASE


@router.get(BASE)
def network_page(request: Request, node: int = 0):
    if not _can_view(request):
        return _forbidden()
    with transaction() as conn:
        data = hw.tree(conn)
        panel = hw.node_panel(conn, node) if node else None
        if panel:
            panel["notice"] = notices.open_notice_for_node(conn, node)
            panel["reach"] = len(notices.recipients(conn, node))
        choices = hw.node_choices(conn)
        suspects = notices.suspected_outages(conn)
        notice_list = notices.list_notices(conn)
    return _render(
        request, "hathway_network.html", tree=data, panel=panel, selected=node,
        can_edit=_can_edit(request), parents=choices,
        office_id=next((n["id"] for n in data["nodes"].values() if n["kind"] == "office"), None),
        suspects=suspects, notices=notice_list, suspect_min=notices.SUSPECT_MIN,
        suspect_hours=notices.SUSPECT_HOURS,
    )


@router.post(BASE + "/nodes/{node_id}/notice")
def network_notice_create(request: Request, node_id: int, kind: str = Form("outage"),
                                area: str = Form(""), reason: str = Form(""), eta: str = Form(""),
                                starts_at: str = Form(""), ends_at: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        if notices.open_notice_for_node(conn, node_id):
            return _redirect(_node_url(node_id), flash="This area already has an open notice.", level="err")
        nid, err = notices.create_notice(conn, kind=kind, node_id=node_id, area=area, reason=reason,
                                         eta=eta, starts_at=starts_at, ends_at=ends_at,
                                         actor=_actor(request))
        if err:
            return _redirect(_node_url(node_id), flash=err, level="err")
        queued = conn.execute(
            "SELECT COUNT(*) FROM hw_notice_sends WHERE notice_id = ? AND status = 'pending'", (nid,)
        ).fetchone()[0]
    why = notices.start_sending(nid, "notice") if queued else ""
    msg = f"{notices.KINDS[kind]} saved. Sending WhatsApp to {queued} customer(s) in the background."
    if not queued:
        msg = f"{notices.KINDS[kind]} saved. No active tagged customers with WhatsApp after this node."
    if why:
        msg = f"{notices.KINDS[kind]} saved. {why}"
    return _redirect(BASE + "#notices", flash=msg, level="err" if why else "ok")


@router.post(BASE + "/notices/{notice_id}/close")
def network_notice_close(request: Request, notice_id: int, tell: str = Form(""),
                               fix_complaints: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        result = notices.close_notice(conn, notice_id, actor=_actor(request), tell_customers=bool(tell),
                                      fix_complaints=bool(fix_complaints))
        queued = conn.execute(
            "SELECT COUNT(*) FROM hw_notice_sends WHERE notice_id = ? AND stage = 'restored' "
            "AND status = 'pending'", (notice_id,)).fetchone()[0]
    if result["error"]:
        return _redirect(BASE + "#notices", flash=result["error"], level="err")
    why = notices.start_sending(notice_id, "restored") if queued else ""
    msg = "Marked as over."
    if queued:
        msg += f" Sending “service restored” to {queued} customer(s)."
    if result["fixed"]:
        msg += f" Closed {result['fixed']} complaint(s)."
    if why:
        msg += f" {why}"
    return _redirect(BASE + "#notices", flash=msg, level="err" if why else "ok")


@router.post(BASE + "/notices/{notice_id}/resume")
def network_notice_resume(request: Request, notice_id: int, stage: str = Form("notice")):
    if not _can_edit(request):
        return _forbidden()
    stage = "restored" if stage == "restored" else "notice"
    with transaction() as conn:
        conn.execute(
            "UPDATE hw_notice_sends SET status = 'pending', error = NULL "
            "WHERE notice_id = ? AND stage = ? AND status = 'failed'", (notice_id, stage))
    why = notices.start_sending(notice_id, stage)
    return _redirect(BASE + "#notices", flash=why or "Sending the remaining messages.",
                     level="err" if why else "ok")


@router.post(f"{BASE}/paths")
def network_add_paths(request: Request, paths: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        result = hw.apply_paths(conn, paths, actor=_actor(request))
        if result["created"]:
            log_activity(conn, "hw_nodes_added",
                         f"Hathway network: added {len(result['created'])} node(s): "
                         + ", ".join(result["created"][:10]), actor=_actor(request))
    msg = f"Added {len(result['created'])} node(s)."
    if result["created"]:
        msg += " " + ", ".join(result["created"][:8]) + "."
    if result["kept"]:
        msg += f" {len(set(result['kept']))} already existed."
    if result["errors"]:
        msg += " " + " ".join(result["errors"][:3])
    return _redirect(BASE, flash=msg, level="err" if result["errors"] and not result["created"] else "ok")


@router.post(BASE + "/nodes/{node_id}/edit")
def network_node_edit(request: Request, node_id: int, name: str = Form(""),
                            path_name: str = Form(""), parent_id: str = Form(""),
                            landmark: str = Form(""), notes: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    parent = int(parent_id) if parent_id.strip().isdigit() else None
    with transaction() as conn:
        err = hw.update_node(conn, node_id, name=name, path_name=path_name, parent_id=parent,
                             landmark=landmark, notes=notes)
    if err:
        return _redirect(_node_url(node_id), flash=err, level="err")
    return _redirect(_node_url(node_id), flash="Node saved.")


@router.post(BASE + "/nodes/{node_id}/delete")
def network_node_delete(request: Request, node_id: int):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        node = hw.get_node(conn, node_id)
        err = hw.delete_node(conn, node_id)
        if not err and node is not None:
            log_activity(conn, "hw_node_deleted", f"Hathway network: node “{node['name']}” deleted",
                         actor=_actor(request))
    if err:
        return _redirect(_node_url(node_id), flash=err, level="err")
    return _redirect(BASE, flash="Node deleted. Its customers are no longer placed on the map.")


@router.post(BASE + "/nodes/{node_id}/location")
def network_node_location(request: Request, node_id: int, lat: str = Form(""), lng: str = Form(""),
                                tap_id: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    coords = field.parse_coords(lat, lng)
    if coords is None:
        return _redirect(_node_url(node_id), flash="Could not read your location — allow location and try again.",
                         level="err")
    with transaction() as conn:
        if tap_id.strip().isdigit():
            hw.save_location(conn, "hw_taps", int(tap_id), *coords)
        else:
            hw.save_location(conn, "hw_nodes", node_id, *coords)
    return _redirect(_node_url(node_id), flash="Location saved.")


@router.post(BASE + "/nodes/{node_id}/taps")
def network_add_taps(request: Request, node_id: int, names: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        if hw.get_node(conn, node_id) is None:
            return _redirect(BASE, flash="Node not found.", level="err")
        added, skipped = hw.add_taps(conn, node_id, names)
    msg = f"Added {len(added)} tap(s)." + (f" Already there: {', '.join(skipped)}." if skipped else "")
    return _redirect(_node_url(node_id), flash=msg, level="ok" if added else "err")


@router.post(BASE + "/taps/{tap_id}/delete")
def network_tap_delete(request: Request, tap_id: int):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        node_id = hw.delete_tap(conn, tap_id)
    return _redirect(_node_url(node_id), flash="Tap deleted. Its customers stay on the node without a tap.")


@router.post(BASE + "/nodes/{node_id}/customers")
def network_assign(request: Request, node_id: int, who: str = Form(""), tap_id: str = Form("")):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        if hw.get_node(conn, node_id) is None:
            return _redirect(BASE, flash="Node not found.", level="err")
        tap = int(tap_id) if tap_id.strip().isdigit() else None
        result = hw.assign_many(conn, node_id, tap, who, actor=_actor(request))
    parts = []
    if result["placed"]:
        parts.append(f"Placed {len(result['placed'])}: {', '.join(result['placed'][:6])}.")
    if result["moved"]:
        parts.append("Moved: " + "; ".join(result["moved"][:4]) + ".")
    parts += result["errors"][:4]
    return _redirect(_node_url(node_id), flash=" ".join(parts) or "Nothing to add.",
                     level="ok" if result["placed"] else "err")


@router.post(BASE + "/customers/{connection_id}/remove")
def network_unassign(request: Request, connection_id: int):
    if not _can_edit(request):
        return _forbidden()
    with transaction() as conn:
        node_id = hw.unassign(conn, connection_id)
    return _redirect(_node_url(node_id), flash="Removed from the node.")


@router.get(BASE + "/network.xlsx")
def network_download(request: Request):
    if not _can_view(request):
        return _forbidden()
    with transaction() as conn:
        rows = hw.export_grid(conn)
    return Response(
        hw.grid_xlsx(rows),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="hathway_network.xlsx"'},
    )


@router.post(BASE + "/grid")
async def network_upload_grid(request: Request, file: UploadFile = File(...)):
    if not _can_edit(request):
        return _forbidden()
    data = await file.read()
    try:
        rows = hw.read_sheet(file.filename or "", data)
    except Exception:  # noqa: BLE001 - any unreadable upload
        return _redirect(BASE, flash="Could not read that file. Save it as .xlsx or .csv.", level="err")
    with transaction() as conn:
        result = hw.apply_grid(conn, rows, actor=_actor(request))
        if result["created"]:
            log_activity(conn, "hw_nodes_added",
                         f"Hathway network: {len(result['created'])} node(s) added from Excel",
                         actor=_actor(request))
    msg = f"Read {result['rows']} row(s): added {len(result['created'])} node(s)"
    if result["kept"]:
        msg += f", {len(result['kept'])} already there"
    msg += "."
    if result["errors"]:
        msg += f" {len(result['errors'])} problem(s): " + " ".join(result["errors"][:3])
    return _redirect(BASE, flash=msg, level="err" if result["errors"] and not result["created"] else "ok")


@router.post("/connections/{connection_id}/hw-tag")
def network_tag(request: Request, connection_id: int, node_id: str = Form(""),
                      tap: str = Form(""), lat: str = Form(""), lng: str = Form(""),
                      accuracy: str = Form("")):
    """Field agents tag a Hathway connection with its node and tap from the customer page."""
    actor = _actor(request)
    with transaction() as conn:
        row = conn.execute("SELECT customer_id FROM connections WHERE id = ?", (connection_id,)).fetchone()
        customer = repo.get_customer(conn, int(row["customer_id"])) if row else None
        if customer is None or not auth.customer_accessible(conn, request.state.agent, customer):
            return _forbidden("This customer is outside your access.")
        back = f"/customers/{customer['id']}#conn-{connection_id}"
        if not node_id.strip().isdigit():
            return _redirect(back, flash="Pick the node the customer is connected to.", level="err")
        err, label = hw.tag(conn, connection_id, int(node_id), tap, actor=actor)
        if err:
            return _redirect(back, flash=err, level="err")
        coords = field.parse_coords(lat, lng)
        if coords and customer["lat"] is None:
            conn.execute(
                "UPDATE customers SET lat = ?, lng = ?, geo_accuracy = ?, geo_at = ?, geo_by = ? WHERE id = ?",
                (coords[0], coords[1], field.parse_accuracy(accuracy), now_iso(), actor, customer["id"]),
            )
        log_activity(conn, "hw_tagged", f"Hathway network: tagged on {label}",
                     customer_id=int(customer["id"]), connection_id=connection_id, actor=actor)
    return _redirect(back, flash=f"Tagged on {label}.")


@router.post(BASE + "/import")
async def network_import(request: Request, file: UploadFile = File(...)):
    if not _can_edit(request):
        return _forbidden()
    data = await file.read()
    try:
        rows = hw.read_sheet(file.filename or "", data)
    except Exception:  # noqa: BLE001 - any unreadable upload
        return _redirect(BASE, flash="Could not read that file. Save it as .xlsx or .csv.", level="err")
    with transaction() as conn:
        result = hw.import_customers(conn, rows, actor=_actor(request))
        if result["placed"]:
            log_activity(conn, "hw_import", f"Hathway network: {result['placed']} customer(s) placed from CSV",
                         actor=_actor(request))
    msg = f"Placed {result['placed']} customer(s)"
    if result["new_taps"]:
        msg += f", created {result['new_taps']} tap(s)"
    msg += "."
    if result["errors"]:
        msg += f" {len(result['errors'])} row(s) skipped: " + " ".join(result["errors"][:3])
    return _redirect(BASE, flash=msg, level="ok" if result["placed"] else "err")
