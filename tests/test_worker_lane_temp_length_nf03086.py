"""NF-2026-03086: worker-lane validation stays clear of the Windows TEMP hang.

On Windows CreateProcess never returns while TMP/TEMP is longer than 260
characters, so a subprocess timeout cannot fire.  The worker lane's private
validation HOME (``vhXXXXXXXX`` inside the request's ``home`` directory) fell to the long
``aiworkhub_validation_exec_<request_id>`` leaf; it now takes the short
AppContainer leaf, the first-contact canary refuses such a TEMP, and the worker
lane's default row limit sits below the client's own 1800 s idle limit.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
_TESTS = Path(__file__).resolve().parent
for _entry in (_SRC, _TESTS):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

# The production context builder, its autouse fixtures and the canary loader
# each have one owner.
from test_contained_validation_home_nf01822 import (  # noqa: E402
    _isolated_memo,  # noqa: F401 -- autouse fixture
    _mute_chmod,  # noqa: F401 -- autouse fixture
    _production_ctx,
)
from test_contained_worker_command_nf03061 import _recording  # noqa: E402
from test_first_contact_canary_nf03069 import _load_canary  # noqa: E402

from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

REQUEST_ID = "req-nf03086-lanehome"
SHORT_LEAF = f"vx_{REQUEST_ID[-12:]}"
LONG_LEAF = f"{worker_workspace._EXEC_SCRATCH_NAME_PREFIX}{REQUEST_ID}"
AC = worker_workspace.WINDOWS_APPCONTAINER_BACKEND


@dataclasses.dataclass(frozen=True)
class _Workspace:
    request_id: str
    repo: Path | None
    path: Path
    home: Path


@pytest.fixture()
def windows_scratch(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The leaf choice, not the host's MAX_PATH policy, is under test."""
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace, "is_windows", lambda *_a, **_k: True)
    probed: list[Path] = []
    monkeypatch.setattr(
        worker_workspace, "_probe_exec_capable_dir", lambda d: probed.append(d) or True
    )
    # On POSIX the probe needs a real fchmod, which the imported ``_mute_chmod`` stubs out.
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda d: True)
    return probed


def _request_dir(root: Path, name: str = REQUEST_ID) -> tuple[Path, Path, Path]:
    request_dir = root / name
    worktree, home = request_dir / "worktree", request_dir / "home"
    worktree.mkdir(parents=True)
    home.mkdir()
    return request_dir, worktree, home


def _provision(workspace: object, backend: str | None) -> Path:
    return worker_workspace.provision_validation_exec_scratch(workspace, backend=backend)


def test_the_lane_home_takes_the_short_appcontainer_leaf(
    tmp_path: Path, windows_scratch: list[Path]
) -> None:
    request_dir, worktree, home = _request_dir(tmp_path)
    packet_workspace = _Workspace(REQUEST_ID, None, worktree, home)
    ctx = SimpleNamespace(audit_ledger_path=None, audit_hmac_key_path=None)
    # The production lane: a fresh mkdtemp HOME directly below <request_id>/home.
    with w._contained_validation_workspace(ctx, packet_workspace) as lane:
        lane_home = Path(lane.home)
        assert lane_home.parent == home.resolve() and lane_home.name.startswith("vh")
        scratch = _provision(lane, AC)
        try:
            assert scratch == lane_home / SHORT_LEAF
            assert windows_scratch == [scratch]
            assert sorted(os.listdir(request_dir)) == ["home", "worktree"]
        finally:
            worker_workspace.cleanup_validation_exec_scratch(scratch)


@pytest.mark.parametrize("layout", ["bare", "foreign_request", "foreign_worktree"])
def test_an_unauthenticated_lane_home_keeps_the_long_leaf(
    tmp_path: Path, windows_scratch: list[Path], layout: str
) -> None:
    if layout == "bare":
        home, worktree = tmp_path / "vh0bare", tmp_path / "worktree"
    elif layout == "foreign_request":
        _dir, worktree, request_home = _request_dir(tmp_path, "not-the-request-id")
        home = request_home / "vh0foreign"
    else:
        _dir, _worktree, request_home = _request_dir(tmp_path)
        worktree = tmp_path / "elsewhere" / "worktree"
        home = request_home / "vh0foreign"
    home.mkdir(parents=True)
    worktree.mkdir(parents=True, exist_ok=True)
    scratch = _provision(_Workspace(REQUEST_ID, None, worktree, home), AC)
    try:
        assert scratch == home.resolve() / LONG_LEAF
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)


def test_the_lane_home_off_appcontainer_keeps_the_leaf_and_root_order(
    tmp_path: Path, windows_scratch: list[Path]
) -> None:
    """The request directory never becomes a candidate root for the lane."""
    request_dir, worktree, home = _request_dir(tmp_path)
    lane_home = home / "vh0lane"
    lane_home.mkdir()
    scratch = _provision(_Workspace(REQUEST_ID, None, worktree, lane_home), None)
    try:
        assert scratch == lane_home.resolve() / LONG_LEAF
        assert sorted(os.listdir(request_dir)) == ["home", "worktree"]
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)


def test_the_worker_row_default_is_one_named_900_second_limit() -> None:
    assert w.WORKER_ROW_TIMEOUT_SECONDS == 900


@pytest.mark.parametrize("explicit", [None, 1234])
@pytest.mark.parametrize("route", ["declared_row", "worker_command"])
def test_both_worker_lanes_use_the_default_and_pass_an_explicit_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, explicit: int | None, route: str
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, ["python3 emit.py"])
    calls = _recording(monkeypatch)
    monkeypatch.setattr(w, "_auto_attach_exit_preflight", lambda _ctx: None)
    if route == "declared_row":
        result = w.validation_run(ctx, index=0, timeout_seconds=explicit)
    else:
        result = w.validation_run(ctx, command="python3 emit.py -k one", timeout_seconds=explicit)
    assert result["ok"] is True, result
    [(_commands, recorded)] = calls
    expected = w.WORKER_ROW_TIMEOUT_SECONDS if explicit is None else explicit
    assert recorded["timeout_seconds"] == expected


def _canary_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, temp_length: int, platform: str
) -> tuple[int, list[str], list[str], Path]:
    """Drive the canary's real entry point with a TEMP of ``temp_length`` chars."""
    canary = _load_canary()
    # room_base / <25-char run id> / tmp adds exactly 30 characters.
    pad = temp_length - 30 - len(str(tmp_path)) - 1
    base = tmp_path / ("b" * pad)
    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    plan = {"source": source, "revision": None, "corpus_id": None, "repository_url": None}
    seen: list[str] = []
    made: list[str] = []

    def _run_steps(_ctx: object, _table: object) -> list[dict[str, object]]:
        seen.append(os.environ["TEMP"])
        raise canary.Refused("stopped_by_test")

    with monkeypatch.context() as patch:
        patch.setattr(canary, "room_base", lambda: base)
        patch.setattr(canary, "_plan", lambda _args, _replay: plan)
        patch.setattr(canary, "run_steps", _run_steps)
        # A 260-character directory needs LongPathsEnabled to exist; only the
        # length decision is under test, so mkdir records instead of creating.
        patch.setattr(pathlib.Path, "mkdir", lambda self, *a, **k: made.append(str(self)))
        patch.setattr(canary.sys, "platform", platform)
        code = canary.main(["--source", str(source), "--out", str(tmp_path / "out.json")])
    assert code == canary.EXIT_REFUSED
    return code, seen, made, base


def test_the_canary_refuses_a_windows_temp_longer_than_260(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _code, seen, made, base = _canary_main(monkeypatch, tmp_path, 261, "win32")
    err = capsys.readouterr().err
    assert err.strip() == "refused: temp_path_too_long:261 characters > limit 260"
    assert seen == [] and made == []
    assert not base.exists()


@pytest.mark.parametrize(("length", "platform"), [(260, "win32"), (261, "linux")])
def test_the_canary_runs_at_260_and_off_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    length: int,
    platform: str,
) -> None:
    _code, seen, made, _base = _canary_main(monkeypatch, tmp_path, length, platform)
    assert capsys.readouterr().err.strip() == "refused: stopped_by_test"
    [temp] = seen
    assert len(temp) == length
    assert made == [temp]
