"""Stage 1: turn source texts into a two-host podcast script with Gemini.

The main entry point is write_script(). It returns a plain dict like:

    {
        "title": "...",
        "turns": [{"speaker": "Host A", "text": "..."}, ...],
        "citations": [{"claim": "...", "source_index": 1}, ...],
    }

source_index is 1-based ("Source 1" is sources[0]) because that's how the
sources are labelled in the prompt, and how the hosts say them out loud.
"""

import sys
import time
from typing import Literal

from google import genai
from pydantic import BaseModel, Field

from briefcast.config import settings

# Average speaking pace for conversational audio. Used to size the script.
WORDS_PER_MINUTE = 150


# --- Output shape ------------------------------------------------------------
# These Pydantic models do two jobs: we send their JSON Schema to Gemini so it
# returns exactly this shape (structured output), and we use them to validate
# the reply, since the API doesn't enforce every schema rule itself.


class Turn(BaseModel):
    speaker: Literal["Host A", "Host B"]
    text: str = Field(description="What this host says, written to be spoken aloud.")


class Citation(BaseModel):
    claim: str = Field(description="A factual claim made in the script.")
    source_index: int = Field(description="1-based number of the source that supports it.")


class Script(BaseModel):
    title: str = Field(description="A short, catchy episode title.")
    turns: list[Turn]
    citations: list[Citation]


# --- Prompt ------------------------------------------------------------------

SYSTEM_INSTRUCTION = """\
You write scripts for a short two-host audio briefing.

The hosts:
- Host A: curious and energetic. Asks the questions a smart listener would ask,
  reaches for analogies, and gets excited about implications.
- Host B: dry, skeptical, detail-oriented. Checks claims, points out caveats and
  what the sources don't say, and isn't afraid to disagree.

Make it a real conversation, not two people agreeing:
- The hosts sometimes disagree, push back, or interrupt each other. Show an
  interruption by ending a turn mid-thought with "--" and having the other host
  jump in.
- Vary turn length: some quick one-liners, some longer explanations.
- Refer to sources out loud, naturally, by their number or by what they are,
  e.g. "according to the second link...", "the first source says...".

Accuracy rules (most important):
- Use ONLY facts found in the provided sources. Never invent facts, numbers,
  names, dates, or quotes. Opinions and reactions are fine; new facts are not.
- If the sources don't cover something, the hosts can say so.
- For every factual claim, add an entry to "citations" with the number of the
  source that supports it.

Write for the ear: plain spoken language, no markdown, no bullet points,
no stage directions, no sound effects.
"""


def _build_prompt(sources: list[str], minutes: int, focus: str | None) -> str:
    target_words = minutes * WORDS_PER_MINUTE
    length = f"{minutes} minute(s) at {WORDS_PER_MINUTE} words per minute"
    # Models tend to run short, so we state the target firmly.
    parts = [
        f"Write a script of about {target_words} spoken words in total ({length}).",
        f"Stay within 10% of {target_words} words; don't stop early.",
    ]
    if focus:
        parts.append(f"Focus especially on: {focus}")
    for i, source in enumerate(sources, start=1):
        parts.append(f"=== Source {i} ===\n{source.strip()}")
    return "\n\n".join(parts)


# --- Retries -----------------------------------------------------------------

# HTTP codes that usually mean "busy, try again soon": rate limited (429) or
# server overloaded (500/503). Anything else (bad key, bad request) fails fast.
RETRYABLE_STATUS = {429, 500, 503}

# Long scripts can take a minute or two to generate, so be generous.
REQUEST_TIMEOUT = 300


def _with_retries(call, attempts: int = 4):
    """Run call(), retrying with exponential backoff (2s, 4s, 8s) on busy errors."""
    for attempt in range(attempts):
        try:
            return call()
        except Exception as e:
            # The SDK's error classes aren't all public, so we check the
            # status code attribute instead of the exception type.
            status = getattr(e, "status_code", None)
            if status not in RETRYABLE_STATUS or attempt == attempts - 1:
                raise
            wait = 2 ** (attempt + 1)
            print(f"Gemini busy (HTTP {status}), retrying in {wait}s...", file=sys.stderr)
            time.sleep(wait)


# --- Main function -----------------------------------------------------------


def write_script(
    sources: list[str],
    minutes: int = 5,
    mode: str = "two_host",
    focus: str | None = None,
) -> dict:
    """Ask Gemini for a two-host script based only on `sources`."""
    if mode != "two_host":
        raise ValueError(f"Unsupported mode {mode!r}; only 'two_host' exists so far.")
    if not sources or not any(s.strip() for s in sources):
        raise ValueError("Need at least one non-empty source.")
    if minutes < 1:
        raise ValueError("minutes must be at least 1.")
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it to your .env file.")

    client = genai.Client(api_key=settings.gemini_api_key)
    interaction = _with_retries(
        lambda: client.interactions.create(
            model=settings.script_model,
            system_instruction=SYSTEM_INSTRUCTION,
            input=_build_prompt(sources, minutes, focus),
            # Structured output: Gemini must reply with JSON matching our schema.
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": Script.model_json_schema(),
            },
            # Seconds. Without this a stuck request can hang forever.
            timeout=REQUEST_TIMEOUT,
        )
    )

    # Validate the reply against our models. This raises a clear error if
    # Gemini returned something malformed.
    script = Script.model_validate_json(interaction.output_text)

    # The schema can't express "source_index must be between 1 and N", so we
    # drop any citation that points at a source that doesn't exist.
    script.citations = [c for c in script.citations if 1 <= c.source_index <= len(sources)]

    return script.model_dump()
