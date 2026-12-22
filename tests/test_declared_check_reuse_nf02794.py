"""NF-2026-02794: digest-keyed reuse and host-slot hold for declared checks.

A whole-project declared check ran three times per card (review_ready, the
accept union gate, the accept final fold). ``run_declared_checks`` now reuses
a PASSED result when the check identity and the content identity of the tree
it runs in are unchanged, and every executed declared command holds a host
heavy slot at the caller's priority class. Fail closed: a changed tracked or
untracked byte, a failed or timed-out prior result, an identity probe that
raises, or a tree that is not its own git toplevel all run the command again;
without ``toolchain_root``/``policy_root`` there is no reuse and no write.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from aiworkhub import host_heavy_slots, quality_evidence, worker_workspace

CONFIG = ".aiworkhub/quality.json"
MODULE_PATH = "src/pkg/mod.py"
CHECK_ID = "whole-project"
REUSE_DIRNAME = "declared-check-reuse"
_GIT = shutil.which("git")
# Tests that create repositories or probe a tree's identity need native git with
# a resolvable cwd; the shared conftest fixture skips them on a host without it.
requires_native_git = pytest.mark.usefixtures("native_git_cwd_or_skip")


@pytest.fixture(autouse=True)
def isolated_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private home, git config and slots dir; no slot unless a test drops HELD_ENV."""

    if _GIT is None:
        pytest.skip("git executable unavailable: tree identity lists the tree with git")
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(host_heavy_slots.HELD_ENV, "1")
    monkeypatch.setattr(host_heavy_slots, "default_slots_dir", lambda: tmp_path / "slots")
    return home


def _sandbox(tree: Path) -> SimpleNamespace:
    """The workspace handle whose validation sandbox runs ``tree``'s checks."""

    return SimpleNamespace(path=tree)


def _stream_fields(name: str, text: str) -> dict[str, Any]:
    return {
        f"{name}_head": text[:4_096],
        f"{name}_tail": text[-4_096:],
        f"{name}_truncated": len(text) > 8_192,
    }


@pytest.fixture(autouse=True)
def host_validation_sandbox(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """NF-2026-02804: a stand-in for ``worker_workspace.run_validations``.

    It runs the one command on this host in the workspace path and answers in
    the runner's own row shape (raising ``ValidationRunError`` on a non-zero
    exit), so the declared-check path, its reuse write and its reuse read are
    exercised exactly as a sandboxed run reaches them.
    """

    ran: list[str] = []

    def fake_run_validations(
        workspace: Any, commands: list[str], **_kwargs: Any
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for command in commands:
            ran.append(command)
            completed = subprocess.run(
                worker_workspace.validation_argv(command),
                cwd=str(workspace.path),
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
            rows.append({
                "command": command,
                "returncode": completed.returncode,
                "timed_out": False,
                "duration_seconds": 0.01,
                **_stream_fields("stdout", completed.stdout),
                **_stream_fields("stderr", completed.stderr),
            })
        if any(row["returncode"] != 0 for row in rows):
            raise worker_workspace.ValidationRunError("validation_failed", rows)
        return rows

    monkeypatch.setattr(worker_workspace, "run_validations", fake_run_validations)
    return ran


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(root: Path, *args: str) -> None:
    completed = subprocess.run(
        [str(_GIT), "-c", "core.autocrlf=false", "-C", str(root), *args],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=False,
    )
    assert completed.returncode == 0, (
        f"git {' '.join(args)} exited {completed.returncode}: "
        f"{completed.stderr.decode('utf-8', 'replace')[:400]}"
    )


def _counting_command(counter: Path, *, exit_code: int = 0) -> list[str]:
    """Append one byte to ``counter`` (outside every tree), then exit."""

    return [
        sys.executable,
        "-c",
        "import sys; open(sys.argv[1], 'a', encoding='utf-8').write('x'); "
        "raise SystemExit(int(sys.argv[2]))",
        str(counter),
        str(exit_code),
    ]


def _tree(
    root: Path,
    command: list[str],
    *,
    module_text: str = "VALUE = 1\n",
    timeout_seconds: int | None = None,
    git: bool = True,
) -> Path:
    check: dict[str, Any] = {"id": CHECK_ID, "kind": "test", "command": command}
    if timeout_seconds is not None:
        check["timeout_seconds"] = timeout_seconds
    _write(root, CONFIG, json.dumps({"checks": [check]}))
    _write(root, MODULE_PATH, module_text)
    _write(root, ".gitignore", "__pycache__/\n")
    if git:
        _git(root, "init", "-q")
        _git(root, "add", "--", CONFIG, MODULE_PATH, ".gitignore")
    return root


def _runs(counter: Path) -> int:
    return len(counter.read_text(encoding="utf-8")) if counter.exists() else 0


def _declared(tree: Path, **kwargs: Any) -> quality_evidence.EvidenceCheck:
    # NF-2026-02804: only a sandboxed run is reused; the autouse fake sandbox runs it.
    kwargs.setdefault("sandbox_workspace", _sandbox(tree))
    rows = quality_evidence.run_declared_checks(tree, changed_paths=[MODULE_PATH], **kwargs)
    return next(row for row in rows if row.check_id == CHECK_ID)


def _reuse_dirs(root: Path) -> list[Path]:
    return [path for path in root.rglob(REUSE_DIRNAME) if path.is_dir()]


@requires_native_git
def test_identical_trees_run_the_declared_command_once(
    tmp_path: Path, isolated_host: Path
) -> None:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _tree(tmp_path / "canonical", command)
    first_tree = _tree(tmp_path / "first", command)
    second_tree = _tree(tmp_path / "second", command)
    hits_before = quality_evidence.declared_check_reuse_stats()["hit"]

    gates = [
        quality_evidence.run_completion_quality_gate(
            tree, changed_paths=[MODULE_PATH], policy_root=None, baseline_root=canonical,
            sandbox_workspace=_sandbox(tree),
        )
        for tree in (first_tree, second_tree)
    ]

    assert _runs(counter) == 1
    first, second = (
        next(row for row in gate["checks"] if row["check_id"] == CHECK_ID) for gate in gates
    )
    assert first["status"] == second["status"] == "passed", (first, second)
    assert "declared_check_reuse" not in first["provenance"]
    identity = quality_evidence.declared_check_tree_identity(second_tree)
    assert identity == quality_evidence.declared_check_tree_identity(first_tree)
    assert identity.startswith("sha256:")
    assert (
        f":declared_check_reuse=hit:source_tree_identity={identity}" in second["provenance"]
    )
    assert f"cwd={second_tree}" in second["provenance"]
    assert second["executed_command"] == first["executed_command"]
    assert quality_evidence.declared_check_reuse_stats()["hit"] == hits_before + 1
    # The cache lives under the toolchain root only; the validation trees and
    # the host (home) gain nothing.
    assert _reuse_dirs(canonical) and len(list(_reuse_dirs(canonical)[0].glob("*.json"))) == 1
    assert not _reuse_dirs(first_tree) and not _reuse_dirs(second_tree)
    assert not any(isolated_host.iterdir())


def _change_tracked_byte(tree: Path) -> None:
    _write(tree, MODULE_PATH, "VALUE = 2\n")


def _add_untracked_file(tree: Path) -> None:
    _write(tree, "notes.txt", "x")


def _delete_tracked_file(tree: Path) -> None:
    (tree / MODULE_PATH).unlink()


@requires_native_git
@pytest.mark.parametrize(
    "mutate", [_change_tracked_byte, _add_untracked_file, _delete_tracked_file]
)
def test_one_changed_byte_runs_the_command_again(
    tmp_path: Path, mutate: Callable[[Path], None]
) -> None:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _tree(tmp_path / "canonical", command)
    tree = _tree(tmp_path / "tree", command)

    first = _declared(tree, toolchain_root=canonical)
    again = _declared(tree, toolchain_root=canonical)
    assert _runs(counter) == 1
    assert "declared_check_reuse=hit" in again.provenance

    mutate(tree)
    changed = _declared(tree, toolchain_root=canonical)

    assert _runs(counter) == 2
    assert first.status == changed.status == "passed"
    assert "declared_check_reuse" not in changed.provenance


@requires_native_git
def test_a_failed_prior_result_is_never_reused(tmp_path: Path) -> None:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter, exit_code=1)
    canonical = _tree(tmp_path / "canonical", command)
    tree = _tree(tmp_path / "tree", command)

    rows = [_declared(tree, toolchain_root=canonical) for _ in range(2)]

    assert _runs(counter) == 2
    assert [row.status for row in rows] == ["failed", "failed"]
    assert all("declared_check_reuse" not in row.provenance for row in rows)
    assert not any(directory.iterdir() for directory in _reuse_dirs(canonical))


@requires_native_git
def test_a_timed_out_prior_result_is_never_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def timing_out(command: Any, **kwargs: Any) -> tuple[str, str, str, float]:
        calls.append(tuple(command))
        marker = "timeout after 1.0s (limit 1s)"
        kwargs["execution_receipt"]["timeout_line"] = marker
        return quality_evidence.STATUS_FAILED, "", marker, 1.0

    monkeypatch.setattr(quality_evidence, "_run_command_array", timing_out)
    command = _counting_command(tmp_path / "counter.txt")
    canonical = _tree(tmp_path / "canonical", command)
    tree = _tree(tmp_path / "tree", command)

    rows = [_declared(tree, toolchain_root=canonical) for _ in range(2)]

    assert len(calls) == 2
    assert all(row.timed_out and row.status == "failed" for row in rows)
    assert not any(directory.iterdir() for directory in _reuse_dirs(canonical))


@requires_native_git
def test_an_identity_probe_that_raises_runs_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _tree(tmp_path / "canonical", command)
    tree = _tree(tmp_path / "tree", command)
    _declared(tree, toolchain_root=canonical)  # a stored, valid passed entry
    assert _runs(counter) == 1
    unavailable_before = quality_evidence.declared_check_reuse_stats()["unavailable"]

    def broken_probe(root: Path) -> str:
        raise RuntimeError("probe failed")

    monkeypatch.setattr(quality_evidence, "declared_check_tree_identity", broken_probe)
    rows = [_declared(tree, toolchain_root=canonical) for _ in range(2)]

    assert _runs(counter) == 3
    assert all(row.status == "passed" for row in rows)
    assert all("declared_check_reuse" not in row.provenance for row in rows)
    assert (
        quality_evidence.declared_check_reuse_stats()["unavailable"]
        == unavailable_before + 2
    )


@requires_native_git
def test_a_tree_that_is_not_its_own_git_toplevel_is_never_reused(tmp_path: Path) -> None:
    """An ignored directory inside an enclosing repo lists as empty: unknown identity."""

    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _tree(tmp_path / "canonical", command)
    outer = tmp_path / "outer"
    _write(outer, ".gitignore", "inner-*/\n")
    _git(outer, "init", "-q")
    first = _tree(outer / "inner-a", command, git=False)
    second = _tree(outer / "inner-b", command, module_text="VALUE = 'different'\n", git=False)

    with pytest.raises(quality_evidence.DeclaredCheckTreeIdentityError):
        quality_evidence.declared_check_tree_identity(first)
    rows = [_declared(tree, toolchain_root=canonical) for tree in (first, second)]

    assert _runs(counter) == 2
    assert all("declared_check_reuse" not in row.provenance for row in rows)


def test_without_toolchain_or_policy_root_nothing_is_reused_or_written(
    tmp_path: Path,
) -> None:
    counter = tmp_path / "counter.txt"
    tree = _tree(tmp_path / "tree", _counting_command(counter), git=False)

    rows = [_declared(tree) for _ in range(2)]

    assert _runs(counter) == 2
    assert all(row.status == "passed" for row in rows)
    assert not _reuse_dirs(tmp_path)


@requires_native_git
def test_policy_root_alone_holds_the_cache(tmp_path: Path) -> None:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _tree(tmp_path / "canonical", command)
    tree = _tree(tmp_path / "tree", command)

    rows = [_declared(tree, policy_root=canonical) for _ in range(2)]

    assert _runs(counter) == 1
    assert "declared_check_reuse=hit" in rows[1].provenance
    assert _reuse_dirs(canonical)
    assert not _reuse_dirs(tree)


def test_reuse_is_keyed_by_the_tree_identity_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Store, load, key and provenance with the identity probe pinned (no git needed)."""

    counter = tmp_path / "counter.txt"
    command = _counting_command(counter)
    canonical = _tree(tmp_path / "canonical", command, git=False)
    tree = _tree(tmp_path / "tree", command, git=False)
    identity = {"value": "sha256:" + "a" * 64}
    monkeypatch.setattr(
        quality_evidence, "declared_check_tree_identity", lambda _root: identity["value"]
    )

    first = _declared(tree, policy_root=canonical)
    second = _declared(tree, policy_root=canonical)

    assert _runs(counter) == 1
    assert "declared_check_reuse" not in first.provenance
    assert (
        f":declared_check_reuse=hit:source_tree_identity={identity['value']}"
        in second.provenance
    )
    assert second.status == "passed" and not second.timed_out
    assert second.executed_command == first.executed_command
    assert second.host_slot_wait == () and second.host_slot_wait_seconds is None
    stored = list(_reuse_dirs(canonical)[0].glob("*.json"))
    assert len(stored) == 1
    record = json.loads(stored[0].read_text(encoding="utf-8"))
    assert record["tree_identity"] == identity["value"]
    assert record["status"] == "passed"
    assert not _reuse_dirs(tree)

    identity["value"] = "sha256:" + "b" * 64
    changed = _declared(tree, policy_root=canonical)

    assert _runs(counter) == 2
    assert "declared_check_reuse" not in changed.provenance

    # A stored entry whose recorded identity disagrees with its key is a miss.
    record["tree_identity"] = "sha256:" + "c" * 64
    stored[0].write_text(json.dumps(record), encoding="utf-8")
    identity["value"] = "sha256:" + "a" * 64
    _declared(tree, policy_root=canonical)
    assert _runs(counter) == 3


def test_a_failed_result_is_never_stored_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "counter.txt"
    command = _counting_command(counter, exit_code=1)
    canonical = _tree(tmp_path / "canonical", command, git=False)
    tree = _tree(tmp_path / "tree", command, git=False)
    monkeypatch.setattr(
        quality_evidence, "declared_check_tree_identity", lambda _root: "sha256:" + "d" * 64
    )

    rows = [_declared(tree, policy_root=canonical) for _ in range(2)]

    assert _runs(counter) == 2
    assert [row.status for row in rows] == ["failed", "failed"]
    assert not any(directory.iterdir() for directory in _reuse_dirs(canonical))


def test_executed_command_holds_a_host_slot_at_the_caller_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(host_heavy_slots.HELD_ENV, raising=False)

    class _Slot:
        kind = "fixed"

        def __init__(self) -> None:
            self.released = 0

        def release(self) -> None:
            self.released += 1

    slot = _Slot()
    waits: list[tuple[str, float]] = []

    def fake_wait_acquire(max_wait_seconds: float, **_kwargs: Any) -> tuple[Any, float, str]:
        waits.append((host_heavy_slots.current_priority(), max_wait_seconds))
        return slot, 2.5, "acquired_after_wait"

    receipts: list[dict[str, Any]] = []
    real_run = quality_evidence._run_command_array

    def capturing(command: Any, **kwargs: Any) -> tuple[str, str, str, float]:
        receipts.append(kwargs["execution_receipt"])
        return real_run(command, **kwargs)

    monkeypatch.setattr(host_heavy_slots, "wait_acquire", fake_wait_acquire)
    monkeypatch.setattr(quality_evidence, "_run_command_array", capturing)
    counter = tmp_path / "counter.txt"
    tree = _tree(
        tmp_path / "tree", _counting_command(counter), timeout_seconds=120, git=False
    )

    with host_heavy_slots.slot_priority(host_heavy_slots.ACCEPT):
        row = _declared(tree)

    assert _runs(counter) == 1
    assert waits == [(host_heavy_slots.ACCEPT, 120)]
    assert slot.released == 1
    receipt = receipts[0]
    assert receipt["host_slot_wait"]["priority"] == host_heavy_slots.ACCEPT
    assert receipt["host_slot_wait"]["reason"] == "acquired_after_wait"
    assert receipt["host_slot_wait_seconds"] == 2.5
    payload = row.to_dict()
    assert payload["host_slot_wait"]["priority"] == host_heavy_slots.ACCEPT
    assert payload["host_slot_wait_seconds"] == 2.5
    # Outside an ``accept`` block the same command waits at the default class.
    with host_heavy_slots.slot_priority(host_heavy_slots.FINALIZATION):
        _declared(tree)
    assert waits[-1] == (host_heavy_slots.FINALIZATION, 120)


def test_a_light_declared_command_takes_no_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(host_heavy_slots.HELD_ENV, raising=False)
    waits: list[float] = []
    receipts: list[dict[str, Any]] = []

    def fake_wait_acquire(max_wait_seconds: float, **_kwargs: Any) -> tuple[Any, float, str]:
        waits.append(max_wait_seconds)
        return None, 0.0, "slots_dir_unusable"

    def fake_run(command: Any, **kwargs: Any) -> tuple[str, str, str, float]:
        receipts.append(kwargs["execution_receipt"])
        return quality_evidence.STATUS_PASSED, "ok", "", 0.01

    monkeypatch.setattr(host_heavy_slots, "wait_acquire", fake_wait_acquire)
    monkeypatch.setattr(quality_evidence, "_run_command_array", fake_run)
    tree = _tree(tmp_path / "tree", ["{python}", "-m", "ruff", "check", "src"], git=False)

    row = _declared(tree)

    assert row.status == "passed"
    assert waits == []
    assert "host_slot_wait" not in receipts[0]
    assert "host_slot_wait" not in row.to_dict()
