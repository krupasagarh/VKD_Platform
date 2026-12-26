"""Start one operator platform created for another LCO.

    python run_operator.py network-slug

This copy uses that operator's database, logo, and login. It does not use
VK Digital data, VK Digital portal passwords, or port 8800.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
LIVE_PORT = 8800
DEMO_PORT = 8801


def _apply_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ[key.strip()] = value.strip()


def _prepare(slug: str) -> Path:
    folder = PROJECT_DIR / "operators" / slug
    profile = folder / "profile.json"
    if not profile.is_file():
        print(f"Operator folder missing: {folder}")
        sys.exit(1)

    # Blank parent credentials before config imports workspace .env.
    for key in (
        "GTPL_USER",
        "GTPL_USER_ID",
        "GTPL_PASS",
        "GTPL_PASSWORD",
        "GTPL_ACCOUNT_ID",
        "GTPL_PORTAL_URL",
        "GTPL_ALLOW_LIVE_LOGIN",
        "HATHWAY_USER",
        "HATHWAY_PASS",
        "HATHWAY_ACCOUNTS_FILE",
        "RAILWIRE_USER",
        "RAILWIRE_PASS",
        "RAILWIRE_ACCOUNTS_FILE",
        "SMARTPLAY_USER",
        "SMARTPLAY_PASS",
        "ANT_IPTV_PHONE",
        "VK_PLATFORM_IPTV_PHONE",
        "VK_PLATFORM_IPTV_ACCOUNT",
        "VK_PLATFORM_RAILTEL_ACCOUNT",
        "VK_PLATFORM_HATHWAY_ACCOUNT",
        "VK_PLATFORM_UPI_VPA",
        "COMPLAINT_WHATSAPP_GROUP",
        "RAILTEL_INVOICE_WHATSAPP_TEST",
    ):
        os.environ[key] = ""

    os.environ["VK_PLATFORM_OPERATOR_DIR"] = str(folder)
    os.environ["VK_PLATFORM_ENV_FILE"] = str(folder / ".env")
    os.environ["VK_PLATFORM_DATA_DIR"] = str(folder / "data")
    os.environ["VK_PLATFORM_DB"] = str(folder / "data" / "platform.db")
    os.environ["VK_BIX_HISTORY_DB"] = str(folder / "data" / "bix_history.db")
    os.environ["VK_PLATFORM_UPSTREAM_MODE"] = "simulate"
    os.environ["WHATSAPP_WEB_AUTO_SEND"] = "0"
    _apply_env_file(folder / ".env")
    return folder


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python run_operator.py <operator-slug>")
        sys.exit(1)
    slug = sys.argv[1].strip()
    folder = _prepare(slug)
    if str(PROJECT_DIR) not in sys.path:
        sys.path.insert(0, str(PROJECT_DIR))

    import uvicorn

    from app.config import settings
    from app.operator_profile import brand_name

    if settings.port in {LIVE_PORT, DEMO_PORT}:
        print("Error: operator platform cannot use port 8800 or 8801.")
        sys.exit(1)
    if settings.db_path.resolve() == (PROJECT_DIR / "data" / "vk_platform.db").resolve():
        print("Error: operator platform refused the VK Digital database.")
        sys.exit(1)

    print("=" * 56)
    print(f"{brand_name()}  (separate from VK Digital)")
    print(f"  Port    : {settings.port}")
    from app.operator_instances import operator_urls

    urls = operator_urls(settings.port)
    print(f"  Desktop : {urls['local']}/")
    print(f"  Mobile  : {(urls['phone'] or urls['local'])}/v2/")
    print(f"  Folder  : {folder}")
    print(f"  Mode    : {settings.upstream_mode}")
    print("=" * 56)
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)


if __name__ == "__main__":
    main()
