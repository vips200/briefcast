# Briefcast

An API that turns text, URLs, or agent logs into a short two-host podcast-style
audio briefing (mp3) that cites its sources.

**Status:** Stages 1–2 done: script writing (`script.py`) and audio (`audio.py`),
both CLI only. The API has only `GET /health` so far. Not built yet: URL/log
ingest, SQLite storage, API endpoints.

## How it will work (planned pipeline)

1. **Ingest**: accept raw text, a URL (fetched and reduced to readable text), or agent logs.
2. **Script** ✅: Gemini writes a short two-host dialogue, with each claim tied to a source.
3. **Audio** ✅: Gemini multi-speaker TTS voices both hosts (chunked if the script is long).
4. **Cleanup** ✅: ffmpeg trims silence, normalizes loudness and encodes the result to mp3.
5. **Store**: SQLite records each briefing (inputs, script, sources, audio path).

## Gemini models and API

- Text: `gemini-3.6-flash` (default for now, see below).
- TTS: `gemini-3.8-flash-tts`, falling back automatically to
  `gemini-3.8-flash-lite-tts` if it's overloaded. Multi-speaker, up to 2 prebuilt
  voices per request, returns 24 kHz mono 16-bit WAV (base64 in
  `interaction.output_audio.data`).
- Defaults live in `config.py` and can be overridden in `.env`. Checked against
  https://ai.google.dev/gemini-api/docs/models and `/speech-generation` in Oct 2026.
- We use the SDK's newer `client.interactions.create(...)` API (what Google's docs
  now show), not `generate_content`. Structured JSON output goes through
  `response_format={"type": "text", "mime_type": "application/json", "schema": ...}`,
  and the reply text is in `interaction.output_text`.
- `gemini.py` holds the shared call helpers. `with_retries` retries 429/500/503
  with backoff (2s, 4s, 8s), and each request has a 300s timeout.
  `with_fallback(models, call)` moves to the next model when one is overloaded
  (still busy after retries, or timed out). TTS uses it; scripts don't yet.
- `gemini-3.8-flash` is the docs-recommended text model and the planned upgrade,
  but on 2026-10-27 it was overloaded (even tiny requests timed out) while
  `gemini-3.6-flash` answered in seconds. So 3.6 is the default. To try 3.8, set
  `SCRIPT_MODEL=gemini-3.8-flash` in `.env`.

## Script format (Stage 1)

`write_script(sources, minutes=5, mode="two_host", focus=None)` returns:

```json
{"title": "...",
 "turns": [{"speaker": "Host A", "text": "..."}],
 "citations": [{"claim": "...", "source_index": 1}]}
```

- `source_index` is **1-based** (Source 1 = `sources[0]`), matching how the
  prompt labels sources and how the hosts say them out loud.
- Host A is curious and energetic; Host B is skeptical and detail-oriented. They
  disagree and interrupt each other (an interrupted turn ends with `--`).
- Target length is 150 spoken words per minute.
- Only `mode="two_host"` exists so far.

## Audio (Stage 2)

`render_audio(script, out_path)` returns `{"path": str, "duration_seconds": float}`.

- Voices: Host A = `Puck` (upbeat), Host B = `Kore` (firm). Change them with
  `HOST_A_VOICE` / `HOST_B_VOICE` in `.env`.
- Turns are grouped into chunks of at most 450 words (`MAX_WORDS_PER_CHUNK`),
  split only between turns. Google doesn't publish a TTS length limit, so this
  is a conservative guess. Each chunk is one TTS request, and the WAVs are joined
  with Python's `wave` module.
- ffmpeg: trim leading/trailing silence below -50 dB (keeping 0.15s), apply
  `loudnorm` at -16 LUFS, then encode a 44.1 kHz mono VBR mp3. One-pass loudnorm
  lands close to the target, not exactly on it (measured -16.8 LUFS).
- TTS speaks a bit faster than 150 wpm: a 3-minute script (~430 words) came
  out at about 2:30.
- `briefcast audio` writes `output/<input-name>-<timestamp>.mp3`, plus a `.json`
  file with the script and citations.

## Stack

- Python 3.11, managed with **uv** (dependencies, virtualenv, running commands)
- **FastAPI** + **uvicorn** for the HTTP API
- **google-genai** SDK for Gemini script writing and multi-speaker TTS
- **ffmpeg** (system binary, not a Python package) for audio cleanup
- **SQLite** (Python's built-in `sqlite3`) for storage
- **pydantic-settings** for typed config from `.env`
- Dev: **pytest** for tests, **ruff** for lint/format, **httpx** (needed by FastAPI's TestClient)

## Folder layout

```
briefcast/
├── CLAUDE.md            # this file: project guide, keep it updated
├── pyproject.toml       # dependencies and tool config (edit deps via `uv add`)
├── uv.lock              # exact pinned versions, commit it
├── .python-version      # tells uv to use Python 3.11
├── .env.example         # template for .env (copy it, add your key)
├── src/briefcast/
│   ├── __init__.py      # package version
│   ├── config.py        # Settings class, reads .env
│   ├── cli.py           # `briefcast` command (serve, script, audio)
│   ├── gemini.py        # shared Gemini client, retries, timeout, model fallback
│   ├── main.py          # FastAPI app
│   ├── script.py        # Stage 1: sources -> two-host script via Gemini
│   └── audio.py         # Stage 2: script -> mp3 via Gemini TTS + ffmpeg
├── samples/             # example inputs for trying things out
│   └── heat_pumps.txt
├── tests/               # offline tests (they never call Gemini)
├── output/              # generated mp3s + script JSON (gitignored, created at runtime)
└── data/                # SQLite database file (gitignored, created at runtime)
```

We use the `src/` layout so tests import the installed package rather than
whatever happens to be in the current folder. This catches packaging mistakes early.

## Setup

```bash
brew install uv ffmpeg   # one-time, macOS
uv sync                  # creates .venv and installs everything from uv.lock
cp .env.example .env     # then put your GEMINI_API_KEY in .env
```

## Running

```bash
uv run briefcast serve                                # dev server at http://127.0.0.1:8000
uv run briefcast script samples/heat_pumps.txt --minutes 3   # print a script
uv run briefcast script FILE --focus "costs" --json  # optional angle, raw JSON output
uv run briefcast audio samples/heat_pumps.txt --minutes 3    # script + mp3 into output/
uv run pytest            # run tests
uv run ruff check .      # lint
uv run ruff format .     # auto-format
```

Interactive API docs (generated by FastAPI) are at http://127.0.0.1:8000/docs.

Input files for `script` and `audio` can hold several sources: separate them with a line
containing only `---`.

## Conventions

- Keep it simple and readable. Prefer plain functions and the standard library
  over extra dependencies and abstractions.
- Add a short comment wherever a choice isn't obvious (the project owner is a
  beginner-intermediate builder).
- All settings go through `briefcast.config.settings`. Never read `os.environ` directly.
- Add dependencies with `uv add <pkg>` (or `uv add --dev <pkg>`), not pip.
- Secrets live only in `.env`, which is gitignored. Never print or log the API key.
- Tests must not call Gemini. Test prompt building and validation offline, and
  fake `audio.synthesize_chunk` with generated WAVs. Tests may run local ffmpeg.
- Keep this file updated when the stack, layout, or run commands change.
