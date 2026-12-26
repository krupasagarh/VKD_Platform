"""Public Railtel / Hathway / GTPL cards so WhatsApp can show a logo preview.

wa.me messages are text-only; WhatsApp picks up og:image from the first URL.
"""
from __future__ import annotations

from html import escape

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse

from .config import settings
from .operator_profile import (
    brand_copy,
    brand_name,
    brand_place,
    is_operator_instance,
    operator_dir,
)

CARDS = {
    "railtel": {
        "title": "Railtel internet",
        "tagline": "RailTel’s Home Internet",
        "og_title": "Railtel internet · VK Digital",
        "og_desc": "Authorised Railtel partner in Tiptur",
        "image": "/static/brand/railtel.png",
        "filename": "railtel.png",
    },
    "hathway": {
        "title": "Hathway cable TV",
        "tagline": "Hathway digital cable",
        "og_title": "Hathway cable TV · VK Digital",
        "og_desc": "Authorised Hathway partner in Tiptur",
        "image": "/static/brand/hathway.png",
        "filename": "hathway.png",
    },
    "gtpl": {
        "title": "GTPL",
        "tagline": "Digital Cable TV | Broadband",
        "og_title": "GTPL · VK Digital",
        "og_desc": "Authorised GTPL partner in Tiptur",
        "image": "/static/brand/gtpl.png",
        "filename": "gtpl.png",
    },
}

router = APIRouter()

# VK Digital Tiptur Google Business listing (share link from Google).
DEFAULT_GOOGLE_REVIEW_URL = "https://share.google/hPxbK6gulIvNYKlSQ"


def google_review_url(conn=None) -> str:
    """Public Google review / listing URL. Settings override, else the Tiptur listing."""
    stored = ""
    if conn is not None:
        from .db import get_setting

        stored = (get_setting(conn, "google_review_url", "") or "").strip()
    if stored:
        return stored
    if is_operator_instance():
        return ""
    return DEFAULT_GOOGLE_REVIEW_URL


def is_google_review_url(url: str) -> bool:
    text = (url or "").strip().lower()
    if not text.startswith("https://"):
        return False
    return any(
        token in text
        for token in (
            "google.",
            "goo.gl/",
            "g.page/",
            "share.google/",
            "maps.app.goo.gl/",
        )
    )


def public_base() -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    if is_operator_instance():
        from .operator_instances import operator_urls

        return operator_urls(settings.port)["public"]
    return "https://vkdigital.tipturbroadband.in"


def preview_url(provider: str | None, providers_csv: str | None = None) -> str:
    """Absolute /n/railtel, /n/hathway, or /n/gtpl URL, or '' when there is no logo."""
    key = (provider or "").strip().lower()
    if key not in CARDS:
        parts = [
            p.strip().lower()
            for p in (providers_csv or "").split(",")
            if p.strip()
        ]
        branded = [p for p in parts if p in CARDS]
        if len(branded) == 1:
            key = branded[0]
        else:
            return ""
    return f"{public_base()}/n/{key}"


def with_preview(text: str, provider: str | None, providers_csv: str | None = None) -> str:
    url = preview_url(provider, providers_csv)
    body = (text or "").strip()
    if not url or not body or url in body:
        return body
    return f"{url}\n\n{body}"


def _operator_image(name: str):
    folder = operator_dir()
    if folder is None:
        return HTMLResponse("Not found", status_code=404)
    path = folder / name
    if not path.is_file():
        return HTMLResponse("Not found", status_code=404)
    return FileResponse(path, media_type="image/png")


@router.get("/brand/logo")
def operator_logo():
    return _operator_image("logo.png")


@router.get("/brand/icon")
def operator_icon():
    return _operator_image("icon.png")


@router.get("/n/{slug}", response_class=HTMLResponse)
def brand_card(slug: str):
    card = CARDS.get((slug or "").strip().lower())
    if card is None:
        return HTMLResponse("<p>Unknown service.</p>", status_code=404)
    base = public_base()
    page = f"{base}/n/{slug}"
    image = f"{base}{card['image']}"
    title = escape(card["title"])
    tagline = escape(card["tagline"])
    og_title = escape(brand_copy(card["og_title"]))
    og_desc = escape(brand_copy(card["og_desc"]))
    place = brand_place()
    footer = escape(brand_name())
    if place:
        footer = f"{footer} · authorised partner in {escape(place)}"
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{og_title}</title>
<meta property="og:type" content="website">
<meta property="og:url" content="{escape(page)}">
<meta property="og:title" content="{og_title}">
<meta property="og:description" content="{og_desc}">
<meta property="og:image" content="{escape(image)}">
<meta property="og:image:alt" content="{title}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{og_title}">
<meta name="twitter:image" content="{escape(image)}">
<style>
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    font-family: system-ui, sans-serif; background: #f6f7fb; color: #111; }}
  .card {{ width: min(420px, 92vw); background: #fff; border-radius: 16px; padding: 28px 24px 22px;
    text-align: center; box-shadow: 0 8px 28px rgba(15,23,42,.08); }}
  img {{ max-width: min(100%, 280px); height: auto; max-height: 180px; object-fit: contain; }}
  h1 {{ margin: 18px 0 6px; font-size: 1.25rem; }}
  p {{ margin: 0; color: #475569; font-size: .95rem; }}
  .vk {{ margin-top: 18px; font-size: .8rem; color: #64748b; }}
</style>
</head>
<body>
  <div class="card">
    <img src="{escape(card['image'])}" alt="{title}">
    <h1>{title}</h1>
    <p>{tagline}</p>
    <p class="vk">{footer}</p>
  </div>
</body>
</html>"""
    )
