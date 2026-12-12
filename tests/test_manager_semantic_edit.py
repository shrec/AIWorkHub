"""The manager gets the same verified editor a worker gets.

``semantic_edit_prepare``/``semantic_edit_apply`` exist only on the worker MCP
surface, so the manager -- whose charter is "small precise corrections" -- was
the one role without the instrument that makes a small correction verifiable,
and fell back to whole-string rewrites with no hash binding at all.

The applier layer is now one definition (``semantic_edit_applier``) with two
callers: the worker session and a manager CLI. These tests pin what both get --
the range and only the range changes, a file that moved underneath is refused
rather than overwritten, and the file's mode survives the atomic swap.

Run: python3 -m pytest -q tests/test_manager_semantic_edit.py
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from aiworkhub import semantic_edit, semantic_edit_applier  # noqa: E402

CLI = _ROOT / "scripts" / "manager_semantic_edit.py"


def _repo(tmp_path: Path, text: str = "one\ntwo\nthree\nfour\nfive\n") -> Path:
    # NF-2026-00014: ``write_text`` uses universal newlines, so on Windows these
    # LF fixtures landed on disk as CRLF and the byte-exact fragment assertions
    # compared "two\r\nthree\r\n" against "two\nthree\n" -- a fixture artefact,
    # not an applier defect. The applier's job is to preserve whatever bytes are
    # there, so the fixture must write exactly the bytes it claims to write.
    (tmp_path / "x.py").write_text(text, encoding="utf-8", newline="")
    return tmp_path


def _prepare(root: Path, start: int, end: int, **anchors: str):
    return semantic_edit.prepare_line_target(
        root, path="x.py", start_line=start, end_line=end, allowed_writes=["x.py"],
        **anchors,
    )


def test_only_the_named_range_changes(tmp_path):
    root = _repo(tmp_path)
    target = _prepare(root, 2, 3, expected_first_line="two", expected_last_line="three")
    semantic_edit_applier.replace_prepared_range(
        root, target, "TWO\nTHREE\n", allowed_writes=["x.py"]
    )
    assert (root / "x.py").read_text(encoding="utf-8") == "one\nTWO\nTHREE\nfour\nfive\n"


def test_a_relocated_target_replaces_the_lines_its_anchors_name(tmp_path):
    """NF-2026-01533: a range one line short is bound, and replaced, where its
    anchors are; the applier re-verifies the relocated range, not the request."""
    root = _repo(tmp_path)
    target = _prepare(root, 1, 2, expected_first_line="two", expected_last_line="three")
    assert (target.start_line, target.end_line, target.anchor_relocated_from) == (2, 3, (1, 2))
    semantic_edit_applier.replace_prepared_range(
        root, target, "TWO\nTHREE\n", allowed_writes=["x.py"]
    )
    assert (root / "x.py").read_text(encoding="utf-8") == "one\nTWO\nTHREE\nfour\nfive\n"


def test_a_file_that_moved_underneath_the_edit_is_refused(tmp_path):
    """Prepared, then the prepared lines change: the write must not land.

    The fixture changes the fragment itself, byte-exact on every OS: a change
    that only shifts the fragment is relocated and applied (NF-2026-01976), and
    a universal-newline rewrite passed here on Windows only as CRLF noise."""
    root = _repo(tmp_path)
    target = _prepare(root, 2, 3)
    (root / "x.py").write_text("one\ntwo-changed\nthree\nfour\nfive\nsix\n", encoding="utf-8", newline="")

    with pytest.raises(semantic_edit.SemanticEditError, match="semantic_edit_stale"):
        semantic_edit_applier.replace_prepared_range(
            root, target, "TWO\n", allowed_writes=["x.py"]
        )
    assert (root / "x.py").read_text(encoding="utf-8").endswith("six\n"), (
        "a refused edit must leave the file exactly as it found it"
    )


def test_an_executable_file_keeps_its_mode(tmp_path):
    """mkstemp makes 0600 and os.replace carries it; the mode must survive."""
    root = _repo(tmp_path, "#!/bin/sh\necho one\necho two\n")
    os.chmod(root / "x.py", 0o755)
    # NF-2026-00014: Windows has no executable bit -- os.chmod only toggles the
    # read-only attribute, so 0o755 reads back as 0o666 there. The invariant the
    # applier owns is that the atomic swap PRESERVES the mode the host reports,
    # not that it invents a POSIX one; POSIX additionally pins the exact bits.
    before = os.stat(root / "x.py").st_mode & 0o777
    if os.name != "nt":
        assert before == 0o755
    target = _prepare(root, 2, 2)
    semantic_edit_applier.replace_prepared_range(
        root, target, "echo ONE\n", allowed_writes=["x.py"]
    )
    assert os.stat(root / "x.py").st_mode & 0o777 == before


def test_a_path_outside_allowed_writes_is_refused(tmp_path):
    root = _repo(tmp_path)
    with pytest.raises(semantic_edit.SemanticEditError):
        semantic_edit.prepare_line_target(
            root, path="x.py", start_line=1, end_line=1, allowed_writes=["other.py"]
        )


def test_the_cli_emits_a_receipt_and_never_reemits_the_file(tmp_path):
    root = _repo(tmp_path, "\n".join(f"line{n}" for n in range(1, 200)) + "\n")
    result = subprocess.run(
        [sys.executable, str(CLI), "--repo", str(root), "--path", "x.py",
         "--start", "10", "--end", "11"],
        input="LINE10\nLINE11\n", capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["ok"] is True
    assert receipt["preimage_verified"] is True
    assert receipt["model_reemitted_old_bytes"] == 0
    assert receipt["whole_file_output_required"] is False
    # The point of the instrument: bytes emitted are the range, not the file.
    assert receipt["replacement_bytes"] < receipt["file_bytes"] / 10

    lines = (root / "x.py").read_text(encoding="utf-8").splitlines()
    assert lines[9] == "LINE10" and lines[10] == "LINE11"
    assert lines[8] == "line9" and lines[11] == "line12"


def test_the_cli_fails_closed_with_a_reason(tmp_path):
    root = _repo(tmp_path)
    result = subprocess.run(
        [sys.executable, str(CLI), "--repo", str(root), "--path", "x.py",
         "--start", "99", "--end", "99"],
        input="nope\n", capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert json.loads(result.stderr)["ok"] is False
    assert (root / "x.py").read_text(encoding="utf-8") == "one\ntwo\nthree\nfour\nfive\n"


# -- stdin is UTF-8 bytes, whatever the locale says (NF-2026-01121) ------------
# Text-mode stdin decoded the replacement with the locale code page (cp1251 on
# the host that caught it), so "—" and "σ" landed as mojibake under an
# ok receipt. The run below strips every override that would mask the locale.


def _locale_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    env.pop("PYTHONLEGACYWINDOWSSTDIO", None)
    env["PYTHONUTF8"] = "0"
    return env


def _run_cli_bytes(root: Path, payload: bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), "--repo", str(root), "--path", "x.py",
         "--start", "2", "--end", "2"],
        input=payload, capture_output=True, env=_locale_env(),
    )


def test_the_cli_writes_utf8_stdin_byte_exact(tmp_path):
    root = _repo(tmp_path)
    result = _run_cli_bytes(root, "TWO = '—σ'\n".encode("utf-8"))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["ok"] is True
    assert (root / "x.py").read_bytes() == (
        b"one\nTWO = '\xe2\x80\x94\xcf\x83'\nthree\nfour\nfive\n"
    )


def test_the_cli_refuses_invalid_utf8_stdin_and_leaves_the_file(tmp_path):
    root = _repo(tmp_path)
    before = (root / "x.py").read_bytes()
    result = _run_cli_bytes(root, b"TWO \xff\xfe\x80\n")
    assert result.returncode != 0
    assert json.loads(result.stderr)["error"] == "replacement_not_utf8"
    assert (root / "x.py").read_bytes() == before

# ---------------------------------------------------------------------------
# The MANAGER MCP surface itself: reachable, mandatory, and recorded.
#
# The CLI above proved the applier is shared.  It could not make the manager's
# edits MEASURABLE, because a CLI run leaves no ``semantic_edit_apply_receipt``
# in any authenticated ledger, and the coverage record that counts changed
# paths against apply receipts was therefore blind to every manager edit.
# These tests pin the MCP surface: the same guarantees, an actor bound to the
# verified route, a scope answer written for the canonical tree, and a fallback
# record that is evidence and never a gate.
# ---------------------------------------------------------------------------

from aiworkhub import core, manager_ai_tools  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as worker_tools  # noqa: E402

_SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"


def _route(root: Path, *, provider: str = "claude", session_id: str = _SESSION_ID) -> dict:
    return {
        "ok": True,
        "role": "manager",
        "provider": provider,
        "repo": str(root),
        "manager_route": {
            "provider": provider,
            "session_id": session_id,
            "thread_id": session_id,
        },
    }


@pytest.fixture(autouse=True)
def _clean_manager_edit_sessions():
    manager_ai_tools._MANAGER_EDIT_SESSIONS.clear()
    yield
    manager_ai_tools._MANAGER_EDIT_SESSIONS.clear()


def _seat(monkeypatch, root: Path, *, provider: str = "claude", writes: bool = True):
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _route(root, provider=provider))
    monkeypatch.setattr(core, "writes_allowed", lambda: writes)


def _ledger(root: Path) -> tuple[Path, Path]:
    runtime = root / ".aiworkhub" / "runtime" / "manager_semantic_edit"
    return runtime / "audit_ledger.jsonl", runtime / "audit_hmac.key"


def _verify(root: Path, *, provider: str = "claude") -> dict:
    ledger, key = _ledger(root)
    return worker_tools.verify_audit_ledger(
        ledger, key,
        task_id=f"manager:{_SESSION_ID}",
        runner=f"{provider}_manager",
        topic="semantic_edit",
        request_id=_SESSION_ID,
    )


def test_manager_prepare_and_apply_round_trip(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=2, end_line=3,
        expected_first_line="two", expected_last_line="three",
    )
    assert prepared["ok"] is True, prepared
    assert prepared["fragment"] == "two\nthree\n"
    assert prepared["token_savings_claimed"] is False

    applied = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new="TWO\nTHREE\n",
        idempotency_key="manager-roundtrip-1",
    )
    assert applied["ok"] is True, applied
    assert (root / "x.py").read_text(encoding="utf-8") == "one\nTWO\nTHREE\nfour\nfive\n"

    # The same deterministic byte accounting a worker receipt carries.
    for field in (
        "file_bytes", "range_count", "old_region_bytes", "replacement_bytes",
        "model_reemitted_old_bytes",
    ):
        assert field in applied, field
    assert applied["range_count"] == 1
    assert applied["model_reemitted_old_bytes"] == 0
    assert applied["token_savings_claimed"] is False
    assert applied["preimage_verified"] is True
    assert applied["schema_id"] == "aiworkhub.semantic_edit_apply_receipt.v1"
    assert (applied["start_line"], applied["end_line"]) == (2, 3)


def test_manager_prepare_relocates_by_anchor_and_refuses_a_mismatch(tmp_path, monkeypatch):
    """NF-2026-01533: the manager surface passes the content anchors through."""
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    moved = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=1, end_line=2,
        expected_first_line="two", expected_last_line="three",
    )
    assert moved["ok"] is True, moved
    assert (moved["start_line"], moved["end_line"]) == (2, 3)
    assert moved["anchor_relocated_from"] == {"start_line": 1, "end_line": 2}
    applied = manager_ai_tools.semantic_edit_apply(
        target_id=moved["target_id"], new="TWO\nTHREE\n",
        idempotency_key="manager-anchor-1",
    )
    assert applied["ok"] is True, applied
    assert (applied["start_line"], applied["end_line"]) == (2, 3)
    assert (root / "x.py").read_text(encoding="utf-8") == "one\nTWO\nTHREE\nfour\nfive\n"

    refused = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=4, end_line=4,
        expected_first_line="absent", expected_last_line="absent",
    )
    assert refused["ok"] is False
    assert refused["reason"] == "semantic_edit_anchor_mismatch:x.py"
    assert refused["actual_first_line"] == "four"
    assert refused["numbered_context"][:2] == ["1\tone", "2\tTWO"]
    assert refused["candidates"] == []
    assert refused["surface"] == "manager_mcp"


def test_the_manager_mcp_tool_forwards_both_anchors():
    """``server.py`` is the manager's MCP edge: both anchors are parameters
    that default to absent and are handed on to ``manager_ai_tools``."""
    tree = ast.parse((_ROOT / "src" / "aiworkhub" / "server.py").read_text(encoding="utf-8"))
    tool = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "aiworkhub_manager_semantic_edit_prepare"
    )
    defaults = dict(zip(
        [arg.arg for arg in tool.args.args][-len(tool.args.defaults):],
        [ast.literal_eval(default) for default in tool.args.defaults],
    ))
    call = next(
        node for node in ast.walk(tool)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "semantic_edit_prepare"
    )
    forwarded = {keyword.arg: keyword.value for keyword in call.keywords}
    for name in ("expected_first_line", "expected_last_line"):
        assert defaults[name] is None
        assert isinstance(forwarded[name], ast.Name) and forwarded[name].id == name


def test_the_manager_apply_reaches_the_authenticated_ledger(tmp_path, monkeypatch):
    """The whole point: a manager edit is now joinable to a changed path."""
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=2, end_line=2,
    )
    manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new="TWO\n",
        idempotency_key="manager-ledger-1",
    )

    verification = _verify(root)
    receipts = verification["semantic_edit_apply_receipts"]
    assert len(receipts) == 1, verification
    assert receipts[0]["path_sha256"] == process_launcher.semantic_edit_path_identifier(
        "x.py"
    )
    assert receipts[0]["token_savings_claimed"] is False
    assert verification["entries_tampered"] == 0


def test_apply_is_refused_when_the_file_moved_between_prepare_and_apply(
    tmp_path, monkeypatch,
):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=2, end_line=3,
    )
    # Change the prepared lines themselves: a pure shift is relocated (NF-2026-01976).
    (root / "x.py").write_text("one\ntwo-changed\nthree\nfour\nfive\nsix\n", encoding="utf-8", newline="")

    applied = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new="TWO\n",
        idempotency_key="manager-stale-1",
    )
    assert applied["ok"] is False
    assert "semantic_edit_stale" in applied["reason"]
    assert (root / "x.py").read_text(encoding="utf-8").endswith("six\n")


def test_a_path_outside_the_repository_is_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    (tmp_path.parent / "outside.py").write_text("secret\n", encoding="utf-8")
    _seat(monkeypatch, root)

    for candidate in ("../outside.py", "/etc/passwd", ".git/config"):
        refused = manager_ai_tools.semantic_edit_prepare(
            file_path=candidate, start_line=1, end_line=1,
        )
        assert refused["ok"] is False, candidate
        assert "semantic_edit_path" in refused["reason"], candidate


def test_a_symlink_is_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    try:
        (root / "link.py").symlink_to(root / "x.py")
    except (OSError, NotImplementedError):  # pragma: no cover - platform
        pytest.skip("symlinks unavailable on this host")
    _seat(monkeypatch, root)

    refused = manager_ai_tools.semantic_edit_prepare(
        file_path="link.py", start_line=1, end_line=1,
    )
    assert refused["ok"] is False
    assert "semantic_edit_symlink_forbidden" in refused["reason"]


def test_aiworkhub_state_is_outside_the_manager_scope(tmp_path, monkeypatch):
    """The seat writes source and project config, never the evidence its own
    review reads (NF-2026-02534: config under ``.aiworkhub`` is now in scope)."""
    root = _repo(tmp_path)
    state = root / ".aiworkhub" / "runtime" / "state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{\n  \"rules\": []\n}\n", encoding="utf-8")
    _seat(monkeypatch, root)

    refused = manager_ai_tools.semantic_edit_prepare(
        file_path=".aiworkhub/runtime/state.json",
        start_line=1, end_line=1,
    )
    assert refused["ok"] is False
    assert refused["reason"].startswith("manager_semantic_edit_path_is_aiworkhub_state")
    assert refused["scope"] == manager_ai_tools.MANAGER_SEMANTIC_EDIT_SCOPE
    assert state.read_text(encoding="utf-8") == "{\n  \"rules\": []\n}\n"


def test_the_actor_is_derived_from_the_route_and_unforgeable_from_arguments(
    tmp_path, monkeypatch,
):
    root = _repo(tmp_path)
    _seat(monkeypatch, root, provider="claude")

    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=1, end_line=1,
    )
    assert prepared["actor"] == {
        "role": "manager",
        "actor_id": _SESSION_ID,
        "provider": "claude",
        "session_id": _SESSION_ID,
        "repo": str(root),
    }

    # No argument can name an actor at all.
    with pytest.raises(TypeError):
        manager_ai_tools.semantic_edit_prepare(  # type: ignore[call-arg]
            file_path="x.py", start_line=1, end_line=1,
            actor={"role": "manager", "actor_id": "someone-else"},
        )

    # Change the verified route and the actor moves with it -- nothing else can.
    _seat(monkeypatch, root, provider="codex")
    again = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=1, end_line=1,
    )
    assert again["actor"]["provider"] == "codex"


def test_an_unverified_route_gets_no_editor(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {"ok": True, "role": "worker"})
    refused = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=1, end_line=1,
    )
    assert refused["ok"] is False
    assert refused["error"] == "verified_manager_identity_required"


def test_the_write_gate_still_governs_the_apply(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root, writes=False)
    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="x.py", start_line=2, end_line=2,
    )
    assert prepared["ok"] is True
    refused = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new="TWO\n", idempotency_key="gated",
    )
    assert refused["ok"] is False and refused["error"] == "write_gate_closed"
    assert (root / "x.py").read_text(encoding="utf-8") == "one\ntwo\nthree\nfour\nfive\n"


# --- the recorded fallback ---------------------------------------------------


def test_the_fallback_record_derives_a_new_file(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    record = manager_ai_tools.semantic_edit_fallback_record(
        path="brand_new.py", reason="created the file in one write",
    )
    assert record["ok"] is True and record["recorded"] is True
    assert record["exception"] == "new_file"
    assert record["derived"][0]["source"] == "runtime_derivation"
    assert record["derived"][0]["basis"] == "path_absent_from_canonical_tree"
    assert record["declared"] == []


def test_the_fallback_record_derives_a_span_covering_most_of_a_file(
    tmp_path, monkeypatch,
):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    record = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", reason="rewrote nearly the whole module",
        start_line=1, end_line=4,
    )
    assert record["ok"] is True and record["recorded"] is True
    assert record["exception"] == "spans_most_of_file"
    assert record["derived"][0]["basis"].startswith(
        "span_covers_a_strict_majority_of_file_lines:4/5"
    )

    # A minority span derives nothing: the caller's word is all there is.
    minority = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", reason="one line", start_line=1, end_line=2,
    )
    assert minority["derived"] == []


def test_a_declared_span_claim_is_recorded_and_marked_uncorroborated(
    tmp_path, monkeypatch,
):
    """The judgemental case: the caller's word, recorded, never dressed up."""
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    record = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", exception="spans_most_of_file",
        reason="the whole function body changed",
    )
    assert record["ok"] is True and record["recorded"] is True
    assert record["declared_exception_valid"] is True
    row = record["declared"][0]
    assert row["source"] == "manager_declaration"
    assert row["corroborated"] is False
    assert row["corroboration"] == "no_span_supplied_for_a_span_claim"

    corroborated = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", exception="spans_most_of_file",
        reason="the whole function body changed", start_line=1, end_line=4,
    )
    assert corroborated["declared"][0]["corroborated"] is True
    assert corroborated["declared"][0]["corroboration"] == "span_lines_vs_file_lines:4/5"


def test_a_declared_adapter_claim_is_refuted_when_the_surface_works(
    tmp_path, monkeypatch,
):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    record = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", exception="adapter_without_tools", reason="no editor here",
    )
    assert record["ok"] is True
    assert record["declared"][0]["corroborated"] is False
    assert record["declared"][0]["corroboration"] == (
        "manager_semantic_edit_surface_is_available"
    )


def test_the_fallback_record_refuses_nothing(tmp_path, monkeypatch):
    """A record that can be refused is a record that hides edits."""
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    unknown = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", exception="because_i_felt_like_it", reason="n/a",
    )
    assert unknown["ok"] is True
    assert unknown["declared_exception_valid"] is False
    assert unknown["declared"][0]["corroboration"] == "unknown_exception_code"
    assert unknown["allowed_exceptions"] == list(
        process_launcher.SEMANTIC_EDIT_POLICY_EXCEPTIONS
    )

    unusable = manager_ai_tools.semantic_edit_fallback_record(
        path="../escape.py", reason="n/a",
    )
    assert unusable["ok"] is True and unusable["recorded"] is False
    assert unusable["unrecorded_reason"].startswith("semantic_edit_path_escape")


def test_an_unavailable_surface_records_itself_as_the_reason(tmp_path, monkeypatch):
    """Absence of a receipt reads as unmeasured with a named reason."""
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {"ok": True, "role": "worker"})
    record = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", reason="no manager route in this process",
    )
    assert record["ok"] is True and record["recorded"] is False
    assert record["exception"] == "adapter_without_tools"
    assert record["unrecorded_reason"] == "verified_manager_identity_required"


def test_the_fallback_vocabulary_is_the_finalizers_own_list():
    assert manager_ai_tools.semantic_edit_policy_exceptions() == tuple(
        process_launcher.SEMANTIC_EDIT_POLICY_EXCEPTIONS
    )


def test_no_gate_consults_the_fallback_record():
    """It is EVIDENCE. Nothing that admits or refuses work may read it."""
    gates = [
        "process_launcher_accept_review.py",
        "process_launcher_acceptance.py",
        "process_launcher_validation.py",
        "quality_gates.py",
        "quality_review.py",
        "quality_review_ingest.py",
        "review_orchestrator.py",
        "task_fsm.py",
        "terminal_authority.py",
    ]
    package = _ROOT / "src" / "aiworkhub"
    names = ("semantic_edit_fallback_record", "manager_semantic_edit_fallback_record")
    for name in gates:
        module = package / name
        if not module.is_file():
            continue
        text = module.read_text(encoding="utf-8")
        for symbol in names:
            assert symbol not in text, f"{name} must not consult the fallback record"


def test_the_record_says_it_is_not_a_gate(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    record = manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", reason="declared",
    )
    assert record["is_gate"] is False


def test_the_fallback_record_is_readable_from_the_authenticated_ledger(
    tmp_path, monkeypatch,
):
    """The record joins to the coverage evidence by the same path identifier."""
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    manager_ai_tools.semantic_edit_fallback_record(
        path="x.py", exception="spans_most_of_file",
        reason="the whole module changed", start_line=1, end_line=5,
    )

    verification = _verify(root)
    declarations = verification["semantic_edit_exception_declarations"]
    assert len(declarations) == 1, verification
    assert declarations[0]["path_sha256"] == (
        process_launcher.semantic_edit_path_identifier("x.py")
    )
    assert declarations[0]["exception"] == "spans_most_of_file"
    assert verification["entries_tampered"] == 0


# -- a tree someone else can write (NF-2026-00034) ----------------------------
# The worker MCP server now edits a contained worker's worktree from the host,
# with the user's full rights, and the worker has modify on that tree: it can
# swap a directory for a junction (no privilege needed) between a check and a
# write.  Every read and write therefore runs with the directory chain held.


def _junction(target: Path, link: Path) -> None:
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "worktree"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "mod.py").write_text("a\nb\n", encoding="utf-8", newline="")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_text("secret\n", encoding="utf-8", newline="")
    return root, outside


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows")
@pytest.mark.parametrize("target", ["outside", "inside"])
def test_a_junction_in_the_path_is_refused_at_prepare(tmp_path, target):
    root, outside = _tree(tmp_path)
    moved = root / "src" / "real"
    (root / "src" / "pkg").rename(moved)
    _junction(outside if target == "outside" else moved, root / "src" / "pkg")
    with pytest.raises(semantic_edit.SemanticEditError) as excinfo:
        semantic_edit.prepare_line_target(
            root, path="src/pkg/mod.py", start_line=1, end_line=1,
            allowed_writes=["src/pkg/mod.py"],
        )
    # Escaping the tree was always refused; a junction that stays inside is
    # refused too, because a held chain may contain no link at all.
    assert (
        "semantic_edit_target_invalid" in str(excinfo.value)
        or "semantic_edit_symlink_forbidden" in str(excinfo.value)
    )
    assert (outside / "mod.py").read_text(encoding="utf-8") == "secret\n"


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows")
def test_a_directory_swapped_for_a_junction_after_prepare_is_refused_at_apply(tmp_path):
    root, outside = _tree(tmp_path)
    prepared = semantic_edit.prepare_line_target(
        root, path="src/pkg/mod.py", start_line=1, end_line=1,
        allowed_writes=["src/pkg/mod.py"],
    )
    (root / "src" / "pkg").rename(root / "src" / "real")
    shutil_copy = (outside / "mod.py").read_bytes()
    (outside / "mod.py").write_bytes(b"a\nb\n")  # same bytes: the hashes match
    _junction(outside, root / "src" / "pkg")
    with pytest.raises(semantic_edit.SemanticEditError):
        semantic_edit_applier.replace_prepared_range(
            root, prepared, "changed\n", allowed_writes=["src/pkg/mod.py"]
        )
    assert (outside / "mod.py").read_bytes() == b"a\nb\n" != shutil_copy


@pytest.mark.skipif(os.name != "nt", reason="the hold is a Windows share mode")
def test_the_chain_cannot_be_swapped_while_an_apply_holds_it(tmp_path, monkeypatch):
    """The race itself: a writer tries to move the directory away (the first
    step of swapping in a junction) while the edit is between its checks
    and its write.  The hold refuses the move; the edit lands in place."""
    root, _outside = _tree(tmp_path)
    prepared = semantic_edit.prepare_line_target(
        root, path="src/pkg/mod.py", start_line=1, end_line=1,
        allowed_writes=["src/pkg/mod.py"],
    )
    attempts: list[str] = []
    real_apply = semantic_edit.apply_line_ranges

    def _race(text, ranges):
        try:
            os.rename(root / "src" / "pkg", root / "src" / "moved")
            attempts.append("moved")
        except PermissionError as exc:
            attempts.append(f"refused:{exc.winerror}")
        return real_apply(text, ranges)

    monkeypatch.setattr(semantic_edit, "apply_line_ranges", _race)
    semantic_edit_applier.replace_prepared_range(
        root, prepared, "changed\n", allowed_writes=["src/pkg/mod.py"]
    )
    assert attempts == ["refused:32"]  # ERROR_SHARING_VIOLATION
    assert (root / "src" / "pkg" / "mod.py").read_text(encoding="utf-8") == "changed\nb\n"


# -- lines are numbered on ``\n`` only (NF-2026-01077) -------------------------
# ``str.splitlines`` also breaks on a bare CR, \v, \f, \x1c-\x1e, U+0085, U+2028
# and U+2029, so a range counted the way Source Graph, git and editors count it
# selected -- and replaced -- the wrong fragment of a file holding one of them.


@pytest.mark.parametrize(
    "char",
    [
        "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85",
        "\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}",
    ],
    ids=repr,
)
def test_a_range_replaces_only_the_lf_numbered_line(tmp_path, char):
    root = _repo(tmp_path, f"one\ntwo{char}2\nthree\nfour\n")

    target = _prepare(root, 3, 3)
    assert target.fragment == "three\n"
    semantic_edit_applier.replace_prepared_range(
        root, target, "THREE", allowed_writes=["x.py"]
    )
    # Line 3 changed; the line holding the character is intact, byte for byte.
    assert (root / "x.py").read_bytes() == f"one\ntwo{char}2\nTHREE\nfour\n".encode("utf-8")

    # The line holding the character is one line: replaced whole, no stray tail.
    target = _prepare(root, 2, 2)
    assert target.fragment == f"two{char}2\n"
    semantic_edit_applier.replace_prepared_range(
        root, target, "TWO", allowed_writes=["x.py"]
    )
    assert (root / "x.py").read_bytes() == b"one\nTWO\nTHREE\nfour\n"


# -- a junction is refused from lstat, before resolve() runs (NF-2026-01077) ----
# ``resolve(strict=True)`` cannot traverse a directory junction in the
# AppContainer lane and reports the target missing rather than a link, so the
# refusal has to come from the per-component lstat check.  This proves it on every
# OS: ``is_junction`` says ``root/src/pkg`` is one, and any ``resolve`` at or under
# it fails the test.  ``Path.is_junction`` is a Python 3.12 API and pyproject.toml
# declares ``requires-python >=3.12``, so the guard carries no fallback branch.


def test_a_junction_is_refused_before_resolve_can_traverse_it(tmp_path, monkeypatch):
    root, _outside = _tree(tmp_path)
    root = root.resolve()
    junction = root / "src" / "pkg"
    real_is_junction = Path.is_junction
    real_resolve = Path.resolve

    def is_junction(self):
        return self == junction or real_is_junction(self)

    def resolve(self, *args, **kwargs):
        if self == junction or junction in self.parents:
            raise AssertionError(f"resolve() reached {self} before the junction was refused")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_junction", is_junction)
    monkeypatch.setattr(Path, "resolve", resolve)

    expected = "semantic_edit_symlink_forbidden:src/pkg/mod.py"
    with pytest.raises(semantic_edit.SemanticEditError) as resolved:
        semantic_edit.resolve_existing_file(root, "src/pkg/mod.py")
    assert str(resolved.value) == expected
    with pytest.raises(semantic_edit.SemanticEditError) as prepared:
        semantic_edit.prepare_line_target(
            root, path="src/pkg/mod.py", start_line=1, end_line=1,
            allowed_writes=["src/pkg/mod.py"],
        )
    assert str(prepared.value) == expected


# -- NF-2026-01541: refusals carry their detail; escape opt-in; anchors -----


def _run_manager_cli(root: Path, *cli_args: str, new_text: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), "--repo", str(root), "--path", "x.py", *cli_args],
        input=new_text, capture_output=True, text=True,
    )


def test_cli_edge_drop_refusal_prints_detail_and_leaves_the_file(tmp_path):
    root = _repo(tmp_path)
    before = (root / "x.py").read_bytes()
    result = _run_manager_cli(root, "--start", "2", "--end", "3", new_text="three\n")
    assert result.returncode == 1
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert payload["reason"].startswith("semantic_edit_range_edge_dropped:0")
    assert payload["dropped_lines"]
    assert (root / "x.py").read_bytes() == before


def test_cli_escape_change_refused_without_flag_and_applied_with_flag(tmp_path):
    root = _repo(tmp_path, 'one\nx = "a\\b"\nthree\nfour\nfive\n')
    before = (root / "x.py").read_bytes()
    refused = _run_manager_cli(root, "--start", "2", "--end", "2", new_text='x = "a\\\\b"\n')
    assert refused.returncode == 1
    assert json.loads(refused.stderr)["reason"].startswith("semantic_edit_escape_level_changed")
    assert (root / "x.py").read_bytes() == before

    applied = _run_manager_cli(
        root, "--start", "2", "--end", "2", "--allow-escape-level-change",
        new_text='x = "a\\\\b"\n',
    )
    assert applied.returncode == 0, applied.stderr
    assert json.loads(applied.stdout)["ok"] is True
    assert (root / "x.py").read_bytes() == b'one\nx = "a\\\\b"\nthree\nfour\nfive\n'


def test_cli_anchors_relocate_a_shifted_range(tmp_path):
    root = _repo(tmp_path, "zero\none\ntwo\nthree\nfour\nfive\nsix\n")
    result = _run_manager_cli(
        root, "--start", "1", "--end", "2",
        "--expected-first-line", "two", "--expected-last-line", "three",
        new_text="TWO\nTHREE\n",
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["ok"] is True
    assert (receipt["start_line"], receipt["end_line"]) == (3, 4)
    assert receipt["anchor_relocated_from"] == {"start_line": 1, "end_line": 2}
    assert (root / "x.py").read_text(encoding="utf-8") == "zero\none\nTWO\nTHREE\nfour\nfive\nsix\n"


def test_cli_mismatching_anchor_is_refused_and_leaves_the_file(tmp_path):
    root = _repo(tmp_path)
    before = (root / "x.py").read_bytes()
    result = _run_manager_cli(
        root, "--start", "2", "--end", "3",
        "--expected-first-line", "nope", "--expected-last-line", "nope",
        new_text="TWO\nTHREE\n",
    )
    assert result.returncode == 1
    assert json.loads(result.stderr)["reason"].startswith("semantic_edit_anchor_mismatch")
    assert (root / "x.py").read_bytes() == before
