"""Command-line interface: `uv run briefcast <command>`.

Commands:
    serve                    start the API dev server
    script FILE [--minutes]  write a script from a text file and print it
    audio FILE [--minutes]   write a script, then render it to an mp3 in output/

We use argparse (built into Python) to avoid adding a CLI dependency.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

# A line containing only this separates multiple sources inside one input file.
SOURCE_SEPARATOR = "---"


def split_sources(text: str) -> list[str]:
    """Split file contents into sources on lines that are exactly '---'."""
    sources, current = [], []
    for line in text.splitlines():
        if line.strip() == SOURCE_SEPARATOR:
            sources.append("\n".join(current))
            current = []
        else:
            current.append(line)
    sources.append("\n".join(current))
    return [s.strip() for s in sources if s.strip()]


def print_script(script: dict) -> None:
    print(f"# {script['title']}\n")
    for turn in script["turns"]:
        print(f"{turn['speaker']}: {turn['text']}\n")
    words = sum(len(t["text"].split()) for t in script["turns"])
    print(f"({words} words, about {words / 150:.1f} min)\n")
    print("Citations:")
    for c in script["citations"]:
        print(f"  [Source {c['source_index']}] {c['claim']}")


def read_sources(file: str) -> list[str]:
    path = Path(file)
    if not path.is_file():
        sys.exit(f"File not found: {path}")
    return split_sources(path.read_text(encoding="utf-8"))


def cmd_script(args: argparse.Namespace) -> None:
    # Imported here so `briefcast serve` doesn't need to load the Gemini SDK.
    from briefcast.script import write_script

    script = write_script(read_sources(args.file), minutes=args.minutes, focus=args.focus)
    if args.json:
        print(json.dumps(script, indent=2, ensure_ascii=False))
    else:
        print_script(script)


def cmd_audio(args: argparse.Namespace) -> None:
    from briefcast.audio import render_audio
    from briefcast.config import settings
    from briefcast.script import write_script

    sources = read_sources(args.file)
    print("Writing script...", file=sys.stderr)
    script = write_script(sources, minutes=args.minutes, focus=args.focus)

    # Name outputs after the input file plus a timestamp, so runs never overwrite.
    stem = f"{Path(args.file).stem}-{datetime.now():%Y%m%d-%H%M%S}"
    mp3_path = settings.output_dir / f"{stem}.mp3"

    # Save the script (with citations) next to the mp3 so you can check sources.
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = mp3_path.with_suffix(".json")
    json_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"Rendering audio for {len(script['turns'])} turns...", file=sys.stderr)
    result = render_audio(script, str(mp3_path))
    minutes, seconds = divmod(round(result["duration_seconds"]), 60)
    print(f"Title:    {script['title']}")
    print(f"Audio:    {result['path']}")
    print(f"Duration: {minutes}:{seconds:02d} ({result['duration_seconds']}s)")
    print(f"Script:   {json_path}")


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run("briefcast.main:app", reload=True)


def main() -> None:
    parser = argparse.ArgumentParser(prog="briefcast")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="start the API dev server")
    p_serve.set_defaults(func=cmd_serve)

    p_script = sub.add_parser("script", help="write a two-host script from a text file")
    p_script.add_argument(
        "file", help=f"text file; separate multiple sources with a '{SOURCE_SEPARATOR}' line"
    )
    p_script.add_argument("--minutes", type=int, default=5, help="target length (default 5)")
    p_script.add_argument("--focus", help="optional angle to emphasise")
    p_script.add_argument("--json", action="store_true", help="print raw JSON instead")
    p_script.set_defaults(func=cmd_script)

    p_audio = sub.add_parser("audio", help="write a script and render it to an mp3")
    p_audio.add_argument("file", help="text file, same format as for `script`")
    p_audio.add_argument("--minutes", type=int, default=5, help="target length (default 5)")
    p_audio.add_argument("--focus", help="optional angle to emphasise")
    p_audio.set_defaults(func=cmd_audio)

    args = parser.parse_args()
    args.func(args)
