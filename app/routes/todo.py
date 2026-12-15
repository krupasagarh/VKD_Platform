"""Admin-only ToDo tracker pages."""
from __future__ import annotations

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from .. import auth, todo
from ..db import connection, is_fetch_request, log_activity, transaction
from .pages import _forbidden, _redirect, _render

router = APIRouter()


def _admin(request: Request):
    if not auth.is_admin(request.state.agent):
        return _forbidden("ToDo tracker is only for an admin.")
    return None


def _actor(request: Request) -> str:
    agent = request.state.agent or {}
    return (agent.get("name") or agent.get("username") or "").strip()


def _scope(request: Request) -> tuple[str, bool]:
    agent = request.state.agent
    return (auth.agent_provider_scope(agent) or "", bool(auth.collector_id_for(agent)))


def _ids(raw: str) -> list[int]:
    out: list[int] = []
    for part in (raw or "").replace(" ", "").split(","):
        if part.isdigit():
            cid = int(part)
            if cid not in out:
                out.append(cid)
    return out


def _ok(dest: str = "/v2/todo") -> RedirectResponse | JSONResponse:
    if is_fetch_request():
        return JSONResponse({"ok": True, "redirect": dest})
    return _redirect(dest)


def _err(message: str) -> RedirectResponse | JSONResponse:
    if is_fetch_request():
        return JSONResponse({"ok": False, "error": message}, status_code=400)
    return _redirect("/v2/todo", flash=message, level="err")


@router.get("/todo")
def todo_classic_redirect(request: Request):
    denied = _admin(request)
    if denied:
        return denied
    return RedirectResponse("/v2/todo", status_code=303)


@router.get("/v2/todo", response_class=HTMLResponse)
def todo_page(request: Request):
    denied = _admin(request)
    if denied:
        return denied
    view = (request.query_params.get("view") or "open").strip().lower()
    with connection() as conn:
        data = todo.board(conn, view=view)
    return _render(
        request,
        "v2/todo.html",
        active="todo",
        board=data,
        view=data["view"],
        priorities=todo.PRIORITIES,
        priority_labels=todo.PRIORITY_LABELS,
    )


@router.get("/v2/todo/customers")
def todo_customer_search(request: Request):
    denied = _admin(request)
    if denied:
        return JSONResponse({"customers": []}, status_code=403)
    q = (request.query_params.get("q") or "").strip()
    text = (request.query_params.get("text") or "").strip()
    scope, hide = _scope(request)
    with connection() as conn:
        match = None
        customers = []
        if text:
            match = todo.match_customers_in_text(
                conn, text, agent_scope=scope, hide_owner=hide
            )
            customers = (match or {}).get("customers") or []
        elif q:
            customers = todo.search_customers(
                conn, q, agent_scope=scope, hide_owner=hide
            )
    return JSONResponse(
        {
            "ok": True,
            "token": (match or {}).get("token") or "",
            "customers": customers,
        }
    )


@router.post("/v2/todo")
def todo_add(
    request: Request,
    title: str = Form(""),
    group_id: str = Form(""),
    priority: str = Form("normal"),
    eta_date: str = Form(""),
    customer_ids: str = Form(""),
):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            todo_id = todo.add_todo(
                conn,
                title=title,
                group_id=int(group_id) if str(group_id).strip().isdigit() else None,
                priority=priority,
                eta_date=eta_date,
                customer_ids=_ids(customer_ids),
                created_by=_actor(request),
            )
            log_activity(conn, "todo_added", f"ToDo: {(title or '').strip()[:80]}", actor=_actor(request))
    except ValueError as exc:
        return _err(str(exc))
    return _ok("/v2/todo")


@router.post("/v2/todo/groups")
def todo_add_group(request: Request, name: str = Form("")):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            todo.add_group(conn, name)
            log_activity(conn, "todo_group", f"ToDo group: {(name or '').strip()}", actor=_actor(request))
    except ValueError as exc:
        return _err(str(exc))
    return _ok()


@router.post("/v2/todo/groups/{group_id}")
def todo_rename_group(request: Request, group_id: int, name: str = Form("")):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            todo.rename_group(conn, group_id, name)
    except ValueError as exc:
        return _err(str(exc))
    return _ok()


@router.post("/v2/todo/groups/{group_id}/delete")
def todo_delete_group(request: Request, group_id: int):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            todo.delete_group(conn, group_id)
    except ValueError as exc:
        return _err(str(exc))
    return _ok()


@router.post("/v2/todo/reorder")
async def todo_reorder(request: Request):
    denied = _admin(request)
    if denied:
        return denied
    form = await request.form()
    group_id = str(form.get("group_id") or "")
    ids = _ids(str(form.get("ids") or ""))
    if not group_id.isdigit():
        return _err("Unknown group.")
    try:
        with transaction() as conn:
            todo.reorder(conn, int(group_id), ids)
    except ValueError as exc:
        return _err(str(exc))
    return _ok()


@router.post("/v2/todo/{todo_id}")
def todo_update(
    request: Request,
    todo_id: int,
    title: str = Form(None),
    priority: str = Form(None),
    eta_date: str = Form(None),
    group_id: str = Form(None),
):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            gid = int(group_id) if group_id and str(group_id).isdigit() else None
            todo.update_todo(
                conn,
                todo_id,
                title=title,
                priority=priority,
                eta_date=eta_date,
                group_id=gid,
            )
    except ValueError as exc:
        return _err(str(exc))
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/move")
def todo_move(
    request: Request,
    todo_id: int,
    group_id: str = Form(""),
    direction: str = Form(""),
):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            todo.move_todo(
                conn,
                todo_id,
                group_id=int(group_id) if str(group_id).strip().isdigit() else None,
                direction=(direction or "").strip().lower(),
            )
    except ValueError as exc:
        return _err(str(exc))
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/done")
def todo_done(request: Request, todo_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with transaction() as conn:
        todo.set_done(conn, todo_id, True)
        log_activity(conn, "todo_done", f"ToDo done #{todo_id}", actor=_actor(request))
    return _ok()


@router.post("/v2/todo/{todo_id}/reopen")
def todo_reopen(request: Request, todo_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with transaction() as conn:
        todo.set_done(conn, todo_id, False)
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/delete")
def todo_delete(request: Request, todo_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with transaction() as conn:
        todo.delete_todo(conn, todo_id)
        log_activity(conn, "todo_deleted", f"ToDo deleted #{todo_id}", actor=_actor(request))
    return _ok()


@router.post("/v2/todo/{todo_id}/comment")
def todo_comment(request: Request, todo_id: int, body: str = Form("")):
    denied = _admin(request)
    if denied:
        return denied
    try:
        with transaction() as conn:
            todo.add_comment(conn, todo_id, body, _actor(request))
    except ValueError as exc:
        return _err(str(exc))
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/comments/{comment_id}/delete")
def todo_comment_delete(request: Request, todo_id: int, comment_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with transaction() as conn:
        todo.delete_comment(conn, comment_id)
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/customers")
def todo_tag_customer(request: Request, todo_id: int, customer_id: str = Form("")):
    denied = _admin(request)
    if denied:
        return denied
    if not str(customer_id).strip().isdigit():
        return _err("Pick a customer.")
    try:
        with transaction() as conn:
            todo.add_customer(conn, todo_id, int(customer_id))
    except ValueError as exc:
        return _err(str(exc))
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/customers/{customer_id}/remove")
def todo_untag_customer(request: Request, todo_id: int, customer_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with transaction() as conn:
        todo.remove_customer(conn, todo_id, customer_id)
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.post("/v2/todo/{todo_id}/files")
async def todo_upload_file(
    request: Request,
    todo_id: int,
    file: UploadFile = File(...),
):
    denied = _admin(request)
    if denied:
        return denied
    raw = await file.read()
    try:
        with transaction() as conn:
            saved = todo.add_file(
                conn,
                todo_id,
                original_name=file.filename or "file",
                data=raw,
                content_type=file.content_type or "",
                created_by=_actor(request),
            )
            log_activity(
                conn,
                "todo_file",
                f"ToDo file #{todo_id}: {saved.get('original_name') or 'file'}",
                actor=_actor(request),
            )
    except ValueError as exc:
        return _err(str(exc))
    return _ok(f"/v2/todo#todo-{todo_id}")


@router.get("/v2/todo/{todo_id}/files/{file_id}")
def todo_download_file(request: Request, todo_id: int, file_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with connection() as conn:
        row = todo.get_file(conn, todo_id, file_id)
    if row is None:
        return _err("File not found.")
    path = todo.file_path(row)
    if not path.exists():
        return _err("File not found.")
    name = row.get("original_name") or path.name
    ctype = (row.get("content_type") or "").strip() or "application/octet-stream"
    inline = ctype.startswith("image/")
    return FileResponse(
        path,
        media_type=ctype,
        filename=name,
        content_disposition_type="inline" if inline else "attachment",
    )


@router.post("/v2/todo/{todo_id}/files/{file_id}/delete")
def todo_delete_file(request: Request, todo_id: int, file_id: int):
    denied = _admin(request)
    if denied:
        return denied
    with transaction() as conn:
        todo.delete_file(conn, todo_id, file_id)
    return _ok(f"/v2/todo#todo-{todo_id}")
