"""Stage 5: an MCP server, so AI agents (Claude Code, Claude desktop, Cursor)
can make audio briefings themselves.

Start it with `uv run briefcast mcp`. It talks MCP over stdio: the agent's app
launches this process and exchanges JSON messages on its stdin/stdout. That
means stdout belongs to the protocol. Our progress prints already go to
stderr, and the MCP SDK also points the process's stdout at stderr while it
runs, so even stray output (like ffmpeg's) can't corrupt the messages.

Tools:
    create_briefing   any text/URLs -> mp3 (two_host or agent_recap)
    recap_agent_run   shortcut: an agent's log -> agent_recap mp3

Both run the same pipeline as `briefcast audio`, under the same run time
limit and model fallback, and return the title, a short summary, the duration,
and the absolute path of the mp3.

Remote mode (Stage 7): when REMOTE_API_URL and REMOTE_API_KEY are set, the
briefing is made by the hosted Briefcast API instead, so it also shows up in
your private podcast feed. We wait for it, save a copy of the mp3 here, and
the result includes feed_url. Without them, everything runs on this machine
and feed_url is null.

Project names: Claude Code tells the MCP servers it starts which project
folder you're in (the CLAUDE_PROJECT_DIR environment variable). We name the
briefing after that project: the git remote's repo name, else the git
folder's name, else the folder's name. A tool's `project` argument overrides
it. The hosts then say the name first, and the title starts with it.

Built on the official MCP Python SDK. In mcp 2.x the class called "FastMCP"
in older docs is named MCPServer.
"""

import asyncio
import json
import logging
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import httpx
import pydantic
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from briefcast.audio import render_audio
from briefcast.config import settings
from briefcast.gemini import (
    QuotaExceeded,
    TimeLimitExceeded,
    run_with_time_limit,
    track_usage,
    usage_summary,
)
from briefcast.script import clean_project, summary_of, write_script
from briefcast.sources import load_sources

log = logging.getLogger("briefcast.mcp")

# Same cap as the web API, so one call can't use up the day's TTS quota.
MAX_MINUTES = 15

# "WARNING" keeps the SDK's own logging quiet. Never use DEBUG: the Gemini
# SDK's debug logs include request headers, and with them the API key.
mcp = MCPServer(
    name="briefcast",
    instructions=(
        "Briefcast turns text, web pages, or an AI agent's run log into a short "
        "podcast-style mp3 (two hosts, or one narrator) that cites its sources. A run takes about "
        "1-2 minutes and uses the user's Gemini quota (about 20 runs a day on the "
        "free tier), so only call it when the user asks for audio."
    ),
    log_level="WARNING",
)


class BriefingResult(BaseModel):
    title: str = Field(description="The episode title.")
    summary: str = Field(description="2-3 plain-text sentences on what the episode covers.")
    duration_seconds: float = Field(description="Length of the audio in seconds.")
    mp3_path: str = Field(description="Absolute path of the finished mp3 on this machine.")
    project: str | None = Field(
        default=None, description="The project the briefing is named after, if any."
    )
    needs_you: str = Field(
        default="",
        description="Agent recaps: the closing 'what needs you' line, e.g. 'One thing needs "
        "you: the login test failed.' or 'Nothing needs you right now.' Show it to the user.",
    )
    voices: int = Field(default=2, description="2 = two hosts, 1 = a single narrator.")
    feed_url: str | None = Field(
        default=None,
        description="The user's private podcast feed URL, where this episode also appears. "
        "Only set when this server is connected to the hosted Briefcast API. It's a "
        "secret: show it only to the user.",
    )


# --- Project name ------------------------------------------------------------


def _git(folder: Path, *args: str) -> str | None:
    """Output of a git command run in folder, or None if it fails."""
    try:
        done = subprocess.run(
            ["git", "-C", str(folder), *args],
            check=False,  # a failure (e.g. "not a git repo") is an answer, not an error
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None  # git isn't installed, or it hung
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def project_name_of(folder: Path) -> str | None:
    """The project's name: git remote repo name, else git folder name, else folder name.

    The remote name wins because a clone can sit in a folder with any name
    (e.g. "app-2"). URLs look like https://github.com/me/repo.git or
    git@github.com:me/repo.git; either way the name is the last part.
    """
    remote = _git(folder, "remote", "get-url", "origin")
    if remote:
        name = remote.rstrip("/").removesuffix(".git").replace(":", "/").rsplit("/", 1)[-1]
        if name:
            return clean_project(name)
    top = _git(folder, "rev-parse", "--show-toplevel")
    return clean_project(Path(top or folder).name)


def detect_project(explicit: str | None) -> str | None:
    """The project to name the briefing after: the tool argument, else Claude Code's folder."""
    if explicit and (name := clean_project(explicit)):
        return name
    if settings.claude_project_dir:
        return project_name_of(Path(settings.claude_project_dir))
    return None  # not started by Claude Code: no project


# --- The pipeline ------------------------------------------------------------


def _output_path(mode: str):
    # Timestamp for readability, plus a few random characters so two runs in
    # the same second never overwrite each other.
    name = f"{mode.replace('_', '-')}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    return (settings.output_dir / f"{name}.mp3").resolve()


def _generate(
    inputs: list[str],
    mode: str,
    minutes: int,
    focus: str | None,
    project: str | None,
    voices: int,
    report,
) -> dict:
    """Sources -> script -> mp3, calling report(message, progress, total) along the way.

    This runs in a worker thread (see _run), not on the server's event loop.
    """
    report("Loading sources...", 0, None)
    # allow_files=False: anything that isn't a URL is plain text. An agent
    # must never be able to make us read (and narrate) files like .env.
    sources = load_sources(inputs, allow_files=False)

    report(f"Writing the script from {len(sources)} source(s)...", 1, None)
    # Collect the token usage of both Gemini steps (logged as one total below).
    with track_usage() as usage:
        script = write_script(
            sources, minutes=minutes, mode=mode, focus=focus, project=project, voices=voices
        )

        mp3_path = _output_path(mode)
        total = {}  # filled in once we know how many audio chunks there are

        def on_chunk(i: int, n: int) -> None:
            total["steps"] = n + 3  # sources, script, n chunks, finishing
            # Progress must always go up: 0 sources, 1 script, 2 script done,
            # then 3..n+2 for the chunks and n+3 when finished.
            report(f"Rendering audio chunk {i} of {n}...", 2 + i, total["steps"])

        report(f'Script written: "{script["title"]}". Rendering audio...', 2, None)
        audio = render_audio(script, str(mp3_path), on_chunk=on_chunk)
    log.info("Briefing Gemini usage: %s", usage_summary(usage))

    # Keep the script (with citations) next to the mp3, as `briefcast audio` does.
    mp3_path.with_suffix(".json").write_text(
        json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    steps = total.get("steps", 3)
    report("Done.", steps, steps)
    return BriefingResult(
        title=script["title"],
        summary=summary_of(script),
        duration_seconds=audio["duration_seconds"],
        mp3_path=str(mp3_path),
        project=project,
        needs_you=script.get("needs_you", ""),
        voices=voices,
    ).model_dump()


# --- Remote mode: let the hosted API do the work -----------------------------

REMOTE_POLL_SECONDS = 5
# Tests replace this with an httpx.MockTransport that plays the API.
_remote_transport: httpx.BaseTransport | None = None


def _remote_enabled() -> bool:
    return bool(settings.remote_api_url and settings.remote_api_key)


def _api_json(response: httpx.Response) -> dict:
    """The API's JSON reply, or a clear error with the API's own explanation."""
    if response.is_error:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text[:200]
        raise RuntimeError(f"The Briefcast API answered HTTP {response.status_code}: {detail}")
    return response.json()


def _generate_remote(
    inputs: list[str],
    mode: str,
    minutes: int,
    focus: str | None,
    project: str | None,
    voices: int,
    report,
) -> dict:
    """Same result as _generate, but the hosted API makes the briefing."""
    report("Sending the briefing to the Briefcast API...", 0, None)
    api = httpx.Client(
        base_url=settings.remote_api_url.rstrip("/"),
        headers={"Authorization": f"Bearer {settings.remote_api_key}"},
        timeout=60,
        transport=_remote_transport,
    )
    with api:
        body = {
            "inputs": inputs,
            "mode": mode,
            "minutes": minutes,
            "focus": focus,
            "project": project,
            "voices": voices,
        }
        created = api.post("/v1/briefings", json=body)
        if created.status_code == 402:
            raise RuntimeError(_subscribe_message(api, created))
        job = _api_json(created)
        started, step = time.monotonic(), 0
        while job["status"] not in ("done", "failed"):
            time.sleep(REMOTE_POLL_SECONDS)
            job = _api_json(api.get(f"/v1/briefings/{job['id']}"))
            step += 1  # MCP progress values must keep rising
            elapsed = time.monotonic() - started
            report(f"The API is working on it ({job['status']}, {elapsed:.0f}s)...", step, None)
        if job["status"] == "failed":
            raise RuntimeError(f"The briefing failed on the API: {job['error']}")

        # Download a local copy. We use the API's own path (not audio_url) so
        # our key is only ever sent to REMOTE_API_URL.
        audio = api.get(f"/files/{job['id']}.mp3")
        if audio.is_error:
            _api_json(audio)  # raises with the API's explanation
        mp3_path = _output_path(mode)
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        mp3_path.write_bytes(audio.content)
        mp3_path.with_suffix(".json").write_text(
            json.dumps(job["script"], indent=2, ensure_ascii=False), encoding="utf-8"
        )
        feed = _api_json(api.get("/v1/feed"))["feed_url"]

    report("Done.", step + 1, step + 1)
    return BriefingResult(
        title=job["title"],
        summary=summary_of(job["script"]),
        duration_seconds=job["duration_seconds"],
        mp3_path=str(mp3_path),
        feed_url=feed,
        project=project,
        needs_you=job["script"].get("needs_you", ""),
        voices=voices,
    ).model_dump()


def _subscribe_message(api: httpx.Client, refused: httpx.Response) -> str:
    """The free episodes are used up: a friendly message with a payment link.

    We ask the API for a Stripe Checkout link with our own key, so the user
    only has to click it. If that fails, the API's own explanation is used.
    """
    link = api.post("/v1/billing/checkout")
    if link.is_error:
        try:
            return refused.json()["detail"]
        except (ValueError, KeyError):
            return "You've used your free Briefcast episodes; a subscription is needed."
    return (
        "You've used your free Briefcast episodes. Subscribe to Briefcast Monthly "
        f"($7/month) to keep making them: {link.json()['checkout_url']}"
    )


def _redact(text: str) -> str:
    """Remove any secret that might have ended up in an error message."""
    secrets = [settings.gemini_api_key, *settings.api_keys, settings.remote_api_key]
    for secret in [*secrets, settings.stripe_secret_key, settings.stripe_webhook_secret]:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _friendly_error(e: BaseException) -> str:
    """Turn an exception into a short message an agent can act on."""
    limit = settings.run_time_limit_seconds
    if isinstance(e, TimeLimitExceeded):
        message = (
            f"Gave up after {limit}s (the time limit for one briefing). Gemini is "
            "probably overloaded; try again in a few minutes, or ask for fewer minutes."
        )
    elif isinstance(e, QuotaExceeded):
        message = f"Gemini's quota is used up for every model we can fall back to. {e}"
    elif isinstance(e, httpx.HTTPStatusError):
        message = (
            f"Couldn't fetch {e.request.url}: the site answered HTTP {e.response.status_code}."
        )
    elif isinstance(e, httpx.HTTPError):
        message = f"Couldn't fetch a URL ({type(e).__name__}): {e}"
    elif isinstance(e, pydantic.ValidationError):
        # Checked before ValueError (it's a subclass): Gemini's reply didn't
        # match the script format. Usually a one-off, so retrying helps.
        message = "Gemini returned a script in the wrong format. Please try again."
    elif isinstance(e, ValueError | RuntimeError):
        # Our own checks: no usable sources, missing GEMINI_API_KEY, etc.
        message = str(e)
    elif "Connection" in type(e).__name__:
        # e.g. the SDK's APIConnectionError: Gemini hung up without answering.
        message = (
            "Lost the connection to Gemini before it answered. This is usually "
            "temporary; try again in a minute."
        )
    elif getattr(e, "status_code", None):
        # An error response from Gemini, e.g. 400 (bad request) or 403 (bad key).
        message = f"Gemini returned HTTP {e.status_code}: {str(e)[:300]}"
    else:
        message = f"The briefing failed unexpectedly ({type(e).__name__}): {str(e)[:300]}"
    return _redact(message)


async def _run(
    inputs: list[str],
    mode: str,
    minutes: int,
    focus: str | None,
    project: str | None,
    voices: int | None,
    ctx: Context,
) -> dict:
    """Run the pipeline in a thread, forwarding progress to the MCP client."""
    loop = asyncio.get_running_loop()

    def report(message: str, progress: float, total: float | None) -> None:
        log.info(message)
        # We're in a worker thread, but report_progress must run on the
        # server's event loop, so we hand it over and wait briefly.
        future = asyncio.run_coroutine_threadsafe(
            ctx.report_progress(progress, total, message), loop
        )
        try:
            future.result(timeout=5)
        except Exception as e:  # noqa: BLE001 - progress is nice to have, never fatal
            log.info("Couldn't send a progress update (%s)", type(e).__name__)

    # In remote mode the API applies its own time limit; we allow an extra
    # minute on top for waiting in its queue and downloading the mp3.
    remote = _remote_enabled()
    limit = settings.run_time_limit_seconds + (60 if remote else 0)
    try:
        # asyncio.to_thread keeps the event loop free (for progress messages)
        # while run_with_time_limit enforces the same cap as the CLI and API.
        return await asyncio.to_thread(
            run_with_time_limit,
            limit,
            _generate_remote if remote else _generate,
            inputs,
            mode,
            minutes,
            focus,
            detect_project(project),
            voices or settings.default_voices,
            report,
        )
    except Exception as e:  # noqa: BLE001 - every failure becomes a friendly tool error
        log.warning("Briefing failed: %s", _redact(f"{type(e).__name__}: {e}"))
        # A ToolError comes back to the agent as a normal error result with
        # our message, instead of being treated as a server crash.
        raise ToolError(_friendly_error(e)) from None


# --- Tools -------------------------------------------------------------------

Minutes = Annotated[
    int, Field(ge=1, le=MAX_MINUTES, description=f"Target length in minutes (1-{MAX_MINUTES}).")
]
Focus = Annotated[
    str | None,
    Field(description="Optional angle to emphasise, e.g. 'costs' or 'what still needs fixing'."),
]
Project = Annotated[
    str | None,
    Field(
        description="Optional project name the hosts say first and the title starts with. "
        "Leave it out to use the current Claude Code project (its git repo or folder name)."
    ),
]
Voices = Annotated[
    Literal[1, 2] | None,
    Field(
        description="1 = one voice: a single narrator, no back-and-forth. 2 = two hosts "
        "talking. Use 1 when the user asks for 'one voice', 'a narrator' or 'no "
        "back-and-forth', 2 when they ask for two hosts. Leave it out otherwise (the "
        "user's DEFAULT_VOICES setting, normally 2)."
    ),
]


@mcp.tool(
    title="Create an audio briefing",
    description=(
        "Turn text and/or web pages into a short podcast-style mp3 where two hosts "
        "discuss the material (or one narrator explains it, with voices=1) and cite "
        "their sources. Use this when the user asks for "
        "an audio briefing, podcast, or something to listen to about articles, notes, "
        "or URLs. Pass the content itself as text (this tool cannot read local files; "
        "read the file yourself and pass its text) or http(s) URLs to fetch. "
        "mode='two_host' is a general briefing; mode='agent_recap' explains an AI "
        "agent's run log (for that, recap_agent_run is simpler). Takes about 1-2 "
        "minutes and uses the user's Gemini quota. Returns the title, a short "
        "summary, the duration, and the absolute path of the mp3. When connected to the hosted API it also returns "
        "feed_url, the user's private podcast feed where the episode appears."
    ),
)
async def create_briefing(
    inputs: Annotated[
        list[str],
        Field(
            min_length=1,
            description="Sources: each item is plain text or an http(s) URL. File paths are "
            "treated as plain text, not read.",
        ),
    ],
    ctx: Context,
    mode: Annotated[
        Literal["two_host", "agent_recap"],
        Field(description="'two_host' for a general briefing, 'agent_recap' for an agent log."),
    ] = "agent_recap",
    minutes: Minutes = 3,
    focus: Focus = None,
    project: Project = None,
    voices: Voices = None,
) -> BriefingResult:
    if not any(i.strip() for i in inputs):
        raise ToolError("All inputs are empty. Pass some text or an http(s) URL.")
    return await _run(inputs, mode, minutes, focus, project, voices, ctx)


@mcp.tool(
    title="Recap an agent run as audio",
    description=(
        "Turn what an AI agent just did into a ~3-minute audio recap: one host walks "
        "through the goal, the steps, what worked and what failed, while a skeptical "
        "co-host reviews it (or, with voices=1, a single narrator explains it plainly). "
        "It ends on a short 'what needs you' line, also returned as needs_you. Use this when "
        "the user says something like 'turn what you just did into an audio recap' "
        "or 'give me a podcast of this session'. Pass the run log or a detailed "
        "written account of your work (commands, results, errors, decisions) as "
        "log_text; code and paths are paraphrased, not read aloud. Takes about 1-2 "
        "minutes. Returns the title, a short summary, the duration, and the "
        "absolute path of the mp3. When connected to the hosted API it also returns "
        "feed_url, the user's private podcast feed where the episode appears."
    ),
)
async def recap_agent_run(
    log_text: Annotated[
        str, Field(description="The agent's run log or a detailed account of what it did.")
    ],
    ctx: Context,
    focus: Focus = None,
    project: Project = None,
    voices: Voices = None,
) -> BriefingResult:
    if not log_text.strip():
        raise ToolError("log_text is empty. Pass the run log or an account of what was done.")
    return await _run([log_text], "agent_recap", 3, focus, project, voices, ctx)


def main() -> None:
    """Run over stdio until the client closes the connection."""
    # Our own progress lines go to stderr, which MCP clients show in their
    # server logs. Only the "briefcast" logger is set to INFO, never the root.
    handler = logging.StreamHandler()  # writes to stderr by default
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger = logging.getLogger("briefcast")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False  # otherwise the SDK's root handler prints each line again
    mcp.run("stdio")
