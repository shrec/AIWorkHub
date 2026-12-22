"""NF-2026-02804: declared checks run in the validation sandbox or are never reused.

``run_declared_checks`` executes candidate code. It now runs each declared
command through ``worker_workspace.run_validations`` -- the runner the declared
validation already uses -- for the request's workspace. When that sandbox
cannot run the command at all, the command runs on the host, the row is marked
``host_unsandboxed`` and no reuse record is written; a stored record that does
not say it was measured in the sandbox is refused on read, so the check reruns.
A command the sandbox ran and that failed is FAILED and never retried on the host.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    host_heavy_slots,
    process_launcher,
    process_launcher_ext13,
    quality_evidence,
    worker_workspace,
)

CHECK_ID = "candidate-tests"
CHANGED = "src/pkg/mod.py"
CHECK_TIMEOUT = 77
IDENTITY = "sha256:" + "e" * 64


@pytest.fixture(autouse=True)
def pinned_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No host slot wait, and a pinned tree identity (no git needed)."""

    monkeypatch.setenv(host_heavy_slots.HELD_ENV, "1")
    monkeypatch.setattr(host_heavy_slots, "default_slots_dir", lambda: tmp_path / "slots")
    monkeypatch.setattr(quality_evidence, "declared_check_tree_identity", lambda _root: IDENTITY)


class FakeRunner:
    """Records each ``run_validations`` call and answers in its row shape.

    It never executes the command, so the host counter proves where it ran.
    """

    def __init__(
        self, *, returncode: int = 0, timed_out: bool = False, raises: Exception | None = None
    ) -> None:
        self.returncode = returncode
        self.timed_out = timed_out
        self.raises = raises
        self.calls: list[tuple[Any, list[str], dict[str, Any]]] = []

    def __call__(self, workspace: Any, commands: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append((workspace, list(commands), dict(kwargs)))
        if self.raises is not None:
            raise self.raises
        row = {
            "command": commands[0],
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "duration_seconds": 3.0,
            "stdout_head": "sandboxed ok",
            "stdout_tail": "sandboxed ok",
            "stdout_truncated": False,
            "stderr_head": "",
            "stderr_tail": "",
            "stderr_truncated": False,
        }
        if self.returncode != 0 or self.timed_out:
            raise worker_workspace.ValidationRunError("validation_failed", [row])
        return [row]


def _counting_command(counter: Path) -> list[str]:
    return [
        sys.executable,
        "-c",
        "import sys; open(sys.argv[1], 'a', encoding='utf-8').write('x')",
        str(counter),
    ]


def _write_config(root: Path, command: list[str]) -> Path:
    config = root / quality_evidence.CONFIG_RELATIVE_PATH
    config.parent.mkdir(parents=True, exist_ok=True)
    check = {"id": CHECK_ID, "kind": "test", "command": command, "timeout_seconds": CHECK_TIMEOUT}
    config.write_text(json.dumps({"checks": [check]}), encoding="utf-8")
    module = root / CHANGED
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("VALUE = 1\n", encoding="utf-8")
    return root


def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _write_config(tmp_path / "canonical", command)
    tree = _write_config(tmp_path / "tree", command)
    return counter, canonical, tree


def _runs(counter: Path) -> int:
    return len(counter.read_text(encoding="utf-8")) if counter.exists() else 0


def _check(tree: Path, canonical: Path, **kwargs: Any) -> quality_evidence.EvidenceCheck:
    rows = quality_evidence.run_declared_checks(
        tree, changed_paths=[CHANGED], policy_root=canonical, **kwargs
    )
    return next(row for row in rows if row.check_id == CHECK_ID)


def _records(canonical: Path) -> list[Path]:
    return sorted(canonical.rglob("declared-check-reuse/*.json"))


def test_a_declared_check_runs_through_the_validation_sandbox_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter, canonical, tree = _setup(tmp_path)
    runner = FakeRunner()
    monkeypatch.setattr(worker_workspace, "run_validations", runner)
    workspace = SimpleNamespace(path=tree)

    first = _check(tree, canonical, sandbox_workspace=workspace)
    second = _check(tree, canonical, sandbox_workspace=workspace)

    # The host never ran it: the sandbox runner did, once, for the workspace.
    assert _runs(counter) == 0
    assert len(runner.calls) == 1
    called_workspace, commands, kwargs = runner.calls[0]
    assert called_workspace is workspace
    assert worker_workspace.validation_argv(commands[0]) == _counting_command(counter)
    assert kwargs["timeout_seconds"] == CHECK_TIMEOUT
    assert first.status == quality_evidence.STATUS_PASSED
    assert "sandboxed ok" in first.summary
    assert first.execution_isolation == quality_evidence.DECLARED_CHECK_SANDBOXED
    assert first.to_dict()["execution_isolation"] == "validation_sandbox"
    # Its record carries the mark, and the second call reuses it.
    (record_path,) = _records(canonical)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["execution_isolation"] == quality_evidence.DECLARED_CHECK_SANDBOXED
    assert "declared_check_reuse=hit" in second.provenance
    assert second.execution_isolation == quality_evidence.DECLARED_CHECK_SANDBOXED


def test_a_sandbox_failure_is_failed_and_never_retried_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter, canonical, tree = _setup(tmp_path)
    monkeypatch.setattr(worker_workspace, "run_validations", FakeRunner(returncode=1))

    row = _check(tree, canonical, sandbox_workspace=SimpleNamespace(path=tree))

    assert row.status == quality_evidence.STATUS_FAILED
    assert row.execution_isolation == quality_evidence.DECLARED_CHECK_SANDBOXED
    assert _runs(counter) == 0
    assert _records(canonical) == []


def test_a_sandbox_timeout_is_a_typed_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter, canonical, tree = _setup(tmp_path)
    monkeypatch.setattr(worker_workspace, "run_validations", FakeRunner(timed_out=True))

    row = _check(tree, canonical, sandbox_workspace=SimpleNamespace(path=tree))

    assert row.status == quality_evidence.STATUS_FAILED and row.timed_out
    assert row.error.startswith("timeout after") and f"limit {CHECK_TIMEOUT}s" in row.error
    assert _runs(counter) == 0
    assert _records(canonical) == []


def _no_workspace(tree: Path) -> dict[str, Any]:
    return {}


def _backend_unavailable(tree: Path) -> dict[str, Any]:
    return {
        "sandbox_workspace": SimpleNamespace(path=tree),
        "runner": FakeRunner(raises=worker_workspace.WorkspaceError("unsupported_sandbox_backend:x")),
    }


def _environment_blocked(tree: Path) -> dict[str, Any]:
    blocked = worker_workspace.ValidationEnvironmentBlocked(
        "validation_environment_blocked:metadata_syscall_denied", [],
        restriction="metadata_syscall_denied",
    )
    return {"sandbox_workspace": SimpleNamespace(path=tree), "runner": FakeRunner(raises=blocked)}


def _workspace_of_another_tree(tree: Path) -> dict[str, Any]:
    return {
        "sandbox_workspace": SimpleNamespace(path=tree.parent / "elsewhere"),
        "runner": FakeRunner(),
    }


@pytest.mark.parametrize(
    "case",
    [_no_workspace, _backend_unavailable, _environment_blocked, _workspace_of_another_tree],
)
def test_a_check_the_sandbox_cannot_run_is_host_unsandboxed_and_never_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Any
) -> None:
    counter, canonical, tree = _setup(tmp_path)
    options = case(tree)
    runner = options.pop("runner", None)
    if runner is not None:
        monkeypatch.setattr(worker_workspace, "run_validations", runner)
    stored_before = quality_evidence.declared_check_reuse_stats().get("stored", 0)

    rows = [_check(tree, canonical, **options) for _ in range(2)]

    # It ran on the host each time, was marked, and nothing was stored.
    assert _runs(counter) == 2
    assert all(row.status == quality_evidence.STATUS_PASSED for row in rows)
    assert all(row.execution_isolation == quality_evidence.HOST_UNSANDBOXED for row in rows)
    assert all(row.to_dict()["execution_isolation"] == "host_unsandboxed" for row in rows)
    assert all("declared_check_reuse" not in row.provenance for row in rows)
    assert _records(canonical) == []
    assert quality_evidence.declared_check_reuse_stats().get("stored", 0) == stored_before


@pytest.mark.parametrize("isolation", [None, quality_evidence.HOST_UNSANDBOXED, "sandboxed"])
def test_a_record_written_unsandboxed_is_refused_on_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolation: str | None
) -> None:
    _counter, canonical, tree = _setup(tmp_path)
    runner = FakeRunner()
    monkeypatch.setattr(worker_workspace, "run_validations", runner)
    workspace = SimpleNamespace(path=tree)
    _check(tree, canonical, sandbox_workspace=workspace)
    (record_path,) = _records(canonical)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    # Otherwise valid: same key, identity, status, freshness. Only the mark differs.
    if isolation is None:
        record.pop("execution_isolation")
    else:
        record["execution_isolation"] = isolation
    record_path.write_text(json.dumps(record), encoding="utf-8")
    refused_before = quality_evidence.declared_check_reuse_stats().get("refused_unsandboxed", 0)

    again = _check(tree, canonical, sandbox_workspace=workspace)

    assert len(runner.calls) == 2
    assert "declared_check_reuse" not in again.provenance
    assert (
        quality_evidence.declared_check_reuse_stats()["refused_unsandboxed"]
        == refused_before + 1
    )
    # The rerun was sandboxed, so it replaced the refused record with a marked one.
    replaced = json.loads(record_path.read_text(encoding="utf-8"))
    assert replaced["execution_isolation"] == quality_evidence.DECLARED_CHECK_SANDBOXED


def test_a_receipt_without_a_workspace_reads_as_host_unsandboxed(tmp_path: Path) -> None:
    """With no workspace ``_run_command_array`` keeps its host run and receipt shape.

    The receipt carries no sandbox mark, and a missing mark is host_unsandboxed.
    """

    receipt: dict[str, Any] = {}
    status, _stdout, _stderr, _duration = quality_evidence._run_command_array(
        [sys.executable, "-c", "pass"], cwd=tmp_path, timeout_seconds=60,
        execution_receipt=receipt,
    )

    assert status == quality_evidence.STATUS_PASSED
    assert "execution_isolation" not in receipt
    isolation = quality_evidence._declared_check_isolation(receipt)
    assert isolation == quality_evidence.HOST_UNSANDBOXED


def test_a_restriction_hit_after_the_candidate_ran_never_reruns_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A candidate that trips a sandbox restriction cannot buy itself a host run."""

    counter, canonical, tree = _setup(tmp_path)
    ran_row = {"command": "x", "returncode": 1, "timed_out": False, "stderr_tail": "denied"}
    blocked = worker_workspace.ValidationEnvironmentBlocked(
        "validation_environment_blocked:metadata_syscall_denied", [ran_row],
        restriction="metadata_syscall_denied",
    )
    monkeypatch.setattr(worker_workspace, "run_validations", FakeRunner(raises=blocked))

    row = _check(tree, canonical, sandbox_workspace=SimpleNamespace(path=tree))

    assert row.status == quality_evidence.STATUS_NOT_AVAILABLE
    assert row.error.startswith("sandbox_environment_blocked:")
    assert _runs(counter) == 0
    assert _records(canonical) == []


def test_the_sandbox_call_does_not_queue_for_a_second_host_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The declared check already holds its slot; the runner is called undecorated."""

    _counter, canonical, tree = _setup(tmp_path)
    inner = FakeRunner()

    def decorated(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("the slotted wrapper must not be entered")

    decorated.__wrapped__ = inner  # type: ignore[attr-defined]
    monkeypatch.setattr(worker_workspace, "run_validations", decorated)

    row = _check(tree, canonical, sandbox_workspace=SimpleNamespace(path=tree))

    assert row.status == quality_evidence.STATUS_PASSED
    assert len(inner.calls) == 1


def test_every_production_gate_call_wires_the_sandbox_workspace() -> None:
    """A production caller that drops ``sandbox_workspace`` runs every check on the host
    and disables reuse; the launcher must pass it at every review-gate call."""

    source = Path(process_launcher.__file__).read_text(encoding="utf-8")
    calls = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_review_ready_quality_gate"
    ]

    assert calls, "process_launcher no longer calls run_review_ready_quality_gate"
    missing = [
        node.lineno
        for node in calls
        if not any(kw.arg == "sandbox_workspace" for kw in node.keywords)
    ]
    assert missing == [], f"run_review_ready_quality_gate without sandbox_workspace at {missing}"


def test_card_or_metadata_degrades_to_metadata_when_the_card_is_unreadable() -> None:
    def unreadable(_task_id: str) -> dict[str, Any]:
        raise RuntimeError("taskctl unavailable")

    metadata = {"task_id": "T-1", "topic": "x"}
    manager = SimpleNamespace(_show_task=unreadable)

    card = process_launcher_ext13.card_or_metadata(manager, metadata)

    assert card == metadata
    assert card is not metadata
