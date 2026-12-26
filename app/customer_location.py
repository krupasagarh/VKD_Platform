"""Public house-location links a customer opens on their phone."""
from __future__ import annotations

import secrets
import sqlite3

from .db import log_activity
from .messaging import whatsapp_text_url
from .money import now_iso
from .public_pay import normalize_phone

PUBLIC_PATH = "/loc"
_TOKEN_BYTES = 8


def brand_name() -> str:
    from .operator_profile import brand_name as current_brand

    return current_brand()


def public_base(request=None) -> str:
    from .config import settings

    base = (settings.public_base_url or "").rstrip("/")
    if base:
        return base
    if request is not None:
        return str(request.base_url).rstrip("/")
    from .operator_profile import is_operator_instance

    if is_operator_instance():
        from .config import settings

        from .operator_instances import operator_urls

        return operator_urls(settings.port)["public"]
    return "https://vkdigital.tipturbroadband.in"


def public_lookup_url(request=None) -> str:
    return f"{public_base(request)}{PUBLIC_PATH}"


def public_customer_url(token: str, request=None) -> str:
    token = (token or "").strip()
    if not token:
        return public_lookup_url(request)
    return f"{public_base(request)}{PUBLIC_PATH}/{token}"


def provider_set(raw) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, (set, list, tuple)):
        parts = raw
    else:
        parts = str(raw).split(",")
    return {str(p).strip().lower() for p in parts if str(p).strip()}


def customer_providers(conn: sqlite3.Connection, customer_id: int) -> set[str]:
    rows = conn.execute(
        "SELECT DISTINCT provider FROM connections WHERE customer_id = ?",
        (customer_id,),
    ).fetchall()
    return provider_set([row["provider"] for row in rows])


def service_phrase(providers) -> str:
    found = provider_set(providers)
    has_net = "railtel" in found
    has_cable = "hathway" in found or "gtpl" in found
    cable = "GTPL Cable service" if "gtpl" in found and "hathway" not in found else "Hathway Cable service"
    if has_net and has_cable:
        return f"Internet service / {cable}"
    if has_cable:
        return cable
    if has_net:
        return "Internet service"
    return "service"


def service_phrase_kn(providers) -> str:
    found = provider_set(providers)
    has_net = "railtel" in found
    has_cable = "hathway" in found
    if has_net and has_cable:
        return "ಇಂಟರ್ನೆಟ್ ಸೇವೆ / ಹಾಥ್‌ವೇ ಕೇಬಲ್ ಸೇವೆ"
    if has_cable:
        return "ಹಾಥ್‌ವೇ ಕೇಬಲ್ ಸೇವೆ"
    if has_net:
        return "ಇಂಟರ್ನೆಟ್ ಸೇವೆ"
    return "ಸೇವೆ"


def partner_line(providers=None, *, in_tiptur: bool = False) -> str:
    found = provider_set(providers)
    names = []
    if "railtel" in found:
        names.append("Railtel (Indian Govt ISP)")
    if "hathway" in found:
        names.append("Hathway")
    if "gtpl" in found:
        names.append("GTPL")
    if not names:
        from .operator_profile import is_operator_instance

        if is_operator_instance():
            names.append("the service provider")
        else:
            names.extend(["Railtel (Indian Govt ISP)", "Hathway"])
    if len(names) == 1:
        core = f"An authorized partner of {names[0]}"
    else:
        core = "An authorized partner of " + ", ".join(names[:-1]) + " and " + names[-1]
    from .operator_profile import brand_place, is_operator_instance

    place = brand_place() if is_operator_instance() else ("Tiptur" if in_tiptur else "")
    if place:
        return f"{core} in {place}"
    return core


def share_message(
    name: str | None,
    location_url: str,
    providers=None,
    review_url: str | None = None,
) -> str:
    """One WhatsApp: location for better service, and a Google review of service quality."""
    from .brand import DEFAULT_GOOGLE_REVIEW_URL

    customer = (name or "Customer").strip() or "Customer"
    service = service_phrase(providers)
    service_kn = service_phrase_kn(providers)
    review = (review_url or "").strip() or DEFAULT_GOOGLE_REVIEW_URL
    return (
        f"ನಮಸ್ಕಾರ {customer},\n"
        f"ಉತ್ತಮ ಸೇವೆ ನೀಡಲು ನಿಮ್ಮ {service_kn}ಯ ಸ್ಥಳ ಬೇಕು. "
        f"ಸಂಪರ್ಕದ ಫೋನ್ ನಂಬರ್ ನಮೂದಿಸಿ, ಸೇವೆಯ ವಿಳಾಸದಲ್ಲಿ ನಿಂತು ಲಿಂಕ್‌ನ location ಬಟನ್ ಒಮ್ಮೆ ಒತ್ತಿ.\n\n"
        f"Hi {customer},\n"
        f"Please share your {service} location so we can give better service. "
        f"Enter the phone number used for the connection, stand at the service address, and tap the location button once.\n\n"
        f"ಸ್ಥಳ ಲಿಂಕ್ / Location link:\n"
        f"{location_url}\n\n"
        f"ನಮ್ಮ ಸೇವೆಯ ಗುಣಮಟ್ಟವನ್ನು ತೋರಿಸಲು Google ನಲ್ಲಿ ಒಂದು ರಿವ್ಯೂ ಕೊಡಿ.\n"
        f"Please leave a Google review to show the quality of our service.\n\n"
        f"Google ರಿವ್ಯೂ / Google review:\n"
        f"{review}\n\n"
        f"ಧನ್ಯವಾದಗಳು / Thanks,\n"
        f"{brand_name()}\n"
        f"{partner_line(providers)}"
    )


def whatsapp_share_url(
    name: str | None,
    phone: str | None,
    location_url: str,
    providers=None,
    review_url: str | None = None,
) -> str | None:
    return whatsapp_text_url(phone, share_message(name, location_url, providers, review_url))


def phone_matches_customer(row: sqlite3.Row, typed: str) -> bool:
    last10 = normalize_phone(typed)
    if not last10:
        return False
    for raw in (row["phone"] or "", row["alt_phone"] or ""):
        if normalize_phone(raw) == last10:
            return True
    return False


def ensure_location_token(conn: sqlite3.Connection, customer_id: int) -> str:
    row = conn.execute(
        "SELECT location_token FROM customers WHERE id = ?",
        (customer_id,),
    ).fetchone()
    if row is None:
        return ""
    existing = (row["location_token"] or "").strip()
    if existing:
        return existing
    for _ in range(8):
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        try:
            conn.execute(
                "UPDATE customers SET location_token = ? "
                "WHERE id = ? AND (location_token IS NULL OR location_token = '')",
                (token, customer_id),
            )
        except sqlite3.IntegrityError:
            continue
        got = conn.execute(
            "SELECT location_token FROM customers WHERE id = ?",
            (customer_id,),
        ).fetchone()
        saved = ((got["location_token"] if got else "") or "").strip()
        if saved:
            return saved
    raise RuntimeError("Could not create a house-location link.")


def customer_by_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    raw = (token or "").strip()
    if not raw or len(raw) > 40:
        return None
    return conn.execute(
        "SELECT id, name, phone, alt_phone, lat, lng, geo_accuracy, geo_at, geo_by, location_token "
        "FROM customers WHERE location_token = ?",
        (raw,),
    ).fetchone()


def parse_accuracy(raw: str) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if value < 0 or value > 100000:
        return None
    return value


def parse_coords(lat: str, lng: str) -> tuple[float, float] | None:
    try:
        if not (lat or "").strip() or not (lng or "").strip():
            return None
        parsed = (float(lat.strip()), float(lng.strip()))
    except ValueError:
        return None
    if abs(parsed[0]) > 90 or abs(parsed[1]) > 180:
        return None
    if abs(parsed[0]) < 0.001 and abs(parsed[1]) < 0.001:
        return None
    return parsed


def save_house_location(
    conn: sqlite3.Connection,
    customer_id: int,
    lat: float,
    lng: float,
    accuracy: float | None,
    *,
    actor: str = "customer",
) -> None:
    stamp = now_iso()
    who = (actor or "customer").strip() or "customer"
    conn.execute(
        "UPDATE customers SET lat = ?, lng = ?, geo_accuracy = ?, geo_at = ?, geo_by = ?, "
        "updated_at = ? WHERE id = ?",
        (lat, lng, accuracy, stamp, who, stamp, customer_id),
    )
    log_activity(
        conn,
        "location_saved",
        f"House location saved ({lat:.5f}, {lng:.5f})",
        customer_id=customer_id,
        actor=who,
        lat=lat,
        lng=lng,
        loc_accuracy=accuracy,
        loc_at=stamp,
    )
