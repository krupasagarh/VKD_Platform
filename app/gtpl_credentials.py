"""GTPL dealer login for whichever operator has the GTPL module enabled.

Credentials stay in this installation's own .env. The password is never
returned to templates. The GTPL portal captcha is read automatically at
login with the same local OCR method Hathway uses.
"""
from __future__ import annotations

import os
from pathlib import Path

from .config import WORKSPACE_DIR


def credentials_env_path() -> Path:
    """VK Digital writes the workspace .env. An operator copy writes its own file."""
    override = (os.getenv("VK_PLATFORM_ENV_FILE") or "").strip()
    if override:
        return Path(override)
    operator_dir = (os.getenv("VK_PLATFORM_OPERATOR_DIR") or "").strip()
    if operator_dir:
        return Path(operator_dir) / ".env"
    return WORKSPACE_DIR / ".env"


ENV_PATH = credentials_env_path()

_USER_KEYS = ("GTPL_USER", "GTPL_USER_ID")
_PASS_KEYS = ("GTPL_PASS", "GTPL_PASSWORD")


def _first_env(*keys: str) -> str:
    for key in keys:
        value = (os.getenv(key) or "").strip()
        if value:
            return value
    return ""


def gtpl_login_view() -> dict:
    """Public GTPL login fields for the Providers page. Password is omitted."""
    user = _first_env(*_USER_KEYS)
    password_set = bool(_first_env(*_PASS_KEYS))
    portal_url = _first_env("GTPL_PORTAL_URL") or "https://www.gtplsaathi.com/"
    account_id = _first_env("GTPL_ACCOUNT_ID")
    return {
        "portal_url": portal_url,
        "username": user,
        "password_set": password_set,
        "account_id": account_id,
        "captcha_required": False,
        "live_login_enabled": True,
    }


def _upsert_env(path: Path, updates: dict[str, str]) -> None:
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    missing = [key for key in updates if key not in seen]
    if missing:
        if out and out[-1] != "":
            out.append("")
        out.append("# GTPL dealer login. Password is not shown in the UI.")
        for key in missing:
            out.append(f"{key}={updates[key]}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def save_gtpl_login(
    *,
    portal_url: str,
    username: str,
    password: str,
    account_id: str,
) -> None:
    """Save GTPL login fields. A blank password keeps the password already stored."""
    portal_url = (portal_url or "").strip() or "https://www.gtplsaathi.com/"
    username = (username or "").strip()
    password = password or ""
    account_id = (account_id or "").strip()
    if not username:
        raise ValueError("GTPL username is required.")

    updates = {
        "GTPL_PORTAL_URL": portal_url,
        "GTPL_USER": username,
        "GTPL_USER_ID": username,
        "GTPL_ACCOUNT_ID": account_id,
        "GTPL_CAPTCHA_REQUIRED": "1",
        "GTPL_ALLOW_LIVE_LOGIN": "1",
    }
    if password.strip():
        updates["GTPL_PASS"] = password.strip()
        updates["GTPL_PASSWORD"] = password.strip()
    elif not _first_env(*_PASS_KEYS):
        raise ValueError("GTPL password is required.")

    path = credentials_env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _upsert_env(path, updates)
    for key, value in updates.items():
        os.environ[key] = value
