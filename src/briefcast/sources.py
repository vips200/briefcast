"""Turn user inputs (plain text, file paths, URLs) into source texts for a script.

The main entry point is load_sources(inputs). Each input becomes one source,
except text files (.txt, .md), which can hold several sources separated by a
line containing only "---".
"""

import json
from pathlib import Path

import httpx
import trafilatura

from briefcast import safe_http
from briefcast.config import settings

# Cap each source at 40,000 characters (roughly 10,000 tokens, or a 15-20 page
# article). That's far more than a 5-minute briefing can cover, and it keeps
# several sources together well inside Gemini's context window. Longer sources
# keep their start and end (see _cap) because logs usually end with the result.
MAX_CHARS_PER_SOURCE = 40_000

# File types we read as plain text.
TEXT_SUFFIXES = {".txt", ".md", ".json", ".log"}

# In .txt and .md files, a line containing only this separates sources.
SOURCE_SEPARATOR = "---"

# Say honestly who we are, with a way to contact us. Wikipedia (and other
# sites) block requests that pretend to be a browser but come from cloud
# servers, which is what broke URL fetches on Cloud Run. Their policy asks
# bots for a name, a link, and a contact, like this:
# https://meta.wikimedia.org/wiki/User-Agent_policy
USER_AGENT = f"Briefcast/0.1 (+https://github.com/briefcast; contact: {settings.contact_email})"
FETCH_TIMEOUT = 20  # seconds


# --- Helpers -----------------------------------------------------------------


def _cap(text: str, limit: int = MAX_CHARS_PER_SOURCE) -> str:
    """Shorten text to about `limit` characters, keeping the start and the end.

    We keep the first quarter and the last three quarters because the end of
    a log (the final result, the last errors) usually matters most.
    """
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    cut = len(text) - head - tail
    return f"{text[:head]}\n\n[... {cut:,} characters cut for length ...]\n\n{text[-tail:]}"


def source_link(source: str) -> dict | None:
    """The {"url", "title"} of a fetched web page source, from its header line.

    fetch_url starts each page with "Web page: <title> (<url>)" or
    "Web page: <url>". Plain text sources have no link and give None.
    """
    first = source.split("\n", 1)[0]
    if not first.startswith("Web page: "):
        return None
    rest = first.removeprefix("Web page: ")
    title, url = None, rest
    if rest.endswith(")") and " (" in rest:
        # Split on the LAST " (" since titles can contain brackets too.
        title, url = rest[:-1].rsplit(" (", 1)
    return {"url": url, "title": title} if is_url(url) else None


def split_sources(text: str) -> list[str]:
    """Split text into sources on lines that are exactly '---'."""
    sources, current = [], []
    for line in text.splitlines():
        if line.strip() == SOURCE_SEPARATOR:
            sources.append("\n".join(current))
            current = []
        else:
            current.append(line)
    sources.append("\n".join(current))
    return [s.strip() for s in sources if s.strip()]


def is_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def is_file(value: str) -> bool:
    """True if value names an existing file. Safe to call on any text."""
    try:
        return Path(value).is_file()
    except OSError:
        # Long pasted text can be "too long for a file name", which raises
        # instead of returning False. That just means it isn't a file.
        return False


def _looks_like_path(value: str) -> bool:
    # A single "word" ending in a file extension, like notes.txt or ./run.log.
    # Used to catch typos in file names instead of treating them as text.
    return " " not in value.strip() and "\n" not in value and Path(value).suffix != ""


# --- Loaders -----------------------------------------------------------------


def _http_get(url: str) -> httpx.Response:
    """Fetch a URL. Kept separate so tests can replace it with a fake.

    safe_http refuses private and local addresses (also after redirects), so
    a caller can't make the server read localhost or the cloud metadata server.
    """
    response = safe_http.request(
        "GET",
        url,
        headers={"User-Agent": USER_AGENT},
        timeout=FETCH_TIMEOUT,
        follow_redirects=True,  # many sites redirect http -> https, or to a canonical URL
    )
    response.raise_for_status()  # turn 404s, 500s, etc. into errors
    return response


def fetch_url(url: str) -> str:
    """Fetch a web page and return its main readable text."""
    response = _http_get(url)
    content_type = response.headers.get("content-type", "")

    if "html" in content_type:
        # trafilatura finds the main article text and drops navigation, ads,
        # footers, and comment sections.
        text = trafilatura.extract(response.text, url=url, include_comments=False)
        if not text:
            raise ValueError(f"Couldn't find readable text on {url}")
        title = trafilatura.extract_metadata(response.text).title
    elif content_type.startswith("text/") or "json" in content_type:
        text, title = response.text, None
    else:
        raise ValueError(f"Can't read {url}: unsupported content type {content_type!r}")

    # A header line tells the hosts where this came from, so they can say
    # "the article on example.com" instead of just "source two".
    header = f"Web page: {title} ({url})" if title else f"Web page: {url}"
    return f"{header}\n\n{text.strip()}"


def read_file(path: Path) -> list[str]:
    """Read a supported text file. .txt and .md may hold several sources."""
    if path.suffix.lower() not in TEXT_SUFFIXES:
        allowed = ", ".join(sorted(TEXT_SUFFIXES))
        raise ValueError(f"Unsupported file type {path.suffix!r} for {path} (use {allowed})")
    text = path.read_text(encoding="utf-8", errors="replace")

    if path.suffix.lower() == ".json":
        # Re-indent JSON so it's easier for the model to read. If it isn't
        # valid JSON we just use the text as it is.
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            pass

    if path.suffix.lower() in {".txt", ".md"}:
        return split_sources(text)
    return [text.strip()] if text.strip() else []


# --- Main function -----------------------------------------------------------


def load_sources(
    inputs: list[str], allow_files: bool = True, max_total_chars: int | None = None
) -> list[str]:
    """Turn a mix of plain text, file paths, and URLs into capped source texts.

    The API passes allow_files=False, so anything that isn't a URL is used as
    plain text. Otherwise a caller could send "/etc/passwd" or a path to our
    .env and have the server read it out loud.

    max_total_chars (used by the API) is a limit on all sources together,
    after fetching, so a list of long web pages can't make one huge request.
    """
    sources = []
    for value in inputs:
        if is_url(value):
            sources.append(fetch_url(value))
        elif not allow_files:
            if value.strip():
                sources.append(value.strip())
        elif is_file(value):
            sources.extend(read_file(Path(value)))
        elif _looks_like_path(value):
            raise FileNotFoundError(
                f"File not found: {value} (for a web page, start it with https://)"
            )
        elif value.strip():
            sources.append(value.strip())

    if not sources:
        raise ValueError("No usable sources found in the inputs.")
    sources = [_cap(s) for s in sources]
    total = sum(len(s) for s in sources)
    if max_total_chars is not None and total > max_total_chars:
        raise ValueError(
            f"The sources add up to {total:,} characters after fetching; "
            f"the limit is {max_total_chars:,}. Send fewer or shorter inputs."
        )
    return sources
