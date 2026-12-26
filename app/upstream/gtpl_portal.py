"""Live GTPL Saathi dealer module.

This portal robot is independent of any one cable operator. An installation
turns GTPL on in Settings → Providers and saves that operator's own dealer
login. Login uses the saved username and password. The portal captcha is read
with the same local Tesseract OCR method Hathway uses, then retried on a fresh
login page if the read is wrong. No operator types the captcha.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from ..config import settings

LOGIN_URL = "https://www.gtplsaathi.com/login.aspx"
HOME_URL = "https://www.gtplsaathi.com/home.aspx"
DASHBOARD_URL = "https://www.gtplsaathi.com/Dashboard.aspx"
LOCK_FILE = Path(settings.db_path).parent / ".gtpl_session.lock"
_WIN_TESSERACT = r"C:\Program Files\Tesseract-OCR\tesseract.exe"


def _headless() -> bool:
    raw = (os.getenv("GTPL_HEADLESS") or "true").strip().lower()
    return raw in {"1", "true", "yes"}


def _credentials() -> tuple[str, str, str]:
    url = (os.getenv("GTPL_PORTAL_URL") or "").strip() or "https://www.gtplsaathi.com/"
    user = (os.getenv("GTPL_USER") or os.getenv("GTPL_USER_ID") or "").strip()
    password = (os.getenv("GTPL_PASS") or os.getenv("GTPL_PASSWORD") or "").strip()
    if not user or not password:
        raise RuntimeError("GTPL_USER and GTPL_PASS must be set before a live GTPL login.")
    return url, user, password


def _visible_text(page) -> str:
    try:
        return page.inner_text("body")
    except Exception:
        return ""


def _wallet_from_text(text: str) -> str:
    match = re.search(r"Wallet Balance\s*:\s*([0-9]+(?:\.[0-9]+)?)", text or "", re.I)
    return match.group(1) if match else ""


def _count_after(label: str, text: str) -> str:
    match = re.search(rf"(?<![A-Za-z]){label}\s*([0-9]+)", text or "", re.I)
    return match.group(1) if match else ""


def _dashboard_counts(text: str) -> dict[str, str]:
    """Read Customer Summary totals from the GTPL dashboard text."""
    block = text or ""
    summary = re.search(
        r"Customer Summary(.*?)(?:Due For Renewal|Auto Renewal|STB Summary|$)",
        block,
        re.I | re.S,
    )
    source = summary.group(1) if summary else block
    active = _count_after(r"Active", source)
    inactive = _count_after(r"InActive", source) or _count_after(r"Inactive", source)
    total = ""
    total_match = re.search(r"Total\s*([0-9]+)", source, re.I)
    if total_match:
        total = total_match.group(1)
    if not total and active and inactive:
        total = str(int(active) + int(inactive))
    return {"active": active, "inactive": inactive, "total": total}


class _SessionLock:
    def __enter__(self):
        if LOCK_FILE.exists():
            age = time.time() - LOCK_FILE.stat().st_mtime
            if age < 600:
                raise RuntimeError("A GTPL portal session is already open. Wait for it to finish.")
            LOCK_FILE.unlink()
        LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if LOCK_FILE.exists():
            LOCK_FILE.unlink()


def _save_failure(page, label: str) -> str:
    settings.screenshot_dir.mkdir(parents=True, exist_ok=True)
    path = settings.screenshot_dir / f"gtpl_{label}_{int(time.time())}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:
        return ""


def solve_captcha(element, length: int = 6) -> str:
    """Read a GTPL captcha image the same way Hathway login does."""
    try:
        import pytesseract
        from PIL import Image, ImageEnhance
    except ImportError:
        return ""

    pytesseract.pytesseract.tesseract_cmd = os.getenv("TESSERACT_CMD") or (
        _WIN_TESSERACT if os.path.isfile(_WIN_TESSERACT) else "tesseract"
    )
    settings.screenshot_dir.mkdir(parents=True, exist_ok=True)
    img_path = settings.screenshot_dir / "gtpl_temp_captcha.png"
    try:
        element.screenshot(path=str(img_path))
        img = Image.open(img_path).convert("L")
        img = ImageEnhance.Contrast(img).enhance(3.0)
        config = (
            r"--psm 6 -c tessedit_char_whitelist="
            r"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        )
        text = pytesseract.image_to_string(img, config=config).strip()
        return "".join(filter(str.isalnum, text))[:length]
    except Exception:
        return ""
    finally:
        if img_path.exists():
            try:
                img_path.unlink()
            except Exception:
                pass


def _still_on_login(page) -> bool:
    try:
        return page.locator("#txtuser").count() > 0
    except Exception:
        return "login.aspx" in (page.url or "").lower()


def _login(page) -> None:
    url, user, password = _credentials()
    last_error = "GTPL login failed. Check the username or password."
    for attempt in range(1, 4):
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        if page.locator("#txtuser").count() == 0:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("#txtuser", timeout=30000)
        page.wait_for_selector("#imgSecurityCode", timeout=30000)
        page.fill("#txtuser", user)
        page.fill("#txtpassword", password)
        captcha = solve_captcha(page.locator("#imgSecurityCode").first, 6)
        if len(captcha) < 4:
            last_error = "GTPL captcha OCR was too short. Retrying login."
            page.wait_for_timeout(800)
            continue
        page.fill("#txtSecurityCode", captcha)
        page.click("#btn_login")
        page.wait_for_timeout(4000)
        if _still_on_login(page):
            text = _visible_text(page).strip()
            last_error = text or "GTPL login failed. Captcha OCR may have misread the image."
            page.wait_for_timeout(800)
            continue
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("#ContentPlaceHolder1_search_txtserial", timeout=30000)
        return
    raise RuntimeError(last_error)


def _first_match(pattern: str, text: str) -> str:
    match = re.search(pattern, text or "", re.I | re.M)
    return match.group(1).strip() if match else ""


_PACKAGE_ROW_WITH_MRP = re.compile(
    r"\b([0-9]{6,})\s+"
    r"([A-Z0-9][A-Z0-9 \-/]*?[A-Z0-9])\s+"
    r"([0-9]+\.[0-9]{2})\s+"
    r"(ACTIVE|INACTIVE|EXPIRED|SUSPEND(?:ED)?)\s+"
    r"([0-9]{2}/[0-9]{2}/[0-9]{4})\s+"
    r"([0-9]{2}/[0-9]{2}/[0-9]{4})\s+"
    r"([0-9]{2}/[0-9]{2}/[0-9]{4})",
    re.I,
)
_PACKAGE_ROW = re.compile(
    r"\b([0-9]{6,})\s+"
    r"([A-Z0-9][A-Z0-9 \-/]*?[A-Z0-9])\s+"
    r"(ACTIVE|INACTIVE|EXPIRED|SUSPEND(?:ED)?)\s+"
    r"([0-9]{2}/[0-9]{2}/[0-9]{4})\s+"
    r"([0-9]{2}/[0-9]{2}/[0-9]{4})\s+"
    r"([0-9]{2}/[0-9]{2}/[0-9]{4})",
    re.I,
)


def _date_key(value: str) -> tuple[int, int, int]:
    day, month, year = (int(part) for part in value.split("/"))
    return year, month, day


def _package_rows(text: str) -> list[dict[str, str]]:
    """Read plan rows from Customer Package Summary or Disconnected Package List.

    Current summary rows include MRP. Disconnected rows do not. Both carry
    Start Date, End Date, and Effective Date. Issued On and Warranty End are
    not package dates.
    """
    flat = re.sub(r"\s+", " ", text or "")
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for match in _PACKAGE_ROW_WITH_MRP.finditer(flat):
        row = {
            "contract": match.group(1),
            "plan_name": match.group(2).strip(),
            "package_status": match.group(4).upper(),
            "start_date": match.group(5),
            "expiry": match.group(6),
            "effective_date": match.group(7),
        }
        key = (row["contract"], row["plan_name"], row["expiry"])
        if key not in seen:
            seen.add(key)
            rows.append(row)
    for match in _PACKAGE_ROW.finditer(flat):
        row = {
            "contract": match.group(1),
            "plan_name": match.group(2).strip(),
            "package_status": match.group(3).upper(),
            "start_date": match.group(4),
            "expiry": match.group(5),
            "effective_date": match.group(6),
        }
        key = (row["contract"], row["plan_name"], row["expiry"])
        if key not in seen:
            seen.add(key)
            rows.append(row)
    return rows


def _chosen_package(text: str) -> dict[str, str] | None:
    rows = _package_rows(text)
    if not rows:
        return None
    active = [row for row in rows if row["package_status"] == "ACTIVE"]
    pool = active or rows
    return max(pool, key=lambda row: _date_key(row["expiry"]))


def _package_name(flat: str) -> str:
    """Read the package row, not the table headings in front of it."""
    chosen = _chosen_package(flat)
    if chosen:
        return chosen["plan_name"]
    priced = re.search(
        r"\b([A-Z][A-Z0-9]*(?:[ \-][A-Z0-9]+)+)\s+Price:",
        flat or "",
        re.I,
    )
    return priced.group(1).strip() if priced else ""


def _status_message(result: dict[str, Any]) -> str:
    return (
        f"Status {result.get('status') or 'unknown'}; "
        f"plan {result.get('plan_name') or 'unknown'}; "
        f"start {result.get('start_date') or 'unknown'}; "
        f"end {result.get('expiry') or 'unknown'}; "
        f"effective {result.get('effective_date') or 'unknown'}"
    )


def _apply_package(result: dict[str, Any], text: str) -> None:
    chosen = _chosen_package(text)
    if not chosen:
        return
    result["plan_name"] = chosen["plan_name"]
    result["package_status"] = chosen["package_status"]
    result["start_date"] = chosen["start_date"]
    result["expiry"] = chosen["expiry"]
    result["effective_date"] = chosen["effective_date"]
    result["valid_upto"] = chosen["expiry"]


def _parse_status(text: str, subscriber_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "success": False,
        "provider": "gtpl",
        "subscriber_id": subscriber_id,
        "status": "",
        "plan_name": "",
        "package_status": "",
        "start_date": "",
        "expiry": "",
        "effective_date": "",
        "valid_upto": "",
        "account_id": "",
        "stb_no": "",
        "wallet_balance": _wallet_from_text(text),
        "message": "",
        "error": "",
    }
    result["account_id"] = _first_match(r"ACCOUNT\s*#?\s*([0-9]+)", text)
    result["stb_no"] = _first_match(r"STB No\.\s*:\s*([A-Z0-9]+)", text)
    result["status"] = _first_match(r"Status\s*:\s*([A-Z]+)", text)
    flat = re.sub(r"\s+", " ", text or "")
    _apply_package(result, flat)
    if not result["plan_name"]:
        result["plan_name"] = _package_name(flat)
    # End Date is the due date. Do not fall back to Issued On or Warranty End.
    if not result["expiry"]:
        result["expiry"] = _first_match(r"End Date\s*([0-9]{2}/[0-9]{2}/[0-9]{4})", flat)
        result["valid_upto"] = result["expiry"]
    lowered = (text or "").lower()
    if "no record found" in lowered or "cannot find table 0" in lowered:
        result["error"] = "STB not found"
        return result
    if result["status"] or result["plan_name"] or result["stb_no"]:
        result["success"] = True
        result["message"] = _status_message(result)
        return result
    result["error"] = "Customer status could not be read from the portal page."
    return result


def _search_home(page, subscriber_id: str, account_id: str | None) -> tuple[str, str]:
    page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector("#ContentPlaceHolder1_search_txtserial", timeout=30000)
    page.fill("#ContentPlaceHolder1_search_txtserial", "")
    page.fill("#ContentPlaceHolder1_search_txtaccount", "")
    page.fill("#ContentPlaceHolder1_search_txtmobile", "")
    if account_id:
        page.fill("#ContentPlaceHolder1_search_txtaccount", account_id)
    else:
        page.fill("#ContentPlaceHolder1_search_txtserial", subscriber_id)
    page.click("#ContentPlaceHolder1_search_btnSearch")
    page.wait_for_timeout(3000)
    text = _visible_text(page)
    if (not account_id) and "no record found" in text.lower():
        page.fill("#ContentPlaceHolder1_search_txtserial", "")
        page.fill("#ContentPlaceHolder1_search_txtaccount", subscriber_id)
        page.click("#ContentPlaceHolder1_search_btnSearch")
        page.wait_for_timeout(3000)
        text = _visible_text(page)
    try:
        filled_account = page.input_value("#ContentPlaceHolder1_search_txtaccount")
    except Exception:
        filled_account = ""
    return text, filled_account


def _open_disconnected_packages(page) -> str:
    """Open the read-only disconnected plan list. Inactive boxes hide the current summary."""
    link = page.get_by_text("Disconnected Package List", exact=False)
    if link.count() == 0:
        return ""
    link.first.click()
    page.wait_for_timeout(2500)
    return _visible_text(page)


def _with_portal(label: str, work) -> dict[str, Any]:
    page = None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "success": False,
            "provider": "gtpl",
            "error": "Playwright is not installed, so the GTPL portal cannot be opened.",
        }
    try:
        with _SessionLock():
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=_headless())
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                try:
                    _login(page)
                    result = work(page)
                    try:
                        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    return result
                finally:
                    browser.close()
    except Exception as exc:
        result = {"success": False, "provider": "gtpl", "error": str(exc)}
        if page:
            result["screenshot"] = _save_failure(page, label)
        return result


def check_gtpl_portal(subscriber_id: str, account_id: str | None = None) -> dict[str, Any]:
    """Login with OCR captcha, search the setup box, and read its portal status."""
    subscriber_id = (subscriber_id or "").strip()

    def work(page) -> dict[str, Any]:
        text, filled_account = _search_home(page, subscriber_id, account_id)
        result = _parse_status(text, subscriber_id)
        if result.get("success") and not result.get("expiry"):
            disconnected = _open_disconnected_packages(page)
            if disconnected:
                _apply_package(result, disconnected)
                if not result.get("plan_name"):
                    result["plan_name"] = _package_name(disconnected)
                result["message"] = _status_message(result)
        if filled_account:
            result["account_id"] = filled_account
        if not result["success"]:
            result["screenshot"] = _save_failure(page, "status")
            if not result["error"]:
                result["error"] = "Status check failed."
        return result

    result = _with_portal("status", work)
    result.setdefault("subscriber_id", subscriber_id)
    result.setdefault("provider", "gtpl")
    return result


SUSPEND_URL = "https://www.gtplsaathi.com/Suspend.aspx"


MARK_SELECT = "#ContentPlaceHolder1_com_complain"
REASON_SELECT = "#ContentPlaceHolder1_com_reason"
NOTES_BOX = "#ContentPlaceHolder1_txt_notes"
SERIAL_BOX = "#ContentPlaceHolder1_txtserial"
ACCOUNT_BOX = "#ContentPlaceHolder1_txtAccount"
SEARCH_BUTTON = "#ContentPlaceHolder1_btn_visible"
SUBMIT_BUTTON = "#ContentPlaceHolder1_btn_ORDER"


def _customer_status(text: str) -> str:
    return _first_match(r"Status\s*:\s*([A-Z]+)", text).upper()


def _customer_found(text: str) -> bool:
    lowered = (text or "").lower()
    if "no record found" in lowered:
        return False
    return bool(_customer_status(text)) and "name" in lowered


def _status_matches(want: str, status: str) -> bool:
    status = (status or "").upper()
    if want == "suspend":
        return status in {"INACTIVE", "SUSPEND", "SUSPENDED"}
    # PENDING means the portal accepted the reactivation and will show ACTIVE shortly.
    return status in {"ACTIVE", "PENDING"}


def _select_dropdown(page, selector: str, labels: tuple[str, ...], missing: str) -> str:
    dropdown = page.locator(selector)
    if dropdown.count() == 0:
        raise RuntimeError(missing)
    options = dropdown.locator("option")
    wanted = [label.strip().lower() for label in labels]
    chosen = ""
    chosen_index = -1
    for index in range(options.count()):
        label = (options.nth(index).inner_text() or "").strip()
        if label.lower() in wanted:
            # Prefer the first listed label, so "Suspend" wins over "SUSPEND".
            rank = wanted.index(label.lower())
            if chosen_index < 0 or rank < wanted.index(chosen.lower()):
                chosen = label
                chosen_index = index
    if chosen_index < 0:
        raise RuntimeError(missing)
    dropdown.select_option(index=chosen_index)
    return chosen


def _suspend_search(page, subscriber_id: str) -> str:
    page.goto(SUSPEND_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(SERIAL_BOX, timeout=30000)
    page.fill(SERIAL_BOX, "")
    page.fill(ACCOUNT_BOX, "")
    page.fill(SERIAL_BOX, subscriber_id)
    page.click(SEARCH_BUTTON)
    page.wait_for_timeout(3500)
    text = _visible_text(page)
    if _customer_found(text):
        return text
    page.fill(SERIAL_BOX, "")
    page.fill(ACCOUNT_BOX, subscriber_id)
    page.click(SEARCH_BUTTON)
    page.wait_for_timeout(3500)
    return _visible_text(page)


def _ensure_mark(page, want: str) -> None:
    """The portal often locks Mark Customer as on the action it will submit."""
    dropdown = page.locator(MARK_SELECT)
    if dropdown.count() == 0:
        raise RuntimeError("GTPL Mark Customer as dropdown was not found.")
    current = (dropdown.input_value() or "").strip().upper()
    wanted = "SUSPEND" if want == "suspend" else "ACTIVE"
    if current == wanted:
        return
    if dropdown.is_disabled():
        raise RuntimeError(
            f"GTPL locked Mark Customer as on {current or 'unknown'}, "
            f"so it cannot be set to {want}."
        )
    labels = ("Suspend", "SUSPEND") if want == "suspend" else ("Active", "ACTIVE")
    _select_dropdown(
        page,
        MARK_SELECT,
        labels,
        f"GTPL Mark Customer as dropdown did not offer {want}.",
    )


def _mark_customer(page, want: str) -> None:
    _ensure_mark(page, want)
    if want == "suspend":
        reason_labels = ("STB Block", "Payment Due")
    else:
        reason_labels = ("Payment Received",)
    _select_dropdown(
        page,
        REASON_SELECT,
        reason_labels,
        "GTPL reason dropdown did not offer a usable reason.",
    )
    notes = page.locator(NOTES_BOX)
    if notes.count():
        notes.fill((settings.operator or "Operator").strip() or "Operator")
    submit = page.locator(SUBMIT_BUTTON)
    if submit.count() == 0:
        raise RuntimeError("GTPL Suspend / Active submit button was not found.")
    submit.click()
    page.wait_for_timeout(4000)


def _change_gtpl_status(subscriber_id: str, want: str) -> dict[str, Any]:
    subscriber_id = (subscriber_id or "").strip()

    def work(page) -> dict[str, Any]:
        before = _suspend_search(page, subscriber_id)
        if not _customer_found(before):
            return {
                "success": False,
                "provider": "gtpl",
                "subscriber_id": subscriber_id,
                "error": "STB not found",
                "screenshot": _save_failure(page, want),
            }
        before_status = _customer_status(before)
        if not _status_matches(want, before_status):
            _mark_customer(page, want)
        after = _suspend_search(page, subscriber_id)
        status = _customer_status(after)
        ok = _customer_found(after) and _status_matches(want, status)
        if ok and want == "active" and status == "PENDING":
            message = (
                "GTPL reactivation was submitted. Portal status is pending "
                "and should become active in a few minutes."
            )
        elif ok:
            message = f"GTPL portal status is {status}."
        else:
            message = f"GTPL box marked {want}."
        result = {
            "success": bool(ok),
            "provider": "gtpl",
            "subscriber_id": subscriber_id,
            "status": status,
            "message": message,
            "error": "" if ok else f"GTPL did not confirm the box as {want}. Portal status is {status or 'unknown'}.",
        }
        if not ok:
            result["screenshot"] = _save_failure(page, want)
        return result

    return _with_portal(want, work)


CHANGE_URL = "https://www.gtplsaathi.com/ChangeOrder.aspx"


def _search_change_order(page, subscriber_id: str) -> str:
    page.goto(CHANGE_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector("#ContentPlaceHolder1_txtserial", timeout=30000)
    page.fill("#ContentPlaceHolder1_txtserial", subscriber_id)
    page.fill("#ContentPlaceHolder1_txtAccount", "")
    page.click("#ContentPlaceHolder1_btn_visible")
    page.wait_for_timeout(3000)
    text = _visible_text(page)
    if "no record found" in text.lower():
        page.fill("#ContentPlaceHolder1_txtserial", "")
        page.fill("#ContentPlaceHolder1_txtAccount", subscriber_id)
        page.click("#ContentPlaceHolder1_btn_visible")
        page.wait_for_timeout(3000)
        text = _visible_text(page)
    return text


def _radio_label(page, radio_id: str) -> str:
    label = page.locator(f"label[for='{radio_id}']")
    if label.count() == 0:
        return ""
    return " ".join((label.first.inner_text() or "").split())


def _current_change_package(page) -> str:
    label = _radio_label(page, "ContentPlaceHolder1_rptDC_0")
    if " - " in label:
        return label.split(" - ", 1)[1].strip()
    return label.strip()


def _language_for_package(name: str) -> str:
    from ..gtpl_packages import language_for_plan

    return language_for_plan(name)


def _open_new_packages(page, language: str) -> None:
    page.select_option("#ContentPlaceHolder1_drop_package_type", label="GTPL PACKAGE")
    page.wait_for_selector("#ContentPlaceHolder1_drop_lang", timeout=20000)
    page.select_option("#ContentPlaceHolder1_drop_lang", label=language)
    page.wait_for_selector("input[id^='ContentPlaceHolder1_rptDCNew_']", timeout=20000)


def _new_package_choices(page) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    radios = page.locator("input[id^='ContentPlaceHolder1_rptDCNew_']")
    for index in range(radios.count()):
        node = radios.nth(index)
        radio_id = node.get_attribute("id") or ""
        code = (node.get_attribute("value") or "").strip()
        name = _radio_label(page, radio_id)
        if code and name:
            rows.append({"code": code, "name": name, "package_type": "GTPL PACKAGE"})
    return rows


def read_gtpl_change_packages(subscriber_id: str, account_id: str | None = None) -> dict[str, Any]:
    """Read the Change Order new-package list for one STB. Does not submit a change."""
    del account_id
    subscriber_id = (subscriber_id or "").strip()

    def work(page) -> dict[str, Any]:
        text = _search_change_order(page, subscriber_id)
        if "no record found" in text.lower():
            return {"success": False, "provider": "gtpl", "error": "STB not found"}
        current = _current_change_package(page)
        if not current:
            return {
                "success": False,
                "provider": "gtpl",
                "error": "GTPL Change Order did not show the current package.",
                "screenshot": _save_failure(page, "package_list"),
            }
        language = _language_for_package(current)
        _open_new_packages(page, language)
        packages = _new_package_choices(page)
        if not packages:
            return {
                "success": False,
                "provider": "gtpl",
                "error": "GTPL Change Order did not list any new packages.",
                "screenshot": _save_failure(page, "package_list"),
            }
        return {
            "success": True,
            "provider": "gtpl",
            "subscriber_id": subscriber_id,
            "current_package": current,
            "language": language,
            "packages": packages,
            "message": f"Read {len(packages)} GTPL packages for {language}.",
            "error": "",
        }

    result = _with_portal("package_list", work)
    result.setdefault("provider", "gtpl")
    result.setdefault("subscriber_id", subscriber_id)
    return result


def change_gtpl_package(
    subscriber_id: str,
    package_code: str,
    package_name: str = "",
    account_id: str | None = None,
) -> dict[str, Any]:
    """Select another Change Order package and submit Change Order."""
    del account_id
    subscriber_id = (subscriber_id or "").strip()
    package_code = (package_code or "").strip()
    package_name = (package_name or "").strip()

    def work(page) -> dict[str, Any]:
        text = _search_change_order(page, subscriber_id)
        if "no record found" in text.lower():
            return {"success": False, "provider": "gtpl", "error": "STB not found"}
        current = _current_change_package(page)
        if not current:
            return {
                "success": False,
                "provider": "gtpl",
                "error": "GTPL Change Order did not show the current package.",
                "screenshot": _save_failure(page, "change_package"),
            }
        if package_name and current.upper() == package_name.upper():
            return {
                "success": False,
                "provider": "gtpl",
                "error": f"This STB is already on {current}.",
                "plan_name": current,
            }
        language = _language_for_package(current or package_name)
        _open_new_packages(page, language)
        choice = page.locator(
            f"input[id^='ContentPlaceHolder1_rptDCNew_'][value='{package_code}']"
        )
        if choice.count() == 0:
            return {
                "success": False,
                "provider": "gtpl",
                "error": f"GTPL did not offer package {package_name or package_code} for this STB.",
                "screenshot": _save_failure(page, "change_package"),
            }
        choice.first.check()
        page.on("dialog", lambda dialog: dialog.accept())
        page.click("#ContentPlaceHolder1_btn_ORDER")
        page.wait_for_timeout(4000)
        after = _visible_text(page)
        lowered = after.lower()
        if "otp" in lowered and ("send otp" in lowered or "verify" in lowered):
            return {
                "success": False,
                "provider": "gtpl",
                "error": "GTPL asked for an OTP. The package was not changed.",
                "screenshot": _save_failure(page, "change_package"),
            }
        _search_change_order(page, subscriber_id)
        now_package = _current_change_package(page)
        wanted = package_name or package_code
        if now_package and package_name and now_package.upper() == package_name.upper():
            return {
                "success": True,
                "provider": "gtpl",
                "subscriber_id": subscriber_id,
                "plan_name": now_package,
                "package_code": package_code,
                "previous_package": current,
                "message": f"Package changed from {current} to {now_package}.",
                "error": "",
            }
        detail = " ".join(after.split())
        for marker in ("insufficient", "balance", "error", "failed", "success", "changed"):
            if marker in lowered:
                break
        return {
            "success": False,
            "provider": "gtpl",
            "plan_name": now_package,
            "error": (
                f"GTPL did not switch this STB to {wanted}. "
                f"Current package is {now_package or 'unknown'}. "
                + (detail[:240] if detail else "")
            ).strip(),
            "screenshot": _save_failure(page, "change_package"),
        }

    result = _with_portal("change_package", work)
    result.setdefault("provider", "gtpl")
    result.setdefault("subscriber_id", subscriber_id)
    return result


def check_gtpl_suspend(subscriber_id: str, account_id: str | None = None) -> dict[str, Any]:
    del account_id
    return _change_gtpl_status(subscriber_id, "suspend")


def check_gtpl_activate(subscriber_id: str, account_id: str | None = None) -> dict[str, Any]:
    del account_id
    return _change_gtpl_status(subscriber_id, "active")


def check_gtpl_dashboard_stats(
    account_id: str | None = None,
    extras: dict | None = None,
) -> dict[str, Any]:
    """Login, read wallet on home, then read active box counts on Dashboard."""
    del extras
    result: dict[str, Any] = {
        "success": False,
        "provider": "gtpl",
        "account_id": account_id or "",
        "wallet_balance": "",
        "active": "",
        "inactive": "",
        "total": "",
        "operator": (os.getenv("GTPL_USER") or os.getenv("GTPL_USER_ID") or "").strip(),
        "error": "",
    }
    page = None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        result["error"] = "Playwright is not installed, so the GTPL portal cannot be opened."
        return result

    try:
        with _SessionLock():
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=_headless())
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                try:
                    _login(page)
                    home_text = _visible_text(page)
                    result["wallet_balance"] = _wallet_from_text(home_text)
                    page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(2500)
                    dash_text = _visible_text(page)
                    if not result["wallet_balance"]:
                        result["wallet_balance"] = _wallet_from_text(dash_text)
                    counts = _dashboard_counts(dash_text)
                    result.update(counts)
                    if result["wallet_balance"] and result["active"]:
                        result["success"] = True
                        result["message"] = (
                            f"GTPL wallet {result['wallet_balance']}, "
                            f"active {result['active']}, inactive {result['inactive'] or '—'}, "
                            f"total {result['total'] or '—'}"
                        )
                    elif result["wallet_balance"]:
                        result["error"] = "GTPL wallet was read, but the dashboard active box count was not visible."
                        result["screenshot"] = _save_failure(page, "dashboard")
                    else:
                        result["error"] = "GTPL wallet balance was not visible after login."
                        result["screenshot"] = _save_failure(page, "wallet")
                    try:
                        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                finally:
                    browser.close()
    except Exception as exc:
        result["error"] = str(exc)
        if page:
            result["screenshot"] = _save_failure(page, "login")
    return result
