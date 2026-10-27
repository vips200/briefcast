"""Command-line interface: `uv run briefcast <command>`.

Commands:
    serve                    start the API dev server
    script FILE [--minutes]  write a script from a text file and print it

We use argparse (built into Python) to avoid adding a CLI dependency.
"""

import argparse
import json
import sys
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


def cmd_script(args: argparse.Namespace) -> None:
    # Imported here so `briefcast serve` doesn't need to load the Gemini SDK.
    from briefcast.script import write_script

    path = Path(args.file)
    if not path.is_file():
        sys.exit(f"File not found: {path}")
    sources = split_sources(path.read_text(encoding="utf-8"))
    script = write_script(sources, minutes=args.minutes, focus=args.focus)
    if args.json:
        print(json.dumps(script, indent=2, ensure_ascii=False))
    else:
        print_script(script)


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

    args = parser.parse_args()
    args.func(args)
