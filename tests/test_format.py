from datetime import date

from newsbot.telegram.format import (
    MESSAGE_LIMIT,
    DigestEntry,
    DigestView,
    StoryView,
    channel_message_url,
    first_sentence,
    render_digest,
    render_headline,
    render_post,
    strip_tags,
    turkish_date,
    utf16_len,
)


def story(index=1, **overrides):
    values = {
        "title": f"Haber başlığı {index}",
        "url": f"https://example.com/post/{index}",
        "section": "ai_models",
        "score": 8,
        "section_label": "Modeller ve Araştırma",
        "summary": "Birinci cümle. İkinci cümle.",
        "details": ["Birinci ayrıntı", "İkinci ayrıntı"],
        "why": "Ekip için önemli.",
    }
    return StoryView(**{**values, **overrides})


def entry(index=1, **overrides):
    values = {
        "title": f"Haber başlığı {index}",
        "url": f"https://t.me/c/123/9/{index}",
        "section": "ai_models",
        "section_heading": "🧠 Modeller",
    }
    return DigestEntry(**{**values, **overrides})


def test_turkish_date():
    assert turkish_date(date(2026, 12, 8)) == "8 Aralık 2026 Salı"


# --- bölüm gönderisi ---------------------------------------------------------


def test_post_is_title_summary_collapsed_details_and_footer():
    text = render_post(story(event_type="major_release", tags=["python", "cve"]))
    lines = text.split("\n")
    # Tür satırı, başlık, boş satır, özet: başlık ile özet göz için ayrılır.
    assert lines[:4] == ["🚀 <i>Büyük sürüm</i>", "<b>Haber başlığı 1</b>", "", "Birinci cümle. İkinci cümle."]
    # Detaylar kapalı gelen bir kutudadır; okur dokununca açılır.
    box = (
        "<blockquote expandable><b>Detay</b>\n• Birinci ayrıntı\n• İkinci ayrıntı\n"
        "<b>Neden önemli:</b> Ekip için önemli.</blockquote>"
    )
    assert box in text
    assert lines[-1] == '<a href="https://example.com/post/1">example.com</a> · #python #cve'


def test_post_escapes_dynamic_text_and_links():
    text = render_post(
        story(title="A <b>bold</b> & risky", summary="x < y & z", details=["a > b"], why="p & q",
              url='https://example.com/?a=1&b="2"')
    )
    assert "<b>A &lt;b&gt;bold&lt;/b&gt; &amp; risky</b>" in text
    assert "x &lt; y &amp; z" in text and "• a &gt; b" in text and "p &amp; q" in text
    assert 'href="https://example.com/?a=1&amp;b=&quot;2&quot;"' in text
    assert text.count("<blockquote") == text.count("</blockquote>") == 1


def test_post_footer_has_discussion_and_longread_links():
    text = render_post(
        story(discussion_url="https://news.ycombinator.com/item?id=1", discussion_points=812,
              longread_url="https://telegra.ph/haber-12-09")
    )
    assert '<a href="https://news.ycombinator.com/item?id=1">HN tartışması (812)</a>' in text
    assert '<a href="https://telegra.ph/haber-12-09">⚡ Uzun okuma</a>' in text


def test_post_without_details_shows_why_inline_and_no_empty_box():
    text = render_post(story(details=[]))
    assert "<blockquote" not in text and "<b>Neden önemli:</b> Ekip için önemli." in text
    assert "<blockquote" not in render_post(story(details=[], why=""))


def test_degraded_post_has_source_title_and_link_only():
    text = render_post(story(degraded=True, title="English title", summary="", details=[], why=""))
    assert text.startswith("<b>English title</b>\n<i>Özet üretilemedi")
    assert "Neden önemli" not in text and "example.com" in text


def test_overlong_post_drops_details_to_fit_the_message_limit():
    text = render_post(story(details=["Çok uzun bir ayrıntı cümlesi. " * 40] * 6))
    assert utf16_len(text) <= MESSAGE_LIMIT
    assert text.count("•") < 6 and "example.com" in text


# --- Manşet duyurusu ---------------------------------------------------------


def test_headline_points_to_the_section_post():
    text = render_headline(story(), "https://t.me/c/123/9/41")
    assert text.startswith("🔴 <b>ÖNEMLİ · Modeller ve Araştırma</b>\n\n<b>Haber başlığı 1</b>\nBirinci cümle.\n")
    assert "İkinci cümle" not in text  # yalnızca ilk cümle; ayrıntı gönderide
    tail = '<a href="https://t.me/c/123/9/41">Habere git</a> · <a href="https://example.com/post/1">example.com</a>'
    assert text.endswith(tail)


def test_headline_without_post_link_falls_back_to_source():
    text = render_headline(story(), None)
    assert "Habere git" not in text and '<a href="https://example.com/post/1">example.com</a>' in text


def test_first_sentence():
    assert first_sentence("v2.1 yayınlandı. İkinci cümle.") == "v2.1 yayınlandı."
    assert first_sentence("Noktasız metin") == "Noktasız metin"


# --- Günün Özeti -------------------------------------------------------------


def test_digest_is_one_linked_line_per_story_grouped_in_configured_order():
    view = DigestView(
        day=date(2026, 12, 8),
        scanned=143,
        posted=18,
        entries=[
            entry(1, section="software", section_heading="💻 Yazılım"),
            entry(2),
            entry(3, longread_url="https://telegra.ph/x"),
        ],
        section_order=["ai_models", "software"],
    )
    (message,) = render_digest(view)
    assert message.startswith("<b>Günün Özeti · 8 Aralık 2026 Salı</b>")
    assert "143 haber tarandı, 18 tanesi paylaşıldı" in message
    assert message.index("<b>🧠 Modeller</b>") < message.index("<b>💻 Yazılım</b>")
    assert '• <a href="https://t.me/c/123/9/2">Haber başlığı 2</a>\n' in message
    assert '• <a href="https://t.me/c/123/9/3">Haber başlığı 3</a> · <a href="https://telegra.ph/x">⚡</a>' in message
    assert "Önem" not in message  # özet haberi yeniden anlatmaz, puan göstermez


def test_long_digest_splits_into_valid_parts_without_breaking_sections():
    entries = [
        entry(i, title="Çok uzun bir haber başlığı " * 4 + str(i), section=f"s{i % 12}", section_heading=f"Bölüm {i % 12}")
        for i in range(120)
    ]
    messages = render_digest(DigestView(day=date(2026, 12, 8), scanned=900, posted=120, entries=entries))

    assert len(messages) > 1
    for index, message in enumerate(messages, start=1):
        assert utf16_len(message) <= MESSAGE_LIMIT
        assert f"({index}/{len(messages)})" in message.splitlines()[0]
        assert message.count("<b>") == message.count("</b>")
        assert message.count("<a ") == message.count("</a>")
    assert sum(message.count("• ") for message in messages) == 120


def test_strip_tags_gives_plain_text():
    assert strip_tags('<b>A &amp; B</b> <a href="https://x.example">link</a>') == "A & B link"
    assert strip_tags("<blockquote expandable><b>Detay</b>\n• x</blockquote>") == "Detay\n• x"


def test_channel_message_url():
    assert channel_message_url("-1001234567890", 7) == "https://t.me/c/1234567890/7"
    assert channel_message_url("@kanal", 7) == "https://t.me/kanal/7"
    assert channel_message_url("12345", 7) is None
