"""Stage 2: turn a script into a finished mp3 with Gemini TTS and ffmpeg.

The main entry point is render_audio(script, out_path). Steps:

1. Split the script's turns into chunks small enough for one TTS request.
2. Send each chunk to Gemini TTS (two voices, or one for a narrator script),
   which returns WAV audio.
3. Join the WAV chunks into one file.
4. Run ffmpeg to trim silence, normalize loudness, pad the end, and encode to mp3.
"""

import base64
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

from briefcast.config import settings
from briefcast.gemini import REQUEST_TIMEOUT, get_client, with_fallback

# Google's docs don't state a per-request length limit for TTS, so we keep
# chunks well under what works in practice. 450 words is about 3 minutes.
MAX_WORDS_PER_CHUNK = 450

# Target loudness for spoken-word podcasts: -16 LUFS is the common standard
# (Apple Podcasts, Spotify). TP is the peak ceiling, LRA the allowed range.
LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"

# Trim leading silence quieter than -50 dB, keeping 0.15s so it doesn't start
# abruptly. ffmpeg can only trim the start reliably, so to trim the end we
# reverse the audio, trim its "start", and reverse it back.
TRIM = "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.15"
# Add 0.6s of silence at the very end so the goodbye doesn't feel cut off.
# It goes after loudnorm so the pad stays pure digital silence.
END_PAD = "apad=pad_dur=0.6"
FILTERS = f"{TRIM},areverse,{TRIM},areverse,{LOUDNORM},{END_PAD}"


# --- Chunking ----------------------------------------------------------------


def chunk_turns(turns: list[dict], max_words: int = MAX_WORDS_PER_CHUNK) -> list[list[dict]]:
    """Group turns into chunks of at most max_words, splitting only between turns.

    A single turn longer than max_words gets a chunk of its own; we never cut
    a turn in half, because the voice would change mid-sentence.
    """
    chunks, current, current_words = [], [], 0
    for turn in turns:
        words = len(turn["text"].split())
        if current and current_words + words > max_words:
            chunks.append(current)
            current, current_words = [], 0
        current.append(turn)
        current_words += words
    if current:
        chunks.append(current)
    return chunks


# --- Gemini TTS --------------------------------------------------------------


def is_one_voice(turns: list[dict]) -> bool:
    """True for a single-narrator script (every turn spoken by "Narrator")."""
    return bool(turns) and all(t["speaker"] == "Narrator" for t in turns)


def build_tts_request(turns: list[dict]) -> dict:
    """Build the input and speech config for one TTS request.

    Two hosts: each turn becomes its own text item tagged with the speaker's
    name, which must match one of the configured speakers. We set no "style":
    Google's docs say a short or empty style works best for dialogue.

    One narrator: the paragraphs are sent as plain text items with a single
    voice (speech_config is then a list with one entry and no speaker name).
    """
    if is_one_voice(turns):
        content = [{"type": "text", "text": turn["text"]} for turn in turns]
        return {
            "input": [{"type": "user_input", "content": content}],
            "generation_config": {"speech_config": [{"voice": settings.narrator_voice}]},
        }
    content = [
        {
            "type": "text",
            "text": turn["text"],
            "annotations": [{"type": "speech_metadata", "speaker": turn["speaker"]}],
        }
        for turn in turns
    ]
    speakers = [
        {"speaker": "Host A", "voice": settings.host_a_voice},
        {"speaker": "Host B", "voice": settings.host_b_voice},
    ]
    return {
        "input": [{"type": "user_input", "content": content}],
        "generation_config": {"speech_config": {"speakers": speakers}},
    }


def synthesize_chunk(turns: list[dict]) -> bytes:
    """Send one chunk of turns to Gemini TTS and return WAV bytes."""
    client = get_client()
    request = build_tts_request(turns)
    interaction = with_fallback(
        [settings.tts_model, settings.tts_fallback_model],
        lambda model: client.interactions.create(
            model=model,
            response_format={"type": "audio"},
            timeout=REQUEST_TIMEOUT,
            **request,
        ),
    )
    # The audio comes back base64-encoded: WAV, 24 kHz, mono, 16-bit.
    return base64.b64decode(interaction.output_audio.data)


# --- Audio files -------------------------------------------------------------


def join_wavs(wav_chunks: list[bytes], out_path: Path) -> None:
    """Concatenate WAV byte strings (all the same format) into one WAV file.

    Python's built-in wave module handles this, so no extra dependency.
    """
    with wave.open(str(out_path), "wb") as out:
        for i, data in enumerate(wav_chunks):
            with wave.open(io.BytesIO(data), "rb") as chunk:
                if i == 0:
                    out.setparams(chunk.getparams())
                out.writeframes(chunk.readframes(chunk.getnframes()))


def require_ffmpeg() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("ffmpeg not found. Install it with: brew install ffmpeg")


def finalize_mp3(wav_path: Path, mp3_path: Path) -> None:
    """Trim silence, normalize loudness, pad the end, and encode to mp3 with ffmpeg."""
    require_ffmpeg()
    subprocess.run(
        [
            "ffmpeg",
            "-y",  # overwrite out_path if it exists
            "-loglevel", "error",  # only print real problems
            "-i", str(wav_path),
            "-af", FILTERS,
            # loudnorm works internally at 192 kHz, so we set the output rate.
            # 44.1 kHz is what every podcast player expects.
            "-ar", "44100",
            "-ac", "1",  # mono: voices taking turns don't need stereo
            "-codec:a", "libmp3lame",
            "-q:a", "4",  # variable bitrate, around 165 kbps; plenty for speech
            str(mp3_path),
        ],
        check=True,
    )  # fmt: skip


def get_duration(path: Path) -> float:
    """Return an audio file's duration in seconds, using ffprobe."""
    require_ffmpeg()
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(json.loads(result.stdout)["format"]["duration"])


# --- Main function -----------------------------------------------------------


def render_audio(script: dict, out_path: str, on_chunk=None) -> dict:
    """Turn a script (from write_script) into an mp3 at out_path.

    on_chunk, if given, is called as on_chunk(i, total) before each TTS chunk,
    so callers (like the MCP server) can report progress.
    """
    turns = script.get("turns") or []
    if not turns:
        raise ValueError("Script has no turns to read.")
    require_ffmpeg()  # check up front, before spending money on TTS calls

    mp3_path = Path(out_path)
    mp3_path.parent.mkdir(parents=True, exist_ok=True)

    chunks = chunk_turns(turns, MAX_WORDS_PER_CHUNK)
    wav_chunks = []
    for i, chunk in enumerate(chunks, start=1):
        # Progress goes to stderr so it shows up live but stays out of the results.
        if on_chunk:
            on_chunk(i, len(chunks))
        words = sum(len(t["text"].split()) for t in chunk)
        print(f"  TTS chunk {i}/{len(chunks)} ({words} words)...", file=sys.stderr)
        started = time.monotonic()
        wav_chunks.append(synthesize_chunk(chunk))
        print(
            f"  TTS chunk {i}/{len(chunks)} done in {time.monotonic() - started:.0f}s",
            file=sys.stderr,
        )

    # The joined WAV is only an intermediate file, so it lives in a temporary
    # folder that's deleted automatically when we're done.
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "joined.wav"
        join_wavs(wav_chunks, wav_path)
        finalize_mp3(wav_path, mp3_path)

    return {"path": str(mp3_path), "duration_seconds": round(get_duration(mp3_path), 2)}
