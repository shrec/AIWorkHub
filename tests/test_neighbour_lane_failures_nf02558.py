"""NF-2026-02558: lane-only neighbour failures and the refusal evidence that names them.

Measured on needfix-NF-2026-02501-c1: the finalization neighbour run inside the
windows_appcontainer lane charged a correct candidate with three failures that
pass on the host -- the terminal-authority key DACL hardening refused with
``create_file_write_dac_failed:5`` (no WRITE_DAC in the AppContainer token), and
two load-sensitive source_graph_b849 handshakes -- and the refusal never said
why the base_red rule did not excuse them.

Pinned here:
* terminal_authority_dacl_probe's ONE measured probe skips only on the exact
  WRITE_DAC error-5 result and fails open to running the test on every other
  outcome;
* the refusal detail, the finalization record, its routed refusal and the
  review packet carry ``failure_reasons`` (each node's first error line),
  ``base_red`` and ``base_red_refused``, within the detail bound.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from terminal_authority_dacl_probe import (
    TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON,
    probe_terminal_authority_dacl_blocked,
    terminal_authority_dacl_blocked_by,
)

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import platform_io
from aiworkhub import review_packet
from aiworkhub import terminal_authority
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError

_TESTS = ("tests/test_hooks.py", "tests/test_other.py")
_NODE = "tests/test_hooks.py::test_tracked_hook_copy_synced"
_SELECTION = neighbours.NeighbourSelection(
    tests=_TESTS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=2,
)
_RED = {
    "returncode": 1,
    "timed_out": False,
    "stdout_tail": f"FAILED {_NODE} - AssertionError: hook copy differs\n1 failed in 0.1s",
    "pytest_failure_digest": {
        "failures": [{"test": _NODE, "kind": "failed", "message": "hook copy differs"}],
        "omitted": 0,
    },
}


@contextlib.contextmanager
def _no_base(_workspace: Any, _card: Any) -> Iterator[Any]:
    raise WorkspaceError("neighbour_canonical_head_unavailable")
    yield  # pragma: no cover


@pytest.fixture
def _selected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _SELECTION)
    monkeypatch.setattr(neighbours, "base_commit_workspace", _no_base)


def _workspace(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        request_id="req-1", repo=tmp_path / "repo", base_oid="b" * 40,
        path=tmp_path / "ws", home=tmp_path / "home", allowed_writes=(),
    )


def _red_run(_ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
    return [{"command": str((authority.get("validation") or [""])[0]), **_RED}]


# --- the measured probe: blocked only on the exact WRITE_DAC error 5 ---------------


def test_probe_blocks_only_on_the_exact_write_dac_error_5(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Path, bool]] = []
    # The probe calls the one owner function production calls, not a copy.
    original = platform_io.windows_harden_owner_only_key_dacl
    assert terminal_authority.windows_harden_owner_only_key_dacl is original

    def harden(path: Any) -> tuple[bool, str]:
        seen.append((Path(path), Path(path).is_file()))
        return False, TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON

    monkeypatch.setattr(platform_io, "windows_harden_owner_only_key_dacl", harden)
    assert probe_terminal_authority_dacl_blocked(tmp_path_factory) is True
    # Hardened a freshly created file that exists while hardening runs, and is
    # removed afterwards.
    assert len(seen) == 1 and seen[0][1] is True
    assert not seen[0][0].exists()


@pytest.mark.parametrize(
    "outcome",
    [
        (False, "create_file_write_dac_failed:2"),
        (False, "create_file_write_dac_failed:50"),
        (False, "set_security_info_failed:5"),
        (False, "process_token_unreadable"),
        (False, "not_a_windows_host"),
        (False, "windows_security_api_unavailable:boom"),
        (True, "owner_only_dacl_applied"),
        (True, TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON),
        (0, TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON),
        (None, None),
    ],
)
def test_probe_fails_open_on_every_other_outcome(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
    outcome: tuple[Any, Any],
) -> None:
    monkeypatch.setattr(platform_io, "windows_harden_owner_only_key_dacl", lambda _p: outcome)
    assert probe_terminal_authority_dacl_blocked(tmp_path_factory) is False


def test_probe_fails_open_when_hardening_raises(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(_path: Any) -> tuple[bool, str]:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(platform_io, "windows_harden_owner_only_key_dacl", boom)
    assert probe_terminal_authority_dacl_blocked(tmp_path_factory) is False


def test_blocked_predicate_is_exact() -> None:
    assert terminal_authority_dacl_blocked_by(False, "create_file_write_dac_failed:5")
    assert not terminal_authority_dacl_blocked_by(False, "create_file_write_dac_failed:51")
    assert not terminal_authority_dacl_blocked_by(False, "x create_file_write_dac_failed:5")
    assert not terminal_authority_dacl_blocked_by(True, "create_file_write_dac_failed:5")
    assert not terminal_authority_dacl_blocked_by(False, "")


def test_real_probe_agrees_with_production_key_creation(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measured, not assumed: blocked exactly when production fails closed with error 5."""
    blocked = probe_terminal_authority_dacl_blocked(tmp_path_factory)
    # chmod is a separate, sandbox-denied call unrelated to WRITE_DAC; bridge it
    # the way the b895 tests do so only the DACL hardening decides the outcome.
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: None, raising=False)
    key_path = tmp_path / "processes" / terminal_authority.KEY_FILENAME
    if blocked:
        with pytest.raises(RuntimeError) as caught:
            terminal_authority.load_or_create_key(key_path)
        # Production stays fail-closed: the exact refusal, and no key is kept.
        assert str(caught.value) == (
            "terminal_authority_key_dacl_hardening_failed:"
            + TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON
        )
        assert not key_path.exists()
    else:
        assert len(terminal_authority.load_or_create_key(key_path)) == 32


# --- refusal evidence: per-node reason, base_red, base_red_refused -----------------


@pytest.mark.usefixtures("_selected")
def test_refusal_names_node_reason_and_why_base_red_did_not_excuse(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceError) as caught:
        neighbours.run_neighbour_tests(
            _SELECTION, {"task_id": "T"}, run=_red_run, workspace=_workspace(tmp_path),
            route_metadata={},
        )
    detail = neighbours._refusal_detail(str(caught.value))
    assert detail["failed"] == [_NODE]
    assert detail["failure_reasons"] == {_NODE: "hook copy differs"}
    assert detail["base_red"] is False
    assert detail["base_red_refused"].startswith("base_unavailable:WorkspaceError:")


def test_refusal_without_a_rerun_still_names_why_base_red_never_ran(tmp_path: Path) -> None:
    def refused(_ws: Any, _authority: Any, _meta: Any) -> list[dict[str, Any]]:
        raise WorkspaceError("validation_spawn_refused")

    with pytest.raises(WorkspaceError) as caught:
        neighbours.run_neighbour_tests(
            _SELECTION, {"task_id": "T"}, run=refused, workspace=_workspace(tmp_path),
            route_metadata={},
        )
    detail = neighbours._refusal_detail(str(caught.value))
    assert detail["base_red"] is False
    assert detail["base_red_refused"] == neighbours.RERUN_NOT_ATTEMPTED + "not_rerunnable"


@pytest.mark.usefixtures("_selected")
def test_finalization_record_refusal_and_review_packet_carry_the_reasons(
    tmp_path: Path,
) -> None:
    record = neighbours.run_finalization_neighbours(
        tmp_path, ["src/aiworkhub/engine.py"], {"task_id": "T"}, [],
        run=_red_run, workspace=_workspace(tmp_path), route_metadata={},
    )
    assert record is not None and record["passed"] is False
    assert record["failure_kind"] == neighbours.FAILURE_KIND_TEST
    assert record["failure_reasons"] == {_NODE: "hook copy differs"}
    assert record["base_red"] is False
    assert record["base_red_refused"].startswith("base_unavailable:")

    exc = neighbours.finalization_neighbour_refusal(record, [])
    assert isinstance(exc, ValidationRunError)
    routed = json.loads(str(exc).split(neighbours.FINALIZATION_FAILURE_PREFIX, 1)[1])
    assert routed["failure_reasons"] == {_NODE: "hook copy differs"}
    assert routed["base_red"] is False
    assert routed["base_red_refused"] == record["base_red_refused"]

    view = review_packet.red_finalization_neighbours(
        {"quality_gate": {"full_validation_snapshot": {"neighbour_tests": record}}}
    )
    assert view is not None
    assert view["failed"] == [_NODE]
    assert view["failure_reasons"] == {_NODE: "hook copy differs"}
    assert view["base_red"] is False
    assert view["base_red_refused"] == record["base_red_refused"]


def test_legacy_record_falls_back_to_its_refusal_text() -> None:
    error = neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps({
        "tests": list(_TESTS), "failed": [_NODE], "first_failure": "FAILED x",
        "base_red": False, "base_red_refused": "base_green:" + _NODE,
        "failure_reasons": {_NODE: "assert 1 == 2"},
    })
    view = neighbours.red_neighbour_view({"passed": False, "error": error})
    assert view is not None
    assert view["base_red"] is False
    assert view["base_red_refused"] == "base_green:" + _NODE
    assert view["failure_reasons"] == {_NODE: "assert 1 == 2"}


def test_record_without_any_reason_reports_empty_not_invented() -> None:
    view = neighbours.red_neighbour_view({"passed": False, "error": "x", "failed": []})
    assert view is not None
    assert view["failure_reasons"] == {}
    assert view["base_red"] is False
    assert view["base_red_refused"] == ""


def test_tail_only_reasons_strip_the_xdist_prefix_and_prefer_a_message() -> None:
    other = "tests/test_other.py::test_b"
    rows = [{
        "returncode": 1,
        "stdout_tail": (
            f"[gw2] [ 50%] FAILED {_NODE}\n"
            f"FAILED {_NODE} - RuntimeError: lane said no\n"
            f"ERROR {other}\n"
        ),
    }]
    reasons = neighbours._node_reasons(rows, [_NODE, other, "tests/test_hooks.py::absent"])
    assert reasons[_NODE] == "RuntimeError: lane said no"
    assert reasons[other] == f"ERROR {other}"
    assert "tests/test_hooks.py::absent" not in reasons


def test_many_long_reasons_stay_within_the_bound_as_valid_json() -> None:
    nodes = [f"tests/test_hooks.py::test_case_{index:02d}" for index in range(30)]
    rows = [{
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": "30 failed in 1.0s",
        "pytest_failure_digest": {
            "failures": [
                {"test": node, "kind": "failed", "message": "E" * 900} for node in nodes
            ],
            "omitted": 0,
            "totals": "30 failed in 1.0s",
        },
    }]
    exc = neighbours._refusal(
        _TESTS, rows, "", base_red_refused="base_green:" + ",".join(nodes) * 4,
    )
    text = str(exc)[len(neighbours.NEIGHBOUR_FAILURE_PREFIX):]
    assert len(text) <= neighbours.NEIGHBOUR_FAILURE_DETAIL_CHARS
    detail = json.loads(text)  # never sliced into invalid JSON
    assert detail["failed"][0] == nodes[0]
    assert detail["base_red"] is False
    assert detail["base_red_refused"].startswith("base_green:")
    reasons = detail.get("failure_reasons", {})
    assert set(reasons) <= set(detail["failed"])
    assert all(len(value) <= 200 for value in reasons.values())
