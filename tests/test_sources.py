"""Offline tests for loading sources. HTTP fetches are faked, never real."""

import json

import httpx
import pytest

from briefcast import sources

ARTICLE_HTML = """
<html>
  <head><title>Tiny Robots Learn to Swim</title></head>
  <body>
    <nav><a href="/">Home</a> | <a href="/about">About us</a> | <a href="/shop">Shop</a></nav>
    <div class="ad">BUY CHEAP WATCHES NOW</div>
    <article>
      <h1>Tiny Robots Learn to Swim</h1>
      <p>Researchers at a university lab built robots the size of a grain of rice
      that can swim through water using a vibrating tail. The team tested them in
      a tank for six weeks and recorded their speed every day.</p>
      <p>The robots reached a top speed of two body lengths per second. The lead
      researcher said the next step is testing them in thicker liquids, which is
      harder because the tail has to push against more resistance.</p>
      <p>The project was funded by a three-year grant and involved twelve students
      from the engineering and biology departments working together.</p>
    </article>
    <footer>Copyright 2026 Example News. All rights reserved. Privacy policy.</footer>
  </body>
</html>
"""


def fake_get(body: str, content_type: str = "text/html; charset=utf-8", status: int = 200):
    """Return a replacement for sources._http_get that serves a canned response."""

    def _get(url):
        response = httpx.Response(
            status,
            text=body,
            headers={"content-type": content_type},
            request=httpx.Request("GET", url),
        )
        response.raise_for_status()
        return response

    return _get


# --- URLs --------------------------------------------------------------------


def test_url_extracts_article_and_skips_page_furniture(monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get(ARTICLE_HTML))

    [text] = sources.load_sources(["https://news.example.com/robots"])

    assert text.startswith("Web page: Tiny Robots Learn to Swim (https://news.example.com/robots)")
    assert "two body lengths per second" in text
    assert "BUY CHEAP WATCHES" not in text
    assert "All rights reserved" not in text
    assert "About us" not in text


def test_plain_text_url_is_used_as_is(monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get("just some notes", "text/plain"))
    [text] = sources.load_sources(["https://example.com/notes.txt"])
    assert text.endswith("just some notes")


def test_http_errors_are_raised(monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get("nope", status=404))
    with pytest.raises(httpx.HTTPStatusError):
        sources.load_sources(["https://example.com/missing"])


def test_unsupported_content_type(monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get("%PDF-1.7", "application/pdf"))
    with pytest.raises(ValueError, match="unsupported content type"):
        sources.load_sources(["https://example.com/paper.pdf"])


def test_real_fetch_sends_honest_user_agent_and_timeout(monkeypatch):
    seen = {}

    def fake_request(method, url, **kwargs):
        seen.update(kwargs)
        return httpx.Response(200, text="ok", request=httpx.Request(method, url))

    # _http_get goes through safe_http, which blocks private addresses.
    monkeypatch.setattr(sources.safe_http, "request", fake_request)
    sources._http_get("https://example.com")

    # Names the bot and gives a contact (Wikipedia's User-Agent policy), and
    # doesn't pretend to be a browser.
    agent = seen["headers"]["User-Agent"]
    assert agent.startswith("Briefcast/")
    assert f"contact: {sources.settings.contact_email}" in agent
    assert "Mozilla" not in agent
    assert seen["timeout"] == sources.FETCH_TIMEOUT
    assert seen["follow_redirects"] is True


# --- Files and text ----------------------------------------------------------


def test_reads_supported_files(tmp_path):
    (tmp_path / "notes.md").write_text("# Notes\nfirst\n---\nsecond")
    (tmp_path / "run.log").write_text("step 1 ok\n---\nstep 2 failed")  # logs aren't split
    (tmp_path / "data.json").write_text('{"a":1}')

    result = sources.load_sources(
        [str(tmp_path / "notes.md"), str(tmp_path / "run.log"), str(tmp_path / "data.json")]
    )

    assert result == [
        "# Notes\nfirst",
        "second",
        "step 1 ok\n---\nstep 2 failed",
        json.dumps({"a": 1}, indent=2),
    ]


def test_rejects_unsupported_file_type(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    with pytest.raises(ValueError, match="Unsupported file type"):
        sources.load_sources([str(pdf)])


def test_missing_file_is_an_error_not_text():
    with pytest.raises(FileNotFoundError):
        sources.load_sources(["notes_typo.txt"])


def test_plain_text_and_mixed_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get(ARTICLE_HTML))
    f = tmp_path / "a.txt"
    f.write_text("from a file")

    result = sources.load_sources(
        ["The meeting moved to Friday.", str(f), "https://news.example.com/robots"]
    )

    assert result[0] == "The meeting moved to Friday."
    assert result[1] == "from a file"
    assert "Tiny Robots" in result[2]


def test_empty_inputs_are_an_error():
    with pytest.raises(ValueError):
        sources.load_sources(["   "])


# --- Length cap --------------------------------------------------------------


def test_long_sources_are_capped_keeping_start_and_end():
    text = "START " + "x" * 100_000 + " END"
    [capped] = sources.load_sources([text])

    assert len(capped) < sources.MAX_CHARS_PER_SOURCE + 100  # plus the "cut" marker
    assert capped.startswith("START")
    assert capped.endswith("END")
    assert "characters cut for length" in capped


def test_short_sources_are_untouched():
    assert sources._cap("short") == "short"


def test_split_sources_on_separator_lines():
    text = "first source\n---\nsecond source\n  ---  \nthird"
    assert sources.split_sources(text) == ["first source", "second source", "third"]


def test_split_sources_ignores_empty_chunks():
    assert sources.split_sources("---\nonly one\n---\n") == ["only one"]


def test_private_url_is_refused_before_anything_is_fetched(monkeypatch):
    # Real _http_get, fake DNS: the name resolves to the cloud metadata address.
    monkeypatch.setattr(sources.safe_http, "_resolve", lambda host, port: ["169.254.169.254"])
    with pytest.raises(sources.safe_http.BlockedURL):
        sources.load_sources(["http://metadata.example/computeMetadata/v1/"])


def test_total_size_limit_applies_after_fetching(monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get("x" * 30_000, "text/plain"))
    urls = ["https://a.example.com", "https://b.example.com"]

    assert len(sources.load_sources(urls, max_total_chars=100_000)) == 2
    with pytest.raises(ValueError, match="the limit is 50,000"):
        sources.load_sources(urls, max_total_chars=50_000)


@pytest.mark.parametrize(
    "source, link",
    [
        ("Web page: Tiny Robots (https://a.example.com/x)\n\ntext", {"url": "https://a.example.com/x", "title": "Tiny Robots"}),
        ("Web page: A (B) C (https://a.example.com/y)\n\ntext", {"url": "https://a.example.com/y", "title": "A (B) C"}),
        ("Web page: https://a.example.com/z\n\ntext", {"url": "https://a.example.com/z", "title": None}),
        ("Just some pasted notes.", None),
        ("Web page: not a link", None),
    ],
)  # fmt: skip
def test_source_link_reads_the_web_page_header(source, link):
    assert sources.source_link(source) == link


def test_fetched_pages_round_trip_through_source_link(monkeypatch):
    monkeypatch.setattr(sources, "_http_get", fake_get(ARTICLE_HTML))
    [text] = sources.load_sources(["https://news.example.com/robots"])
    assert sources.source_link(text) == {
        "url": "https://news.example.com/robots",
        "title": "Tiny Robots Learn to Swim",
    }
