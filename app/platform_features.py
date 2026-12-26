"""Which platform features an operator copy may use.

VK Digital keeps every feature on. A separately created operator stores its
own enabled set. A missing setting means every feature is on, so an older
copy keeps working until someone changes the list. Features can be switched
on or off when the operator is created, and again later.
"""
from __future__ import annotations

import json
import sqlite3

from .db import connection, get_setting, set_setting
from .operator_profile import is_operator_instance, load_profile, operator_dir, profile_path

SETTING_KEY = "enabled_features"
CATALOG_VERSION = 2

# legacy is the old bundled switch. A saved list from the first catalog keeps
# that child on only when the old switch was on. No legacy means the screen
# was previously always available, so an old saved list leaves it on.
FEATURES: tuple[dict[str, str], ...] = (
    {"key": "dashboard", "group": "Core", "label": "Dashboard", "summary": "Home totals, expiry, and daily work."},
    {"key": "customers", "group": "Core", "label": "Customers", "summary": "Customer list, customer page, and new customer."},
    {"key": "plans", "group": "Core", "label": "Plans", "summary": "Package catalog and customer plan changes."},
    {"key": "agents", "group": "Core", "label": "Agents", "summary": "Staff logins and access."},
    {"key": "collection", "group": "Money", "label": "Collection", "summary": "Record customer payments, receipts, dues, and payment follow-up."},
    {"key": "cash_collection", "group": "Money", "label": "Cash collection", "summary": "Field cash collection by customer name or phone."},
    {"key": "customer_pay", "group": "Money", "label": "Customer QR pay", "summary": "Customer UPI / QR pay links and the pending-pay screen."},
    {"key": "settlements", "group": "Money", "label": "Settlements", "summary": "Cash and UPI handover, expenses, and settlement proofs."},
    {"key": "bills", "group": "Money", "label": "Bills", "summary": "Bill ledger, bill checker, and printed bills."},
    {"key": "unpaid_renewals", "group": "Money", "label": "Unpaid renewals", "summary": "Renewed connections that are still unpaid.", "legacy": "collection"},
    {"key": "advance", "group": "Money", "label": "Advance paid", "summary": "Expired connections with credit, and early Hathway renewals.", "legacy": "collection"},
    {"key": "expiry", "group": "Renewals", "label": "Expiry and renewals", "summary": "Expiring today, expired follow-up, and renewal lists."},
    {"key": "free_renewals", "group": "Renewals", "label": "Free renewals", "summary": "Renewals done without a charge."},
    {"key": "connection_check", "group": "Portal", "label": "Quick connection check", "summary": "Check status on one connection or every connection of a customer.", "legacy": "portal"},
    {"key": "portal", "group": "Portal", "label": "Portal activation / deactivation", "summary": "Renew, activate, deactivate, retrack, and package change."},
    {"key": "providers", "group": "Portal", "label": "Provider accounts", "summary": "Dealer wallet, subscriber sync, and provider account jobs.", "legacy": "portal"},
    {"key": "railtel_check", "group": "Railtel", "label": "Railtel status check", "summary": "Look up a Railtel phone or ID and see if it is online.", "legacy": "portal"},
    {"key": "railtel_online", "group": "Railtel", "label": "Railtel online list", "summary": "Live Railtel sessions, name, and duration.", "legacy": "portal"},
    {"key": "offline_ai", "group": "Railtel", "label": "Offline AI analyzer", "summary": "Who is offline and why.", "legacy": "portal"},
    {"key": "line_help", "group": "Diagnostics", "label": "Line and STB helpers", "summary": "Customer help pages for Railtel line and Hathway STB checks.", "legacy": "complaints"},
    {"key": "hathway_stbs", "group": "Hathway", "label": "Hathway STBs", "summary": "STB list, mapping, and unmapped boxes."},
    {"key": "stb_lookup", "group": "Hathway", "label": "STB lookup", "summary": "Find a Hathway box by STB number."},
    {"key": "hathway_expiry", "group": "Hathway", "label": "Hathway expiry report", "summary": "Plan expiry sheet and Hathway expiry upload."},
    {"key": "hathway_network", "group": "Hathway", "label": "Hathway network", "summary": "Nodes, taps, and customers on the Hathway network.", "legacy": "complaints"},
    {"key": "iptv", "group": "Other providers", "label": "ANT IPTV", "summary": "IPTV subscriber list, status, and subscribe."},
    {"key": "ott", "group": "Other providers", "label": "SmartPlay OTT", "summary": "OTT subscriber list, sync, and subscribe."},
    {"key": "complaints", "group": "Network and service", "label": "Complaint management", "summary": "Log complaints, assign agents, and mark them fixed."},
    {"key": "cable_lines", "group": "Network and service", "label": "Cable lines", "summary": "Cable line map, points, and line refresh.", "legacy": "complaints"},
    {"key": "whatsapp", "group": "Outreach", "label": "WhatsApp messages", "summary": "Customer WhatsApp messages and templates."},
    {"key": "wa_confirm", "group": "Outreach", "label": "WhatsApp confirmation", "summary": "Collect and renew confirmations waiting to send.", "legacy": "whatsapp"},
    {"key": "expiry_reminders", "group": "Outreach", "label": "Expiry reminders", "summary": "Tonight, 1 day, and 2 day expiry reminders.", "legacy": "whatsapp"},
    {"key": "estimates", "group": "Outreach", "label": "New customer estimate", "summary": "Quotes for new customers and invoice preparation."},
    {"key": "rating", "group": "Outreach", "label": "Service rating", "summary": "Customer rating links after service.", "legacy": "complaints"},
    {"key": "inventory", "group": "Operations", "label": "Inventory", "summary": "Stock on hand and items used in the field."},
    {"key": "field", "group": "Operations", "label": "Field tracking", "summary": "Field login, agent map, and live location."},
    {"key": "todo", "group": "Operations", "label": "ToDo", "summary": "Office tasks, ETA, and follow-up notes."},
    {"key": "location", "group": "Operations", "label": "Customer location", "summary": "House location links and saved customer pins."},
    {"key": "activity", "group": "Reports", "label": "Activity log", "summary": "What changed in the platform.", "legacy": "reports"},
    {"key": "reports", "group": "Reports", "label": "Reports", "summary": "Collection, expiry, and provider reports."},
    {"key": "finance", "group": "Reports", "label": "Financial analysis", "summary": "This month finance cards and wallet analysis.", "legacy": "reports"},
    {"key": "bix", "group": "Reports", "label": "Bix update", "summary": "Bix file sync and Bix payment history."},
)

FEATURE_KEYS = tuple(item["key"] for item in FEATURES)
FEATURE_LABELS = {item["key"]: item["label"] for item in FEATURES}
OLD_FEATURE_KEYS = (
    "collection",
    "cash_collection",
    "customer_pay",
    "settlements",
    "bills",
    "portal",
    "complaints",
    "whatsapp",
    "estimates",
    "inventory",
    "field",
    "todo",
    "reports",
    "location",
)

PERM_FEATURES = {
    "payments": "collection",
    "payment_date": "collection",
    "change_due": "collection",
    "bills": "bills",
    "providers": "providers",
    "packages": "plans",
    "complaints": "complaints",
    "customer_whatsapp": "whatsapp",
    "inventory": "inventory",
    "activity": "activity",
    "agents": "agents",
    "bix_sync": "bix",
    "customers_view": "customers",
    "customers_edit": "customers",
}

_PATH_RULES: tuple[tuple[str, str], ...] = (
    ("/settings/features", ""),
    ("/settings/providers", ""),
    ("/settings/operators", ""),
    ("/settings/agents", "agents"),
    ("/settings/upi", "customer_pay"),
    ("/settings/whatsapp-templates", "whatsapp"),
    ("/settings/whatsapp-screen", "whatsapp"),
    ("/settings/complaint-whatsapp", "whatsapp"),
    ("/settings/hathway-expiry", "hathway_expiry"),
    ("/settings/bix-history", "bix"),
    ("/settings/bix", "bix"),
    ("/collect-cash", "cash_collection"),
    ("/pay-qr", "customer_pay"),
    ("/unpaid-renewals", "unpaid_renewals"),
    ("/advance-paid", "advance"),
    ("/advance-renewals", "advance"),
    ("/free-renewals", "free_renewals"),
    ("/expiring-today", "expiry"),
    ("/expired-yesterday", "expiry"),
    ("/wa-confirmations", "wa_confirm"),
    ("/expiry-reminders", "expiry_reminders"),
    ("/todo", "todo"),
    ("/railtel-online", "railtel_online"),
    ("/railtel-check", "railtel_check"),
    ("/payments/bix", "bix"),
    ("/payments", "collection"),
    ("/pay", "customer_pay"),
    ("/settlements", "settlements"),
    ("/bills", "bills"),
    ("/jobs", "portal"),
    ("/providers/online", "railtel_online"),
    ("/providers", "providers"),
    ("/sync", "providers"),
    ("/offline", "offline_ai"),
    ("/complaints", "complaints"),
    ("/lines", "cable_lines"),
    ("/hathway-network", "hathway_network"),
    ("/help", "line_help"),
    ("/estimates", "estimates"),
    ("/inventory", "inventory"),
    ("/field", "field"),
    ("/activity", "activity"),
    ("/reports/railtel-wallet", "finance"),
    ("/reports", "reports"),
    ("/fin_analysis", "finance"),
    ("/loc", "location"),
    ("/rate", "rating"),
    ("/stbs/lookup", "stb_lookup"),
    ("/stbs/expiry-report", "hathway_expiry"),
    ("/stbs", "hathway_stbs"),
    ("/iptv", "iptv"),
    ("/ott", "ott"),
    ("/packages", "plans"),
    ("/customers/new", "customers"),
    ("/customers", "customers"),
    ("/api/bills", "bills"),
    ("/api/jobs", "portal"),
    ("/api/customers", "customers"),
)


def feature_groups() -> list[tuple[str, list[dict[str, str]]]]:
    groups: list[tuple[str, list[dict[str, str]]]] = []
    for item in FEATURES:
        if not groups or groups[-1][0] != item["group"]:
            groups.append((item["group"], []))
        groups[-1][1].append(item)
    return groups


def all_feature_keys() -> tuple[str, ...]:
    return FEATURE_KEYS


def _saved_keys(raw: str) -> tuple[set[str], bool]:
    text = (raw or "").strip()
    if not text:
        return set(), False
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return set(), False
        if isinstance(data, dict) and int(data.get("catalog") or 0) >= CATALOG_VERSION:
            features = data.get("features") or []
            return {str(item).strip().lower() for item in features if str(item).strip()}, True
        return set(), False
    if text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = []
        return {str(item).strip().lower() for item in data if str(item).strip()}, False
    return {part.strip().lower() for part in text.split(",") if part.strip()}, False


def expand_features(saved: set[str], current_catalog: bool) -> tuple[str, ...]:
    if current_catalog:
        return tuple(key for key in FEATURE_KEYS if key in saved)
    enabled: list[str] = []
    for item in FEATURES:
        key = item["key"]
        legacy = item.get("legacy") or ""
        if key in OLD_FEATURE_KEYS:
            if key in saved:
                enabled.append(key)
        elif legacy:
            if legacy in saved:
                enabled.append(key)
        else:
            enabled.append(key)
    return tuple(enabled)


def parse_features(raw: str | None) -> tuple[str, ...]:
    text = (raw or "").strip()
    if not text:
        return FEATURE_KEYS
    saved, current = _saved_keys(text)
    return expand_features(saved, current)


def normalize_features(raw) -> tuple[str, ...]:
    if raw is None or raw == "":
        return FEATURE_KEYS
    if isinstance(raw, (list, tuple)):
        saved = {str(item).strip().lower() for item in raw if str(item).strip()}
        current = any(key not in OLD_FEATURE_KEYS for key in saved) or len(saved) > len(OLD_FEATURE_KEYS)
        if not saved:
            return ()
        # A profile written by the first catalog only has the old keys.
        if saved.issubset(set(OLD_FEATURE_KEYS)):
            return expand_features(saved, False)
        return tuple(key for key in FEATURE_KEYS if key in saved)
    return parse_features(str(raw))


def _read_enabled(conn: sqlite3.Connection) -> tuple[str, ...]:
    if not is_operator_instance():
        return FEATURE_KEYS
    return parse_features(get_setting(conn, SETTING_KEY, ""))


def enabled_features(conn: sqlite3.Connection | None = None) -> tuple[str, ...]:
    if not is_operator_instance():
        return FEATURE_KEYS
    if conn is not None:
        return _read_enabled(conn)
    with connection() as owned:
        return _read_enabled(owned)


def feature_enabled(key: str, conn: sqlite3.Connection | None = None) -> bool:
    wanted = (key or "").strip().lower()
    if not wanted:
        return True
    return wanted in enabled_features(conn)


def feature_label(key: str) -> str:
    return FEATURE_LABELS.get((key or "").strip().lower(), key or "Feature")


def disabled_message(key: str) -> str:
    return (
        f"{feature_label(key)} is turned off for this operator. "
        "Turn it on in Settings → Features."
    )


def save_features(conn: sqlite3.Connection, keys: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    wanted = {(key or "").strip().lower() for key in keys}
    enabled = tuple(key for key in FEATURE_KEYS if key in wanted)
    set_setting(
        conn,
        SETTING_KEY,
        json.dumps({"catalog": CATALOG_VERSION, "features": list(enabled)}),
    )
    _write_profile_features(enabled)
    return enabled


def _write_profile_features(enabled: tuple[str, ...]) -> None:
    folder = operator_dir()
    path = profile_path(folder) if folder is not None else None
    if path is None or not path.is_file():
        return
    profile = load_profile(folder)
    profile["features"] = list(enabled)
    profile["feature_catalog"] = CATALOG_VERSION
    path.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")


def permission_allowed(permission: str, conn: sqlite3.Connection | None = None) -> bool:
    feature = PERM_FEATURES.get(permission or "")
    if not feature:
        return True
    return feature_enabled(feature, conn)


def _specific_path(raw: str) -> str | None:
    parts = [part for part in raw.split("/") if part]
    if len(parts) >= 3 and parts[0] == "customers":
        action = parts[2]
        if action in {"collect", "balance", "follow-up"}:
            return "collection"
        if action == "whatsapp":
            return "whatsapp"
        if action == "estimate":
            return "estimates"
        if action == "complaints":
            return "complaints"
        if action == "location":
            return "location"
        if action == "check-all":
            return "connection_check"
        if action in {"line-help", "cable-help"}:
            return "line_help"
        if action == "pay-intents":
            return "customer_pay"
        return "customers"
    if len(parts) >= 3 and parts[0] == "connections":
        action = parts[2]
        if action == "change-package":
            return "portal"
        if action == "collect-later":
            return "collection"
        if action == "hw-tag":
            return "hathway_network"
    if len(parts) >= 4 and parts[0] == "api" and parts[1] == "customers" and parts[3] == "payments":
        return "collection"
    if len(parts) >= 2 and parts[0] == "railtel-invoices" and parts[-1] == "whatsapp":
        return "whatsapp"
    if len(parts) >= 2 and parts[0] == "complaints":
        return "complaints"
    return None


def _match_path(raw: str) -> str | None:
    if raw.startswith("/settings/features") or raw.startswith("/settings/providers") or raw.startswith("/settings/operators"):
        return None
    if raw in {"/", "/v2", "/v2/"}:
        return "dashboard"
    specific = _specific_path(raw)
    if specific:
        return specific
    for prefix, feature in sorted(_PATH_RULES, key=lambda item: len(item[0]), reverse=True):
        if not feature:
            continue
        if raw == prefix or raw.startswith(prefix + "/"):
            return feature
    return None


def feature_for_path(path: str) -> str | None:
    raw = path or ""
    found = _match_path(raw)
    if found:
        return found
    if raw.startswith("/v2/") and raw not in {"/v2", "/v2/"}:
        return _match_path(raw[3:] or "/")
    return None


def blocked_feature_for_path(path: str) -> str | None:
    raw = path or ""
    # Status and portal actions share these URLs. The route checks the chosen action.
    if "/connections/" in raw and raw.rstrip("/").endswith("/action"):
        if feature_enabled("portal") or feature_enabled("connection_check"):
            return None
        return "portal"
    parts = [part for part in raw.split("/") if part]
    if parts[:1] == ["jobs"] or parts[:2] == ["api", "jobs"]:
        if feature_enabled("portal") or feature_enabled("connection_check"):
            return None
        return "portal"
    if len(parts) >= 4 and parts[0] == "api" and parts[1] == "connections" and parts[3] == "jobs":
        if feature_enabled("portal") or feature_enabled("connection_check"):
            return None
        return "portal"
    feature = feature_for_path(raw)
    if feature and not feature_enabled(feature):
        return feature
    return None
