"""Public Railtel / Hathway cards so WhatsApp can show a logo preview.

wa.me messages are text-only; WhatsApp picks up og:image from the first URL.
"""
from __future__ import annotations

from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from .config import settings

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
    return stored or DEFAULT_GOOGLE_REVIEW_URL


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
    return (settings.public_base_url or "https://vkdigital.tipturbroadband.in").rstrip("/")


def preview_url(provider: str | None, providers_csv: str | None = None) -> str:
    """Absolute /n/railtel or /n/hathway URL, or '' when there is no logo."""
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
    og_title = escape(card["og_title"])
    og_desc = escape(card["og_desc"])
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
    <p class="vk">VK Digital · authorised partner in Tiptur</p>
  </div>
</body>
</html>"""
    )
