"""NF-2026-02973: the derived default topic is always a valid slug."""

from __future__ import annotations

import re

import pytest

from aiworkhub import needfix_store

_TOPIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _snapshot(scope: object, title: str = "Some NeedFix title") -> dict[str, object]:
    return {
        "id": "NF-2026-02973",
        "title": title,
        "description": "free text description",
        "scope": scope,
        "scope_files": [],
        "kind": "bug",
    }


def _card_topic(snapshot: dict[str, object], plan: dict[str, object]) -> tuple[str, list[str]]:
    card, derived = needfix_store.normalize_task_plan_with_derived(snapshot, plan)
    return card["topic"], derived


def test_spaced_uppercase_scope_is_slugified() -> None:
    topic, derived = _card_topic(
        _snapshot("Dashboard Live Output"), {"runner": "claude_sonnet-5"}
    )
    assert topic == "dashboard_live_output"
    assert "topic" in derived


@pytest.mark.parametrize("scope", ["", "   ", None, "!!! ???", "___", "--- ..."])
def test_empty_or_symbol_scope_falls_back_to_valid_topic(scope: object) -> None:
    topic, _ = _card_topic(_snapshot(scope, title="!!!"), {"runner": "claude_sonnet-5"})
    assert topic == needfix_store._DERIVED_TOPIC_FALLBACK
    assert _TOPIC_RE.match(topic)


def test_symbol_scope_falls_back_to_title_slug() -> None:
    topic, _ = _card_topic(
        _snapshot("???", title="Fix The Thing"), {"runner": "claude_sonnet-5"}
    )
    assert topic == "fix_the_thing"


def test_long_scope_is_bounded_and_valid() -> None:
    topic, _ = _card_topic(_snapshot("Word " * 100), {"runner": "claude_sonnet-5"})
    assert len(topic) <= needfix_store._DERIVED_TOPIC_MAX_CHARS
    assert _TOPIC_RE.match(topic)
    assert not topic.endswith("_")


def test_explicit_topic_wins_and_is_not_slugified() -> None:
    # The explicit value passes through untouched, so downstream topic
    # validation still refuses an invalid one exactly as before.
    topic, derived = _card_topic(
        _snapshot("Dashboard Live Output"),
        {"runner": "claude_sonnet-5", "topic": "Bad Topic!"},
    )
    assert topic == "Bad Topic!"
    assert "topic" not in derived
    assert not _TOPIC_RE.match(topic)
