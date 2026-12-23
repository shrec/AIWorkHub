"""NF-2026-01129: a host-stage result is keyed on the canonical base of its selected test inputs.

A test-only canonical fix of a failing neighbour test must make the persisted
``failed`` result absent so the stage re-runs; an unchanged base reuses it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import host_validation_stage as hvs

REQUEST = "req_nf01129_0123456789"
TASK = "TASK_NF01129"
NEIGHBOUR = "tests/test_neighbour.py"
RED = b"def test_n():\n    assert 0\n"
GREEN = b"def test_n():\n    assert 1\n"
SWEEP_CARD = {"task_id": TASK, "host_sweep": {"tests": ["tests/test_mod.py", NEIGHBOUR], "processes": 1}}
COMMAND_CARD = {"task_id": TASK, "host_commands": [["python", "-m", "pytest", "-q", NEIGHBOUR]]}
EVIDENCE = {"changed_path_hashes": {"src/mod.py": "0" * 64}}
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _write(root: Path, relative: str, data: bytes) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _canonical(root: Path) -> None:
    _write(root, "tests/test_mod.py", b"def test_a():\n    pass\n")
    _write(root, NEIGHBOUR, RED)
    _write(root, "tests/test_unrelated.py", b"def test_u():\n    pass\n")
    _write(root, "src/mod.py", b"VALUE = 1\n")


def _poll(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(predicate())


def _stamp(root: Path, card=SWEEP_CARD) -> dict:
    return {
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: hvs.card_canonical_base_digest(root, card),
    }


def _stage_result(root: Path, payload: dict) -> tuple[Path, Path, bytes]:
    directory = hvs.stage_dir(root, REQUEST)
    directory.mkdir(parents=True, exist_ok=True)
    result = directory / hvs.RESULT_FILE
    raw = json.dumps(payload).encode("utf-8")
    result.write_bytes(raw)
    return directory, result, raw


def _superseded(directory: Path) -> list[Path]:
    return sorted(directory.glob("result.superseded.*.json"))


class _Recorder:
    """Stands in for run_host_stage: records each (re-)run and returns at once."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return {"state": "passed"}


def _workspace(root: Path) -> SimpleNamespace:
    candidate = root / "candidate"
    candidate.mkdir(exist_ok=True)
    return SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=("src/mod.py",),
        repo=root,
        home=root / "home",
    )


@pytest.fixture
def staged(tmp_path, monkeypatch):
    _canonical(tmp_path)
    recorder = _Recorder()
    monkeypatch.setattr(hvs, "run_host_stage", recorder)
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: tmp_path / "runtime.sqlite")
    yield recorder, _workspace(tmp_path)
    marker = hvs.stage_dir(tmp_path, REQUEST) / hvs.RUNNING_FILE
    assert _poll(lambda: not marker.exists())


# ------------------------------------------- (a) same candidate + same base inputs


@pytest.mark.parametrize(("state", "expected"), [("failed", "host_validation_stage_failed"), ("passed", "")])
def test_same_candidate_and_same_base_inputs_reuse_the_result(tmp_path, staged, state, expected):
    recorder, workspace = staged
    directory, result, raw = _stage_result(tmp_path, {"request_id": REQUEST, "state": state, **_stamp(tmp_path)})
    for _ in range(2):  # incremental by default: no rerun loop on a matching stamp
        assert hvs.accept_step(tmp_path, SWEEP_CARD, REQUEST, TASK, workspace, EVIDENCE) == expected
    assert recorder.calls == []
    assert result.read_bytes() == raw and _superseded(directory) == []


def test_an_unrelated_canonical_change_still_reuses_the_result(tmp_path, staged):
    recorder, workspace = staged
    _directory, result, raw = _stage_result(
        tmp_path, {"request_id": REQUEST, "state": "failed", **_stamp(tmp_path)}
    )
    # Neither a selected test, in its conftest chain nor importable source.
    _write(tmp_path, "tests/test_unrelated.py", b"def test_u():\n    assert 1\n")
    _write(tmp_path, "docs/mod.py", b"VALUE = 3\n")
    _write(tmp_path, "docs/conftest.py", b"X = 1\n")
    _write(tmp_path, ".aiworkhub/notes.py", b"X = 2\n")
    assert hvs.accept_step(tmp_path, SWEEP_CARD, REQUEST, TASK, workspace, EVIDENCE) == (
        "host_validation_stage_failed"
    )
    assert recorder.calls == [] and result.read_bytes() == raw


# ------------------------------- (b) a changed canonical neighbour test re-runs


@pytest.mark.parametrize("state", ["failed", "passed"])
def test_a_changed_canonical_neighbour_test_makes_the_old_result_absent(tmp_path, staged, state):
    recorder, workspace = staged
    directory, result, raw = _stage_result(
        tmp_path, {"request_id": REQUEST, "state": state, **_stamp(tmp_path)}
    )
    _write(tmp_path, NEIGHBOUR, GREEN)  # the test-only canonical fix
    assert hvs.accept_step(tmp_path, SWEEP_CARD, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    assert _poll(lambda: len(recorder.calls) == 1)
    assert not result.exists()
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == raw  # the stale result is preserved, never deleted


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda root: _write(root, "tests/conftest.py", b"import pytest\n"), id="conftest-added"),
        pytest.param(lambda root: _write(root, "conftest.py", b"import os\n"), id="root-conftest-added"),
        pytest.param(lambda root: (root / NEIGHBOUR).unlink(), id="neighbour-removed"),
    ],
)
def test_a_changed_test_input_around_a_selected_test_also_reruns(tmp_path, staged, change):
    recorder, workspace = staged
    _stage_result(tmp_path, {"request_id": REQUEST, "state": "failed", **_stamp(tmp_path)})
    change(tmp_path)
    assert hvs.accept_step(tmp_path, SWEEP_CARD, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    assert _poll(lambda: len(recorder.calls) == 1)


def test_a_neighbour_named_by_a_host_command_is_a_test_input(tmp_path):
    _canonical(tmp_path)
    before = hvs.card_canonical_base_digest(tmp_path, COMMAND_CARD)
    _write(tmp_path, "docs/mod.py", b"VALUE = 9\n")  # not named by the command, not source
    _write(tmp_path, "tests/test_unrelated.py", b"def test_u():\n    assert 1\n")
    assert hvs.card_canonical_base_digest(tmp_path, COMMAND_CARD) == before
    _write(tmp_path, NEIGHBOUR, GREEN)
    assert hvs.card_canonical_base_digest(tmp_path, COMMAND_CARD) not in ("", before)


def test_the_stage_stamps_the_base_it_read_and_a_canonical_fix_reruns_it(tmp_path, monkeypatch):
    """End to end: the real stage stamps the base; a canonical fix then re-runs it."""
    _canonical(tmp_path)
    tree = tmp_path / "cand_tree"
    tree.mkdir()

    def build_base():
        raise AssertionError("no sweep, so no base tree")

    ops = hvs.TreeOps(
        build_candidate=lambda: hvs.TreeHandle(path=tree, record={}, changed=lambda: [], cleanup=lambda: None),
        build_base=build_base,
    )

    def runner(argv, cwd):
        return {
            "argv": list(argv),
            "returncode": 1,
            "timed_out": False,
            "stdout_tail": f"FAILED {NEIGHBOUR}::test_n - assert 0\n1 failed in 0.01s\n",
            "stderr_tail": "",
        }

    workspace = _workspace(tmp_path)
    result = _REAL_RUN_HOST_STAGE(
        repo_root=tmp_path,
        request_id=REQUEST,
        task_id=TASK,
        spec=hvs.parse_host_spec(COMMAND_CARD),
        tree_ops=ops,
        base_oid="b" * 40,
        candidate_root=workspace.path,
        allowed_writes=workspace.allowed_writes,
        db_path=tmp_path / "runtime" / "hub.sqlite",
        runner=runner,
        python="python",
        cpu_capacity=8,
        resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
    )
    assert result["state"] == "failed", result
    expected = hvs.card_canonical_base_digest(tmp_path, COMMAND_CARD)
    assert expected and result[hvs.BASE_DIGEST_FIELD] == expected
    assert hvs.read_result(tmp_path, REQUEST)[hvs.BASE_DIGEST_FIELD] == expected
    # Same base: the failure is final and judged as-is.
    assert hvs.accept_step(tmp_path, COMMAND_CARD, REQUEST, TASK, None, {}) == "host_validation_stage_failed"
    # A canonical fix of the neighbour: the old failure is absent, never replayed.
    _write(tmp_path, NEIGHBOUR, GREEN)
    recorder = _Recorder()
    monkeypatch.setattr(hvs, "run_host_stage", recorder)
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: tmp_path / "runtime.sqlite")
    assert hvs.accept_step(tmp_path, COMMAND_CARD, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    assert _poll(lambda: len(recorder.calls) == 1)
    marker = hvs.stage_dir(tmp_path, REQUEST) / hvs.RUNNING_FILE
    assert _poll(lambda: not marker.exists())


# ------------------------------------------ (c) an old stamp re-runs (fails closed)


@pytest.mark.parametrize(
    "base_stamp",
    [
        pytest.param({}, id="old-format-missing"),
        pytest.param({hvs.BASE_DIGEST_FIELD: ""}, id="empty"),
        pytest.param({hvs.BASE_DIGEST_FIELD: None}, id="null"),
        pytest.param({hvs.BASE_DIGEST_FIELD: 7}, id="non-string"),
        pytest.param({hvs.BASE_DIGEST_FIELD: "0" * 64}, id="other-base"),
    ],
)
def test_an_old_stamp_without_the_new_field_reruns(tmp_path, staged, base_stamp):
    recorder, workspace = staged
    # Exactly the NF-2026-01087 format: the current implementation digest, no base.
    payload = {"request_id": REQUEST, "state": "failed", hvs.DIGEST_FIELD: hvs.implementation_digest()}
    directory, result, raw = _stage_result(tmp_path, {**payload, **base_stamp})
    assert hvs.accept_step(tmp_path, SWEEP_CARD, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    assert _poll(lambda: len(recorder.calls) == 1)
    assert not result.exists()
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == raw


def test_an_uncomputable_base_digest_is_never_final(tmp_path, monkeypatch):
    _canonical(tmp_path)

    def unreadable(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(hvs, "_hash_path", unreadable)  # the stage's one file hasher
    assert hvs.card_canonical_base_digest(tmp_path, SWEEP_CARD) == ""
    stamped = {"state": "failed", hvs.DIGEST_FIELD: hvs.implementation_digest(), hvs.BASE_DIGEST_FIELD: ""}
    assert hvs._result_is_final(stamped, "") is False


def test_too_many_selected_inputs_fail_closed(tmp_path, monkeypatch):
    _canonical(tmp_path)
    monkeypatch.setattr(hvs, "MAX_BASE_INPUT_FILES", 1)
    assert hvs.card_canonical_base_digest(tmp_path, SWEEP_CARD) == ""


# --------------------------------------------------------- digest determinism


def test_the_base_digest_is_deterministic_and_absent_inputs_are_stable(tmp_path):
    _canonical(tmp_path)
    digest = hvs.card_canonical_base_digest(tmp_path, SWEEP_CARD)
    assert digest == hvs.card_canonical_base_digest(tmp_path, SWEEP_CARD)
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    absent = hvs.card_canonical_base_digest(empty_root, SWEEP_CARD)
    assert absent and absent == hvs.card_canonical_base_digest(empty_root, SWEEP_CARD) != digest


def test_a_card_selecting_no_test_file_has_a_constant_non_empty_digest(tmp_path):
    card = {"host_commands": [["git", "diff", "--check"]]}
    first = hvs.card_canonical_base_digest(tmp_path, card)
    _canonical(tmp_path)
    assert first and hvs.card_canonical_base_digest(tmp_path, card) == first


def test_a_card_without_a_valid_spec_has_no_base_digest(tmp_path):
    assert hvs.card_canonical_base_digest(tmp_path, {"task_id": TASK}) == ""
    assert hvs.card_canonical_base_digest(tmp_path, {"host_sweep": {"tests": []}}) == ""


def test_a_directory_sweep_keys_every_file_beneath_it(tmp_path):
    _canonical(tmp_path)
    card = {"host_sweep": {"tests": ["tests"], "processes": 1}}
    before = hvs.card_canonical_base_digest(tmp_path, card)
    _write(tmp_path, "tests/__pycache__/x.pyc", b"\0")  # caches are not inputs
    assert hvs.card_canonical_base_digest(tmp_path, card) == before
    _write(tmp_path, NEIGHBOUR, GREEN)
    assert hvs.card_canonical_base_digest(tmp_path, card) not in ("", before)
