"""Offline tests for the script stage. These never call Gemini."""

import json
from types import SimpleNamespace

import pytest

from briefcast import script
from briefcast.script import SYSTEM_INSTRUCTIONS, Script, _build_prompt, key_points_of, write_script

FAKE_REPLY = {
    "title": "Test",
    "turns": [{"speaker": "Host A", "text": "Hi."}, {"speaker": "Host B", "text": "Hey."}],
    "citations": [
        {"claim": "real", "source_index": 1},
        {"claim": "points at a source that doesn't exist", "source_index": 7},
    ],
}


@pytest.fixture
def fake_gemini(monkeypatch):
    """Replace the Gemini client with a fake that records the request."""
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(output_text=json.dumps(FAKE_REPLY))

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=create))
    monkeypatch.setattr(script, "get_client", lambda: fake_client)
    return calls


def test_prompt_labels_sources_from_one():
    prompt = _build_prompt(["alpha", "beta"], minutes=3, focus="costs")
    assert "=== Source 1 ===\nalpha" in prompt
    assert "=== Source 2 ===\nbeta" in prompt
    assert "450 spoken words" in prompt
    assert "costs" in prompt


def test_agent_recap_prompt_covers_what_the_listener_needs():
    instruction = SYSTEM_INSTRUCTIONS["agent_recap"]
    for phrase in ["what worked", "failed", "needs the listener's attention", "stack traces"]:
        assert phrase in instruction.lower() or phrase in instruction
    # The shared accuracy rules apply to every mode.
    assert "Use ONLY facts found in the provided sources" in instruction


@pytest.mark.parametrize("mode", ["two_host", "agent_recap"])
def test_every_mode_asks_for_a_short_sign_off(mode):
    instruction = SYSTEM_INSTRUCTIONS[mode]
    assert "sign-off in the last two turns" in instruction
    assert "one-sentence takeaway" in instruction
    assert "That's your Briefcast." in instruction
    # A recap's sign-off holds the "what needs you" line, so it may be longer.
    assert ("under 40 words" if mode == "agent_recap" else "under 25 words") in instruction
    assert "adds no new facts" in instruction


@pytest.mark.parametrize("voices", [1, 2])
def test_recaps_end_on_what_needs_you(voices):
    instruction = script.system_instruction("agent_recap", voices)
    assert '"One thing needs you:' in instruction
    assert "One thing needs you: the login test failed." in instruction
    assert "Nothing needs you right now." in instruction
    assert "act on from their phone" in instruction
    assert '"needs_you" field' in instruction
    # General briefings don't get one.
    assert "needs you" not in script.system_instruction("two_host", voices)


@pytest.mark.parametrize("mode", ["two_host", "agent_recap"])
def test_one_voice_has_a_single_narrator_and_no_back_and_forth(mode):
    instruction = script.system_instruction(mode, voices=1)
    assert "single narrator" in instruction
    assert "no back-and-forth" in instruction
    assert "Host A" not in instruction and "Host B" not in instruction
    assert "interrupt" not in instruction.replace("no interruptions", "")
    assert "That's your Briefcast." in instruction
    assert "Use ONLY facts found in the provided sources" in instruction


def test_one_voice_asks_gemini_for_narrator_turns(monkeypatch):
    calls = []
    reply = {**FAKE_REPLY, "turns": [{"speaker": "Narrator", "text": "Hi."}]}

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(output_text=json.dumps(reply))

    monkeypatch.setattr(
        script, "get_client", lambda: SimpleNamespace(interactions=SimpleNamespace(create=create))
    )
    result = write_script(["a log"], minutes=1, mode="agent_recap", voices=1, project="shop")
    assert result["turns"][0]["speaker"] == "Narrator"
    assert calls[0]["system_instruction"] == script.system_instruction("agent_recap", 1)
    speaker = calls[0]["response_format"]["schema"]["$defs"]["NarratorTurn"]["properties"]
    assert speaker["speaker"]["enum"] == ["Narrator"]
    assert "The narrator says the project name" in calls[0]["input"]


def test_two_voice_reply_is_refused_for_one_voice(fake_gemini):
    # FAKE_REPLY has Host A and Host B turns: not a narrator script.
    with pytest.raises(ValueError):
        write_script(["a log"], minutes=1, voices=1)


def test_rejects_bad_voices():
    with pytest.raises(ValueError, match="voices"):
        write_script(["a log"], voices=3)


def test_needs_you_is_said_out_loud_even_if_gemini_forgets(monkeypatch):
    recap = {
        "needs_you": " One thing needs you: the login test failed. ",
        "turns": [
            {"speaker": "Host A", "text": "So that's the run."},
            {"speaker": "Host B", "text": "That's your Briefcast."},
        ],
    }
    script.ensure_needs_you(recap)
    assert recap["needs_you"] == "One thing needs you: the login test failed."
    assert recap["turns"][-1]["text"] == (
        "One thing needs you: the login test failed. That's your Briefcast."
    )
    # Already said: nothing changes.
    script.ensure_needs_you(recap)
    assert recap["turns"][-1]["text"].count("needs you") == 1


def test_only_recaps_keep_needs_you(fake_gemini, monkeypatch):
    assert write_script(["notes"], minutes=1, mode="two_host")["needs_you"] == ""


@pytest.mark.parametrize("mode", ["two_host", "agent_recap"])
def test_mode_picks_its_system_instruction(fake_gemini, mode):
    write_script(["a log"], minutes=1, mode=mode)
    assert fake_gemini[0]["system_instruction"] == SYSTEM_INSTRUCTIONS[mode]


def test_drops_citations_to_missing_sources(fake_gemini):
    result = write_script(["only one source"], minutes=1)
    assert [c["claim"] for c in result["citations"]] == ["real"]


def test_rejects_unknown_mode():
    with pytest.raises(ValueError):
        write_script(["text"], mode="solo")


def test_rejects_empty_sources():
    with pytest.raises(ValueError):
        write_script(["   "])


def test_schema_asks_gemini_for_key_points():
    schema = Script.model_json_schema()
    assert "key_points" in schema["required"]
    assert "3-5" in schema["properties"]["key_points"]["description"]


def test_key_points_prefer_the_scripts_own_then_fall_back_to_claims():
    claims = [{"claim": f"Claim {i}", "source_index": 1} for i in range(7)]
    own = {
        "key_points": [" One. ", "Two.", "Three.", "", "Four.", "Five.", "Six."],
        "citations": claims,
    }
    assert key_points_of(own) == ["One.", "Two.", "Three.", "Four.", "Five."]  # at most 5
    old_script = {"citations": claims + [{"claim": "Claim 0", "source_index": 1}]}
    assert key_points_of(old_script) == ["Claim 0", "Claim 1", "Claim 2", "Claim 3", "Claim 4"]
    assert key_points_of({"key_points": ["Only one."], "citations": claims[:2]}) == [
        "Claim 0",
        "Claim 1",
    ]


# --- Project names -----------------------------------------------------------


def test_prompt_asks_for_the_project_name_first():
    prompt = _build_prompt(["alpha"], minutes=1, focus=None, project="Briefcast")
    assert 'project "Briefcast"' in prompt
    assert "very first sentence" in prompt
    assert "project" not in _build_prompt(["alpha"], minutes=1, focus=None)


def test_apply_project_prefixes_the_title_and_names_it_first():
    raw = {
        "title": "Tests Are Green Again",
        "turns": [
            {"speaker": "Host A", "text": "So the agent fixed the tests. Want details?"},
            {"speaker": "Host B", "text": "Always."},
        ],
    }
    result = script.apply_project(raw, "Briefcast")
    assert result["title"] == "Briefcast — Tests Are Green Again"
    # The first sentence didn't name the project, so an intro was added.
    assert result["turns"][0]["text"].startswith("Today we're talking about Briefcast. So the")
    assert result["project"] == "Briefcast"

    # Running it again changes nothing (no double prefix or intro).
    again = script.apply_project(result, "Briefcast")
    assert again["title"] == "Briefcast — Tests Are Green Again"
    assert again["turns"][0]["text"].count("Briefcast") == 1


def test_apply_project_keeps_a_first_sentence_that_already_names_it():
    raw = {
        "title": "Done",
        "turns": [{"speaker": "Host A", "text": "Welcome to the briefcast recap! It went well."}],
    }
    result = script.apply_project(raw, "Briefcast")  # case doesn't matter
    assert result["turns"][0]["text"] == "Welcome to the briefcast recap! It went well."


def test_no_project_changes_nothing():
    raw = {"title": "Plain", "turns": [{"speaker": "Host A", "text": "Hi."}]}
    assert script.apply_project(dict(raw), None) == raw


def test_clean_project():
    assert script.clean_project(None) is None
    assert script.clean_project("   ") is None
    assert script.clean_project(" my\napp\u200b  v2 ") == "my app v2"
    assert len(script.clean_project("x" * 100)) == script.MAX_PROJECT_CHARS
