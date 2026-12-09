from newsbot.normalize import (
    canonical_url,
    host_allowed,
    normalize_title,
    shares_distinctive_token,
    strip_html,
    title_similarity,
    truncate,
    url_hash,
)


def test_canonical_url_ignores_tracking_scheme_www_and_trailing_slash():
    variants = [
        "https://www.example.com/post/1/?utm_source=x&utm_medium=y",
        "http://example.com/post/1",
        "https://EXAMPLE.com/post/1#section",
        "https://example.com/post/1?fbclid=abc",
    ]
    assert {canonical_url(url) for url in variants} == {"https://example.com/post/1"}


def test_canonical_url_keeps_meaningful_query():
    assert url_hash("https://news.ycombinator.com/item?id=1") != url_hash("https://news.ycombinator.com/item?id=2")


def test_host_allowed_accepts_subdomains_only_of_listed_hosts():
    assert host_allowed("https://www.anthropic.com/news/x", ["anthropic.com"])
    assert host_allowed("https://docs.anthropic.com/x", ["anthropic.com"])
    assert not host_allowed("https://anthropic.com.evil.example/x", ["anthropic.com"])
    assert not host_allowed("https://notanthropic.com/x", ["anthropic.com"])
    assert host_allowed("https://anything.example/x", [])


def test_title_similarity_matches_reworded_same_story():
    a = normalize_title("OpenAI launches GPT-6 with 2M context window")
    b = normalize_title("OpenAI launches GPT-6 with a 2M context window")
    assert title_similarity(a, b) >= 0.85


def test_title_similarity_never_matches_different_versions():
    a = normalize_title("Claude Code v2.1.338")
    b = normalize_title("Claude Code v2.1.339")
    assert title_similarity(a, b) == 0.0


def test_title_similarity_low_for_unrelated():
    a = normalize_title("New paper on diffusion transformers")
    b = normalize_title("Startup raises funding for robotics")
    assert title_similarity(a, b) < 0.5


def test_shares_distinctive_token_ignores_generic_words():
    assert shares_distinctive_token(normalize_title("Introducing Gemini 4"), normalize_title("Gemini 4 is here"))
    assert not shares_distinctive_token(
        normalize_title("New AI model released"), normalize_title("Another AI model launch")
    )


def test_strip_html_removes_tags_scripts_and_entities():
    assert strip_html("<p>Hello <b>world</b> &amp; all</p><script>alert(1)</script>") == "Hello world & all"
    assert strip_html(None) == ""


def test_truncate_cuts_at_word_boundary():
    text = "bir iki üç dört beş altı yedi sekiz dokuz on"
    cut = truncate(text, 20)
    assert len(cut) <= 20 and cut.endswith("…") and not cut[:-1].endswith(" ")
    assert truncate("kısa", 20) == "kısa"
