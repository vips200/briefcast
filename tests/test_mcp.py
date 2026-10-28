"""Offline tests for the MCP server.

The tools are called through a real MCP client connected in-process, so this
tests what an agent actually sees. Gemini is never called: write_script and
render_audio are replaced with fakes.
"""

import sys
import time
from itertools import pairwise
from pathlib import Path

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
    recorded = {"script": [], "audio": 0}

    def fake_write_script(sources, minutes, mode, focus):
        recorded["script"].append(
            {"sources": sources, "minutes": minutes, "mode": mode, "focus": focus}
        )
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
        }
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
