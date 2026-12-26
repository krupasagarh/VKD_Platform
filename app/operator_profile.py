"""Branding for the running platform copy.

VK Digital keeps its own name, logo, and town. A separately created operator
copy reads its network name, phone, and logo from that operator's folder.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .config import PROJECT_DIR, is_demo_instance

VK_BRAND = "VK Digital"
VK_PLACE = "Tiptur"
VK_LOGO = "/static/logo-wordmark.png?v=2"
VK_PRINT_LOGO = "/static/brand/vk-digital.png"
VK_ICON = "/static/favicon.png?v=1"
VK_TAGLINE = "Cable TV & Broadband · Tiptur"


def operator_dir() -> Path | None:
    raw = (os.getenv("VK_PLATFORM_OPERATOR_DIR") or "").strip()
    if not raw:
        return None
    return Path(raw)


def is_operator_instance() -> bool:
    return operator_dir() is not None


def can_create_operators() -> bool:
    """Only the VK Digital office copy may create another operator platform."""
    return not is_operator_instance() and not is_demo_instance()


def profile_path(root: Path | None = None) -> Path | None:
    folder = root or operator_dir()
    if folder is None:
        return None
    return folder / "profile.json"


def load_profile(root: Path | None = None) -> dict:
    path = profile_path(root)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def brand_name() -> str:
    if not is_operator_instance():
        return VK_BRAND
    name = str(load_profile().get("network_name") or "").strip()
    return name or "Operator"


def brand_place() -> str:
    if not is_operator_instance():
        return VK_PLACE
    return str(load_profile().get("place") or "").strip()


def brand_phone() -> str:
    if not is_operator_instance():
        return ""
    return str(load_profile().get("phone") or "").strip()


def brand_tagline() -> str:
    if not is_operator_instance():
        return VK_TAGLINE
    place = brand_place()
    return f"Operations platform · {place}" if place else "Operations platform"


def brand_logo_url() -> str:
    if is_operator_instance() and (operator_dir() / "logo.png").is_file():
        return "/brand/logo"
    return VK_LOGO


def brand_print_logo_url() -> str:
    if is_operator_instance() and (operator_dir() / "logo.png").is_file():
        return "/brand/logo"
    return VK_PRINT_LOGO


def brand_icon_url() -> str:
    if is_operator_instance() and (operator_dir() / "icon.png").is_file():
        return "/brand/icon"
    return VK_ICON


def default_town() -> str:
    return "" if is_operator_instance() else VK_PLACE


def default_pincode() -> str:
    return "" if is_operator_instance() else "572201"


def brand_copy(text: str) -> str:
    """Swap VK Digital wording on an operator copy. Live VK text stays as written."""
    if not is_operator_instance() or not text:
        return text
    name = brand_name()
    out = text.replace("VK DIGITAL", name.upper()).replace("VK Digital", name)
    place = brand_place()
    if place:
        out = out.replace("Tiptur", place)
    else:
        out = out.replace(" in Tiptur", "").replace(" · Tiptur", "")
    return out


def operators_root() -> Path:
    return PROJECT_DIR / "operators"
