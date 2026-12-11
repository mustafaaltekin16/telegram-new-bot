"""URL kanonikleştirme, başlık normalleştirme ve metin temizliği. Saf fonksiyonlar."""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from difflib import SequenceMatcher
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAMS = {
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "igshid", "cmpid",
}
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)*")
_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Hikâye eşlemesinde "ayırt edici" sayılmayan yaygın kelimeler.
_COMMON_WORDS = frozenset(
    """
    a an and are as at be by for from has have how in into is it its new now of on or our that the this to
    was we what when why with you your about after all also can more not than their they will
    ai llm llms model models agent agents open source release released releases releasing launch launches
    launched announcing announces announced introducing introduces update updates updated version available
    api using use build building built show hn ask paper code tool tools data via first best better large
    language learning machine deep neural research system systems based towards toward
    security vulnerability vulnerabilities critical flaw flaws bug bugs fix fixes fixed patch patches
    support supports adds added feature features preview beta stable general generally availability
    cloud service services developer developers software app apps application applications guide
    blog post announcement performance faster framework library server client platform engine
    """.split()
)


def canonical_url(url: str) -> str:
    """Aynı sayfaya giden farklı yazımları tek biçime indirir."""
    parts = urlsplit(url.strip())
    scheme = "https" if parts.scheme in ("http", "https", "") else parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=False)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, host, path, urlencode(sorted(query)), ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(canonical_url(url).encode("utf-8")).hexdigest()[:32]


def url_host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def host_allowed(url: str, allowed_hosts: list[str]) -> bool:
    """Boş liste kısıt yok demektir; alt alan adları kabul edilir."""
    if not allowed_hosts:
        return True
    host = url_host(url)
    return any(host == allowed or host.endswith("." + allowed) for allowed in allowed_hosts)


def is_http_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def title_tokens(title: str) -> list[str]:
    """Başlığın küçük harfli ASCII belirteçleri. Türkçe harfler karşılığına indirilir, diğer aksanlar
    atılır; yoksa "açıkladı" "a klad" gibi parçalara bölünür ve benzerlik hesabı bozulur."""
    text = fold_tr(unicodedata.normalize("NFKC", title))
    text = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return _TOKEN_RE.findall(text)


def normalize_title(title: str) -> str:
    return " ".join(title_tokens(title))


def _numeric_tokens(tokens: set[str]) -> set[str]:
    return {token for token in tokens if any(char.isdigit() for char in token)}


def title_similarity(norm_a: str, norm_b: str) -> float:
    """0–1 arası benzerlik. Sürüm numarası gibi sayısal belirteçler farklıysa 0 döner:
    "v2.1.338" ile "v2.1.339" neredeyse aynı yazılır ama ayrı haberlerdir."""
    tokens_a, tokens_b = set(norm_a.split()), set(norm_b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    if _numeric_tokens(tokens_a) != _numeric_tokens(tokens_b):
        return 0.0
    jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    sequence = SequenceMatcher(None, norm_a, norm_b).ratio()
    return max(jaccard, sequence)


def distinctive_tokens(norm_title: str) -> set[str]:
    return {
        token
        for token in norm_title.split()
        if token not in _COMMON_WORDS and (len(token) >= 3 or any(char.isdigit() for char in token))
    }


def shares_distinctive_token(norm_a: str, norm_b: str) -> bool:
    return bool(distinctive_tokens(norm_a) & distinctive_tokens(norm_b))


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style"}
    _BLOCK = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "pre", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        return "".join(self._chunks)


def strip_html(value: str | None) -> str:
    """HTML etiketlerini ve kontrol karakterlerini atar, boşlukları tek boşluğa indirir."""
    if not value:
        return ""
    extractor = _TextExtractor()
    try:
        extractor.feed(value)
        extractor.close()
        text = extractor.text()
    except Exception:  # bozuk HTML: etiketleri kaba biçimde at
        text = re.sub(r"<[^>]*>", " ", value)
    text = html.unescape(text)
    text = _CONTROL_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def truncate(text: str, limit: int) -> str:
    """Metni kelime sınırında keser."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-") + "…"


_FOLD = str.maketrans("çğıöşüâîû", "cgiosuaiu")


def fold_tr(text: str) -> str:
    """Arama ve eşleştirme için sadeleştirme: küçük harf, Türkçe harfler ASCII karşılığına."""
    return text.replace("İ", "i").replace("I", "ı").lower().translate(_FOLD)


SHORT_TERM = 3  # bu uzunluğa kadar olan kelimeler tam eşleşmelidir ("go", "ai", "k8s")


def term_matches(term_fold: str, haystack: str) -> bool:
    """Sadeleştirilmiş kelime, sadeleştirilmiş metinde kelime başından itibaren geçiyor mu
    ("kubernetes" -> "kubernetes'in"). Çok kısa kelimeler tam eşleşmelidir ("go", "google" içinde aranmaz)."""
    pattern = r"(?<![a-z0-9])" + re.escape(term_fold)
    if len(term_fold) <= SHORT_TERM:
        pattern += r"(?![a-z0-9])"
    return re.search(pattern, haystack) is not None
