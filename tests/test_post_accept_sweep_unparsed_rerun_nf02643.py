"""NF-2026-02643: a red post-accept sweep is rerun once, alone, before it holds.

The repo-wide auto-accept hold stayed set because every sweep of one load-sensitive
test recorded ``red`` / ``failures_unparsed`` / ``failed_count 0`` and re-queued it.
These tests drive :func:`sweep.run_sweep` with an injected, scripted executor (no
pytest subprocess): a red is rerun exactly once through the executor's serial
variant; an explicit green rerun clears the hold under ``load_flake_rerun_green``;
a named red rerun holds with those names; an unnamed red twice of one entry is an
environment outcome that never holds (NF-2026-02914). The production executor stamps
the green the runner returns and pins its serial variant to ``-n 0``.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import WorkspaceError

_HEAD = "c" * 40
_ACC = "b" * 40
_FLAKY = "tests/test_b953.py::test_two_processes_refreshing_one_root_run_exactly_one_build"
_OTHER = "tests/test_other.py::test_y"
_GREEN = {"passed": True, "sweep_head": _HEAD}


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _canonical_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hub is no git repository; its canonical HEAD reads as ``_HEAD``."""
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


def _enqueue(hub: Path, request_id: str, tests: list[str]) -> None:
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=_ACC,
        changed_paths=[f"src/{request_id}.py"], tests=tests, promoted_commit=_HEAD,
    )


def _named(*nodes: str, omitted: int = 0) -> WorkspaceError:
    detail = {
        "tests": [], "failed": list(nodes), "failed_count": len(nodes) + omitted,
        "failed_omitted": omitted,
    }
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


def _unnamed() -> WorkspaceError:
    """The measured red: a refusal whose output named no failing test."""
    detail = {"tests": [], "failed": [], "failed_count": 0, "failed_omitted": 0}
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


class _Scripted:
    """An executor answering each call from ``outcomes``; with a serial variant unless told."""

    def __init__(self, *outcomes: Any, serial: bool = True) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, ...]] = []
        self.serial_calls: list[tuple[str, ...]] = []
        if serial:

            def serial_variant(tests: tuple[str, ...]) -> Any:
                return self._serial(tests)

            # Reports a really serial run, as the production variant does when it is.
            setattr(serial_variant, sweep.SERIAL_STATE_ATTR, {"serial": True, "reason": ""})
            setattr(self, sweep.SERIAL_VARIANT_ATTR, serial_variant)

    def _answer(self, tests: tuple[str, ...], record: list[tuple[str, ...]]) -> Any:
        record.append(tests)
        if not self.outcomes:
            pytest.fail(f"unexpected extra run of {tests}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def __call__(self, tests: tuple[str, ...]) -> Any:
        return self._answer(tests, self.calls)

    def _serial(self, tests: tuple[str, ...]) -> Any:
        return self._answer(tests, self.serial_calls)


def _record(hub: Path, result: dict[str, Any]) -> dict[str, Any]:
    return json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))


def _queue_ids(hub: Path) -> list[str]:
    return [entry["request_id"] for entry in sweep.queued_entries(hub)]


# --- the rerun ------------------------------------------------------------------------


def test_red_then_green_rerun_clears_the_existing_hold(hub: Path) -> None:
    # The measured state: an earlier red left the hold and re-queued the flaky test.
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    # NF-2026-02805: a named red rerun is isolated once more before it holds (3 runs).
    first = sweep.run_sweep(
        hub, execute=_Scripted(_named(_FLAKY), _named(_FLAKY), _named(_FLAKY))
    )
    assert first["status"] == sweep.STATUS_RED and first["hold"] is True
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_FLAKY]
    [recheck] = _queue_ids(hub)
    assert recheck.startswith(sweep.RECHECK_REQUEST_ID) and recheck in hold["clear_requires"]

    # The recheck under load: red with nothing parsed, then green alone at -n 0.
    execute = _Scripted(_unnamed(), _GREEN)
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls == [(_FLAKY,)] and execute.serial_calls == [(_FLAKY,)]
    assert result["status"] == sweep.STATUS_GREEN
    assert result["cause"] == sweep.CAUSE_LOAD_FLAKE_RERUN_GREEN
    assert result["attempt_count"] == 2 and result["failed_count"] == 0
    # A green rerun drains clear_requires like any green: the hold is gone.
    assert result["hold"] is False and sweep.hold_state(hub) is None
    assert _queue_ids(hub) == []
    record = _record(hub, result)
    assert record["status"] == sweep.STATUS_GREEN
    assert record["cause"] == sweep.CAUSE_LOAD_FLAKE_RERUN_GREEN
    assert "needfix" not in record
    one, two = record["attempts"]
    assert (one["attempt"], one["status"], one["cause"]) == (1, sweep.STATUS_RED, "failures_unparsed")
    assert one["serial"] is False and one["tests"] == [_FLAKY]
    assert (two["attempt"], two["status"], two["cause"]) == (2, sweep.STATUS_GREEN, "")
    assert two["serial"] is True and two["tests"] == [_FLAKY]


def test_red_then_named_red_keeps_the_hold_with_those_names(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py", "tests/test_other.py"])
    # NF-2026-03013: an unnamed red is narrowed per file at once (no whole-union rerun):
    # one file green alone, the other names its red node alone.
    execute = _Scripted(_unnamed(), _GREEN, _named(_OTHER))
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.serial_calls == [("tests/test_b953.py",), ("tests/test_other.py",)]
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "neighbour_tests_failed" and result["failed_count"] == 1
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_OTHER]
    record = _record(hub, result)
    assert record["needfix"]["failing_tests"] == [_OTHER]
    assert [row["status"] for row in record["attempts"]] == [
        sweep.STATUS_RED, sweep.STATUS_GREEN, sweep.STATUS_RED,
    ]
    assert record[sweep.ISOLATED_GREEN_FILES_KEY] == ["tests/test_b953.py"]
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [_OTHER]


def test_unnamed_red_twice_of_one_entry_is_environment_and_never_holds(hub: Path) -> None:
    # NF-2026-02914: an unnamed red twice used to hold the lane forever. One entry cannot
    # be narrowed further, so it is recorded as an environment outcome with its cause.
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    execute = _Scripted(_unnamed(), {"passed": False, "sweep_head": _HEAD})
    result = sweep.run_sweep(hub, execute=execute)
    assert len(execute.calls) == 1 and len(execute.serial_calls) == 1
    assert result["status"] == sweep.STATUS_ENVIRONMENT and result["hold"] is False
    assert result["cause"] == (
        f"{sweep.CAUSE_UNNAMED_AFTER_NARROWING}:not_narrowable:failures_unparsed"
    )
    assert result["failed_count"] == 0 and sweep.hold_state(hub) is None
    record = _record(hub, result)
    assert record["needfix"]["category"] == "environment"
    assert record["needfix"]["unaccounted_tests"] == ["tests/test_b953.py"]
    assert record[sweep.NARROWED_KEY] == []
    assert _queue_ids(hub) == []


def test_the_rerun_happens_exactly_once_and_names_only_a_complete_list(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py", "tests/test_other.py"])
    # NF-2026-02805: a named red rerun gets one more isolated run of those nodes, so the
    # attempt count of this path is 3 (red, red, red); it still never exceeds that.
    execute = _Scripted(_named(_FLAKY), _named(_FLAKY), _named(_FLAKY))
    result = sweep.run_sweep(hub, execute=execute)
    # A complete name list (failed_omitted 0): only those nodes are rerun, then isolated.
    assert execute.calls == [("tests/test_b953.py", "tests/test_other.py")]
    assert execute.serial_calls == [(_FLAKY,), (_FLAKY,)]
    assert result["status"] == sweep.STATUS_RED and result["attempt_count"] == 3
    assert sweep.hold_state(hub)["failing_tests"] == [_FLAKY]


def test_a_capped_name_list_is_narrowed_per_file(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py", "tests/test_other.py"])
    execute = _Scripted(_named(_FLAKY, omitted=3), _GREEN, _GREEN)
    result = sweep.run_sweep(hub, execute=execute)
    # A green rerun of only the listed node would prove nothing about the omitted ones;
    # NF-2026-03013: every file runs alone instead of one serial run of the whole union.
    assert execute.serial_calls == [("tests/test_b953.py",), ("tests/test_other.py",)]
    assert result["status"] == sweep.STATUS_GREEN
    assert result["cause"] == sweep.CAUSE_NARROWED_GREEN


def test_an_executor_without_a_serial_variant_reruns_itself_once(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    execute = _Scripted(_unnamed(), _GREEN, serial=False)
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls == [("tests/test_b953.py",)] * 2
    assert result["status"] == sweep.STATUS_GREEN
    assert _record(hub, result)["attempts"][1]["serial"] is False


def test_green_first_time_runs_once(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    execute = _Scripted(_GREEN)
    result = sweep.run_sweep(hub, execute=execute)
    assert len(execute.calls) == 1 and execute.serial_calls == []
    assert result["status"] == sweep.STATUS_GREEN and result["cause"] == ""
    assert result["attempt_count"] == 1


def test_unrunnable_is_never_rerun_and_still_holds(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    execute = _Scripted(RuntimeError("no checkout"))
    result = sweep.run_sweep(hub, execute=execute)
    assert len(execute.calls) == 1 and execute.serial_calls == []
    assert result["status"] == sweep.STATUS_UNRUNNABLE and result["hold"] is True
    assert _queue_ids(hub) == ["r1"]


@pytest.mark.parametrize(
    "rerun",
    [RuntimeError("checkout vanished"), ["not", "a", "mapping"]],
    ids=["unrunnable_rerun", "unparsed_rerun"],
)
def test_an_unknown_rerun_keeps_the_first_red(hub: Path, rerun: Any) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    result = sweep.run_sweep(hub, execute=_Scripted(_named(_FLAKY), rerun))
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert sweep.hold_state(hub)["failing_tests"] == [_FLAKY]
    assert _record(hub, result)["attempts"][1]["status"] == sweep.STATUS_UNRUNNABLE


def test_a_green_rerun_never_excuses_an_unreadable_entry(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    broken = sweep.runtime_dir(hub) / "queue" / "zz-broken.json"
    broken.write_text("{not json", encoding="utf-8")
    result = sweep.run_sweep(hub, execute=_Scripted(_unnamed(), _GREEN))
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert _record(hub, result)["cause"] == "unreadable_queue_entry"


# --- naming the failures from structured results ---------------------------------------


def test_lastfailed_and_environment_suspects_name_an_otherwise_unnamed_red(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b953.py", "tests/test_other.py"])
    lastfailed = _unnamed()
    setattr(lastfailed, sweep.LASTFAILED_ATTR, [_FLAKY])
    suspect = WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps({
        "failed": [], "failed_count": 1, "environment_suspect_nodes": [_OTHER],
    }))
    result = sweep.run_sweep(hub, execute=_Scripted(lastfailed, _GREEN, suspect))
    record = _record(hub, result)
    assert record["attempts"][0]["failed"] == [_FLAKY]
    assert record["attempts"][0]["cause"] == "neighbour_tests_failed"
    # Names from a fallback source are not proven complete: NF-2026-03013 runs every
    # file alone (never the whole union serially); the suspect names its node there.
    assert record["attempts"][1]["tests"] == ["tests/test_b953.py"]
    assert record["attempts"][2]["tests"] == ["tests/test_other.py"]
    assert sweep.hold_state(hub)["failing_tests"] == [_OTHER]


def test_evidence_failed_and_base_red_nodes_name_the_red(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_other.py"])
    base_red = {"passed": True, "sweep_head": _HEAD, "base_red": {"nodes": [_OTHER]}}
    failed = {"passed": False, "sweep_head": _HEAD, "failed": [{"test": _OTHER}]}
    result = sweep.run_sweep(hub, execute=_Scripted(base_red, failed))
    record = _record(hub, result)
    assert record["attempts"][0]["cause"] == "red_on_canonical_head"
    assert record["attempts"][1]["tests"] == [_OTHER]  # base_red names every red node
    assert record["cause"] == "neighbour_tests_failed"
    assert sweep.hold_state(hub)["failing_tests"] == [_OTHER]


def test_lastfailed_reads_only_selected_nodes_and_never_raises(tmp_path: Path) -> None:
    cache = tmp_path / ".pytest_cache" / "v" / "cache"
    cache.mkdir(parents=True)
    (cache / "lastfailed").write_text(json.dumps({
        _FLAKY: True, "tests/test_unselected.py::test_z": True, "tests/test_other.py": True,
        _OTHER: True,
    }), encoding="utf-8")
    assert sweep._lastfailed(tmp_path, ("tests/test_b953.py", _OTHER)) == [_FLAKY, _OTHER]
    assert sweep._lastfailed(tmp_path, ("tests/test_unrelated.py",)) == []
    assert sweep._lastfailed(None, ("tests/test_b953.py",)) == []
    (cache / "lastfailed").write_text("{torn", encoding="utf-8")
    assert sweep._lastfailed(tmp_path, ("tests/test_b953.py",)) == []
    assert sweep._lastfailed(tmp_path / "missing", ("tests/test_b953.py",)) == []


# --- the production executor ----------------------------------------------------------


def _rows(_ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
    return [{"command": command, "returncode": 0} for command in authority["validation"]]


def test_serial_run_uses_the_owners_serial_builder_and_claims_only_a_real_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours, "_tree_root", lambda workspace: str(workspace.path))
    base = SimpleNamespace(path=tmp_path)
    tests = ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")
    parallel = neighbours.neighbour_command(tests, tree=str(tmp_path))
    serial_command = neighbours.neighbour_command(tests, serial=True, tree=str(tmp_path))
    state: dict[str, Any] = {}
    run = sweep._serial_run(_rows, tests, base, state)
    [row] = run(base, {"validation": [parallel]}, {})
    assert row["command"] == serial_command
    assert state["serial"] is (serial_command != parallel)
    # A command without ``-n`` (or any spelling the owner did not build) is not rewritten
    # and is never recorded as serial.
    for foreign in ("python -m pytest tests/test_a.py -q", "python -m pytest -nauto tests -q",
                    "python -m pytest --numprocesses 4 tests -q", "make check"):
        state.clear()
        run = sweep._serial_run(_rows, tests, base, state)
        [row] = run(base, {"validation": [foreign]}, {})
        assert row["command"] == foreign
        assert state == {"serial": False, "reason": "no_owner_built_command"}


def test_serial_run_that_cannot_build_never_claims_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_workspace: Any) -> str:
        raise OSError("no tree")

    monkeypatch.setattr(neighbours, "_tree_root", boom)
    state: dict[str, Any] = {}
    run = sweep._serial_run(_rows, ("tests/test_a.py",), SimpleNamespace(path=tmp_path), state)
    [row] = run(None, {"validation": ["python -m pytest -n 4 tests/test_a.py -q"]}, {})
    assert row["command"] == "python -m pytest -n 4 tests/test_a.py -q"
    assert state == {"serial": False, "reason": "serial_command_unbuildable:OSError"}


class _FakeOwner:
    """``base_commit_workspace`` and ``run_neighbour_tests`` stand-ins on a plain tree."""

    def __init__(
        self, tree: Path, error: Exception | None = None, command: str | None = None
    ) -> None:
        self.tree = tree
        self.error = error
        self.command = command
        self.commands: list[str] = []

    @contextlib.contextmanager
    def base(self, _anchor: Any, _card: Any) -> Iterator[SimpleNamespace]:
        yield SimpleNamespace(path=self.tree, repo=self.tree, base_oid=_HEAD)

    def run_neighbour_tests(self, selection: Any, card: Any, *, run: Any, workspace: Any,
                            route_metadata: Any, base_workspace: Any) -> dict[str, Any]:
        # The owner's own command for the selection on the workspace's tree.
        command = self.command or neighbours.neighbour_command(
            selection.tests, tree=neighbours._tree_root(workspace)
        )
        for row in run(workspace, {"validation": [command]}, route_metadata):
            self.commands.append(row["command"])
        if self.error is not None:
            raise self.error
        return selection.evidence()  # the runner's green carries no ``passed``


def _executor(
    monkeypatch: pytest.MonkeyPatch, tree: Path, error: Exception | None = None,
    command: str | None = None,
) -> tuple[Any, _FakeOwner]:
    fake = _FakeOwner(tree, error, command)
    monkeypatch.setattr(neighbours, "base_commit_workspace", fake.base)
    monkeypatch.setattr(neighbours, "run_neighbour_tests", fake.run_neighbour_tests)
    monkeypatch.setattr(neighbours, "_tree_root", lambda workspace: str(workspace.path))
    # NF-2026-02914: the argfile capability is probed from the installed pytest; pinned here.
    monkeypatch.setattr(sweep, "_argfile_unsupported", lambda: "")
    return sweep.neighbour_executor(tree, {"validation": []}, _rows, {}), fake


def test_production_executor_stamps_the_returned_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute, fake = _executor(monkeypatch, tmp_path)
    evidence = execute(("tests/test_a.py", "tests/test_b.py"))
    assert evidence["passed"] is True and evidence["sweep_head"] == _HEAD
    serial = getattr(execute, sweep.SERIAL_VARIANT_ATTR)
    assert serial(("tests/test_a.py", "tests/test_b.py"))["passed"] is True
    selected = ["tests/test_a.py", "tests/test_b.py"]
    first, rerun = fake.commands
    # The first run keeps the owner's width; only the serial variant runs the owner's
    # serial command, and it reports serial only when that command really differs.
    # NF-2026-02914: both pass their node list through the owner's argfile form.
    parallel = neighbours.neighbour_command(selected, tree=str(tmp_path))
    serial_command = neighbours.neighbour_command(selected, serial=True, tree=str(tmp_path))
    for ran, owned in ((first, parallel), (rerun, serial_command)):
        argfile = ran.rsplit(" ", 2)[-2]
        assert argfile.startswith("@" + sweep.ARGFILE_DIRECTORY.as_posix() + "/")
        assert ran == neighbours.argfile_command(owned, selected, argfile[1:])
    assert getattr(serial, sweep.SERIAL_STATE_ATTR)["serial"] is (rerun != first)
    assert evidence[sweep.ARGFILE_STATE_KEY] == {"used": True, "reason": ""}
    # The argfile lived only for its run.
    assert not list((tmp_path / sweep.ARGFILE_DIRECTORY).glob("*"))


def test_a_rerun_of_a_command_without_width_is_not_recorded_serial(
    hub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign = "python -m pytest tests/test_b953.py -q"
    execute, fake = _executor(monkeypatch, tmp_path, error=_unnamed(), command=foreign)
    _enqueue(hub, "r1", ["tests/test_b953.py"])
    result = sweep.run_sweep(hub, execute=execute)
    # Both attempts ran the same, unchanged command: the ledger never claims serial.
    assert fake.commands == [foreign, foreign]
    # NF-2026-02914: one entry cannot be narrowed, so nothing named is environment.
    assert result["status"] == sweep.STATUS_ENVIRONMENT and result["attempt_count"] == 2
    rerun = _record(hub, result)["attempts"][1]
    assert rerun["serial"] is False and rerun["serial_reason"] == "no_owner_built_command"


def test_production_executor_keeps_the_refusal_when_enrichment_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = _unnamed()
    execute, _fake = _executor(monkeypatch, tmp_path, error=refusal)

    def broken(_tree: Any, _tests: Any) -> list[str]:
        raise RuntimeError("lastfailed exploded")

    monkeypatch.setattr(sweep, "_lastfailed", broken)
    with pytest.raises(WorkspaceError) as caught:
        execute(("tests/test_b953.py",))
    assert caught.value is refusal
    assert getattr(caught.value, sweep.ENRICHMENT_ERROR_ATTR) == "RuntimeError: lastfailed exploded"
    assert not hasattr(caught.value, sweep.LASTFAILED_ATTR)


def test_production_executor_attaches_lastfailed_to_a_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / ".pytest_cache" / "v" / "cache"
    cache.mkdir(parents=True)
    (cache / "lastfailed").write_text(json.dumps({_FLAKY: True}), encoding="utf-8")
    execute, _fake = _executor(monkeypatch, tmp_path, error=_unnamed())
    with pytest.raises(WorkspaceError) as caught:
        execute(("tests/test_b953.py",))
    assert getattr(caught.value, sweep.LASTFAILED_ATTR) == [_FLAKY]
    status, failed, cause, _evidence, complete = sweep._execute(execute, ("tests/test_b953.py",))
    assert (status, failed, cause, complete) == (
        sweep.STATUS_RED, [_FLAKY], "neighbour_tests_failed", False
    )
