"""Telegram mesajlarının HTML olarak üretilmesi. Saf fonksiyonlar.

Dinamik her metin `html.escape` ile kaçırılır; linkler yalnızca veritabanı kayıtlarından gelir.
Başlıca mesaj türleri: bölüm gönderisi (kısa haber + açılır detay), Manşet duyurusu (önemli habere
yönlendiren kısa not), Günün ve Haftanın Özeti (gönderilere linkli tek satırlık liste) ve uzun okuma
(Telegram içinde açılan açıklama yazısı; zengin mesaj ve klasik HTML olarak iki biçimde üretilir).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date

from ..normalize import url_host

MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1000  # görsel başlığı en fazla 1024 karakter olabilir (biçim etiketleri sayılmaz)
SAFE_LIMIT = 3900  # ham HTML uzunluğu ayrıştırılmış metinden kısa olamaz; bu sınır 4096'nın altında kalır

MONTHS = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]
WEEKDAYS = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]

OTHER_HEADING = "Diğer"

# Olay tipinin gönderi altındaki kısa etiketi; "other" için etiket yazılmaz.
EVENT_LABELS = {
    "major_release": "Büyük sürüm",
    "minor_release": "Sürüm",
    "breaking_change": "Kırıcı değişiklik",
    "security_incident": "Güvenlik",
    "research_paper": "Makale",
    "tool_or_repo": "Araç",
    "tutorial_or_analysis": "Rehber / analiz",
    "business_news": "Sektör",
    "opinion_or_discussion": "Görüş",
}
EVENT_ICONS = {
    "major_release": "🚀",
    "minor_release": "📦",
    "breaking_change": "⚠️",
    "security_incident": "🛡",
    "research_paper": "📄",
    "tool_or_repo": "🧰",
    "tutorial_or_analysis": "📚",
    "business_news": "💼",
    "opinion_or_discussion": "💬",
}


@dataclass
class StoryView:
    """Bir hikâyenin mesajda görünen hali. Bölüm adları yapılandırmadan gelir (`publish.story_view`)."""

    title: str
    url: str
    section: str  # bölüm kimliği
    score: int
    section_label: str = "Haber"  # kısa bölüm adı
    summary: str = ""
    details: list[str] = field(default_factory=list)  # açılır kutudaki maddeler
    why: str = ""
    tags: list[str] = field(default_factory=list)  # hashtag olarak yazılır
    event_type: str = "other"
    degraded: bool = False  # Türkçe özet üretilemedi; başlık kaynak dilinde
    discussion_url: str | None = None
    discussion_points: int = 0
    longread_url: str | None = None  # uzun okumanın adresi (bota özelden açan link ya da Telegraph sayfası)
    longread_callback: str | None = None  # uzun okumayı grupta, yalnızca basana açan düğmenin verisi
    important: bool = False  # Manşet'siz düzende önemli haberin gönderisi duyurunun kendisidir
    longread: dict | None = None  # gönderinin içinde açılır kutu olarak duran uzun okuma (lead, sections)
    follow_tag: str = ""  # "#etiket takip et" düğmesinin etiketi
    follow_url: str | None = None  # düğmenin açtığı asistan linki


@dataclass
class DigestEntry:
    """Günün Özeti'nde tek satır."""

    title: str
    url: str  # bölümdeki gönderinin linki; gönderi linki yoksa kaynak
    section: str
    section_heading: str = OTHER_HEADING
    longread_url: str | None = None
    likes: int = 0  # gönderinin aldığı beğeni


@dataclass
class SharedEntry:
    """Günün Özeti'nde bir üye paylaşımı: botun verdiği başlık, üyenin mesajının linki."""

    title: str
    url: str
    shared_by: str = ""


@dataclass
class DigestView:
    day: date
    scanned: int  # son 24 saatte taranan haber
    posted: int  # son 24 saatte bölümlerde paylaşılan hikâye
    entries: list[DigestEntry]
    section_order: list[str] = field(default_factory=list)  # yapılandırmadaki bölüm sırası
    shared: list[SharedEntry] = field(default_factory=list)  # üyelerin paylaştığı linkler
    shared_heading: str = "🔗 Üyelerden"
    scoped: bool = False  # özet tek bir haber konusunun haberlerini kapsar


def turkish_date(day: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1]} {day.year} {WEEKDAYS[day.weekday()]}"


def utf16_len(text: str) -> int:
    """Telegram uzunluğu UTF-16 kod birimiyle sayar."""
    return len(text.encode("utf-16-le")) // 2


def _text(value: str) -> str:
    """Metin içeriği için kaçış: Telegram HTML'inde yalnızca < > & kaçırılmalıdır."""
    return html.escape(value, quote=False)


def _link(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{_text(label)}</a>'


def _kicker(story: StoryView) -> list[str]:
    """Başlığın üstündeki küçük satır: haberin türü (sürüm, güvenlik, makale...)."""
    label = EVENT_LABELS.get(story.event_type)
    kicker = f"{EVENT_ICONS[story.event_type]} <i>{label}</i>" if label else ""
    if story.important:
        return ["🔴 <b>ÖNEMLİ</b>" + (f" · {kicker}" if kicker else "")]
    return [kicker] if kicker else []


def _footer(story: StoryView, *, links: bool = True) -> str:
    """Gönderinin son satırı: kaynak · tartışma · uzun okuma · etiketler.
    Linkler düğme olarak veriliyorsa (`links=False`) satırda yalnızca kaynak ve etiketler kalır."""
    parts = [_link(story.url, url_host(story.url) or "kaynak")]
    if links and story.discussion_url and story.discussion_url != story.url:
        label = f"HN tartışması ({story.discussion_points})" if story.discussion_points else "HN tartışması"
        parts.append(_link(story.discussion_url, label))
    if links and story.longread_url:
        parts.append(_link(story.longread_url, "⚡ Uzun okuma"))
    if story.tags:
        parts.append(" ".join(f"#{tag}" for tag in story.tags))
    return " · ".join(parts)


def _detail_box(details: list[str], why: str) -> str:
    lines = ["<b>Detay</b>", *(f"• {_text(detail)}" for detail in details)]
    if why:
        lines.append(f"<b>Neden önemli:</b> {_text(why)}")
    return f"<blockquote expandable>{chr(10).join(lines)}</blockquote>"


def _longread_box(content: dict, sections: list[dict]) -> str:
    """Gönderinin içinde, detayın altında duran ikinci açılır kutu: uzun okuma."""
    lines = ["⚡ <b>Uzun okuma</b>"]
    if content.get("lead"):
        lines += ["", f"<b>{_text(content['lead'])}</b>"]
    for section in sections:
        lines += ["", f"<b>{_text(section['heading'])}</b>"]
        if section.get("list"):
            lines += [f"• {_text(line)}" for line in section["lines"]]
        else:
            lines += [_text(line) for line in section["lines"]]
    lines += ["", f"<i>{_text(LONGREAD_NOTE)}</i>"]
    return f"<blockquote expandable>{chr(10).join(lines)}</blockquote>"


def post_buttons(story: StoryView) -> list[list[dict]]:
    """Gönderinin altındaki düğmeler: kaynağı aç, (gönderide değilse) uzun okuma, tartışma; ikinci
    satırda etiketi takip et (asistanı açar ve takibi ekler)."""
    row = [{"text": "📖 Kaynağı aç", "url": story.url}]
    if story.longread_callback:
        row.append({"text": "⚡ Uzun okuma", "data": story.longread_callback})
    elif story.longread_url:
        row.append({"text": "⚡ Uzun okuma", "url": story.longread_url})
    if story.discussion_url and story.discussion_url != story.url:
        label = f"💬 Tartışma ({story.discussion_points})" if story.discussion_points else "💬 Tartışma"
        row.append({"text": label, "url": story.discussion_url})
    rows = [row]
    if story.follow_url and story.follow_tag:
        rows.append([{"text": f"🔔 #{story.follow_tag} takip et", "url": story.follow_url}])
    return rows


def render_post(story: StoryView, *, links: bool = True) -> str:
    """Bölüm gönderisi: tür satırı, başlık, kısa özet, dokununca açılan detay kutusu, kaynak satırı."""
    head = [*_kicker(story), f"<b>{_text(story.title)}</b>"]
    if story.degraded:
        head.append("<i>Özet üretilemedi; ayrıntılar kaynakta.</i>")
        return "\n".join([*head, "", _footer(story, links=links)])
    head += ["", _text(story.summary)]

    # Uzunluk güvenliği: sınır aşılırsa sırayla uzun okumanın son bölümleri, sonra uzun okuma
    # kutusunun tamamı, en son detay maddeleri sondan başlayarak atılır.
    details = list(story.details)
    longread = story.longread
    sections = list(longread.get("sections", [])) if longread else []
    while True:
        if details:
            body = ["", _detail_box(details, story.why)]
        elif story.why:
            body = ["", f"<b>Neden önemli:</b> {_text(story.why)}"]
        else:
            body = []
        if longread and sections:
            body.append(_longread_box(longread, sections))
        gap = [] if body and body[-1].startswith("<blockquote") else [""]  # kutudan sonra boş satır gerekmez
        message = "\n".join([*head, *body, *gap, _footer(story, links=links)])
        if utf16_len(message) <= SAFE_LIMIT:
            return message
        if sections:
            sections.pop()
        elif details:
            details.pop()
        else:
            return message


def first_sentence(text: str) -> str:
    match = re.match(r"(.+?[.!?])(\s|$)", text.strip(), flags=re.DOTALL)
    return match.group(1) if match else text.strip()


def render_headline(story: StoryView, post_url: str | None) -> str:
    """Manşet duyurusu: önemli haberi iki satırda duyurur ve bölümdeki gönderiye yönlendirir."""
    lines = [f"🔴 <b>ÖNEMLİ · {_text(story.section_label)}</b>", "", f"<b>{_text(story.title)}</b>"]
    if story.summary and not story.degraded:
        lines.append(_text(first_sentence(story.summary)))
    links = [_link(post_url, "Habere git")] if post_url else []
    links.append(_link(story.url, url_host(story.url) or "kaynak"))
    lines += ["", " · ".join(links)]
    return "\n".join(lines)


def _digest_line(entry: DigestEntry) -> str:
    line = "• " + _link(entry.url, entry.title)
    if entry.longread_url:
        line += " · " + _link(entry.longread_url, "⚡")
    if entry.likes >= 2:
        line += f" · 👍 {entry.likes}"
    return line


def digest_blocks(view: DigestView) -> list[str]:
    """Bölünmeyecek bloklar: giriş satırı ve her bölüm (başlığı ile satırları birlikte)."""
    where = "bu konuda " if view.scoped else ""
    intro = f"Son 24 saatte {view.scanned} haber tarandı, {where}{view.posted} tanesi paylaşıldı."
    blocks = [f"<i>{intro} Öne çıkanlar:</i>" if view.entries else f"<i>{intro}</i>"]
    by_section: dict[str, list[DigestEntry]] = {}
    for entry in view.entries:
        by_section.setdefault(entry.section, []).append(entry)
    # Yapılandırmadaki sıra; tanımı kaldırılmış bir bölümün hikâyeleri sona kalır.
    order = [key for key in view.section_order if key in by_section]
    order += [key for key in by_section if key not in order]

    for section in order:
        entries = by_section[section]
        blocks.append("\n".join([f"<b>{_text(entries[0].section_heading)}</b>", *map(_digest_line, entries)]))
    if view.shared:
        lines = [
            "• " + _link(entry.url, entry.title) + (f" — {_text(entry.shared_by)}" if entry.shared_by else "")
            for entry in view.shared
        ]
        blocks.append("\n".join([f"<b>{_text(view.shared_heading)}</b>", *lines]))
    return blocks


def render_share_reply(title: str, summary: str, comment: str, caveat: str, host: str) -> str:
    """Üyenin paylaştığı linkin altına yazılan yanıt: başlık, özet, değerlendirme, varsa çekince."""
    lines = [f"<b>{_text(title)}</b>", _text(summary)]
    if comment:
        lines += ["", f"<b>Yorum:</b> {_text(comment)}"]
    if caveat:
        lines.append(f"<i>Dikkat: {_text(caveat)}</i>")
    lines += ["", f"<i>Yapay zeka özeti · {_text(host)}</i>"]
    return "\n".join(lines)


def render_share_notice(text: str, *, link_url: str | None = None, link_label: str = "") -> str:
    """Paylaşıma kısa bilgi yanıtı (okunamadı, sınır doldu, haber zaten paylaşıldı)."""
    if link_url:
        return f"{_text(text)} {_link(link_url, link_label or 'gönderi')}"
    return f"<i>{_text(text)}</i>"


def pack_blocks(blocks: list[str], limit: int) -> list[list[str]]:
    """Blokları sırayı bozmadan, hiçbirini bölmeden parçalara doldurur."""
    parts: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for block in blocks:
        block_len = utf16_len(block) + 2  # "\n\n" ayırıcısı
        if current and current_len + block_len > limit:
            parts.append(current)
            current, current_len = [], 0
        current.append(block)
        current_len += block_len
    if current:
        parts.append(current)
    return parts


def digest_title(view: DigestView) -> str:
    return f"Günün Özeti · {turkish_date(view.day)}"


def render_digest(view: DigestView, *, with_header: bool = True) -> list[str]:
    """Günün Özeti'ni bir ya da (çok nadiren) birkaç mesaj olarak döner; her biri Telegram sınırının
    altındadır. Başlık ve giriş satırı kapak görselinin altında veriliyorsa `with_header=False`."""
    title = digest_title(view)
    blocks = digest_blocks(view)
    if not with_header:
        return ["\n\n".join(part) for part in pack_blocks(blocks[1:], SAFE_LIMIT)]
    header_budget = utf16_len(f"<b>{title} (99/99)</b>") + 2
    parts = pack_blocks(blocks, SAFE_LIMIT - header_budget)
    total = len(parts)
    messages = []
    for index, part in enumerate(parts, start=1):
        suffix = f" ({index}/{total})" if total > 1 else ""
        messages.append("\n\n".join([f"<b>{_text(title)}{suffix}</b>", *part]))
    return messages


def strip_tags(text_html: str) -> str:
    """HTML ayrıştırma hatasında düz metin olarak yeniden göndermek için."""
    return html.unescape(re.sub(r"<[^>]*>", "", text_html))


def channel_message_url(chat_id: str, message_id: int, thread_id: int | None = None) -> str | None:
    """Mesajın linki; konulu grupta konu kimliği araya girer. Özel sohbetlerde (-100…) link yalnızca
    üyeler için açılır."""
    tail = f"{thread_id}/{message_id}" if thread_id else str(message_id)
    if chat_id.startswith("@"):
        return f"https://t.me/{chat_id[1:]}/{tail}"
    if chat_id.startswith("-100"):
        return f"https://t.me/c/{chat_id[4:]}/{tail}"
    return None


def caption_fits(text_html: str) -> bool:
    """Metin bir görselin başlığı olarak gönderilebilecek kadar kısa mı."""
    return utf16_len(strip_tags(text_html)) <= CAPTION_LIMIT


# --- uzun okuma ---------------------------------------------------------------

LONGREAD_NOTE = "Yapay zeka ile kaynak metinden özetlenmiştir; ayrıntı ve doğrulama için kaynağı açın."


def render_longread_rich(title: str, content: dict) -> str:
    """Uzun okumanın zengin mesaj (sendRichMessage) HTML'i: başlıklar, paragraflar, listeler."""
    parts = [f"<h2>{_text(title)}</h2>"]
    if content.get("lead"):
        parts.append(f"<p><b>{_text(content['lead'])}</b></p>")
    for section in content.get("sections", []):
        parts.append(f"<h3>{_text(section['heading'])}</h3>")
        if section.get("list"):
            parts.append("<ul>" + "".join(f"<li>{_text(line)}</li>" for line in section["lines"]) + "</ul>")
        else:
            parts += [f"<p>{_text(line)}</p>" for line in section["lines"]]
    source = _link(content["source_url"], content.get("source_name") or "kaynak") if content.get("source_url") else ""
    parts.append("<hr>")
    parts.append(f"<footer>{'Kaynak: ' + source + ' · ' if source else ''}{_text(LONGREAD_NOTE)}</footer>")
    return "".join(parts)


def render_longread_text(title: str, content: dict) -> str:
    """Uzun okumanın klasik HTML mesajı (zengin mesaj gönderilemezse). Sınıra sığmazsa sondaki
    bölümler atılır; kaynak linki her zaman kalır."""
    sections = list(content.get("sections", []))
    source = _link(content["source_url"], content.get("source_name") or "kaynak") if content.get("source_url") else ""
    tail = f"<i>{'Kaynak: ' if source else ''}</i>{source}{' · ' if source else ''}<i>{_text(LONGREAD_NOTE)}</i>"
    while True:
        blocks = [f"⚡ <b>{_text(title)}</b>"]
        if content.get("lead"):
            blocks.append(f"<b>{_text(content['lead'])}</b>")
        for section in sections:
            lines = [f"• {_text(line)}" for line in section["lines"]] if section.get("list") else [_text(line) for line in section["lines"]]
            joiner = "\n" if section.get("list") else "\n\n"
            blocks.append(f"<b>{_text(section['heading'])}</b>\n" + joiner.join(lines))
        message = "\n\n".join([*blocks, tail])
        if utf16_len(message) <= SAFE_LIMIT or not sections:
            return message
        sections.pop()


# --- konu takibi, karşılama, haftalık özet -------------------------------------


def render_follow_notice(term: str, title: str, summary: str) -> str:
    """Üyenin takip ettiği konuda yeni haber: özelden giden kısa bildirim."""
    lines = [f"🔔 <i>Takip ettiğiniz konu:</i> <b>{_text(term)}</b>", "", f"<b>{_text(title)}</b>"]
    if summary:
        lines.append(_text(first_sentence(summary)))
    return "\n".join(lines)


def render_member_welcome(name: str, user_id: int, digest_hour: int, digest_place: str = "Manşet'e") -> str:
    """Gruba yeni katılan üyeye Sohbet konusunda kısa karşılama (yalnızca o üyeye bildirim gider)."""
    mention = f'<a href="tg://user?id={user_id}">{_text(name or "yeni üye")}</a>'
    return (
        f"👋 Hoş geldin {mention}! Haberler çıktığı anda kendi bölümüne düşer, her sabah "
        f"{digest_hour:02d}:00'da {digest_place} Günün Özeti gelir. Arama, konu takibi ve link özeti için "
        "aşağıdaki düğmeyle kişisel asistanını aç; orada yazdıklarını yalnızca sen görürsün."
    )


@dataclass
class WeeklyEntry:
    title: str
    url: str
    likes: int = 0


@dataclass
class WeeklyView:
    span: str  # "7–13 Aralık 2026"
    posts: int
    reactions: int
    shares: int
    entries: list[WeeklyEntry]
    winner: WeeklyEntry | None = None  # geçen haftanın anketini kazanan haber
    winner_votes: int = 0
    poll_topic: str = ""  # anketin bulunduğu konunun adı; boşsa anket yok


def weekly_intro(view: WeeklyView) -> str:
    parts = [f"Bu hafta {view.posts} haber paylaşıldı"]
    if view.reactions:
        parts.append(f"{view.reactions} tepki geldi")
    if view.shares:
        parts.append(f"üyeler {view.shares} link paylaştı")
    return ", ".join(parts) + "."


def render_weekly(view: WeeklyView) -> str:
    """Haftanın Özeti: haftanın öne çıkan haberleri sıralı liste halinde, her biri gönderisine linkli."""
    blocks = [f"<b>Haftanın Özeti · {_text(view.span)}</b>", f"<i>{_text(weekly_intro(view))}</i>"]
    lines = ["<b>Haftanın öne çıkanları</b>"]
    for index, entry in enumerate(view.entries, start=1):
        line = f"{index}. " + _link(entry.url, entry.title)
        if entry.likes >= 2:
            line += f" · 👍 {entry.likes}"
        lines.append(line)
    blocks.append("\n".join(lines))
    if view.winner is not None:
        votes = f" ({view.winner_votes} oy)" if view.winner_votes else ""
        blocks.append(f"🏆 <b>Geçen haftanın haberi</b>{votes}\n" + _link(view.winner.url, view.winner.title))
    if view.poll_topic:
        blocks.append(f"<i>Haftanın haberini siz seçin: anket {_text(view.poll_topic)} konusunda.</i>")
    return "\n\n".join(blocks)
