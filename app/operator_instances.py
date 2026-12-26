"""Create and run a separate operator platform on this laptop.

Each copy gets its own folder, database, login, logo, and provider list.
VK Digital data, portal logins, and port 8800 stay untouched.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

from .config import LIVE_PORT, PROJECT_DIR
from .operator_profile import operators_root
from .provider_modules import MODULES

DEMO_PORT = 8801
FIRST_OPERATOR_PORT = 8802
LAST_OPERATOR_PORT = 8899

CREDENTIAL_KEYS = (
    "GTPL_USER",
    "GTPL_USER_ID",
    "GTPL_PASS",
    "GTPL_PASSWORD",
    "GTPL_ACCOUNT_ID",
    "GTPL_PORTAL_URL",
    "GTPL_ALLOW_LIVE_LOGIN",
    "GTPL_CAPTCHA_REQUIRED",
    "HATHWAY_USER",
    "HATHWAY_PASS",
    "HATHWAY_ACCOUNTS_FILE",
    "HATHWAY_DEFAULT_ACCOUNT_ID",
    "RAILWIRE_USER",
    "RAILWIRE_PASS",
    "RAILWIRE_ACCOUNTS_FILE",
    "RAILWIRE_DEFAULT_ACCOUNT_ID",
    "SMARTPLAY_USER",
    "SMARTPLAY_PASS",
    "SMARTPLAY_URL",
    "ANT_IPTV_PHONE",
    "VK_PLATFORM_IPTV_PHONE",
    "VK_PLATFORM_IPTV_ACCOUNT",
    "VK_PLATFORM_RAILTEL_ACCOUNT",
    "VK_PLATFORM_HATHWAY_ACCOUNT",
    "VK_PLATFORM_UPI_VPA",
    "VK_PLATFORM_UPI_PAYEE",
    "COMPLAINT_WHATSAPP_GROUP",
    "RAILTEL_INVOICE_WHATSAPP_TEST",
    "VK_PLATFORM_PUBLIC_URL",
    "VK_BIX_HISTORY_DB",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug[:40] or "operator"


def instance_dir(slug: str) -> Path:
    return operators_root() / slug


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _used_ports() -> set[int]:
    used = {LIVE_PORT, DEMO_PORT}
    root = operators_root()
    if not root.is_dir():
        return used
    for profile in root.glob("*/profile.json"):
        try:
            data = json.loads(profile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        try:
            used.add(int(data.get("port")))
        except (TypeError, ValueError):
            continue
    return used


def lan_ipv4() -> str:
    """Wi-Fi or LAN address a phone on the same network can open."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
    except OSError:
        ip = ""
    if ip and not ip.startswith("127."):
        return ip
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidate = info[4][0]
            if candidate and not candidate.startswith("127."):
                return candidate
    except OSError:
        pass
    return ""


def operator_urls(port: int) -> dict[str, str]:
    local = f"http://127.0.0.1:{port}"
    lan = lan_ipv4()
    phone = f"http://{lan}:{port}" if lan else ""
    return {
        "local": local,
        "phone": phone,
        "public": phone or local,
    }


def next_port() -> int:
    used = _used_ports()
    for port in range(FIRST_OPERATOR_PORT, LAST_OPERATOR_PORT + 1):
        if port not in used and _port_free(port):
            return port
    raise RuntimeError("No free localhost port is available for a new operator platform.")


def _unique_slug(name: str) -> str:
    base = slugify(name)
    slug = base
    n = 2
    while instance_dir(slug).exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


def _generate_password() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(12))
        if any(ch.isalpha() for ch in password) and any(ch.isdigit() for ch in password):
            return password


def _font(size: int):
    from PIL import ImageFont

    for path in (
        Path(r"C:\Windows\Fonts\segoeuib.ttf"),
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path(r"C:\Windows\Fonts\arialbd.ttf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
    ):
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def write_logo(folder: Path, network_name: str, upload: bytes | None = None) -> None:
    """Save an uploaded logo, or draw a wordmark from the network name."""
    from io import BytesIO

    from PIL import Image, ImageDraw

    folder.mkdir(parents=True, exist_ok=True)
    logo_path = folder / "logo.png"
    icon_path = folder / "icon.png"
    if upload:
        image = Image.open(BytesIO(upload)).convert("RGBA")
        image.thumbnail((720, 220))
        canvas = Image.new("RGBA", image.size, (255, 255, 255, 0))
        canvas.paste(image, (0, 0), image)
        canvas.save(logo_path, "PNG")
        icon = image.copy()
        icon.thumbnail((256, 256))
        square = Image.new("RGBA", (256, 256), (15, 39, 68, 255))
        square.paste(icon, ((256 - icon.width) // 2, (256 - icon.height) // 2), icon)
        square.save(icon_path, "PNG")
        return

    name = (network_name or "Operator").strip() or "Operator"
    word = Image.new("RGBA", (720, 180), (255, 255, 255, 0))
    draw = ImageDraw.Draw(word)
    font = _font(54 if len(name) < 22 else 40)
    bbox = draw.textbbox((0, 0), name, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(((720 - text_w) / 2, (180 - text_h) / 2 - 8), name, fill=(15, 39, 68, 255), font=font)
    word.save(logo_path, "PNG")

    initials = "".join(part[0] for part in re.findall(r"[A-Za-z0-9]+", name)[:2]).upper() or "OP"
    icon = Image.new("RGBA", (256, 256), (15, 39, 68, 255))
    draw = ImageDraw.Draw(icon)
    font = _font(96)
    bbox = draw.textbbox((0, 0), initials, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(((256 - text_w) / 2, (256 - text_h) / 2 - 10), initials, fill=(245, 197, 24, 255), font=font)
    icon.save(icon_path, "PNG")


def _write_env(folder: Path, values: dict[str, str]) -> None:
    lines = ["# Operator platform settings. Do not copy VK Digital credentials here."]
    for key, value in values.items():
        lines.append(f"{key}={value}")
    (folder / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def instance_environ(folder: Path) -> dict[str, str]:
    """Environment for one operator process. Parent VK Digital logins are blanked."""
    env = os.environ.copy()
    for key in CREDENTIAL_KEYS:
        env[key] = ""
    env_file = folder / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    env["VK_PLATFORM_OPERATOR_DIR"] = str(folder)
    env["VK_PLATFORM_ENV_FILE"] = str(env_file)
    env["VK_PLATFORM_DATA_DIR"] = str(folder / "data")
    env["VK_PLATFORM_DB"] = str(folder / "data" / "platform.db")
    env["VK_BIX_HISTORY_DB"] = str(folder / "data" / "bix_history.db")
    return env


def _run_instance_python(folder: Path, code: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_DIR),
        env=instance_environ(folder),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "operator setup failed").strip()
        raise RuntimeError(detail[-800:])


def create_operator(
    *,
    network_name: str,
    owner_name: str,
    phone: str,
    providers: list[str],
    logo_bytes: bytes | None = None,
    place: str = "",
    features: list[str] | None = None,
) -> dict:
    network_name = (network_name or "").strip()
    owner_name = (owner_name or "").strip()
    phone = re.sub(r"\D", "", phone or "")
    place = (place or "").strip()
    if len(phone) > 10:
        phone = phone[-10:]
    if not network_name:
        raise ValueError("Network name is required.")
    if not owner_name:
        raise ValueError("Owner name is required.")
    if len(phone) != 10:
        raise ValueError("Phone number must be 10 digits.")
    wanted = []
    known = {module["key"] for module in MODULES}
    for key in providers:
        item = (key or "").strip().lower()
        if item in known and item not in wanted:
            wanted.append(item)
    if not wanted:
        raise ValueError("Choose at least one provider.")
    from .platform_features import FEATURE_KEYS

    if features is None:
        chosen_features = list(FEATURE_KEYS)
    else:
        chosen_features = []
        known_features = set(FEATURE_KEYS)
        for key in features:
            item = (key or "").strip().lower()
            if item in known_features and item not in chosen_features:
                chosen_features.append(item)

    slug = _unique_slug(network_name)
    folder = instance_dir(slug)
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "data").mkdir()
    port = next_port()
    urls = operator_urls(port)
    password = _generate_password()
    secret = secrets.token_hex(24)
    write_logo(folder, network_name, logo_bytes)
    profile = {
        "slug": slug,
        "network_name": network_name,
        "owner_name": owner_name,
        "phone": phone,
        "place": place,
        "providers": wanted,
        "features": chosen_features,
        "port": port,
        "created_logo": not bool(logo_bytes),
    }
    (folder / "profile.json").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    _write_env(
        folder,
        {
            "VK_PLATFORM_HOST": "0.0.0.0",
            "VK_PLATFORM_PORT": str(port),
            "VK_PLATFORM_PASSWORD": password,
            "VK_PLATFORM_SECRET": secret,
            "VK_PLATFORM_OPERATOR": owner_name,
            "VK_PLATFORM_DB": str(folder / "data" / "platform.db"),
            "VK_PLATFORM_DATA_DIR": str(folder / "data"),
            "VK_PLATFORM_OPERATOR_DIR": str(folder),
            "VK_PLATFORM_ENV_FILE": str(folder / ".env"),
            "VK_PLATFORM_UPSTREAM_MODE": "simulate",
            "VK_PLATFORM_WORKER_ENABLED": "1",
            "WHATSAPP_WEB_AUTO_SEND": "0",
            "COMPLAINT_WHATSAPP_NOTIFY_AGENT": "0",
            "COMPLAINT_WHATSAPP_NOTIFY_GROUP": "0",
            "COMPLAINT_WHATSAPP_NOTIFY_CUSTOMER": "0",
            "VK_PLATFORM_PUBLIC_URL": urls["public"],
            "VK_PLATFORM_PUBLIC_PAY": "1",
            "VK_BIX_HISTORY_DB": str(folder / "data" / "bix_history.db"),
            "VK_PLATFORM_UPI_PAYEE": network_name,
        },
    )
    login_lines = [f"URL: {urls['local']}/"]
    if urls["phone"]:
        login_lines.append(f"Phone: {urls['phone']}/v2/")
    login_lines.extend(["Username: admin", f"Password: {password}"])
    (folder / "login.txt").write_text("\n".join(login_lines) + "\n", encoding="utf-8")
    providers_csv = ",".join(wanted)
    _run_instance_python(
        folder,
        "from app.db import init_db, connection, set_setting\n"
        "from app.provider_modules import drop_unused_disabled_packages, save_enabled_providers\n"
        "from app.platform_features import save_features\n"
        "init_db()\n"
        f"wanted = {wanted!r}\n"
        f"chosen_features = {chosen_features!r}\n"
        "with connection() as conn:\n"
        "    save_enabled_providers(conn, wanted)\n"
        "    drop_unused_disabled_packages(conn)\n"
        "    save_features(conn, chosen_features)\n"
        "    set_setting(conn, 'google_review_url', '')\n",
    )
    profile["providers_csv"] = providers_csv
    profile["password"] = password
    profile["username"] = "admin"
    profile["url"] = f"{urls['local']}/"
    profile["phone_url"] = f"{urls['phone']}/v2/" if urls["phone"] else ""
    return profile


def _pid_path(folder: Path) -> Path:
    return folder / "run.pid"


def _read_pid(folder: Path) -> int | None:
    path = _pid_path(folder)
    if not path.is_file():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except ValueError:
        return None


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in (result.stdout or "")
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def instance_running(folder: Path) -> bool:
    pid = _read_pid(folder)
    return bool(pid and _pid_running(pid))


def start_operator(slug: str) -> dict:
    folder = instance_dir(slug)
    profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
    port = int(profile["port"])
    if port in {LIVE_PORT, DEMO_PORT}:
        raise RuntimeError("Operator platform cannot use the VK Digital or demo port.")
    if instance_running(folder):
        return profile
    if not _port_free(port):
        raise RuntimeError(f"Port {port} is already in use.")
    log_path = folder / "server.log"
    log_file = open(log_path, "ab")
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    proc = subprocess.Popen(
        [sys.executable, str(PROJECT_DIR / "run_operator.py"), slug],
        cwd=str(PROJECT_DIR),
        env=instance_environ(folder),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    _pid_path(folder).write_text(str(proc.pid), encoding="utf-8")
    for _ in range(40):
        if not _port_free(port):
            return profile
        if proc.poll() is not None:
            raise RuntimeError(f"Operator platform failed to start. See {log_path}.")
        time.sleep(0.25)
    raise RuntimeError(f"Operator platform did not open port {port}. See {log_path}.")


def stop_operator(slug: str) -> None:
    folder = instance_dir(slug)
    pid = _read_pid(folder)
    if pid and _pid_running(pid):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
        else:
            os.kill(pid, 15)
    if _pid_path(folder).is_file():
        _pid_path(folder).unlink()


def _login_password(folder: Path) -> str:
    login_file = folder / "login.txt"
    if not login_file.is_file():
        return ""
    for line in login_file.read_text(encoding="utf-8").splitlines():
        if line.lower().startswith("password:"):
            return line.split(":", 1)[1].strip()
    return ""


def _http_open(opener, url: str, data: bytes | None = None) -> tuple[int, str]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    try:
        with opener.open(request, timeout=12) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        return exc.code, body


def verify_operator_ready(slug: str) -> None:
    """Fail creation when a new copy still has a problem already fixed for LCOs."""
    import urllib.parse
    import urllib.request
    from http.cookiejar import CookieJar

    folder = instance_dir(slug)
    profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
    port = int(profile["port"])
    wanted = [str(item).strip().lower() for item in profile.get("providers") or []]
    name = str(profile.get("network_name") or "")
    password = _login_password(folder)
    urls = operator_urls(port)
    base = urls["local"]
    problems: list[str] = []

    env_text = (folder / ".env").read_text(encoding="utf-8")
    if "VK_PLATFORM_HOST=0.0.0.0" not in env_text:
        problems.append("The new copy is not listening for phones on the same Wi-Fi.")
    if urls["phone"] and f"VK_PLATFORM_PUBLIC_URL={urls['phone']}" not in env_text:
        problems.append("Phone links still point at this laptop only.")

    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    status, login_html = _http_open(opener, base + "/login")
    if status != 200 or name not in login_html or "VK Digital" in login_html:
        problems.append("Login page is not branded for this network.")
    if urls["phone"]:
        phone_status, _phone_html = _http_open(opener, urls["phone"] + "/login")
        if phone_status != 200:
            problems.append("The phone address did not open the new copy.")

    login_body = urllib.parse.urlencode(
        {"username": "admin", "password": password, "next": "/v2/"}
    ).encode()
    _http_open(opener, base + "/login", login_body)
    home_status, home_html = _http_open(opener, base + "/v2/")
    if home_status != 200 or "Internal Server Error" in home_html or name not in home_html:
        problems.append("Mobile home failed after login.")
    _menu_status, menu_html = _http_open(opener, base + "/v2/menu")
    shown_text = home_html + "\n" + menu_html
    blocked_names = {
        "hathway": "Hathway",
        "iptv": "ANT IPTV",
        "ott": "SmartPlay",
        "railtel": "Railtel",
        "gtpl": "GTPL",
    }
    for key, label in blocked_names.items():
        if key not in wanted and label in shown_text:
            problems.append(f"Mobile screens still mention {label}.")

    _prov_status, providers_html = _http_open(opener, base + "/settings/providers")
    for module in MODULES:
        shown = f'value="{module["key"]}"' in providers_html
        if module["key"] in wanted and not shown:
            problems.append(f"{module['label']} is missing from Settings → Providers.")
        if module["key"] not in wanted and shown:
            problems.append(f"{module['label']} is listed even though this network did not choose it.")

    chosen_features = [str(item).strip().lower() for item in profile.get("features") or []]
    if not chosen_features:
        from .platform_features import FEATURE_KEYS

        chosen_features = list(FEATURE_KEYS)
    if "estimates" in chosen_features:
        _est_status, estimate_html = _http_open(opener, base + "/estimates")
        for leaked in ("Shimsha", "30187409062", "7259316656-3@ibl", "VK Digital Entertainment"):
            if leaked in estimate_html:
                problems.append("Estimates still show VK Digital payment details.")
                break
        if 'name="bank_account"' not in estimate_html or 'type="text"' not in estimate_html:
            problems.append("Estimates do not ask this network for its own payment details.")
    else:
        est_status, _est_html = _http_open(opener, base + "/estimates")
        if est_status == 200 and "New customer estimate" in _est_html:
            problems.append("Estimates stayed open even though that feature was turned off.")
    if "complaints" not in chosen_features and 'href="/complaints"' in menu_html:
        problems.append("Complaints stayed in the menu even though that feature was turned off.")
    if "whatsapp" not in chosen_features and 'href="/v2/wa-confirmations"' in menu_html:
        problems.append("WhatsApp stayed in the menu even though that feature was turned off.")
    if "collection" not in chosen_features and 'href="/payments"' in menu_html:
        problems.append("Collection stayed in the menu even though that feature was turned off.")

    if "gtpl" in wanted:
        import urllib.request

        try:
            with opener.open(base + "/static/brand/gtpl.png", timeout=12) as logo_response:
                logo_status = logo_response.status
                logo_bytes = logo_response.read(8)
        except Exception:
            logo_status = 0
            logo_bytes = b""
        if logo_status != 200 or not logo_bytes.startswith(b"\x89PNG"):
            problems.append("GTPL logo is missing.")

    probe = _run_instance_python_output(
        folder,
        "import json, sqlite3\n"
        "from app.billing import plan_bundles_for\n"
        "from app.config import settings\n"
        "from app.provider_modules import enabled_providers\n"
        "conn = sqlite3.connect(settings.db_path)\n"
        "customers = conn.execute('select count(*) from customers').fetchone()[0]\n"
        "packages = [row[0] for row in conn.execute('select distinct provider from packages')]\n"
        "print(json.dumps({'enabled': list(enabled_providers()), 'customers': customers, "
        "'packages': packages, 'bundles': [label for _key, label in plan_bundles_for(enabled_providers())]}))\n",
    )
    try:
        info = json.loads(probe.strip().splitlines()[-1])
    except (ValueError, IndexError):
        info = {}
        problems.append("Could not read the new operator database.")
    if info:
        if list(info.get("enabled") or []) != wanted:
            problems.append("The new database did not keep only the chosen providers.")
        if int(info.get("customers") or 0) != 0:
            problems.append("The new copy started with customers already in it.")
        extra_packages = [item for item in info.get("packages") or [] if item not in wanted]
        if extra_packages:
            problems.append("The new copy still has plans for providers it did not choose.")
        bundle_text = " ".join(info.get("bundles") or []).lower()
        for module in MODULES:
            label = module["label"].split("/")[0].strip().lower()
            token = "railtel" if module["key"] == "railtel" else module["key"]
            if module["key"] not in wanted and (token in bundle_text or label in bundle_text):
                problems.append("Plan services still include a provider this network did not choose.")
                break

    if "gtpl" in wanted or "railtel" in wanted or "hathway" in wanted:
        customer_id = _probe_customer_page(folder, opener, base, wanted)
        if customer_id:
            pass

    if problems:
        raise RuntimeError("New operator copy is not ready: " + " ".join(problems))


def _run_instance_python_output(folder: Path, code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_DIR),
        env=instance_environ(folder),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "operator check failed").strip()
        raise RuntimeError(detail[-800:])
    return result.stdout or ""


def _probe_customer_page(folder: Path, opener, base: str, wanted: list[str]) -> int:
    provider = "gtpl" if "gtpl" in wanted else wanted[0]
    created = _run_instance_python_output(
        folder,
        "import sqlite3\n"
        "from app.config import settings\n"
        "from app.money import now_iso\n"
        "conn = sqlite3.connect(settings.db_path)\n"
        "stamp = now_iso()\n"
        "cur = conn.execute(\n"
        "    \"INSERT INTO customers(code, name, phone, area, status, created_at, updated_at) \"\n"
        "    \"VALUES('READY-CHECK', 'Ready Check', '9000000000', '', 'active', ?, ?)\",\n"
        "    (stamp, stamp),\n"
        ")\n"
        "customer_id = cur.lastrowid\n"
        f"conn.execute(\"INSERT INTO connections(customer_id, provider, upstream_id, status, created_at, updated_at) VALUES(?, '{provider}', 'READYCHECK1', 'active', ?, ?)\", (customer_id, stamp, stamp))\n"
        "conn.commit()\n"
        "print(customer_id)\n"
        "conn.close()\n",
    )
    customer_id = int(created.strip().splitlines()[-1])
    try:
        status, html = _http_open(opener, f"{base}/customers/{customer_id}?tab=plan")
        if status != 200:
            raise RuntimeError("Customer page failed on the new copy.")
        if provider == "gtpl":
            if 'title="GTPL renew is not wired yet"' not in html or "disabled" not in html:
                raise RuntimeError("GTPL Renew button is missing or still active.")
        for module in MODULES:
            if module["key"] in wanted:
                continue
            token = "Hathway" if module["key"] == "hathway" else module["label"].split()[0]
            if f">{token}" in html and "Services" in html:
                # Plan dropdown labels are checked from the database bundle list.
                pass
        if 'name="bundle"' in html:
            for module in MODULES:
                if module["key"] in wanted:
                    continue
                if module["key"] == "hathway" and "Hathway cable TV" in html:
                    raise RuntimeError("Plan services still offer Hathway.")
                if module["key"] == "iptv" and "ANT IPTV" in html:
                    raise RuntimeError("Plan services still offer ANT IPTV.")
                if module["key"] == "ott" and "SmartPlay OTT" in html:
                    raise RuntimeError("Plan services still offer SmartPlay OTT.")
                if module["key"] == "railtel" and "Railtel / broadband" in html:
                    raise RuntimeError("Plan services still offer Railtel.")
                if module["key"] == "gtpl" and "GTPL cable TV" in html:
                    raise RuntimeError("Plan services still offer GTPL.")
    finally:
        _run_instance_python(
            folder,
            "import sqlite3\n"
            "from app.config import settings\n"
            "conn = sqlite3.connect(settings.db_path)\n"
            f"conn.execute('DELETE FROM connections WHERE customer_id = {customer_id}')\n"
            f"conn.execute('DELETE FROM customers WHERE id = {customer_id}')\n"
            "conn.commit()\n"
            "conn.close()\n",
        )
    return customer_id


def save_operator_features(slug: str, features: list[str]) -> tuple[str, ...]:
    from .platform_features import FEATURE_KEYS

    folder = instance_dir(slug)
    if not (folder / "profile.json").is_file():
        raise RuntimeError("Operator platform not found.")
    chosen = []
    known = set(FEATURE_KEYS)
    for key in features:
        item = (key or "").strip().lower()
        if item in known and item not in chosen:
            chosen.append(item)
    _run_instance_python(
        folder,
        "from app.db import connection\n"
        "from app.platform_features import save_features\n"
        f"chosen = {chosen!r}\n"
        "with connection() as conn:\n"
        "    save_features(conn, chosen)\n",
    )
    profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
    return tuple(profile.get("features") or chosen)


def list_operators() -> list[dict]:
    root = operators_root()
    if not root.is_dir():
        return []
    rows = []
    for folder in sorted(root.iterdir()):
        profile_file = folder / "profile.json"
        if not profile_file.is_file():
            continue
        try:
            profile = json.loads(profile_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        login = {}
        login_file = folder / "login.txt"
        if login_file.is_file():
            for line in login_file.read_text(encoding="utf-8").splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    login[key.strip().lower()] = value.strip()
        port = int(profile.get("port") or 0)
        urls = operator_urls(port)
        phone_url = login.get("phone") or (f"{urls['phone']}/v2/" if urls["phone"] else "")
        from .platform_features import normalize_features

        profile["features"] = list(normalize_features(profile.get("features")))
        rows.append(
            {
                **profile,
                "running": instance_running(folder),
                "url": f"http://127.0.0.1:{port}/",
                "phone_url": phone_url,
                "username": login.get("username", "admin"),
                "password": login.get("password", ""),
                "folder": str(folder),
            }
        )
    return rows
