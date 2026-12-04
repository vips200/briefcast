"""Offline tests: an httpx.MockTransport plays the Briefcast API."""

import json

import httpx
import pytest
from briefcast_mcp import server
from mcp import Client

KEY = "bc_test-key"
JOB = {"id": "abc", "status": "queued"}
DONE = {
    "id": "abc",
    "status": "done",
    "title": "A title",
    "duration_seconds": 90.0,
    "error": None,
    "script": {"title": "A title", "summary": "What it covers."},
}
FEED = {"feed_url": "https://x/feed/t.xml", "setup_url": "https://x/feed/t/setup", "title": "My"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def api(monkeypatch):
    """A fake API: `api` holds its replies, and the requests it received."""
    fake = {"post": (202, JOB), "polls": [DONE], "requests": []}

    def handle(request: httpx.Request) -> httpx.Response:
        fake["requests"].append(request)
        if request.url.path == "/v1/feed":
            return httpx.Response(200, json=FEED)
        if request.method == "POST":
            status, body = fake["post"]
            return httpx.Response(status, json=body)
        return httpx.Response(200, json=fake["polls"].pop(0))

    monkeypatch.setattr(server, "_transport", httpx.MockTransport(handle))
    monkeypatch.setattr(server, "POLL_SECONDS", 0)
    monkeypatch.setenv("BRIEFCAST_API_KEY", KEY)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("BRIEFCAST_API_URL", raising=False)
    monkeypatch.delenv("BRIEFCAST_VOICES", raising=False)
    return fake


async def call(name: str, arguments: dict):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments)


def text_of(result) -> str:
    return " ".join(c.text for c in result.content if hasattr(c, "text"))


@pytest.mark.anyio
async def test_recap_goes_to_the_hosted_api_with_the_key(api):
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert not result.is_error
    assert result.structured_content["status"] == "done"
    assert result.structured_content["title"] == "A title"
    assert result.structured_content["summary"] == "What it covers."
    assert result.structured_content["setup_url"] == FEED["setup_url"]
    post = api["requests"][0]
    assert post.url.host == "briefcast.dev"
    assert post.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(post.content)["mode"] == "agent_recap"


@pytest.mark.anyio
async def test_the_servers_limit_message_is_passed_on(api):
    detail = "You've used your 10 free early-access episodes. Paid plans are coming soon."
    api["post"] = (402, {"detail": detail})
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert result.is_error and detail in text_of(result)
    assert not [r for r in api["requests"] if "checkout" in r.url.path]


@pytest.mark.anyio
async def test_a_long_queue_says_not_to_retry(api, monkeypatch):
    monkeypatch.setattr(server, "WAIT_SECONDS", -1)
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert not result.is_error
    assert result.structured_content["status"] == "still_working"
    assert "no need to try again" in result.structured_content["message"]


@pytest.mark.anyio
async def test_a_missing_key_explains_itself(api, monkeypatch):
    monkeypatch.delenv("BRIEFCAST_API_KEY")
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert result.is_error and "briefcast.dev" in text_of(result)
    assert api["requests"] == []


@pytest.mark.anyio
async def test_a_bad_key_is_never_echoed(api):
    api["post"] = (401, {"detail": "Missing or invalid API key."})
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert result.is_error and KEY not in text_of(result)


def test_project_comes_from_the_argument_then_the_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    assert server.detect_project("Billing") == "Billing"
    assert server.detect_project(None) == tmp_path.name
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    assert server.detect_project(None) is None


@pytest.mark.anyio
async def test_voices_are_left_out_unless_asked_for(api):
    await call("recap_agent_run", {"log_text": "did things"})
    assert "voices" not in json.loads(api["requests"][0].content)  # same request as before


@pytest.mark.anyio
async def test_one_voice_from_the_request_or_the_setting(api, monkeypatch):
    api["polls"] = [DONE, DONE]
    await call("recap_agent_run", {"log_text": "did things", "voices": 1})
    assert json.loads(api["requests"][0].content)["voices"] == 1

    monkeypatch.setenv("BRIEFCAST_VOICES", "1")
    api["requests"].clear()
    await call("create_briefing", {"inputs": ["notes"]})
    assert json.loads(api["requests"][0].content)["voices"] == 1


@pytest.mark.anyio
async def test_a_bad_voices_setting_explains_itself(api, monkeypatch):
    monkeypatch.setenv("BRIEFCAST_VOICES", "3")
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert result.is_error and "BRIEFCAST_VOICES" in text_of(result)
    assert api["requests"] == []


@pytest.mark.anyio
async def test_what_needs_you_is_returned(api):
    line = "One thing needs you: the login test failed."
    api["polls"] = [{**DONE, "script": {**DONE["script"], "needs_you": line}}]
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert result.structured_content["needs_you"] == line
