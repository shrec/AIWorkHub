"""NF-2026-02808: an xdist worker hung in platform.platform()'s WMI query."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from aiworkhub import validation_replay_policy as policy
from aiworkhub import worker_workspace

SITECUSTOMIZE = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "aiworkhub"
    / "appcontainer_site"
    / "sitecustomize.py"
)

HANG_TAIL = textwrap.dedent(
    """\
    Timeout (0:30:00)!
    Thread 0x00001a2c (most recent call first):
      File "C:\\Python312\\Lib\\platform.py", line 300 in _wmi_query
      File "C:\\Python312\\Lib\\platform.py", line 780 in processor
      File "C:\\Python312\\Lib\\platform.py", line 1290 in platform
      File "site-packages\\xdist\\remote.py", line 386 in getinfodict
      File "site-packages\\xdist\\remote.py", line 138 in pytest_sessionstart
      File "site-packages\\xdist\\remote.py", line 340 in <module>
      File "site-packages\\execnet\\gateway_base.py", line 1120 in serve
    """
)
PYTEST_ARGV = ["python", "-m", "pytest", "-q", "-n", "2", "tests/test_x.py"]


def _record(tail: str, **extra: object) -> dict[str, object]:
    return {"argv": PYTEST_ARGV, "returncode": 1, "stderr_tail": tail, **extra}


def test_sitecustomize_makes_wmi_query_fail_fast() -> None:
    source = SITECUSTOMIZE.read_text(encoding="utf-8")
    assert "platform._wmi_query = _wmi_query_unavailable" in source
    assert "raise OSError" in source


@pytest.mark.skipif(sys.platform != "win32", reason="the lane bootstrap is Windows-only")
def test_sitecustomize_platform_processor_returns_without_wmi() -> None:
    script = textwrap.dedent(
        f"""
        import importlib.util, platform
        spec = importlib.util.spec_from_file_location("sitecustomize", {str(SITECUSTOMIZE)!r})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            platform._wmi_query("CPU", "Name")
        except OSError:
            print("failfast")
        platform.processor()
        """
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "failfast" in done.stdout


def test_xdist_startup_faulthandler_dump_is_environment() -> None:
    assert policy.xdist_startup_hang(HANG_TAIL) is True
    assert worker_workspace._validation_failure_class(_record(HANG_TAIL)) == (
        policy.ENVIRONMENT_FAILURE_CLASS
    )


@pytest.mark.parametrize(
    "tail",
    [
        "",
        "AssertionError: boom\n",
        # a faulthandler dump with no xdist worker frames
        "Timeout (0:01:00)!\nThread 0x1 (most recent call first):\n  File \"a.py\", line 1\n",
        # xdist startup dump, but a test node already failed
        HANG_TAIL + "FAILED tests/test_x.py::test_a - assert 0\n",
        HANG_TAIL + "1 failed, 2 passed in 3.00s\n",
        HANG_TAIL + "collected 4 items\n",
        # a test hanging mid-run: xdist frames, but past session start
        "Timeout (0:30:00)!\nThread 0x1 (most recent call first):\n"
        "  File \"test_x.py\", line 3 in test_a\n"
        "  File \"site-packages\\xdist\\remote.py\", line 200 in run_one_test\n",
    ],
)
def test_other_failures_stay_test_failures(tail: str) -> None:
    assert policy.xdist_startup_hang(tail) is False
    expected = "test_failure"
    assert worker_workspace._validation_failure_class(_record(tail)) == expected


def test_unreadable_diagnostic_is_not_environment() -> None:
    assert policy.xdist_startup_hang(None) is False
    assert policy.xdist_startup_hang(b"most recent call first xdist") is False


def test_environment_failure_of_a_replay_may_replay_again() -> None:
    assert policy.base_drift_replay_refusal({"failure_category": "validation_environment"}) is None
    assert policy.base_drift_replay_refusal({}) == policy.ONE_SHOT_REFUSAL


def test_same_signature_is_still_capped() -> None:
    terminal = {"evidence": {"validation": [{"returncode": 1, "failure_class": "validation_environment"}]}}
    predecessor = {"request_id": "r1"}
    key = policy.replay_key("t", predecessor, terminal, "validation_environment")
    assert policy.same_failure(key, policy.replay_key("t", predecessor, terminal, "validation_environment"))
