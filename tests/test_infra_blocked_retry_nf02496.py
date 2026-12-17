"""NF-2026-02496: infra_blocked signature on finalize_failed, retry_now when the fix is live."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from aiworkhub import core, infra_blocked, needfix_store, task_store
from aiworkhub.accept_neighbour_tests import (
    FINALIZATION_FAILURE_PREFIX,
    FINALIZATION_UNRUNNABLE_PREFIX,
    NEIGHBOUR_FAILURE_PREFIX,
)

RUNNER = "claude_worker_nf02496"
FIX_SHA = "0123456789abcdef0123456789abcdef01234567"


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    return repo


def _request_id(task_id: str) -> str:
    return f"request-{task_id.lower()}"


def _seed_processing_task(repo: Path, task_id: str) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    conn = task_store._connect(db_path)
    try:
        now = datetime.now(timezone.utc).isoformat()
        card_json = json.dumps({
            "task_id": task_id,
            "claim_epoch": 1,
            "launch_request_id": _request_id(task_id),
        })
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, card_json,"
            " created_at, updated_at, claimed_by) "
            "VALUES (?, ?, 'needfix_conversion', 'processing', 'processing', ?, ?, ?, ?)",
            (task_id, RUNNER, card_json, now, now, RUNNER),
        )
        conn.commit()
    finally:
        conn.close()


def _fail(repo: Path, task_id: str, substatus: str, error: str, **extra: str) -> dict:
    _seed_processing_task(repo, task_id)
    ok, state = task_store.mark_terminal_failure(
        repo,
        task_id,
        runner=RUNNER,
        substatus=substatus,
        evidence={"request_id": _request_id(task_id), "error": error, **extra},
        request_id=_request_id(task_id),
    )
    assert (ok, state) == (True, "blocked")
    card = task_store.get_task(repo, task_id)
    assert card is not None
    return card


def _temp_permission_error(temp_dir: str) -> str:
    return (
        f"finalize: [WinError 5] Access is denied: '{temp_dir}\\aiworkhub-run-4812\\scratch.json'"
        f" (pid 4812)"
    )


# --- classification on the card -------------------------------------------


def test_winerror5_runtime_temp_gets_infra_blocked_with_path_free_signature(tmp_path):
    repo = _init_repo(tmp_path)
    home_temp = tmp_path / "home" / "AppData" / "Local" / "Temp" / "aiw-7f3a9c21d4"
    first = _fail(
        repo,
        "TASK_TEMP_A",
        "finalize_failed",
        _temp_permission_error(str(home_temp)),
    )
    second = _fail(
        repo,
        "TASK_TEMP_B",
        "finalize_failed",
        _temp_permission_error(r"D:\runtime\tmp\worker-0042\Temp"),
    )

    blocked_a, blocked_b = first["infra_blocked"], second["infra_blocked"]
    assert blocked_a["signature_class"] == infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION
    assert blocked_a["signature"] == blocked_b["signature"]
    assert "WinError 5" in blocked_a["signature"]
    for leaked in (tmp_path.name, "AppData", "4812", "7f3a9c21d4", "worker-0042"):
        assert leaked not in blocked_a["signature"]
    assert blocked_a["request_id"] == _request_id("TASK_TEMP_A")
    assert blocked_a["measured_at"]
    assert "runtime_generation" in blocked_a  # "" on a dev checkout
    assert first["terminal_substatus"] == "finalize_failed"


def test_posix_temp_paths_normalize_to_the_same_signature():
    one = infra_blocked.classify(
        "finalize_failed",
        "PermissionError: [Errno 13] Permission denied: '/tmp/aiworkhub-1234/run/state.json'",
    )
    two = infra_blocked.classify(
        "finalize_failed",
        "PermissionError: [Errno 13] Permission denied: '/var/tmp/aiworkhub-98/other/x.json'",
    )
    assert one is not None and two is not None
    assert one["signature"] == two["signature"]
    assert "Errno 13" in one["signature"]


def test_uuid_bearing_paths_normalize_whole_and_a_bare_uuid_stays_an_id():
    uuid = "123e4567-e89b-12d3-a456-426614174000"

    windows = rf"C:\Users\dev\AppData\Local\Temp\{uuid}\test_x0\scratch.json"
    posix = f"/tmp/aiworkhub/{uuid}/run/state.json"

    assert infra_blocked.normalize_signature(windows) == "<path>"
    assert infra_blocked.normalize_signature(posix) == "<path>"
    assert infra_blocked.normalize_signature(f"request {uuid} failed") == "request <id> failed"


def test_finalization_neighbour_tests_unrunnable_is_infra_blocked(tmp_path):
    repo = _init_repo(tmp_path)
    error = FINALIZATION_UNRUNNABLE_PREFIX + json.dumps(
        {"reason": "collection_error", "seconds": 12.5, "path": "/tmp/nb-551/conftest.py"}
    )
    card = _fail(repo, "TASK_NB_UNRUNNABLE", "finalize_failed", error)
    assert card["infra_blocked"]["signature_class"] == "neighbour_tests_unrunnable"
    assert card["infra_blocked"]["signature_class"] == (
        infra_blocked.SIGNATURE_NEIGHBOUR_TESTS_UNRUNNABLE
    )


def test_worker_mcp_connect_timeout_is_infra_blocked():
    classified = infra_blocked.classify(
        "finalize_failed", "worker MCP server connect timed out after 30s (pid 991)"
    )
    assert classified is not None
    assert classified["signature_class"] == infra_blocked.SIGNATURE_WORKER_MCP_CONNECT_TIMEOUT


def test_code_and_validation_verdicts_never_get_infra_blocked(tmp_path):
    repo = _init_repo(tmp_path)
    # A neighbour TEST verdict stays a verdict, whatever its text mentions.
    verdict = FINALIZATION_FAILURE_PREFIX + json.dumps(
        {"failed": ["tests/test_x.py::test_perm"], "detail": "PermissionError in /tmp/x"}
    )
    card = _fail(repo, "TASK_VERDICT", "finalize_failed", verdict)
    assert "infra_blocked" not in card
    # An unclassified finalize failure carries nothing.
    plain = _fail(repo, "TASK_PLAIN", "finalize_failed", "transient-finalizer")
    assert "infra_blocked" not in plain
    # Validation/code outcomes are never operational, even with an infra-looking text.
    for substatus in ("validation_failed", "scope_rejected", "review"):
        assert infra_blocked.classify(
            substatus, "[WinError 5] Access is denied: 'C:\\Temp\\x'"
        ) is None
    # A failure class the terminal classifier recorded as a defect never qualifies.
    assert infra_blocked.classify(
        "finalize_failed",
        "[WinError 5] Access is denied: 'C:\\Temp\\x'",
        failure_class="defect",
    ) is None


def test_provider_quota_is_out_of_scope():
    for error in (
        "provider returned 429 Too Many Requests while connecting MCP: timed out",
        "quota exhausted for runtime temp [WinError 5]",
    ):
        assert infra_blocked.classify("finalize_failed", error) is None
    # A 429 inside a temp path is a path, not a quota.
    assert infra_blocked.classify(
        "finalize_failed", "[WinError 5] Access is denied: 'C:\\Temp\\run-429\\x'"
    ) is not None


def test_only_the_operational_retry_rule_qualifies():
    # Same rule as task_retry_terminal: finalize_failed is an operational substatus.
    assert infra_blocked.FINALIZE_FAILED in core._RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES


def test_permission_outside_runtime_temp_is_not_classified():
    # "attempt"/"template" contain the letters t-m-p; they are not a temp path.
    for error in (
        "[Errno 13] Permission denied: '/repo/.git/index.lock' on attempt 2",
        "PermissionError: cannot render template for card",
    ):
        assert infra_blocked.classify("finalize_failed", error) is None


# --- retry_now ------------------------------------------------------------


def _needfix(repo: Path, *, refs: list[str]) -> str:
    needfix_store.initialize_repository(repo)
    row = needfix_store.add_needfix(
        repo,
        title="runtime temp WinError 5 blocks finalization",
        description="finalization cannot write its runtime temp scratch",
        evidence_refs=refs,
    )
    return str(row["id"])


def _resolve(repo: Path, needfix_id: str) -> None:
    conn = needfix_store._connect(repo)
    try:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE needfix SET status = 'resolved', resolved_at = ?, updated_at = ? WHERE id = ?",
            (now, now, needfix_id),
        )
    finally:
        conn.close()


def _retry_now(repo: Path, monkeypatch, contained: set[str]) -> dict:
    del monkeypatch  # the owner takes the repository explicitly
    return infra_blocked.retry_now_for(
        repo,
        contains_commit=lambda sha: (sha in contained, "fix_commit_not_in_serving_generation"),
        serving_generation="gen-test",
    )


def test_retry_now_lists_card_only_after_fix_resolves_in_serving_generation(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    task_id = "TASK_INFRA_RETRY"
    _fail(repo, task_id, "finalize_failed", _temp_permission_error(r"C:\Temp\aiw-1"))
    needfix_id = _needfix(repo, refs=[f"commit:{FIX_SHA}"])

    def listed(section: dict) -> list[str]:
        return [entry["task_id"] for entry in section["retry_now"]]

    # Blocked, no NeedFix names the class yet.
    section = _retry_now(repo, monkeypatch, {FIX_SHA})
    assert listed(section) == []
    assert section["awaiting_fix"][0]["reason"] == "no_resolved_needfix_names_signature"

    updated = needfix_store.update_needfix(
        repo, needfix_id, fixes_signature=infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION
    )
    assert updated["fixes_signature"] == "runtime_temp_permission"
    assert "fixes_signature" in updated["update_receipt"]["fields_changed"]
    # Named but not resolved: still not listed.
    assert listed(_retry_now(repo, monkeypatch, {FIX_SHA})) == []

    _resolve(repo, needfix_id)
    # Resolved, but the serving generation does not contain the fix commit.
    section = _retry_now(repo, monkeypatch, set())
    assert listed(section) == []
    assert section["awaiting_fix"][0]["reason"].startswith(
        "fix_commit_not_in_serving_generation"
    )

    # Resolved AND contained: listed with the exact retry call.
    section = _retry_now(repo, monkeypatch, {FIX_SHA})
    assert listed(section) == [task_id]
    entry = section["retry_now"][0]
    assert entry["needfix_id"] == needfix_id
    assert entry["fix_commits"] == [FIX_SHA]
    assert entry["serving_generation"] == "gen-test"
    assert entry["tool"] == "aiworkhub_agent_retry_finalization"
    assert entry["arguments"] == {"request_id": _request_id(task_id), "task_id": task_id}
    assert entry["call"] == (
        f'aiworkhub_agent_retry_finalization(request_id="{_request_id(task_id)}", '
        f'task_id="{task_id}")'
    )


def test_a_needfix_naming_no_fix_commit_never_unblocks(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    _fail(repo, "TASK_NO_COMMIT", "finalize_failed", _temp_permission_error(r"C:\Temp\a"))
    needfix_id = _needfix(repo, refs=["doc:notes.md"])
    needfix_store.update_needfix(
        repo, needfix_id, fixes_signature=infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION
    )
    _resolve(repo, needfix_id)
    section = _retry_now(repo, monkeypatch, {FIX_SHA})
    assert section["retry_now"] == []
    assert section["awaiting_fix"][0]["reason"] == f"fix_commit_unnamed:{needfix_id}"


def test_a_fix_for_another_class_does_not_list_the_card(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    _fail(repo, "TASK_OTHER_CLASS", "finalize_failed", _temp_permission_error(r"C:\Temp\b"))
    needfix_id = _needfix(repo, refs=[f"git:{FIX_SHA}"])
    needfix_store.update_needfix(
        repo, needfix_id, fixes_signature=infra_blocked.SIGNATURE_WORKER_MCP_CONNECT_TIMEOUT
    )
    _resolve(repo, needfix_id)
    assert _retry_now(repo, monkeypatch, {FIX_SHA})["retry_now"] == []


def test_a_superseded_episode_is_not_listed():
    card = {
        "task_id": "TASK_OLD",
        "status": "blocked",
        "worker_status": "finalize_failed",
        "launch_request_id": "request-new",
        "infra_blocked": {
            "signature_class": infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION,
            "signature": "x",
            "request_id": "request-old",
        },
    }
    fix = {
        "id": "NF-X",
        "status": "resolved",
        "fixes_signature": infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION,
        "evidence_refs": [f"commit:{FIX_SHA}"],
    }
    section = infra_blocked.retry_now_section(
        [card], [fix], contains_commit=lambda _sha: (True, "")
    )
    assert section["retry_now"] == [] and section["awaiting_fix"] == []


def test_unknown_fixes_signature_is_refused(tmp_path):
    repo = _init_repo(tmp_path)
    needfix_id = _needfix(repo, refs=[f"commit:{FIX_SHA}"])
    with pytest.raises(needfix_store.NeedFixValidationError, match="fixes_signature_unknown"):
        needfix_store.update_needfix(repo, needfix_id, fixes_signature="provider_quota")
    cleared = needfix_store.update_needfix(repo, needfix_id, fixes_signature="")
    assert cleared["fixes_signature"] == ""


_GIT_IDENTITY = [
    "-c", "user.name=nf02496",
    "-c", "user.email=nf02496@example.invalid",
    "-c", "commit.gpgsign=false",
    "-c", "core.autocrlf=false",
]


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *_GIT_IDENTITY, "-C", str(repo), *args],
        cwd=str(repo),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {args[0]} exit {result.returncode}: {result.stderr[-800:]}"
    return result.stdout.strip()


def _git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    return repo


def _commit(repo: Path, files: dict[str, bytes], message: str) -> str:
    for relative, data in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _generation_module(tmp_path: Path, files: dict[str, bytes]) -> Path:
    """A fake installed layout; returns the module path the predicate is told it runs from."""

    serving_dir = (
        tmp_path / "storage" / "runtime" / "generations" / "gen-1" / "runtime" / "aiworkhub"
    )
    for relative, data in files.items():
        target = serving_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return serving_dir / "infra_blocked.py"


def test_installed_generation_serving_the_fix_bytes_contains_it(tmp_path):
    repo = _git_repo(_init_repo(tmp_path))
    _commit(repo, {"src/aiworkhub/x.py": b"OLD = 1\n", "README.md": b"r\n"}, "base")
    fix = _commit(
        repo,
        {"src/aiworkhub/x.py": b"FIXED = 2\n", "src/aiworkhub/sub/y.py": b"Y = 3\n", "README.md": b"r2\n"},
        "fix",
    )
    # A later commit elsewhere does not matter: the fix is still an ancestor of HEAD.
    _commit(repo, {"docs/note.md": b"n\n"}, "later")
    # The served copy may carry CRLF line endings; README.md is not served at all.
    own_path = _generation_module(
        tmp_path, {"x.py": b"FIXED = 2\r\n", "sub/y.py": b"Y = 3\n"}
    )
    serving, contains = infra_blocked.serving_runtime_contains(repo, own_path=own_path)
    assert serving == "gen-1"
    assert contains(fix) == (True, "")
    assert contains("f" * 40) == (False, "fix_commit_not_in_head")
    assert contains("HEAD") == (False, "fix_commit_not_in_head")

    task_id = "TASK_INSTALLED_LIVE"
    _fail(repo, task_id, "finalize_failed", _temp_permission_error(r"C:\Temp\gen"))
    needfix_id = _needfix(repo, refs=[f"commit:{fix}"])
    needfix_store.update_needfix(
        repo, needfix_id, fixes_signature=infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION
    )
    _resolve(repo, needfix_id)
    section = infra_blocked.retry_now_for(
        repo, contains_commit=contains, serving_generation=serving
    )
    assert [entry["task_id"] for entry in section["retry_now"]] == [task_id]
    assert section["retry_now"][0]["serving_generation"] == "gen-1"
    assert section["retry_now"][0]["fix_commits"] == [fix]


def test_installed_generation_with_a_differing_or_missing_file_is_not_contained(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    _commit(repo, {"src/aiworkhub/x.py": b"OLD = 1\n"}, "base")
    fix = _commit(repo, {"src/aiworkhub/x.py": b"FIXED = 2\n", "src/aiworkhub/z.py": b"Z\n"}, "fix")

    stale = _generation_module(tmp_path / "stale", {"x.py": b"OLD = 1\n", "z.py": b"Z\n"})
    _serving, contains = infra_blocked.serving_runtime_contains(repo, own_path=stale)
    assert contains(fix) == (False, "serving_file_differs:src/aiworkhub/x.py")

    partial = _generation_module(tmp_path / "partial", {"x.py": b"FIXED = 2\n"})
    _serving, contains = infra_blocked.serving_runtime_contains(repo, own_path=partial)
    assert contains(fix) == (False, "serving_file_missing:src/aiworkhub/z.py")

    # A file HEAD no longer holds has no blob to match: fail closed.
    _git(repo, "rm", "-q", "--", "src/aiworkhub/z.py")
    _git(repo, "commit", "-q", "-m", "drop z")
    _serving, contains = infra_blocked.serving_runtime_contains(repo, own_path=partial)
    assert contains(fix) == (False, "head_blob_missing:src/aiworkhub/z.py")

    # The section names the reason, suffixed with the sha and the NeedFix id.
    section = infra_blocked.retry_now_section(
        [
            {
                "task_id": "TASK_STALE",
                "status": "blocked",
                "worker_status": "finalize_failed",
                "launch_request_id": "request-stale",
                "infra_blocked": {
                    "signature_class": infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION,
                    "signature": "x",
                    "request_id": "request-stale",
                },
            }
        ],
        [
            {
                "id": "NF-STALE",
                "status": "resolved",
                "fixes_signature": infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION,
                "evidence_refs": [f"commit:{fix}"],
            }
        ],
        contains_commit=infra_blocked.serving_runtime_contains(repo, own_path=stale)[1],
    )
    assert section["retry_now"] == []
    assert section["awaiting_fix"][0]["reason"].startswith(
        "serving_file_differs:src/aiworkhub/x.py:"
    )


def test_installed_generation_fix_outside_served_source_needs_only_head(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    fix = _commit(repo, {"tests/test_x.py": b"def test(): pass\n"}, "root fix")
    own_path = _generation_module(tmp_path, {"x.py": b"anything\n"})
    _serving, contains = infra_blocked.serving_runtime_contains(repo, own_path=own_path)
    assert contains(fix) == (True, "")


def test_dev_checkout_head_past_the_recorded_serving_head_is_not_contained(monkeypatch, tmp_path):
    checkout = _git_repo(tmp_path / "checkout")
    started = _commit(checkout, {"src/aiworkhub/x.py": b"OLD = 1\n"}, "serving")
    assert infra_blocked.read_checkout_head(checkout) == started
    # The fix lands after the process recorded its serving head.
    fix = _commit(checkout, {"src/aiworkhub/x.py": b"FIXED = 2\n"}, "fix")
    # The old predicate's question -- is it in HEAD now? -- would say yes.
    assert needfix_store.commit_reachable_from_head(checkout, fix) is True

    dev_module = tmp_path / "checkout" / "src" / "aiworkhub" / "infra_blocked.py"
    serving, contains = infra_blocked.serving_runtime_contains(
        tmp_path / "managed", own_path=dev_module, serving_head=started, checkout=checkout
    )
    assert serving == ""
    assert contains(fix) == (False, "fix_commit_not_in_serving_checkout")
    assert contains(started) == (True, "")

    # After a restart the recorded head includes the fix.
    _serving, contains = infra_blocked.serving_runtime_contains(
        tmp_path / "managed", own_path=dev_module, serving_head=fix, checkout=checkout
    )
    assert contains(fix) == (True, "")

    # An unknown serving head never contains anything.
    _serving, contains = infra_blocked.serving_runtime_contains(
        tmp_path / "managed", own_path=dev_module, serving_head=None, checkout=checkout
    )
    assert contains(fix) == (False, "serving_checkout_head_unknown")

    # The default is the head recorded at start, never HEAD read now.
    monkeypatch.setattr(infra_blocked, "SERVING_CHECKOUT_HEAD", started)
    _serving, contains = infra_blocked.serving_runtime_contains(
        tmp_path / "managed", own_path=dev_module, checkout=checkout
    )
    assert contains(fix) == (False, "fix_commit_not_in_serving_checkout")


def test_serving_head_is_recorded_once_and_unknown_never_contains(monkeypatch, tmp_path):
    monkeypatch.setattr(infra_blocked, "SERVING_CHECKOUT_HEAD", None)
    monkeypatch.setattr(infra_blocked, "_SERVING_HEAD_CAPTURE_ATTEMPTED", False)
    recorded = infra_blocked.capture_serving_head()
    assert recorded is None or (
        isinstance(recorded, str) and len(recorded) in (40, 64)
        and all(char in "0123456789abcdef" for char in recorded)
    )
    assert infra_blocked.SERVING_CHECKOUT_HEAD == recorded
    # Recorded once: a later call never probes git again.
    launches: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: launches.append(a))
    assert infra_blocked.capture_serving_head() == recorded
    assert launches == []

    monkeypatch.setattr(infra_blocked, "SERVING_CHECKOUT_HEAD", None)
    dev_module = tmp_path / "checkout" / "src" / "aiworkhub" / "infra_blocked.py"
    serving, contains = infra_blocked.serving_runtime_contains(
        tmp_path, own_path=dev_module, checkout=tmp_path
    )
    assert serving == ""
    assert contains(FIX_SHA) == (False, "serving_checkout_head_unknown")


def test_import_and_empty_retry_now_launch_no_process(monkeypatch, tmp_path):
    # Read-only tools (task_health, callback_wait) import infra_blocked and call
    # retry_now_for: neither may launch a process while nothing is blocked.
    import importlib

    repo = _init_repo(tmp_path)
    launches: list[object] = []

    def recorder(*args, **kwargs):
        launches.append(args)
        raise AssertionError("process launch in a read-only path")

    monkeypatch.setattr(subprocess, "run", recorder)
    try:
        importlib.reload(infra_blocked)
        assert infra_blocked.SERVING_CHECKOUT_HEAD is None
        section = infra_blocked.retry_now_for(repo)
    finally:
        monkeypatch.undo()
        importlib.reload(infra_blocked)
    assert launches == []
    assert section["retry_now"] == []
    assert section["awaiting_fix"] == []


def test_a_non_head_tip_must_be_a_sha(monkeypatch, tmp_path):
    calls = _record_runs(monkeypatch, 0)
    for tip in ("main", "--all", "", "HEAD~1"):
        assert needfix_store.commit_reachable_from_head(tmp_path, FIX_SHA, tip=tip) is False
    assert calls == []
    assert needfix_store.commit_reachable_from_head(tmp_path, FIX_SHA, tip=FIX_SHA) is True
    assert calls[0][-1] == f"{FIX_SHA}^{{commit}}"


def test_fix_commit_shas_reads_commit_and_git_refs():
    assert needfix_store.fix_commit_shas(
        [f"commit:{FIX_SHA}", "git:abcdef1", "doc:x", f"git:{FIX_SHA}"]
    ) == [FIX_SHA, "abcdef1"]


# --- manager surfaces -------------------------------------------------------


def test_task_health_and_callback_wait_carry_retry_now(tmp_path, monkeypatch):
    from aiworkhub import server

    repo = _init_repo(tmp_path)
    task_id = "TASK_HEALTH_RETRY"
    _fail(repo, task_id, "finalize_failed", _temp_permission_error(r"C:\Temp\h"))
    needfix_id = _needfix(repo, refs=[f"commit:{FIX_SHA}"])
    needfix_store.update_needfix(
        repo, needfix_id, fixes_signature=infra_blocked.SIGNATURE_RUNTIME_TEMP_PERMISSION
    )
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setattr(core, "health", lambda: {"ok": True})
    monkeypatch.setattr(
        infra_blocked,
        "serving_runtime_contains",
        lambda _root: ("gen-live", lambda sha: (sha == FIX_SHA, "not_contained")),
    )

    # Before the NeedFix resolves: not listed anywhere.
    health = server.aiworkhub_task_health()
    assert health["infra_blocked"]["retry_now"] == []
    assert "retry_now" not in server._with_infra_retry_now(_verified_wait_reply())

    _resolve(repo, needfix_id)
    health = server.aiworkhub_task_health()
    retry_now = health["infra_blocked"]["retry_now"]
    assert [entry["task_id"] for entry in retry_now] == [task_id]
    assert retry_now[0]["tool"] == "aiworkhub_agent_retry_finalization"
    assert retry_now[0]["serving_generation"] == "gen-live"

    reply = server._with_infra_retry_now(_verified_wait_reply(liveness={"state": "idle"}))
    assert [entry["task_id"] for entry in reply["liveness"]["retry_now"]] == [task_id]
    flat = server._with_infra_retry_now(_verified_wait_reply())
    assert flat["retry_now"][0]["arguments"] == {
        "request_id": _request_id(task_id),
        "task_id": task_id,
    }

    # Retryable cards exist now, yet a refused or unverified-route reply never
    # carries the repository-wide handles: it comes back unchanged.
    from aiworkhub.callback_watch import READ_ONLY_WATCH_MODE

    refused_replies = [
        {"ok": False, "reason": "claude_session_identity_unverified"},
        {"status": "timeout_no_callback", "liveness": {"state": "idle"}},
        {"ok": "true", "provider": "claude", "status": "timeout_no_callback"},
        {
            "ok": True,
            "mode": READ_ONLY_WATCH_MODE,
            "status": "timeout_no_change",
            "reason": "lane_owned_by_other_route",
            "liveness": {"state": "idle"},
        },
    ]
    for refused in refused_replies:
        before = json.loads(json.dumps(refused))
        after = server._with_infra_retry_now(refused)
        assert after == before
        assert "retry_now" not in after
        assert "retry_now" not in (after.get("liveness") or {})


def _verified_wait_reply(**extra: object) -> dict:
    """The shape a verified route's own wait returns (route_callback_wait)."""

    return {
        "ok": True,
        "status": "timeout_no_callback",
        "provider": "claude",
        "waited_seconds": 1,
        **extra,
    }


# --- rework: path, verdict, redaction and reachability ----------------------


def test_windows_path_with_spaces_normalizes_to_one_signature():
    def error(path: str) -> str:
        return f"PermissionError: [WinError 5] Access is denied: {path}"

    first = infra_blocked.classify(
        "finalize_failed", error(r"C:\Program Files\AIWorkHub run 41\Temp\x\y.py")
    )
    second = infra_blocked.classify(
        "finalize_failed", error(r"D:\Program Files (x86)\Other Dir\Temp\z\w.py")
    )
    assert first is not None and second is not None
    assert first["signature"] == second["signature"]
    for leaked in ("Files", "x86", "AIWorkHub", "Other Dir", "y.py", "w.py"):
        assert leaked not in first["signature"]
        assert leaked not in second["signature"]
    # A ``:<digit>`` suffix ends the path; the line number is a number.
    with_line = infra_blocked.normalize_signature(
        r"PermissionError at C:\Program Files\x\Temp\y.py:12: denied"
    )
    assert with_line == "PermissionError at <path>:<n>: denied"
    # A quote still ends the path.
    quoted = infra_blocked.normalize_signature(
        "[WinError 5] Access is denied: 'C:\\Program Files\\Temp\\a b.json' (retry)"
    )
    assert quoted == "[WinError 5] Access is denied: '<path>' (retry)"


def test_quota_after_an_unquoted_path_is_still_out_of_scope():
    assert infra_blocked.classify(
        "finalize_failed",
        r"[WinError 5] Access is denied: C:\Temp\x 429 Too Many Requests",
    ) is None


@pytest.mark.parametrize("verdict_prefix", [FINALIZATION_FAILURE_PREFIX, NEIGHBOUR_FAILURE_PREFIX])
def test_a_wrapped_test_verdict_is_never_infra_blocked(verdict_prefix):
    # Text that would classify on its own: a temp WinError 5 and an unrunnable prefix.
    body = (
        "[WinError 5] Access is denied: 'C:\\Temp\\x' "
        + FINALIZATION_UNRUNNABLE_PREFIX
        + "{}"
    )
    assert infra_blocked.signature_class_of(body) != ""
    wrapped = f"wrapper: {verdict_prefix}" + json.dumps({"detail": body})
    assert infra_blocked.signature_class_of(wrapped) == ""
    assert infra_blocked.classify("finalize_failed", wrapped) is None


def test_signature_redacts_token_like_secrets():
    token = "Qw3rTyUiOp9AsDfGhJk1ZxCvBnM2Qw3rTyUiOp9A"
    assert len(token) == 40
    error = (
        f"worker MCP connect timed out; Authorization: Bearer abc.def-ghi_jkl123 "
        f"api {token} in 'C:\\Temp\\x'"
    )
    classified = infra_blocked.classify("finalize_failed", error)
    assert classified is not None
    signature = classified["signature"]
    assert classified["signature_class"] == infra_blocked.SIGNATURE_WORKER_MCP_CONNECT_TIMEOUT
    assert "abc.def-ghi_jkl123" not in signature
    assert token not in signature
    assert "Bearer" not in signature
    assert signature.count("<redacted>") == 2
    normalized = infra_blocked.normalize_signature(f"Authorization: Bearer abc.def {token}")
    assert normalized == "Authorization: <redacted> <redacted>"


def _record_runs(monkeypatch, outcome):
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(argv, outcome, "", "")

    monkeypatch.setattr(needfix_store.subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize("sha", ["HEAD", "main", "--all", "zz" * 20, "", "abc12"])
def test_a_non_sha_is_never_reachable_and_never_reaches_git(monkeypatch, tmp_path, sha):
    calls = _record_runs(monkeypatch, 0)
    assert needfix_store.commit_reachable_from_head(tmp_path, sha) is False
    assert calls == []


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (0, True),
        (1, False),
        (128, False),
        (OSError("git missing"), False),
        (subprocess.TimeoutExpired(["git"], 1), False),
        (RuntimeError("unexpected"), False),
    ],
)
def test_reachability_needs_a_positive_ancestry_proof(monkeypatch, tmp_path, outcome, expected):
    calls = _record_runs(monkeypatch, outcome)
    assert needfix_store.commit_reachable_from_head(tmp_path, FIX_SHA) is expected
    assert len(calls) == 1
    assert calls[0][3:6] == ["merge-base", "--is-ancestor", f"{FIX_SHA}^{{commit}}"]
    assert calls[0][-1] == "HEAD"


def test_an_unknown_sha_is_not_reachable(tmp_path):
    # Real git: a directory that is no repository proves nothing.
    assert needfix_store.commit_reachable_from_head(tmp_path, FIX_SHA) is False
    # The repository serving these tests does not contain a made-up sha.
    repo_root = Path(__file__).resolve().parents[1]
    assert needfix_store.commit_reachable_from_head(repo_root, "f" * 40) is False
