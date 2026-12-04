"""Command-line interface: `uv run briefcast <command>`.

Commands:
    serve [--reload] [--host H] [--port P]   start the API server (default 127.0.0.1:8000)
    mcp                          run the MCP server over stdio (for AI agents)
    script INPUT... [options]    write a script and print it
    audio INPUT... [options]     write a script, then render it to an mp3 in output/

Each INPUT can be a file (.txt, .md, .json, .log), a URL, or plain text in
quotes. Mix as many as you like.

We use argparse (built into Python) to avoid adding a CLI dependency.
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx

from briefcast.config import settings
from briefcast.gemini import TimeLimitExceeded, run_with_time_limit, track_usage, usage_summary
from briefcast.script import MODES, write_script
from briefcast.sources import is_file, is_url, load_sources


def print_script(script: dict) -> None:
    print(f"# {script['title']}\n")
    for turn in script["turns"]:
        print(f"{turn['speaker']}: {turn['text']}\n")
    words = sum(len(t["text"].split()) for t in script["turns"])
    print(f"({words} words, about {words / 150:.1f} min)\n")
    if script.get("needs_you"):
        print(f"What needs you: {script['needs_you']}\n")
    print("Citations:")
    for c in script["citations"]:
        print(f"  [Source {c['source_index']}] {c['claim']}")


def progress(message: str, started: float) -> None:
    """Print a progress line with seconds since the run started (to stderr)."""
    print(f"[{time.monotonic() - started:5.0f}s] {message}", file=sys.stderr, flush=True)


def run_limited(fn, args: argparse.Namespace) -> None:
    """Run a command under the overall time limit, so a run can never hang."""
    limit = settings.run_time_limit_seconds
    try:
        run_with_time_limit(limit, fn, args, time.monotonic())
    except TimeLimitExceeded as e:
        sys.exit(f"Error: {e} The last progress line shows which step was stuck.")


def load_or_exit(inputs: list[str]) -> list[str]:
    """Load sources, turning common problems into a short message instead of a traceback."""
    try:
        sources = load_sources(inputs)
    except (FileNotFoundError, ValueError, httpx.HTTPError) as e:
        sys.exit(f"Error loading sources: {e}")
    return sources


def output_stem(first_input: str) -> str:
    """Pick a readable file name from the first input, plus a timestamp.

    The timestamp means runs never overwrite each other.
    """
    if is_url(first_input):
        name = urlparse(first_input).netloc
    elif is_file(first_input):
        name = Path(first_input).stem
    else:
        name = "text"
    # Keep only characters that are safe in file names everywhere.
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "briefing"
    return f"{name}-{datetime.now():%Y%m%d-%H%M%S}"


def cmd_script(args: argparse.Namespace) -> None:
    run_limited(_script, args)


def _script(args: argparse.Namespace, started: float) -> None:
    progress("Loading sources...", started)
    sources = load_or_exit(args.inputs)
    progress(f"Loaded {len(sources)} source(s). Writing script ({args.mode})...", started)
    script = write_script(
        sources, minutes=args.minutes, mode=args.mode, focus=args.focus, voices=args.voices
    )
    progress("Script done.", started)
    if args.json:
        print(json.dumps(script, indent=2, ensure_ascii=False))
    else:
        print_script(script)


def cmd_audio(args: argparse.Namespace) -> None:
    run_limited(_audio, args)


def _audio(args: argparse.Namespace, started: float) -> None:
    # Imported here so `script` works even if audio-only setup (ffmpeg) is missing.
    from briefcast.audio import render_audio

    progress("Loading sources...", started)
    sources = load_or_exit(args.inputs)
    progress(f"Loaded {len(sources)} source(s). Writing script ({args.mode})...", started)
    # Collect the token usage of both Gemini steps, printed as a total below.
    with track_usage() as usage:
        script = write_script(
            sources, minutes=args.minutes, mode=args.mode, focus=args.focus, voices=args.voices
        )

        mp3_path = settings.output_dir / f"{output_stem(args.inputs[0])}.mp3"

        # Save the script (with citations) next to the mp3 so you can check sources.
        settings.output_dir.mkdir(parents=True, exist_ok=True)
        json_path = mp3_path.with_suffix(".json")
        json_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

        progress(f"Script done. Rendering audio for {len(script['turns'])} turns...", started)
        result = render_audio(script, str(mp3_path))
    progress("Audio done.", started)
    progress(f"Gemini usage: {usage_summary(usage)}", started)
    minutes, seconds = divmod(round(result["duration_seconds"]), 60)
    print(f"Title:    {script['title']}")
    if script.get("needs_you"):
        print(f"Needs you: {script['needs_you']}")
    print(f"Audio:    {result['path']}")
    print(f"Duration: {minutes}:{seconds:02d} ({result['duration_seconds']}s)")
    print(f"Script:   {json_path}")


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    # No auto-reload by default: a reload restarts the server, which would
    # mark any running job as failed. Use --reload while editing code.
    uvicorn.run("briefcast.main:app", host=args.host, port=args.port, reload=args.reload)


def cmd_mcp(args: argparse.Namespace) -> None:
    # Imported here so other commands don't load the MCP SDK.
    from briefcast.mcp_server import main as run_mcp_server

    run_mcp_server()


def add_briefing_options(parser: argparse.ArgumentParser) -> None:
    """Options shared by `script` and `audio`."""
    parser.add_argument(
        "inputs",
        nargs="+",  # one or more
        metavar="INPUT",
        help="file (.txt .md .json .log), URL, or quoted text; in .txt/.md files, "
        "a line with only '---' separates sources",
    )
    parser.add_argument("--minutes", type=int, default=5, help="target length (default 5)")
    parser.add_argument("--mode", choices=MODES, default="two_host", help="default two_host")
    parser.add_argument("--focus", help="optional angle to emphasise")
    parser.add_argument(
        "--voices",
        type=int,
        choices=[1, 2],
        default=settings.default_voices,
        help="2 = two hosts talking, 1 = a single narrator (default from DEFAULT_VOICES, 2)",
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="briefcast")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="start the API dev server")
    p_serve.add_argument("--reload", action="store_true", help="restart when code changes")
    # 127.0.0.1 means only this computer can connect. A self-hosted server that
    # your phone's podcast app should reach needs e.g. --host 0.0.0.0 (and
    # PUBLIC_BASE_URL set to the address the phone uses).
    p_serve.add_argument("--host", default="127.0.0.1", help="address to listen on")
    p_serve.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    p_serve.set_defaults(func=cmd_serve)

    p_mcp = sub.add_parser("mcp", help="run the MCP server over stdio (for AI agents)")
    p_mcp.set_defaults(func=cmd_mcp)

    p_script = sub.add_parser("script", help="write a script and print it")
    add_briefing_options(p_script)
    p_script.add_argument("--json", action="store_true", help="print raw JSON instead")
    p_script.set_defaults(func=cmd_script)

    p_audio = sub.add_parser("audio", help="write a script and render it to an mp3")
    add_briefing_options(p_audio)
    p_audio.set_defaults(func=cmd_audio)

    args = parser.parse_args()
    args.func(args)
