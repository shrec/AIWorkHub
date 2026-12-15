"""NF-2026-02697: the base-pin janitor builds the sealed reviewer index once.

``_janitor_base_pins`` asks "is a reviewer running?" once per terminal
request.  Each answer used to re-parse the whole process ledger through
``process_event_ledger.sealed_request_field`` (O(N^2) per sweep).  It now
builds :func:`process_launcher._sealed_attempts_index` once, lazily, and
every answer stays identical to the per-call path.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from aiworkhub import process_launcher, storage_retention

_REAL_LIVE_LENS_REVIEWERS = process_launcher.ProcessManager._live_lens_reviewers
_LENSES = ("correctness", "security")


def _seal(task_id: str, request_id: str, lens: str) -> dict[str, str]:
    return {"target_task_id": task_id, "target_request_id": request_id, "lens": lens}


def _fixture(terminal: int = 24) -> tuple[dict[str, Any], dict[str, Any]]:
    """``latest`` and the ledger seal projection, covering every row shape."""

    latest: dict[str, Any] = {}
    seals: dict[str, Any] = {}
    for n in range(terminal):
        rid = f"req-{n:03d}"
        latest[rid] = {"state": "finished", "task_id": f"T-{n:03d}", "pid": 0}
        lens = _LENSES[n % 2]
        if n % 3 == 0:
            # Attempt lives only in the ledger seal projection (running row).
            rev = f"rev-seal-{n:03d}"
            latest[rev] = {"topic": "quality_review", "state": "running"}
            seals[rev] = _seal(f"T-{n:03d}", rid, lens)
        elif n % 3 == 1:
            # Inline attempt on a terminal reviewer row.
            rev = f"rev-inline-{n:03d}"
            latest[rev] = {
                "topic": "quality_review", "state": "finished",
                "quality_review_attempt": _seal(f"T-{n:03d}", rid, lens),
            }
        if n % 4 == 0:
            # A second attempt on the same target with the other lens.
            rev = f"rev-second-{n:03d}"
            latest[rev] = {
                "topic": "quality_review", "state": "running",
                "quality_review_attempt": _seal(f"T-{n:03d}", rid, _LENSES[(n + 1) % 2]),
            }
    # Non-quality_review rows (one even carries an attempt), non-Mapping rows,
    # a quality_review row with no seal anywhere and an inline non-Mapping
    # attempt that falls back to the seal projection.
    latest["worker-with-attempt"] = {
        "topic": "worker", "state": "finished",
        "quality_review_attempt": _seal("T-000", "req-000", _LENSES[0]),
    }
    latest["not-a-mapping"] = ["quality_review"]
    latest["none-row"] = None
    latest["rev-unsealed"] = {"topic": "quality_review", "state": "running"}
    latest["rev-bad-inline"] = {
        "topic": "quality_review", "state": "running", "quality_review_attempt": "x",
    }
    seals["rev-bad-inline"] = _seal("T-001", "req-001", _LENSES[1])
    seals["not-a-mapping"] = _seal("T-000", "req-000", _LENSES[0])
    return latest, seals


def _targets(latest: Mapping[str, Any]) -> list[tuple[str, str]]:
    targets = [
        (str(event["task_id"]), rid) for rid, event in latest.items()
        if isinstance(event, Mapping) and event.get("task_id")
    ]
    return targets + [("T-000", "req-001"), ("", ""), ("T-missing", "req-missing")]


_SEALS: dict[str, Any] = {}


@pytest.fixture
def ledger_calls(monkeypatch) -> Any:
    """Count ``sealed_request_field`` reads; it returns the current ``_SEALS``."""

    calls: list[tuple[Path, str]] = []
    _SEALS.clear()

    def fake_sealed_request_field(path: Path, field: str) -> dict[str, Any]:
        calls.append((path, field))
        return dict(_SEALS)

    monkeypatch.setattr(
        process_launcher.process_event_ledger, "sealed_request_field",
        fake_sealed_request_field,
    )
    yield calls
    _SEALS.clear()


class _Proc:
    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def poll(self) -> int | None:
        return None if self._alive else 0


class FakeManager:
    """Delegates reviewer liveness to the real ``_live_lens_reviewers``."""

    _live_lens_reviewers = _REAL_LIVE_LENS_REVIEWERS

    def __init__(self, repo: Path, *, latest: Mapping[str, Any] | None = None,
                 log: Path | None = None, running: tuple[str, ...] = ()) -> None:
        self.repo = repo
        self.process_log_path = log if log is not None else repo / "process.jsonl"
        self._latest = dict(latest or {})
        self._live = {
            rid: SimpleNamespace(request_id=rid, process=_Proc(True)) for rid in running
        }
        self._live["dead"] = SimpleNamespace(request_id="dead-child", process=_Proc(False))

    def _latest_by_request(self) -> dict[str, Any]:
        return self._latest

    def _active_request_ids(self, _latest: Any) -> set[str]:
        return set()

    def _reviewer_event_live(self, event: Mapping[str, Any]) -> bool:
        return str(event.get("state") or "") == "running"


def _set_seals(seals: Mapping[str, Any]) -> None:
    _SEALS.clear()
    _SEALS.update(seals)


def test_index_rows_equal_sealed_lens_attempts_for_every_target(
    tmp_path: Path, ledger_calls: list[Any]
) -> None:
    latest, seals = _fixture()
    _set_seals(seals)
    log = tmp_path / "process.jsonl"

    index = process_launcher._sealed_attempts_index(latest, log)
    assert len(ledger_calls) == 1
    assert ledger_calls[0] == (log, "quality_review_attempt")

    for task_id, request_id in _targets(latest):
        for lens in (None, *_LENSES):
            expected = process_launcher._sealed_lens_attempts(
                latest, task_id, request_id, lens, log
            )
            from_index = [
                row for row in index.get((task_id, request_id), [])
                if lens is None or row[1]["quality_review_attempt"].get("lens") == lens
            ]
            assert from_index == expected, (task_id, request_id, lens)
    # The fixture exercises the seal fallback and the inline path.
    all_rows = [rid for rows in index.values() for rid, _event in rows]
    assert any(rid.startswith("rev-seal-") for rid in all_rows)
    assert any(rid.startswith("rev-inline-") for rid in all_rows)
    assert "rev-bad-inline" in all_rows
    assert "worker-with-attempt" not in all_rows and "not-a-mapping" not in all_rows
    assert "rev-unsealed" not in all_rows


def test_index_without_ledger_path_never_reads_the_ledger(ledger_calls: list[Any]) -> None:
    latest, seals = _fixture()
    _set_seals(seals)
    index = process_launcher._sealed_attempts_index(latest, None)
    assert ledger_calls == []
    for task_id, request_id in _targets(latest):
        expected = process_launcher._sealed_lens_attempts(
            latest, task_id, request_id, None, None
        )
        assert index.get((task_id, request_id), []) == expected


def test_live_lens_reviewers_with_index_matches_without(
    tmp_path: Path, ledger_calls: list[Any]
) -> None:
    latest, seals = _fixture()
    _set_seals(seals)
    manager = FakeManager(tmp_path, latest=latest, running=("rev-inline-001",))
    index = process_launcher._sealed_attempts_index(latest, manager.process_log_path)
    seen_live = 0
    for task_id, request_id in _targets(latest):
        for lens in (None, *_LENSES):
            plain = manager._live_lens_reviewers(latest, task_id, request_id, lens)
            indexed = manager._live_lens_reviewers(
                latest, task_id, request_id, lens, index=index
            )
            assert indexed == plain, (task_id, request_id, lens)
            seen_live += len(plain)
    assert seen_live > 0
    # The terminal inline attempt is live only through the running set.
    assert [rid for rid, _e in manager._live_lens_reviewers(
        latest, "T-001", "req-001", index=index
    )] == ["rev-inline-001", "rev-bad-inline"]


def _run_janitor(
    tmp_path: Path, monkeypatch, latest: Mapping[str, Any]
) -> dict[str, Any]:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    log = tmp_path / "process.jsonl"
    log.write_text("", encoding="utf-8")

    def make(*_args: Any, **_kwargs: Any) -> FakeManager:
        return FakeManager(repo, latest=latest, log=log)

    monkeypatch.setattr(process_launcher, "ProcessManager", make)
    monkeypatch.setattr(process_launcher, "_process_proven_dead", lambda _p, _t: True)
    monkeypatch.setattr(
        storage_retention, "_protected_attempt_ids",
        lambda _root: ({}, True, {}, set(), set()),
    )
    monkeypatch.setattr(
        process_launcher, "GC_CANDIDATE_PROCESS_STATES", frozenset({"finished"}),
    )
    return storage_retention._janitor_base_pins(repo)


def test_janitor_sweep_reads_the_seal_projection_at_most_once(
    tmp_path: Path, monkeypatch, ledger_calls: list[Any]
) -> None:
    latest, seals = _fixture(terminal=24)
    _set_seals(seals)
    terminal = [
        rid for rid, event in latest.items()
        if isinstance(event, Mapping) and event.get("state") == "finished"
        and event.get("task_id")
    ]
    assert len(terminal) >= 20

    result = _run_janitor(tmp_path, monkeypatch, latest)

    assert len(ledger_calls) <= 1
    assert ledger_calls == [(tmp_path / "process.jsonl", "quality_review_attempt")]
    reasons = {row["request_id"]: row["reason"] for row in result["skipped"]}
    # Same verdict as the per-target path, request by request.
    for rid in terminal:
        task_id = str(latest[rid]["task_id"])
        live = [
            row for row in process_launcher._sealed_lens_attempts(
                latest, task_id, rid, None, tmp_path / "process.jsonl"
            )
            if row[1].get("state") == "running"
        ]
        expected = "reviewer_running" if live else "metadata_missing"
        assert reasons[rid] == expected, rid
    assert "reviewer_running" in reasons.values()
    assert "metadata_missing" in reasons.values()


def test_janitor_sweep_without_candidates_never_reads_the_ledger(
    tmp_path: Path, monkeypatch, ledger_calls: list[Any]
) -> None:
    latest, seals = _fixture(terminal=24)
    _set_seals(seals)
    # No GC candidate at all: every finished row (requests, terminal
    # reviewers, workers) is review_ready, so no reviewer question is asked.
    for event in latest.values():
        if isinstance(event, dict) and event.get("state") == "finished":
            event["state"] = "review_ready"

    result = _run_janitor(tmp_path, monkeypatch, latest)

    assert ledger_calls == []
    assert result["skipped_by_reason"].get("review_ready", 0) >= 20
