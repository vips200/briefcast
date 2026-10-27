"""Offline tests for the script stage. These never call Gemini."""

import pytest

from briefcast.cli import split_sources
from briefcast.script import _build_prompt, write_script


def test_split_sources_on_separator_lines():
    text = "first source\n---\nsecond source\n  ---  \nthird"
    assert split_sources(text) == ["first source", "second source", "third"]


def test_split_sources_ignores_empty_chunks():
    assert split_sources("---\nonly one\n---\n") == ["only one"]


def test_prompt_labels_sources_from_one():
    prompt = _build_prompt(["alpha", "beta"], minutes=3, focus="costs")
    assert "=== Source 1 ===\nalpha" in prompt
    assert "=== Source 2 ===\nbeta" in prompt
    assert "450 spoken words" in prompt
    assert "costs" in prompt


def test_rejects_unknown_mode():
    with pytest.raises(ValueError):
        write_script(["text"], mode="solo")


def test_rejects_empty_sources():
    with pytest.raises(ValueError):
        write_script(["   "])
