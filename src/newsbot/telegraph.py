"""Telegraph (telegra.ph) istemcisi: uzun okuma sayfalarının yayınlanması.

Telegraph sayfaları linki bilen herkese açıktır ve **silinemez**. Bu yüzden:
- sayfaya yalnızca haberin kendi özeti ve kaynak linki girer; şirket adı ya da iç bilgi girmez,
- sayfa düğümleri burada, izinli etiketlerden kurulur; modelin çıktısı düz metin olarak yerleştirilir,
- erişim anahtarı URL'ye değil form gövdesine konur ve hiçbir yerde loglanmaz.
"""

from __future__ import annotations

import json
from urllib.parse import quote

import httpx

API_URL = "https://api.telegra.ph"
PAGE_HOST_PREFIX = "https://telegra.ph/"
MAX_CONTENT_BYTES = 60_000  # Telegraph sınırı 64 KB; pay bırakılır
MAX_TITLE_CHARS = 200  # Telegraph sınırı 256
ALLOWED_TAGS = frozenset({"p", "h3", "h4", "ul", "li", "a", "b", "i", "em", "hr", "blockquote"})

Node = dict | str


class TelegraphError(Exception):
    """Telegraph isteği başarısız oldu. Mesaj yalnızca hata kodunu taşır, erişim anahtarını taşımaz."""


def element(tag: str, *children: Node, href: str | None = None) -> dict:
    """İzinli bir etiketle düğüm kurar. Link adresi yalnızca çağıranın verdiği (veritabanından gelen) adrestir."""
    if tag not in ALLOWED_TAGS:
        raise ValueError(f"izinli olmayan etiket: {tag}")
    node: dict = {"tag": tag}
    if href is not None:
        if tag != "a" or not href.startswith(("https://", "http://")):
            raise ValueError("link yalnızca http(s) adresli <a> düğümünde olabilir")
        node["attrs"] = {"href": href}
    if children:
        node["children"] = list(children)
    return node


def content_size(nodes: list[Node]) -> int:
    return len(json.dumps(nodes, ensure_ascii=False).encode("utf-8"))


async def _call(http: httpx.AsyncClient, method: str, fields: dict[str, str]) -> dict:
    try:
        response = await http.post(f"{API_URL}/{method}", data=fields)
    except httpx.HTTPError as exc:
        raise TelegraphError(type(exc).__name__) from exc
    if response.status_code != 200:
        raise TelegraphError(f"HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise TelegraphError("invalid_json") from exc
    if not isinstance(payload, dict) or not payload.get("ok") or not isinstance(payload.get("result"), dict):
        error = payload.get("error") if isinstance(payload, dict) else None
        raise TelegraphError(str(error or "unknown_error")[:80])
    return payload["result"]


async def create_account(http: httpx.AsyncClient, short_name: str, author_name: str) -> str:
    """Yeni bir Telegraph hesabı açar ve erişim anahtarını döner."""
    result = await _call(http, "createAccount", {"short_name": short_name[:32], "author_name": author_name[:128]})
    token = result.get("access_token")
    if not isinstance(token, str) or not token:
        raise TelegraphError("no_access_token")
    return token


async def create_page(
    http: httpx.AsyncClient, token: str, title: str, nodes: list[Node], author_name: str
) -> str:
    """Sayfayı yayınlar ve adresini döner. İçerik sınırı aşıyorsa istek atılmaz."""
    if content_size(nodes) > MAX_CONTENT_BYTES:
        raise TelegraphError("content_too_large")
    result = await _call(
        http,
        "createPage",
        {
            "access_token": token,
            "title": title[:MAX_TITLE_CHARS],
            "author_name": author_name[:128],
            "content": json.dumps(nodes, ensure_ascii=False),
        },
    )
    url = result.get("url")
    if not isinstance(url, str) or not url.startswith(PAGE_HOST_PREFIX):
        raise TelegraphError("unexpected_page_url")
    # Sayfa yolu başlıktan türetilir ve Türkçe harf içerebilir; link her istemcide açılsın diye kodlanır.
    return quote(url, safe=":/%-._~")
