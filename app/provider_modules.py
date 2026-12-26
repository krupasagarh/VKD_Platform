"""Which dealer providers this operator copy has turned on.

The catalog is shared. Each installation stores its own enabled set, so the
same GTPL, Hathway, or Railwire module can be switched on for any operator
who uses that provider. Existing customer rows are kept when a module is off.
"""
from __future__ import annotations

import sqlite3

from .db import connection, get_setting, set_setting
from .upstream.providers import PROVIDER_LABELS, PROVIDERS

SETTING_KEY = "enabled_providers"

MODULES: tuple[dict[str, str], ...] = (
    {
        "key": "railtel",
        "label": "Railtel / Railwire",
        "summary": "Broadband. Renew, status, wallet, online list, and subscriber sync.",
    },
    {
        "key": "hathway",
        "label": "Hathway",
        "summary": "Cable TV. Renew, status, retrack, activate, and deactivate.",
    },
    {
        "key": "gtpl",
        "label": "GTPL",
        "summary": "Cable TV on GTPL Saathi. Status, suspend, and reactivate. The same module works for any operator who uses GTPL.",
    },
    {
        "key": "iptv",
        "label": "ANT IPTV",
        "summary": "IPTV subscriptions. Renew, status, and subscribe.",
    },
    {
        "key": "ott",
        "label": "SmartPlay OTT",
        "summary": "OTT subscriptions. Renew, status, and subscriber sync.",
    },
)

# Longest prefixes first so /providers/online is not treated as the overview page.
_PATH_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("/settings/hathway-expiry", "hathway"),
    ("/hathway-network", "hathway"),
    ("/help/cable_tv_check", "hathway"),
    ("/providers/online", "railtel"),
    ("/railtel-online", "railtel"),
    ("/railtel-check", "railtel"),
    ("/help/railtel_check", "railtel"),
    ("/fin_analysis", "railtel"),
    ("/offline", "railtel"),
    ("/stbs", "hathway"),
    ("/iptv", "iptv"),
    ("/ott", "ott"),
    ("/providers/railtel", "railtel"),
    ("/providers/hathway", "hathway"),
    ("/providers/gtpl", "gtpl"),
    ("/providers/iptv", "iptv"),
    ("/providers/ott", "ott"),
)


def module_label(provider: str) -> str:
    key = (provider or "").strip().lower()
    for module in MODULES:
        if module["key"] == key:
            return module["label"]
    return PROVIDER_LABELS.get(key, key or "Provider")


def disabled_message(provider: str) -> str:
    return (
        f"{module_label(provider)} is not enabled for this operator. "
        "Turn it on in Settings → Providers."
    )


def parse_enabled(raw: str | None) -> tuple[str, ...]:
    text = (raw or "").strip()
    if not text:
        return PROVIDERS
    wanted = {part.strip().lower() for part in text.split(",") if part.strip()}
    return tuple(provider for provider in PROVIDERS if provider in wanted)


def _read_enabled(conn: sqlite3.Connection) -> tuple[str, ...]:
    return parse_enabled(get_setting(conn, SETTING_KEY, ""))


def enabled_providers(conn: sqlite3.Connection | None = None) -> tuple[str, ...]:
    if conn is not None:
        return _read_enabled(conn)
    with connection() as owned:
        return _read_enabled(owned)


def provider_enabled(provider: str, conn: sqlite3.Connection | None = None) -> bool:
    key = (provider or "").strip().lower()
    return key in enabled_providers(conn)


def providers_with_connections(conn: sqlite3.Connection) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT DISTINCT provider FROM connections WHERE provider IS NOT NULL AND provider != ''"
    ).fetchall()
    present = {(row["provider"] or "").strip().lower() for row in rows}
    return tuple(provider for provider in PROVIDERS if provider in present)


def filter_providers(conn: sqlite3.Connection | None = None) -> tuple[str, ...]:
    """Providers offered in list filters: enabled ones, plus any that still have records."""
    if conn is None:
        with connection() as owned:
            return filter_providers(owned)
    enabled = set(enabled_providers(conn))
    leftover = set(providers_with_connections(conn))
    return tuple(provider for provider in PROVIDERS if provider in enabled or provider in leftover)


def save_enabled_providers(conn: sqlite3.Connection, keys: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    wanted = {(key or "").strip().lower() for key in keys}
    enabled = tuple(provider for provider in PROVIDERS if provider in wanted)
    if not enabled:
        raise ValueError("Choose at least one provider.")
    set_setting(conn, SETTING_KEY, ",".join(enabled))
    drop_unused_disabled_packages(conn)
    return enabled


def drop_unused_disabled_packages(conn: sqlite3.Connection) -> int:
    """Remove unused plans that belong to a provider this operator does not use."""
    enabled = set(enabled_providers(conn))
    removed = 0
    rows = conn.execute("SELECT id, provider FROM packages").fetchall()
    for row in rows:
        provider = (row["provider"] or "").strip().lower()
        if provider in enabled:
            continue
        used = conn.execute(
            "SELECT 1 FROM connections WHERE package_id = ? LIMIT 1",
            (row["id"],),
        ).fetchone()
        if used:
            continue
        conn.execute("DELETE FROM packages WHERE id = ?", (row["id"],))
        removed += 1
    return removed


def blocked_provider_for_path(path: str) -> str | None:
    """Return the provider a URL belongs to when that module is switched off."""
    raw = path or ""
    if raw.startswith("/v2/"):
        raw = raw[3:] or "/"
    for prefix, provider in _PATH_PROVIDERS:
        if raw == prefix or raw.startswith(prefix + "/"):
            if not provider_enabled(provider):
                return provider
            return None
    return None
