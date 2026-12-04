"""Stage 1: turn source texts into a podcast script with Gemini.

Modes: "two_host" (a general briefing) and "agent_recap" (explains an AI
agent's run log: what it did, what worked, what failed, what needs you).
Voices: 2 (two hosts talking, the default) or 1 (a single narrator).

The main entry point is write_script(). It returns a plain dict like:

    {
        "title": "...",
        "summary": "2-3 sentences on what the episode covers",
        "key_points": ["...", ...],
        "needs_you": "One thing needs you: ...",   # agent_recap only, else ""
        "turns": [{"speaker": "Host A", "text": "..."}, ...],  # or "Narrator"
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

# How many voices read an episode: 2 = two hosts talking (the default),
# 1 = a single narrator, no back-and-forth.
VOICES = (1, 2)
NARRATOR = "Narrator"


class Turn(BaseModel):
    speaker: Literal["Host A", "Host B"]
    text: str = Field(description="What this host says, written to be spoken aloud.")


class NarratorTurn(BaseModel):
    # A one-value Literal becomes "const" in JSON Schema; we also give an
    # "enum", which Gemini's structured output is documented to support.
    speaker: Literal["Narrator"] = Field(json_schema_extra={"enum": ["Narrator"]})
    text: str = Field(description="One short paragraph the narrator reads, written for the ear.")


class Citation(BaseModel):
    claim: str = Field(description="A factual claim made in the script.")
    source_index: int = Field(description="1-based number of the source that supports it.")


class Script(BaseModel):
    # Listing summary as required puts it in the schema Gemini must follow,
    # while the default still lets older saved scripts (without one) load.
    model_config = ConfigDict(
        json_schema_extra={
            "required": ["title", "summary", "key_points", "needs_you", "turns", "citations"]
        }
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
    # The closing "what needs you" line of an agent recap, word for word, so
    # it can also go at the top of the show notes (what you see on a phone).
    needs_you: str = Field(
        default="",
        description='Agent recaps only: the closing "what needs you" sentence, exactly as '
        "spoken. Empty string for other episodes.",
    )
    turns: list[Turn]
    citations: list[Citation]


class NarratorScript(Script):
    """Same shape, but every turn is read by the single narrator."""

    turns: list[NarratorTurn]


# --- Prompt ------------------------------------------------------------------

# The system instruction is put together from parts (see system_instruction):
# an intro for the mode and voice count (who is speaking, what the episode is
# about), the speaking style for one or two voices, the accuracy and
# write-for-the-ear rules every episode shares, and how the episode ends.

TWO_HOST_INTRO = """\
You write scripts for a short two-host audio briefing.

The hosts:
- Host A: curious and energetic. Asks the questions a smart listener would ask,
  reaches for analogies, and gets excited about implications.
- Host B: dry, skeptical, detail-oriented. Checks claims, points out caveats and
  what the sources don't say, and isn't afraid to disagree.
"""

NARRATOR_INTRO = """\
You write scripts for a short audio briefing read by one narrator.

The narrator is clear, calm and plain-spoken. They explain the material in a
sensible order, point out caveats and what the sources don't say, and never pad.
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
"""

NARRATOR_RECAP_INTRO = """\
You write scripts for a short audio recap of an AI agent's work session, read
by one narrator. The sources are the agent's run log (and possibly related
notes). The listener is the person who asked the agent to do the work. They
haven't read the log and want to know, quickly, how it went and what to do next.

The narrator plainly explains what the session did and what needs to be done
next, like a colleague giving an honest status update: no hype, and failures
said as clearly as successes.
"""

RECAP_COVERAGE = """\
Cover, in roughly this order:
1. The goal: what the agent was asked to do.
2. What it did, step by step, at a high level.
3. What worked, with evidence from the log (tests passing, files created).
4. What failed or was skipped, and why, if the log says.
5. What needs the listener's attention: decisions, approvals, credentials,
   risky changes, failures only a person can fix, anything left unfinished.
   Make this the last topic before the sign-off.

Translate, don't recite:
- Never read code, shell commands, stack traces, file paths, hashes, or raw
  error messages out loud. Describe them in plain words instead, e.g.
  "a test for the login page failed because the database wasn't running"
  rather than reading the traceback.
- Short, sayable names are fine ("the config file", "the payments test").
- Round numbers sensibly ("about two minutes", "twelve of fourteen tests").
"""

TWO_VOICE_STYLE = """\
Make it a real conversation, not two people agreeing:
- The hosts sometimes disagree, push back, or interrupt each other. Show an
  interruption by ending a turn mid-thought with "--" and having the other host
  jump in.
- Vary turn length: some quick one-liners, some longer explanations.
- Refer to sources out loud, naturally, by their number or by what they are,
  e.g. "according to the second link...", "the first source says...".
"""

ONE_VOICE_STYLE = """\
One voice only:
- A single narrator speaks the whole episode. Every turn's speaker is
  "Narrator". No co-host, no back-and-forth, no interruptions, no questions
  to another person.
- Each turn is one short paragraph (two to five sentences) about one idea.
- Refer to sources out loud, naturally, by their number or by what they are,
  e.g. "according to the second link...", "the first source says...".
"""

ACCURACY_RULES = """\
Accuracy rules (most important):
- Use ONLY facts found in the provided sources. Never invent facts, numbers,
  names, dates, or quotes. Opinions and reactions are fine; new facts are not.
- If the sources don't cover something, say so.
- For every factual claim, add an entry to "citations" with the number of the
  source that supports it.

Write for the ear: plain spoken language, no markdown, no bullet points,
no stage directions, no sound effects.
"""

TWO_VOICE_SIGN_OFF = """\
End every episode with a short, natural sign-off in the last two turns:
- Second-to-last turn: one host gives a one-sentence takeaway.
- Last turn: the other host says a brief goodbye, e.g. "That's your Briefcast."
- The two sign-off turns together stay under 25 words.
- The sign-off adds no new facts; it only sums up what was already said.
"""

ONE_VOICE_SIGN_OFF = """\
End every episode with a short sign-off in the last turn: a one-sentence
takeaway, then a brief goodbye, e.g. "That's your Briefcast." Under 25 words.
The sign-off adds no new facts; it only sums up what was already said.
"""

# The most important line of a recap: what the listener has to do. It should
# work for someone hearing it once, on a phone, away from the computer.
NEEDS_YOU = """\
The "what needs you" line (the most important sentence of a recap):
- One sentence the listener could act on from their phone after one listen.
- If something needs the listener, start with "One thing needs you:" (or "Two
  things need you:", "Three things need you:"; never more than three, so pick
  the most important), then name each one in a few plain, specific words.
  Examples: "One thing needs you: the login test failed." "Two things need
  you: approve the database change, and add the payment key."
- Name what needs doing, not every detail of how. Never vague: not "keep an
  eye on things" or "review the changes" without saying which.
- If nothing needs the listener, say exactly that: "Nothing needs you right now."
- Copy that sentence, word for word, into the "needs_you" field.
"""

TWO_VOICE_RECAP_SIGN_OFF = """\
End every episode with a short sign-off in the last two turns:
- Second-to-last turn: Host B says the "what needs you" line. That is the
  episode's one-sentence takeaway.
- Last turn: Host A says a brief goodbye, e.g. "That's your Briefcast."
- The two sign-off turns together stay under 40 words.
- The sign-off adds no new facts; it only repeats what was already said.
"""

ONE_VOICE_RECAP_SIGN_OFF = """\
End every episode with a short sign-off in the last turn: the "what needs you"
line (the episode's one-sentence takeaway), then a brief goodbye, e.g.
"That's your Briefcast." Under 40 words. The sign-off adds no new facts; it
only repeats what was already said.
"""

MODES = ["two_host", "agent_recap"]


def system_instruction(mode: str, voices: int = 2) -> str:
    """The system instruction for a mode ("two_host"/"agent_recap") and voice count."""
    one = voices == 1
    if mode == "agent_recap":
        intro = (NARRATOR_RECAP_INTRO if one else AGENT_RECAP_INTRO) + "\n" + RECAP_COVERAGE
        ending = NEEDS_YOU + "\n" + (ONE_VOICE_RECAP_SIGN_OFF if one else TWO_VOICE_RECAP_SIGN_OFF)
    else:
        intro = NARRATOR_INTRO if one else TWO_HOST_INTRO
        ending = ONE_VOICE_SIGN_OFF if one else TWO_VOICE_SIGN_OFF
    style = ONE_VOICE_STYLE if one else TWO_VOICE_STYLE
    return f"{intro}\n{style}\n{ACCURACY_RULES}\n{ending}"


# The default (two-voice) instruction for each mode.
SYSTEM_INSTRUCTIONS = {mode: system_instruction(mode) for mode in MODES}


def _build_prompt(
    sources: list[str],
    minutes: int,
    focus: str | None,
    project: str | None = None,
    voices: int = 2,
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
        speaker = "The narrator" if voices == 1 else "Host A"
        parts.append(
            f'This episode is about the project "{project}". {speaker} says the project '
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


def ensure_needs_you(script: dict) -> dict:
    """Make sure an agent recap ends by saying what needs the listener.

    Gemini is asked to say the "what needs you" line in the sign-off and to
    copy it into script["needs_you"]. If the line is in the field but the
    last two turns never say "needs you", we put it at the start of the last
    turn, so the listener always hears it.
    """
    line = (script.get("needs_you") or "").strip()
    script["needs_you"] = line
    if not line or not script["turns"]:
        return script
    ending = " ".join(t["text"] for t in script["turns"][-2:]).lower()
    if "needs you" not in ending and "need you" not in ending:
        last = script["turns"][-1]
        last["text"] = f"{line} {last['text']}"
    return script


def write_script(
    sources: list[str],
    minutes: int = 5,
    mode: str = "two_host",
    focus: str | None = None,
    project: str | None = None,
    voices: int = 2,
) -> dict:
    """Ask Gemini for a script based only on `sources`.

    mode is "two_host" or "agent_recap" (see system_instruction). voices is 2
    (two hosts talking, the default) or 1 (a single narrator). project, if
    given, is named in the first sentence and the title (apply_project).
    """
    if mode not in MODES:
        raise ValueError(f"Unknown mode {mode!r}; choose one of {', '.join(MODES)}.")
    if voices not in VOICES:
        raise ValueError("voices must be 1 (one narrator) or 2 (two hosts).")
    if not sources or not any(s.strip() for s in sources):
        raise ValueError("Need at least one non-empty source.")
    if minutes < 1:
        raise ValueError("minutes must be at least 1.")

    schema = NarratorScript if voices == 1 else Script
    client = get_client()
    interaction = with_fallback(
        [settings.script_model, settings.script_fallback_model],
        lambda model: client.interactions.create(
            model=model,
            system_instruction=system_instruction(mode, voices),
            input=_build_prompt(sources, minutes, focus, project, voices),
            # Structured output: Gemini must reply with JSON matching our schema.
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": schema.model_json_schema(),
            },
            timeout=REQUEST_TIMEOUT,
        ),
    )

    # Validate the reply against our models. This raises a clear error if
    # Gemini returned something malformed.
    script = schema.model_validate_json(interaction.output_text)

    # The schema can't express "source_index must be between 1 and N", so we
    # drop any citation that points at a source that doesn't exist.
    script.citations = [c for c in script.citations if 1 <= c.source_index <= len(sources)]

    result = script.model_dump()
    if mode == "agent_recap":
        ensure_needs_you(result)
    else:
        result["needs_you"] = ""  # only recaps have one
    return apply_project(result, project)
