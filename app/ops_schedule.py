"""Daily office jobs. Morning Railtel offline scan only.

Expiry WhatsApp is a tap-to-send list (see expiry_reminders) — not auto-blast —
until a WhatsApp Business number is in use.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime

from .db import get_setting, log_activity, set_setting, transaction
from .money import today

log = logging.getLogger("vk_platform.ops_schedule")

_POLL_SECONDS = 60
_SCAN_HOUR_FROM, _SCAN_HOUR_TO = 8, 12

_scheduler_thread: threading.Thread | None = None
_stop_event = threading.Event()


def _today() -> str:
    return today().strftime("%Y-%m-%d")


def maybe_morning_scan() -> bool:
    """Start one /offline scan if none has run yet today. Returns True if started."""
    hour = datetime.now().hour
    if hour < _SCAN_HOUR_FROM or hour >= _SCAN_HOUR_TO:
        return False
    day = _today()
    from . import offline_analyzer

    with transaction() as conn:
        current = offline_analyzer.latest_scan(conn)
        if current and current.get("running"):
            return False
        created = str((current or {}).get("created_at") or "")[:10]
        if created == day:
            return False
        last = (get_setting(conn, "morning_offline_scan_on", "") or "").strip()
        if last == day:
            return False
        scan_id, err = offline_analyzer.start_scan(conn, actor="morning-scan")
        if err:
            log.info("Morning offline scan skipped: %s", err)
            return False
        set_setting(conn, "morning_offline_scan_on", day)
        log_activity(
            conn,
            "offline_scan",
            "Morning offline scan started",
            actor="morning-scan",
        )
    log.info("Morning offline scan started id=%s", scan_id)
    return True


def _loop() -> None:
    log.info(
        "Ops scheduler started (offline scan %s–%s, every %ss)",
        _SCAN_HOUR_FROM,
        _SCAN_HOUR_TO,
        _POLL_SECONDS,
    )
    _stop_event.wait(20)
    while not _stop_event.is_set():
        try:
            maybe_morning_scan()
        except Exception:
            log.exception("Morning offline scan failed")
        _stop_event.wait(_POLL_SECONDS)
    log.info("Ops scheduler stopped")


def start_scheduler() -> None:
    global _scheduler_thread
    if _scheduler_thread and _scheduler_thread.is_alive():
        return
    _stop_event.clear()
    _scheduler_thread = threading.Thread(target=_loop, name="ops-schedule", daemon=True)
    _scheduler_thread.start()


def stop_scheduler() -> None:
    _stop_event.set()
    thread = _scheduler_thread
    if thread and thread.is_alive():
        thread.join(timeout=5)
