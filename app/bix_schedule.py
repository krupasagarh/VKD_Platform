"""Scheduled Bix history extract + import (runs inside the platform worker thread)."""
from __future__ import annotations

import logging
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path

from .config import WORKSPACE_DIR, settings
from .db import get_setting, log_activity, set_setting, transaction
from .money import now_iso

log = logging.getLogger("vk_platform.bix_schedule")

_extract_lock = threading.Lock()
_extract_job: dict = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "ok": None,
    "message": "",
}

BIX_HISTORY_SCHEDULE_DEFAULTS = {
    "bix_history_schedule_enabled": "0",
    "bix_history_schedule_hour": "4",
    "bix_history_auto_extract": "0",
    "bix_history_last_run_date": "",
    "bix_history_last_archive_mtime": "0",
}


def history_schedule(conn: sqlite3.Connection) -> dict:
    out = {}
    for key, default in BIX_HISTORY_SCHEDULE_DEFAULTS.items():
        out[key] = get_setting(conn, key, default) or default
    return out


def save_history_schedule(conn: sqlite3.Connection, values: dict) -> None:
    for key in BIX_HISTORY_SCHEDULE_DEFAULTS:
        if key in values:
            set_setting(conn, key, str(values[key]))


def _archive_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime if path.is_file() else 0.0
    except OSError:
        return 0.0


def extract_job_status() -> dict:
    return dict(_extract_job)


def start_history_extract(*, actor: str) -> dict:
    """Start extract+import in a background thread (Playwright cannot run in FastAPI)."""
    if not _extract_lock.acquire(blocking=False):
        return {
            "ok": True,
            "started": False,
            "running": True,
            "message": "Bix extract is already running. Refresh this page in a few minutes.",
        }

    _extract_job.update(
        running=True,
        started_at=now_iso(),
        finished_at="",
        ok=None,
        message="Extracting from Bix…",
    )

    def work() -> None:
        try:
            summary = run_history_sync(actor=actor, force_extract=True)
            ext = summary.get("extract") or {}
            if not ext.get("ok"):
                _extract_job.update(ok=False, message=ext.get("error") or "Extract failed")
                return
            imp = summary.get("import") or {}
            msg = (
                f"Extracted {ext.get('customers', 0)} customer(s), "
                f"{ext.get('new_rows', 0)} new Bix row(s)"
            )
            if imp and not imp.get("skipped"):
                msg += f" · imported {imp.get('txns_new', 0)} on this app"
            elif imp and imp.get("skipped"):
                msg += " · platform copy already up to date"
            _extract_job.update(ok=True, message=msg)
        except Exception as exc:  # noqa: BLE001
            log.exception("Bix extract job failed")
            _extract_job.update(ok=False, message=str(exc))
        finally:
            _extract_job["running"] = False
            _extract_job["finished_at"] = now_iso()
            _extract_lock.release()

    try:
        threading.Thread(target=work, name="bix-history-extract", daemon=True).start()
    except Exception:
        _extract_lock.release()
        raise
    return {
        "ok": True,
        "started": True,
        "running": True,
        "message": "Bix extract started. This takes a few minutes — refresh this page.",
    }


def _run_server_extract() -> dict:
    """Pull balance history from Bix — Playwright login, cookies only if Playwright is missing."""
    extract_dir = WORKSPACE_DIR / "bix42_export"
    if str(extract_dir) not in sys.path:
        sys.path.insert(0, str(extract_dir))

    playwright_script = extract_dir / "playwright_extract.py"
    if playwright_script.is_file():
        try:
            import playwright_extract  # type: ignore

            result = playwright_extract.run_extract_playwright(headless=True)
            if result.get("ok"):
                return result
            error = result.get("error") or "Bix login failed"
            log.warning("Playwright Bix extract: %s", error)
            return {"ok": False, "error": error}
        except ImportError:
            log.info("Playwright not installed — using cookies.json extract if available")
        except Exception as exc:  # noqa: BLE001
            log.exception("Playwright Bix extract failed")
            return {"ok": False, "error": f"Bix extract failed: {exc}"}

    script = extract_dir / "server_extractor.py"
    if not script.is_file():
        return {"ok": False, "error": f"Missing {script}"}
    cookies = extract_dir / "cookies.json"
    if not cookies.is_file():
        return {
            "ok": False,
            "error": (
                "Bix extract failed — add BIX_MOBILE and BIX_PASSWORD to .env "
                "(or bix42_export/bix_login.env)"
            ),
        }
    try:
        import server_extractor  # type: ignore

        return server_extractor.run_extract()
    except Exception as exc:  # noqa: BLE001
        log.exception("Bix server extract failed")
        return {"ok": False, "error": str(exc)}


def _import_if_changed(conn: sqlite3.Connection, *, actor: str) -> dict | None:
    from . import bix_history

    path = bix_history.default_archive_path()
    if not path.is_file():
        return None
    mtime = _archive_mtime(path)
    last = get_setting(conn, "bix_history_last_archive_mtime", "0") or "0"
    try:
        if float(last) >= mtime:
            return {"skipped": True, "reason": "archive unchanged"}
    except ValueError:
        pass
    summary = bix_history.import_archive(conn, path, actor=actor)
    set_setting(conn, "bix_history_last_archive_mtime", str(mtime))
    return summary


def run_history_sync(*, actor: str = "scheduler", force_extract: bool = False) -> dict:
    """Extract (optional) then import Bix history into the platform."""
    result: dict = {"extract": None, "import": None}
    with transaction() as conn:
        sched = history_schedule(conn)
        want_extract = force_extract or sched.get("bix_history_auto_extract") in (
            "1", "true", "yes", "on",
        )
    if want_extract:
        result["extract"] = _run_server_extract()
        if result["extract"] and not result["extract"].get("ok"):
            return result
    with transaction() as conn:
        result["import"] = _import_if_changed(conn, actor=actor)
    if result["import"] and not result["import"].get("skipped"):
        imp = result["import"]
        log.info(
            "Bix history import: %s new row(s), %s matched",
            imp.get("txns_new"),
            imp.get("matched"),
        )
    return result


def run_scheduled_bix_history() -> None:
    """Once per day at the configured hour — optional extract, then import if archive grew."""
    now = datetime.now()
    with transaction() as conn:
        sched = history_schedule(conn)
        if sched["bix_history_schedule_enabled"] not in ("1", "true", "yes", "on"):
            return
        try:
            hour = int(sched["bix_history_schedule_hour"])
        except ValueError:
            hour = 4
        today_str = now.strftime("%Y-%m-%d")
        if now.hour != hour or sched["bix_history_last_run_date"] == today_str:
            return
        set_setting(conn, "bix_history_last_run_date", today_str)

    summary = run_history_sync(actor="scheduler")
    parts = []
    ext = summary.get("extract") or {}
    if ext:
        if ext.get("ok"):
            parts.append(
                f"extracted {ext.get('customers', 0)} customer(s), "
                f"{ext.get('new_rows', 0)} new row(s)"
            )
        else:
            parts.append(f"extract skipped: {ext.get('error', 'failed')}")
    imp = summary.get("import") or {}
    if imp.get("skipped"):
        parts.append("import unchanged")
    elif imp:
        parts.append(
            f"imported {imp.get('txns_new', 0)} new row(s), "
            f"{imp.get('matched', 0)} matched"
        )
    message = "Bix history schedule — " + ("; ".join(parts) if parts else "nothing to do")
    with transaction() as conn:
        log_activity(conn, "bix_history_schedule", message, actor="scheduler")
