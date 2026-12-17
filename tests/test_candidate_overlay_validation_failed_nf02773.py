"""NF-2026-02773: the manager candidate overlay serves validation_failed candidates."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    manager_ai_tools,
    process_launcher,
    source_graph,
    task_store,
)

REQUEST_ID = "f" * 32
TASK_ID = "NF-CANDIDATE-VF"
ADDED_MARKER = "added_candidate_marker_nf02773"
ADDED_BODY = f"def {ADDED_MARKER}():\n    return 'added'\n"
CANONICAL_BODY = "def canonical_only_marker_nf02773():\n    return 'canonical'\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Fixture:
    def __init__(self, repo: Path, worktree: Path, card: dict, events: list) -> None:
        self.repo = repo
        self.worktree = worktree
        self.card = card
        self.events = events

    def set_state(self, event_state: str, substatus: str, **card_fields) -> None:
        self.events[:] = [{"task_id": TASK_ID, "state": event_state}]
        self.card["terminal_substatus"] = substatus
        self.card.update(card_fields)


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch) -> _Fixture:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_bytes(CANONICAL_BODY.encode("utf-8"))
    source_graph.build_index(repo, incremental=False)

    base = repo / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID
    worktree = base / "worktree"
    home = base / "home"
    (worktree / "src").mkdir(parents=True)
    home.mkdir()
    (worktree / "src" / "added_nf02773.py").write_bytes(ADDED_BODY.encode("utf-8"))

    card = {
        "task_id": TASK_ID,
        "status": "review",
        "worker_status": "review",
        "terminal_substatus": "validation_failed",
        "terminal_review": {
            "evidence": {
                "workspace": {
                    "request_id": REQUEST_ID,
                    "repo": str(repo),
                    "path": str(worktree),
                    "home": str(home),
                    "allowed_writes": ["src/added_nf02773.py"],
                    "parent_baseline": {},
                },
                "changed_path_hashes": {"src/added_nf02773.py": _sha(ADDED_BODY)},
            }
        },
    }
    events = [{"task_id": TASK_ID, "state": "validation_failed"}]
    state = _Fixture(repo, worktree, card, events)

    fake_manager = SimpleNamespace(
        repo=repo,
        _request_events=lambda request_id: (
            list(state.events) if request_id == REQUEST_ID else []
        ),
        _show_task=lambda task_id: {"returncode": 0, "stdout": json.dumps(state.card)},
    )
    monkeypatch.setattr(process_launcher, "default_manager", lambda: fake_manager)
    monkeypatch.setattr(
        core,
        "manager_bootstrap",
        lambda: {
            "ok": True,
            "role": "manager",
            "provider": "codex",
            "repo": str(repo),
            "manager_route": {
                "provider": "codex",
                "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
                "thread_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
            },
        },
    )
    return state


def _query(mode: str = "body", query: str = ADDED_MARKER):
    return manager_ai_tools.source_graph_query(
        mode=mode, query=query, budget=16, request_id=REQUEST_ID
    )


@pytest.mark.parametrize(
    "mode,query",
    [
        ("file", "src/added_nf02773.py"),
        ("body", ADDED_MARKER),
        ("bodygrep", ADDED_MARKER),
    ],
)
def test_validation_failed_candidate_is_served_through_overlay(fixture, mode, query):
    result = _query(mode, query)

    assert result["ok"] is True, result
    assert result["authority_source"] == "candidate_overlay"
    assert result["target_request_id"] == REQUEST_ID
    assert ADDED_MARKER in json.dumps(result)


def test_review_ready_candidate_is_still_served(fixture):
    fixture.set_state("review_ready", "review_ready")

    result = _query()

    assert result["ok"] is True, result
    assert result["authority_source"] == "candidate_overlay"


def test_validation_failed_candidate_with_drifted_bytes_fails_closed(fixture):
    (fixture.worktree / "src" / "added_nf02773.py").write_text(
        ADDED_BODY + "# drift\n", encoding="utf-8"
    )

    result = _query()

    assert result["ok"] is False
    assert result["reason"] == "candidate_hashes_drifted"


@pytest.mark.parametrize("sealed", [None, {}])
def test_validation_failed_candidate_without_sealed_hashes_fails_closed(
    fixture, sealed
):
    evidence = fixture.card["terminal_review"]["evidence"]
    if sealed is None:
        del evidence["changed_path_hashes"]
    else:
        evidence["changed_path_hashes"] = sealed

    result = _query()

    assert result["ok"] is False
    assert result["reason"] == "candidate_hashes_missing"


@pytest.mark.parametrize(
    "event_state,substatus,card_fields",
    [
        ("running", "running", {"status": "running", "worker_status": "running"}),
        ("worker_failed", "worker_failed", {}),
        ("accepted", "accepted", {"status": "accepted"}),
    ],
)
def test_other_states_still_fail_with_candidate_not_review_ready(
    fixture, event_state, substatus, card_fields
):
    fixture.set_state(event_state, substatus, **card_fields)

    result = _query()

    assert result["ok"] is False
    assert result["reason"] == "candidate_not_review_ready"
    assert "authority_source" not in result


def test_event_and_card_must_both_be_in_a_readable_state(fixture):
    # Sealing event says validation_failed but the card moved on: refused.
    fixture.card["terminal_substatus"] = "worker_failed"
    assert _query()["reason"] == "candidate_not_review_ready"

    # Card still says validation_failed but no sealing event carries the state.
    fixture.set_state("worker_failed", "validation_failed")
    assert _query()["reason"] == "candidate_not_review_ready"

    # Card status no longer review: refused even with matching substatus.
    fixture.set_state("validation_failed", "validation_failed", status="accepted")
    assert _query()["reason"] == "candidate_not_review_ready"
