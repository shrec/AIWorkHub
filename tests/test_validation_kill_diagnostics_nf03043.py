"""NF-2026-03043: a killed or timed-out validation row names its blocker.

Owner rule: a row the stall watchdog or the backstop kills -- run_watched, and
the AppContainer wait's stall and its TIMEOUT outcome -- ends its stderr with
one bounded block naming each live process of its tree (pid and command line),
captured before the kill; a capture that fails or hangs is named in the block
and never changes the verdict.  pytest dumps a hung test's thread stacks
(faulthandler_timeout, dump only), and the session's hub-mail teardown never
follows a directory symlink or junction.
"""

from __future__ import annotations

import contextlib
import enum
import os
import re
import subprocess
import sys
import threading
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import conftest
from aiworkhub import hub_mail_net
from aiworkhub import validation_stall as vs
from aiworkhub.windows_appcontainer import (
    AppContainerLifecycleResult,
    AppContainerLifecycleState,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
# NF-2026-02486: 4 s, not less -- interpreter startup inside the Windows
# AppContainer can block past a shorter window with no output or visible CPU.
STALL = 4.0
# The quality gate's row limit the NF-2026-03043 hang ran into.
GATE_ROW_LIMIT_SECONDS = 900
HUNG_HEAD = f"{vs.PROCESS_TREE_MARKER}:before={vs.HUNG_REASON_PREFIX}"
BACKSTOP_HEAD = f"{vs.PROCESS_TREE_MARKER}:before={vs.BACKSTOP_REASON_PREFIX}"
UNAVAILABLE = f":{vs.PROCESS_TREE_UNAVAILABLE}:"
# Where validation_stall lists a process tree; elsewhere the block names the platform.
TREE_LISTED = sys.platform == "win32" or sys.platform.startswith("linux")
_HEAD_RE = re.compile(
    rf"{re.escape(vs.PROCESS_TREE_MARKER)}:before=[a-z_]+:root=(\d+):processes=(\d+)$"
)


@pytest.fixture(autouse=True)
def _children_at_the_runner_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real children at the runner's own priority, as in test_validation_stall_nf02269."""

    monkeypatch.setattr(vs, "background_creationflags", lambda: 0)
    monkeypatch.setattr(vs, "lower_background_priority", lambda pid: None)


def _python(code: str) -> list[str]:
    # -I -S: these children need only the stdlib, so skip site/.pth processing.
    return [sys.executable, "-I", "-S", "-c", code]


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return vs.run_watched(
        argv, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, check=False, shell=False,
    )


def _spawn(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _python(code), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def _token() -> str:
    # It leads each child's -c code, so it sits inside the clipped command-line field.
    return f"nf03043-{uuid.uuid4().hex}"


def _block(stderr: object, head: str) -> str:
    """The process-tree block opening at ``head`` in ``stderr``, to its end."""

    text = str(stderr or "")
    assert head in text, text[-2_000:]
    return text[text.index(head):]


def _listed(block: str) -> dict[int, str]:
    """``{pid: label}`` for every process line of ``block``."""

    listed: dict[int, str] = {}
    for line in block.splitlines()[1:]:
        if not line.startswith("  pid="):
            continue
        pids, _, label = line[len("  pid="):].partition(" ")
        for pid in pids.split(","):
            if pid.isdigit():
                listed[int(pid)] = label
    return listed


def _assert_root_listed(block: str, token: str) -> int | None:
    """``block`` names its root pid with the command line carrying ``token``.

    Answers that root pid; ``None`` where the platform lists no tree, whose
    block must then say so instead.
    """

    head = block.splitlines()[0]
    if not TREE_LISTED:
        assert f"{UNAVAILABLE}platform_unsupported:" in head, block
        return None
    match = _HEAD_RE.match(head)
    assert match, block
    root = int(match.group(1))
    label = _listed(block).get(root, "")
    assert label.startswith("cmd=") and token in label, block
    return root


def _recording(
    monkeypatch: pytest.MonkeyPatch, events: list[str], *, kills: bool = True
) -> None:
    """Record each tree capture (and, with ``kills``, each tree kill) in ``events``."""

    capture, kill = vs.capture_process_tree, vs.kill_process_tree

    def recorded_capture(pid: int | None, before: str, *, listable: bool = True) -> str:
        events.append(f"capture:{before}")
        return capture(pid, before, listable=listable)

    def recorded_kill(proc: Any, **kwargs: Any) -> None:
        events.append("kill")
        kill(proc, **kwargs)

    monkeypatch.setattr(vs, "capture_process_tree", recorded_capture)
    if kills:
        monkeypatch.setattr(vs, "kill_process_tree", recorded_kill)


def _explode(pid: int | None, before: str, listable: bool) -> str:
    raise RuntimeError("probe exploded")


# --------------------------------------------------------------------------- #
# run_watched: the stall and the backstop kill name the live tree.
# --------------------------------------------------------------------------- #


def test_a_stall_kill_names_the_live_tree_after_the_stderr_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(vs.STALL_SECONDS_ENV, str(STALL))
    events: list[str] = []
    _recording(monkeypatch, events)
    token = _token()
    code = (
        f"# {token}\n"
        "import sys, time\n"
        "sys.stderr.write('tail-before-the-hang\\n'); sys.stderr.flush()\n"
        "time.sleep(120)\n"
    )
    with pytest.raises(vs.ValidationStalled) as caught:
        _run(_python(code), timeout=120)
    assert caught.value.stall_seconds == STALL  # the verdict is the stall's own
    assert events[:2] == [f"capture:{vs.HUNG_REASON_PREFIX}", "kill"], events
    stderr = str(caught.value.stderr)
    assert stderr.index("tail-before-the-hang") < stderr.index(HUNG_HEAD)
    block = _block(stderr, HUNG_HEAD)
    _assert_root_listed(block, token)
    assert len(block) <= vs._PROCESS_TREE_MAX_CHARS + 1  # +1: the closing newline


def test_a_backstop_kill_names_the_live_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(vs.STALL_SECONDS_ENV, "120")  # only the backstop may end this row
    events: list[str] = []
    _recording(monkeypatch, events)
    token = _token()
    code = (
        f"# {token}\n"
        "import time\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.2)\n"
    )
    with pytest.raises(vs.ValidationBackstop) as caught:
        _run(_python(code), timeout=6)
    assert not isinstance(caught.value, vs.ValidationStalled)
    assert events[:2] == [f"capture:{vs.BACKSTOP_REASON_PREFIX}", "kill"], events
    _assert_root_listed(_block(caught.value.stderr, BACKSTOP_HEAD), token)


def test_a_failing_capture_never_changes_the_stall_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(vs.STALL_SECONDS_ENV, str(STALL))
    events: list[str] = []
    _recording(monkeypatch, events)
    monkeypatch.setattr(vs, "_render_process_tree", _explode)
    with pytest.raises(vs.ValidationStalled) as caught:
        _run(_python("import time; time.sleep(120)"), timeout=120)
    assert caught.value.stall_seconds == STALL
    assert events[:2] == [f"capture:{vs.HUNG_REASON_PREFIX}", "kill"], events
    block = _block(caught.value.stderr, HUNG_HEAD)
    assert f"{UNAVAILABLE}capture_failed:RuntimeError:probe exploded" in block, block


def test_a_failing_or_hanging_probe_is_named_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(pid: int | None, before: str, listable: bool) -> str:
        raise OSError("access\ndenied")

    monkeypatch.setattr(vs, "_render_process_tree", refuse)
    assert vs.capture_process_tree(4242, vs.BACKSTOP_REASON_PREFIX) == (
        f"{BACKSTOP_HEAD}:root=4242{UNAVAILABLE}capture_failed:OSError:access\\ndenied"
    )
    release = threading.Event()

    def hang(pid: int | None, before: str, listable: bool) -> str:
        release.wait(60)
        return "late"

    monkeypatch.setattr(vs, "_render_process_tree", hang)
    monkeypatch.setattr(vs, "PROCESS_TREE_CAPTURE_SECONDS", 0.2)
    try:
        block = vs.capture_process_tree(4242, vs.BACKSTOP_REASON_PREFIX)
    finally:
        release.set()
    assert block == f"{BACKSTOP_HEAD}:root=4242{UNAVAILABLE}capture_timed_out:0.2s"


# --------------------------------------------------------------------------- #
# The AppContainer wait: its stall, and its TIMEOUT outcome the caller kills.
# --------------------------------------------------------------------------- #


class _PopenLaunch:
    """An AppContainerLaunch-shaped view of a real child: ``pid``, ``wait``, ``terminate``."""

    def __init__(self, proc: subprocess.Popen[bytes], events: list[str]) -> None:
        self.proc = proc
        self.pid = proc.pid
        self.events = events

    def wait(self, timeout_ms: int) -> AppContainerLifecycleResult:
        try:
            code = self.proc.wait(timeout_ms / 1000)
        except subprocess.TimeoutExpired:
            return AppContainerLifecycleResult(AppContainerLifecycleState.TIMEOUT)
        return AppContainerLifecycleResult(AppContainerLifecycleState.EXITED, exit_code=code)

    def terminate(self) -> None:
        self.events.append("terminate")
        vs.kill_process_tree(self.proc, wait_seconds=10)


def _drains(
    proc: subprocess.Popen[bytes], captured: dict[str, bytes], watchdog: vs.StallWatchdog
) -> tuple[list[threading.Thread], threading.Event]:
    """Drains shaped like worker_workspace's: each stores its bytes once, when it ends."""

    started = threading.Event()

    def drain(stream: Any, key: str) -> None:
        chunks: list[bytes] = []
        try:
            while True:
                chunk = os.read(stream.fileno(), 65_536)
                if not chunk:
                    break
                chunks.append(chunk)
                watchdog.note_output(len(chunk))
                started.set()
        except OSError:
            pass
        finally:
            captured[key] = b"".join(chunks)

    threads = [
        threading.Thread(target=drain, args=(proc.stdout, "stdout"), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, "stderr"), daemon=True),
    ]
    for thread in threads:
        thread.start()
    return threads, started


def test_an_appcontainer_stall_names_the_tree_before_it_terminates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _recording(monkeypatch, events, kills=False)
    token = _token()
    code = (
        f"# {token}\n"
        "import sys, time\n"
        "sys.stderr.write('tail-before-the-hang\\n'); sys.stderr.flush()\n"
        "time.sleep(120)\n"
    )
    captured = {"stdout": b"", "stderr": b""}
    watchdog = vs.StallWatchdog(STALL)
    with _spawn(code) as proc:
        try:
            launch = _PopenLaunch(proc, events)
            drains, started = _drains(proc, captured, watchdog)
            assert started.wait(60), "the child never wrote"
            with pytest.raises(vs.ValidationStalled) as caught:
                vs.wait_appcontainer_watched(
                    launch, 120_000, drains, captured, ["pytest"], watchdog=watchdog,
                    error_type=OSError, join_seconds=10,
                )
        finally:
            vs.kill_process_tree(proc, wait_seconds=10)
    assert caught.value.stall_seconds == STALL
    assert events[:2] == [f"capture:{vs.HUNG_REASON_PREFIX}", "terminate"], events
    stderr = str(caught.value.stderr)
    assert stderr.index("tail-before-the-hang") < stderr.index(HUNG_HEAD)
    root = _assert_root_listed(_block(stderr, HUNG_HEAD), token)
    assert root in (None, proc.pid)


def test_an_appcontainer_timeout_lands_the_tree_after_the_drained_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _recording(monkeypatch, events, kills=False)
    token = _token()
    code = (
        f"# {token}\n"
        "import sys, time\n"
        "sys.stderr.write('tail-before-the-timeout\\n'); sys.stderr.flush()\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.2)\n"
    )
    captured = {"stdout": b"", "stderr": b""}
    watchdog = vs.StallWatchdog(120)
    with _spawn(code) as proc:
        try:
            launch = _PopenLaunch(proc, events)
            drains, started = _drains(proc, captured, watchdog)
            assert started.wait(60), "the child never wrote"
            outcome = vs.wait_appcontainer_watched(
                launch, 1_000, drains, captured, ["pytest"], watchdog=watchdog,
                error_type=OSError, join_seconds=10,
            )
            assert outcome.state is AppContainerLifecycleState.TIMEOUT
            # Captured while the tree lived, then terminated here -- not by the caller.
            assert events == [f"capture:{vs.BACKSTOP_REASON_PREFIX}", "terminate"], events
            # worker_workspace then terminates, joins its drains and decodes: replay it.
            launch.terminate()
            for thread in drains:
                thread.join(10)
            assert not any(thread.is_alive() for thread in drains)
            stderr = captured["stderr"].decode("utf-8", errors="replace")
        finally:
            vs.kill_process_tree(proc, wait_seconds=10)
    assert stderr.startswith("tail-before-the-timeout"), stderr
    assert stderr.index("tail-before-the-timeout") < stderr.index(BACKSTOP_HEAD)
    root = _assert_root_listed(_block(stderr, BACKSTOP_HEAD), token)
    assert root in (None, proc.pid)


@pytest.mark.parametrize(
    "outcome",
    [
        AppContainerLifecycleResult(AppContainerLifecycleState.EXITED, exit_code=0),
        AppContainerLifecycleResult(AppContainerLifecycleState.ERROR, win_error=5),
        0,
    ],
    ids=["exited", "error", "plain"],
)
def test_any_other_outcome_is_returned_untouched(
    monkeypatch: pytest.MonkeyPatch, outcome: object
) -> None:
    events: list[str] = []
    _recording(monkeypatch, events, kills=False)
    terminated: list[bool] = []
    launch = SimpleNamespace(
        pid=None, wait=lambda timeout_ms: outcome, terminate=lambda: terminated.append(True)
    )
    captured = {"stdout": b"out", "stderr": b"err"}
    result = vs.wait_appcontainer_watched(
        launch, 1_000, [], captured, ["pytest"],
        watchdog=vs.StallWatchdog(120, cpu_probe=lambda: None),
        error_type=OSError, join_seconds=0.1,
    )
    assert result is outcome
    assert events == [] and terminated == []
    assert captured == {"stdout": b"out", "stderr": b"err"}


def test_a_failing_capture_or_terminate_never_changes_the_timeout_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse() -> None:
        raise OSError("already gone")

    monkeypatch.setattr(vs, "_render_process_tree", _explode)
    outcome = AppContainerLifecycleResult(AppContainerLifecycleState.TIMEOUT)
    launch = SimpleNamespace(pid=None, wait=lambda timeout_ms: outcome, terminate=refuse)
    captured = {"stdout": b"", "stderr": b"tail"}
    result = vs.wait_appcontainer_watched(
        launch, 1_000, [], captured, ["pytest"],
        watchdog=vs.StallWatchdog(120, cpu_probe=lambda: None),
        error_type=OSError, join_seconds=0.1,
    )
    assert result is outcome
    stderr = captured["stderr"].decode("utf-8")
    assert stderr.startswith(f"tail\n{BACKSTOP_HEAD}:root=none"), stderr
    assert f"{UNAVAILABLE}capture_failed:RuntimeError:probe exploded" in stderr, stderr


def test_a_timeout_is_judged_by_the_outcome_states_own_enum() -> None:
    class Elsewhere(enum.Enum):  # the same launcher vocabulary, loaded under another name
        TIMEOUT = "late"
        EXITED = "done"

    assert vs._is_timeout_outcome(AppContainerLifecycleResult(AppContainerLifecycleState.TIMEOUT))
    assert vs._is_timeout_outcome(SimpleNamespace(state=Elsewhere.TIMEOUT))
    assert not vs._is_timeout_outcome(
        AppContainerLifecycleResult(AppContainerLifecycleState.RUNNING)
    )
    assert not vs._is_timeout_outcome(SimpleNamespace(state=Elsewhere.EXITED))
    assert not vs._is_timeout_outcome(SimpleNamespace(state="timeout"))  # no restated literal
    assert not vs._is_timeout_outcome(0) and not vs._is_timeout_outcome(None)


# --------------------------------------------------------------------------- #
# The block: bounded, grouped, root first, and every gap named.
# --------------------------------------------------------------------------- #


def test_the_block_is_bounded_and_groups_identical_command_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vs, "platform_io", SimpleNamespace(is_windows=lambda: True, is_linux=lambda: False)
    )
    tree = [(1000 + index, index) for index in range(500)]
    monkeypatch.setattr(vs, "_tree_identities", lambda pid: tree)

    def label(pid: int, stamp: int) -> str:
        return "cmd=python -c worker" if stamp % 2 else f"cmd={'x' * 500}-{pid}"

    monkeypatch.setattr(vs, "_process_label", label)
    block = vs._render_process_tree(1000, vs.HUNG_REASON_PREFIX, True)
    lines = block.splitlines()
    assert lines[0] == f"{HUNG_HEAD}:root=1000:processes=500"
    assert len(block) <= vs._PROCESS_TREE_MAX_CHARS
    assert all(len(line) <= vs._PROCESS_TREE_MAX_LINE_CHARS + 2 for line in lines[1:])
    assert lines[1].startswith("  pid=1000 cmd=xxx") and lines[1].endswith("...")
    # The odd stamps share one command line: one line, its pid list capped with +N.
    worker = lines[2]
    cap = vs._PROCESS_TREE_MAX_GROUP_PIDS
    expected = ",".join(str(1001 + 2 * index) for index in range(cap))
    assert worker == f"  pid={expected},+{16 - cap} cmd=python -c worker", worker
    shown = sum(
        len([pid for pid in line.split()[0][len("pid="):].split(",") if pid.isdigit()])
        + sum(int(pid[1:]) for pid in line.split()[0].split(",") if pid.startswith("+"))
        for line in lines[1:-1]
    )
    assert lines[-1] == f"{vs.PROCESS_TREE_MARKER}:omitted={500 - shown}"


def test_an_unlistable_tree_is_named_never_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    head = f"{HUNG_HEAD}:root="
    assert vs._render_process_tree(None, vs.HUNG_REASON_PREFIX, True) == (
        f"{head}none{UNAVAILABLE}no_pid"
    )
    monkeypatch.setattr(
        vs, "platform_io", SimpleNamespace(is_windows=lambda: False, is_linux=lambda: True)
    )
    assert vs._render_process_tree(4242, vs.HUNG_REASON_PREFIX, False) == (
        f"{head}4242{UNAVAILABLE}root_exited"
    )
    monkeypatch.setattr(vs, "_tree_identities", lambda pid: [])
    assert vs._render_process_tree(4242, vs.HUNG_REASON_PREFIX, True) == (
        f"{head}4242{UNAVAILABLE}root_gone"
    )
    monkeypatch.setattr(
        vs, "platform_io",
        SimpleNamespace(is_windows=lambda: False, is_linux=lambda: False, is_macos=lambda: True),
    )
    assert vs._render_process_tree(4242, vs.HUNG_REASON_PREFIX, True) == (
        f"{head}4242{UNAVAILABLE}platform_unsupported:macos"
    )


def test_a_live_tree_is_listed_root_first_with_its_command_lines() -> None:
    token = _token()
    code = (
        f"# {token}-root\n"
        "import subprocess, sys, time\n"
        "leaf = subprocess.Popen([sys.executable, '-I', '-S', '-c',\n"
        f"                         '# {token}-leaf\\nimport time; time.sleep(60)'])\n"
        "print(leaf.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    with _spawn(code) as root:
        try:
            assert root.stdout is not None
            leaf = int(root.stdout.readline())
            listed = [pid for pid, _stamp in vs._tree_identities(root.pid)]
            block = vs.capture_process_tree(root.pid, vs.HUNG_REASON_PREFIX)
        finally:
            vs.kill_process_tree(root, wait_seconds=10)
    if _assert_root_listed(block, f"{token}-root") is None:
        return
    lines = block.splitlines()
    assert lines[0].startswith(f"{HUNG_HEAD}:root={root.pid}:processes="), block
    assert lines[1].startswith(f"  pid={root.pid} cmd="), block  # root first
    # Every process the tree listing saw is named: where descendants are
    # listable that includes the leaf, with its own command line.
    assert set(listed) <= set(_listed(block)), (listed, block)
    if leaf in listed:
        label = _listed(block).get(leaf, "")
        assert label.startswith("cmd=") and f"{token}-leaf" in label, block


# --------------------------------------------------------------------------- #
# pytest's own stack dump for a hung test or session teardown.
# --------------------------------------------------------------------------- #


def test_pytest_dumps_a_hung_tests_stacks_before_the_row_is_killed(
    pytestconfig: pytest.Config,
) -> None:
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        options = tomllib.load(handle)["tool"]["pytest"]["ini_options"]
    timeout = float(options["faulthandler_timeout"])
    assert 0 < timeout < GATE_ROW_LIMIT_SECONDS
    # Below the default stall window too: a silent hang dumps before it is killed.
    assert timeout < vs.STALL_SECONDS
    assert "faulthandler_exit_on_timeout" not in options  # dump only, never exit
    # pytest itself reads the key: a misspelt one would be ignored (0), not applied.
    # A run may lengthen it (scripts/release_cut.py passes ``-o faulthandler_timeout``).
    assert float(pytestconfig.getini("faulthandler_timeout")) >= timeout


# --------------------------------------------------------------------------- #
# The session's hub-mail teardown walk never follows a directory link.
# --------------------------------------------------------------------------- #


# The directory link each platform makes without extra privilege: a Windows
# junction (DirEntry.is_symlink() is False for it, which is why rglob followed
# it) and a POSIX symlink.  Neither needs a capability the sandbox denies.
LINK_KIND = "junction" if sys.platform == "win32" else "symlink"


def _link_directory(link: Path, target: Path, kind: str) -> None:
    """Make ``link`` a ``kind`` link to the directory ``target``, or skip where denied."""

    if kind == "junction":
        import _winapi

        try:
            _winapi.CreateJunction(str(target), str(link))
        except OSError as exc:
            pytest.skip(f"sandbox_capability_denied:junction ({exc})")
        return
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"{conftest.SYMLINK_CAPABILITY_DENIED_REASON} ({exc})")


def _unlink_directory(link: Path) -> None:
    """Remove the link ``link`` itself, never its target."""

    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            os.rmdir(link)  # a junction or a directory symlink
        else:
            os.unlink(link)


def test_listener_teardown_never_follows_a_directory_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kind = LINK_KIND
    base = tmp_path / "basetemp"
    real = base / "real"
    home = real / "home"
    outside = tmp_path / "outside"
    for owner in (home, outside / "home"):
        pidfile = hub_mail_net.pidfile_path(owner)
        pidfile.parent.mkdir(parents=True)
        pidfile.write_text("{}", encoding="utf-8")
    links = [
        (real / "loop", real),  # a loop: rglob descended it without end
        (base / "alias", real),  # a second road to the same home
        (base / "escape", outside),  # a road out of basetemp
    ]
    stopped: list[Path] = []
    scanned: list[str] = []
    walker: list[int] = []
    made: list[Path] = []
    real_scandir = os.scandir

    def recording_scandir(path: Any = ".") -> Any:
        if threading.get_ident() in walker:
            scanned.append(os.fspath(path))
        return real_scandir(path)

    def walk() -> None:
        walker.append(threading.get_ident())
        conftest.stop_leftover_hub_mail_listeners(base)

    try:
        for link, target in links:
            _link_directory(link, target, kind)
            made.append(link)
        if kind == "symlink":  # a pidfile that is itself a link out of basetemp
            decoy = hub_mail_net.pidfile_path(real / "decoy")
            decoy.parent.mkdir(parents=True)
            os.symlink(hub_mail_net.pidfile_path(outside / "home"), decoy)
        monkeypatch.setattr(
            hub_mail_net, "stop_listener",
            lambda home, wait_seconds=0.0: stopped.append(Path(home)),
        )
        monkeypatch.setattr(hub_mail_net, "_SPAWNED", [])
        monkeypatch.setattr(os, "scandir", recording_scandir)
        thread = threading.Thread(target=walk, name="nf03043-listener-walk", daemon=True)
        thread.start()
        thread.join(60)
        assert not thread.is_alive(), "the listener teardown walk did not terminate"
    finally:
        for link in reversed(made):
            _unlink_directory(link)
        # The session's own teardown walks this basetemp too: leave it no pidfile.
        for owner in (real / "decoy", home, outside / "home"):
            with contextlib.suppress(OSError):
                hub_mail_net.pidfile_path(owner).unlink()
    assert stopped == [home], stopped  # once, by its real road; never through a link
    assert scanned, "the walk listed nothing"
    for path in scanned:
        parts = Path(path).relative_to(base).parts  # ValueError: a listing outside basetemp
        assert not {"loop", "alias", "escape"} & set(parts), path


def test_command_line_credentials_never_reach_the_persisted_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets = ("sk-abcdefghij1234567890", "hunter2x9")
    command = f"cmd=tool --token {secrets[0]} PASSWORD={secrets[1]} run"
    monkeypatch.setattr(
        vs, "platform_io", SimpleNamespace(is_windows=lambda: True, is_linux=lambda: False)
    )
    monkeypatch.setattr(vs, "_tree_identities", lambda pid: [(pid, 1)])
    monkeypatch.setattr(vs, "_process_label", lambda pid, stamp: command)
    block = vs._render_process_tree(4242, vs.HUNG_REASON_PREFIX, True)
    assert "cmd=tool --token" in block, block
    assert not [secret for secret in secrets if secret in block], block
    # A redactor that cannot load withholds the command line.
    monkeypatch.setattr(vs, "importlib", SimpleNamespace(import_module=None))
    block = vs._render_process_tree(4242, vs.HUNG_REASON_PREFIX, True)
    assert f"cmd={vs.PROCESS_TREE_UNAVAILABLE}:unredactable" in block, block
    assert not [secret for secret in secrets if secret in block], block
