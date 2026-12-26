"""Customer-facing monthly estimate (VK Digital bill) from platform records."""
from __future__ import annotations

import base64
import json
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urlencode

from . import billing, repo
from .db import get_setting, log_activity
from .money import now_iso, parse_date, parse_datetime, rupees_in_words, to_paise, today
from .upstream.providers import PROVIDER_LABELS_VIEW

DEFAULT_ADDRESS = "BH Road, Tiptur"
OFFICE_NAME = "VK Digital Entertainment Services"
OFFICE_NEAR = "Near: Vijaya Nursing home,"
OFFICE_STREET = "#147/2, B.H Road, Tiptur"
OFFICE_PHONE = "7259316656"
OFFICE_EMAIL = "vkdigitaltiptur@gmail.com"
OFFICE_WEB = "tipturbroadband.in"
BANK_NAME = "Shimsha"
BANK_ACCOUNT = "30187409062"
BANK_IFSC = "SBIN0015644"
UPI_ID = "7259316656-3@ibl"
UPI_NAME = "VANAJAKSHI W/O Halkumaraswamy"
BILL_TERMS = [
    "Amount is payable on or before the renewal date. This will keep us to provider better services and Service may not be interrupted for unpaid payment.",
    "This bill is for the particulars above. Old balance, if shown, is payable with the current charges.",
    "Pay by UPI or bank transfer using the details on this bill. Once payment made via QR or account please notify us on whatsapp or by calling us.",
    "Broadband and Cable TV Service depend on the last mile and the provider network (Railtel / Hathway). Short interruptions are not refundable.",
    "STB, ONTs and related equipment remain VK Digital property unless sold on this bill. Loss or damage is charged at replacement cost.",
    "Plan, speed and packaging follow the provider and may change. Raise billing queries with VK Digital within 7 days of this invoice.",
    "Reconnection after disconnection may attract a fee.",
]

_SERVICE = {
    "railtel": "Railtel",
    "hathway": "Hathway",
    "gtpl": "GTPL",
    "iptv": "ANT IPTV",
    "ott": "SmartPlay OTT",
}

_PAY_SETTING = {
    "bank_name": "estimate_bank_name",
    "bank_account": "estimate_bank_account",
    "bank_ifsc": "estimate_bank_ifsc",
    "upi_id": "estimate_upi_id",
    "upi_name": "estimate_upi_name",
}
_EMPTY = {"", "none", "null", "n/a", "-", "na"}
_CITY = {"tiptur", "tumkur"}


def _clean(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _group_int(n: int) -> str:
    negative = n < 0
    whole = str(abs(int(n)))
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{'-' if negative else ''}{whole}"


def fmt_rs_whole(paise: int) -> str:
    rupees = int(round(int(paise or 0) / 100))
    return f"Rs. {_group_int(rupees)}"


def fmt_rs_invoice(raw) -> str:
    text = _clean(raw).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "")
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return f"Rs.{_clean(raw)}"
    quantized = amount.quantize(Decimal("0.01"))
    if quantized == quantized.to_integral():
        return f"Rs. {_group_int(int(quantized))}"
    whole = int(quantized)
    frac = f"{quantized - Decimal(whole):.2f}"[1:]
    return f"Rs.{_group_int(whole)}{frac}"


def amount_in_words(paise: int) -> str:
    core = rupees_in_words(paise).removeprefix("Rupees ").removesuffix(" Only").strip()
    if "Hundred " in core and " and " not in core:
        core = core.replace("Hundred ", "Hundred and ", 1)
    sentence = f"{core} rupees only."
    return sentence[:1].upper() + sentence[1:].lower() if sentence else "Zero rupees only."


def _strip_place_words(text: str) -> tuple[str, set[str], str]:
    used_city: set[str] = set()
    pin = ""
    found_pin = re.search(r"\b(\d{6})\b", text)
    if found_pin:
        pin = found_pin.group(1)
    cleaned = re.sub(r"\b\d{6}\b", " ", text)
    cleaned = re.sub(r"\bKarnataka\b", " ", cleaned, flags=re.I)
    kept = []
    for token in cleaned.split():
        key = token.lower()
        if key in _CITY:
            used_city.add(key)
            continue
        kept.append(token)
    return " ".join(kept).strip(" ,"), used_city, pin


def short_address(address: str = "", pincode: str = "", area: str = "", sub_area: str = "") -> str:
    raw = _clean(address)
    if raw.lower() in _EMPTY:
        place = _clean(sub_area) or _clean(area)
        from .operator_profile import is_operator_instance

        fallback = "" if is_operator_instance() else DEFAULT_ADDRESS
        return place if place and place.lower() not in _EMPTY else fallback

    pin = _clean(pincode)
    used_city: set[str] = set()
    street_parts = []
    for chunk in raw.split(","):
        leftover, cities, found_pin = _strip_place_words(chunk)
        used_city.update(cities)
        pin = pin or found_pin
        if leftover:
            street_parts.append(leftover)

    from .operator_profile import default_town

    town = default_town()
    loc = [town] if town else []
    if "tumkur" in used_city:
        loc.append("Tumkur")
    loc.append("Karnataka" + (f" {pin}" if pin else ""))
    line2 = ", ".join(loc)
    line1 = ", ".join(street_parts).strip(" ,")
    if not line1:
        return line2
    return f"{line1}\n{line2}"


def friendly_plan_name(*names: str) -> str:
    for name in names:
        text = _clean(name)
        if text.lower() in _EMPTY or text.lower() in {"custom plan", "household plan"}:
            continue
        speed = re.search(r"(\d+)\s*M(?:pbs|[pb]ps)", text, re.I)
        if speed and re.search(r"sme|msme", text, re.I):
            return f"{speed.group(1)} Mbps MSME Plan"
        return text
    return "Monthly Plan"


def needed_bill_month(bills, connections, when: date | None = None) -> date:
    when = when or today()
    open_bills = []
    for bill in bills or []:
        status = _clean(bill["status"]).lower()
        if status in {"cancelled", "void", "paid"}:
            continue
        total = int(bill["total_paise"] or 0)
        paid = int(bill["paid_paise"] or 0)
        if total > paid:
            open_bills.append(bill)
    if open_bills:
        def stamp(bill) -> date:
            return parse_date(bill["period_start"]) or parse_date(bill["created_at"]) or date.min

        chosen = max(open_bills, key=stamp)
        start = parse_date(chosen["period_start"]) or parse_date(chosen["created_at"]) or when
        return date(start.year, start.month, 1)

    expiries = []
    for cn in connections or []:
        if _clean(cn["status"]).lower() == "terminated":
            continue
        expiry = parse_date(cn["effective_expiry"] if "effective_expiry" in cn.keys() else None) or parse_date(
            cn["expiry_date"]
        )
        if expiry:
            expiries.append(expiry)
    if expiries:
        soonest = min(expiries)
        return date(soonest.year, soonest.month, 1)
    return date(when.year, when.month, 1)


def _providers(connections) -> list[str]:
    seen: list[str] = []
    for cn in connections or []:
        if _clean(cn["status"]).lower() == "terminated":
            continue
        provider = _clean(cn["provider"]).lower()
        if provider and provider not in seen:
            seen.append(provider)
    if seen:
        return seen
    for cn in connections or []:
        provider = _clean(cn["provider"]).lower()
        if provider and provider not in seen:
            seen.append(provider)
    return seen


def _fmt_doc_date(value: date) -> str:
    return value.strftime("%d/%m/%Y")


def parse_date_mode(raw: str | None) -> str:
    text = (raw or "").strip().lower()
    if text in {"billed", "renewal", "bill", "actual"}:
        return "billed"
    return "today"


def parse_bill_scope(raw: str | None = None, *, arrears: bool = False) -> str:
    text = (raw or "").strip().lower()
    if text in {"unpaid", "arrears", "months"}:
        return "unpaid"
    if text in {"outstanding", "total", "old", "all"}:
        return "outstanding"
    if text in {"added", "manual", "custom", "only"}:
        return "added"
    if text in {"month", "this", "current"}:
        return "month"
    if arrears:
        return "unpaid"
    return "month"


def _old_balance_till_label(bills, unpaid, fallback: date) -> str:
    starts: list[date] = []
    for bill in bills or []:
        start = parse_date(bill["period_start"])
        if start:
            starts.append(date(start.year, start.month, 1))
    if unpaid:
        starts.append(unpaid[0]["month"])
    first = min(starts) if starts else date(fallback.year, fallback.month, 1)
    return f"Old Balance Till {first.strftime('%b-%y')}"


def unpaid_month_rows(bills, monthly_paise: int = 0) -> list[dict]:
    """One row per unpaid calendar month, oldest first. Skip months already paid."""
    paid_starts: set[str] = set()
    for bill in bills or []:
        start = parse_date(bill["period_start"])
        if start is None:
            continue
        status = _clean(bill["status"]).lower()
        left = int(bill["total_paise"] or 0) - int(bill["paid_paise"] or 0)
        if status in {"cancelled", "void"}:
            continue
        if status == "paid" or left <= 0:
            paid_starts.add(start.isoformat())

    by_month: dict[tuple[int, int], dict] = {}
    for bill in bills or []:
        status = _clean(bill["status"]).lower()
        if status in {"cancelled", "void", "paid"}:
            continue
        left = int(bill["total_paise"] or 0) - int(bill["paid_paise"] or 0)
        if left <= 0:
            continue
        start = parse_date(bill["period_start"])
        if start is None or start.isoformat() in paid_starts:
            continue
        key = (start.year, start.month)
        row = by_month.get(key)
        if row is None:
            by_month[key] = {
                "month": date(start.year, start.month, 1),
                "month_key": f"{start.year:04d}-{start.month:02d}",
                "month_label": start.strftime("%b %Y"),
                "renewal_on": start,
                "amount_paise": left,
            }
            continue
        row["amount_paise"] = int(row["amount_paise"]) + left
        if start < row["renewal_on"]:
            row["renewal_on"] = start
    rows = [by_month[key] for key in sorted(by_month)]
    if monthly_paise:
        for row in rows:
            if int(row["amount_paise"] or 0) <= 0:
                row["amount_paise"] = int(monthly_paise)
    return rows


def _invoice_line_amount(invoices, month: date) -> str:
    key = month.strftime("%Y-%m")
    for inv in invoices or []:
        received = parse_date(inv["receipt_date"])
        if received and received.strftime("%Y-%m") == key:
            return fmt_rs_invoice(inv["gross_amount"])
        created = parse_date(inv["created_at"])
        if created and created.strftime("%Y-%m") == key:
            return fmt_rs_invoice(inv["gross_amount"])
    return ""


def parse_doc_kind(raw: str | None, *, default: str = "invoice") -> str:
    text = (raw or "").strip().lower()
    if text in {"estimate", "est", "quote"}:
        return "estimate"
    if text in {"invoice", "bill", "inv"}:
        return "invoice"
    return default if default in {"invoice", "estimate"} else "invoice"


def parse_services(raw) -> list[str]:
    text = (raw or "").strip().lower().replace("cable tv", "").replace("cable", "")
    if text in {"both", "all"}:
        return ["railtel", "hathway"]
    found: list[str] = []
    if "railtel" in text or "railwire" in text:
        found.append("railtel")
    if "hathway" in text:
        found.append("hathway")
    if "gtpl" in text:
        found.append("gtpl")
    if "iptv" in text or text == "ant":
        found.append("iptv")
    if "ott" in text or "smartplay" in text:
        found.append("ott")
    if found:
        return found
    if text in _SERVICE:
        return [text]
    return []


def _kind_fields(kind: str) -> dict:
    if kind == "estimate":
        return {"doc_kind": "estimate", "doc_title": "Estimate"}
    return {"doc_kind": "invoice", "doc_title": "Invoice"}


def payment_details(conn: sqlite3.Connection | None = None) -> dict:
    """Bank and UPI details printed on estimates.

    VK Digital keeps its own account. Another operator copy uses only the
    details that operator entered.
    """
    from .config import settings
    from .operator_profile import brand_name, is_operator_instance

    if not is_operator_instance():
        return {
            "bank_name": BANK_NAME,
            "bank_account": BANK_ACCOUNT,
            "bank_ifsc": BANK_IFSC,
            "upi_id": UPI_ID,
            "upi_name": UPI_NAME,
        }

    def _read(owned: sqlite3.Connection) -> dict:
        upi_id = get_setting(owned, _PAY_SETTING["upi_id"], "").strip()
        upi_name = get_setting(owned, _PAY_SETTING["upi_name"], "").strip()
        if not upi_id:
            upi_id = (get_setting(owned, "public_pay_upi_vpa", "") or settings.upi_vpa or "").strip()
        if not upi_name:
            upi_name = (
                get_setting(owned, "public_pay_upi_payee", "")
                or settings.upi_payee_name
                or brand_name()
            ).strip()
        return {
            "bank_name": get_setting(owned, _PAY_SETTING["bank_name"], "").strip(),
            "bank_account": get_setting(owned, _PAY_SETTING["bank_account"], "").strip(),
            "bank_ifsc": get_setting(owned, _PAY_SETTING["bank_ifsc"], "").strip(),
            "upi_id": upi_id,
            "upi_name": upi_name,
        }

    if conn is not None:
        return _read(conn)
    from .db import connection

    with connection() as owned:
        return _read(owned)


def save_payment_details(
    conn: sqlite3.Connection,
    *,
    bank_name: str = "",
    bank_account: str = "",
    bank_ifsc: str = "",
    upi_id: str = "",
    upi_name: str = "",
) -> dict:
    from .db import set_setting
    from .operator_profile import is_operator_instance

    if not is_operator_instance():
        return payment_details(conn)
    values = {
        "bank_name": (bank_name or "").strip(),
        "bank_account": re.sub(r"\s+", "", bank_account or ""),
        "bank_ifsc": (bank_ifsc or "").strip().upper(),
        "upi_id": (upi_id or "").strip(),
        "upi_name": (upi_name or "").strip(),
    }
    for key, value in values.items():
        set_setting(conn, _PAY_SETTING[key], value)
    return values


def payment_details_error(details: dict, *, include_bank: bool) -> str:
    from .operator_profile import is_operator_instance

    if not is_operator_instance():
        return ""
    if include_bank:
        if not details.get("bank_account"):
            return "Enter the bank account number for this estimate."
        if not details.get("bank_name"):
            return "Enter the bank account name for this estimate."
        return ""
    if not details.get("upi_id"):
        return "Enter the PhonePe or UPI ID for this estimate."
    return ""


def bill_upi_uri(upi_id: str | None = None, upi_name: str | None = None) -> str:
    """UPI collect string for the bill QR. Keep @ in the VPA; PhonePe rejects %40."""
    from .operator_profile import brand_name, is_operator_instance

    details = payment_details()
    pay_id = (upi_id if upi_id is not None else details["upi_id"]).strip()
    pay_name = (upi_name if upi_name is not None else details["upi_name"]).strip()
    fallback = brand_name() if is_operator_instance() else "VK Digital"
    if not pay_id:
        return ""
    name = re.sub(r"[^A-Za-z0-9 ._-]+", " ", pay_name)
    name = re.sub(r"\s+", " ", name).strip()[:50] or fallback
    return f"upi://pay?pa={pay_id}&pn={quote(name)}&cu=INR"


def upi_qr_data_uri(upi_id: str | None = None, upi_name: str | None = None) -> str:
    import qrcode

    uri = bill_upi_uri(upi_id, upi_name)
    if not uri:
        return ""
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(uri)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    buf = BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def attach_upi_qr(doc: dict) -> dict:
    doc["upi_qr_src"] = upi_qr_data_uri()
    return doc


def _operator_office() -> dict | None:
    from .operator_profile import brand_name, brand_phone, is_operator_instance, load_profile

    if not is_operator_instance():
        return None
    profile = load_profile()
    name = brand_name()
    phone = brand_phone()
    pay = payment_details()
    upi = pay["upi_id"]
    payee = pay["upi_name"] or name
    terms = [
        "Amount is payable on or before the renewal date. This will keep us to provider better services and Service may not be interrupted for unpaid payment.",
        "This bill is for the particulars above. Old balance, if shown, is payable with the current charges.",
        "Pay by UPI or bank transfer using the details on this bill. Once payment made via QR or account please notify us on whatsapp or by calling us.",
        f"STB, ONTs and related equipment remain {name} property unless sold on this bill. Loss or damage is charged at replacement cost.",
        f"Plan, speed and packaging follow the provider and may change. Raise billing queries with {name} within 7 days of this invoice.",
        "Reconnection after disconnection may attract a fee.",
    ]
    return {
        "office_name": name,
        "office_near": "",
        "office_street": str(profile.get("place") or "").strip(),
        "office_phone": phone,
        "office_email": "",
        "office_web": "",
        "bank_name": pay["bank_name"],
        "bank_account": pay["bank_account"],
        "bank_ifsc": pay["bank_ifsc"],
        "upi_id": upi,
        "upi_name": payee,
        "bill_terms": terms,
    }


def _office_fields(conn: sqlite3.Connection | None, *, include_bank: bool) -> dict:
    operator = _operator_office()
    if operator is not None:
        pay = payment_details(conn)
        operator.update(pay)
        use_bank = bool(include_bank and pay["bank_account"])
        return {
            "generated_on": today().strftime("%d/%m/%Y"),
            **operator,
            "include_bank": use_bank,
            "upi_qr_src": "" if use_bank else upi_qr_data_uri(pay["upi_id"], pay["upi_name"]),
        }
    phone = OFFICE_PHONE
    if conn is not None:
        phone = get_setting(conn, "ant_iptv_phone") or OFFICE_PHONE
    return {
        "generated_on": today().strftime("%d/%m/%Y"),
        "office_name": OFFICE_NAME,
        "office_near": OFFICE_NEAR,
        "office_street": OFFICE_STREET,
        "office_phone": phone,
        "office_email": OFFICE_EMAIL,
        "office_web": OFFICE_WEB,
        "include_bank": bool(include_bank),
        "bank_name": BANK_NAME,
        "bank_account": BANK_ACCOUNT,
        "bank_ifsc": BANK_IFSC,
        "upi_id": UPI_ID,
        "upi_name": UPI_NAME,
        "bill_terms": BILL_TERMS,
        "upi_qr_src": upi_qr_data_uri(),
    }


def _service_label(providers: list[str]) -> str:
    from .operator_profile import brand_name

    return " · ".join(_SERVICE.get(p, PROVIDER_LABELS_VIEW.get(p, p.title())) for p in providers) or brand_name()


def parse_extra_particulars(names, amounts, descriptions=None) -> list[dict]:
    if isinstance(names, str):
        names = [names]
    if isinstance(amounts, str):
        amounts = [amounts]
    if isinstance(descriptions, str):
        descriptions = [descriptions]
    names = list(names or [])
    amounts = list(amounts or [])
    descriptions = list(descriptions or [])
    extras = []
    for i, name in enumerate(names):
        label = _clean(name)
        if not label:
            continue
        raw = amounts[i] if i < len(amounts) else ""
        paise = to_paise(raw)
        if paise <= 0:
            continue
        extras.append(
            {
                "particulars": label,
                "description": _clean(descriptions[i]) if i < len(descriptions) else "",
                "amount": fmt_rs_whole(paise),
                "amount_paise": paise,
                "kind": "extra",
            }
        )
    return extras


def parse_line_text(particulars, descriptions=None) -> list[dict]:
    if isinstance(particulars, str):
        particulars = [particulars]
    if isinstance(descriptions, str):
        descriptions = [descriptions]
    particulars = list(particulars or [])
    descriptions = list(descriptions or [])
    rows = []
    for i in range(max(len(particulars), len(descriptions))):
        rows.append(
            {
                "particulars": _clean(particulars[i]) if i < len(particulars) else "",
                "description": _clean(descriptions[i]) if i < len(descriptions) else "",
                "has_description": i < len(descriptions),
            }
        )
    return rows


def apply_line_text(doc: dict, rows: list[dict] | None) -> dict:
    lines = list(doc.get("lines") or [])
    for i, row in enumerate(rows or []):
        if i >= len(lines):
            break
        label = _clean((row or {}).get("particulars"))
        if label:
            lines[i]["particulars"] = label
        if (row or {}).get("has_description"):
            lines[i]["description"] = _clean((row or {}).get("description"))
    doc["lines"] = lines
    extras = list(doc.get("extra_lines") or [])
    extra_i = 0
    for line in lines:
        if line.get("kind") != "extra" or extra_i >= len(extras):
            continue
        extras[extra_i]["particulars"] = line.get("particulars") or extras[extra_i].get("particulars")
        extras[extra_i]["description"] = line.get("description") or ""
        extra_i += 1
    if extras:
        doc["extra_lines"] = extras
    if lines:
        doc["particulars"] = lines[0].get("particulars") or doc.get("particulars")
        if len(lines) == 1:
            doc["plan_name"] = lines[0].get("description") or doc.get("plan_name")
    doc["line_text"] = [
        {
            "particulars": line.get("particulars") or "",
            "description": line.get("description") or "",
        }
        for line in lines
    ]
    return doc


def parse_month_key(raw) -> date | None:
    text = _clean(raw)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}", text):
        year, month = int(text[:4]), int(text[5:7])
        if 1 <= month <= 12:
            return date(year, month, 1)
        return None
    parsed = parse_date(text)
    if parsed:
        return date(parsed.year, parsed.month, 1)
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError:
        return None
    return date(parsed.year, parsed.month, 1)


def parse_plan_kind(raw: str | None, *, default: str = "monthly") -> str:
    text = (raw or "").strip().lower()
    if text in {"term", "package", "prepaid", "annual", "multi"}:
        return "term"
    if text in {"monthly", "month", "m"}:
        return "monthly"
    return default if default in {"monthly", "term"} else "monthly"


def parse_iso_day(raw) -> date | None:
    text = _clean(raw)
    if not text:
        return None
    parsed = parse_date(text)
    if parsed:
        return parsed
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _month_end(value: date) -> date:
    nxt = _shift_month(date(value.year, value.month, 1), 1)
    return nxt - timedelta(days=1)


def _add_months(value: date, months: int) -> date:
    index = value.year * 12 + (value.month - 1) + int(months)
    year, month = divmod(index, 12)
    month += 1
    last = _month_end(date(year, month, 1)).day
    return date(year, month, min(value.day, last))


def term_end_from_months(start: date, months: int) -> date:
    return _add_months(start, months) - timedelta(days=1)


def period_span_days(start: date | None, end: date | None) -> int:
    if not isinstance(start, date) or not isinstance(end, date):
        return 0
    return (end - start).days + 1


def is_monthly_span(start: date | None, end: date | None) -> bool:
    days = period_span_days(start, end)
    return 0 < days <= 31


def _fmt_period(start: date | None, end: date | None) -> str:
    if start and end:
        return f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"
    if start:
        return start.strftime("%d %b %Y")
    if end:
        return end.strftime("%d %b %Y")
    return ""


def _plan_prefix(doc_kind: str, plan_kind: str) -> str:
    if doc_kind == "estimate":
        return "Proposed term plan" if plan_kind == "term" else "Proposed plan"
    return "Term Plan" if plan_kind == "term" else "Monthly Plan"


def infer_plan_kind(custom: dict | None, connections, plan_name: str = "") -> str:
    days = int((custom or {}).get("validity_days") or 0)
    if days > 31:
        return "term"
    blob = " ".join(
        [
            plan_name or "",
            (custom or {}).get("name") or "",
            (custom or {}).get("details") or "",
            *[
                str(cn["upstream_plan_name"] or cn["package_name"] or "")
                for cn in (connections or [])
            ],
        ]
    )
    if re.search(r"(?:\bx\s*(?:3|6|7|10|12)\b|[x×]\s*\d+\s*M\b|\bterm\b)", blob, re.I):
        return "term"
    for cn in connections or []:
        vd = int(cn["validity_days"] or 0) or int(
            cn["package_validity_days"] if "package_validity_days" in cn.keys() else 0
        )
        if vd > 31:
            return "term"
    return "monthly"


def _row_get(row, key, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    keys = row.keys()
    return row[key] if key in keys else default


def connection_expiry_date(cn) -> date | None:
    return (
        parse_date(_row_get(cn, "subscription_expiry"))
        or parse_date(_row_get(cn, "effective_expiry"))
        or parse_date(_row_get(cn, "expiry_date"))
    )


def plan_validity_days(
    custom: dict | None,
    connections,
    connection_id: str = "",
) -> int:
    wanted = _clean(connection_id)
    if wanted.isdigit():
        cid = int(wanted)
        for cn in connections or []:
            if int(_row_get(cn, "id") or 0) != cid:
                continue
            days = int(_row_get(cn, "validity_days") or 0) or int(
                _row_get(cn, "package_validity_days") or 0
            )
            if days > 0:
                return days
    days = int((custom or {}).get("validity_days") or 0)
    if days > 0:
        return days
    best = 0
    for cn in connections or []:
        if _clean(_row_get(cn, "status")).lower() == "terminated":
            continue
        vd = int(_row_get(cn, "validity_days") or 0) or int(
            _row_get(cn, "package_validity_days") or 0
        )
        best = max(best, vd)
    return best


def _active_connections(connections, connection_id: str = ""):
    wanted = _clean(connection_id)
    rows = []
    for cn in connections or []:
        if _clean(_row_get(cn, "status")).lower() == "terminated":
            continue
        if wanted.isdigit() and int(_row_get(cn, "id") or 0) != int(wanted):
            continue
        rows.append(cn)
    return rows


def renewed_period_from_bills(bills, connection_id: str = "") -> tuple[date | None, date | None]:
    """Latest renewal/custom-plan bill period (renewed date → paid through)."""
    wanted = _clean(connection_id)
    best = None
    for bill in bills or []:
        source = _clean(_row_get(bill, "source")).lower()
        status = _clean(_row_get(bill, "status")).lower()
        if status == "cancelled":
            continue
        if source in {"bix_sync", "opening", "adjustment"}:
            continue
        start = parse_date(_row_get(bill, "period_start"))
        end = parse_date(_row_get(bill, "period_end"))
        if not start:
            continue
        if wanted.isdigit():
            bill_conn = _row_get(bill, "connection_id")
            if bill_conn is not None and str(bill_conn).isdigit() and int(bill_conn) != int(wanted):
                continue
        stamp = parse_datetime(_row_get(bill, "created_at")) or start
        score = (stamp, int(_row_get(bill, "id") or 0))
        if best is None or score > best[0]:
            best = (score, start, end)
    if best is None:
        return None, None
    return best[1], best[2]


def period_from_plan(
    connections,
    custom: dict | None,
    month: date,
    plan_kind: str,
    *,
    bills=None,
    connection_id: str = "",
) -> tuple[date, date, int, str]:
    """From = renewed date; To = renewed + plan days (or connection expiry).

    Prefers the latest renewal bill period, then connection expiry + plan
    validity days already stored on the customer plan / connection / package.
    """
    rows = _active_connections(connections, connection_id)
    days = plan_validity_days(custom, connections, connection_id)
    bill_from, bill_to = renewed_period_from_bills(bills, connection_id)
    expires = [d for d in (connection_expiry_date(cn) for cn in rows) if d]
    to_date = bill_to or (max(expires) if expires else None)
    from_date = bill_from
    source = "bill" if bill_from else ""

    if plan_kind == "monthly" and days <= 31:
        if from_date and to_date:
            return from_date, to_date, days or ((to_date - from_date).days + 1), source or "bill"
        start = date(month.year, month.month, 1)
        return start, _month_end(start), days or 30, "month"

    if days <= 0:
        days = 30 if plan_kind == "monthly" else 0
    # A term bill must not reuse a monthly renewed/expiry window.
    if plan_kind == "term" and days <= 31:
        if from_date and to_date and is_monthly_span(from_date, to_date):
            to_date = None
        days = 0
    if to_date and days > 31 and from_date is None:
        from_date = to_date - timedelta(days=max(days - 1, 0))
        source = "expiry"
    elif to_date and days > 0 and from_date is None and plan_kind == "monthly":
        from_date = to_date - timedelta(days=max(days - 1, 0))
        source = "expiry"
    if from_date and days > 31 and to_date is None:
        to_date = from_date + timedelta(days=max(days - 1, 0))
        source = source or "validity"
    if from_date and to_date and days <= 0:
        days = (to_date - from_date).days + 1
        source = source or "expiry"
    if from_date is None or to_date is None:
        start = from_date or date(month.year, month.month, 1)
        if plan_kind == "monthly":
            end = _month_end(start)
            return start, end, days or 30, "month"
        if days > 31:
            end = start + timedelta(days=max(days - 1, 0))
            return start, end, days, source or "validity"
        # Term with unknown length: keep From, leave To empty for the form to fill.
        return start, start, 0, "term"
    if from_date > to_date:
        from_date, to_date = to_date, from_date
    return from_date, to_date, days or ((to_date - from_date).days + 1), source or "plan"


def default_bill_period(
    connections,
    custom: dict | None,
    month: date,
    plan_kind: str,
    *,
    bills=None,
    connection_id: str = "",
) -> tuple[date, date]:
    start, end, _days, _source = period_from_plan(
        connections,
        custom,
        month,
        plan_kind,
        bills=bills,
        connection_id=connection_id,
    )
    return start, end


def connection_choices(
    connections,
    custom: dict | None = None,
    month: date | None = None,
    plan_kind: str = "monthly",
    bills=None,
) -> list[dict]:
    rows = []
    month = month or today()
    for cn in connections or []:
        if _clean(cn["status"]).lower() == "terminated":
            continue
        provider = _clean(cn["provider"]).title() or "Connection"
        uid = _clean(cn["upstream_id"])
        plan = _clean(cn["upstream_plan_name"] or cn["package_name"] or "")
        label = " · ".join(part for part in (provider, uid, plan) if part)
        start, end, days, source = period_from_plan(
            [cn],
            custom,
            month,
            plan_kind,
            bills=bills,
            connection_id=str(cn["id"]),
        )
        rows.append(
            {
                "id": int(cn["id"]),
                "label": label or f"Connection {cn['id']}",
                "provider": _clean(cn["provider"]).lower(),
                "upstream_id": uid,
                "period_from": start.isoformat() if start else "",
                "period_to": end.isoformat() if end else "",
                "validity_days": days,
                "period_source": source,
            }
        )
    return rows


def connection_label_for(choices: list[dict], raw_id) -> str:
    text = _clean(raw_id)
    if not text or text in {"0", "all", "combo"}:
        return ""
    if not text.isdigit():
        return text
    wanted = int(text)
    for row in choices or []:
        if int(row["id"]) == wanted:
            return row["label"]
    return ""


def parse_old_months(
    months,
    amounts,
    plans=None,
    kinds=None,
    froms=None,
    tos=None,
    conns=None,
) -> list[dict]:
    if isinstance(months, str):
        months = [months]
    if isinstance(amounts, str):
        amounts = [amounts]
    if isinstance(plans, str):
        plans = [plans]
    if isinstance(kinds, str):
        kinds = [kinds]
    if isinstance(froms, str):
        froms = [froms]
    if isinstance(tos, str):
        tos = [tos]
    if isinstance(conns, str):
        conns = [conns]
    months = list(months or [])
    amounts = list(amounts or [])
    plans = list(plans or [])
    kinds = list(kinds or [])
    froms = list(froms or [])
    tos = list(tos or [])
    conns = list(conns or [])
    count = max(len(months), len(froms), len(amounts), len(plans), len(conns), len(kinds))
    rows = []
    for i in range(count):
        from_date = parse_iso_day(froms[i] if i < len(froms) else "")
        to_date = parse_iso_day(tos[i] if i < len(tos) else "")
        month = parse_month_key(months[i] if i < len(months) else "")
        if month is None and from_date:
            month = date(from_date.year, from_date.month, 1)
        if month is None and to_date:
            month = date(to_date.year, to_date.month, 1)
        if month is None:
            continue
        key = month.strftime("%Y-%m")
        conn_id = _clean(conns[i] if i < len(conns) else "")
        paise = to_paise(amounts[i] if i < len(amounts) else "")
        if paise <= 0:
            continue
        plan = _clean(plans[i] if i < len(plans) else "")
        kind = parse_plan_kind(kinds[i] if i < len(kinds) else "", default="monthly")
        if from_date is None:
            from_date = month
        if to_date is None:
            # Keep term open until build_estimate can fill from the connection/plan days.
            to_date = _month_end(month) if kind == "monthly" else None
        label_date = to_date if kind == "term" and to_date else month
        rows.append(
            {
                "month": month,
                "month_key": key,
                "month_label": label_date.strftime("%b %Y"),
                "plan": plan,
                "amount_paise": paise,
                "plan_kind": kind,
                "period_from": from_date,
                "period_to": to_date,
                "connection_id": conn_id,
                "row_index": i,
            }
        )
    rows.sort(
        key=lambda row: (
            row["month_key"],
            row.get("connection_id") or "",
            int(row.get("row_index") or 0),
        )
    )
    return rows


def parse_merge_months(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "yes", "true", "on", "merge"}


def _shift_month(value: date, steps: int = 1) -> date:
    index = value.year * 12 + (value.month - 1) + steps
    return date(index // 12, index % 12 + 1, 1)


def _months_consecutive(left: dict, right: dict) -> bool:
    a = left.get("month")
    b = right.get("month")
    if not isinstance(a, date) or not isinstance(b, date):
        return False
    return _shift_month(a, 1) == b


def merge_month_lines(lines: list[dict], *, merge: bool = False) -> list[dict]:
    """Collapse consecutive same-plan/same-rate month rows into one range line."""
    if not merge:
        return list(lines or [])
    month_lines = [line for line in (lines or []) if line.get("kind") == "month"]
    other_lines = [line for line in (lines or []) if line.get("kind") != "month"]
    if not month_lines:
        return list(lines or [])
    groups: list[list[dict]] = []
    for line in month_lines:
        if not groups:
            groups.append([line])
            continue
        prev = groups[-1][-1]
        # Term rows stay one line each — merge is only for consecutive monthly rates.
        if (prev.get("plan_kind") or "monthly") == "term" or (line.get("plan_kind") or "monthly") == "term":
            groups.append([line])
            continue
        same_rate = int(prev.get("amount_paise") or 0) == int(line.get("amount_paise") or 0)
        same_plan = _clean(prev.get("description")) == _clean(line.get("description"))
        same_conn = _clean(prev.get("connection_label")) == _clean(line.get("connection_label"))
        if same_rate and same_plan and same_conn and _months_consecutive(prev, line):
            groups[-1].append(line)
        else:
            groups.append([line])
    merged: list[dict] = []
    for group in groups:
        if len(group) == 1:
            merged.append(dict(group[0]))
            continue
        first, last = group[0], group[-1]
        count = len(group)
        rate_paise = int(first.get("amount_paise") or 0)
        rate_rs = int(round(rate_paise / 100))
        total_paise = rate_paise * count
        plan = _clean(first.get("description")) or "Monthly Plan"
        period_from = first.get("period_from")
        period_to = last.get("period_to")
        merged.append(
            {
                "particulars": f"{first['month_label']} - {last['month_label']}",
                "description": f"{plan} ({rate_rs}X {count})",
                "amount": fmt_rs_whole(total_paise),
                "amount_paise": total_paise,
                "kind": "month",
                "merged": True,
                "month": first.get("month"),
                "month_key": first.get("month_key"),
                "month_label": f"{first['month_label']} - {last['month_label']}",
                "plan_kind": first.get("plan_kind") or "monthly",
                "period_from": period_from,
                "period_to": period_to,
                "period_label": _fmt_period(period_from, period_to),
                "connection_id": first.get("connection_id") or "",
                "connection_label": first.get("connection_label") or "",
            }
        )
    return other_lines + merged


def _estimate_options_query(
    extras: list[dict] | None,
    old_months: list[dict] | None,
    *,
    merge_months: bool = False,
    plan_kind: str = "",
    period_from: date | None = None,
    period_to: date | None = None,
    connection_id: str = "",
    line_text: list[dict] | None = None,
) -> str:
    pairs: list[tuple[str, str]] = []
    for line in extras or []:
        rupees = int(round(int(line.get("amount_paise") or 0) / 100))
        pairs.append(("xname", line.get("particulars") or ""))
        pairs.append(("xdesc", line.get("description") or ""))
        pairs.append(("xamt", str(rupees)))
        if line.get("connection_id"):
            pairs.append(("xconn", str(line.get("connection_id"))))
        else:
            pairs.append(("xconn", ""))
    for row in old_months or []:
        rupees = int(round(int(row.get("amount_paise") or 0) / 100))
        pairs.append(("omonth", row.get("month_key") or ""))
        pairs.append(("oplan", row.get("plan") or ""))
        pairs.append(("oamt", str(rupees)))
        pairs.append(("okind", row.get("plan_kind") or "monthly"))
        start = row.get("period_from")
        end = row.get("period_to")
        pairs.append(("ofrom", start.isoformat() if isinstance(start, date) else ""))
        pairs.append(("oto", end.isoformat() if isinstance(end, date) else ""))
        pairs.append(("oconn", str(row.get("connection_id") or "")))
    if merge_months:
        pairs.append(("merge", "1"))
    if plan_kind:
        pairs.append(("ptype", plan_kind))
    if isinstance(period_from, date):
        pairs.append(("pfrom", period_from.isoformat()))
    if isinstance(period_to, date):
        pairs.append(("pto", period_to.isoformat()))
    if connection_id:
        pairs.append(("pconn", str(connection_id)))
    for row in line_text or []:
        pairs.append(("lpart", row.get("particulars") or ""))
        pairs.append(("ldesc", row.get("description") or ""))
    return urlencode(pairs).replace("&", "&amp;") if pairs else ""


def apply_extra_particulars(doc: dict, extras: list[dict] | None) -> dict:
    extras = list(extras or [])
    doc.setdefault("lines", [])
    extra_paise = 0
    for line in extras:
        doc["lines"].append(line)
        extra_paise += int(line["amount_paise"] or 0)
    if extra_paise:
        total = int(doc.get("amount_paise") or 0) + extra_paise
        doc["amount_paise"] = total
        doc["total_amount"] = fmt_rs_whole(total)
        doc["amount_words"] = amount_in_words(total)
        if len(doc["lines"]) == 1:
            doc["line_amount"] = doc["lines"][0]["amount"]
    doc["extra_lines"] = extras
    doc["extra_query"] = _estimate_options_query(
        extras,
        doc.get("old_months") or [],
        merge_months=bool(doc.get("merge_months")),
        plan_kind=doc.get("plan_kind") or "",
        period_from=doc.get("period_from"),
        period_to=doc.get("period_to"),
        connection_id=str(doc.get("connection_id") or ""),
        line_text=doc.get("line_text") or [],
    )
    return doc


def refresh_estimate_query(doc: dict) -> dict:
    doc["extra_query"] = _estimate_options_query(
        doc.get("extra_lines") or [],
        doc.get("old_months") or [],
        merge_months=bool(doc.get("merge_months")),
        plan_kind=doc.get("plan_kind") or "",
        period_from=doc.get("period_from"),
        period_to=doc.get("period_to"),
        connection_id=str(doc.get("connection_id") or ""),
        line_text=doc.get("line_text") or [],
    )
    return doc


def build_estimate(
    conn: sqlite3.Connection,
    customer_id: int,
    *,
    include_bank: bool = False,
    kind: str = "invoice",
    date_mode: str = "today",
    include_arrears: bool = False,
    bill_scope: str = "month",
    extras: list[dict] | None = None,
    old_months: list[dict] | None = None,
    merge_months: bool = False,
    plan_kind: str = "",
    period_from: date | None = None,
    period_to: date | None = None,
    connection_id: str = "",
    line_text: list[dict] | None = None,
) -> dict | None:
    customer = repo.get_customer(conn, customer_id)
    if customer is None:
        return None
    connections = repo.customer_connections(conn, customer_id)
    bills = conn.execute(
        "SELECT * FROM bills WHERE customer_id = ? "
        "AND NOT (status = 'cancelled' AND source = 'bix_sync') "
        "ORDER BY id DESC",
        (customer_id,),
    ).fetchall()
    invoices = repo.customer_railtel_invoices(conn, customer_id, limit=24)
    custom = billing.customer_custom_plan(conn, customer_id) or {}
    monthly_paise = int(billing.customer_collect_paise(conn, customer_id, connections=connections) or 0)
    unpaid = unpaid_month_rows(bills, monthly_paise)
    month = unpaid[-1]["month"] if unpaid else needed_bill_month(bills, connections)
    providers = _providers(connections)
    plan = friendly_plan_name(
        custom.get("name") or "",
        custom.get("details") or "",
        *((cn["upstream_plan_name"] or cn["package_name"] or "") for cn in connections),
    )
    doc_kind = parse_doc_kind(kind)
    inferred_kind = infer_plan_kind(custom, connections, plan)
    chosen_kind = parse_plan_kind(plan_kind, default=inferred_kind)
    prefix = _plan_prefix(doc_kind, chosen_kind)
    chosen_conn = _clean(connection_id)
    choices = connection_choices(
        connections,
        custom,
        month,
        chosen_kind,
        bills=bills,
    )
    combo = len(choices) > 1
    default_from, default_to, period_days, period_source = period_from_plan(
        connections,
        custom,
        month,
        chosen_kind,
        bills=bills,
        connection_id=chosen_conn,
    )
    use_from = period_from or default_from
    use_to = period_to or default_to
    if (
        chosen_kind == "term"
        and period_to is None
        and is_monthly_span(use_from, use_to)
        and int(period_days or 0) <= 31
    ):
        use_to = None
    if use_from and use_to and use_from > use_to:
        use_from, use_to = use_to, use_from
    chosen_conn_label = connection_label_for(choices, chosen_conn)
    if combo and not chosen_conn_label:
        chosen_conn_label = "Combo · " + " · ".join(
            f"{row['provider'].title()} {row['upstream_id']}".strip() for row in choices
        )
    combo_from, combo_to, combo_days, combo_source = period_from_plan(
        connections,
        custom,
        month,
        chosen_kind,
        bills=bills,
        connection_id="",
    )
    current_key = month.strftime("%Y-%m")
    current_row = next((row for row in unpaid if row["month_key"] == current_key), None)
    if current_row is None:
        renewal_on = month
        for bill in bills or []:
            start = parse_date(bill["period_start"])
            if start and start.strftime("%Y-%m") == current_key:
                renewal_on = start
                break
        else:
            for cn in connections or []:
                expiry = parse_date(
                    cn["effective_expiry"] if "effective_expiry" in cn.keys() else None
                ) or parse_date(cn["expiry_date"])
                if expiry and expiry.strftime("%Y-%m") == current_key:
                    renewal_on = expiry
                    break
        current_row = {
            "month": month,
            "month_key": current_key,
            "month_label": month.strftime("%b %Y"),
            "renewal_on": renewal_on,
            "amount_paise": monthly_paise,
        }
    ledger = billing.customer_ledger(conn, customer_id)
    net_due = max(0, int(ledger["net_due_paise"] or 0))
    unpaid_sum = sum(int(row["amount_paise"] or 0) for row in unpaid)
    old_paise = max(0, net_due - unpaid_sum)
    scope = parse_bill_scope(bill_scope, arrears=include_arrears)
    if scope == "outstanding" and old_paise <= 0:
        scope = "unpaid" if len(unpaid) > 1 else "month"
    if scope == "unpaid" and len(unpaid) <= 1:
        scope = "month"
    old_label = _old_balance_till_label(bills, unpaid, month)
    manual_months = list(old_months or [])
    do_merge = bool(merge_months)
    lines = []
    total_paise = 0
    if scope == "outstanding" and old_paise > 0:
        lines.append(
            {
                "particulars": old_label,
                "description": "Previous dues",
                "amount": fmt_rs_whole(old_paise),
                "amount_paise": old_paise,
            }
        )
        total_paise += old_paise
    if scope in {"unpaid", "outstanding"}:
        chosen_rows = list(unpaid)
    elif scope == "added":
        chosen_rows = []
    else:
        chosen_rows = [current_row]
    def _bucket_key(month_key: str, connection_id: str = "", row_index=None) -> str:
        conn_part = _clean(connection_id) or "all"
        if row_index is None:
            return f"{month_key}:{conn_part}"
        return f"{month_key}:{conn_part}:{int(row_index)}"

    by_key: dict[str, dict] = {}
    for row in chosen_rows:
        key = _bucket_key(row["month_key"], chosen_conn)
        by_key[key] = {
            "month": row["month"],
            "month_key": row["month_key"],
            "month_label": row["month_label"],
            "plan": plan,
            "amount_paise": int(row["amount_paise"] or monthly_paise or 0),
            "from_bills": True,
            "plan_kind": chosen_kind,
            "period_from": use_from
            or (
                date(row["month"].year, row["month"].month, 1)
                if chosen_kind == "monthly"
                else None
            ),
            "period_to": use_to
            or (_month_end(row["month"]) if chosen_kind == "monthly" else None),
            "connection_id": chosen_conn,
            "connection_label": chosen_conn_label,
        }
    for i, row in enumerate(manual_months):
        row_conn = _clean(row.get("connection_id"))
        row_kind = parse_plan_kind(row.get("plan_kind"), default=chosen_kind)
        # Same calendar month + same connection can replace the auto line; different
        # connections (or blank connection rows) stay as separate invoice lines.
        key = _bucket_key(row["month_key"], row_conn, None if row_conn else i)
        if key in by_key and row_conn:
            by_key[key]["amount_paise"] = int(row["amount_paise"] or 0)
            if row.get("plan"):
                by_key[key]["plan"] = row["plan"]
            if row.get("plan_kind"):
                by_key[key]["plan_kind"] = row["plan_kind"]
            if row.get("period_from"):
                by_key[key]["period_from"] = row["period_from"]
            if row.get("period_to"):
                by_key[key]["period_to"] = row["period_to"]
            by_key[key]["connection_id"] = row_conn
            by_key[key]["connection_label"] = connection_label_for(choices, row_conn)
            by_key[key]["from_bills"] = False
            continue
        row_from = row.get("period_from")
        row_to = row.get("period_to")
        if row_kind == "monthly":
            row_from = row_from or row["month"]
            row_to = row_to or _month_end(row["month"])
        else:
            days = plan_validity_days(custom, connections, row_conn)
            if row_conn:
                c_from, c_to, c_days, _src = period_from_plan(
                    connections,
                    custom,
                    row["month"],
                    row_kind,
                    bills=bills,
                    connection_id=row_conn,
                )
                row_from = row_from or c_from
                if not row_to and c_to and not is_monthly_span(c_from, c_to):
                    row_to = c_to
                days = days or c_days
            else:
                row_from = row_from or use_from
                if not row_to and use_to and not is_monthly_span(use_from, use_to):
                    row_to = use_to
            if row_from and (not row_to or is_monthly_span(row_from, row_to) or row_to <= row_from):
                if days > 31:
                    row_to = row_from + timedelta(days=max(days - 1, 0))
                elif row_to and is_monthly_span(row_from, row_to):
                    # Term rows must not keep a monthly To date when length is unknown.
                    row_to = None
        month_label = row.get("month_label") or row["month"].strftime("%b %Y")
        if row_kind == "term" and isinstance(row_to, date):
            month_label = row_to.strftime("%b %Y")
        by_key[key] = {
            "month": row["month"],
            "month_key": row["month_key"],
            "month_label": month_label,
            "plan": row.get("plan") or plan,
            "amount_paise": int(row["amount_paise"] or 0),
            "from_bills": False,
            "plan_kind": row_kind,
            "period_from": row_from,
            "period_to": row_to,
            "connection_id": row_conn,
            "connection_label": connection_label_for(choices, row_conn)
            or (chosen_conn_label if not row_conn else ""),
        }
    ordered_months = [by_key[key] for key in sorted(by_key)]
    for row in ordered_months:
        amount = int(row["amount_paise"] or 0)
        if amount <= 0:
            continue
        row_plan = _clean(row.get("plan")) or plan
        row_kind = parse_plan_kind(row.get("plan_kind"), default=chosen_kind)
        row_prefix = _plan_prefix(doc_kind, row_kind)
        invoice_amount = ""
        if row.get("from_bills") and "railtel" in providers:
            invoice_amount = _invoice_line_amount(invoices, row["month"])
        period_from_row = row.get("period_from")
        period_to_row = row.get("period_to")
        month_label = row.get("month_label") or ""
        if row_kind == "term" and isinstance(period_to_row, date):
            month_label = period_to_row.strftime("%b %Y")
        lines.append(
            {
                "particulars": f"{row_prefix}–{month_label}",
                "description": row_plan,
                "amount": invoice_amount or fmt_rs_whole(amount),
                "amount_paise": amount,
                "kind": "month",
                "month": row["month"],
                "month_key": row["month_key"],
                "month_label": month_label,
                "plan_kind": row_kind,
                "period_from": period_from_row,
                "period_to": period_to_row,
                "period_label": _fmt_period(period_from_row, period_to_row),
                "connection_id": row.get("connection_id") or "",
                "connection_label": row.get("connection_label") or "",
            }
        )
        total_paise += amount
    lines = merge_month_lines(lines, merge=do_merge)
    total_paise = sum(int(line.get("amount_paise") or 0) for line in lines)
    billed_on = current_row["renewal_on"] if isinstance(current_row["renewal_on"], date) else month
    use_billed = parse_date_mode(date_mode) == "billed"
    doc_date = billed_on if use_billed else today()
    arrears_total = unpaid_sum
    doc = {
        "customer_id": customer_id,
        "customer_name": _clean(customer["name"]),
        "address_lines": short_address(
            customer["address"] or "",
            customer["pincode"] or "",
            customer["area"] or "",
            customer["sub_area"] or "",
        ).split("\n"),
        "month_label": current_row["month_label"],
        "particulars": lines[0]["particulars"] if lines else f"{prefix}–{current_row['month_label']}",
        "plan_name": plan,
        "plan_kind": chosen_kind,
        "inferred_plan_kind": inferred_kind,
        "period_from": use_from,
        "period_to": use_to,
        "period_from_iso": use_from.isoformat() if use_from else "",
        "period_to_iso": use_to.isoformat() if use_to else "",
        "period_label": _fmt_period(use_from, use_to),
        "period_days": period_days,
        "period_source": period_source,
        "plan_period_from_iso": default_from.isoformat() if default_from else "",
        "plan_period_to_iso": default_to.isoformat() if default_to else "",
        "combo_period_from_iso": combo_from.isoformat() if combo_from else "",
        "combo_period_to_iso": combo_to.isoformat() if combo_to else "",
        "combo_period_days": combo_days,
        "combo_period_source": combo_source,
        "connection_id": chosen_conn,
        "connection_choices": choices,
        "show_connection_option": combo,
        "lines": lines,
        "amount_paise": total_paise,
        "line_amount": lines[0]["amount"] if len(lines) == 1 else fmt_rs_whole(total_paise),
        "total_amount": fmt_rs_whole(total_paise),
        "amount_words": amount_in_words(total_paise),
        "providers": providers,
        "service_label": _service_label(providers),
        "source": "customer",
        "date_mode": "billed" if use_billed else "today",
        "bill_scope": scope,
        "include_arrears": scope == "unpaid",
        "merge_months": do_merge,
        "old_months": manual_months,
        "today_label": _fmt_doc_date(today()),
        "billed_label": _fmt_doc_date(billed_on),
        "unpaid_months": unpaid,
        "unpaid_count": len(unpaid),
        "unpaid_month_labels": " · ".join(row["month_label"] for row in unpaid),
        "this_month_amount": fmt_rs_whole(int(current_row["amount_paise"] or monthly_paise or 0)),
        "arrears_total": fmt_rs_whole(arrears_total) if unpaid else fmt_rs_whole(0),
        "old_balance_paise": old_paise,
        "old_balance": fmt_rs_whole(old_paise),
        "old_balance_label": old_label,
        "outstanding_total": fmt_rs_whole(net_due),
        "show_unpaid_option": len(unpaid) > 1,
        "show_outstanding_option": old_paise > 0,
    }
    doc.update(_kind_fields(doc_kind))
    doc.update(_office_fields(conn, include_bank=include_bank))
    doc["generated_on"] = _fmt_doc_date(doc_date)
    apply_extra_particulars(doc, extras)
    apply_line_text(doc, line_text)
    refresh_estimate_query(doc)
    doc["prepare_href"] = prepare_options_href(doc)
    return doc


def extras_form_rows(extras: list[dict] | None) -> list[dict]:
    rows = []
    for line in extras or []:
        paise = int(line.get("amount_paise") or 0)
        if paise <= 0:
            continue
        rows.append(
            {
                "name": line.get("particulars") or "",
                "description": line.get("description") or "",
                "amount": str(int(round(paise / 100))),
            }
        )
    return rows


def old_months_form_rows(old_months: list[dict] | None) -> list[dict]:
    """Shape saved old-month rows for the prepare-form JS."""
    rows = []
    for row in old_months or []:
        paise = int(row.get("amount_paise") or 0)
        if paise <= 0:
            continue
        start = row.get("period_from")
        end = row.get("period_to")
        rows.append(
            {
                "month": row.get("month_key") or "",
                "plan": row.get("plan") or "",
                "amount": str(int(round(paise / 100))),
                "kind": row.get("plan_kind") or "monthly",
                "from": start.isoformat() if isinstance(start, date) else "",
                "to": end.isoformat() if isinstance(end, date) else "",
                "conn": str(row.get("connection_id") or ""),
            }
        )
    return rows


def prepare_options_href(doc: dict) -> str:
    """Query string to reopen prepare with the same bill options."""
    customer_id = doc.get("customer_id")
    if not customer_id:
        return "/estimates"
    pairs: list[tuple[str, str]] = [
        ("kind", doc.get("doc_kind") or "invoice"),
        ("bank", "1" if doc.get("include_bank") else "0"),
        ("date", doc.get("date_mode") or "today"),
        ("scope", doc.get("bill_scope") or "month"),
    ]
    extra = _estimate_options_query(
        doc.get("extra_lines") or [],
        doc.get("old_months") or [],
        merge_months=bool(doc.get("merge_months")),
        plan_kind=doc.get("plan_kind") or "",
        period_from=doc.get("period_from"),
        period_to=doc.get("period_to"),
        connection_id=str(doc.get("connection_id") or ""),
        line_text=doc.get("line_text") or [],
    )
    query = urlencode(pairs)
    if extra:
        query = f"{query}&{extra.replace('&amp;', '&')}"
    return f"/customers/{customer_id}/estimate?{query}"


def extras_from_json(raw) -> list[dict]:
    try:
        items = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        items = []
    extras = []
    for item in items if isinstance(items, list) else []:
        label = _clean((item or {}).get("particulars"))
        paise = int((item or {}).get("amount_paise") or 0)
        if not label or paise <= 0:
            continue
        extras.append(
            {
                "particulars": label,
                "description": _clean((item or {}).get("description")),
                "amount": fmt_rs_whole(paise),
                "amount_paise": paise,
                "kind": "extra",
            }
        )
    return extras


def _extras_json(extras: list[dict] | None) -> str:
    payload = []
    for line in extras or []:
        payload.append(
            {
                "particulars": line.get("particulars") or "",
                "description": line.get("description") or "",
                "amount_paise": int(line.get("amount_paise") or 0),
            }
        )
    return json.dumps(payload, ensure_ascii=False)


def tracker_label(lead_id, version=None) -> str:
    if not lead_id:
        return ""
    if version:
        return f"EST-{int(lead_id)} · Rev {int(version)}"
    return f"EST-{int(lead_id)}"


def build_walkin_estimate(
    *,
    name: str,
    service: str,
    amount: str,
    description: str,
    address: str = "",
    phone: str = "",
    include_bank: bool = False,
    conn: sqlite3.Connection | None = None,
    extras: list[dict] | None = None,
    lead_id: int | None = None,
    version: int | None = None,
    generated_on: str | None = None,
) -> dict:
    providers = parse_services(service) or ["railtel"]
    amount_paise = to_paise(amount)
    doc = {
        "customer_id": None,
        "customer_name": _clean(name) or "Customer",
        "phone": _clean(phone),
        "address_lines": short_address(address).split("\n"),
        "month_label": "",
        "particulars": "Proposed plan",
        "plan_name": _clean(description) or "Monthly plan",
        "lines": [
            {
                "particulars": "Proposed plan",
                "description": _clean(description) or "Monthly plan",
                "amount": fmt_rs_whole(amount_paise),
                "amount_paise": amount_paise,
            }
        ],
        "amount_paise": amount_paise,
        "line_amount": fmt_rs_whole(amount_paise),
        "total_amount": fmt_rs_whole(amount_paise),
        "amount_words": amount_in_words(amount_paise),
        "providers": providers,
        "service_label": _service_label(providers),
        "source": "walkin",
        "lead_id": int(lead_id) if lead_id else None,
        "version": int(version) if version else None,
        "tracker_label": tracker_label(lead_id, version),
    }
    doc.update(_kind_fields("estimate"))
    doc.update(_office_fields(conn, include_bank=include_bank))
    if generated_on:
        doc["generated_on"] = generated_on
    apply_extra_particulars(doc, extras)
    return doc


def get_walkin_lead(conn: sqlite3.Connection, lead_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM walkin_leads WHERE id = ?", (int(lead_id),)).fetchone()
    return dict(row) if row else None


def get_walkin_version(conn: sqlite3.Connection, lead_id: int, version: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM walkin_estimates WHERE lead_id = ? AND version = ?",
        (int(lead_id), int(version)),
    ).fetchone()
    return dict(row) if row else None


def latest_walkin_version(conn: sqlite3.Connection, lead_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM walkin_estimates WHERE lead_id = ? ORDER BY version DESC LIMIT 1",
        (int(lead_id),),
    ).fetchone()
    return dict(row) if row else None


def list_walkin_leads(conn: sqlite3.Connection, q: str = "") -> list[dict]:
    needle = _clean(q)
    like = f"%{needle}%"
    sql = (
        "SELECT l.*, "
        "(SELECT COUNT(*) FROM walkin_estimates e WHERE e.lead_id = l.id) AS estimate_count, "
        "(SELECT total_paise FROM walkin_estimates e WHERE e.lead_id = l.id "
        " ORDER BY version DESC LIMIT 1) AS latest_total_paise, "
        "(SELECT version FROM walkin_estimates e WHERE e.lead_id = l.id "
        " ORDER BY version DESC LIMIT 1) AS latest_version, "
        "(SELECT created_at FROM walkin_estimates e WHERE e.lead_id = l.id "
        " ORDER BY version DESC LIMIT 1) AS latest_at "
        "FROM walkin_leads l "
    )
    params: list = []
    if needle:
        est_id = re.sub(r"(?i)^est-?", "", needle)
        sql += "WHERE l.name LIKE ? OR l.phone LIKE ? OR CAST(l.id AS TEXT) = ? "
        params.extend([like, like, est_id or needle])
    sql += "ORDER BY COALESCE(l.updated_at, l.created_at) DESC, l.id DESC LIMIT 200"
    rows = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["tracker_label"] = tracker_label(item["id"])
        item["service_label"] = _service_label(parse_services(item.get("service")) or ["railtel"])
        item["latest_total"] = fmt_rs_whole(int(item.get("latest_total_paise") or 0))
        rows.append(item)
    return rows


def list_walkin_versions(conn: sqlite3.Connection, lead_id: int) -> list[dict]:
    rows = []
    for row in conn.execute(
        "SELECT * FROM walkin_estimates WHERE lead_id = ? ORDER BY version DESC",
        (int(lead_id),),
    ):
        item = dict(row)
        extras = extras_from_json(item.get("extras_json"))
        item["extras"] = extras
        item["extras_label"] = " · ".join(x["particulars"] for x in extras) if extras else ""
        item["total_amount"] = fmt_rs_whole(int(item.get("total_paise") or 0))
        item["plan_amount"] = fmt_rs_whole(int(item.get("plan_amount_paise") or 0))
        item["service_label"] = _service_label(parse_services(item.get("service")) or ["railtel"])
        item["tracker_label"] = tracker_label(item["lead_id"], item["version"])
        item["include_bank"] = bool(item.get("include_bank"))
        rows.append(item)
    return rows


def version_form_values(row: dict, lead: dict | None = None) -> dict:
    extras = extras_from_json(row.get("extras_json"))
    lead = lead or {}
    plan_paise = int(row.get("plan_amount_paise") or 0)
    return {
        "name": lead.get("name") or "",
        "phone": row.get("phone") or lead.get("phone") or "",
        "service": row.get("service") or lead.get("service") or "railtel",
        "amount": str(int(round(plan_paise / 100))) if plan_paise else "",
        "description": row.get("plan_description") or "",
        "address": row.get("address") or lead.get("address") or "",
        "bank": "1" if row.get("include_bank") else "0",
        "extra_rows": extras_form_rows(extras),
    }


def build_saved_walkin_estimate(conn: sqlite3.Connection, row: dict, lead: dict | None = None) -> dict:
    extras = extras_from_json(row.get("extras_json"))
    lead = lead or get_walkin_lead(conn, int(row["lead_id"])) or {}
    stamp = parse_datetime(row.get("created_at"))
    doc_date = stamp.date() if stamp else today()
    plan_paise = int(row.get("plan_amount_paise") or 0)
    rupees = str(int(round(plan_paise / 100))) if plan_paise else "0"
    return build_walkin_estimate(
        name=lead.get("name") or "",
        service=row.get("service") or lead.get("service") or "railtel",
        amount=rupees,
        description=row.get("plan_description") or "",
        address=row.get("address") or lead.get("address") or "",
        phone=row.get("phone") or lead.get("phone") or "",
        include_bank=bool(row.get("include_bank")),
        conn=conn,
        extras=extras,
        lead_id=int(row["lead_id"]),
        version=int(row["version"]),
        generated_on=_fmt_doc_date(doc_date),
    )


def save_walkin_estimate(
    conn: sqlite3.Connection,
    *,
    name: str,
    phone: str = "",
    address: str = "",
    service: str = "railtel",
    amount: str = "",
    description: str = "",
    include_bank: bool = False,
    extras: list[dict] | None = None,
    lead_id: int | None = None,
    created_by: str = "",
) -> dict:
    extras = list(extras or [])
    name = _clean(name)
    phone = _clean(phone)
    address = _clean(address)
    service_key = parse_services(service) or ["railtel"]
    service_value = "both" if service_key == ["railtel", "hathway"] else "+".join(service_key)
    plan_paise = to_paise(amount)
    extra_paise = sum(int(line.get("amount_paise") or 0) for line in extras)
    total_paise = plan_paise + extra_paise
    stamp = now_iso()
    actor = _clean(created_by)
    lead = get_walkin_lead(conn, int(lead_id)) if lead_id else None
    if lead is None:
        cursor = conn.execute(
            "INSERT INTO walkin_leads(name, phone, address, service, created_at, updated_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, phone, address, service_value, stamp, stamp, actor),
        )
        lead_id = int(cursor.lastrowid)
        version = 1
    else:
        lead_id = int(lead["id"])
        conn.execute(
            "UPDATE walkin_leads SET name = ?, phone = ?, address = ?, service = ?, updated_at = ? "
            "WHERE id = ?",
            (name, phone, address, service_value, stamp, lead_id),
        )
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM walkin_estimates WHERE lead_id = ?",
            (lead_id,),
        ).fetchone()
        version = int(row["v"] or 0) + 1
    conn.execute(
        "INSERT INTO walkin_estimates("
        "lead_id, version, service, plan_amount_paise, plan_description, address, phone, "
        "include_bank, extras_json, total_paise, created_at, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            lead_id,
            version,
            service_value,
            plan_paise,
            _clean(description),
            address,
            phone,
            1 if include_bank else 0,
            _extras_json(extras),
            total_paise,
            stamp,
            actor,
        ),
    )
    log_activity(
        conn,
        "walkin_estimate",
        f"{tracker_label(lead_id, version)} {name} · {fmt_rs_whole(total_paise)}",
        actor=actor or None,
        meta_json=json.dumps({"lead_id": lead_id, "version": version}),
    )
    saved = get_walkin_version(conn, lead_id, version)
    lead = get_walkin_lead(conn, lead_id)
    return build_saved_walkin_estimate(conn, saved, lead)


def pdf_filename(estimate: dict) -> str:
    kind = re.sub(r"[^A-Za-z]+", "", estimate.get("doc_title") or "Invoice") or "Invoice"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", estimate.get("customer_name") or "customer")
    name = name.strip("_")[:50] or "customer"
    return f"{kind}_{name}.pdf"


_BRAND_DIR = Path(__file__).resolve().parent / "static" / "brand"
_BRAND_SRC_RE = re.compile(
    r"""(?P<attr>src\s*=\s*)(?P<q>['"])(?P<path>/static/brand/[^'"]+)(?P=q)"""
)


def _embed_brand_images(html: str) -> str:
    """Inline /static/brand logos so Playwright PDF does not need a network fetch."""

    def repl(match: re.Match) -> str:
        name = Path(match.group("path")).name
        path = _BRAND_DIR / name
        if not path.is_file():
            return match.group(0)
        mime = "image/png" if path.suffix.lower() == ".png" else "application/octet-stream"
        payload = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"{match.group('attr')}{match.group('q')}data:{mime};base64,{payload}{match.group('q')}"

    return _BRAND_SRC_RE.sub(repl, html)


def html_to_pdf(html: str) -> bytes:
    """Render bill HTML to a PDF without calling the live site (avoids blocking it)."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    html = _embed_brand_images(html)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html, wait_until="load", timeout=20000)
        page.emulate_media(media="print")
        try:
            page.wait_for_function(
                "() => [...document.images].every(img => img.complete && img.naturalWidth > 0)",
                timeout=8000,
            )
        except PlaywrightTimeout:
            pass
        pdf = page.pdf(
            format="A4",
            print_background=True,
            prefer_css_page_size=True,
            display_header_footer=False,
        )
        browser.close()
        return pdf
