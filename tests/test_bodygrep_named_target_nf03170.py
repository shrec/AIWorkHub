"""NF-2026-03170: bodygrep over a NAMED excluded target, the invalid_cursor hint, files_only.

* A target the ignore policy keeps out of the index is searched from disk when the caller
  names it (same caps, cursor, regex rules and reply shape); the repository-wide scan is
  unchanged.  Private state, paths outside the repository and links leaving it stay refused.
* ``invalid_cursor`` keeps its exact token and gains a ``hint`` in the tool reply.
* ``files_only`` answers one ``{file, matches}`` row per file, pages with the same cursor
  rules, and is refused for every other mode.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from collections import Counter
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402
from source_graph_content_helpers import content_payload  # noqa: E402

LITERAL = "nf03170_needle_literal"
# The tool clamps every page to MIN_BUDGET matches: size the data from it, not a guess.
_BUDGET = w.MIN_BUDGET
_A_LINES, _B_LINES, _C_LINES = 12, 5, 3
_TOTAL = _A_LINES + _B_LINES + _C_LINES


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _lines(count: int) -> str:
    return "".join(f"row {index} {LITERAL}\n" for index in range(count))


@pytest.fixture(scope="module")
def named_repo(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("bodygrep_named_nf03170")
    repo = base / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bodygrep_named_nf03170")
    _write(repo / "src" / "live.py", f"MARK = '{LITERAL}'\n")
    # Excluded suffixes (.txt, .log): on disk under a folder the index never holds.
    _write(repo / "archive" / "a.txt", _lines(_A_LINES))
    _write(repo / "archive" / "sub" / "b.txt", _lines(_B_LINES))
    _write(repo / "archive" / "c.log", _lines(_C_LINES))
    # Not UTF-8: skipped exactly as in the normal scan, never counted.
    (repo / "archive" / "blob.txt").write_bytes(LITERAL.encode() + b"\n\xff\xfe\x00\n")
    # Runtime state and credentials, and a file outside the repository.
    _write(repo / ".aiworkhub" / "vault" / "secret.txt", f"{LITERAL}\n")
    _write(repo / ".env.d" / "key.txt", f"{LITERAL}\n")
    _write(base / "outside" / "secret.txt", f"{LITERAL}\n")
    sg.build_index(repo, incremental=False)
    return repo


@pytest.fixture
def ctx_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A worker context factory for any repository (one definition for every fixture)."""

    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)

    def build(repo: Path):
        w._source_graph_cache_clear()
        runtime = w.generate_worker_mcp_runtime(
            home=tmp_path / "home", request_id="req_nf03170", task_id="TASK_NF03170",
            runner="claude_nf03170", topic="task_mcp", repo=repo,
            authority_repo=repo, source_graph_targets=[],
            session_topic="NF-2026-03170 bodygrep named target",
            package_import_root=w.resolve_host_package_import_root(),
        )
        return w.WorkerToolContext(
            task_id="TASK_NF03170", runner="claude_nf03170", topic="task_mcp",
            request_id="req_nf03170", repo=repo,
            authority_repo=repo, source_graph_targets=(),
            session_topic="NF-2026-03170 bodygrep named target",
            audit_ledger_path=runtime.audit_ledger_path,
            audit_hmac_key_path=runtime.audit_hmac_key_path,
        )

    return build


@pytest.fixture
def ctx(named_repo: Path, ctx_for):
    return ctx_for(named_repo)


def _query(
    ctx, cursor: str | None = None, *, query: str = LITERAL, target: str | None = "archive",
    budget: int = _BUDGET, files_only: bool = False,
) -> dict:
    return w.source_graph_query(
        ctx, mode="bodygrep", query=query, budget=budget, target=target, cursor=cursor,
        files_only=files_only,
    )


def _walk(ctx, **kwargs) -> list[dict]:
    """Every page of one query, following next_cursor until the scan completes."""

    replies: list[dict] = []
    cursor: str | None = None
    for _ in range(60):
        reply = _query(ctx, cursor, **kwargs)
        assert reply["ok"] is True, reply
        replies.append(reply)
        cursor = reply.get("next_cursor")
        if not cursor:
            return replies
    raise AssertionError("the walk did not page to completion")


def _rows(replies: list[dict]) -> list[tuple[str, int]]:
    return [
        (row["file_path"], row["line_start"])
        for reply in replies for row in content_payload(reply)["matches"]
    ]


def _engine_refuses(repo: Path, target: str) -> None:
    try:
        page = sg.bodygrep_query(repo, LITERAL, target=target)
    except sg.SourceGraphError:
        return
    assert page["matches"] == []
    assert page["files_scanned"] == 0
    assert page["result_state"] == "unsupported_target"


# -- (1) a named excluded target is searched -------------------------------------------


def test_named_excluded_folder_is_searched_with_a_working_cursor(ctx):
    replies = _walk(ctx)

    assert len(replies) > 1  # the cursor really paged
    rows = _rows(replies)
    assert len(rows) == len(set(rows)) == _TOTAL
    assert {path for path, _ in rows} == {"archive/a.txt", "archive/sub/b.txt", "archive/c.log"}
    assert sorted(line for path, line in rows if path == "archive/a.txt") == list(
        range(1, _A_LINES + 1)
    )
    assert content_payload(replies[0])["target_scope"] == "not_indexed"


def test_named_excluded_file_is_searched_and_the_repo_wide_scan_is_unchanged(ctx, named_repo):
    page = sg.bodygrep_query(named_repo, LITERAL, 64, target="archive/a.txt")
    assert page["target_scope"] == "not_indexed"
    assert page["result_state"] == "complete"
    assert [m["line_start"] for m in page["matches"]] == list(range(1, _A_LINES + 1))

    unscoped = _query(ctx, target=None)
    assert {path for path, _ in _rows([unscoped])} == {"src/live.py"}
    assert "target_scope" not in content_payload(unscoped)


def test_named_target_honours_regex_and_skips_undecodable_files(named_repo):
    page = sg.bodygrep_query(named_repo, r"re:nf03170_needle_\w+", 64, target="archive/c.log")
    assert page["match_kind"] == "regex"
    assert len(page["matches"]) == _C_LINES

    whole = sg.bodygrep_query(named_repo, LITERAL, 64, target="archive")
    assert whole["result_state"] == "complete"
    assert len(whole["matches"]) == _TOTAL
    assert all(m["file_path"] != "archive/blob.txt" for m in whole["matches"])


@pytest.mark.parametrize(
    "target",
    [".aiworkhub/vault", ".aiworkhub/vault/secret.txt", ".env.d", ".env.d/key.txt"],
)
def test_engine_never_searches_private_state_even_when_named(named_repo, target):
    # The manager seat has repository read authority, so the engine itself refuses.
    _engine_refuses(named_repo, target)


@pytest.mark.parametrize("target", ["../outside", "../outside/secret.txt"])
def test_target_outside_the_repository_stays_refused(ctx, named_repo, target):
    _engine_refuses(named_repo, target)
    reply = _query(ctx, target=target)
    assert reply["ok"] is False or _rows([reply]) == []


@pytest.mark.parametrize("target", [".aiworkhub/vault", ".env.d/key.txt"])
def test_worker_tool_returns_no_private_rows(ctx, target):
    reply = _query(ctx, target=target)
    assert reply["ok"] is False or _rows([reply]) == []


def test_links_leaving_the_repository_are_never_followed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="named_links_nf03170")
    _write(repo / "vendor" / "real.txt", f"{LITERAL}\n")
    _write(tmp_path / "outside" / "secret.txt", f"{LITERAL}\n")
    try:
        os.symlink(tmp_path / "outside" / "secret.txt", repo / "vendor" / "leak.txt")
        os.symlink(tmp_path / "outside", repo / "vendor" / "dirlink", target_is_directory=True)
        os.symlink(tmp_path / "outside", repo / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are unavailable here")
    sg.build_index(repo, incremental=False)

    page = sg.bodygrep_query(repo, LITERAL, 64, target="vendor")
    assert [m["file_path"] for m in page["matches"]] == ["vendor/real.txt"]
    _engine_refuses(repo, "linked")
    _engine_refuses(repo, "vendor/leak.txt")


# -- (2) invalid_cursor keeps its token and gains a hint -------------------------------


def test_engine_error_token_stays_exact(named_repo):
    with pytest.raises(sg.SourceGraphError) as raised:
        sg.bodygrep_query(named_repo, LITERAL, _BUDGET, target="archive", cursor="zz")
    assert str(raised.value) == "invalid_cursor"


@pytest.mark.parametrize(
    "change",
    [{"query": LITERAL + "_other"}, {"target": "archive/sub"}],
    ids=["query", "target"],
)
def test_reused_cursor_is_invalid_and_the_reply_carries_a_hint(ctx, change):
    cursor = _query(ctx)["next_cursor"]
    assert cursor
    assert _query(ctx, cursor)["ok"] is True  # the same query, target and budget resume

    reply = _query(ctx, cursor, **change)

    assert reply["ok"] is False
    assert reply["reason"] == "invalid_cursor"
    for word in ("query", "target", "cursor"):
        assert word in reply["hint"]


@pytest.mark.parametrize("bad", ["zz", "a" * 5000])
def test_malformed_cursor_also_carries_the_hint(ctx, bad):
    reply = _query(ctx, bad)
    assert reply["ok"] is False
    assert reply["reason"] == "invalid_cursor"
    assert reply["hint"] == w._INVALID_CURSOR_HINT


def test_other_refusals_carry_no_cursor_hint(ctx):
    reply = _query(ctx, target="nope/missing")
    assert reply["ok"] is False
    assert reply.get("hint") != w._INVALID_CURSOR_HINT


# -- (3) files_only --------------------------------------------------------------------


def test_files_only_pages_to_completion_with_the_full_totals(ctx):
    expected = Counter(path for path, _ in _rows(_walk(ctx)))
    assert sum(expected.values()) == _TOTAL

    replies = _walk(ctx, files_only=True)

    assert len(replies) > 1
    got: Counter[str] = Counter()
    for reply in replies:
        payload = content_payload(reply)
        assert payload["files_only"] is True
        for row in payload["matches"]:
            assert set(row) == {"file", "matches"}  # no line text, no line numbers
            got[row["file"]] += row["matches"]
    # A file that straddles a page boundary is listed on both pages: totals, not rows.
    assert got == expected
    assert all(str(reply["next_cursor"]).startswith("fo:") for reply in replies[:-1])


def test_files_only_cursor_is_bound_to_the_mode_budget_and_query(ctx):
    rows_cursor = _query(ctx)["next_cursor"]
    files_cursor = _query(ctx, files_only=True)["next_cursor"]
    assert _query(ctx, files_cursor, files_only=True)["ok"] is True
    # The mark carries files_only, and a changed budget is not part of the cursor.
    assert _query(ctx, files_cursor)["ok"] is True
    assert _query(ctx, files_cursor, files_only=True, budget=_BUDGET + 1)["ok"] is True

    for reply in (
        _query(ctx, rows_cursor, files_only=True),
        _query(ctx, "fo:", files_only=True),
        _query(ctx, files_cursor, files_only=True, query=LITERAL + "_other"),
    ):
        assert reply["ok"] is False
        assert reply["reason"] == "invalid_cursor"
        assert reply["hint"]


@pytest.mark.parametrize("mode", ["focus", "file", "body", "slice", "lines", "bundle"])
def test_files_only_is_refused_for_every_other_mode(ctx, mode):
    reply = w.source_graph_query(ctx, mode=mode, query="x", files_only=True)

    assert reply["ok"] is False
    assert reply["reason"] == "files_only_requires_bodygrep"
    assert "bodygrep" in reply["valid_next_call"]


def test_files_only_false_reply_is_unchanged(ctx):
    w._source_graph_cache_clear()
    omitted = w.source_graph_query(
        ctx, mode="bodygrep", query=LITERAL, budget=_BUDGET, target="archive",
    )
    w._source_graph_cache_clear()
    explicit = _query(ctx, files_only=False)

    assert content_payload(omitted) == content_payload(explicit)
    assert "files_only" not in content_payload(omitted)
    assert omitted["next_cursor"] == explicit["next_cursor"]
    assert not str(omitted["next_cursor"]).startswith("fo:")


def test_files_only_is_on_every_tool_surface():
    from aiworkhub import manager_ai_tools, server

    tool = getattr(server.aiworkhub_manager_source_graph_query, "fn", None) or (
        server.aiworkhub_manager_source_graph_query
    )
    for function in (w.source_graph_query, manager_ai_tools.source_graph_query, tool):
        parameter = inspect.signature(function).parameters["files_only"]
        assert parameter.default is False


def test_named_walk_prunes_links_and_resumes_inclusively(named_repo, monkeypatch):
    # Symbolic links cannot be made in every sandbox: drive the pruning predicate itself.
    from aiworkhub import source_graph_bodygrep_named as named

    def walk(resume: str | None = None) -> list[str]:
        return list(named.iter_candidates(named_repo, "archive", resume, lambda _path: 0))

    assert walk() == [
        "archive/a.txt", "archive/blob.txt", "archive/c.log", "archive/sub/b.txt",
    ]
    assert walk("archive/c.log") == ["archive/c.log", "archive/sub/b.txt"]
    monkeypatch.setattr(named, "_is_link", lambda path: os.path.basename(path) == "sub")
    assert "archive/sub/b.txt" not in walk()
    assert "archive/a.txt" in walk()


# -- policy rules: a directory rule, deny_read, and the zero-hit token fallback --------


def _policy_repo(base: Path, *, exclude_dirs=(), deny_read=()) -> Path:
    repo = base / "policy_repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="named_policy_nf03170")
    config = sg.ensure_ignore_config(repo)
    policy = json.loads(config.read_text(encoding="utf-8"))
    policy["exclude_dirs"] = list(exclude_dirs)
    policy["deny_read"] = list(deny_read)
    config.write_text(json.dumps(policy), encoding="utf-8")
    return repo


def test_folder_excluded_by_a_directory_rule_is_searched_when_named(tmp_path, ctx_for):
    # Indexable .py files excluded only because of the folder they sit in (exclude_dirs).
    repo = _policy_repo(tmp_path, exclude_dirs=["generated_nf03170"])
    _write(repo / "src" / "live.py", f"MARK = '{LITERAL}'\n")
    _write(repo / "generated_nf03170" / "gen.py", f"A = '{LITERAL}'\n")
    _write(repo / "generated_nf03170" / "deep" / "more.py", f"B = '{LITERAL}'\n")
    sg.build_index(repo, incremental=False)

    from aiworkhub import source_graph_bodygrep_miss as miss_mod

    miss = miss_mod._unsupported_target_fields(repo, "generated_nf03170")
    assert miss["reason"] == "excluded_by_policy"
    assert miss["rule_kind"] == "directory"

    page = sg.bodygrep_query(repo, LITERAL, 64, target="generated_nf03170")
    assert page["target_scope"] == "not_indexed"
    assert page["result_state"] == "complete"
    assert {m["file_path"] for m in page["matches"]} == {
        "generated_nf03170/gen.py", "generated_nf03170/deep/more.py",
    }
    unscoped = sg.bodygrep_query(repo, LITERAL, 64)
    assert {m["file_path"] for m in unscoped["matches"]} == {"src/live.py"}
    assert "target_scope" not in unscoped

    reply = w.source_graph_query(
        ctx_for(repo), mode="bodygrep", query=LITERAL, budget=_BUDGET, target="generated_nf03170",
    )
    assert {path for path, _ in _rows([reply])} == {
        "generated_nf03170/gen.py", "generated_nf03170/deep/more.py",
    }


def test_deny_read_still_applies_to_a_named_excluded_target(tmp_path, ctx_for):
    repo = _policy_repo(tmp_path, deny_read=["archive/hidden.txt", "archive/locked", "vault"])
    _write(repo / "archive" / "a.txt", f"{LITERAL}\n")
    _write(repo / "archive" / "hidden.txt", f"{LITERAL}\n")
    _write(repo / "archive" / "locked" / "x.txt", f"{LITERAL}\n")
    _write(repo / "vault" / "v.txt", f"{LITERAL}\n")
    sg.build_index(repo, incremental=False)

    page = sg.bodygrep_query(repo, LITERAL, 64, target="archive")
    assert page["target_scope"] == "not_indexed"
    assert [m["file_path"] for m in page["matches"]] == ["archive/a.txt"]  # denied files skipped

    for denied in ("archive/hidden.txt", "archive/locked", "vault"):
        with pytest.raises(sg.SourceGraphError) as raised:
            sg.bodygrep_query(repo, LITERAL, 64, target=denied)  # the target itself is refused
        assert str(raised.value).startswith(sg.DENY_READ_ERROR_PREFIX)
        reply = w.source_graph_query(
            ctx_for(repo), mode="bodygrep", query=LITERAL, budget=_BUDGET, target=denied,
        )
        assert reply["ok"] is False or _rows([reply]) == []


def test_files_only_zero_hit_token_fallback_never_leaks_line_text(ctx):
    # The literal phrase is absent from archive, but every token is on its lines: the
    # server-side token fallback answers, and files_only must still be file rows only.
    query = "needle row"
    expected: Counter[str] = Counter()
    for reply in _walk(ctx, query=query):
        for row in content_payload(reply)["matches"]:
            expected[row["file_path"]] += 1
    assert sum(expected.values()) == _TOTAL, "the token fallback must find the archive lines"

    got: Counter[str] = Counter()
    replies = _walk(ctx, query=query, files_only=True)
    for reply in replies:
        payload = content_payload(reply)
        assert payload["files_only"] is True
        assert str(payload.get("retrieval_reason", "")).startswith("fallback:")
        for row in payload["matches"]:
            assert set(row) == {"file", "matches"}
            got[row["file"]] += row["matches"]
        serialized = json.dumps(payload)
        for leaked in (LITERAL, "signature", '"lines"', "line_text", "line_start"):
            assert leaked not in serialized
    assert got == expected  # the fallback pages resume through the fo: cursor to completion
    assert len(replies) > 1
