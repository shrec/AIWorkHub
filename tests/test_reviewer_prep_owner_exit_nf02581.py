"""NF-2026-02581: reviewer preparation survives its owner process exiting.

A runtime hot-swap closes the old MCP child's stdin; the child's ``main``
returns right after it has acknowledged a deferred reviewer launch. The
preparation owner thread must therefore be a non-daemon thread, so interpreter
shutdown joins it and preparation reaches provider spawn instead of being
killed and terminalized as ``reservation_owner_dead``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiworkhub import process_launcher as _pl
from aiworkhub import process_launcher_quality_reviewer as _qr

_REQUEST_ID = "req-nf02581-0000000001"
_PREP_SECONDS = 2.0
_SUBPROCESS_TIMEOUT_SECONDS = 180


def _lens() -> str:
    return sorted(_pl.quality_evidence.JUDGMENT_LENSES)[0]


class _Owner:
    """The exact manager surface ``launch_quality_reviewer`` touches."""

    def __init__(self, prep: Any = None) -> None:
        self._prep = prep

    def _show_task(self, task_id: str) -> str:
        return "{}"

    def _live_reviewer_receipt(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def _exact_quality_review_target_refusal(self, *_args: Any) -> None:
        return None

    def _reserve_quality_reviewer_attempt(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "request_id": _REQUEST_ID, "already_reserved": False}

    def _ensure_quality_reviewer_card_bound(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def _launch_reserved_quality_reviewer(self, **kwargs: Any) -> None:
        if self._prep is not None:
            self._prep(**kwargs)


def _launch_kwargs() -> dict[str, Any]:
    return {
        "target_request_id": "target-req-nf02581",
        "target_task_id": "target-task-nf02581",
        "reviewer_task_id": "reviewer-task-nf02581",
        "runner": "claude",
        "adapter_id": "claude_cli",
        "lens": _lens(),
    }


def test_reviewer_prep_thread_is_not_daemon(monkeypatch: Any) -> None:
    created: list[dict[str, Any]] = []

    class _RecordingThread:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)

        def start(self) -> None:
            return None

        # The thread is started through work_threads.start_work_thread
        # (NF-2026-03183), whose exit hook asks a registered thread these two.
        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            return None

    monkeypatch.setattr(_pl, "threading", SimpleNamespace(Thread=_RecordingThread))
    monkeypatch.setattr(
        _pl, "_parse_card", lambda _text, task_id: {"task_id": task_id, "status": "review"}
    )
    monkeypatch.setattr(
        _pl,
        "quality_review",
        SimpleNamespace(assess_reviewer_launch_target=lambda **_kw: {"can_launch": True}),
    )
    monkeypatch.setattr(
        _pl,
        "_launch_isolated_mod",
        SimpleNamespace(stale_reviewer_target_refusal=lambda *_a, **_kw: None),
    )
    owner = _Owner()

    reply = _qr.launch_quality_reviewer(owner, **_launch_kwargs())

    assert reply["ok"] is True and reply["deferred"] is True, reply
    assert len(created) == 1, created
    thread_kwargs = created[0]
    assert thread_kwargs["daemon"] is False
    # NF-2026-02712: the owner thread runs the unchanged reserved-reviewer owner
    # through the lane-fallback wrapper, which hands it exactly its own kwargs.
    assert thread_kwargs["target"] is _qr.run_reviewer_owner_with_lane_fallback
    assert thread_kwargs["kwargs"]["lane_manager"] is owner
    assert thread_kwargs["kwargs"]["request_id"] == _REQUEST_ID
    assert thread_kwargs["name"] == f"aiworkhub-reviewer-{_REQUEST_ID[:8]}"


_OWNER_EXIT_SCRIPT = textwrap.dedent(
    """
    import json
    import sys
    import time
    from pathlib import Path
    from types import SimpleNamespace

    sys.path.insert(0, sys.argv[1])
    sys.path.insert(0, sys.argv[2])
    marker = Path(sys.argv[3])
    returned = Path(sys.argv[4])
    prep_seconds = float(sys.argv[5])

    import test_reviewer_prep_owner_exit_nf02581 as case
    from aiworkhub import process_launcher as _pl
    from aiworkhub import process_launcher_quality_reviewer as _qr

    _pl._parse_card = lambda _text, task_id: {"task_id": task_id, "status": "review"}
    _pl.quality_review = SimpleNamespace(
        assess_reviewer_launch_target=lambda **_kw: {"can_launch": True}
    )
    _pl._launch_isolated_mod = SimpleNamespace(
        stale_reviewer_target_refusal=lambda *_a, **_kw: None
    )


    def slow_prep(**kwargs):
        time.sleep(prep_seconds)
        marker.write_text(
            json.dumps({"request_id": kwargs["request_id"], "t": time.time()}),
            encoding="utf-8",
        )


    reply = _qr.launch_quality_reviewer(case._Owner(slow_prep), **case._launch_kwargs())
    if reply.get("ok") is not True or reply.get("deferred") is not True:
        print("unexpected launch reply: " + json.dumps(reply, default=str), flush=True)
        raise SystemExit(2)
    returned.write_text(json.dumps({"t": time.time()}), encoding="utf-8")
    raise SystemExit(0)
    """
)


def test_reviewer_prep_completes_after_launching_process_exits(tmp_path: Path) -> None:
    script = tmp_path / "owner_exit.py"
    script.write_text(_OWNER_EXIT_SCRIPT, encoding="utf-8")
    marker = tmp_path / "prep_done.json"
    returned = tmp_path / "launch_returned.json"
    import_root = Path(_qr.__file__).resolve().parents[1]
    tests_dir = Path(__file__).resolve().parent

    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            str(import_root),
            str(tests_dir),
            str(marker),
            str(returned),
            str(_PREP_SECONDS),
        ],
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        cwd=str(tmp_path),
        check=False,
    )

    detail = f"stdout={completed.stdout!r} stderr={completed.stderr[-2000:]!r}"
    assert completed.returncode == 0, detail
    assert returned.is_file(), detail
    # The launching process returned the deferred reply and exited; the
    # preparation it owned still ran to completion instead of being killed.
    assert marker.is_file(), "reviewer preparation was killed with its owner: " + detail
    prep = json.loads(marker.read_text(encoding="utf-8"))
    launch = json.loads(returned.read_text(encoding="utf-8"))
    assert prep["request_id"] == _REQUEST_ID
    assert prep["t"] >= launch["t"]
