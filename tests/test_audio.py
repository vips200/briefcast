"""Offline tests for the audio stage. Gemini is never called; ffmpeg runs on
audio we generate ourselves."""

import io
import math
import shutil
import struct
import subprocess
import wave

import pytest

from briefcast import audio
from briefcast.config import settings

RATE = 24000  # same format Gemini TTS returns: 24 kHz, mono, 16-bit

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def make_wav(seconds_silence: float = 0.0, seconds_tone: float = 1.0) -> bytes:
    """Build WAV bytes: some silence, then a 440 Hz tone, then the same silence."""
    silence = [0] * int(RATE * seconds_silence)
    tone = [
        int(8000 * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(int(RATE * seconds_tone))
    ]
    samples = silence + tone + silence
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def turn(speaker: str, words: int) -> dict:
    return {"speaker": speaker, "text": " ".join(["word"] * words)}


# --- chunk_turns -------------------------------------------------------------


def test_chunks_split_only_between_turns():
    turns = [turn("Host A", 40), turn("Host B", 40), turn("Host A", 40)]
    chunks = audio.chunk_turns(turns, max_words=100)
    assert chunks == [turns[:2], turns[2:]]


def test_short_script_is_one_chunk():
    turns = [turn("Host A", 10), turn("Host B", 10)]
    assert audio.chunk_turns(turns, max_words=100) == [turns]


def test_overlong_turn_gets_its_own_chunk():
    turns = [turn("Host A", 10), turn("Host B", 500), turn("Host A", 10)]
    chunks = audio.chunk_turns(turns, max_words=100)
    assert chunks == [[turns[0]], [turns[1]], [turns[2]]]


# --- build_tts_request -------------------------------------------------------


def test_tts_request_tags_each_turn_and_uses_configured_voices(monkeypatch):
    monkeypatch.setattr(settings, "host_a_voice", "Zephyr")
    monkeypatch.setattr(settings, "host_b_voice", "Charon")
    turns = [{"speaker": "Host A", "text": "Hi."}, {"speaker": "Host B", "text": "Hello."}]

    request = audio.build_tts_request(turns)

    content = request["input"][0]["content"]
    assert [c["text"] for c in content] == ["Hi.", "Hello."]
    assert [c["annotations"][0]["speaker"] for c in content] == ["Host A", "Host B"]
    assert request["generation_config"]["speech_config"]["speakers"] == [
        {"speaker": "Host A", "voice": "Zephyr"},
        {"speaker": "Host B", "voice": "Charon"},
    ]


def test_narrator_script_uses_one_voice(monkeypatch):
    monkeypatch.setattr(settings, "narrator_voice", "Charon")
    turns = [{"speaker": "Narrator", "text": "First."}, {"speaker": "Narrator", "text": "Next."}]

    request = audio.build_tts_request(turns)

    content = request["input"][0]["content"]
    assert [c["text"] for c in content] == ["First.", "Next."]
    assert all("annotations" not in c for c in content)  # no speaker tags
    assert request["generation_config"]["speech_config"] == [{"voice": "Charon"}]


# --- join_wavs ---------------------------------------------------------------


def test_join_wavs_concatenates_audio(tmp_path):
    out = tmp_path / "joined.wav"
    audio.join_wavs([make_wav(seconds_tone=1.0), make_wav(seconds_tone=0.5)], out)
    with wave.open(str(out), "rb") as w:
        assert w.getframerate() == RATE
        assert w.getnframes() == int(RATE * 1.5)


# --- ffmpeg ------------------------------------------------------------------


@needs_ffmpeg
def test_finalize_mp3_trims_silence(tmp_path):
    wav = tmp_path / "in.wav"
    wav.write_bytes(make_wav(seconds_silence=2.0, seconds_tone=1.0))  # 5s total
    mp3 = tmp_path / "out.mp3"

    audio.finalize_mp3(wav, mp3)

    # 1s of tone, up to 0.15s kept at each end, plus the 0.6s end pad
    # (mp3 encoding adds a little).
    assert 1.5 < audio.get_duration(mp3) < 2.2


@needs_ffmpeg
def test_finalize_mp3_pads_silence_at_the_end(tmp_path):
    wav = tmp_path / "in.wav"
    wav.write_bytes(make_wav(seconds_tone=1.0))  # tone right up to the last sample
    mp3 = tmp_path / "out.mp3"
    audio.finalize_mp3(wav, mp3)

    # Decode the last 0.5s back to raw samples: it should be (near) silent.
    tail = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-sseof", "-0.5", "-i", str(mp3),
         "-f", "s16le", "-ac", "1", "-"],
        check=True, capture_output=True,
    ).stdout  # fmt: skip
    samples = struct.unpack(f"<{len(tail) // 2}h", tail)
    assert samples and max(abs(x) for x in samples) < 50


@needs_ffmpeg
def test_render_audio_joins_chunks_without_calling_gemini(tmp_path, monkeypatch):
    calls = []

    def fake_synthesize(turns):
        calls.append(turns)
        return make_wav(seconds_tone=1.0)

    monkeypatch.setattr(audio, "synthesize_chunk", fake_synthesize)
    monkeypatch.setattr(audio, "MAX_WORDS_PER_CHUNK", 50)
    script = {"turns": [turn("Host A", 40), turn("Host B", 40), turn("Host A", 40)]}

    result = audio.render_audio(script, str(tmp_path / "sub" / "out.mp3"))

    assert len(calls) == 3  # each 40-word turn exceeds the 50-word chunk with its neighbour
    assert result["path"].endswith("out.mp3")
    assert 3.1 < result["duration_seconds"] < 4.1  # 3s of tone + 0.6s end pad


def test_render_audio_rejects_empty_script():
    with pytest.raises(ValueError):
        audio.render_audio({"turns": []}, "unused.mp3")
