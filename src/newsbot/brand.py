"""Gazetenin görsel kimliği: logo (grup ve bot fotoğrafı) ve özet kapakları.

Görseller Pillow ile, paketle birlikte gelen açık lisanslı yazı tipleriyle (DM Serif Display,
Barlow; SIL OFL) çizilir: dışarıdan görsel indirilmez, ücretli servis kullanılmaz. Pillow kurulu
değilse ya da çizim başarısız olursa çağıran taraf görselsiz devam eder (`available()`).
"""

from __future__ import annotations

from pathlib import Path

FONTS_DIR = Path(__file__).parent / "assets" / "fonts"
SERIF = "DMSerifDisplay-Regular.ttf"
SANS = "Barlow-Medium.ttf"
SANS_BOLD = "Barlow-SemiBold.ttf"
CONDENSED = "BarlowCondensed-SemiBold.ttf"

NAME = "Teknoloji Gazetesi"
INK = (11, 18, 32)  # koyu lacivert zemin
INK_SOFT = (24, 38, 64)
PAPER = (245, 240, 230)  # gazete kâğıdı kreması
MUTED = (150, 163, 184)
ACCENT = (255, 107, 53)  # turuncu vurgu
ACCENT_WEEKLY = (45, 212, 191)  # haftalık özetin vurgusu

COVER_SIZE = (1280, 720)
LOGO_SIZE = 640
JPEG_QUALITY = 92


def available() -> bool:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return (FONTS_DIR / SERIF).exists()


def tr_upper(text: str) -> str:
    """Türkçe büyük harf: i -> İ, ı -> I."""
    return text.replace("i", "İ").replace("ı", "I").upper()


def _font(name: str, size: int):
    from PIL import ImageFont

    return ImageFont.truetype(str(FONTS_DIR / name), size)


def _gradient(size: tuple[int, int], top: tuple[int, int, int], bottom: tuple[int, int, int]):
    """Köşeden köşeye yumuşak geçiş; küçük bir görsel büyütülerek üretilir (hızlı ve bantsız)."""
    from PIL import Image

    small = Image.new("RGB", (2, 2))
    middle = tuple((a + b) // 2 for a, b in zip(top, bottom, strict=True))
    small.putdata([top, middle, middle, bottom])
    return small.resize(size, Image.Resampling.BICUBIC)


def _spaced(draw, xy: tuple[float, float], text: str, font, fill, spacing: float) -> float:
    """Harf aralığı açılmış tek satır yazar; bittiği x konumunu döner."""
    x, y = xy
    for char in text:
        draw.text((x, y), char, font=font, fill=fill)
        x += draw.textlength(char, font=font) + spacing
    return x - spacing


def _spaced_width(draw, text: str, font, spacing: float) -> float:
    return sum(draw.textlength(char, font=font) + spacing for char in text) - spacing


def wrap(draw, text: str, font, max_width: float, max_lines: int) -> list[str]:
    """Metni piksel genişliğine göre satırlara böler; sığmayan kısım "…" ile kesilir."""
    words, lines, current = text.split(), [], ""
    for index, word in enumerate(words):
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width or not current:
            current = candidate
            continue
        lines.append(current)
        current = word
        if len(lines) == max_lines:
            current = ""
            lines[-1] = _ellipsize(draw, lines[-1] + " " + " ".join(words[index:]), font, max_width)
            break
    if current:
        lines.append(current)
    if lines and draw.textlength(lines[-1], font=font) > max_width:
        lines[-1] = _ellipsize(draw, lines[-1], font, max_width)
    return lines[:max_lines]


def _ellipsize(draw, text: str, font, max_width: float) -> str:
    while text and draw.textlength(text + "…", font=font) > max_width:
        text = text[:-1].rstrip()
    return text + "…"


def logo(variant: str = "dark", size: int = LOGO_SIZE):
    """Kare logo: serif "T" ve turuncu nokta. Telegram fotoğrafı daire içinde gösterdiği için
    işaret ortadadır. `dark` grubun, `light` botun fotoğrafıdır."""
    from PIL import Image, ImageDraw

    scale = 4  # kenarlar pürüzsüz olsun diye büyük çizilip küçültülür
    side = size * scale
    dark = variant == "dark"
    image = _gradient((side, side), INK_SOFT if dark else (255, 252, 245), INK if dark else (232, 224, 208))
    draw = ImageDraw.Draw(image)
    ink = PAPER if dark else INK

    ring = int(side * 0.035)
    margin = int(side * 0.085)
    draw.ellipse((margin, margin, side - margin, side - margin), outline=(*ink, ), width=max(2, ring // 4))

    font = _font(SERIF, int(side * 0.56))
    left, top, right, bottom = draw.textbbox((0, 0), "T", font=font)
    dot = int(side * 0.058)
    gap = int(side * 0.02)
    total = (right - left) + gap + dot * 2
    x = (side - total) / 2 - left
    y = (side - (bottom - top)) / 2 - top - side * 0.01
    draw.text((x, y), "T", font=font, fill=ink)
    dot_x = x + right + gap
    dot_y = y + bottom - dot * 2
    draw.ellipse((dot_x, dot_y, dot_x + dot * 2, dot_y + dot * 2), fill=ACCENT)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def save_logo(path: Path, variant: str = "dark") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    logo(variant).save(path, "JPEG", quality=JPEG_QUALITY)
    return path


def cover(
    path: Path, *, label: str, date_text: str, headlines: list[str], stats: str = "", weekly: bool = False
) -> Path:
    """Özet kapağı: gazete başlığı, tarih, günün ilk haberi büyük puntoyla, sonraki iki haber ve
    alt satırda sayılar. Dosyayı JPEG olarak yazar ve yolunu döner."""
    from PIL import Image, ImageDraw

    width, height = COVER_SIZE
    accent = ACCENT_WEEKLY if weekly else ACCENT
    image = _gradient(COVER_SIZE, INK_SOFT, INK)
    pad = 72

    # Sağ altta soluk büyük işaret: kapağa derinlik verir, metinle yarışmaz.
    layer = Image.new("RGBA", COVER_SIZE, (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((width - 390, height - 560), "T", font=_font(SERIF, 640), fill=(255, 255, 255, 9))
    image = Image.alpha_composite(image.convert("RGBA"), layer)
    draw = ImageDraw.Draw(image, "RGBA")
    draw.rectangle((0, 0, width, 8), fill=accent)

    # Üst bant: gazete adı solda, tarih sağda.
    masthead = _font(SERIF, 44)
    draw.text((pad, 52), NAME, font=masthead, fill=PAPER)
    name_end = pad + draw.textlength(NAME, font=masthead)
    draw.ellipse((name_end + 8, 52 + 36, name_end + 20, 52 + 48), fill=accent)
    small = _font(CONDENSED, 28)
    date_label = tr_upper(date_text)
    date_width = _spaced_width(draw, date_label, small, 2.5)
    _spaced(draw, (width - pad - date_width, 64), date_label, small, MUTED, 2.5)
    draw.line((pad, 124, width - pad, 124), fill=(245, 240, 230, 60), width=2)

    # Etiket: "GÜNÜN ÖZETİ"
    tag = _font(CONDENSED, 34)
    draw.rectangle((pad, 170, pad + 6, 204), fill=accent)
    _spaced(draw, (pad + 22, 166), tr_upper(label), tag, accent, 5)

    # Günün ilk haberi büyük puntoyla; uzun başlıkta punto küçülür.
    text_width = width - pad * 2
    lead_text = headlines[0] if headlines else NAME
    y = 236
    for size, max_lines in ((68, 3), (58, 3), (50, 4)):
        lead = _font(SERIF, size)
        lines = wrap(draw, lead_text, lead, text_width, max_lines)
        if not lines[-1].endswith("…") or size == 50:
            break
    for line in lines:
        draw.text((pad, y), line, font=lead, fill=PAPER)
        y += int(size * 1.16)

    # Sonraki haberler: alt çizginin hemen üstünde numaralı kısa satırlar.
    body = _font(SANS, 30)
    number = _font(CONDENSED, 30)
    rest = headlines[1:3]
    row_y = max(y + 30, height - 92 - 34 - 50 * len(rest))
    for index, title in enumerate(rest, start=2):
        if row_y + 44 > height - 92:
            break
        draw.text((pad, row_y), f"{index:02d}", font=number, fill=accent)
        draw.text((pad + 58, row_y - 2), wrap(draw, title, body, text_width - 58, 1)[0], font=body, fill=(226, 232, 240))
        row_y += 50

    # Alt satır: sayılar.
    draw.line((pad, height - 92, width - pad, height - 92), fill=(245, 240, 230, 40), width=2)
    if stats:
        draw.text((pad, height - 70), stats, font=_font(SANS, 26), fill=MUTED)

    path.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(path, "JPEG", quality=JPEG_QUALITY)
    return path
