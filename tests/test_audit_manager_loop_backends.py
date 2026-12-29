"""Audit of src/aiworkhub/manager_loop_backends.py: one Manager Chat turn on a provider CLI.

Every defect below is an ``xfail(strict=True, raises=AssertionError)`` test that asserts the
CORRECT behaviour through the production entry point (``CliManagerBackend.send``, which
``manager_loop.py`` calls for every turn). Each one has a passing control test with the same
setup and a neighbouring input that already works. The sound tests at the end pin the
riskiest read-path branches no existing test covers.

No real provider is started: the "provider" is a small Python child (``_CHILD``) that plays
a scripted stdout/stderr and exit code, spawned through the production ``_spawn_cli``. The
fake is local on purpose: it needs a grandchild, raw byte chunks and a stderr flood, which
the shared fake in tests/test_manager_loop_backends.py does not offer.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import manager_loop_backends as mlb

# Resolved before any test patches it: the cleanup must release a real Windows job.
_REAL_TERMINATE_JOB = mlb.platform_io.terminate_windows_job
_SENTINEL_JOB = 424242

# A provider child: optional grandchild, scripted stdout lines/byte chunks, stderr, exit code.
_CHILD = """
import json
import subprocess
import sys
import time

with open(sys.argv[1], encoding="utf-8") as handle:
    cfg = json.load(handle)
if cfg.get("grandchild"):
    hold = sys.stdout if cfg.get("hold_stdout") else subprocess.DEVNULL
    subprocess.Popen(
        [sys.executable, cfg["grandchild"], cfg["stop"], cfg["done"]],
        stdin=subprocess.DEVNULL, stdout=hold, stderr=subprocess.DEVNULL,
    )
if cfg.get("stderr_flood"):
    sys.stderr.write("e" * cfg["stderr_flood"] + "\\n")
    sys.stderr.flush()
for line in cfg.get("lines", []):
    print(line, flush=True)
for chunk, delay in cfg.get("chunks", []):
    sys.stdout.buffer.write(bytes.fromhex(chunk))
    sys.stdout.buffer.flush()
    time.sleep(delay)
if cfg.get("stderr"):
    sys.stderr.write(cfg["stderr"])
    sys.stderr.flush()
time.sleep(cfg.get("linger", 0))
sys.exit(cfg.get("exit", 0))
"""

# The grandchild holds the pipe the child gave it until its stop file appears (30 s ceiling).
_GRANDCHILD = """
import os
import sys
import time

stop, done = sys.argv[1], sys.argv[2]
end = time.monotonic() + 30
while not os.path.exists(stop) and time.monotonic() < end:
    time.sleep(0.05)
with open(done, "w", encoding="utf-8") as handle:
    handle.write("done")
"""

_COMPLETED = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}})


def _message(text: str) -> str:
    item = {"id": "i1", "type": "agent_message", "text": text}
    return json.dumps({"type": "item.completed", "item": item})


class _Plan:
    """The launchable subset of RuntimeAdapterPlan that CliManagerBackend reads."""

    launchable = True
    validation_reason = ""

    def __init__(self, cwd: str, stdin_text: str) -> None:
        self.argv = ["codex", "exec", "--json", "-"]
        self.cwd = cwd
        self.stdin_text = stdin_text


class _Provider:
    """One scripted provider child per turn, spawned through the production ``_spawn_cli``."""

    def __init__(self, tmp_path: Path, **config: Any) -> None:
        self.root = tmp_path
        script = tmp_path / "provider_child.py"
        script.write_text(_CHILD, encoding="utf-8")
        grandchild = tmp_path / "provider_grandchild.py"
        grandchild.write_text(_GRANDCHILD, encoding="utf-8")
        self.stop = tmp_path / "grandchild.stop"
        self.script = script
        if config.get("grandchild"):
            config["grandchild"] = str(grandchild)
        config.update(stop=str(self.stop), done=str(tmp_path / "grandchild.done"))
        self.config_path = tmp_path / "provider_child.json"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.children: list[Any] = []
        self.job: int | None = None  # a sentinel job handle the child carries, when set
        self.real_jobs: list[Any] = []

    def _plan(self, backend_id: str, prompt: str, repo: Any, *, model: str = "") -> _Plan:
        return _Plan(str(repo), prompt)

    def spawn(self, _argv: Any, cwd: str | None, stdin_text: str | None = None) -> Any:
        child = mlb._spawn_cli(
            [sys.executable, str(self.script), str(self.config_path)], cwd, stdin_text
        )
        self.children.append(child)
        if self.job is not None:
            self.real_jobs.append(getattr(child, mlb._TURN_JOB_ATTR, None))
            setattr(child, mlb._TURN_JOB_ATTR, self.job)
        return child

    def backend(self, **options: Any) -> Any:
        cli = mlb.CliManagerBackend(
            "codex_cli", "audit-model", self.root,
            plan_builder=self._plan, spawn=self.spawn, **options,
        )
        cli.start("brief")
        return cli

    def release(self) -> None:
        """End whatever the scenario left: the grandchild, the children, pipes, real jobs."""
        self.stop.write_text("stop", encoding="utf-8")
        time.sleep(0.3)  # the grandchild polls its stop file every 50 ms
        for child in self.children:
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            live = getattr(child, mlb._TURN_JOB_ATTR, None)
            if live and live != self.job:
                _REAL_TERMINATE_JOB(live)
            for stream in (child.stdin, child.stdout, child.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
        for real in self.real_jobs:
            if real:
                _REAL_TERMINATE_JOB(real)


def _run(provider: _Provider, **options: Any) -> list[dict[str, Any]]:
    cli = provider.backend(**options)
    try:
        return list(cli.send("go"))
    finally:
        cli.close()
        provider.release()


def _kinds(events: list[dict[str, Any]]) -> list[str]:
    return [event["type"] for event in events]


def _error_details(events: list[dict[str, Any]]) -> list[str]:
    return [str(event["payload"]["error"]) for event in events if event["type"] == "error"]


# --- AUDIT 1 (medium): a provider that exited, with a grandchild holding its stdout ---------


def test_control_a_provider_that_exits_without_a_terminal_event_is_reported_by_its_exit(
    tmp_path: Path,
):
    provider = _Provider(
        tmp_path, grandchild=True, hold_stdout=False, stderr="PROVIDER-CRASHED-REASON", exit=3
    )

    details = _error_details(_run(provider, timeout_seconds=30.0))

    assert len(details) == 1
    assert "PROVIDER-CRASHED-REASON" in details[0]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/manager_loop_backends.py:1366 the turn loop waits only for "
        "stdout EOF and never looks at process.poll(): a provider that crashes (non-zero exit, "
        "no terminal event) while a grandchild still holds its stdout stalls the Manager Chat "
        "turn for the whole silence window (default 3600 s) and is then reported as "
        "manager_turn_timeout, losing the exit code and the stderr cause; caller "
        "manager_loop.py:2312 backend.send(message) -> CliManagerBackend._run_turn"
    ),
)
def test_a_provider_that_exited_while_a_grandchild_holds_stdout_is_reported_by_its_exit(
    tmp_path: Path,
):
    provider = _Provider(
        tmp_path, grandchild=True, hold_stdout=True, stderr="PROVIDER-CRASHED-REASON", exit=3
    )

    details = _error_details(_run(provider, timeout_seconds=3.0))

    assert len(details) == 1
    assert "PROVIDER-CRASHED-REASON" in details[0], details[0]


# --- AUDIT 2 (medium): the stderr cause of a failed turn is cut from the wrong end ----------


def _stderr_failure_detail(tmp_path: Path, pad: int) -> str:
    provider = _Provider(tmp_path, stderr="x" * pad + "\nENDMARK_QWERTY\n", exit=1)
    details = _error_details(_run(provider, timeout_seconds=30.0))
    assert len(details) == 1
    return details[0]


def test_control_a_short_stderr_keeps_its_last_line_in_the_error_text(tmp_path: Path):
    assert "ENDMARK_QWERTY" in _stderr_failure_detail(tmp_path, 300)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/manager_loop_backends.py:1489 the error text of a non-zero "
        "exit takes the LAST characters of outcome['provider_message'], which "
        "classify_provider_outcome (runtime_adapters.py:3846) already cut to the FIRST 1000 "
        "characters of stderr: a provider that dies with a long stderr (traceback, stack dump) "
        "loses its final cause line, so the Manager Chat user sees the middle of the dump; "
        "caller manager_loop.py:2312 backend.send(message) -> CliManagerBackend._run_turn"
    ),
)
def test_a_long_stderr_keeps_its_last_line_in_the_error_text(tmp_path: Path):
    detail = _stderr_failure_detail(tmp_path, 1500)

    assert "ENDMARK_QWERTY" in detail, detail


# --- AUDIT 3 (low): the Windows job handle of a cleanly ended turn is never closed -----------


def _job_turn_provider(tmp_path: Path, **config: Any) -> tuple[_Provider, list[int]]:
    provider = _Provider(tmp_path, **config)
    provider.job = _SENTINEL_JOB
    return provider, []


def _patch_job_end(monkeypatch: pytest.MonkeyPatch, ended: list[int]) -> None:
    def terminate(job: int, *, exit_code: int = 1) -> bool:
        ended.append(job)
        return True

    monkeypatch.setattr(mlb.platform_io, "terminate_windows_job", terminate)


def test_control_a_dropped_stream_releases_the_turns_job_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    provider, ended = _job_turn_provider(tmp_path, lines=[_message("first")], linger=20.0)
    _patch_job_end(monkeypatch, ended)
    cli = provider.backend(timeout_seconds=30.0)
    try:
        stream = cli.send("go")
        assert next(stream)["type"] == "assistant_text"
        stream.close()
    finally:
        cli.close()
        provider.release()

    assert ended == [_SENTINEL_JOB]
    assert provider.children[0].poll() is not None


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/manager_loop_backends.py:1443 a turn that ends on a clean EOF "
        "with an exit code skips _end_process, and the only code that closes the Job handle "
        "bound at :817 (platform_io.terminate_windows_job via _end_process :906-914) never "
        "runs: every successful Windows Manager Chat turn leaks one kernel Job handle in the "
        "long-lived dashboard process; caller manager_loop.py:2312 backend.send(message) -> "
        "CliManagerBackend._run_turn"
    ),
)
def test_a_cleanly_ended_turn_releases_its_job_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    provider, ended = _job_turn_provider(tmp_path, lines=[_message("ok"), _COMPLETED])
    _patch_job_end(monkeypatch, ended)

    events = _run(provider, timeout_seconds=30.0)

    assert _kinds(events) == ["assistant_text", "turn_end"]
    carried = getattr(provider.children[0], mlb._TURN_JOB_ATTR, _SENTINEL_JOB)
    assert ended == [_SENTINEL_JOB] or carried != _SENTINEL_JOB, "the job handle is still open"


# --- sound read-path branches no existing test covers ---------------------------------------


def test_sound_a_split_multibyte_character_and_a_last_line_without_newline_survive(
    tmp_path: Path,
):
    text = "h\u00e9llo w\u00f6rld \u2713 done"
    first = (json.dumps(
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": text}},
        ensure_ascii=False,
    ) + "\n").encode("utf-8")
    cut = first.index("\u2713".encode("utf-8")) + 1  # one byte into a three-byte character
    last = _COMPLETED.encode("utf-8")  # no trailing newline
    chunks = [[first[:cut].hex(), 0.3], [first[cut:].hex(), 0.0], [last.hex(), 0.0]]

    events = _run(_Provider(tmp_path, chunks=chunks), timeout_seconds=30.0)

    assert _kinds(events) == ["assistant_text", "turn_end"]
    assert events[0]["payload"]["text"] == text


def test_sound_a_very_long_line_is_delivered_whole(tmp_path: Path):
    text = "a" * 300_000

    events = _run(
        _Provider(tmp_path, lines=[_message(text), _COMPLETED]), timeout_seconds=30.0
    )

    assert _kinds(events) == ["assistant_text", "turn_end"]
    assert len(events[0]["payload"]["text"]) == len(text)


def test_sound_a_stderr_flood_nobody_waits_for_does_not_stall_the_turn(tmp_path: Path):
    provider = _Provider(tmp_path, stderr_flood=400_000, lines=[_message("ok"), _COMPLETED])

    events = _run(provider, timeout_seconds=30.0)

    assert _kinds(events) == ["assistant_text", "turn_end"]
