"""Customer-facing monthly estimate (VK Digital bill) from platform records."""
from __future__ import annotations

import base64
import json
import re
import sqlite3
from datetime import date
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
        return place if place and place.lower() not in _EMPTY else DEFAULT_ADDRESS

    pin = _clean(pincode)
    used_city: set[str] = set()
    street_parts = []
    for chunk in raw.split(","):
        leftover, cities, found_pin = _strip_place_words(chunk)
        used_city.update(cities)
        pin = pin or found_pin
        if leftover:
            street_parts.append(leftover)

    loc = ["Tiptur"]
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
    if found:
        return found
    if text in _SERVICE:
        return [text]
    return []


def _kind_fields(kind: str) -> dict:
    if kind == "estimate":
        return {"doc_kind": "estimate", "doc_title": "Estimate"}
    return {"doc_kind": "invoice", "doc_title": "Invoice"}


def bill_upi_uri() -> str:
    """UPI collect string for the bill QR. Keep @ in the VPA; PhonePe rejects %40."""
    name = re.sub(r"[^A-Za-z0-9 ._-]+", " ", UPI_NAME)
    name = re.sub(r"\s+", " ", name).strip()[:50] or "VK Digital"
    return f"upi://pay?pa={UPI_ID}&pn={quote(name)}&cu=INR"


def upi_qr_data_uri() -> str:
    import qrcode

    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(bill_upi_uri())
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    buf = BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def attach_upi_qr(doc: dict) -> dict:
    doc["upi_qr_src"] = upi_qr_data_uri()
    return doc


def _office_fields(conn: sqlite3.Connection | None, *, include_bank: bool) -> dict:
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
    return " · ".join(_SERVICE.get(p, PROVIDER_LABELS_VIEW.get(p, p.title())) for p in providers) or "VK Digital"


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
            }
        )
    return extras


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
    pairs = []
    for line in extras:
        rupees = int(round(int(line["amount_paise"] or 0) / 100))
        pairs.append(("xname", line["particulars"]))
        pairs.append(("xdesc", line.get("description") or ""))
        pairs.append(("xamt", str(rupees)))
    doc["extra_query"] = urlencode(pairs).replace("&", "&amp;") if pairs else ""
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
    prefix = "Proposed plan" if doc_kind == "estimate" else "Monthly Plan"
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
        chosen_rows = unpaid
    else:
        chosen_rows = [current_row]
    for row in chosen_rows:
        amount = int(row["amount_paise"] or monthly_paise or 0)
        invoice_amount = (
            _invoice_line_amount(invoices, row["month"]) if "railtel" in providers else ""
        )
        lines.append(
            {
                "particulars": f"{prefix}–{row['month_label']}",
                "description": plan,
                "amount": invoice_amount or fmt_rs_whole(amount),
                "amount_paise": amount,
            }
        )
        total_paise += amount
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
    service_key = (parse_services(service) or ["railtel"])
    service_value = "both" if service_key == ["railtel", "hathway"] else service_key[0]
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
