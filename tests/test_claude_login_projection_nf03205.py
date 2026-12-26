"""NF-2026-03205: a renewed host Claude login reaches running workers.

Before this change every Claude worker received a byte copy of the host
login, refresh token included; the first renewal anywhere made every other
copy stale and all workers ended together with a provider 401.  These tests
pin the three parts of the fix:

* the worker copy is exactly the ``claudeAiOauth`` object without its refresh
  token (an unknown shape stays a byte copy), at launch, at the auth relaunch
  and at a live update;
* the supervisor re-projects a changed host login while a claude_cli child
  runs, refuses any link on the way to the copy, and stops with the child;
* the reconciler renews a host login about to lapse at most once per back-off,
  under a host-wide non-blocking lock.

Every login here is fake, file contents are compared by digest, and no test
starts a real Claude CLI: the renewal probe and its clock are fakes.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import claude_auth  # noqa: E402
from aiworkhub import claude_login_projection as proj  # noqa: E402
from aiworkhub import platform_io  # noqa: E402
from aiworkhub import task_reconciler  # noqa: E402
from aiworkhub import worker_supervisor  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402
from aiworkhub.worker_workspace import write_json_0600  # noqa: E402
from test_reconciler_phase_timing_nf01866 import _Mgr, _patch_phases  # noqa: E402
from test_worker_supervisor import (  # noqa: E402
    SUPERVISOR_CALLER_CWD,
    _HANG_GUARD_SECONDS,
    _read_status,
    _spec,
)

# Acceptance bound: a replaced host login reaches the running child within it.
_LATENCY_BOUND_SECONDS = 1.5
# Several supervisor checks long; nothing may change in the worker meanwhile.
_QUIET_SECONDS = 3 * proj.CHECK_INTERVAL_SECONDS
_PROMPT = b"prompt"
_FAR_FUTURE_MS = 4_102_444_800_000  # 2100-01-01T00:00:00Z
_NOW = 1_900_000_000.0
_ACCESS = "accessToken"


# --- fake logins -------------------------------------------------------------


def _login(label: str, *, expires_at_ms: int = _FAR_FUTURE_MS) -> dict[str, Any]:
    """A fake host login: the Claude object plus an MCP login beside it.

    Labels of different lengths give files of different sizes, so a change is
    seen even where two writes share one coarse file timestamp.
    """
    return {
        proj.LOGIN_KEY: {
            _ACCESS: f"fake-access-{label}",
            proj.REFRESH_TOKEN_KEY: f"fake-refresh-{label}",
            proj.EXPIRES_AT_KEY: expires_at_ms,
            "scopes": ["user:inference"],
            "subscriptionType": "max",
        },
        "mcpOAuth": {
            "fake-server": {
                _ACCESS: f"fake-mcp-access-{label}",
                "refreshToken": f"fake-mcp-refresh-{label}",
            }
        },
    }


def _raw(login: dict[str, Any]) -> bytes:
    return json.dumps(login, indent=2).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _access_digest(login: dict[str, Any]) -> str:
    return _sha(login[proj.LOGIN_KEY][_ACCESS].encode("utf-8"))


def _tokens(index: int, login: dict[str, Any]) -> dict[str, str]:
    oauth = login[proj.LOGIN_KEY]
    tokens = {
        f"login{index}.{_ACCESS}": oauth[_ACCESS],
        f"login{index}.{proj.REFRESH_TOKEN_KEY}": oauth[proj.REFRESH_TOKEN_KEY],
    }
    for server, entry in login["mcpOAuth"].items():
        for key, value in entry.items():
            tokens[f"login{index}.mcpOAuth.{server}.{key}"] = value
    return tokens


def _hits(
    text: str, *logins: dict[str, Any], allow: frozenset[str] = frozenset()
) -> list[str]:
    """Labels of the tokens found in ``text``; a failing assert shows no token."""
    return sorted(
        label
        for index, login in enumerate(logins)
        for label, value in _tokens(index, login).items()
        if label not in allow and value in text
    )


def _retry_sharing(action: Callable[..., object], *args: object) -> float:
    """Run ``action`` past Windows sharing denials; the epoch its winning try began.

    The supervisor reads the host login with plain opens, which lack
    FILE_SHARE_DELETE on Windows, so a replace racing that read is retried
    the way a real login writer would.
    """
    deadline = time.monotonic() + _HANG_GUARD_SECONDS
    while True:
        started = time.time()
        try:
            action(*args)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.005)
            continue
        return started


def _write_host(path: Path, data: bytes) -> float:
    """Replace the fake host login atomically, as the Claude CLI does."""
    temp = path.with_name(f"{path.name}.{os.getpid()}.writing")
    temp.write_bytes(data)
    return _retry_sharing(os.replace, temp, path)


def _homes(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(host home, host login path, worker home); the login is not written."""
    host_home = tmp_path / "host-home"
    host_home.mkdir(mode=0o700)
    (host_home / proj.CREDENTIAL_DIR).mkdir(mode=0o700)
    worker_home = tmp_path / "worker-home"
    worker_home.mkdir(mode=0o700)
    return host_home, _copy_path(host_home), worker_home


def _copy_path(home: Path) -> Path:
    return home / proj.CREDENTIAL_DIR / proj.CREDENTIAL_FILE


def _link_dir(
    target: Path, link: Path, make_symlink: Callable[[Path, Path], None]
) -> None:
    """A directory junction on Windows (no privilege needed), else a symlink."""
    if os.name == "nt":
        import _winapi

        try:
            _winapi.CreateJunction(str(target), str(link))
        except PermissionError as exc:
            pytest.skip(
                f"junction creation denied here (WinError {getattr(exc, 'winerror', None)})"
            )
    else:
        make_symlink(target, link)


# --- projection ----------------------------------------------------------------


def test_projection_is_the_login_object_without_refresh_token() -> None:
    login = _login("v1")

    kind, data = proj.project(_raw(login))

    assert kind == proj.KIND_PROJECTED
    projected = json.loads(data)
    assert sorted(projected) == [proj.LOGIN_KEY]
    assert proj.REFRESH_TOKEN_KEY not in set(projected[proj.LOGIN_KEY])
    kept = {
        key: value
        for key, value in login[proj.LOGIN_KEY].items()
        if key != proj.REFRESH_TOKEN_KEY
    }
    assert _sha(json.dumps(projected, sort_keys=True).encode()) == _sha(
        json.dumps({proj.LOGIN_KEY: kept}, sort_keys=True).encode()
    )
    assert _hits(data.decode("utf-8"), login, allow=frozenset({f"login0.{_ACCESS}"})) == []


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        (b'{"token": "fake-v1"}\n', proj.KIND_UNKNOWN_SHAPE),
        (b'{"claudeAiOauth": "fake-not-an-object"}', proj.KIND_UNKNOWN_SHAPE),
        (b"[1, 2, 3]", proj.KIND_UNKNOWN_SHAPE),
        (b"null", proj.KIND_UNKNOWN_SHAPE),
        (b"not json at all", proj.KIND_UNPARSEABLE),
        (b'{"claudeAiOauth": {"accessToken": "fake-tru', proj.KIND_UNPARSEABLE),
        (b"", proj.KIND_UNPARSEABLE),
        (b"\xff\xfe\xfd", proj.KIND_UNPARSEABLE),
    ],
)
def test_unknown_shape_is_copied_byte_for_byte(raw: bytes, kind: str) -> None:
    assert proj.project(raw) == (kind, raw)


def test_unserialisable_projection_never_falls_back_to_the_raw_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    raw = _raw(_login("v1"))
    _write_host(host_login, raw)
    monkeypatch.setenv("HOME", str(host_home))

    def refuse(*_args: object, **_kwargs: object) -> str:
        raise ValueError("unserialisable")

    # Only the projection module's json binding: nothing else in the process.
    monkeypatch.setattr(proj, "json", SimpleNamespace(loads=json.loads, dumps=refuse))

    assert proj.project(raw) == (proj.KIND_UNPROJECTABLE, b"")
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="claude_credential_projection_failed:unprojectable",
    ):
        worker_workspace.refresh_claude_credential_projection(worker_home)
    assert not (worker_home / proj.CREDENTIAL_DIR).exists()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(1_900_000_000_000, 1_900_000_000.0, id="epoch-ms"),
        pytest.param(1_900_000_000, 1_900_000_000.0, id="epoch-s"),
        pytest.param(1.9e12, 1.9e9, id="float-ms"),
        pytest.param(True, None, id="bool"),
        pytest.param(0, None, id="zero"),
        pytest.param(-5, None, id="negative"),
        pytest.param("1900000000000", None, id="string"),
        pytest.param(None, None, id="null"),
        pytest.param(float("nan"), None, id="nan"),
        pytest.param(float("inf"), None, id="inf"),
        pytest.param(10**400, None, id="overflow"),
    ],
)
def test_expires_at_is_epoch_seconds_or_none(value: object, expected: float | None) -> None:
    raw = json.dumps({proj.LOGIN_KEY: {proj.EXPIRES_AT_KEY: value}}).encode()

    assert proj.expires_at_epoch(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [b'{"claudeAiOauth": {}}', b'{"expiresAt": 1900000000000}', b"not json"],
)
def test_expires_at_without_a_login_value_is_none(raw: bytes) -> None:
    assert proj.expires_at_epoch(raw) is None


def test_projection_writes_the_path_the_workspace_projects() -> None:
    assert Path(proj.CREDENTIAL_DIR, proj.CREDENTIAL_FILE) == Path(
        worker_workspace._CLAUDE_CREDENTIAL_RELATIVE
    )


def test_launch_refresh_writes_the_projection_and_a_content_free_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    login = _login("v1")
    raw = _raw(login)
    _write_host(host_login, raw)
    monkeypatch.setenv("HOME", str(host_home))

    receipt = worker_workspace.refresh_claude_credential_projection(worker_home)

    expected = proj.project(raw)[1]
    copy = _copy_path(worker_home)
    assert _sha(copy.read_bytes()) == _sha(expected)
    assert sorted(receipt) == [
        "destination_bytes",
        "destination_sha256",
        "refreshed",
        "source_present",
    ]
    assert (receipt["refreshed"], receipt["source_present"]) == (True, True)
    assert receipt["destination_bytes"] == len(expected)
    assert receipt["destination_sha256"] == _sha(expected)
    assert _hits(json.dumps(receipt), login) == []
    assert _sha(host_login.read_bytes()) == _sha(raw)
    if worker_workspace.posix_path_modes_supported():
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert stat.S_IMODE(copy.parent.stat().st_mode) == 0o700


def test_launch_relaunch_and_live_update_write_the_same_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    _write_host(host_login, _raw(_login("v1")))
    monkeypatch.setenv("HOME", str(host_home))
    worker_workspace.refresh_claude_credential_projection(worker_home)
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    raw_v2 = _raw(_login("v2-renewed"))
    _write_host(host_login, raw_v2)

    updater.check(1.0)
    relaunch_home = tmp_path / "relaunch-home"
    relaunch_home.mkdir(mode=0o700)
    worker_workspace.refresh_claude_credential_projection(relaunch_home)

    assert (updater.updates, updater.last_result) == (1, "updated")
    live = _sha(_copy_path(worker_home).read_bytes())
    assert live == _sha(_copy_path(relaunch_home).read_bytes())
    assert live == _sha(proj.project(raw_v2)[1])


# --- live update in the supervisor -----------------------------------------------

# The fake worker re-reads its login copy the way the Claude CLI does after a
# 401 and logs when it saw which access token -- by digest, never the token.
_CHILD = r'''
import hashlib, json, os, sys, time
copy_path, log_path, stop_path = sys.argv[1:4]
deadline = time.monotonic() + 60.0
last = None
while time.monotonic() < deadline and not os.path.exists(stop_path):
    try:
        with open(copy_path, "rb") as handle:
            raw = handle.read()
    except OSError:
        raw = last
    if raw != last:
        last = raw
        try:
            token = json.loads(raw)["claudeAiOauth"]["accessToken"]
            label = hashlib.sha256(token.encode("utf-8")).hexdigest()
        except (ValueError, KeyError, TypeError):
            label = "unparseable"
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(repr(time.time()) + " " + label + "\n")
    time.sleep(0.04)
'''


def _child_events(log_path: Path) -> list[tuple[float, str]]:
    """Complete ``(epoch, label)`` lines the fake worker has logged so far."""
    try:
        text = log_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    events = []
    for line in text.split("\n")[:-1]:
        stamp, label = line.split(" ", 1)
        events.append((float(stamp), label))
    return events


def _wait_for_label(
    log_path: Path, label: str, supervisor: subprocess.Popen[bytes]
) -> float:
    """The epoch at which the fake worker first saw ``label``."""
    deadline = time.monotonic() + _HANG_GUARD_SECONDS
    while True:
        for stamp, seen in _child_events(log_path):
            if seen == label:
                return stamp
        assert supervisor.poll() is None, "supervisor ended before the worker saw the login"
        assert time.monotonic() < deadline, "the worker never saw the login"
        time.sleep(0.01)


def _running_login_status(
    status_path: Path, supervisor: subprocess.Popen[bytes], updates: int
) -> dict[str, Any]:
    """The first running heartbeat whose login counters show ``updates``."""
    deadline = time.monotonic() + _HANG_GUARD_SECONDS
    while True:
        try:
            status = _read_status(status_path)
        except (OSError, ValueError):
            status = {}
        login = status.get("claude_login_projection") or {}
        if status.get("state") == "running" and login.get("updates") == updates:
            return status
        assert supervisor.poll() is None, "supervisor ended before reporting the update"
        assert time.monotonic() < deadline, "no running status reported the update"
        time.sleep(0.02)


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _assert_outputs_carry_no_token(run: SimpleNamespace, *logins: dict[str, Any]) -> None:
    texts = {path.name: _text(path) for path in run.outputs}
    texts["status"] = json.dumps(_read_status(run.status))
    assert {name: _hits(text, *logins) for name, text in texts.items()} == {
        name: [] for name in texts
    }


@contextlib.contextmanager
def _supervised_child(
    tmp_path: Path, host_login: Path, worker_home: Path
) -> Iterator[SimpleNamespace]:
    """Run the real supervisor with a claude_cli spec around the fake worker."""
    copy = _copy_path(worker_home)
    log_path = tmp_path / "child.log"
    stop_path = tmp_path / "child.stop"
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    spec_path, spec = _spec(
        tmp_path,
        [sys.executable, str(script), str(copy), str(log_path), str(stop_path)],
        timeout=60,
    )
    spec.update(
        {
            "adapter_id": "claude_cli",
            "heartbeat_interval_seconds": 0.1,
            worker_supervisor.WORKER_PROMPT_BYTES_SPEC_KEY: len(_PROMPT),
            **proj.spec_fields(host_login, worker_home),
        }
    )
    write_json_0600(spec_path, spec)
    prompt = tmp_path / "prompt.bin"
    prompt.write_bytes(_PROMPT)
    supervisor_out = tmp_path / "supervisor.out"
    supervisor_err = tmp_path / "supervisor.err"
    with prompt.open("rb") as stdin, supervisor_out.open("wb") as out:
        with supervisor_err.open("wb") as err:
            supervisor = subprocess.Popen(
                [sys.executable, str(Path(worker_supervisor.__file__)), "--spec", str(spec_path)],
                cwd=SUPERVISOR_CALLER_CWD,
                stdin=stdin,
                stdout=out,
                stderr=err,
                shell=False,
            )
            try:
                yield SimpleNamespace(
                    process=supervisor,
                    copy=copy,
                    log=log_path,
                    stop=stop_path,
                    status=Path(spec["status_path"]),
                    outputs=[
                        supervisor_out,
                        supervisor_err,
                        Path(spec["stdout_path"]),
                        Path(spec["stderr_path"]),
                        log_path,
                    ],
                )
            finally:
                # The worker leaves on the stop file; a hang is killed, never orphaned.
                stop_path.write_text("stop", encoding="utf-8")
                try:
                    supervisor.wait(timeout=_HANG_GUARD_SECONDS)
                except subprocess.TimeoutExpired:
                    supervisor.kill()
                    supervisor.wait()


def test_running_child_gets_the_renewed_login_and_nothing_after_it_ended(
    tmp_path: Path,
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    v1, v2, v3 = _login("v1"), _login("v2-renewed"), _login("v3-renewed-again")
    _write_host(host_login, _raw(v1))
    # The launch projection the supervisor finds in place.
    assert proj.write_worker_copy(worker_home, proj.project(_raw(v1))[1], host_login) == ""

    with _supervised_child(tmp_path, host_login, worker_home) as run:
        _wait_for_label(run.log, _access_digest(v1), run.process)
        replaced_at = _write_host(host_login, _raw(v2))
        seen_at = _wait_for_label(run.log, _access_digest(v2), run.process)
        assert seen_at - replaced_at <= _LATENCY_BOUND_SECONDS
        running = _running_login_status(run.status, run.process, updates=1)
        assert running["claude_login_projection"]["refused"] == 0
        run.stop.write_text("stop", encoding="utf-8")
        assert run.process.wait(timeout=_HANG_GUARD_SECONDS) == 0

    ended_digest = _sha(run.copy.read_bytes())
    ended_mtime = run.copy.stat().st_mtime_ns
    _write_host(host_login, _raw(v3))
    time.sleep(_QUIET_SECONDS)

    assert (_sha(run.copy.read_bytes()), run.copy.stat().st_mtime_ns) == (
        ended_digest,
        ended_mtime,
    )
    assert ended_digest == _sha(proj.project(_raw(v2))[1])
    final = _read_status(run.status)
    assert (final["state"], final["exit_code"]) == ("exited", 0)
    login_status = final["claude_login_projection"]
    assert (login_status["updates"], login_status["refused"], login_status["last_refusal"]) == (
        1,
        0,
        "",
    )
    _assert_outputs_carry_no_token(run, v1, v2, v3)


def test_bad_host_login_keeps_the_last_good_copy_and_the_child_running(
    tmp_path: Path,
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    v1, v2, v3 = _login("v1"), _login("v2-renewed"), _login("v3-renewed-again")
    _write_host(host_login, _raw(v1))
    assert proj.write_worker_copy(worker_home, proj.project(_raw(v1))[1], host_login) == ""
    good = _sha(proj.project(_raw(v2))[1])
    truncated = _raw(v3)[: len(_raw(v3)) // 2]

    with _supervised_child(tmp_path, host_login, worker_home) as run:
        _wait_for_label(run.log, _access_digest(v1), run.process)
        _write_host(host_login, _raw(v2))
        _wait_for_label(run.log, _access_digest(v2), run.process)
        for bad in (None, truncated, b"not json at all"):
            if bad is None:
                _retry_sharing(os.remove, host_login)
            else:
                _write_host(host_login, bad)
            time.sleep(_QUIET_SECONDS)
            assert run.process.poll() is None
            assert _sha(run.copy.read_bytes()) == good
            assert _child_events(run.log)[-1][1] == _access_digest(v2)
        replaced_at = _write_host(host_login, _raw(v3))
        seen_at = _wait_for_label(run.log, _access_digest(v3), run.process)
        assert seen_at - replaced_at <= _LATENCY_BOUND_SECONDS
        run.stop.write_text("stop", encoding="utf-8")
        assert run.process.wait(timeout=_HANG_GUARD_SECONDS) == 0

    login_status = _read_status(run.status)["claude_login_projection"]
    assert (login_status["updates"], login_status["refused"]) == (2, 0)
    assert login_status["skipped"] >= 3
    _assert_outputs_carry_no_token(run, v1, v2, v3)


# --- refusals ------------------------------------------------------------------------


def test_worker_claude_dir_linked_to_the_host_dir_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    v1, v2 = _login("v1"), _login("v2-renewed")
    _write_host(host_login, _raw(v1))
    _link_dir(host_login.parent, worker_home / proj.CREDENTIAL_DIR, make_symlink)
    listing = sorted(os.listdir(host_login.parent))

    written = proj.write_worker_copy(worker_home, proj.project(_raw(v1))[1], host_login)
    monkeypatch.setenv("HOME", str(host_home))
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="claude_credential_destination_symlink_forbidden",
    ):
        worker_workspace.refresh_claude_credential_projection(worker_home)
    host_after_launch = _sha(host_login.read_bytes())
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    _write_host(host_login, _raw(v2))
    updater.check(1.0)

    assert written == proj.REFUSED_DIR_LINK
    assert host_after_launch == _sha(_raw(v1))
    assert _sha(host_login.read_bytes()) == _sha(_raw(v2))
    assert sorted(os.listdir(host_login.parent)) == listing
    status = worker_supervisor._claude_login_status(updater)["claude_login_projection"]
    assert (status["refused"], status["last_refusal"], status["updates"]) == (
        1,
        proj.REFUSED_DIR_LINK,
        0,
    )
    assert _hits(json.dumps(status), v1, v2) == []


def test_worker_login_file_linked_to_the_host_login_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    v1, v2 = _login("v1"), _login("v2-renewed")
    _write_host(host_login, _raw(v1))
    (worker_home / proj.CREDENTIAL_DIR).mkdir(mode=0o700)
    make_symlink(host_login, _copy_path(worker_home))

    written = proj.write_worker_copy(worker_home, proj.project(_raw(v1))[1], host_login)
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    _write_host(host_login, _raw(v2))
    updater.check(1.0)
    monkeypatch.setenv("HOME", str(host_home))
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="claude_credential_destination_symlink_forbidden",
    ):
        worker_workspace.refresh_claude_credential_projection(worker_home)

    assert written == proj.REFUSED_FILE_LINK
    assert (updater.refused, updater.last_refusal) == (1, proj.REFUSED_FILE_LINK)
    assert _sha(host_login.read_bytes()) == _sha(_raw(v2))
    assert _hits(json.dumps(updater.status()), v1, v2) == []


def test_worker_home_that_is_the_host_home_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_home, host_login, _worker_home = _homes(tmp_path)
    v1, v2 = _login("v1"), _login("v2-renewed")
    _write_host(host_login, _raw(v1))

    written = proj.write_worker_copy(host_home, proj.project(_raw(v1))[1], host_login)
    monkeypatch.setenv("HOME", str(host_home))
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="claude_credential_destination_is_host_login",
    ):
        worker_workspace.refresh_claude_credential_projection(host_home)
    host_after_launch = _sha(host_login.read_bytes())
    updater = proj.LiveLoginUpdater(str(host_login), str(host_home), now=0.0)
    _write_host(host_login, _raw(v2))
    updater.check(1.0)

    assert written == proj.REFUSED_HOST_DIR
    assert host_after_launch == _sha(_raw(v1))
    assert (updater.refused, updater.last_refusal) == (1, proj.REFUSED_HOST_DIR)
    assert _sha(host_login.read_bytes()) == _sha(_raw(v2))
    assert _hits(json.dumps(updater.status()), v1, v2) == []


def test_worker_home_that_is_a_link_is_refused(
    tmp_path: Path, make_symlink: Callable[[Path, Path], None]
) -> None:
    host_home, host_login, worker_home = _homes(tmp_path)
    v1, v2 = _login("v1"), _login("v2-renewed")
    _write_host(host_login, _raw(v1))
    assert proj.write_worker_copy(worker_home, proj.project(_raw(v1))[1], host_login) == ""
    before = _sha(_copy_path(worker_home).read_bytes())
    linked_home = tmp_path / "linked-home"
    _link_dir(worker_home, linked_home, make_symlink)

    written = proj.write_worker_copy(linked_home, proj.project(_raw(v2))[1], host_login)
    updater = proj.LiveLoginUpdater(str(host_login), str(linked_home), now=0.0)
    _write_host(host_login, _raw(v2))
    updater.check(1.0)

    assert written == proj.REFUSED_HOME_LINK
    assert (updater.refused, updater.last_refusal) == (1, proj.REFUSED_HOME_LINK)
    assert _sha(_copy_path(worker_home).read_bytes()) == before


# --- the updater on its own ------------------------------------------------------


def _launched(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    """A host login and the worker copy the launch projected from it."""
    _host_home, host_login, worker_home = _homes(tmp_path)
    login = _login("v1")
    _write_host(host_login, _raw(login))
    assert proj.write_worker_copy(worker_home, proj.project(_raw(login))[1], host_login) == ""
    return host_login, worker_home, login


def test_live_update_never_creates_a_copy_the_launch_did_not_write(tmp_path: Path) -> None:
    _host_home, host_login, worker_home = _homes(tmp_path)
    _write_host(host_login, _raw(_login("v1")))
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)

    _write_host(host_login, _raw(_login("v2-renewed")))
    updater.check(1.0)
    updater.check(2.0)
    assert (updater.skipped, updater.last_result, updater.updates) == (
        1,
        proj.COPY_MISSING,
        0,
    )
    assert not (worker_home / proj.CREDENTIAL_DIR).exists()

    (worker_home / proj.CREDENTIAL_DIR).mkdir(mode=0o700)
    _write_host(host_login, _raw(_login("v3-renewed-again")))
    updater.check(3.0)
    assert (updater.skipped, updater.last_result, updater.updates) == (
        2,
        proj.COPY_MISSING,
        0,
    )
    assert not _copy_path(worker_home).exists()


def test_live_update_catches_a_host_change_made_before_the_supervisor_started(
    tmp_path: Path,
) -> None:
    host_login, worker_home, _login_v1 = _launched(tmp_path)
    raw_v2 = _raw(_login("v2-renewed"))
    deadline = time.monotonic() + _HANG_GUARD_SECONDS
    _write_host(host_login, raw_v2)
    while host_login.stat().st_mtime_ns <= _copy_path(worker_home).stat().st_mtime_ns:
        assert time.monotonic() < deadline, "host login never got a newer timestamp"
        time.sleep(0.02)
        _write_host(host_login, raw_v2)

    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    updater.check(1.0)

    assert updater.updates == 1
    assert _sha(_copy_path(worker_home).read_bytes()) == _sha(proj.project(raw_v2)[1])


def test_live_update_catches_a_host_change_the_launch_wrote_over(tmp_path: Path) -> None:
    """Renewed between the launch's read and its write: the copy is newer, its login older."""
    host_login, worker_home, _login_v1 = _launched(tmp_path)
    raw_v2 = _raw(_login("v2-renewed"))
    _write_host(host_login, raw_v2)
    older = _copy_path(worker_home).stat().st_mtime_ns - 5_000_000_000
    os.utime(host_login, ns=(older, older))

    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    updater.check(1.0)
    assert updater.updates == 1
    assert _sha(_copy_path(worker_home).read_bytes()) == _sha(proj.project(raw_v2)[1])

    os.utime(host_login, ns=(older + 1, older + 1))
    updater.check(2.0)
    assert updater.updates == 1, "an equal copy is not written again"


def test_busy_copy_is_kept_and_written_at_a_later_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_login, worker_home, login = _launched(tmp_path)
    raw_v2 = _raw(_login("v2-renewed"))
    _write_host(host_login, raw_v2)
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    # The by-path rename, the only one Windows has, runs here on every platform.
    monkeypatch.setattr(proj, "_DIR_FD_WRITES", False)
    real = proj.write_worker_copy

    def busy(_source: str, _target: str) -> None:
        raise PermissionError(13, "sharing violation")

    monkeypatch.setattr(proj, "write_worker_copy", functools.partial(real, replace=busy))
    updater.check(1.0)
    expected = "destination_busy" if platform_io.is_windows() else "write_failed:PermissionError"
    assert (updater.failed, updater.updates, updater.last_result) == (1, 0, expected)
    copy = _copy_path(worker_home)
    assert _sha(copy.read_bytes()) == _sha(proj.project(_raw(login))[1])
    assert [entry.name for entry in copy.parent.iterdir()] == [copy.name]

    monkeypatch.setattr(proj, "write_worker_copy", real)
    updater.check(2.0)
    assert (updater.updates, updater.last_result) == (1, "updated")
    assert _sha(copy.read_bytes()) == _sha(proj.project(raw_v2)[1])


def test_live_update_checks_at_most_once_per_interval(tmp_path: Path) -> None:
    host_login, worker_home, login = _launched(tmp_path)
    launched = _sha(proj.project(_raw(login))[1])
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    raw_v2 = _raw(_login("v2-renewed"))
    _write_host(host_login, raw_v2)

    updater.check(proj.CHECK_INTERVAL_SECONDS / 2)
    assert updater.updates == 0
    assert _sha(_copy_path(worker_home).read_bytes()) == launched

    updater.check(proj.CHECK_INTERVAL_SECONDS + 0.01)
    assert updater.updates == 1
    assert _sha(_copy_path(worker_home).read_bytes()) == _sha(proj.project(raw_v2)[1])


def test_live_update_check_never_raises_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_login, worker_home, login = _launched(tmp_path)
    launched = _sha(proj.project(_raw(login))[1])
    updater = proj.LiveLoginUpdater(str(host_login), str(worker_home), now=0.0)
    v2 = _login("v2-renewed")
    _write_host(host_login, _raw(v2))
    real_read = proj.read_host_login

    def broken(_path: object) -> bytes:
        # An error text carrying a token must not reach the status.
        raise RuntimeError(v2[proj.LOGIN_KEY][_ACCESS])

    monkeypatch.setattr(proj, "read_host_login", broken)
    updater.check(1.0)
    assert (updater.failed, updater.last_result) == (1, "update_failed:RuntimeError")
    assert _sha(_copy_path(worker_home).read_bytes()) == launched
    assert _hits(json.dumps(updater.status()), v2) == []

    monkeypatch.setattr(proj, "read_host_login", real_read)
    updater.check(2.0)
    assert (updater.updates, updater.last_result) == (1, "updated")


@pytest.mark.parametrize(
    "change",
    [
        {"adapter_id": "codex_cli"},
        {"adapter_id": None},
        {proj.SPEC_SOURCE_KEY: None},
        {proj.SPEC_HOME_KEY: None},
        {proj.SPEC_SOURCE_KEY: "relative/.credentials.json"},
        {proj.SPEC_HOME_KEY: "relative-home"},
        {proj.SPEC_HOME_KEY: 7},
    ],
)
def test_updater_needs_a_claude_spec_with_both_absolute_fields(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    _host_home, host_login, worker_home = _homes(tmp_path)
    spec: dict[str, Any] = {"adapter_id": "claude_cli", **proj.spec_fields(host_login, worker_home)}
    assert isinstance(proj.updater_from_spec(spec, now=0.0), proj.LiveLoginUpdater)

    spec.update(change)
    spec = {key: value for key, value in spec.items() if value is not None}

    assert proj.updater_from_spec(spec, now=0.0) is None


@pytest.mark.parametrize(
    "adapter_id",
    [
        "codex_cli",
        "opencode_cli",
        "deepseek_copilot_cli",
        "glm_copilot_cli",
        "grok_kilo_cli",
        "vscode_lm",
        "",
    ],
)
def test_other_adapters_keep_their_supervisor_spec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapter_id: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))

    assert worker_workspace.claude_login_spec_fields(adapter_id, tmp_path / "worker-home") == {}
    spec = {
        "adapter_id": adapter_id,
        **proj.spec_fields(tmp_path / "host-home" / ".credentials.json", tmp_path / "w"),
    }
    assert worker_supervisor._claude_login_updater(spec, adapter_id) is None
    assert worker_supervisor._claude_login_status(None) == {}


def test_claude_spec_fields_name_the_host_login_and_the_worker_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_home = tmp_path / "host-home"
    worker_home = tmp_path / "worker-home"
    monkeypatch.setenv("HOME", str(host_home))

    fields = worker_workspace.claude_login_spec_fields("claude_cli", worker_home)

    assert fields == {
        proj.SPEC_SOURCE_KEY: os.path.abspath(_copy_path(host_home)),
        proj.SPEC_HOME_KEY: os.path.abspath(worker_home),
    }
    assert Path(fields[proj.SPEC_SOURCE_KEY]) == worker_workspace.host_claude_login_path()
    updater = worker_supervisor._claude_login_updater(
        {"adapter_id": "claude_cli", **fields}, "claude_cli"
    )
    assert isinstance(updater, proj.LiveLoginUpdater)
    assert worker_supervisor._claude_login_updater({"adapter_id": "claude_cli"}, "claude_cli") is None


# --- renewal ---------------------------------------------------------------------------


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Probe:
    """Stands in for ``claude auth status --json``; records each run."""

    def __init__(self, action: Callable[[], object] | None = None) -> None:
        self.calls: list[str] = []
        self._action = action

    def __call__(self, executable: str) -> object:
        self.calls.append(executable)
        if self._action is not None:
            self._action()
        return {"ok": True}


def _write_login(path: Path, expires_epoch: float) -> None:
    _write_host(path, _raw(_login("renewal", expires_at_ms=int(expires_epoch * 1000))))


@pytest.fixture
def renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    claude_auth.invalidate()
    recorded: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        claude_auth,
        "record_runtime_auth_failure",
        lambda *args, **_kwargs: recorded.append(args),
    )
    executable = tmp_path / "bin" / "claude"
    executable.parent.mkdir()
    executable.write_bytes(b"fake claude cli")
    login = tmp_path / "host-home" / proj.CREDENTIAL_DIR / proj.CREDENTIAL_FILE
    login.parent.mkdir(parents=True)
    yield SimpleNamespace(
        executable=executable,
        login=login,
        lock=tmp_path / "state" / claude_auth.RENEWAL_LOCK_FILENAME,
        clock=_Clock(_NOW),
        recorded=recorded,
    )
    claude_auth.invalidate()


def _renew(
    renewal: SimpleNamespace, probe: _Probe, executable: str | None = None
) -> dict[str, str]:
    return claude_auth.renew_host_login_if_due(
        renewal.login,
        lock_path=renewal.lock,
        probe=probe,
        clock=renewal.clock,
        executable=executable or str(renewal.executable),
    )


def test_renewal_without_a_login_or_its_expiry_starts_nothing(renewal: SimpleNamespace) -> None:
    probe = _Probe()

    assert _renew(renewal, probe) == {"state": "skipped", "reason": "no_login"}
    renewal.login.write_bytes(b'{"claudeAiOauth": {"accessToken": "fake-access"}}')
    assert _renew(renewal, probe) == {"state": "skipped", "reason": "expiry_unknown"}
    renewal.login.write_bytes(b"not json")
    assert _renew(renewal, probe) == {"state": "skipped", "reason": "expiry_unknown"}

    assert probe.calls == []
    assert not renewal.lock.exists()


@pytest.mark.parametrize("lead", [3600.0, claude_auth.RENEWAL_LEAD_SECONDS + 5])
def test_renewal_of_a_login_not_due_reads_once_and_takes_no_lock(
    renewal: SimpleNamespace, lead: float
) -> None:
    _write_login(renewal.login, renewal.clock.now + lead)
    probe = _Probe()

    assert _renew(renewal, probe) == {"state": "skipped", "reason": "not_due"}
    assert probe.calls == []
    assert not renewal.lock.exists()


def test_renewal_skips_while_another_process_holds_the_lock(renewal: SimpleNamespace) -> None:
    _write_login(renewal.login, renewal.clock.now + 60)
    probe = _Probe()
    renewal.lock.parent.mkdir(parents=True)
    fd = os.open(str(renewal.lock), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        platform_io.lock_fd(fd, blocking=False)
        try:
            busy = _renew(renewal, probe)
        finally:
            platform_io.unlock_fd(fd)
    finally:
        os.close(fd)

    assert busy == {"state": "skipped", "reason": "lock_busy"}
    assert probe.calls == []
    assert _renew(renewal, probe) == {"state": "attempted", "reason": "expiry_unchanged"}
    assert len(probe.calls) == 1


def test_renewal_when_due_probes_once_then_backs_off_host_wide(
    renewal: SimpleNamespace,
) -> None:
    start = renewal.clock.now
    _write_login(renewal.login, start + 60)
    probe = _Probe()

    assert _renew(renewal, probe) == {"state": "attempted", "reason": "expiry_unchanged"}
    assert probe.calls == [str(renewal.executable.resolve(strict=True))]

    renewal.clock.now = start + 30
    assert _renew(renewal, probe) == {"state": "skipped", "reason": "renewal_backoff"}
    # Another hub on this host: no in-process memo, the stamp in the lock holds.
    claude_auth.invalidate()
    assert _renew(renewal, probe) == {"state": "skipped", "reason": "renewal_backoff"}
    assert len(probe.calls) == 1

    renewal.clock.now = start + claude_auth.RENEWAL_RETRY_SECONDS + 1
    assert _renew(renewal, probe) == {"state": "attempted", "reason": "expiry_unchanged"}
    assert len(probe.calls) == 2
    assert renewal.recorded == []


def test_renewal_backoff_ends_when_the_clock_was_set_back(renewal: SimpleNamespace) -> None:
    start = renewal.clock.now
    _write_login(renewal.login, start - 7200)
    probe = _Probe()
    assert _renew(renewal, probe)["state"] == "attempted"

    # The stamp is now an hour ahead: neither this hub's memo nor the shared one holds.
    renewal.clock.now = start - 3600
    assert _renew(renewal, probe)["state"] == "attempted"
    renewal.clock.now = start - 7200
    claude_auth.invalidate()
    assert _renew(renewal, probe)["state"] == "attempted"
    assert len(probe.calls) == 3


def test_renewal_of_a_lapsed_login_reports_renewed(renewal: SimpleNamespace) -> None:
    start = renewal.clock.now
    _write_login(renewal.login, start - 10)
    probe = _Probe(action=lambda: _write_login(renewal.login, start + 8 * 3600))

    assert _renew(renewal, probe) == {"state": "renewed", "reason": "expiry_extended"}
    assert _renew(renewal, probe) == {"state": "skipped", "reason": "not_due"}
    assert len(probe.calls) == 1


def test_renewal_probe_failure_backs_off_and_never_marks_the_login_rejected(
    renewal: SimpleNamespace,
) -> None:
    _write_login(renewal.login, renewal.clock.now + 60)

    def explode() -> None:
        raise RuntimeError("probe exploded")

    probe = _Probe(action=explode)

    assert _renew(renewal, probe) == {
        "state": "attempted",
        "reason": "probe_failed:RuntimeError",
    }
    assert _renew(renewal, probe) == {"state": "skipped", "reason": "renewal_backoff"}
    assert len(probe.calls) == 1
    assert (len(claude_auth._cache), len(claude_auth._runtime_failures)) == (0, 0)
    assert renewal.recorded == []


def test_renewal_without_a_usable_cli_is_not_an_attempt(renewal: SimpleNamespace) -> None:
    _write_login(renewal.login, renewal.clock.now + 60)
    probe = _Probe()
    missing = str(renewal.executable.parent / "missing-claude")
    not_run = {"state": "skipped", "reason": "probe_not_run:claude_executable_invalid"}

    assert _renew(renewal, probe, missing) == not_run
    assert _renew(renewal, probe, missing) == {"state": "skipped", "reason": "renewal_backoff"}
    # Only this hub waited: no host-wide stamp was left for the others.
    claude_auth.invalidate()
    assert _renew(renewal, probe, missing) == not_run
    assert probe.calls == []


def test_renewal_never_raises(
    renewal: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_args: object, **_kwargs: object) -> dict[str, str]:
        raise RuntimeError("renewal exploded")

    monkeypatch.setattr(claude_auth, "_renew_host_login", explode)

    assert _renew(renewal, _Probe()) == {
        "state": "skipped",
        "reason": "renewal_failed:RuntimeError",
    }


# --- the reconciler step -----------------------------------------------------------


class _Ledger:
    def __init__(self, rows: dict[str, Any] | Exception) -> None:
        self._rows = rows

    def _latest_by_request(self) -> dict[str, Any]:
        if isinstance(self._rows, Exception):
            raise self._rows
        return self._rows


@pytest.fixture
def renew_calls(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []

    def fake(login_path: Path, **_kwargs: object) -> dict[str, str]:
        calls.append(login_path)
        return {"state": "skipped", "reason": "not_due"}

    monkeypatch.setattr(task_reconciler.claude_auth, "renew_host_login_if_due", fake)
    return calls


@pytest.mark.parametrize(
    "rows",
    [
        {},
        {"r1": {"adapter_id": "codex_cli", "state": "running"}},
        {"r1": {"adapter_id": "claude_cli", "state": "exited"}},
        {
            "r1": {"adapter_id": "claude_cli", "state": "failed"},
            "r2": {"adapter_id": "opencode_cli", "state": "starting"},
        },
    ],
)
def test_reconciler_renewal_needs_a_live_claude_request(
    renew_calls: list[Path], rows: dict[str, Any]
) -> None:
    assert task_reconciler._renew_claude_login(_Ledger(rows)) == {
        "state": "skipped",
        "reason": "no_live_claude_request",
    }
    assert task_reconciler._renew_claude_login(SimpleNamespace()) == {
        "state": "skipped",
        "reason": "no_process_ledger",
    }
    assert renew_calls == []


@pytest.mark.parametrize(
    "state", sorted(task_reconciler.process_launcher.ACTIVE_PROCESS_STATES)
)
def test_reconciler_renewal_runs_for_a_live_claude_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, renew_calls: list[Path], state: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))
    rows = {
        "r1": {"adapter_id": "codex_cli", "state": "running"},
        "r2": {"adapter_id": "claude_cli", "state": state},
    }

    result = task_reconciler._renew_claude_login(_Ledger(rows))

    assert result == {"state": "skipped", "reason": "not_due"}
    assert renew_calls == [_copy_path(tmp_path / "host-home")]


def test_reconciler_renewal_never_raises(renew_calls: list[Path]) -> None:
    assert task_reconciler._renew_claude_login(_Ledger(RuntimeError("ledger exploded"))) == {
        "state": "skipped",
        "reason": "RuntimeError",
    }
    assert renew_calls == []


def test_run_scan_reports_the_renewal_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, renew_calls: list[Path]
) -> None:
    _patch_phases(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))

    class _LiveMgr(_Mgr):
        def _latest_by_request(self) -> dict[str, Any]:
            return {"r1": {"adapter_id": "claude_cli", "state": "running"}}

    live = task_reconciler.run_scan(_LiveMgr(tmp_path), include_gc=False)
    plain = task_reconciler.run_scan(_Mgr(tmp_path), include_gc=False)

    assert live["claude_login_renewal"] == {"state": "skipped", "reason": "not_due"}
    assert plain["claude_login_renewal"] == {"state": "skipped", "reason": "no_process_ledger"}
    assert len(renew_calls) == 1
