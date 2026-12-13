"""NF-2026-02528: immutable_inputs_amendment / host_commands_amendment on reject_review.

A renamed input stranded a launched card (``workspace_required_input_missing``
from ``_exact_required_card_inputs``) and moving a build to the host lane needed
a new card. ``reject_review`` now REPLACES ``immutable_inputs`` with a new full
list of existing repo files and APPENDS ``host_commands`` through the host-spec
parser -- pending-only, validated before the write gate, audited per field.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from aiworkhub import core, task_store, task_templates, worker_workspace
from aiworkhub import host_validation_stage as hvs
from aiworkhub.review_orchestrator import contract_identity_digest

# One definition of each fixture/helper: the read_first amendment harness owns the
# review-ready card, the host stage harness owns the staged accept.
from test_host_validation_stage_nf02240 import (  # noqa: F401  (staged_accept is a fixture)
    EVIDENCE,
    REQUEST,
    TASK,
    _poll,
    _stage_result_file,
    staged_accept,
)
from test_reject_review_read_first_amendment_nf01440 import (  # noqa: F401  (repo is a fixture)
    _MANAGER,
    _REVIEW_REQUEST_ID,
    _TOPIC,
    _must_not_run,
    _review_ready_task,
    _row_snapshot,
    repo,
)

_GIT_CHECK = ["git", "diff", "--check"]
_GIT_STATUS = ["git", "status", "--short"]


def _reject_events(root, task_id: str) -> list[dict]:
    readiness = task_store.storage_readiness(root)
    conn = sqlite3.connect(readiness.canonical_db)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event='reject_review'",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


def _assert_history_entry(entry: dict) -> None:
    assert entry["actor"] == _MANAGER
    assert entry["request_id"] == _REVIEW_REQUEST_ID
    assert datetime.fromisoformat(entry["at"]).utcoffset() == timedelta(0)


# ----------------------------------------------------------- immutable_inputs


def test_a_renamed_input_is_unwinnable_before_and_passes_the_workspace_check_after(
    monkeypatch, repo
):
    task_id = "NF02528_RENAME"
    _review_ready_task(
        monkeypatch, repo, task_id, {"immutable_inputs": ["src/old_name.py", "docs_dir/notes.md"]}
    )
    with pytest.raises(worker_workspace.WorkspaceError, match="workspace_required_input_missing"):
        worker_workspace._exact_required_card_inputs(repo, task_store.get_task(repo, task_id), ())

    result = core.reject_review(
        task_id,
        "input renamed",
        topic=_TOPIC,
        immutable_inputs_amendment=["src/exists.py", "docs_dir/notes.md", "src/exists.py"],
    )

    assert result["ok"] is True, result
    assert result["immutable_inputs_amendment_applied"] == ["src/exists.py", "docs_dir/notes.md"]
    card = task_store.get_task(repo, task_id)
    assert (card["status"], card["worker_status"]) == ("pending", "unclaimed")
    assert card["immutable_inputs"] == ["src/exists.py", "docs_dir/notes.md"]
    (entry,) = card["immutable_inputs_amendments"]
    assert entry["previous"] == ["src/old_name.py", "docs_dir/notes.md"]
    assert entry["new"] == ["src/exists.py", "docs_dir/notes.md"]
    _assert_history_entry(entry)
    assert worker_workspace._exact_required_card_inputs(repo, card, ()) == (
        "docs_dir/notes.md",
        "src/exists.py",
    )
    assert "host_commands_amendment_applied" not in result


def test_a_validation_only_reject_carries_the_amendment_and_keeps_the_replay_lineage(
    monkeypatch, repo
):
    task_id = "NF02528_VALIDATION_ONLY"
    _review_ready_task(monkeypatch, repo, task_id, {"immutable_inputs": ["src/old_name.py"]})
    lineage_before = contract_identity_digest(task_store.get_task(repo, task_id))

    result = core.reject_review(
        task_id,
        "replay after the rename",
        topic=_TOPIC,
        validation_only=True,
        immutable_inputs_amendment=["src/exists.py"],
        host_commands_amendment=[_GIT_STATUS],
    )

    assert result["ok"] is True, result
    assert result["immutable_inputs_amendment_applied"] == ["src/exists.py"]
    assert result["host_commands_amendment_applied"] == [_GIT_STATUS]
    card = task_store.get_task(repo, task_id)
    # The replay's lineage/authorization seal the review contract identity and
    # the changed-path hashes; neither covers inputs or host commands.
    assert contract_identity_digest(card) == lineage_before != ""
    assert worker_workspace._exact_required_card_inputs(repo, card, ()) == ("src/exists.py",)
    assert hvs.parse_host_spec(card).commands == (tuple(_GIT_STATUS),)
    (event,) = _reject_events(repo, task_id)
    assert event["validation_only"] is True


def test_an_unchanged_list_writes_no_history_and_reports_nothing(monkeypatch, repo):
    task_id = "NF02528_SAME"
    _review_ready_task(monkeypatch, repo, task_id, {"immutable_inputs": ["src/exists.py"]})

    result = core.reject_review(
        task_id, "same", topic=_TOPIC, immutable_inputs_amendment=[" src/exists.py "]
    )

    assert result["ok"] is True, result
    assert "immutable_inputs_amendment_applied" not in result
    card = task_store.get_task(repo, task_id)
    assert card["immutable_inputs"] == ["src/exists.py"]
    assert "immutable_inputs_amendments" not in card


def test_apply_immutable_inputs_amendment_replaces_and_bounds():
    card = {"immutable_inputs": ["a.py"]}
    assert task_store.apply_immutable_inputs_amendment(card, [], actor="m", request_id="r") == []
    assert card == {"immutable_inputs": ["a.py"]}
    too_many = [f"src/f{i}.py" for i in range(task_templates.MAX_PATHS_PER_FIELD + 1)]
    with pytest.raises(ValueError, match="immutable_inputs_amendment_exceeds_limit"):
        task_store.apply_immutable_inputs_amendment(card, too_many, actor="m", request_id="r")
    assert card == {"immutable_inputs": ["a.py"]}

    applied = task_store.apply_immutable_inputs_amendment(
        card, ["b.py", "b.py", "c.py"], actor="m", request_id="r"
    )

    assert applied == card["immutable_inputs"] == ["b.py", "c.py"]
    (entry,) = card["immutable_inputs_amendments"]
    assert (entry["previous"], entry["new"]) == (["a.py"], ["b.py", "c.py"])


@pytest.mark.parametrize(
    "bad_entry",
    [
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:win.ini",
        "../outside.py",
        "src/../../outside.py",
        "..\\outside.py",
        ".git/config",
        ".GIT/config",
        "./.git/HEAD",
        ".aiworkhub/runtime/state.json",
        ".aiworkhub/runtime",
        "src/missing.py",
        "src",
        "src/exists\x00.py",
        "src/exists.py::$DATA",
    ],
)
def test_an_invalid_input_entry_is_refused_naming_it_and_the_card_is_unchanged(
    monkeypatch, repo, bad_entry
):
    task_id = "NF02528_INPUT_INVALID"
    _review_ready_task(monkeypatch, repo, task_id, {"immutable_inputs": ["src/exists.py"]})
    before = _row_snapshot(repo, task_id)

    result = core.reject_review(
        task_id,
        "bad",
        topic=_TOPIC,
        immutable_inputs_amendment=["docs_dir/notes.md", bad_entry],
    )

    assert result["ok"] is False
    assert result["stderr"] == "immutable_inputs_amendment_invalid"
    assert result["immutable_inputs_entry"] == bad_entry[:240]
    assert _row_snapshot(repo, task_id) == before


def test_more_inputs_than_the_per_call_bound_are_refused(monkeypatch, repo):
    task_id = "NF02528_INPUT_TOO_MANY"
    _review_ready_task(monkeypatch, repo, task_id, {"immutable_inputs": []})
    before = _row_snapshot(repo, task_id)

    result = core.reject_review(
        task_id, "many", topic=_TOPIC, immutable_inputs_amendment=["src/exists.py"] * 129
    )

    assert result["ok"] is False
    assert result["stderr"] == "immutable_inputs_amendment_invalid"
    assert _row_snapshot(repo, task_id) == before


# -------------------------------------------------------------- host_commands


def test_host_commands_are_appended_deduped_and_recorded(monkeypatch, repo):
    task_id = "NF02528_HOST"
    _review_ready_task(monkeypatch, repo, task_id, {"host_commands": [_GIT_CHECK]})

    result = core.reject_review(
        task_id,
        "build on the host lane",
        topic=_TOPIC,
        host_commands_amendment=[_GIT_CHECK, _GIT_STATUS, _GIT_STATUS],
    )

    assert result["ok"] is True, result
    assert result["host_commands_amendment_applied"] == [_GIT_STATUS]
    card = task_store.get_task(repo, task_id)
    assert card["host_commands"] == [_GIT_CHECK, _GIT_STATUS]
    assert "host_sweep" not in card
    (entry,) = card["host_commands_amendments"]
    assert (entry["previous"], entry["commands"]) == ([_GIT_CHECK], [_GIT_STATUS])
    _assert_history_entry(entry)
    assert hvs.parse_host_spec(card).commands == (tuple(_GIT_CHECK), tuple(_GIT_STATUS))
    assert "immutable_inputs_amendment_applied" not in result


def test_host_commands_on_a_card_without_any_opt_it_into_the_host_stage(monkeypatch, repo):
    task_id = "NF02528_HOST_NEW"
    _review_ready_task(monkeypatch, repo, task_id, {})

    result = core.reject_review(
        task_id, "host lane", topic=_TOPIC, host_commands_amendment=[_GIT_CHECK]
    )

    assert result["ok"] is True, result
    card = task_store.get_task(repo, task_id)
    assert hvs.card_requests_host_stage(card)
    assert card["host_commands_amendments"][0]["previous"] == []


def test_only_duplicate_host_commands_report_nothing(monkeypatch, repo):
    task_id = "NF02528_HOST_DUP"
    _review_ready_task(monkeypatch, repo, task_id, {"host_commands": [_GIT_CHECK]})

    result = core.reject_review(task_id, "dup", topic=_TOPIC, host_commands_amendment=[_GIT_CHECK])

    assert result["ok"] is True, result
    assert "host_commands_amendment_applied" not in result
    assert "host_commands_amendments" not in task_store.get_task(repo, task_id)


_SEVENTEEN = [["git", "diff", "--check", f"src/f{i}.py"] for i in range(hvs.MAX_HOST_COMMANDS + 1)]


@pytest.mark.parametrize(
    ("existing", "amendment", "reason"),
    [
        ([], [["git", "diff", "|", "cat"]], "host_command_invalid:0:shell_operator:|"),
        ([], [["git", "status", "&&", "git", "diff"]], "host_command_invalid:0:shell_operator:&&"),
        ([], [[]], "host_command_invalid:0:argv"),
        ([], ["git status"], "host_command_invalid:0:argv"),
        ([], [["git"] * (hvs.MAX_ARGV_TOKENS + 1)], "host_command_invalid:0:argv"),
        ([], [["git", "x" * (hvs.MAX_TOKEN_CHARS + 1)]], "host_command_invalid:0:argv"),
        ([], _SEVENTEEN, f"host_commands_invalid:list_of_at_most_{hvs.MAX_HOST_COMMANDS}"),
        (
            _SEVENTEEN[: hvs.MAX_HOST_COMMANDS],
            [_GIT_STATUS],
            f"host_commands_invalid:list_of_at_most_{hvs.MAX_HOST_COMMANDS}",
        ),
    ],
    ids=["pipe", "and", "empty_argv", "string", "too_many_tokens", "token_too_long", "too_many", "merged_too_many"],
)
def test_an_invalid_host_command_is_refused_with_the_parser_reason_and_the_card_is_unchanged(
    monkeypatch, repo, existing, amendment, reason
):
    task_id = "NF02528_HOST_INVALID"
    _review_ready_task(
        monkeypatch, repo, task_id, {"host_commands": existing} if existing else {}
    )
    before = _row_snapshot(repo, task_id)

    result = core.reject_review(task_id, "bad", topic=_TOPIC, host_commands_amendment=amendment)

    assert result["ok"] is False
    assert result["stderr"].startswith("host_commands_amendment_invalid:" + reason), result
    assert result["host_commands_reason"].startswith(reason)
    assert _row_snapshot(repo, task_id) == before


# ------------------------------------------------------------ shared refusals


@pytest.mark.parametrize("disposition", ["blocked", "archived", "superseded"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("immutable_inputs", ["src/exists.py"]), ("host_commands", [_GIT_CHECK])],
)
def test_either_amendment_requires_the_pending_disposition(
    monkeypatch, repo, disposition, field, value
):
    task_id = f"NF02528_NOT_PENDING_{field.upper()}_{disposition.upper()}"
    _review_ready_task(monkeypatch, repo, task_id, {})
    monkeypatch.setattr(core, "_verified_manager_actor", _must_not_run)
    monkeypatch.setattr(core, "_canonical_write_gate", _must_not_run)
    before = _row_snapshot(repo, task_id)

    result = core.reject_review(
        task_id, "park it", topic=_TOPIC, to=disposition, **{f"{field}_amendment": value}
    )

    assert result["ok"] is False
    assert result["stderr"] == f"{field}_amendment_requires_pending"
    assert _row_snapshot(repo, task_id) == before


@pytest.mark.parametrize("empty", [None, []])
def test_without_the_new_arguments_results_and_cards_are_unchanged(monkeypatch, repo, empty):
    task_id = "NF02528_NONE"
    _review_ready_task(
        monkeypatch,
        repo,
        task_id,
        {"immutable_inputs": ["src/exists.py"], "host_commands": [_GIT_CHECK]},
    )

    result = core.reject_review(
        task_id,
        "plain rework",
        topic=_TOPIC,
        immutable_inputs_amendment=empty,
        host_commands_amendment=empty,
    )

    assert result["ok"] is True, result
    assert not {key for key in result if "immutable_inputs" in key or "host_commands" in key}
    card = task_store.get_task(repo, task_id)
    assert card["immutable_inputs"] == ["src/exists.py"]
    assert card["host_commands"] == [_GIT_CHECK]
    assert "immutable_inputs_amendments" not in card
    assert "host_commands_amendments" not in card


# ------------------------------------------------------- host stage on accept


def test_accept_runs_the_amended_host_command_and_refuses_until_the_stage_passed(
    tmp_path, staged_accept
):
    stage, workspace = staged_accept
    card = {"task_id": TASK}
    assert not hvs.card_requests_host_stage(card)
    applied = task_store.apply_host_commands_amendment(
        card, [_GIT_CHECK], actor=_MANAGER, request_id=REQUEST
    )
    assert applied == [_GIT_CHECK]

    assert hvs.accept_step(tmp_path, card, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    assert _poll(lambda: len(stage.calls) == 1)
    assert stage.calls[0]["spec"].commands == (tuple(_GIT_CHECK),)
    # While the stage runs every accept refuses the same way and starts nothing.
    assert hvs.accept_step(tmp_path, card, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    assert len(stage.calls) == 1


@pytest.mark.parametrize(
    ("state", "expected"), [("failed", "host_validation_stage_failed"), ("passed", "")]
)
def test_accept_takes_only_a_passed_stage_result_for_the_amended_card(
    tmp_path, staged_accept, state, expected
):
    stage, workspace = staged_accept
    card = {"task_id": TASK}
    task_store.apply_host_commands_amendment(card, [_GIT_CHECK], actor=_MANAGER, request_id=REQUEST)
    _stage_result_file(
        tmp_path,
        {
            "request_id": REQUEST,
            "state": state,
            hvs.DIGEST_FIELD: hvs.implementation_digest(),
            hvs.BASE_DIGEST_FIELD: hvs.card_canonical_base_digest(tmp_path, card),
        },
    )

    assert hvs.accept_step(tmp_path, card, REQUEST, TASK, workspace, EVIDENCE) == expected
    assert stage.calls == []


# ------------------------------------------------------------------ MCP tool


def test_server_forwards_each_amendment_only_when_non_empty(monkeypatch):
    server = pytest.importorskip("aiworkhub.server")
    core_parameters = inspect.signature(core.reject_review).parameters
    calls: list[dict] = []

    def fake_reject_review(**kwargs):
        calls.append(kwargs)
        return {"ok": False, "returncode": 126, "command": [], "stdout": "", "stderr": "stub"}

    monkeypatch.setattr(core, "reject_review", fake_reject_review)

    server.aiworkhub_task_reject_review("T1", "reason")
    server.aiworkhub_task_reject_review(
        "T1", "reason", immutable_inputs_amendment=[], host_commands_amendment=[]
    )
    server.aiworkhub_task_reject_review(
        "T1",
        "reason",
        immutable_inputs_amendment=["src/new.py"],
        host_commands_amendment=[_GIT_CHECK],
    )

    base = {"task_id": "T1", "reason": "reason", "to": "pending"}
    assert calls == [
        base,
        base,
        {**base, "immutable_inputs_amendment": ["src/new.py"], "host_commands_amendment": [_GIT_CHECK]},
    ]
    doc = inspect.getdoc(server.aiworkhub_task_reject_review) or ""
    for name in ("immutable_inputs_amendment", "host_commands_amendment"):
        assert f"{name}:" in doc, name
        assert name in inspect.signature(server.aiworkhub_task_reject_review).parameters
        assert name in core_parameters, name


def test_reject_review_schema_is_the_refrozen_stdio_fingerprint():
    pytest.importorskip("mcp")
    from mcp_stdio_client_smoke import FROZEN_SCHEMA_FINGERPRINTS, _canon_fp

    from aiworkhub import server

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(server.MCP_SURFACE_ENV, raising=False)
        tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    schema = json.loads(json.dumps(tools["aiworkhub_task_reject_review"].inputSchema))
    for name in ("immutable_inputs_amendment", "host_commands_amendment"):
        assert name in schema["properties"], name
    fingerprint = _canon_fp(schema)
    assert fingerprint == FROZEN_SCHEMA_FINGERPRINTS["aiworkhub_task_reject_review"], fingerprint
