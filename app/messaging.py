"""Customer messaging helpers (WhatsApp compose links).

Wording lives in `wa_templates` (editable under Settings → WhatsApp templates).
"""
from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import quote

from . import wa_templates

# Wording customers see in WhatsApp — one label per provider connection type.
SERVICE_LABELS: dict[str, str] = {
    "railtel": "Railtel",
    "hathway": "Hathway cable TV",
    "iptv": "ANT IPTV",
    "ott": "SmartPlay OTT",
}


def service_label(provider: str | None = None, *, providers_csv: str | None = None) -> str:
    """Human service name for the expiry reminder (respects list filter when set)."""
    key = (provider or "").strip().lower()
    if key in SERVICE_LABELS:
        return SERVICE_LABELS[key]
    # Page filter not set — infer from the customer's connection(s).
    parts = [p.strip().lower() for p in (providers_csv or provider or "").split(",") if p.strip()]
    if len(parts) == 1:
        return SERVICE_LABELS.get(parts[0], parts[0])
    if len(parts) > 1:
        labels = [SERVICE_LABELS.get(p, p) for p in parts]
        if len(labels) == 2:
            return f"{labels[0]} and {labels[1]}"
        return ", ".join(labels[:-1]) + f", and {labels[-1]}"
    return "service"


def normalize_wa_phone(phone: str | None) -> str | None:
    """Return digits for wa.me (91 + 10-digit Indian mobile when possible)."""
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone.strip())
    if not digits:
        return None
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    return digits if len(digits) >= 10 else None


def _provider_is_hathway(provider: str | None, providers_csv: str | None = None) -> bool:
    """Kannada+English for Hathway work. Railtel-only stays English."""
    key = (provider or "").strip().lower()
    if key == "railtel":
        return False
    if key == "hathway":
        return True
    parts = [p.strip().lower() for p in (providers_csv or "").split(",") if p.strip()]
    return "hathway" in parts


def simple_customer_text(
    key: str,
    name: str | None,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
    **extra,
) -> str:
    """Templates that need {name}, {service}, and optional extra placeholders."""
    from .brand import with_preview

    resolved = wa_templates.resolve_customer_key(
        key, hathway=_provider_is_hathway(provider, providers_csv)
    )
    return with_preview(
        wa_templates.render(
            resolved,
            name=_safe_name(name),
            service=service_label(provider, providers_csv=providers_csv),
            **extra,
        ),
        provider,
        providers_csv,
    )


def renewal_status_phrase(expiry=None) -> str:
    """Phrase for the renewal reminder — includes the real date when known."""
    from .money import fmt_date_display, parse_date, today

    day = parse_date(expiry) if not hasattr(expiry, "year") else expiry
    if day is None:
        return "has expired"
    label = fmt_date_display(day)
    if label == "—":
        return "has expired"
    if day < today():
        return f"expired on {label}"
    if day == today():
        return f"renewal date is today ({label})"
    return f"renewal date is {label}"


def recharge_status_phrase_kn(expiry=None) -> str:
    """Kannada status for Hathway — uses ರಿಚಾರ್ಜ್, never ನವೀಕರಣ."""
    from .money import fmt_date_display, parse_date, today

    day = parse_date(expiry) if not hasattr(expiry, "year") else expiry
    if day is None:
        return "ಅವಧಿ ಮುಗಿದಿದೆ"
    label = fmt_date_display(day)
    if label == "—":
        return "ಅವಧಿ ಮುಗಿದಿದೆ"
    if day < today():
        return f"{label} ರಂದು ಅವಧಿ ಮುಗಿದಿದೆ"
    if day == today():
        return f"ರಿಚಾರ್ಜ್ ದಿನಾಂಕ ಇಂದು ({label})"
    return f"ರಿಚಾರ್ಜ್ ದಿನಾಂಕ {label}"


def _expired_placeholders(
    expiry,
    provider: str | None,
    providers_csv: str | None,
) -> dict:
    extra = {"status_phrase": renewal_status_phrase(expiry)}
    if _provider_is_hathway(provider, providers_csv):
        extra["status_phrase_kn"] = recharge_status_phrase_kn(expiry)
    return extra


def _whatsapp_compose_url(
    name: str | None,
    phone: str | None,
    key: str,
    *,
    provider: str | None = None,
    providers_csv: str | None = None,
    **extra,
) -> str | None:
    wa_phone = normalize_wa_phone(phone)
    if not wa_phone:
        return None
    msg = simple_customer_text(
        key, name, provider, providers_csv=providers_csv, **extra
    )
    return whatsapp_text_url(phone, msg)


def expired_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    expiry=None,
) -> str | None:
    """WhatsApp compose URL for a renewal reminder, or None if no phone."""
    return _whatsapp_compose_url(
        name,
        phone,
        "expired",
        provider=provider,
        providers_csv=providers_csv,
        **_expired_placeholders(expiry, provider, providers_csv),
    )


def expiring_tonight_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    expiry=None,
) -> str | None:
    """WhatsApp compose URL — service expires tonight."""
    return _expiry_date_whatsapp_url(
        name, phone, "expiring_tonight", provider, providers_csv, expiry
    )


def expiring_soon_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    expiry=None,
) -> str | None:
    """WhatsApp compose URL — service expires in two days."""
    return _expiry_date_whatsapp_url(
        name, phone, "expiring_soon", provider, providers_csv, expiry
    )


def expiring_tomorrow_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    expiry=None,
) -> str | None:
    """WhatsApp compose URL — service expires tomorrow."""
    return _expiry_date_whatsapp_url(
        name, phone, "expiring_tomorrow", provider, providers_csv, expiry
    )


def _expiry_date_whatsapp_url(
    name: str | None,
    phone: str | None,
    template_key: str,
    provider: str | None,
    providers_csv: str | None,
    expiry,
) -> str | None:
    from .money import fmt_date_display, parse_date, today

    day = parse_date(expiry) if expiry is not None and not hasattr(expiry, "year") else expiry
    expiry_label = fmt_date_display(day or today())
    if expiry_label == "—":
        expiry_label = fmt_date_display(today())
    return _whatsapp_compose_url(
        name,
        phone,
        template_key,
        provider=provider,
        providers_csv=providers_csv,
        expiry_date=expiry_label,
    )


def expired_whatsapp_text(
    name: str | None,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
    expiry=None,
) -> str:
    return simple_customer_text(
        "expired",
        name,
        provider,
        providers_csv=providers_csv,
        **_expired_placeholders(expiry, provider, providers_csv),
    )


def invoice_whatsapp_target_phone(customer_phone: str | None) -> str | None:
    """While testing, send invoice links to RAILTEL_INVOICE_WHATSAPP_TEST instead of the customer."""
    from .config import settings

    test = (settings.railtel_invoice_whatsapp_test or "").strip()
    if test:
        return test
    return customer_phone


def invoice_whatsapp_url(
    name: str | None,
    phone: str | None,
    *,
    invoice_no: str,
    download_url: str,
    provider: str = "railtel",
) -> str | None:
    """WhatsApp compose URL with a link to the hosted portal bill PDF."""
    wa_phone = normalize_wa_phone(invoice_whatsapp_target_phone(phone))
    if not wa_phone or not (download_url or "").strip():
        return None
    msg = wa_templates.render(
        "invoice_link",
        name=_safe_name(name),
        service=service_label(provider),
        invoice_no=(invoice_no or "bill").strip(),
        download_url=download_url.strip(),
    )
    return whatsapp_text_url(invoice_whatsapp_target_phone(phone), msg)


def invoice_caption_text(name: str | None, invoice_no: str, provider: str = "railtel") -> str:
    """Caption when the office WhatsApp sends the bill PDF."""
    return wa_templates.render(
        "invoice_caption",
        name=_safe_name(name),
        service=service_label(provider),
        invoice_no=(invoice_no or "bill").strip(),
    )


def renew_followup_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
) -> str | None:
    """WhatsApp compose URL after renew + collect later — chase promised payment."""
    return _whatsapp_compose_url(
        name, phone, "renew_followup", provider=provider, providers_csv=providers_csv
    )


def _safe_name(name: str | None) -> str:
    return (name or "Customer").strip() or "Customer"


_RENEWED_ID_SKIP = {"iptv", "ott"}


def renewed_connection_id_text(
    provider: str | None, upstream_id: str | None
) -> str:
    """Hathway STB / Railtel ID for the renewed WhatsApp. ANT and SmartPlay IDs are phones."""
    key = (provider or "").strip().lower()
    uid = (upstream_id or "").strip()
    if not uid or key in _RENEWED_ID_SKIP:
        return ""
    if key == "hathway":
        return f"STB: {uid}"
    if key == "railtel":
        return f"Railtel ID: {uid}"
    return uid


def _renewed_connection_lookup(
    connection_id: int | None,
) -> tuple[str, str]:
    if not connection_id:
        return "", ""
    from .db import connection

    with connection() as conn:
        row = conn.execute(
            "SELECT provider, upstream_id FROM connections WHERE id = ?",
            (int(connection_id),),
        ).fetchone()
    if not row:
        return "", ""
    return (row["provider"] or "").strip(), (row["upstream_id"] or "").strip()


def renewed_whatsapp_text(
    name: str | None,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
    connection_id: int | None = None,
    upstream_id: str | None = None,
) -> str:
    """Auto-sent after a portal renew succeeds."""
    looked_provider, looked_upstream = _renewed_connection_lookup(connection_id)
    if not (provider or "").strip() and looked_provider:
        provider = looked_provider
    if not (upstream_id or "").strip() and looked_upstream:
        upstream_id = looked_upstream
    key = (provider or "").strip().lower()
    if not key and (providers_csv or "").strip().lower() == "railtel":
        key = "railtel"
    if key == "railtel":
        up_line = "Internet would be up in few min"
    else:
        up_line = "it should be up in few min"
    from .brand import with_preview

    resolved = wa_templates.resolve_customer_key(
        "renewed", hathway=_provider_is_hathway(provider, providers_csv)
    )
    return with_preview(
        wa_templates.render(
            resolved,
            name=_safe_name(name),
            service=service_label(provider, providers_csv=providers_csv),
            up_line=up_line,
            connection_id=renewed_connection_id_text(provider, upstream_id),
        ),
        provider,
        providers_csv,
    )


def payment_and_renewed_whatsapp_text(
    name: str | None,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
    amount_paise: int | None = None,
) -> str:
    """One confirmation after Collect and a successful portal renew."""
    from .money import fmt_rupees

    from .brand import with_preview

    if amount_paise is not None and int(amount_paise) > 0:
        amount = f"₹{fmt_rupees(amount_paise)}"
    else:
        amount = "your payment"
    return with_preview(
        wa_templates.render(
            "payment_and_renewed",
            name=_safe_name(name),
            service=service_label(provider, providers_csv=providers_csv),
            amount=amount,
        ),
        provider,
        providers_csv,
    )


def payment_received_whatsapp_text(
    name: str | None,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
    amount_paise: int | None = None,
    remaining_paise: int | None = None,
    renew_queued: bool = False,
) -> str:
    """Text for the payment-received confirmation shown to the customer."""
    from .money import fmt_rupees

    if amount_paise is not None and int(amount_paise) > 0:
        amount = f"₹{fmt_rupees(amount_paise)}"
        amount_kn = amount
    else:
        amount = "your payment"
        amount_kn = "ಪಾವತಿ"
    balance = balance_line = balance_line_kn = ""
    if remaining_paise is not None:
        if int(remaining_paise) <= 0:
            balance = "Nil"
            balance_line = "Nothing outstanding. Thank you."
            balance_line_kn = "ಯಾವುದೇ ಬಾಕಿ ಇಲ್ಲ. ಧನ್ಯವಾದಗಳು."
        else:
            balance = f"₹{fmt_rupees(remaining_paise)}"
            balance_line = f"Balance due now: {balance}."
            balance_line_kn = f"ಈಗ ಬಾಕಿ: {balance}."
    from .brand import with_preview

    hathway = _provider_is_hathway(provider, providers_csv)
    key = "payment_received_hathway" if hathway else "payment_received"
    values = dict(
        name=_safe_name(name),
        service=service_label(provider, providers_csv=providers_csv),
        amount=amount,
        amount_kn=amount_kn,
        balance=balance,
        balance_line=balance_line,
        balance_line_kn=balance_line_kn,
        renew_line="Renewal will be processed shortly." if renew_queued else "",
        renew_line_kn=(
            "ಶೀಘ್ರದಲ್ಲೇ ರಿಚಾರ್ಜ್ ಮಾಡಲಾಗುವುದು." if renew_queued else ""
        ),
    )
    return with_preview(
        wa_templates.render(key, **values),
        provider,
        providers_csv,
    )


def _parse_stamp(value: str | None) -> datetime | None:
    try:
        return datetime.strptime((value or "").strip()[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def complaint_time_text(value: str | None) -> str:
    """'14 Nov 2026, 9:12 AM' from a stored timestamp; '' when unknown."""
    at = _parse_stamp(value)
    if at is None:
        return ""
    return f"{at.day} {at.strftime('%b %Y')}, {at.strftime('%I:%M %p').lstrip('0')}"


def complaint_duration_text(start: str | None, end: str | None) -> str:
    """How long a complaint took: '45 min', '3 h 10 min', '2 days 4 h'."""
    a, b = _parse_stamp(start), _parse_stamp(end)
    if a is None or b is None or b < a:
        return ""
    minutes = int((b - a).total_seconds() // 60)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} day{'s' if days > 1 else ''}" + (f" {hours} h" if hours else "")
    if hours:
        return f"{hours} h" + (f" {mins} min" if mins else "")
    return f"{max(mins, 1)} min"


def complaint_technician_assigned_whatsapp_text(
    name: str | None,
    *,
    title: str,
    technician: str,
    raised_at: str | None = None,
    provider: str | None = None,
    providers_csv: str | None = None,
) -> str:
    """Tell the customer a technician is assigned for their complaint."""
    key = wa_templates.resolve_customer_key(
        "complaint_customer",
        hathway=_provider_is_hathway(provider, providers_csv),
    )
    return wa_templates.render(
        key,
        name=_safe_name(name),
        title=(title or "your complaint").strip() or "your complaint",
        technician=(technician or "our technician").strip() or "our technician",
        raised=complaint_time_text(raised_at),
    )


def complaint_fixed_whatsapp_text(
    name: str | None,
    *,
    title: str,
    technician: str,
    fix: str = "",
    rating_link: str = "",
    raised_at: str | None = None,
    fixed_at: str | None = None,
    provider: str | None = None,
    providers_csv: str | None = None,
) -> str:
    """Tell the customer their complaint is fixed and the service is working."""
    key = wa_templates.resolve_customer_key(
        "complaint_fixed_customer",
        hathway=_provider_is_hathway(provider, providers_csv),
    )
    return wa_templates.render(
        key,
        name=_safe_name(name),
        title=(title or "your complaint").strip() or "your complaint",
        technician=(technician or "our technician").strip() or "our technician",
        fix=(fix or "").strip(),
        rating_link=(rating_link or "").strip(),
        raised=complaint_time_text(raised_at),
        fixed_at=complaint_time_text(fixed_at),
        fix_time=complaint_duration_text(raised_at, fixed_at),
    )


def area_notice_whatsapp_text(stage: str, name: str | None, **values: str) -> str:
    """Outage / maintenance / restored message for one customer on a Hathway node."""
    key = {"outage": "outage_notice", "maintenance": "maintenance_notice"}.get(stage, "service_restored")
    return wa_templates.render(key, name=_safe_name(name), **values)


def line_help_whatsapp_url(name: str | None, phone: str | None) -> str | None:
    """Public line-down helper link for the customer to tap in WhatsApp."""
    from .line_help import public_url

    text = simple_customer_text("line_help", name, "railtel", help_url=public_url())
    return whatsapp_text_url(phone, text)


def cable_help_whatsapp_url(name: str | None, phone: str | None) -> str | None:
    """Public Hathway STB helper link for the customer to tap in WhatsApp."""
    from .cable_help import public_url

    text = simple_customer_text("cable_help", name, "hathway", help_url=public_url())
    return whatsapp_text_url(phone, text)


def google_review_whatsapp_text(
    name: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
) -> str:
    """Ask a happy customer for a Google review — staff send this only when they choose."""
    from .brand import google_review_url
    from .db import connection

    with connection() as conn:
        review_url = google_review_url(conn)
    # Kannada first, then English, for every customer.
    key = "google_review"
    return wa_templates.render(
        key,
        name=_safe_name(name),
        review_url=review_url,
    )


def google_review_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
) -> str | None:
    return whatsapp_text_url(
        phone,
        google_review_whatsapp_text(name, provider, providers_csv),
    )


def whatsapp_text_url(phone: str | None, text: str) -> str | None:
    """Open the WhatsApp app to this number with a pre-filled message.

    Uses whatsapp:// so the phone opens WhatsApp directly instead of a
    browser tab with an “Open WhatsApp” popup (wa.me).
    """
    wa_phone = normalize_wa_phone(phone)
    body = (text or "").strip()
    if not wa_phone or not body:
        return None
    return f"whatsapp://send?phone={wa_phone}&text={quote(body)}"


def whatsapp_share_url(text: str) -> str | None:
    """Open WhatsApp to pick a chat, with a pre-filled message."""
    body = (text or "").strip()
    if not body:
        return None
    return f"whatsapp://send?text={quote(body)}"


def renewed_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    *,
    connection_id: int | None = None,
    upstream_id: str | None = None,
) -> str | None:
    return whatsapp_text_url(
        phone,
        renewed_whatsapp_text(
            name,
            provider,
            providers_csv=providers_csv,
            connection_id=connection_id,
            upstream_id=upstream_id,
        ),
    )


def confirm_queue_kind(item: dict) -> str:
    """Message kind for the operation that actually finished."""
    kind = (item.get("kind") or "renewed").strip().lower() or "renewed"
    if item.get("collect_later"):
        return "renewed"
    if kind == "payment":
        return "payment"
    if kind == "payment_and_renewed" or item.get("payment_id"):
        return "payment_and_renewed"
    return "renewed"


def confirm_queue_whatsapp_text(item: dict) -> str:
    """Customer text for a WhatsApp Confirmation row."""
    kind = confirm_queue_kind(item)
    name = item.get("customer_name")
    provider = item.get("provider")
    csv = item.get("providers")
    amount = item.get("amount_paise")
    amount_paise = int(amount) if amount is not None else None
    if kind == "payment_and_renewed":
        return payment_and_renewed_whatsapp_text(
            name, provider, providers_csv=csv, amount_paise=amount_paise
        )
    if kind == "payment":
        return payment_received_whatsapp_text(
            name, provider, providers_csv=csv, amount_paise=amount_paise
        )
    return renewed_whatsapp_text(
        name,
        provider,
        providers_csv=csv,
        connection_id=item.get("connection_id"),
        upstream_id=item.get("upstream_id"),
    )


def confirm_queue_whatsapp_url(item: dict) -> str | None:
    """Phone link for a WhatsApp Confirmation row."""
    return whatsapp_text_url(item.get("phone"), confirm_queue_whatsapp_text(item))


def balance_reminder_whatsapp_text(
    name: str | None,
    due_paise: int,
    provider: str | None = None,
    *,
    providers_csv: str | None = None,
) -> str:
    from .money import fmt_rupees

    from .brand import with_preview

    key = wa_templates.resolve_customer_key(
        "balance_reminder",
        hathway=_provider_is_hathway(provider, providers_csv),
    )
    return with_preview(
        wa_templates.render(
            key,
            name=_safe_name(name),
            service=service_label(provider, providers_csv=providers_csv),
            amount=f"₹{fmt_rupees(due_paise)}",
        ),
        provider,
        providers_csv,
    )


def balance_reminder_whatsapp_url(
    name: str | None,
    phone: str | None,
    due_paise: int | None,
    provider: str | None = None,
    providers_csv: str | None = None,
) -> str | None:
    """Chase an outstanding balance. None when nothing is due or no phone."""
    if not due_paise or int(due_paise) <= 0:
        return None
    return whatsapp_text_url(
        phone,
        balance_reminder_whatsapp_text(name, int(due_paise), provider, providers_csv=providers_csv),
    )


def payment_and_renewed_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    *,
    amount_paise: int | None = None,
) -> str | None:
    return whatsapp_text_url(
        phone,
        payment_and_renewed_whatsapp_text(
            name,
            provider,
            providers_csv=providers_csv,
            amount_paise=amount_paise,
        ),
    )


def payment_received_whatsapp_url(
    name: str | None,
    phone: str | None,
    provider: str | None = None,
    providers_csv: str | None = None,
    *,
    amount_paise: int | None = None,
    remaining_paise: int | None = None,
    renew_queued: bool = False,
) -> str | None:
    return whatsapp_text_url(
        phone,
        payment_received_whatsapp_text(
            name,
            provider,
            providers_csv=providers_csv,
            amount_paise=amount_paise,
            remaining_paise=remaining_paise,
            renew_queued=renew_queued,
        ),
    )


def _complaint_customer_block(
    *,
    customer_name: str | None,
    customer_service_id: str | None = None,
    customer_phone: str | None = None,
    address: str | None = None,
    complaint_title: str | None = None,
    raised_at: str | None = None,
) -> str:
    """Customer lines for complaint WhatsApp — Railtel login or STB as Customer ID."""
    lines = [
        f"Customer Name: {(customer_name or 'Customer').strip() or 'Customer'}",
    ]
    service_id = (customer_service_id or "").strip()
    if service_id:
        lines.append(f"Customer ID: {service_id}")
    phone = (customer_phone or "").strip()
    if phone:
        lines.append(f"Phone: {phone}")
    addr = (address or "").strip()
    if addr:
        lines.append(f"Address: {addr}")
    title = (complaint_title or "").strip()
    if title:
        lines.append(f"Complaint: {title}")
    raised = complaint_time_text(raised_at)
    if raised:
        lines.append(f"Raised: {raised}")
    return "\n".join(lines)


def _complaint_customer_line(
    *,
    customer_name: str | None,
    customer_code: str | None,
    customer_phone: str | None,
    address: str | None = None,
    customer_service_id: str | None = None,
    complaint_title: str | None = None,
    raised_at: str | None = None,
) -> str:
    service_id = (customer_service_id or "").strip() or (customer_code or "").strip()
    return _complaint_customer_block(
        customer_name=customer_name,
        customer_service_id=service_id or None,
        customer_phone=customer_phone,
        address=address,
        complaint_title=complaint_title,
        raised_at=raised_at,
    )


def complaint_customer_id(cust: dict | None) -> str:
    """Railtel login, STB, or the saved customer code."""
    if not cust:
        return ""
    return (
        (cust.get("upstream_id") or "").strip()
        or (cust.get("code") or "").strip()
        or (str(cust.get("id") or "").strip())
    )


def complaint_customers_block(
    customers: list[dict],
    *,
    complaint_title: str | None = None,
    raised_at: str | None = None,
) -> str:
    """One block per impacted customer, with ID and phone, for technician WhatsApp."""
    lines: list[str] = []
    many = len(customers) > 1
    if many:
        lines.append(f"Customers ({len(customers)}):")
    for i, cust in enumerate(customers, start=1):
        name = (cust.get("name") or "Customer").strip() or "Customer"
        lines.append(f"{i}. {name}" if many else f"Customer Name: {name}")
        cid = complaint_customer_id(cust)
        if cid:
            lines.append(f"Customer ID: {cid}")
        phone = (cust.get("phone") or "").strip()
        if phone:
            lines.append(f"Phone: {phone}")
        if many and i != len(customers):
            lines.append("")
    title = (complaint_title or "").strip()
    if title:
        if lines:
            lines.append("")
        lines.append(f"Complaint: {title}")
    raised = complaint_time_text(raised_at)
    if raised:
        lines.append(f"Raised: {raised}")
    return "\n".join(lines)


def complaint_whatsapp_text(
    event: str,
    *,
    complaint_id: int,
    title: str,
    customer_name: str | None = None,
    customer_code: str | None = None,
    customer_phone: str | None = None,
    customer_service_id: str | None = None,
    address: str | None = None,
    details: str | None = None,
    assigned_to: str | None = None,
    created_by: str | None = None,
    actor: str | None = None,
    note: str | None = None,
    resolution: str | None = None,
    platform_url: str | None = None,
    for_agent: bool = False,
    raised_at: str | None = None,
    fixed_at: str | None = None,
    customer_block: str | None = None,
) -> str:
    """Plain-text alert for technicians / assigned agents."""
    event = (event or "").strip().lower()
    title = (title or "Complaint").strip() or "Complaint"
    customer_block = (customer_block or "").strip() or _complaint_customer_line(
        customer_name=customer_name,
        customer_code=customer_code,
        customer_phone=customer_phone,
        customer_service_id=customer_service_id,
        address=address,
        complaint_title=title,
        raised_at=raised_at,
    )
    values = {
        "complaint_id": str(complaint_id),
        "customer_block": customer_block,
        "details": (details or "").strip(),
        "assigned_to": (assigned_to or "").strip(),
        "created_by": (created_by or "").strip(),
        "actor": (actor or "").strip(),
        "note": (note or "").strip() or "—",
        "resolution": (resolution or "").strip() or "Fixed",
        "fix_time": complaint_duration_text(raised_at, fixed_at) if event == "fixed" else "",
    }
    if event == "opened":
        key = "complaint_opened"
    elif event == "assigned":
        key = "complaint_assigned_agent" if for_agent else "complaint_assigned"
    elif event == "note":
        key = "complaint_note"
    elif event == "fixed":
        key = "complaint_fixed"
    else:
        return f"Complaint #{complaint_id}\n{customer_block}"
    return wa_templates.render(key, **values)
