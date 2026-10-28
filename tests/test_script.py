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
    assert "under 25 words" in instruction
    assert "adds no new facts" in instruction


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
