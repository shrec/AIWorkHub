"""NF-2026-01033: reroute accepts a retained candidate after an add-only amendment.

``reject_review --to pending --allowed-writes-amendment`` appends paths after the
predecessor's scope.  The retained-candidate verifier must accept exactly "the
predecessor scope as an ordered prefix, plus appended entries" and refuse any
removal, reorder, replacement or shorter list.  Retained changed paths must
still lie inside the PREDECESSOR scope.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from aiworkhub import core, task_store, worker_workspace

_SIBLING = Path(__file__).with_name("test_terminal_retry_reconciliation.py")
_SPEC = importlib.util.spec_from_file_location("nf01033_terminal_retry_fixtures", _SIBLING)
assert _SPEC is not None and _SPEC.loader is not None
_TRR = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_TRR)

coordinator_repo = _TRR.coordinator_repo

SCOPE_MISMATCH = "reroute_retained_candidate_scope_mismatch"
PREDECESSOR_SCOPE = ["out/result.json"]
APPENDED = ["out/extra_one.json", "docs/extra_two.md"]


def _amended(base: list[str], paths: list[str]) -> list[str]:
    """Run the real add-only appender and return the resulting card scope."""
    card = {"task_id": "AMEND_CARD", "allowed_writes": list(base)}
    applied = task_store.apply_allowed_writes_amendment(
        card, paths, actor="manager", request_id="c" * 32
    )
    assert applied == paths
    return list(card["allowed_writes"])


def _verify(coordinator_repo: Path, monkeypatch, *, allowed_writes, task_id, **kwargs):
    predecessor = kwargs.pop("predecessor", None) or _TRR._retained_predecessor(
        coordinator_repo, task_id=task_id
    )
    monkeypatch.setattr(
        worker_workspace, "changed_paths", lambda _w, **_k: ["out/result.json"]
    )
    card = {
        "task_id": task_id,
        "allowed_writes": allowed_writes,
        "rework_predecessor": predecessor,
    }
    return core._verified_retained_predecessor_receipt(
        card, task_id=task_id, **kwargs
    )


def test_reroute_after_reject_amendment_preserves_retained_candidate(
    coordinator_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "REROUTE_AFTER_AMENDMENT"
    predecessor = _TRR._retained_predecessor(coordinator_repo, task_id=task_id)
    monkeypatch.setattr(
        worker_workspace, "changed_paths", lambda _w, **_k: ["out/result.json"]
    )
    _TRR._insert_pending_reroutable(
        coordinator_repo,
        task_id=task_id,
        rework_predecessor=predecessor,
        card_overrides={"allowed_writes": _amended(PREDECESSOR_SCOPE, APPENDED)},
    )

    result = core.reroute_launch_identity(
        task_id,
        from_runner="claude_sonnet-4.6",
        to_runner="claude_sonnet-5",
        to_adapter_id="claude_cli",
        to_model="sonnet",
    )

    assert result["ok"] is True, result
    row = _TRR._row(coordinator_repo, task_id)
    assert row["runner"] == "claude_sonnet-5"
    card = json.loads(row["card_json"])
    assert card["allowed_writes"] == PREDECESSOR_SCOPE + APPENDED
    assert card["rework_predecessor"] == predecessor
    receipt = card["identity_reroute"]
    assert receipt["retained_candidate_preserved"] is True
    assert receipt["scope_widened_by"] == APPENDED


def test_receipt_records_widening_and_empty_list_when_unchanged(
    coordinator_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    widened, error = _verify(
        coordinator_repo,
        monkeypatch,
        task_id="RECEIPT_WIDENED",
        allowed_writes=_amended(PREDECESSOR_SCOPE, APPENDED),
    )
    assert error is None, error
    assert widened["scope_widened_by"] == APPENDED

    unchanged, error = _verify(
        coordinator_repo,
        monkeypatch,
        task_id="RECEIPT_UNCHANGED",
        allowed_writes=list(PREDECESSOR_SCOPE),
    )
    assert error is None, error
    assert unchanged["scope_widened_by"] == []


def _two_entry_predecessor(repo: Path, task_id: str) -> dict:
    predecessor = _TRR._retained_predecessor(repo, task_id=task_id)
    predecessor["workspace"]["allowed_writes"] = ["out/result.json", "out/second.json"]
    return predecessor


@pytest.mark.parametrize(
    ("label", "card_scope"),
    [
        ("dropped_entry", ["out/result.json", "out/extra_one.json"]),
        ("reordered", ["out/second.json", "out/result.json", "out/extra_one.json"]),
        ("replaced", ["out/result.json", "out/other.json", "out/extra_one.json"]),
        ("shorter", ["out/result.json"]),
        ("empty", []),
    ],
)
def test_narrowing_reordering_or_replacing_scope_still_refuses(
    coordinator_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    card_scope: list[str],
) -> None:
    task_id = f"SCOPE_REFUSED_{label.upper()}"
    result = _verify(
        coordinator_repo,
        monkeypatch,
        task_id=task_id,
        allowed_writes=card_scope,
        predecessor=_two_entry_predecessor(coordinator_repo, task_id),
    )
    assert result == (None, SCOPE_MISMATCH)


def test_non_list_scope_still_refuses(
    coordinator_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _verify(
        coordinator_repo,
        monkeypatch,
        task_id="SCOPE_NOT_LIST",
        allowed_writes="out/result.json",
    )
    assert result == (None, SCOPE_MISMATCH)


@pytest.mark.parametrize("bad", ["../escape.py", "/abs/path.py", ".git/config"])
def test_malformed_appended_entry_refuses(
    coordinator_repo: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    result = _verify(
        coordinator_repo,
        monkeypatch,
        task_id="SCOPE_BAD_APPEND",
        allowed_writes=PREDECESSOR_SCOPE + [bad],
    )
    assert result == (None, SCOPE_MISMATCH)


def test_retained_path_outside_predecessor_scope_refuses_despite_amendment(
    coordinator_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "SCOPE_OUTSIDE_PREDECESSOR"
    predecessor = _TRR._retained_predecessor(coordinator_repo, task_id=task_id)
    extra = Path(predecessor["workspace"]["path"]) / "out" / "extra_one.json"
    extra.write_bytes(b"extra\n")
    predecessor["changed_path_hashes"]["out/extra_one.json"] = hashlib.sha256(
        b"extra\n"
    ).hexdigest()
    monkeypatch.setattr(
        worker_workspace,
        "changed_paths",
        lambda _w, **_k: ["out/result.json", "out/extra_one.json"],
    )
    card = {
        "task_id": task_id,
        "allowed_writes": _amended(PREDECESSOR_SCOPE, ["out/extra_one.json"]),
        "rework_predecessor": predecessor,
    }
    result = core._verified_retained_predecessor_receipt(
        card, task_id=task_id, validation_replay_receipt={"authorized": True}
    )
    assert result == (None, SCOPE_MISMATCH)
