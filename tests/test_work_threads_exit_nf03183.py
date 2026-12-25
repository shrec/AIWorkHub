"""NF-2026-03183: running work finishes before interpreter exit closes the pools.

``threading._shutdown`` runs the ``concurrent.futures`` exit hooks (they close
every pool) BEFORE it joins non-daemon threads, so a surviving work thread fails
its next ``ThreadPoolExecutor`` submit/map with ``RuntimeError``. These tests run
real interpreters: the defect is a property of process exit.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import aiworkhub.work_threads as _work_threads

_SUBPROCESS_TIMEOUT_SECONDS = 120

_SCRIPT = textwrap.dedent(
    """
    import sys
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    mode = sys.argv[2]
    out = Path(sys.argv[3])


    def use_pool(tag):
        with ThreadPoolExecutor(max_workers=2) as pool:
            single = pool.submit(lambda: 1).result()
            many = list(pool.map(lambda v: v * 2, [1, 2, 3]))
        out.write_text(f"{tag}:{single}:{many}", encoding="utf-8")


    def work():
        time.sleep(0.5)
        use_pool("done")


    def first_of_two():
        from aiworkhub.work_threads import start_work_thread

        time.sleep(0.3)
        start_work_thread(threading.Thread(target=work, daemon=False))


    if mode == "helper":
        from aiworkhub.work_threads import start_work_thread

        start_work_thread(threading.Thread(target=work, daemon=False))
    elif mode == "plain":
        threading.Thread(target=work, daemon=False).start()
    elif mode == "chained":
        from aiworkhub.work_threads import start_work_thread

        start_work_thread(threading.Thread(target=first_of_two, daemon=False))
    elif mode == "idle":
        from aiworkhub.work_threads import start_work_thread

        idle_pool = ThreadPoolExecutor(max_workers=2)
        idle_pool.submit(lambda: 1).result()  # leaves an idle worker thread
        finished = threading.Thread(target=lambda: None, daemon=False)
        finished.start()
        finished.join()
        start_work_thread(
            threading.Thread(target=lambda: out.write_text("quick", encoding="utf-8"))
        )
    elif mode == "auto_accept":
        from aiworkhub import auto_accept_lane as lane

        def attempt(manager, **kwargs):
            time.sleep(0.5)
            use_pool("attempt")
            return {"outcome": "normal"}

        lane.run_attempt = attempt
        runner = lane.AutoAcceptRunner()
        runner._reserved.add(1)
        if runner.submit(1, object(), repo=".", task_id="t", request_id="r") is not True:
            raise SystemExit(3)
    else:
        raise SystemExit(4)
    # The main thread returns here; the interpreter exits while the work runs.
    """
)


def _run(tmp_path: Path, mode: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    script = tmp_path / "exit_case.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    out = tmp_path / f"{mode}.out"
    import_root = Path(_work_threads.__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, str(script), str(import_root), mode, str(out)],
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        cwd=str(tmp_path),
        check=False,
    )
    return completed, out


def _detail(completed: subprocess.CompletedProcess[str]) -> str:
    return f"stdout={completed.stdout[-1000:]!r} stderr={completed.stderr[-2000:]!r}"


def test_work_thread_uses_new_pool_after_main_thread_ends(tmp_path: Path) -> None:
    completed, out = _run(tmp_path, "helper")

    assert completed.returncode == 0, _detail(completed)
    assert out.is_file(), _detail(completed)
    assert out.read_text(encoding="utf-8") == "done:1:[2, 4, 6]"
    assert "RuntimeError" not in completed.stderr, _detail(completed)


def test_plain_non_daemon_thread_fails_so_the_test_measures_the_defect(tmp_path: Path) -> None:
    completed, out = _run(tmp_path, "plain")

    assert not out.exists(), "the plain thread unexpectedly finished its pool work"
    assert "RuntimeError" in completed.stderr, _detail(completed)
    assert "cannot schedule new futures after interpreter shutdown" in completed.stderr


def test_thread_registered_while_exit_hook_runs_is_joined(tmp_path: Path) -> None:
    completed, out = _run(tmp_path, "chained")

    assert completed.returncode == 0, _detail(completed)
    assert out.is_file(), _detail(completed)
    assert out.read_text(encoding="utf-8") == "done:1:[2, 4, 6]"
    assert "RuntimeError" not in completed.stderr, _detail(completed)


def test_idle_pool_worker_and_unregistered_thread_do_not_delay_exit(tmp_path: Path) -> None:
    # A hang would surface as subprocess.TimeoutExpired from _run.
    completed, out = _run(tmp_path, "idle")

    assert completed.returncode == 0, _detail(completed)
    assert out.read_text(encoding="utf-8") == "quick"


def test_running_auto_accept_attempt_may_open_another_pool(tmp_path: Path) -> None:
    completed, out = _run(tmp_path, "auto_accept")

    assert completed.returncode == 0, _detail(completed)
    assert out.is_file(), _detail(completed)
    assert out.read_text(encoding="utf-8") == "attempt:1:[2, 4, 6]"
    assert "RuntimeError" not in completed.stderr, _detail(completed)
