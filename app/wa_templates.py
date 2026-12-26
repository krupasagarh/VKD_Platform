"""Editable WhatsApp message templates (Settings → WhatsApp templates).

Every WhatsApp text the platform builds — wa.me links and office auto-send — is
rendered from here. Admin edits are stored in the settings table; an untouched
template falls back to the default below.

Placeholders look like {name}. A line whose placeholder has no value for that
message (for example {renew_line} when no renewal was queued) is left out.
"""
from __future__ import annotations

import re
import threading
import time

SETTING_PREFIX = "wa_template."

_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")

_SIGN_OFF = "Thanks,\nVK DIGITAL"
_HW_SIGN = "ಧನ್ಯವಾದಗಳು / Thanks,\nVK DIGITAL"

TEMPLATES: list[dict] = [
    # ---------------------------------------------------------------- customers
    {
        "key": "payment_received",
        "group": "customer",
        "label": "Payment confirmation",
        "used_for": "After a payment is collected (auto-send and the “Payment confirmation” button).",
        "placeholders": {
            "name": "Customer name",
            "service": "Railtel / Hathway cable TV / ANT IPTV / SmartPlay OTT",
            "amount": "Amount received, e.g. ₹500 (“your payment” when not known)",
            "balance": "Balance due now, e.g. ₹200 or Nil",
            "balance_line": "“Balance due now: ₹200.” or “Nothing outstanding. Thank you.”",
            "renew_line": "“Renewal will be processed shortly.” when a renew was queued",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Received {amount} for your {service}.\n"
            "{balance_line}\n"
            "{renew_line}\n"
            "Please call or msg if there is any issue.\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "payment_received_hathway",
        "group": "customer",
        "label": "Payment confirmation (Hathway)",
        "used_for": "After a Hathway cable TV payment is collected — Kannada first, then English. Railtel still uses the English payment confirmation.",
        "placeholders": {
            "name": "Customer name",
            "amount": "Amount, e.g. ₹500 (English)",
            "amount_kn": "Amount in the Kannada line, e.g. ₹500",
            "balance_line_kn": "Kannada balance line, or empty",
            "balance_line": "English balance line, or empty",
            "renew_line_kn": "Kannada renewal line when a renew was queued",
            "renew_line": "English renewal line when a renew was queued",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿಗಾಗಿ {amount_kn} ಸ್ವೀಕರಿಸಲಾಗಿದೆ.\n"
            "{balance_line_kn}\n"
            "{renew_line_kn}\n"
            "ಯಾವುದೇ ಸಮಸ್ಯೆ ಇದ್ದರೆ ದಯವಿಟ್ಟು ಕರೆ ಅಥವಾ ಮೆಸೇಜ್ ಮಾಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Received {amount} for your Hathway cable TV.\n"
            "{balance_line}\n"
            "{renew_line}\n"
            "Please call or msg if there is any issue.\n"
            "\n"
            "ಧನ್ಯವಾದಗಳು / Thanks,\n"
            "VK DIGITAL"
        ),
    },
    {
        "key": "payment_and_renewed",
        "group": "customer",
        "label": "Payment received and renewed",
        "used_for": "After Collect queues a renew: one WhatsApp after the portal renew succeeds. Same English text for Railtel, Hathway, and other providers.",
        "placeholders": {
            "name": "Customer name",
            "service": "Railtel / Hathway cable TV / ANT IPTV / SmartPlay OTT",
            "amount": "Amount received, e.g. ₹600",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your payment of {amount} has been received and your {service} service "
            "has been renewed. Service will be up and working in some time, if there "
            "is any issue please call back.\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "renew_followup",
        "group": "customer",
        "label": "Payment reminder",
        "used_for": "“Payment reminder” in the WhatsApp menu — service renewed, payment pending.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your {service} service has been renewed. Please make the payment/"
            "If already payment is done you can ignore this msg.\n" + _SIGN_OFF
        ),
    },
    {
        "key": "renew_followup_hathway",
        "group": "customer",
        "label": "Payment reminder (Hathway)",
        "used_for": "Hathway “Payment reminder” — Kannada first, then English. Railtel still uses the English payment reminder.",
        "placeholders": {
            "name": "Customer name",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ ರಿಚಾರ್ಜ್ ಆಗಿದೆ. ದಯವಿಟ್ಟು ಪಾವತಿ ಮಾಡಿ. "
            "ಈಗಾಗಲೇ ಪಾವತಿ ಆಗಿದ್ದರೆ ಈ ಮೆಸೇಜ್ ನಿರ್ಲಕ್ಷಿಸಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Your Hathway cable TV service has been renewed. Please make the payment/"
            "If already payment is done you can ignore this msg.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "balance_reminder",
        "group": "customer",
        "label": "Balance due reminder",
        "used_for": "“Balance reminder” on the customer page — total outstanding amount.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "amount": "Total balance, e.g. ₹1,200",
        },
        "default": (
            "Hi {name},\n"
            "Your {service}'s service balance amount with us is pending. "
            "Please make the payment and help us in keeping the service uninterrupted.\n"
            "Total Balance: {amount}\n" + _SIGN_OFF
        ),
    },
    {
        "key": "balance_reminder_hathway",
        "group": "customer",
        "label": "Balance due reminder (Hathway)",
        "used_for": "Hathway balance reminder — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "amount": "Total balance, e.g. ₹1,200",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ ಬಾಕಿ ಇದೆ. ದಯವಿಟ್ಟು ಪಾವತಿ ಮಾಡಿ, ಸೇವೆ ನಿಲ್ಲದಂತೆ ನೋಡಿಕೊಳ್ಳಿ.\n"
            "ಒಟ್ಟು ಬಾಕಿ: {amount}\n"
            "\n"
            "Hi {name},\n"
            "Your Hathway cable TV's service balance amount with us is pending. "
            "Please make the payment and help us in keeping the service uninterrupted.\n"
            "Total Balance: {amount}\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "expired",
        "group": "customer",
        "label": "Renewal reminder",
        "used_for": "Expired lists and “Renewal reminder” in the WhatsApp menu — uses the real renewal date.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "status_phrase": "e.g. expired on 15 Nov 2026 / renewal date is 25 Nov 2026",
        },
        "default": (
            "Hi {name},\n"
            "Your {service} {status_phrase}, please call or msg for renewing the services.\n"
            + _SIGN_OFF
        ),
    },
    {
        "key": "expired_hathway",
        "group": "customer",
        "label": "Recharge reminder (Hathway)",
        "used_for": "Hathway expired / recharge reminder — Kannada first, then English. Kannada uses ರಿಚಾರ್ಜ್, never ನವೀಕರಣ.",
        "placeholders": {
            "name": "Customer name",
            "status_phrase_kn": "Kannada status, e.g. 15 Nov 2026 ರಂದು ಅವಧಿ ಮುಗಿದಿದೆ",
            "status_phrase": "English status, e.g. expired on 15 Nov 2026",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ {status_phrase_kn}. ರಿಚಾರ್ಜ್‌ಗಾಗಿ ಕರೆ ಅಥವಾ ಮೆಸೇಜ್ ಮಾಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "Your Hathway cable TV {status_phrase}, please call or msg for renewing the services.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "expiring_tonight",
        "group": "customer",
        "label": "Expiring tonight",
        "used_for": "Expiring tonight list — includes the actual renewal date.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "expiry_date": "Renewal / expiry date, e.g. 22 Nov 2026",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your {service} is expiring tonight ({expiry_date}). Please let me know for renewal on msg "
            "or you can call me morning.\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "expiring_tonight_hathway",
        "group": "customer",
        "label": "Expiring tonight (Hathway)",
        "used_for": "Hathway expiring tonight — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "expiry_date": "Recharge / expiry date, e.g. 22 Nov 2026",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ ಇಂದು ರಾತ್ರಿ ಅವಧಿ ಮುಗಿಯುತ್ತದೆ ({expiry_date}). "
            "ರಿಚಾರ್ಜ್‌ಗಾಗಿ ಮೆಸೇಜ್ ಮಾಡಿ ಅಥವಾ ಬೆಳಿಗ್ಗೆ ಕರೆ ಮಾಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Your Hathway cable TV is expiring tonight ({expiry_date}). Please let me know for renewal on msg "
            "or you can call me morning.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "expiring_soon",
        "group": "customer",
        "label": "Expiring in 2 days",
        "used_for": "D-2 reminder two days before the renewal date.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "expiry_date": "Renewal / expiry date, e.g. 22 Nov 2026",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your {service} expires in 2 days ({expiry_date}). Please let me know for renewal on msg "
            "or you can call me.\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "expiring_soon_hathway",
        "group": "customer",
        "label": "Expiring in 2 days (Hathway)",
        "used_for": "Hathway D-2 reminder — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "expiry_date": "Recharge / expiry date, e.g. 22 Nov 2026",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ 2 ದಿನಗಳಲ್ಲಿ ಅವಧಿ ಮುಗಿಯುತ್ತದೆ ({expiry_date}). "
            "ರಿಚಾರ್ಜ್‌ಗಾಗಿ ಮೆಸೇಜ್ ಮಾಡಿ ಅಥವಾ ಕರೆ ಮಾಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Your Hathway cable TV expires in 2 days ({expiry_date}). Please let me know for renewal on msg "
            "or you can call me.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "expiring_tomorrow",
        "group": "customer",
        "label": "Expiring tomorrow",
        "used_for": "D-1 reminder the day before the renewal date.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "expiry_date": "Renewal / expiry date, e.g. 22 Nov 2026",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your {service} expires tomorrow ({expiry_date}). Please let me know for renewal on msg "
            "or you can call me.\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "expiring_tomorrow_hathway",
        "group": "customer",
        "label": "Expiring tomorrow (Hathway)",
        "used_for": "Hathway D-1 reminder — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "expiry_date": "Recharge / expiry date, e.g. 22 Nov 2026",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ ನಾಳೆ ಅವಧಿ ಮುಗಿಯುತ್ತದೆ ({expiry_date}). "
            "ರಿಚಾರ್ಜ್‌ಗಾಗಿ ಮೆಸೇಜ್ ಮಾಡಿ ಅಥವಾ ಕರೆ ಮಾಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Your Hathway cable TV expires tomorrow ({expiry_date}). Please let me know for renewal on msg "
            "or you can call me.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "line_help",
        "group": "customer",
        "label": "Line down helper",
        "used_for": "Send when a customer reports internet down — they tap the link and answer red light / reboot.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "help_url": "Public helper link, e.g. https://vkdigital.tipturbroadband.in/help/railtel_check",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Internet not working? Open this link. We will check your line and raise a visit if needed.\n"
            "{help_url}\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "cable_help",
        "group": "customer",
        "label": "STB not working",
        "used_for": "Send when a customer reports Hathway STB / cable TV down — they tap the link and answer screen, LED, HDMI.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "help_url": "Public helper link, e.g. https://vkdigital.tipturbroadband.in/help/cable_tv_check",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "STB ಕೆಲಸ ಮಾಡುತ್ತಿಲ್ಲವೇ? ಕೆಳಗಿನ ಲಿಂಕ್ ತೆರೆಯಿರಿ. ಪ್ಯಾಕ್ ಪರಿಶೀಲಿಸಿ, ಬೇಕಾದರೆ ವಿಜಿಟ್ ಏರ್ಪಡಿಸುತ್ತೇವೆ.\n"
            "Hathway ಮಾಸಿಕ ಪೋಸ್ಟ್‌ಪೇಡ್ — ನೀವು ಕಳೆದ ತಿಂಗಳ ಬಿಲ್ ರಿಚಾರ್ಜ್ ಸಮಯದಲ್ಲಿ ಪಾವತಿ ಮಾಡುತ್ತೀರಿ, ಪ್ರೀಪೇಡ್ ಅಲ್ಲ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "STB not working? Open the link below. We will check your pack and raise a visit if needed.\n"
            "Hathway is monthly postpaid — you pay last month's bill at recharge, not a prepaid recharge.\n"
            "\n"
            "{help_url}\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "google_review",
        "group": "customer",
        "label": "Ask Google review",
        "used_for": "Optional — send from the WhatsApp menu when you want to ask a happy customer for a Google review. Not sent automatically.",
        "placeholders": {
            "name": "Customer name",
            "review_url": "Google listing / write-a-review link",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಮ್ಮ ಸೇವೆಯ ಗುಣಮಟ್ಟವನ್ನು ತೋರಿಸಲು Google ನಲ್ಲಿ ಒಂದು ರಿವ್ಯೂ ಕೊಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Please leave a Google review to show the quality of our service.\n"
            "\n"
            "{review_url}\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "google_review_hathway",
        "group": "customer",
        "label": "Ask Google review (Hathway)",
        "used_for": "Hathway Google review ask — Kannada first, then English. Staff send this only when they choose.",
        "placeholders": {
            "name": "Customer name",
            "review_url": "Google listing / write-a-review link",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಮ್ಮ ಸೇವೆಯ ಗುಣಮಟ್ಟವನ್ನು ತೋರಿಸಲು Google ನಲ್ಲಿ ಒಂದು ರಿವ್ಯೂ ಕೊಡಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Please leave a Google review to show the quality of our service.\n"
            "\n"
            "{review_url}\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "renewed",
        "group": "customer",
        "label": "Renewed / recharged",
        "used_for": "Sent automatically after a portal renew succeeds.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "up_line": "“Internet would be up in few min” (Railtel) or “it should be up in few min”",
            "connection_id": "Hathway STB or Railtel ID. Left out for ANT IPTV and SmartPlay.",
        },
        "default": (
            "Hi {name},\n"
            "Your {service} has renewed/recharged, {up_line}. If not please call or msg\n"
            "{connection_id}\n"
            + _SIGN_OFF
        ),
    },
    {
        "key": "renewed_hathway",
        "group": "customer",
        "label": "Recharged (Hathway)",
        "used_for": "Sent automatically after a Hathway portal recharge succeeds — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "connection_id": "Hathway STB ID, e.g. STB: N70150032970",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "ನಿಮ್ಮ Hathway ಕೇಬಲ್ ಟಿವಿ ರಿಚಾರ್ಜ್ ಆಗಿದೆ, ಶೀಘ್ರದಲ್ಲೇ ಸೇವೆ ಸರಿಯಾಗುತ್ತದೆ. ಇಲ್ಲದಿದ್ದರೆ ಕರೆ ಅಥವಾ ಮೆಸೇಜ್ ಮಾಡಿ.\n"
            "{connection_id}\n"
            "\n"
            "Hi {name},\n"
            "Your Hathway cable TV has renewed/recharged, it should be up in few min. If not please call or msg\n"
            "{connection_id}\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "invoice_link",
        "group": "customer",
        "label": "Railtel bill link",
        "used_for": "WhatsApp link with the bill download URL.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "invoice_no": "Bill number",
            "download_url": "Link to the bill PDF",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your {service} bill ({invoice_no}) is ready:\n"
            "{download_url}\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "invoice_caption",
        "group": "customer",
        "label": "Railtel bill PDF caption",
        "used_for": "Caption when the office WhatsApp sends the bill PDF itself.",
        "placeholders": {
            "name": "Customer name",
            "service": "Service name",
            "invoice_no": "Bill number",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Please find your {service} bill ({invoice_no}).\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "complaint_customer",
        "group": "customer",
        "label": "Complaint — technician assigned",
        "used_for": "Tells the customer who will attend their complaint.",
        "placeholders": {
            "name": "Customer name",
            "title": "Complaint title",
            "technician": "Assigned technician",
            "raised": "When the complaint was raised, e.g. 14 Nov 2026, 9:12 AM",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your complaint ({title}) has been registered. "
            "Our technician {technician} has been assigned and will contact you shortly.\n"
            "Raised on: {raised}\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "complaint_customer_hathway",
        "group": "customer",
        "label": "Complaint — technician assigned (Hathway)",
        "used_for": "Hathway complaint assigned — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "title": "Complaint title",
            "technician": "Assigned technician",
            "raised": "When the complaint was raised, e.g. 14 Nov 2026, 9:12 AM",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ ದೂರು ({title}) ನೋಂದಾಯಿಸಲಾಗಿದೆ. "
            "ನಮ್ಮ ಟೆಕ್ನಿಷಿಯನ್ {technician} ನಿಯೋಜಿಸಲಾಗಿದೆ, ಶೀಘ್ರದಲ್ಲೇ ಸಂಪರ್ಕಿಸುತ್ತಾರೆ.\n"
            "ದೂರು ದಿನಾಂಕ: {raised}\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Your complaint ({title}) has been registered. "
            "Our technician {technician} has been assigned and will contact you shortly.\n"
            "Raised on: {raised}\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "complaint_fixed_customer",
        "group": "customer",
        "label": "Complaint — fixed",
        "used_for": "Tells the customer their complaint is fixed and the service is working.",
        "placeholders": {
            "name": "Customer name",
            "title": "Complaint title",
            "technician": "Who fixed it",
            "fix": "How it was fixed",
            "rating_link": "Link where the customer rates the service (1–5 stars)",
            "raised": "When the complaint was raised",
            "fixed_at": "When it was fixed",
            "fix_time": "How long the fix took, e.g. 3 h 10 min",
        },
        "default": (
            "Hi {name},\n"
            "\n"
            "Your complaint ({title}) has been fixed by our technician {technician}. "
            "Your service is up and working now.\n"
            "\n"
            "Raised on: {raised}\n"
            "Fixed on: {fixed_at}\n"
            "Fixed in: {fix_time}\n"
            "\n"
            "How did we do? Please rate us (takes 5 seconds): {rating_link}\n"
            "\n"
            "If you still face any issue, please reply to this message.\n"
            "\n" + _SIGN_OFF
        ),
    },
    {
        "key": "complaint_fixed_customer_hathway",
        "group": "customer",
        "label": "Complaint — fixed (Hathway)",
        "used_for": "Hathway complaint fixed — Kannada first, then English.",
        "placeholders": {
            "name": "Customer name",
            "title": "Complaint title",
            "technician": "Who fixed it",
            "fix": "How it was fixed",
            "rating_link": "Link where the customer rates the service (1–5 stars)",
            "raised": "When the complaint was raised",
            "fixed_at": "When it was fixed",
            "fix_time": "How long the fix took, e.g. 3 h 10 min",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ ದೂರು ({title}) ನಮ್ಮ ಟೆಕ್ನಿಷಿಯನ್ {technician} ಅವರಿಂದ ಸರಿಪಡಿಸಲಾಗಿದೆ. "
            "ನಿಮ್ಮ ಸೇವೆ ಈಗ ಕೆಲಸ ಮಾಡುತ್ತಿದೆ.\n"
            "\n"
            "ದೂರು ದಿನಾಂಕ: {raised}\n"
            "ಸರಿಪಡಿಸಿದ ದಿನಾಂಕ: {fixed_at}\n"
            "ಸಮಯ: {fix_time}\n"
            "\n"
            "ನಮ್ಮ ಸೇವೆ ಹೇಗಿತ್ತು? ಕೆಳಗಿನ ಲಿಂಕ್‌ನಲ್ಲಿ ರೇಟ್ ಮಾಡಿ.\n"
            "\n"
            "ಇನ್ನೂ ಸಮಸ್ಯೆ ಇದ್ದರೆ ಈ ಮೆಸೇಜ್‌ಗೆ ಉತ್ತರಿಸಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "Your complaint ({title}) has been fixed by our technician {technician}. "
            "Your service is up and working now.\n"
            "\n"
            "Raised on: {raised}\n"
            "Fixed on: {fixed_at}\n"
            "Fixed in: {fix_time}\n"
            "\n"
            "How did we do? Please rate us on the link below.\n"
            "\n"
            "{rating_link}\n"
            "\n"
            "If you still face any issue, please reply to this message.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "outage_notice",
        "group": "customer",
        "label": "Area outage",
        "used_for": "Sent to every active Hathway customer after a node when the office reports an outage.",
        "placeholders": {
            "name": "Customer name",
            "area": "Area name typed by the office",
            "reason": "Cause, e.g. Main fibre cut",
            "eta": "Expected restore time",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ ಪ್ರದೇಶದಲ್ಲಿ ({area}) ಕೇಬಲ್ ದೋಷವಿದೆ, ಟಿವಿ ಸೇವೆ ನಿಂತಿರಬಹುದು.\n"
            "ಕಾರಣ: {reason}\n"
            "ನಮ್ಮ ತಂಡ ಕೆಲಸ ಮಾಡುತ್ತಿದೆ.\n"
            "ನಿರೀಕ್ಷಿತ ಸಮಯ: {eta}\n"
            "\n"
            "ದೂರು ಹಾಕಬೇಕಾಗಿಲ್ಲ — ಸೇವೆ ಸರಿಯಾದ ತಕ್ಷಣ ಮೆಸೇಜ್ ಮಾಡುತ್ತೇವೆ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "There is a cable fault in your area ({area}), so your TV service may be down.\n"
            "Cause: {reason}\n"
            "Our team is already working on it.\n"
            "Expected back by: {eta}\n"
            "\n"
            "No need to raise a complaint — we will message you as soon as it is restored.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "maintenance_notice",
        "group": "customer",
        "label": "Planned maintenance",
        "used_for": "Sent ahead of planned work on a node, to every active Hathway customer after it.",
        "placeholders": {
            "name": "Customer name",
            "area": "Area name typed by the office",
            "when": "Date and time window",
            "reason": "What work is planned",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ ಪ್ರದೇಶದಲ್ಲಿ ({area}) ಕೇಬಲ್ ನೆಟ್‌ವರ್ಕ್ ನಿರ್ವಹಣೆ ಯೋಜಿಸಲಾಗಿದೆ.\n"
            "ಯಾವಾಗ: {when}\n"
            "ಕೆಲಸ: {reason}\n"
            "ಈ ಸಮಯದಲ್ಲಿ ಟಿವಿ ಸೇವೆ ನಿಂತಿರಬಹುದು. ತೊಂದರೆಗೆ ಕ್ಷಮಿಸಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "We have planned maintenance on the cable network in your area ({area}).\n"
            "When: {when}\n"
            "Work: {reason}\n"
            "Your TV service may be off during this time. Sorry for the trouble.\n"
            "\n" + _HW_SIGN
        ),
    },
    {
        "key": "service_restored",
        "group": "customer",
        "label": "Area service restored",
        "used_for": "Sent when the office marks an outage or maintenance as finished.",
        "placeholders": {
            "name": "Customer name",
            "area": "Area name typed by the office",
        },
        "default": (
            "ನಮಸ್ಕಾರ {name},\n"
            "\n"
            "ನಿಮ್ಮ ಪ್ರದೇಶದಲ್ಲಿ ({area}) ಕೇಬಲ್ ಸೇವೆ ಸರಿಯಾಗಿದೆ.\n"
            "ಟಿವಿಯಲ್ಲಿ ಸಿಗ್ನಲ್ ಇಲ್ಲದಿದ್ದರೆ STB ಒಂದು ಬಾರಿ ಆಫ್-ಆನ್ ಮಾಡಿ. "
            "ಇನ್ನೂ ಸಮಸ್ಯೆ ಇದ್ದರೆ ಈ ಮೆಸೇಜ್‌ಗೆ ಉತ್ತರಿಸಿ.\n"
            "\n"
            "Hi {name},\n"
            "\n"
            "The cable service in your area ({area}) is restored and working now.\n"
            "If your TV still shows no signal, switch the set-top box off and on once. "
            "Still a problem? Reply to this message.\n"
            "\n" + _HW_SIGN
        ),
    },
    # ------------------------------------------------------------- team alerts
    {
        "key": "complaint_opened",
        "group": "team",
        "label": "Complaint opened (technician group)",
        "used_for": "Technician group alert when a complaint is logged.",
        "placeholders": {
            "complaint_id": "Complaint number",
            "customer_block": "Customer name, ID, phone, address and complaint (several lines)",
            "details": "Complaint details",
            "assigned_to": "Assigned technician",
            "created_by": "Who logged it",
        },
        "default": (
            "New complaint #{complaint_id}\n"
            "{customer_block}\n"
            "Details: {details}\n"
            "Assigned to: {assigned_to}\n"
            "Logged by: {created_by}"
        ),
    },
    {
        "key": "complaint_assigned",
        "group": "team",
        "label": "Complaint assigned (technician group)",
        "used_for": "Technician group alert when a complaint is assigned.",
        "placeholders": {
            "complaint_id": "Complaint number",
            "customer_block": "Customer details (several lines)",
            "assigned_to": "Assigned technician",
            "actor": "Who assigned it",
        },
        "default": (
            "Complaint #{complaint_id} assigned\n"
            "{customer_block}\n"
            "Assigned to: {assigned_to}\n"
            "By: {actor}"
        ),
    },
    {
        "key": "complaint_assigned_agent",
        "group": "team",
        "label": "Complaint assigned (to the technician)",
        "used_for": "Direct message to the assigned technician's phone.",
        "placeholders": {
            "complaint_id": "Complaint number",
            "customer_block": "Customer details (several lines)",
            "actor": "Who assigned it",
        },
        "default": (
            "Complaint #{complaint_id} assigned to you\n"
            "{customer_block}\n"
            "By: {actor}"
        ),
    },
    {
        "key": "complaint_note",
        "group": "team",
        "label": "Complaint follow-up note",
        "used_for": "Technician group alert when a follow-up note is added.",
        "placeholders": {
            "complaint_id": "Complaint number",
            "customer_block": "Customer details (several lines)",
            "note": "The note",
            "actor": "Who added it",
        },
        "default": (
            "Follow-up on complaint #{complaint_id}\n"
            "{customer_block}\n"
            "Note: {note}\n"
            "By: {actor}"
        ),
    },
    {
        "key": "complaint_fixed",
        "group": "team",
        "label": "Complaint fixed",
        "used_for": "Technician group alert when a complaint is closed.",
        "placeholders": {
            "complaint_id": "Complaint number",
            "customer_block": "Customer details (several lines)",
            "resolution": "What was done",
            "actor": "Who fixed it",
            "fix_time": "How long the fix took from when it was raised",
        },
        "default": (
            "Complaint #{complaint_id} fixed\n"
            "{customer_block}\n"
            "Resolution: {resolution}\n"
            "Fixed by: {actor}\n"
            "Fixed in: {fix_time}"
        ),
    },
]

TEMPLATES_BY_KEY: dict[str, dict] = {t["key"]: t for t in TEMPLATES}


def resolve_customer_key(key: str, *, hathway: bool) -> str:
    """Use the Kannada+English Hathway variant when it exists."""
    if not hathway:
        return key
    alt = f"{key}_hathway"
    return alt if alt in TEMPLATES_BY_KEY else key

GROUP_LABELS = {
    "customer": "Messages to customers",
    "team": "Alerts to technicians",
}

SAMPLE_VALUES: dict[str, str] = {
    "name": "Ramesh K",
    "service": "Railtel",
    "status_phrase": "expired on 15 Nov 2026",
    "expiry_date": "22 Nov 2026",
    "amount": "₹589",
    "balance": "₹200",
    "balance_line": "Balance due now: ₹200.",
    "renew_line": "Renewal will be processed shortly.",
    "amount_kn": "₹500",
    "balance_line_kn": "ಯಾವುದೇ ಬಾಕಿ ಇಲ್ಲ. ಧನ್ಯವಾದಗಳು.",
    "renew_line_kn": "ಶೀಘ್ರದಲ್ಲೇ ರಿಚಾರ್ಜ್ ಮಾಡಲಾಗುವುದು.",
    "status_phrase_kn": "15 Nov 2026 ರಂದು ಅವಧಿ ಮುಗಿದಿದೆ",
    "up_line": "Internet would be up in few min",
    "connection_id": "Railtel ID: ka.rameshk",
    "invoice_no": "RWKA09-26-014710",
    "download_url": "https://vkdigital.tipturbroadband.in/railtel-invoices/12/pdf",
    "title": "No internet",
    "technician": "Dilip",
    "fix": "Wire cut restored",
    "rating_link": "https://vkdigital.tipturbroadband.in/rate/k3J9xQ",
    "review_url": "https://share.google/hPxbK6gulIvNYKlSQ",
    "raised": "14 Nov 2026, 9:12 AM",
    "fixed_at": "14 Nov 2026, 12:22 PM",
    "fix_time": "3 h 10 min",
    "area": "Gandhinagar (near water tank)",
    "reason": "Main fibre cut",
    "eta": "today 6 PM",
    "when": "Sun 16 Nov, 2 PM – 4 PM",
    "complaint_id": "142",
    "customer_block": (
        "Customer Name: Ramesh K\nCustomer ID: ka.rameshk\nPhone: 9876543210\n"
        "Address: CN Road, Tiptur\nComplaint: No internet\nRaised: 14 Nov 2026, 9:12 AM"
    ),
    "details": "Red light on router since morning",
    "assigned_to": "Dilip",
    "created_by": "Krupasagar",
    "actor": "Krupasagar",
    "note": "Fibre cut near the pole, will fix by evening",
    "resolution": "Fibre spliced, line up",
}

_CACHE_TTL = 30.0
_cache: dict[str, str] = {}
_cache_at = 0.0
_cache_lock = threading.Lock()


def _load_overrides() -> dict[str, str]:
    global _cache, _cache_at
    now = time.monotonic()
    with _cache_lock:
        if _cache_at and now - _cache_at < _CACHE_TTL:
            return _cache
    from .db import connection

    try:
        with connection() as conn:
            rows = conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE ?",
                (SETTING_PREFIX + "%",),
            ).fetchall()
        data = {
            row["key"][len(SETTING_PREFIX):]: row["value"]
            for row in rows
            if (row["value"] or "").strip()
        }
    except Exception:
        data = {}
    with _cache_lock:
        _cache = data
        _cache_at = now
    return data


def clear_cache() -> None:
    global _cache_at
    with _cache_lock:
        _cache_at = 0.0


def get_template(key: str) -> str:
    spec = TEMPLATES_BY_KEY[key]
    return _load_overrides().get(key) or spec["default"]


def is_customised(key: str) -> bool:
    return key in _load_overrides()


def _normalise(text: str) -> str:
    return "\n".join(line.rstrip() for line in (text or "").replace("\r\n", "\n").split("\n")).strip()


def save_template(conn, key: str, text: str) -> None:
    """Store an edited template; blank or unchanged-from-default removes the override."""
    spec = TEMPLATES_BY_KEY[key]
    body = _normalise(text)
    if not body or body == _normalise(spec["default"]):
        conn.execute("DELETE FROM settings WHERE key = ?", (SETTING_PREFIX + key,))
    else:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (SETTING_PREFIX + key, body),
        )
    clear_cache()


def reset_template(conn, key: str) -> None:
    conn.execute("DELETE FROM settings WHERE key = ?", (SETTING_PREFIX + key,))
    clear_cache()


def unknown_placeholders(key: str, text: str) -> list[str]:
    allowed = set(TEMPLATES_BY_KEY[key]["placeholders"])
    return sorted({p for p in _PLACEHOLDER_RE.findall(text or "") if p not in allowed})


def render_text(text: str, values: dict) -> str:
    """Fill placeholders; drop lines whose placeholder is empty for this message."""
    out: list[str] = []
    for line in (text or "").split("\n"):
        used = [p for p in _PLACEHOLDER_RE.findall(line) if p in values]
        if used and any(not str(values.get(p) or "").strip() for p in used):
            continue
        out.append(
            _PLACEHOLDER_RE.sub(
                lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0),
                line,
            )
        )
    # Collapse blank runs left behind by dropped lines.
    cleaned: list[str] = []
    for line in out:
        if not line.strip() and cleaned and not cleaned[-1].strip():
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def render(key: str, **values) -> str:
    spec = TEMPLATES_BY_KEY[key]
    full = {p: values.get(p, "") for p in spec["placeholders"]}
    from .operator_profile import brand_copy

    return brand_copy(render_text(get_template(key), full))


def preview(key: str, text: str | None = None) -> str:
    spec = TEMPLATES_BY_KEY[key]
    sample = {p: SAMPLE_VALUES.get(p, p) for p in spec["placeholders"]}
    if key == "renewed_hathway":
        sample["connection_id"] = "STB: N70150032970"
    from .operator_profile import brand_copy

    return brand_copy(render_text(text if text is not None else get_template(key), sample))
