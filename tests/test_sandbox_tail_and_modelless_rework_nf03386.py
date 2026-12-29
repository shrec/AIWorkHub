"""NF-2026-03386: CPython's AppContainer path warning leaves sandbox tails; a model-less red card returns."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
_TESTS = str(Path(__file__).resolve().parent)
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from aiworkhub import (  # noqa: E402
    launch_replay_guard,
    process_launcher,
    task_store,
    validation_auto_rework as auto,
    validation_runner,
    worker_workspace,
)

_WARNING = "Failed to find real location of C:\\Python313\\python.exe\n"
_ERROR = "Error: could not load cache\n"


# ---- (1) the CPython path warning ------------------------------------------


def test_helper_drops_the_warning_line_and_keeps_the_rest() -> None:
    assert validation_runner.drop_cpython_path_warning(_WARNING + _ERROR) == _ERROR
    assert validation_runner.drop_cpython_path_warning(_ERROR + _WARNING + "tail") == _ERROR + "tail"
    assert validation_runner.drop_cpython_path_warning(_WARNING[:-1]) == ""


@pytest.mark.parametrize(
    "text",
    [
        _ERROR,
        "",
        "plain\r\nlines\r\n",
        "see: Failed to find real location of x\n",  # only the text in its middle
        " Failed to find real location of x\n",  # indented: not a line that starts with it
        "Failed to find real location",  # prefix not complete
    ],
)
def test_helper_leaves_other_text_byte_identical(text: str) -> None:
    assert validation_runner.drop_cpython_path_warning(text) == text


def test_helper_passes_none_through() -> None:
    assert validation_runner.drop_cpython_path_warning(None) is None


def _routing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub: Any):
    import test_process_launcher_appcontainer_spec as spec  # noqa: PLC0415 -- tests dir is on sys.path

    workspace, _container = spec._routing_stubs(monkeypatch, tmp_path, str(tmp_path / "bin" / "git.exe"))
    monkeypatch.setattr(worker_workspace, "_run_appcontainer_validation", stub)
    return workspace


def _red_rows(workspace: Any) -> list[dict[str, Any]]:
    """The rows of a red batch: a failing row ends ``run_validations`` with them attached."""
    with pytest.raises(worker_workspace.ValidationRunError) as caught:
        worker_workspace.run_validations(
            workspace, ["node --version"], backend="windows_appcontainer", adapter_id="claude_cli"
        )
    return caught.value.results


def test_appcontainer_row_records_only_the_second_stderr_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _container(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "out\n", _WARNING + _ERROR)

    workspace = _routing(monkeypatch, tmp_path, _container)
    rows = _red_rows(workspace)
    assert rows[0]["returncode"] == 1
    assert rows[0]["stderr_head"] == _ERROR
    assert rows[0]["stderr_tail"] == _ERROR
    assert rows[0]["stdout_tail"] == "out\n"


def test_appcontainer_row_without_the_warning_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    middle = "note: Failed to find real location of x\n" + _ERROR

    def _container(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", middle)

    workspace = _routing(monkeypatch, tmp_path, _container)
    rows = _red_rows(workspace)
    assert rows[0]["stderr_tail"] == middle


def test_appcontainer_timeout_row_drops_the_warning_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _container(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 1, output=b"", stderr=(_WARNING + _ERROR).encode())

    workspace = _routing(monkeypatch, tmp_path, _container)
    rows = _red_rows(workspace)
    assert rows[0]["timed_out"] is True
    assert rows[0]["stderr_tail"] == _ERROR


# ---- (2) a red candidate launched without a model --------------------------

_TASK = "TASK_MODELLESS"
_REQ = "req-modelless-0001"
_CMD = "python -m pytest -q tests/test_x.py"
_CARD = {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction"]}


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: [])
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: dict(_CARD))
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)


def _plan(metadata: dict[str, Any]) -> dict[str, Any]:
    evidence = {
        "request_id": _REQ,
        "validation": [{
            "declared_command": _CMD, "command": "/abs/" + _CMD, "returncode": 1,
            "stdout_tail": "FAILED tests/test_x.py::test_a - AssertionError: no\n1 failed in 1.00s\n",
            "stderr_tail": "",
        }],
    }
    return auto.plan(Path("."), metadata, "validation_failed", "validation_failed:x", evidence)["validation_auto_rework"]


class _Manager:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"ok": True, "request_id": "req-next"}


def test_adapter_without_model_is_auto_returned_and_relaunched_without_a_model(history: None) -> None:
    record = _plan({"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli"})
    assert record["decision"] == "auto_return"
    assert record["model"] == ""
    manager = _Manager()
    kwargs = auto._relaunch_kwargs(_TASK, {}, _CARD, record)
    launch = auto._relaunch(manager, kwargs)  # type: ignore[arg-type]
    assert launch["ok"] is True
    assert len(manager.calls) == 1
    assert "model" not in manager.calls[0]
    assert manager.calls[0]["adapter_id"] == "claude_cli"


def test_explicit_model_is_still_passed_to_the_launcher(history: None) -> None:
    record = _plan({"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "m-1"})
    assert record["decision"] == "auto_return"
    manager = _Manager()
    auto._relaunch(manager, auto._relaunch_kwargs(_TASK, {}, _CARD, record))  # type: ignore[arg-type]
    assert manager.calls[0]["model"] == "m-1"


@pytest.mark.parametrize("model", ["", "m-1"])
def test_missing_adapter_id_is_still_launch_identity_missing(history: None, model: str) -> None:
    record = _plan({"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "", "model": model})
    assert (record["decision"], record["cause"]) == ("manager", auto.LAUNCH_IDENTITY_HOLD)
    assert auto.LAUNCH_IDENTITY_HOLD == "launch_identity_missing"
