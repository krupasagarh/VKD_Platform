"""Cached GTPL Change Order package list.

The portal list is usually static. The platform reads it from Change Order and
reuses that list for about a month. A package change still selects the plan on
the live Change Order page for that STB.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from .db import get_setting, set_setting
from .money import now_iso

CACHE_KEY = "gtpl_change_packages"
MAX_AGE = timedelta(days=30)

LANGUAGES = (
    "KANNADA",
    "TAMIL",
    "TELUGU",
    "MALAYALAM",
    "MARATHI",
    "HINDI",
    "GUJARATI",
    "BANGLA",
    "ASSAMESE",
    "BIHAR / JHARKHAND",
)


def language_for_plan(plan_name: str) -> str:
    upper = (plan_name or "").upper()
    for language in LANGUAGES:
        if language in upper:
            return language
    return "KANNADA"


def load_catalog(conn) -> dict:
    raw = get_setting(conn, CACHE_KEY, "")
    if not raw:
        return {"read_at": "", "language": "", "packages": []}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"read_at": "", "language": "", "packages": []}
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        packages = []
    clean = []
    for item in packages:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        if code and name:
            clean.append(
                {
                    "code": code,
                    "name": name,
                    "package_type": str(item.get("package_type") or "GTPL PACKAGE"),
                }
            )
    return {
        "read_at": str(data.get("read_at") or ""),
        "language": str(data.get("language") or ""),
        "packages": clean,
    }


def catalog_stale(catalog: dict) -> bool:
    if not catalog.get("packages"):
        return True
    stamp = str(catalog.get("read_at") or "")
    try:
        read_at = datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    return datetime.now() - read_at > MAX_AGE


def save_catalog(conn, *, language: str, packages: list[dict]) -> None:
    set_setting(
        conn,
        CACHE_KEY,
        json.dumps(
            {
                "read_at": now_iso(),
                "language": language,
                "packages": packages,
            }
        ),
    )


def package_by_code(catalog: dict, code: str) -> dict | None:
    wanted = (code or "").strip()
    for item in catalog.get("packages") or []:
        if item.get("code") == wanted:
            return item
    return None
