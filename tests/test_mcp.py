"""Offline tests for the MCP server.

The tools are called through a real MCP client connected in-process, so this
tests what an agent actually sees. Gemini is never called: write_script and
render_audio are replaced with fakes.
"""

import json
import sys
import time
from itertools import pairwise
from pathlib import Path

import httpx
import pytest
from mcp import Client, StdioServerParameters

from briefcast import mcp_server
from briefcast.config import settings
from briefcast.gemini import QuotaExceeded

FAKE_SCRIPT = {
    "title": "What the Agent Did",
    "summary": "The agent fixed a failing test. One step still needs review.",
    "turns": [{"speaker": "Host A", "text": "Hi."}, {"speaker": "Host B", "text": "Hello."}],
    "citations": [{"claim": "The agent fixed a test.", "source_index": 1}],
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def calls(monkeypatch, tmp_path):
    """Fake the Gemini steps and record what they were called with."""
    monkeypatch.setattr(settings, "output_dir", tmp_path / "output")
    # Local mode, even if .env points the MCP server at a hosted API.
    monkeypatch.setattr(settings, "remote_api_url", "")
    monkeypatch.setattr(settings, "remote_api_key", "")
    # As if not started by Claude Code (these tests may run inside it).
    monkeypatch.setattr(settings, "claude_project_dir", "")
    recorded = {"script": [], "audio": 0}

    def fake_write_script(sources, minutes, mode, focus, project=None, voices=2):
        recorded["script"].append(
            {"sources": sources, "minutes": minutes, "mode": mode, "focus": focus}
        )
        recorded["voices"] = voices
        recorded["project"] = project
        return FAKE_SCRIPT

    def fake_render_audio(script, out_path, on_chunk=None):
        recorded["audio"] += 1
        for i in (1, 2):  # pretend the script needed two TTS chunks
            on_chunk(i, 2)
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"fake mp3")
        return {"path": out_path, "duration_seconds": 42.0}

    monkeypatch.setattr(mcp_server, "write_script", fake_write_script)
    monkeypatch.setattr(mcp_server, "render_audio", fake_render_audio)
    return recorded


async def call(name: str, arguments: dict, progress: list | None = None):
    async def on_progress(value, total, message):
        progress.append((value, total, message))

    async with Client(mcp_server.mcp) as client:
        return await client.call_tool(
            name, arguments, progress_callback=on_progress if progress is not None else None
        )


def error_text(result) -> str:
    assert result.is_error
    return result.content[0].text


# --- The tools ---------------------------------------------------------------


@pytest.mark.anyio
async def test_create_briefing_runs_the_pipeline(calls):
    progress = []
    result = await call(
        "create_briefing",
        {"inputs": ["Some notes.", "More notes."], "mode": "two_host", "minutes": 2},
        progress,
    )
    assert not result.is_error
    out = result.structured_content
    assert out["title"] == FAKE_SCRIPT["title"]
    assert out["summary"] == FAKE_SCRIPT["summary"]
    assert out["duration_seconds"] == 42.0
    assert out["feed_url"] is None  # local mode: no hosted feed
    mp3 = Path(out["mp3_path"])
    assert mp3.is_absolute() and mp3.read_bytes() == b"fake mp3"
    assert mp3.with_suffix(".json").is_file()  # script + citations saved alongside
    assert calls["script"] == [
        {"sources": ["Some notes.", "More notes."], "minutes": 2, "mode": "two_host", "focus": None}
    ]

    messages = [m for _, _, m in progress]
    assert any("Script written" in m for m in messages)
    assert "Rendering audio chunk 1 of 2..." in messages
    assert "Rendering audio chunk 2 of 2..." in messages
    values = [v for v, _, _ in progress]
    assert all(a < b for a, b in pairwise(values))  # MCP: progress must keep rising


@pytest.mark.anyio
async def test_create_briefing_defaults_to_agent_recap_3_minutes(calls):
    result = await call("create_briefing", {"inputs": ["log text"]})
    assert not result.is_error
    assert calls["script"][0]["mode"] == "agent_recap"
    assert calls["script"][0]["minutes"] == 3


@pytest.mark.anyio
async def test_recap_agent_run_is_an_agent_recap(calls):
    result = await call("recap_agent_run", {"log_text": "ran tests: 3 failed", "focus": "failures"})
    assert not result.is_error
    assert result.structured_content["title"] == FAKE_SCRIPT["title"]
    assert calls["script"] == [
        {
            "sources": ["ran tests: 3 failed"],
            "minutes": 3,
            "mode": "agent_recap",
            "focus": "failures",
        }
    ]


@pytest.mark.anyio
async def test_summary_falls_back_when_the_script_has_none(calls, monkeypatch):
    no_summary = {**FAKE_SCRIPT, "summary": ""}
    monkeypatch.setattr(mcp_server, "write_script", lambda *a, **k: no_summary)
    result = await call("recap_agent_run", {"log_text": "x"})
    assert result.structured_content["summary"] == "The agent fixed a test."


@pytest.mark.anyio
async def test_tools_are_listed_with_descriptions():
    async with Client(mcp_server.mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"create_briefing", "recap_agent_run"}
    for tool in tools.values():
        assert "mp3" in tool.description
        assert set(tool.output_schema["properties"]) == {
            "title",
            "summary",
            "duration_seconds",
            "mp3_path",
            "feed_url",
            "project",
            "needs_you",
            "voices",
        }
        voices = tool.input_schema["properties"]["voices"]
        assert "one voice" in voices["description"]
    minutes = tools["create_briefing"].input_schema["properties"]["minutes"]
    assert minutes["maximum"] == 15 and minutes["minimum"] == 1


# --- Limits and safety -------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("minutes", [0, 16, 60])
async def test_minutes_outside_1_to_15_are_rejected(calls, minutes):
    result = await call("create_briefing", {"inputs": ["x"], "minutes": minutes})
    assert result.is_error
    assert calls["script"] == []  # rejected before spending anything


@pytest.mark.anyio
async def test_15_minutes_is_allowed(calls):
    result = await call("create_briefing", {"inputs": ["x"], "minutes": 15})
    assert not result.is_error


@pytest.mark.anyio
async def test_file_paths_are_treated_as_text_not_read(calls, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    await call("create_briefing", {"inputs": [str(secret)]})
    await call("recap_agent_run", {"log_text": str(secret)})
    assert [c["sources"] for c in calls["script"]] == [[str(secret)], [str(secret)]]


# --- Errors ------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("create_briefing", {"inputs": []}),
        ("create_briefing", {"inputs": ["   "]}),
        ("recap_agent_run", {"log_text": "  "}),
    ],
)
async def test_empty_inputs_are_a_tool_error(calls, tool, arguments):
    result = await call(tool, arguments)
    assert result.is_error
    assert calls["script"] == []


@pytest.mark.anyio
async def test_quota_error_is_friendly(calls, monkeypatch):
    def out_of_quota(*args, **kwargs):
        raise QuotaExceeded("Gemini says to retry in 8h34m (HTTP 429).")

    monkeypatch.setattr(mcp_server, "write_script", out_of_quota)
    message = error_text(await call("recap_agent_run", {"log_text": "x"}))
    assert "quota is used up" in message
    assert "8h34m" in message


@pytest.mark.anyio
async def test_time_limit_is_enforced(calls, monkeypatch):
    monkeypatch.setattr(settings, "run_time_limit_seconds", 0.2)
    monkeypatch.setattr(mcp_server, "write_script", lambda *a, **k: time.sleep(2))
    message = error_text(await call("recap_agent_run", {"log_text": "x"}))
    assert "time limit" in message


@pytest.mark.anyio
async def test_errors_never_include_keys(calls, monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "AIza-super-secret")

    def leaky(*args, **kwargs):
        raise RuntimeError("request failed with key=AIza-super-secret")

    monkeypatch.setattr(mcp_server, "write_script", leaky)
    message = error_text(await call("recap_agent_run", {"log_text": "x"}))
    assert "AIza-super-secret" not in message
    assert "[redacted]" in message


@pytest.mark.anyio
async def test_unexpected_errors_dont_crash_the_server(calls, monkeypatch):
    def boom(*args, **kwargs):
        raise KeyError("turns")

    monkeypatch.setattr(mcp_server, "write_script", boom)
    async with Client(mcp_server.mcp) as client:
        failed = await client.call_tool("recap_agent_run", {"log_text": "x"})
        assert "failed unexpectedly (KeyError)" in error_text(failed)
        # The same server keeps working afterwards.
        monkeypatch.setattr(mcp_server, "write_script", lambda *a, **k: FAKE_SCRIPT)
        ok = await client.call_tool("recap_agent_run", {"log_text": "x"})
        assert not ok.is_error


def test_friendly_error_for_dropped_connections():
    class APIConnectionError(Exception):  # named like the SDK's error
        pass

    message = mcp_server._friendly_error(APIConnectionError("Server disconnected"))
    assert "Lost the connection to Gemini" in message


def test_friendly_error_for_bad_urls():
    import httpx

    request = httpx.Request("GET", "https://example.com/missing")
    error = httpx.HTTPStatusError("404", request=request, response=httpx.Response(404))
    message = mcp_server._friendly_error(error)
    assert message == "Couldn't fetch https://example.com/missing: the site answered HTTP 404."


# --- Over real stdio ---------------------------------------------------------


@pytest.mark.anyio
async def test_briefcast_mcp_speaks_clean_stdio():
    # Launch `briefcast mcp` as a subprocess, like Claude Code does. If
    # anything but protocol messages reached stdout, the handshake would fail.
    # Listing tools never calls Gemini.
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            "import sys; from briefcast.cli import main; sys.argv = ['briefcast', 'mcp']; main()",
        ],
    )
    async with Client(params) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == {"create_briefing", "recap_agent_run"}


# --- Remote mode (Stage 7) ---------------------------------------------------

REMOTE_URL = "https://briefcast.example.run.app"
REMOTE_KEY = "remote-test-key"
FEED_URL = f"{REMOTE_URL}/feed/SECRET.xml"
CHECKOUT_URL = "https://checkout.stripe.test/c/pay_123"


@pytest.fixture
def remote(monkeypatch, tmp_path):
    """Point the MCP server at a fake hosted API. Returns the requests it got."""
    monkeypatch.setattr(settings, "output_dir", tmp_path / "output")
    monkeypatch.setattr(settings, "remote_api_url", REMOTE_URL + "/")
    monkeypatch.setattr(settings, "remote_api_key", REMOTE_KEY)
    monkeypatch.setattr(settings, "claude_project_dir", "")
    monkeypatch.setattr(mcp_server, "REMOTE_POLL_SECONDS", 0)
    state = {
        "requests": [],
        "polls": 0,
        "final": "done",
        "post_status": 202,
        "checkout_status": 200,
    }

    def fail_locally(*args, **kwargs):
        raise AssertionError("remote mode must not call Gemini on this machine")

    monkeypatch.setattr(mcp_server, "write_script", fail_locally)

    def api(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v1/briefings":
            if state["post_status"] != 202:
                return httpx.Response(
                    state["post_status"], json={"detail": "Rate limit: slow down."}
                )
            state["body"] = json.loads(request.content)
            return httpx.Response(202, json={"id": "job1", "status": "queued"})
        if path == "/v1/briefings/job1":
            state["polls"] += 1
            if state["polls"] < 3:
                return httpx.Response(200, json={"id": "job1", "status": "running"})
            return httpx.Response(200, json={
                "id": "job1", "status": state["final"], "title": FAKE_SCRIPT["title"],
                "script": FAKE_SCRIPT, "duration_seconds": 61.0,
                "error": "Gemini quota used up" if state["final"] == "failed" else None,
                # Deliberately another host: the key must never be sent there.
                "audio_url": "https://elsewhere.example.com/files/job1.mp3",
            })  # fmt: skip
        if path == "/files/job1.mp3":
            return httpx.Response(
                200, content=b"remote mp3", headers={"content-type": "audio/mpeg"}
            )
        if path == "/v1/feed":
            return httpx.Response(200, json={"feed_url": FEED_URL})
        if request.method == "POST" and path == "/v1/billing/checkout":
            return httpx.Response(state["checkout_status"], json={"checkout_url": CHECKOUT_URL})
        return httpx.Response(404, json={"detail": "Not found"})

    monkeypatch.setattr(mcp_server, "_remote_transport", httpx.MockTransport(api))
    return state


@pytest.mark.anyio
async def test_remote_mode_uses_the_api_and_returns_the_feed_url(remote):
    progress = []
    result = await call("recap_agent_run", {"log_text": "did things"}, progress)

    assert not result.is_error
    out = result.structured_content
    assert out["feed_url"] == FEED_URL
    assert out["title"] == FAKE_SCRIPT["title"]
    assert out["duration_seconds"] == 61.0
    mp3 = Path(out["mp3_path"])
    assert mp3.read_bytes() == b"remote mp3"
    assert json.loads(mp3.with_suffix(".json").read_text())["title"] == FAKE_SCRIPT["title"]

    assert remote["body"] == {
        "inputs": ["did things"],
        "mode": "agent_recap",
        "minutes": 3,
        "focus": None,
        "project": None,
        "voices": 2,
    }
    for request in remote["requests"]:
        assert request.url.host == "briefcast.example.run.app"  # never "elsewhere"
        assert request.headers["Authorization"] == f"Bearer {REMOTE_KEY}"
    values = [v for v, _, _ in progress]
    assert all(a < b for a, b in pairwise(values))


@pytest.mark.anyio
async def test_remote_failure_comes_back_as_a_tool_error(remote):
    remote["final"] = "failed"
    result = await call("create_briefing", {"inputs": ["x"]})
    assert "Gemini quota used up" in error_text(result)


@pytest.mark.anyio
async def test_remote_http_errors_explain_themselves_without_the_key(remote):
    remote["post_status"] = 429
    result = await call("create_briefing", {"inputs": ["x"]})
    message = error_text(result)
    assert "HTTP 429" in message and "Rate limit" in message
    assert REMOTE_KEY not in message


@pytest.mark.anyio
async def test_out_of_free_episodes_gives_a_payment_link(remote):
    remote["post_status"] = 402
    message = error_text(await call("recap_agent_run", {"log_text": "did things"}))
    assert "free Briefcast episodes" in message and "$7/month" in message
    assert CHECKOUT_URL in message
    assert REMOTE_KEY not in message
    # The link was asked for with our own key, from our own API only.
    checkout = [r for r in remote["requests"] if r.url.path == "/v1/billing/checkout"]
    assert checkout and checkout[0].url.host == "briefcast.example.run.app"


@pytest.mark.anyio
async def test_out_of_free_episodes_without_a_link_explains_itself(remote):
    remote["post_status"] = 402
    remote["checkout_status"] = 503
    message = error_text(await call("create_briefing", {"inputs": ["x"]}))
    assert "Rate limit" in message  # the fake API's 402 detail, passed on
    assert CHECKOUT_URL not in message


# --- Project names -----------------------------------------------------------


def git(folder: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


def test_project_name_comes_from_the_git_remote(tmp_path):
    folder = tmp_path / "some-checkout"
    folder.mkdir()
    git(folder, "init", "-q")
    git(folder, "remote", "add", "origin", "git@github.com:someone/rocket-app.git")
    assert mcp_server.project_name_of(folder) == "rocket-app"
    git(folder, "remote", "set-url", "origin", "https://github.com/someone/moon-base/")
    assert mcp_server.project_name_of(folder) == "moon-base"


def test_project_name_falls_back_to_the_git_folder_then_the_folder(tmp_path):
    repo = tmp_path / "my-repo"
    (repo / "src" / "deep").mkdir(parents=True)
    git(repo, "init", "-q")  # no remote
    # Claude Code may have been started in a subfolder: name the whole repo.
    assert mcp_server.project_name_of(repo / "src" / "deep") == "my-repo"
    plain = tmp_path / "Just A Folder"
    plain.mkdir()
    assert mcp_server.project_name_of(plain) == "Just A Folder"


def test_detect_project_only_when_started_by_claude_code(monkeypatch, tmp_path):
    folder = tmp_path / "notes-app"
    folder.mkdir()
    monkeypatch.setattr(settings, "claude_project_dir", "")
    assert mcp_server.detect_project(None) is None
    assert mcp_server.detect_project("  Explicit\tName  ") == "Explicit Name"
    monkeypatch.setattr(settings, "claude_project_dir", str(folder))
    assert mcp_server.detect_project(None) == "notes-app"
    assert mcp_server.detect_project("Override") == "Override"  # the argument wins
    assert mcp_server.detect_project("   ") == "notes-app"  # blank = not given


@pytest.mark.anyio
async def test_tools_pass_the_detected_project_to_the_script(calls, monkeypatch, tmp_path):
    folder = tmp_path / "billing-service"
    folder.mkdir()
    monkeypatch.setattr(settings, "claude_project_dir", str(folder))
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert calls["project"] == "billing-service"
    assert result.structured_content["project"] == "billing-service"

    await call("create_briefing", {"inputs": ["x"], "project": "Payments"})
    assert calls["project"] == "Payments"


@pytest.mark.anyio
async def test_remote_mode_sends_the_project_to_the_api(remote, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "claude_project_dir", str(tmp_path / "web-shop"))
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert not result.is_error
    assert remote["body"]["project"] == "web-shop"


# --- One voice or two --------------------------------------------------------


@pytest.mark.anyio
async def test_voices_default_to_two_and_can_be_one(calls, monkeypatch):
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert not result.is_error
    assert calls["voices"] == 2 and result.structured_content["voices"] == 2

    result = await call("recap_agent_run", {"log_text": "did things", "voices": 1})
    assert calls["voices"] == 1 and result.structured_content["voices"] == 1

    # The DEFAULT_VOICES setting is used when the request doesn't say.
    monkeypatch.setattr(settings, "default_voices", 1)
    await call("create_briefing", {"inputs": ["notes"]})
    assert calls["voices"] == 1


@pytest.mark.anyio
async def test_bad_voices_are_refused(calls):
    result = await call("recap_agent_run", {"log_text": "did things", "voices": 3})
    assert result.is_error
    assert calls["script"] == []


@pytest.mark.anyio
async def test_result_includes_what_needs_you(calls, monkeypatch):
    recap = {**FAKE_SCRIPT, "needs_you": "One thing needs you: the login test failed."}
    monkeypatch.setattr(mcp_server, "write_script", lambda *a, **k: recap)
    result = await call("recap_agent_run", {"log_text": "did things"})
    assert result.structured_content["needs_you"] == recap["needs_you"]
