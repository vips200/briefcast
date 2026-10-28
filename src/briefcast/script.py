"""Stage 1: turn source texts into a two-host podcast script with Gemini.

Modes: "two_host" (a general briefing) and "agent_recap" (explains an AI
agent's run log: what it did, what worked, what failed, what needs a human).

The main entry point is write_script(). It returns a plain dict like:

    {
        "title": "...",
        "summary": "2-3 sentences on what the episode covers",
        "turns": [{"speaker": "Host A", "text": "..."}, ...],
        "citations": [{"claim": "...", "source_index": 1}, ...],
    }

source_index is 1-based ("Source 1" is sources[0]) because that's how the
sources are labelled in the prompt, and how the hosts say them out loud.

With project="..." (set by the MCP server for briefings from Claude Code), the
hosts name the project in the first sentence, the title starts with
"<project> — ", and the dict gets a "project" key (used in show notes).
"""

import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from briefcast.config import settings
from briefcast.gemini import REQUEST_TIMEOUT, get_client, with_fallback

# Average speaking pace for conversational audio. Used to size the script.
WORDS_PER_MINUTE = 150

# Longest project name we keep (longer ones are cut), so titles stay readable.
MAX_PROJECT_CHARS = 60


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
    # Listing summary as required puts it in the schema Gemini must follow,
    # while the default still lets older saved scripts (without one) load.
    model_config = ConfigDict(
        json_schema_extra={"required": ["title", "summary", "key_points", "turns", "citations"]}
    )

    title: str = Field(description="A short, catchy episode title.")
    summary: str = Field(
        default="",
        description="2-3 plain-text sentences saying what the episode covers, "
        "for someone deciding whether to listen.",
    )
    # For the podcast show notes. Written in the same call as the script, so
    # show notes never cost an extra Gemini request.
    key_points: list[str] = Field(
        default=[],
        description="3-5 short plain-text takeaways from the episode, each one sentence, "
        "using only facts from the sources.",
    )
    turns: list[Turn]
    citations: list[Citation]


# --- Prompt ------------------------------------------------------------------

# The system instruction is built from a part that depends on the mode (who
# the hosts are and what the episode is about) plus rules shared by all modes.

TWO_HOST_INTRO = """\
You write scripts for a short two-host audio briefing.

The hosts:
- Host A: curious and energetic. Asks the questions a smart listener would ask,
  reaches for analogies, and gets excited about implications.
- Host B: dry, skeptical, detail-oriented. Checks claims, points out caveats and
  what the sources don't say, and isn't afraid to disagree.
"""

AGENT_RECAP_INTRO = """\
You write scripts for a short two-host audio recap of an AI agent's work
session. The sources are the agent's run log (and possibly related notes).
The listener is the person who asked the agent to do the work. They haven't
read the log and want to know, quickly, how it went.

The hosts:
- Host A: the guide. Walks through what the agent set out to do and what it
  did, in order, in plain language.
- Host B: the reviewer. Skeptical and practical. Asks "did that actually
  work?", flags risks, and keeps track of what still needs a human.

Cover, in roughly this order:
1. The goal: what the agent was asked to do.
2. What it did, step by step, at a high level.
3. What worked, with evidence from the log (tests passing, files created).
4. What failed or was skipped, and why, if the log says.
5. What needs the listener's attention: decisions, approvals, credentials,
   risky changes, anything left unfinished. Make this the last topic before
   the sign-off, clear enough that someone could act on it after one listen.

Translate, don't recite:
- Never read code, shell commands, stack traces, file paths, hashes, or raw
  error messages out loud. Describe them in plain words instead, e.g.
  "a test for the login page failed because the database wasn't running"
  rather than reading the traceback.
- Short, sayable names are fine ("the config file", "the payments test").
- Round numbers sensibly ("about two minutes", "twelve of fourteen tests").
"""

SHARED_RULES = """\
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

End every episode with a short, natural sign-off in the last two turns:
- Second-to-last turn: one host gives a one-sentence takeaway.
- Last turn: the other host says a brief goodbye, e.g. "That's your Briefcast."
- The two sign-off turns together stay under 25 words.
- The sign-off adds no new facts; it only sums up what was already said.
"""

SYSTEM_INSTRUCTIONS = {
    "two_host": TWO_HOST_INTRO + "\n" + SHARED_RULES,
    "agent_recap": AGENT_RECAP_INTRO + "\n" + SHARED_RULES,
}
MODES = list(SYSTEM_INSTRUCTIONS)


def _build_prompt(
    sources: list[str], minutes: int, focus: str | None, project: str | None = None
) -> str:
    target_words = minutes * WORDS_PER_MINUTE
    length = f"{minutes} minute(s) at {WORDS_PER_MINUTE} words per minute"
    # Models tend to run short, so we state the target firmly.
    parts = [
        f"Write a script of about {target_words} spoken words in total ({length}).",
        f"Stay within 10% of {target_words} words; don't stop early.",
    ]
    if focus:
        parts.append(f"Focus especially on: {focus}")
    if project:
        parts.append(
            f'This episode is about the project "{project}". Host A says the project '
            f'name "{project}" in the very first sentence of the episode. Leave the '
            "project name out of the title: it is added to the title automatically."
        )
    for i, source in enumerate(sources, start=1):
        parts.append(f"=== Source {i} ===\n{source.strip()}")
    return "\n\n".join(parts)


def summary_of(script: dict) -> str:
    """The script's own summary, or a stand-in built from its first claims."""
    if script.get("summary", "").strip():
        return script["summary"].strip()
    claims = [c["claim"] for c in script.get("citations", [])[:2]]
    return " ".join(claims) or script["title"]


def key_points_of(script: dict) -> list[str]:
    """3-5 key points for show notes: the script's own, or else its first claims.

    Older scripts (and ones where Gemini left the list empty) fall back to the
    citation claims, which are facts the hosts actually said.
    """
    points = [p.strip() for p in script.get("key_points") or [] if p.strip()]
    if len(points) < 3:
        points = list(dict.fromkeys(c["claim"].strip() for c in script.get("citations", [])))
    return points[:5]


# --- Project name ------------------------------------------------------------


def clean_project(raw: str | None) -> str | None:
    """A tidy project name, or None if there's nothing usable.

    Turns tabs and newlines into spaces, drops other invisible characters,
    squeezes runs of spaces, and cuts it to MAX_PROJECT_CHARS.
    """
    if not raw:
        return None
    spaced = " ".join(raw.split())  # any whitespace (tab, newline...) -> one space
    visible = "".join(c for c in spaced if not unicodedata.category(c).startswith("C"))
    name = " ".join(visible.split())[:MAX_PROJECT_CHARS].strip()
    return name or None


def apply_project(script: dict, project: str | None) -> dict:
    """Make sure the script names the project, without trusting Gemini to.

    - The title becomes "<project> — <title>" (unless it already starts so).
    - If the first sentence doesn't mention the project, a short intro is
      put in front of it.
    - script["project"] is set, for the show notes.
    """
    if not project:
        return script
    prefix = f"{project} — "
    if not script["title"].startswith(prefix):
        script["title"] = prefix + script["title"]
    if script["turns"]:
        first = script["turns"][0]
        # The first sentence ends at the first . ! or ? followed by a space.
        first_sentence = re.split(r"(?<=[.!?])\s", first["text"].strip(), maxsplit=1)[0]
        if project.lower() not in first_sentence.lower():
            first["text"] = f"Today we're talking about {project}. {first['text']}"
    script["project"] = project
    return script


# --- Main function -----------------------------------------------------------


def write_script(
    sources: list[str],
    minutes: int = 5,
    mode: str = "two_host",
    focus: str | None = None,
    project: str | None = None,
) -> dict:
    """Ask Gemini for a two-host script based only on `sources`.

    mode is "two_host" or "agent_recap" (see SYSTEM_INSTRUCTIONS). project,
    if given, is named in the first sentence and the title (apply_project).
    """
    if mode not in SYSTEM_INSTRUCTIONS:
        raise ValueError(f"Unknown mode {mode!r}; choose one of {', '.join(MODES)}.")
    if not sources or not any(s.strip() for s in sources):
        raise ValueError("Need at least one non-empty source.")
    if minutes < 1:
        raise ValueError("minutes must be at least 1.")

    client = get_client()
    interaction = with_fallback(
        [settings.script_model, settings.script_fallback_model],
        lambda model: client.interactions.create(
            model=model,
            system_instruction=SYSTEM_INSTRUCTIONS[mode],
            input=_build_prompt(sources, minutes, focus, project),
            # Structured output: Gemini must reply with JSON matching our schema.
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": Script.model_json_schema(),
            },
            timeout=REQUEST_TIMEOUT,
        ),
    )

    # Validate the reply against our models. This raises a clear error if
    # Gemini returned something malformed.
    script = Script.model_validate_json(interaction.output_text)

    # The schema can't express "source_index must be between 1 and N", so we
    # drop any citation that points at a source that doesn't exist.
    script.citations = [c for c in script.citations if 1 <= c.source_index <= len(sources)]

    return apply_project(script.model_dump(), project)
