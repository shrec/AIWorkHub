"""NF-2026-02889: one secret-shaped redactor for both manager-chat capture paths.

The old patterns rewrote ordinary prose ("basic auth" became "Bearer
[redacted]") on the Claude path, while the Codex path stored secrets verbatim.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from aiworkhub import (
    claude_stop_capture,
    context_graph,
    feature_settings,
    manager_transcript_capture,
    task_store,
)
from aiworkhub.vscode_lm_activity import redact_spans, redact_text
from conftest import wall_clock_scale

SESSION = "0b7c1d2e-3f40-4a51-8b62-c7d8e9f0a1b2"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.e30.abc123"
OPAQUE = "eyJhbGciOiJIUzI1NiJ9abc123XYZ789"


@pytest.mark.parametrize("prose", [
    "basic auth and bearer tokens",
    "the key:\nnext line",
    "the api key:\nnext line",
    "Here is the token:\nnext line has hunter2value in it",
    "Basic responsibilities and basic authentication/authorization are separate.",
    "The token: a short string the server issues.",
    "Prompt: please summarise the plan",
    "prompt: gpt-5 wording, version 12",
    "cookie: third-party only; password: 8+ characters",
    "Authorization: required for every route",
    "max_tokens=4096 and token_budget: 16384 with tokenizer: fast",
    "token=None, secret = false",
    "if token == expected: return",
    "sk-learn-compatible estimators",
    "the password: პაროლი აუცილებელია",
    "the prompt = please summarise the plan",
    "token = the string the server issues",
    "the prompt = don't repeat yourself; the token = bearer tokens only",
])
def test_ordinary_prose_is_byte_identical(prose: str) -> None:
    assert redact_spans(prose) == prose
    assert redact_text(prose, parse_json=False) == prose


def test_option_values_are_prose_in_chat_but_hidden_by_the_log_relay() -> None:
    prose = "Pass --token to the command, or --password, or --secret instead."
    assert redact_spans(prose) == prose
    # A log line is a command line: there the word after the option is its value.
    assert redact_text(prose) == "Pass --token [redacted] the command, or --password, or --secret [redacted]"
    assert redact_text("run --password swordfish now") == "run --password [redacted] now"
    assert redact_text("run --password --verbose now") == "run --password --verbose now"


@pytest.mark.parametrize(("text", "expected"), [
    ("Authorization: Basic short", "Authorization: Basic [redacted]"),
    ("authorization=bearer short-secret", "authorization=bearer [redacted]"),
    ('"Authorization": "Bearer short-secret"', '"Authorization": "Bearer [redacted]"'),
    (f"sent Bearer {TOKEN}.", "sent Bearer [redacted]."),
    (f"use Bearer `{OPAQUE}` here", "use Bearer `[redacted]` here"),
    (f'use Bearer "{OPAQUE}" here', 'use Bearer "[redacted]" here'),
    (f"use Bearer 1|{OPAQUE} here", "use Bearer [redacted] here"),
    (f"use Bearer {OPAQUE}|tail9, then", "use Bearer [redacted], then"),
    ("sent basic dXNlcjpwYXNzd29yZA== there", "sent basic [redacted] there"),
    ("Bearer abcdefghijklmnop", "Bearer [redacted]"),
    ("password: hunter2value", "password: [redacted]"),
    ("password = hunter2value", "password = [redacted]"),
    ('password = "hunter"', "password = [redacted]"),
    ("secret = xKqPzRtW", "secret = [redacted]"),
    ("DB_PASSWORD=hunter", "DB_PASSWORD=[redacted]"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG", "AWS_SECRET_ACCESS_KEY=[redacted]"),
    ('"api_key": "correct horse"', '"api_key": [redacted]'),
    ("token_prod: a1B2c3D4e5F6g7H8", "token_prod: [redacted]"),
    ("run --token hunter2value here", "run --token [redacted] here"),
    ("https://name:pw@example.com/x", "https://[redacted]@example.com/x"),
    ("use sk-ant-api03-abcdef now", "use [redacted] now"),
    # One unbalanced quote never carries the value onto the next line.
    ('password: "hunter2value\nthen say "hi" to them', 'password: [redacted]\nthen say "hi" to them'),
    ('token="a1B2c3D4e5\nordinary next line\nsays "hi"', 'token=[redacted]\nordinary next line\nsays "hi"'),
    # A value that is not secret itself may still contain a credential.
    ('prompt: "set password: hunter2value first"', 'prompt: "set password: [redacted] first"'),
    ("token_url=https://h/cb?api_key=abc123", "token_url=https://h/cb?api_key=[redacted]"),
])
def test_secret_shapes_are_redacted_and_the_rest_is_kept(text: str, expected: str) -> None:
    assert redact_spans(text) == expected
    assert redact_spans(expected) == expected


@pytest.mark.parametrize("text", ['password: "hunter"', "password: xKqPzRtW", "token: 'abc'"])
def test_a_colon_credential_value_is_redacted_when_quoted_or_mixed_case(text: str) -> None:
    assert redact_spans(text) == text.split(": ")[0] + ": [redacted]"


def test_a_short_scheme_value_is_redacted_only_by_the_log_relay() -> None:
    text = "header Bearer abc.def-123 refused"
    assert redact_spans(text) == text
    assert redact_spans("bearer tokens—authentication-related") == "bearer tokens—authentication-related"
    assert redact_text(text) == "header Bearer [redacted] refused"


@pytest.mark.wall_clock_bound
def test_long_key_runs_stay_linear() -> None:
    started = time.monotonic()
    for blob in (
        "token1" * 10000 + "x: y", "-" * 65536, "token" + " " * 65536, "bearer " * 9000,
        "bearer " + "." * 65536, "tokenx=|" * 20000,
    ):
        assert redact_spans(blob) == blob
    # These are redacted, so only the time bound matters.
    for blob in ("token=" * 40000, "token:" * 40000, "tokenx=|token:" * 20000):
        redact_spans(blob)
    assert time.monotonic() - started < 5.0 * wall_clock_scale()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    initialized = task_store.initialize_repository(repo)
    assert initialized["ok"]
    feature_settings.update(
        repo,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(repo)["revision"],
    )
    return repo, initialized["repo_id"]


def _capture_codex(repo: Path, repo_id: str, texts: list[str]) -> None:
    for index, text in enumerate(texts):
        message = manager_transcript_capture.extract_codex_completed_message({
            "method": "item/completed",
            "params": {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "completedAtMs": 1_785_456_000_000,
                "item": {"id": f"item-{index}", "type": "agentMessage", "text": text},
            },
        })
        assert message is not None
        result = manager_transcript_capture.write_completed_message(
            repo, repo_id=repo_id, message=message
        )
        assert result["ok"] and not result["idempotent"]


def _capture_claude(repo: Path, transcript: Path, texts: list[str]) -> None:
    transcript.write_text("".join(json.dumps({
        "type": "assistant",
        "uuid": f"a{index}",
        "sessionId": SESSION,
        "cwd": str(repo),
        "timestamp": "2026-12-12T00:00:00Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }) + "\n" for index, text in enumerate(texts)), encoding="utf-8")
    for _ in texts:  # A slow host may stop one run at its time bound.
        if claude_stop_capture.capture_transcript(repo, str(transcript), SESSION)["complete"]:
            return
    raise AssertionError("capture did not complete")


def _stored(repo: Path, provider: str) -> list[tuple[str, dict]]:
    con, _repo_id = context_graph._connect(repo, read_only=True)  # noqa: SLF001
    try:
        rows = con.execute(
            "SELECT content,metadata_json FROM conversation_events WHERE provider=? ORDER BY event_id",
            (provider,),
        ).fetchall()
    finally:
        con.close()
    return [(str(row[0]), json.loads(row[1])) for row in rows]


def test_codex_redaction_growing_past_the_bound_is_refused_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, repo_id = _repo(tmp_path)
    text = "password: ab1x"  # 4 secret bytes become the 10-byte marker
    monkeypatch.setattr(manager_transcript_capture, "MAX_CAPTURE_CONTENT_BYTES", len(text))
    message = manager_transcript_capture.extract_codex_completed_message({
        "method": "item/completed",
        "params": {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "completedAtMs": 1_785_456_000_000,
            "item": {"id": "item-0", "type": "agentMessage", "text": text},
        },
    })
    assert message is not None
    result = manager_transcript_capture.write_completed_message(
        repo, repo_id=repo_id, message=message
    )
    assert result == {"ok": False, "error": "redacted_content_too_large"}


def test_both_providers_redact_the_same_secret_and_count_it(tmp_path: Path) -> None:
    repo, repo_id = _repo(tmp_path)
    prose = "basic auth and bearer tokens; the key:\nnext line"
    texts = [f"{prose} api_key=hunter2value then Authorization: Bearer {TOKEN} end", prose]
    _capture_codex(repo, repo_id, texts)
    _capture_claude(repo, tmp_path / "session.jsonl", texts)

    codex, claude = _stored(repo, "codex"), _stored(repo, "claude")
    assert [content for content, _ in codex] == [content for content, _ in claude] == [
        f"{prose} api_key=[redacted] then Authorization: Bearer [redacted] end", prose,
    ]
    for redacted, clean in (codex, claude):
        assert redacted[1]["redaction_count"] == 2
        assert "redaction_count" not in clean[1]
