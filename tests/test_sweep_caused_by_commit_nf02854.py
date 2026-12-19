"""NF-2026-02854: a sweep's ``caused_by`` names the accept's own commit, not its parent.

The accept stamps its queue entry BEFORE its auto-commit runs, so HEAD at that moment is
the commit's parent. The stamp keeps that HEAD as ``canonical_head_before`` and leaves
``promoted_commit`` unset (``accept_commit_state`` pending); a red sweep finds the accept's
own commit, up to the swept HEAD, by its ``AIWorkHub-Request`` trailer and stores it. With
no such commit (skipped, failed or not yet landed) the entry stays pending, and an
unanswered lookup reads lookup_failed; HEAD is never named. No native git:
``_workspace._run`` answers the one ``git log`` shape from canned data.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_commit
from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import WorkspaceError

_BEFORE = "a" * 40  # canonical HEAD when the accept stamped its entry: the commit's parent
_COMMIT = "b" * 40  # the accept's own auto-commit
_OTHER = "c" * 40  # another card's commit that landed meanwhile
_SWEPT = "d" * 40  # the HEAD a red sweep ran against
_REQUEST = "req-1"
_TEST = "tests/test_a.py"


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


class _Log:
    """``worker_workspace._run`` answering ``git log`` with ``commits`` as (oid, body) pairs.

    ``after_sweep`` commits landed after the swept HEAD, so only a range ending at the live
    ``HEAD`` lists them.
    """

    def __init__(
        self,
        commits: list[tuple[str, str]],
        returncode: int = 0,
        after_sweep: list[tuple[str, str]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.commits = commits
        self.returncode = returncode
        self.after_sweep = after_sweep or []
        self.error = error
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        self.calls.append(argv)
        assert argv[:2] == ["git", "log"], argv
        base, _sep, tip = argv[-1].partition("..")
        assert base == _BEFORE, argv
        if self.error is not None:
            raise self.error
        listed = self.commits + (self.after_sweep if tip == "HEAD" else [])
        out = "".join(f"{oid}\x1f{body}\x1e\n" for oid, body in listed)
        return SimpleNamespace(returncode=self.returncode, stdout=out, stderr="")


def _body(request_id: str = _REQUEST) -> str:
    return f"feat: x\n\nAIWorkHub-Task: t-1\n{sweep.ACCEPT_REQUEST_TRAILER}{request_id}\n"


def _stamped(hub: Path, monkeypatch: pytest.MonkeyPatch, request_id: str = _REQUEST) -> dict[str, Any]:
    """The entry as the accept leaves it: enqueued, then stamped by ``after_promotion``."""
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _BEFORE)
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-1", canonical_head=_BEFORE,
        changed_paths=["src/x.py"], tests=[_TEST],
    )
    sweep.after_promotion(hub, request_id, execute=lambda _tests: {}, start=lambda _job: None)
    [entry] = sweep.queued_entries(hub)
    return entry


def _red(
    hub: Path, run: _Log, monkeypatch: pytest.MonkeyPatch, *, covered: bool = True
) -> dict[str, Any]:
    """A red sweep of ``_SWEPT``; ``covered=False`` keeps the entry queued afterwards."""
    monkeypatch.setattr(sweep._workspace, "_run", run)
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _SWEPT)
    failure = WorkspaceError(
        neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps({"failed": [f"{_TEST}::test_x"]})
    )

    def execute(_tests: tuple[str, ...]) -> Any:
        raise failure

    result = sweep.run_sweep(hub, execute=execute, contains=lambda _repo, _commit, _head: covered)
    assert result["status"] == sweep.STATUS_RED
    record = json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))
    [row] = record["needfix"]["caused_by"]
    return row


def _queued(hub: Path) -> dict[str, Any]:
    """The accept's own entry, as it now reads on disk."""
    [entry] = [row for row in sweep.queued_entries(hub) if row["request_id"] == _REQUEST]
    return entry


def test_stamp_keeps_the_parent_as_head_before_and_names_no_commit(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _stamped(hub, monkeypatch)
    assert entry["promoted"] is True and entry["promoted_commit"] is None
    assert entry["canonical_head_before"] == _BEFORE
    assert entry["accept_commit_state"] == sweep.ACCEPT_COMMIT_PENDING


def test_red_sweep_blames_the_accepts_own_commit_not_its_parent(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamped(hub, monkeypatch)
    row = _red(hub, _Log([(_OTHER, _body("req-other")), (_COMMIT, _body())]), monkeypatch)
    assert row["request_id"] == _REQUEST
    assert row["promoted_commit"] == _COMMIT != _BEFORE
    assert row["canonical_head_before"] == _BEFORE
    assert row["accept_commit_state"] == sweep.ACCEPT_COMMIT_COMMITTED


def test_a_skipped_or_failed_commit_is_named_not_replaced_by_head(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamped(hub, monkeypatch)
    row = _red(hub, _Log([(_OTHER, _body("req-other"))]), monkeypatch)
    assert row["promoted_commit"] is None
    assert row["accept_commit_state"] == sweep.ACCEPT_COMMIT_PENDING
    assert row["canonical_head_before"] == _BEFORE


@pytest.mark.parametrize("failure", ["nonzero", "raises"])
def test_an_unanswered_lookup_reads_as_lookup_failed_and_is_retried(
    hub: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _stamped(hub, monkeypatch)
    run = _Log(
        [(_COMMIT, _body())],
        returncode=128 if failure == "nonzero" else 0,
        error=OSError("git unavailable") if failure == "raises" else None,
    )
    row = _red(hub, run, monkeypatch, covered=False)
    assert row["promoted_commit"] is None
    assert row["accept_commit_state"] == sweep.ACCEPT_COMMIT_LOOKUP_FAILED
    entry = _queued(hub)
    assert entry["promoted_commit"] is None
    assert entry["accept_commit_state"] == sweep.ACCEPT_COMMIT_PENDING


def test_a_commit_landed_after_the_swept_head_is_not_blamed(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamped(hub, monkeypatch)
    run = _Log([], after_sweep=[(_COMMIT, _body())])
    row = _red(hub, run, monkeypatch, covered=False)
    assert [argv[-1] for argv in run.calls] == [f"{_BEFORE}..{_SWEPT}"]
    assert row["promoted_commit"] is None
    assert row["accept_commit_state"] == sweep.ACCEPT_COMMIT_PENDING
    assert _queued(hub)["accept_commit_state"] == sweep.ACCEPT_COMMIT_PENDING


def test_a_found_commit_is_written_back_and_not_looked_up_again(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamped(hub, monkeypatch)
    run = _Log([(_COMMIT, _body())])
    _red(hub, run, monkeypatch, covered=False)
    entry = _queued(hub)
    assert entry["promoted_commit"] == _COMMIT
    assert entry["accept_commit_state"] == sweep.ACCEPT_COMMIT_COMMITTED
    assert entry["canonical_head_before"] == _BEFORE
    assert _red(hub, run, monkeypatch, covered=False)["promoted_commit"] == _COMMIT
    assert len(run.calls) == 1


def test_an_unknown_swept_head_looks_nothing_up(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _stamped(hub, monkeypatch)
    run = _Log([(_COMMIT, _body())])
    monkeypatch.setattr(sweep._workspace, "_run", run)
    [row] = sweep._caused_by([entry], repo=hub, sweep_head=None)
    assert row["promoted_commit"] is None
    assert row["accept_commit_state"] == sweep.ACCEPT_COMMIT_PENDING
    assert run.calls == []


def test_lookup_matches_the_trailer_line_exactly(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``req-1`` is a prefix of ``req-10``: only the exact trailer line names the request.
    monkeypatch.setattr(sweep._workspace, "_run", _Log([(_OTHER, _body("req-10"))]))
    pending = (None, sweep.ACCEPT_COMMIT_PENDING)
    assert sweep.accept_commit_oid(hub, "req-1", _BEFORE, _SWEPT) == pending
    both = _Log([(_OTHER, _body("req-10")), (_COMMIT, _body("req-1"))])
    monkeypatch.setattr(sweep._workspace, "_run", both)
    committed = (_COMMIT, sweep.ACCEPT_COMMIT_COMMITTED)
    assert sweep.accept_commit_oid(hub, "req-1", _BEFORE, _SWEPT) == committed
    unusable = (None, sweep.ACCEPT_COMMIT_LOOKUP_FAILED)
    assert sweep.accept_commit_oid(hub, "req-1", "not-an-oid", _SWEPT) == unusable
    assert sweep.accept_commit_oid(hub, "", _BEFORE, _SWEPT) == unusable


def test_pending_entry_still_gates_on_its_parent_and_a_green_sweep_drains_it(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamped(hub, monkeypatch)
    seen: list[tuple[str, str]] = []

    def contains(_repo: Any, commit: str, head: str) -> bool:
        seen.append((commit, head))
        return True

    result = sweep.run_sweep(
        hub, execute=lambda _tests: {"passed": True, "sweep_head": _COMMIT}, contains=contains
    )
    assert result["status"] == sweep.STATUS_GREEN and result["drained_count"] == 1
    assert seen == [(_BEFORE, _COMMIT)] and sweep.queued_entries(hub) == []


def test_trailer_constant_is_the_one_accept_commit_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        accept_commit, "_git", lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
    )
    lines = accept_commit._trailers(
        Path("."), "subject", task_id="t-1", request_id=_REQUEST, needfix_id=None
    )
    assert sweep.ACCEPT_REQUEST_TRAILER + _REQUEST in lines
