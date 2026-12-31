"""NF-2026-03406: a bodygrep name prefix is scanned, a refusal names the nearest real paths,
a bodygrep cursor survives a changed budget, and source_graph.py keeps its line ceiling.
"""

from __future__ import annotations

import itertools
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub import source_graph_target_suggest as suggest  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402
from source_graph_content_helpers import content_payload  # noqa: E402

LITERAL = "nf03406_prefix_needle"
_BUDGET = w.MIN_BUDGET
_AUDIT_FILES = [f"tests/test_audit_{index}.py" for index in range(6)]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def prefix_repo(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("nf03406_prefix") / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="nf03406_prefix")
    for index, rel in enumerate(_AUDIT_FILES):
        _write(repo / rel, f"VALUE_{index} = '{LITERAL}'\n" * 3)
    _write(repo / "tests" / "test_other.py", f"OTHER = '{LITERAL}'\n")
    _write(repo / "src" / "aiworkhub" / "process_launcher.py", f"P = '{LITERAL}'\n")
    _write(repo / "src" / "aiworkhub" / "process_launcher_helpers.py", f"Q = '{LITERAL}'\n")
    sg.build_index(repo, incremental=False)
    return repo


@pytest.fixture
def ctx_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A worker context for any repository (mirrors the NF-2026-03170 fixture)."""

    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)

    def build(repo: Path):
        w._source_graph_cache_clear()
        runtime = w.generate_worker_mcp_runtime(
            home=tmp_path / "home", request_id="req_nf03406", task_id="TASK_NF03406",
            runner="claude_nf03406", topic="task_mcp", repo=repo,
            authority_repo=repo, source_graph_targets=[],
            session_topic="NF-2026-03406 target suggestions",
            package_import_root=w.resolve_host_package_import_root(),
        )
        return w.WorkerToolContext(
            task_id="TASK_NF03406", runner="claude_nf03406", topic="task_mcp",
            request_id="req_nf03406", repo=repo,
            authority_repo=repo, source_graph_targets=(),
            session_topic="NF-2026-03406 target suggestions",
            audit_ledger_path=runtime.audit_ledger_path,
            audit_hmac_key_path=runtime.audit_hmac_key_path,
        )

    return build


def _rows(page: dict) -> list[tuple[str, int]]:
    return [(m["file_path"], m["line_start"]) for m in page["matches"]]


def _walk_mixed(repo: Path, target: str, budgets: list[int]) -> list[tuple[str, int]]:
    """Every row of one scan, resuming each page with the next budget in ``budgets``."""

    rows: list[tuple[str, int]] = []
    cursor = None
    for budget in itertools.islice(itertools.cycle(budgets), 60):
        page = sg.bodygrep_query(repo, LITERAL, budget, target=target, cursor=cursor)
        rows.extend(_rows(page))
        cursor = page.get("next_cursor")
        if not cursor:
            return rows
    raise AssertionError("the scan did not finish")


# -- (1) a bare name prefix is scanned ---------------------------------------------------


def test_prefix_target_scans_exactly_the_indexed_files_under_it(prefix_repo):
    page = sg.bodygrep_query(prefix_repo, LITERAL, 64, target="tests/test_audit_")

    assert {path for path, _ in _rows(page)} == set(_AUDIT_FILES)
    assert page["target_match"] == "name_prefix"


def test_extensionless_module_prefix_matches_every_indexed_file_it_starts(prefix_repo):
    page = sg.bodygrep_query(prefix_repo, LITERAL, 64, target="src/aiworkhub/process_launcher")

    assert {path for path, _ in _rows(page)} == {
        "src/aiworkhub/process_launcher.py",
        "src/aiworkhub/process_launcher_helpers.py",
    }
    assert page["target_match"] == "name_prefix"


def test_an_exact_file_keeps_winning_and_its_reply_has_no_prefix_marker(prefix_repo):
    page = sg.bodygrep_query(prefix_repo, LITERAL, 64, target="tests/test_other.py")

    assert {path for path, _ in _rows(page)} == {"tests/test_other.py"}
    assert "target_match" not in page


def test_a_prefix_scan_reaches_the_tool_reply_without_a_scope_filter(ctx_for, prefix_repo):
    ctx = ctx_for(prefix_repo)
    seen: set[str] = set()
    cursor = None
    for _ in range(60):
        reply = w.source_graph_query(
            ctx, mode="bodygrep", query=LITERAL, budget=_BUDGET,
            target="tests/test_audit_", cursor=cursor,
        )
        assert reply["ok"] is True
        seen |= {path for path, _ in _rows(content_payload(reply))}
        cursor = reply.get("next_cursor")
        if not cursor:
            break
    assert seen == set(_AUDIT_FILES)


def test_a_prefix_scan_shows_the_workers_own_edit_of_a_matching_file(ctx_for, prefix_repo, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    bootstrap_repository(workspace, repo_name="nf03406_live")
    edited = _AUDIT_FILES[2]
    _write(workspace / edited, "EDITED = 'nf03406_live_edit'\n")
    ctx = replace(ctx_for(prefix_repo), repo=workspace, allowed_writes=(edited,))

    reply = w.source_graph_query(
        ctx, mode="bodygrep", query="nf03406_live_edit", budget=_BUDGET,
        target="tests/test_audit_",
    )

    assert reply["ok"] is True, reply
    assert {path for path, _ in _rows(content_payload(reply))} == {edited}


# -- (2) a refusal names the nearest real paths -------------------------------------------


def test_a_target_matching_nothing_keeps_its_refusal_and_names_the_nearest_paths(
    ctx_for, prefix_repo,
):
    reply = w.source_graph_query(
        ctx_for(prefix_repo), mode="bodygrep", query=LITERAL, budget=_BUDGET,
        target="tests/test_audit_9.py",
    )

    assert reply["ok"] is False
    assert reply["reason"] == "target_not_found:tests/test_audit_9.py"
    assert reply["nearest_paths"][0] in _AUDIT_FILES


def test_nearest_paths_prefers_the_same_file_name_and_never_raises(prefix_repo, tmp_path):
    assert suggest.nearest_paths(prefix_repo, "docs/test_audit_0.py")[0] == _AUDIT_FILES[0]
    assert suggest.nearest_paths(prefix_repo, "zz_no_such_name_qq.bin") == []
    assert suggest.nearest_paths(prefix_repo, "") == []
    assert suggest.nearest_paths(tmp_path / "not_a_repo", "x.py") == []


def test_a_denied_path_is_never_named(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="nf03406_deny")
    config = sg.ensure_ignore_config(repo)
    policy = json.loads(config.read_text(encoding="utf-8"))
    policy["deny_read"] = ["secrets/token_audit.py"]
    config.write_text(json.dumps(policy), encoding="utf-8")
    _write(repo / "secrets" / "token_audit.py", "SECRET = 1\n")
    _write(repo / "src" / "token_audit.py", "PUBLIC = 2\n")
    sg.build_index(repo, incremental=False)

    named = suggest.nearest_paths(repo, "other/token_audit.py")

    assert "secrets/token_audit.py" not in named
    assert "src/token_audit.py" in named


# -- (3) a lines window names total_lines or nearest_paths -------------------------------


def test_a_lines_window_past_the_end_names_the_total_lines(ctx_for, prefix_repo):
    reply = w.source_graph_query(
        ctx_for(prefix_repo), mode="lines", query="50-60",
        target="tests/test_audit_0.py",
    )

    assert reply["ok"] is False
    assert reply["reason"] == "lines_window_unavailable"
    assert reply["total_lines"] == 3
    assert reply["requested_target"] == "tests/test_audit_0.py"


# -- (4) a bodygrep cursor survives a changed budget -------------------------------------


def test_a_cursor_resumes_with_another_budget_without_losing_or_repeating_a_line(prefix_repo):
    full = _walk_mixed(prefix_repo, "tests/test_audit_", [64])
    mixed = _walk_mixed(prefix_repo, "tests/test_audit_", [4, 9, 2, 7])

    assert len(full) == len(_AUDIT_FILES) * 3
    assert sorted(mixed) == sorted(full)
    assert len(set(mixed)) == len(mixed)


def test_a_cursor_from_another_query_or_target_is_still_invalid(prefix_repo):
    cursor = sg.bodygrep_query(prefix_repo, LITERAL, 4, target="tests/test_audit_")["next_cursor"]
    assert cursor

    for query, target in ((LITERAL + "_other", "tests/test_audit_"), (LITERAL, "tests")):
        with pytest.raises(sg.SourceGraphError) as raised:
            sg.bodygrep_query(prefix_repo, query, 4, target=target, cursor=cursor)
        assert str(raised.value) == "invalid_cursor"


# -- (5) the engine module keeps its line ceiling ---------------------------------------


def test_source_graph_module_stays_under_its_line_ceiling():
    lines = Path(sg.__file__).read_text(encoding="utf-8").splitlines()

    assert len(lines) <= 12999
