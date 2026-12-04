"""A small MCP server that sends briefings to the hosted Briefcast API.

This is the package public users install (`uvx briefcast-mcp`). It holds no
Briefcast server code: only httpx and the MCP SDK, so it installs quickly.
It needs one setting, BRIEFCAST_API_KEY. This package has no .env or settings
class, so reading the environment directly is right here.

stdout belongs to the MCP protocol: never print to it.
"""

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Annotated, Literal

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

DEFAULT_API_URL = "https://briefcast.dev"
MAX_MINUTES = 15
POLL_SECONDS = 5
# The API makes one episode at a time, so a job may wait behind others. We
# wait this long; after that the episode still lands in the feed.
WAIT_SECONDS = 15 * 60
# Tests replace this with an httpx.MockTransport that plays the API.
_transport: httpx.AsyncBaseTransport | None = None

mcp = MCPServer(
    name="briefcast",
    instructions=(
        "Briefcast turns text, web pages, or an AI agent's run log into a short two-host "
        "podcast episode in the user's private feed. Each run uses one of the user's "
        "episodes and takes a minute or two, sometimes more if there's a queue, so only "
        "call it when the user asks for audio."
    ),
    log_level="WARNING",
)


class BriefingResult(BaseModel):
    status: Literal["done", "still_working"] = Field(
        description="'still_working' means it will appear in the feed later. Don't retry."
    )
    message: str = Field(description="What happened, in a sentence to show the user.")
    title: str | None = Field(default=None, description="The episode title.")
    summary: str | None = Field(default=None, description="What the episode covers.")
    duration_seconds: float | None = Field(default=None, description="Length of the audio.")
    project: str | None = Field(default=None, description="The project it's named after.")
    needs_you: str | None = Field(
        default=None,
        description="Agent recaps: the closing 'what needs you' line. Show it to the user.",
    )
    feed_url: str | None = Field(
        default=None, description="The user's private feed. A secret: show it only to them."
    )
    setup_url: str | None = Field(
        default=None, description="Phone page that adds the feed to Apple Podcasts. Also secret."
    )


# --- Project name ------------------------------------------------------------


def _git(folder: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(folder), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None  # git isn't installed, or it hung
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def project_name_of(folder: Path) -> str:
    """The git remote's repo name, else the git folder's name, else the folder's name."""
    remote = _git(folder, "remote", "get-url", "origin")
    if remote:
        name = remote.rstrip("/").removesuffix(".git").replace(":", "/").rsplit("/", 1)[-1]
        if name:
            return name
    return Path(_git(folder, "rev-parse", "--show-toplevel") or folder).name


def detect_project(explicit: str | None) -> str | None:
    """The tool's argument, else the folder Claude Code says we're working in."""
    if explicit and explicit.strip():
        return explicit
    folder = os.environ.get("CLAUDE_PROJECT_DIR")
    return project_name_of(Path(folder)) if folder else None


# --- Talking to the API ------------------------------------------------------


def _api_key() -> str:
    key = os.environ.get("BRIEFCAST_API_KEY", "").strip()
    if not key:
        raise ToolError("BRIEFCAST_API_KEY isn't set. Get a free key at https://briefcast.dev.")
    return key


def _json(response: httpx.Response) -> dict:
    """The API's JSON reply, or a ToolError with its own explanation."""
    if response.status_code == 401:
        raise ToolError("Briefcast didn't accept this API key. Check BRIEFCAST_API_KEY.")
    if response.is_error:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise ToolError(str(detail or f"The Briefcast API answered HTTP {response.status_code}."))
    return response.json()


def _voices(explicit: int | None) -> int | None:
    """The tool's voices argument, else BRIEFCAST_VOICES (1 or 2), else the API's default."""
    if explicit:
        return explicit
    setting = os.environ.get("BRIEFCAST_VOICES", "").strip()
    if setting in ("1", "2"):
        return int(setting)
    if setting:
        raise ToolError("BRIEFCAST_VOICES must be 1 (one narrator) or 2 (two hosts).")
    return None  # let the API choose (two hosts)


def _summary(script: dict) -> str | None:
    if script.get("summary", "").strip():
        return script["summary"].strip()
    return " ".join(c["claim"] for c in script.get("citations", [])[:2]) or script.get("title")


async def _run(
    inputs: list[str],
    mode: str,
    minutes: int,
    focus: str | None,
    project: str | None,
    voices: int | None,
    ctx: Context,
) -> BriefingResult:
    key = _api_key()
    project = detect_project(project)
    url = os.environ.get("BRIEFCAST_API_URL", DEFAULT_API_URL).rstrip("/")
    body = {"inputs": inputs, "mode": mode, "minutes": minutes, "focus": focus, "project": project}
    if voices := _voices(voices):
        body["voices"] = voices  # left out otherwise, so older servers see the same request
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(
        base_url=url, headers=headers, timeout=60, transport=_transport
    ) as api:
        try:
            job = _json(await api.post("/v1/briefings", json=body))
            feed = _json(await api.get("/v1/feed"))
        except httpx.TransportError:
            raise ToolError("Couldn't reach Briefcast. Please try again in a minute.") from None

        started, step = time.monotonic(), 0
        while job["status"] not in ("done", "failed"):
            if time.monotonic() - started > WAIT_SECONDS:
                return BriefingResult(
                    status="still_working",
                    message="Briefcast is still working on this. It will appear in your "
                    "feed when it's ready, so there's no need to try again.",
                    project=project,
                    feed_url=feed["feed_url"],
                    setup_url=feed["setup_url"],
                )
            await asyncio.sleep(POLL_SECONDS)
            try:
                job = _json(await api.get(f"/v1/briefings/{job['id']}"))
            except httpx.TransportError:
                continue  # a brief network or server hiccup: the job is still running
            step += 1  # MCP progress values must keep rising
            await ctx.report_progress(step, None, f"Briefcast: {job['status']}...")

    if job["status"] == "failed":
        raise ToolError(f"The episode failed: {job['error']}")
    return BriefingResult(
        status="done",
        message="The episode is ready in your private feed.",
        title=job["title"],
        summary=_summary(job["script"]),
        duration_seconds=job["duration_seconds"],
        project=project,
        needs_you=(job["script"].get("needs_you") or None),
        feed_url=feed["feed_url"],
        setup_url=feed["setup_url"],
    )


# --- Tools -------------------------------------------------------------------

Focus = Annotated[
    str | None,
    Field(description="Optional angle to emphasise, e.g. 'what still needs fixing'."),
]
Project = Annotated[
    str | None,
    Field(description="Optional project name. Leave it out to use the current git repo or folder."),
]
Voices = Annotated[
    Literal[1, 2] | None,
    Field(
        description="1 = one voice: a single narrator, no back-and-forth. 2 = two hosts. "
        "Use 1 when the user asks for 'one voice', 'a narrator' or 'no back-and-forth', 2 "
        "when they ask for two hosts. Leave it out otherwise (BRIEFCAST_VOICES, else 2)."
    ),
]


@mcp.tool(
    title="Create an audio briefing",
    description=(
        "Turn text and/or web pages into a short podcast episode where two hosts discuss "
        "the material (or one narrator explains it, with voices=1) and cite their sources. Use this when the user asks for an audio "
        "briefing or podcast about articles, notes, or URLs. Pass the content itself as "
        "text (this tool can't read local files) or http(s) URLs. mode='two_host' is a "
        "general briefing; mode='agent_recap' explains an AI agent's run log (for that, "
        "recap_agent_run is simpler). Uses one of the user's episodes. If status is "
        "'still_working', don't retry: the episode will appear in the feed."
    ),
)
async def create_briefing(
    inputs: Annotated[
        list[str],
        Field(min_length=1, description="Sources: each is plain text or an http(s) URL."),
    ],
    ctx: Context,
    mode: Annotated[
        Literal["two_host", "agent_recap"],
        Field(description="'two_host' for a general briefing, 'agent_recap' for an agent log."),
    ] = "agent_recap",
    minutes: Annotated[
        int,
        Field(
            ge=1, le=MAX_MINUTES, description="Target length. Free keys can use up to 5 minutes."
        ),
    ] = 3,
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
        "Turn what an AI agent just did into a ~3-minute podcast episode: one host walks "
        "through the goal, the steps, what worked and what failed, a skeptical co-host "
        "reviews it (or, with voices=1, one narrator explains it plainly), and it ends on "
        "a short 'what needs you' line, also returned as needs_you. Use this when the user "
        "says something like 'recap this session as a podcast'. Pass the run log or a "
        "detailed written account of your work as log_text. Leave out secrets such as API "
        "keys and passwords. Uses one of the user's episodes. If status is 'still_working', "
        "don't retry: the episode will appear in the feed."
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
    mcp.run("stdio")
