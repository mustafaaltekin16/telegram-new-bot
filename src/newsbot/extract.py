"""Makale gövdesinin çekilmesi. URL'ler feed'lerden geldiği için güvenilmez kabul edilir:
özel ağ adreslerine istek atılmaz ve yönlendirmeler tek tek denetlenir."""

from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

import httpx
import trafilatura

MAX_HTML_BYTES = 2_000_000
MAX_REDIRECTS = 4
MAX_TEXT_CHARS = 6000


async def fetch_article_text(http: httpx.AsyncClient, url: str) -> str | None:
    """Makalenin ana metnini döner; çekilemez ya da ayıklanamazsa None."""
    html = await _fetch_html(http, url)
    if not html:
        return None
    text = await asyncio.to_thread(
        trafilatura.extract, html, include_comments=False, include_tables=False, favor_precision=True
    )
    if not text:
        return None
    return " ".join(text.split())[:MAX_TEXT_CHARS]


_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
IMAGE_KEYS = ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src")
HEAD_BYTES = 300_000  # kapak görseli sayfanın başındadır
MAX_IMAGE_URL_CHARS = 600


def cover_image(page_html: str, page_url: str) -> str | None:
    """Sayfanın paylaşım görseli (og:image / twitter:image); yoksa None."""
    found: dict[str, str] = {}
    for tag in _META_RE.findall(page_html):
        attrs = {name.lower(): (double or single) for name, double, single in _ATTR_RE.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in IMAGE_KEYS and attrs.get("content"):
            found.setdefault(key, html_lib.unescape(attrs["content"]).strip())
    for key in IMAGE_KEYS:
        image = urljoin(page_url, found[key]) if key in found else ""
        if urlsplit(image).scheme in ("http", "https") and len(image) <= MAX_IMAGE_URL_CHARS:
            return image
    return None


async def fetch_cover_image(http: httpx.AsyncClient, url: str) -> str | None:
    """Haber sayfasının kapak görselinin adresi. Görseli biz indirmeyiz; Telegram gösterir."""
    page = await _fetch_html(http, url, max_bytes=HEAD_BYTES)
    return cover_image(page, url) if page else None


async def _fetch_html(http: httpx.AsyncClient, url: str, max_bytes: int | None = None) -> str | None:
    current = url
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            if not await _is_public_http_url(current):
                return None
            async with http.stream("GET", current, follow_redirects=False) as response:
                if response.is_redirect and response.headers.get("location"):
                    current = urljoin(current, response.headers["location"])
                    continue
                content_type = response.headers.get("content-type", "")
                if response.status_code != 200 or "html" not in content_type:
                    return None
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > (max_bytes or MAX_HTML_BYTES):
                        break
                    chunks.append(chunk)
                return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
    except httpx.HTTPError:
        return None  # çağıran taraf başlık + snippet'e düşer ve bunu sayar
    return None


async def is_public_http_url(url: str) -> bool:
    """Adres http(s) ve genel ağda mı? Dışarıdan gelen adresler çekilmeden önce denetlenir."""
    return await _is_public_http_url(url)


async def _is_public_http_url(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parts.hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            return False
    return bool(infos)
