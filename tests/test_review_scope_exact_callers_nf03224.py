"""NF-2026-03224: a review packet shows what changed plus what is really connected.

Callers are the canonical Source Graph edges INTO a changed symbol from code the
diff does not show.  Edges inside the changed file come from the diff itself, a
bare name only matches when it is defined once, and a caller below an inserted
block carries its candidate line so the reviewer reads the right text.
"""

from __future__ import annotations

import difflib
import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher, quality_review_scope, source_graph
from aiworkhub.process_launcher_source_evidence import quality_review_source_evidence
from aiworkhub.semantic_edit_evidence import (
    semantic_edit_path_identifier,
    semantic_edit_review_joins,
)

MOD = "src/mod.py"
TARGET = "src/mod.py.target"
BASE = "def target():\n    return 1\n"
USER = "from src.mod import target\n\n\ndef external():\n    return target()\n"


def _index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]
) -> tuple[Path, Path]:
    canonical = tmp_path / "canonical"
    for relative, text in files.items():
        target = canonical / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    graph_db = tmp_path / "source-graph.sqlite"
    monkeypatch.setattr(source_graph, "resolve_db_path", lambda _root: graph_db)
    source_graph.build_index(canonical, db_path=graph_db, incremental=False)
    return canonical, graph_db


def _add_edges(db: Path, rows: list[tuple[Any, ...]]) -> None:
    """Synthetic (file, kind, src, dst_name, dst_qualname, line) rows."""
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO edges (file_path,kind,src_qualname,dst_name,dst_qualname,"
            "line,evidence_label,extractor,confidence,source_hash,build_revision) "
            "VALUES (?,?,?,?,?,?,'EXTRACTED','test',1.0,'h','r')",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _diff_segments(baseline: str, candidate: str) -> list[dict[str, Any]]:
    """Hunk rows shaped like the coordinator's line-diff evidence."""
    old = baseline.splitlines(keepends=True)
    new = candidate.splitlines(keepends=True)
    rows: list[dict[str, Any]] = []
    for tag, old_start, old_end, new_start, new_end in difflib.SequenceMatcher(
        None, old, new
    ).get_opcodes():
        if tag != "equal":
            rows.append(
                {
                    "kind": tag,
                    "candidate_start_line": new_start + 1,
                    "candidate_end_line": max(new_start + 1, new_end),
                    "changed_start_line": new_start + 1,
                    "changed_end_line": max(new_start + 1, new_end),
                    "baseline_start_line": old_start + 1,
                    "baseline_end_line": max(old_start + 1, old_end),
                }
            )
    return rows


def _build(
    tmp_path: Path,
    canonical: Path,
    baseline: str,
    candidate_text: str,
    **kwargs: Any,
) -> dict[str, Any]:
    candidate = tmp_path / "candidate"
    target = candidate / MOD
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(candidate_text, encoding="utf-8")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    scopes = quality_review_scope.build_scoped_audits(
        authority_repo=canonical,
        candidate_repo=candidate,
        task_id="TASK_NF3224",
        packet_seed="request-nf3224",
        created_at="2026-12-27T00:00:00Z",
        changed_path_hashes={MOD: digest},
        source_evidence={MOD: {"segments": _diff_segments(baseline, candidate_text)}},
        lenses=["correctness"],
        **kwargs,
    )
    return scopes["correctness"]


def _callers(wrapped: dict[str, Any]) -> list[dict[str, Any]]:
    return wrapped["packet"]["impact_evidence"]


def _unknown_ids(wrapped: dict[str, Any]) -> set[str]:
    return {row["identity"] for row in wrapped["packet"]["unknowns"]}


def test_in_file_edges_do_not_crowd_out_the_external_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical, _ = _index(tmp_path, monkeypatch, {MOD: BASE, "src/user.py": USER})
    calls = "".join(f"    helper_{number}()\n" for number in range(100))
    candidate_text = f"def target():\n{calls}    return 1\n"

    first = _build(tmp_path, canonical, BASE, candidate_text)
    second = _build(tmp_path, canonical, BASE, candidate_text)

    rows = _callers(first)
    # The external call and its import; none of the 100 edges inside the changed file.
    assert {row["path"] for row in rows} == {"src/user.py"}
    assert any("src/user.py.external -> src/mod.py.target" in r["description"] for r in rows)
    assert {row["evidence_kind"] for row in rows} == {"callers"}
    assert first["fingerprint"] == second["fingerprint"]
    assert first == second


def test_other_symbols_defines_edges_recursion_and_scratch_are_not_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "class Box:\n    def target(self):\n        return 2\n"
    canonical, db = _index(tmp_path, monkeypatch, {MOD: BASE, "src/other.py": other})
    _add_edges(
        db,
        [
            ("src/user.py", "calls", "src/user.py.external", "target", TARGET, 5),
            # The same bare name, resolved to a different symbol.
            ("src/x.py", "calls", "src/x.py.stranger", "target", "src/other.py.Box.target", 3),
            # The symbol's own definition and its own recursion.
            (MOD, "defines", MOD, "target", TARGET, 1),
            (MOD, "calls", TARGET, "target", TARGET, 1),
            # A worker scratch directory is never a caller.
            (".scratch/s1/run.py", "calls", ".scratch/s1/run.py.go", "target", TARGET, 4),
        ],
    )

    wrapped = _build(tmp_path, canonical, BASE, "def target():\n    return 2\n")

    assert [row["path"] for row in _callers(wrapped)] == ["src/user.py"]


def test_unresolved_edges_match_only_a_name_with_a_bounded_edge_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = "def lonely():\n    return 1\n\n\ndef popular():\n    return 2\n"
    canonical, db = _index(tmp_path, monkeypatch, {MOD: baseline})
    rows: list[tuple[Any, ...]] = [
        ("src/u0.py", "calls", "src/u0.py.f", "lonely", None, 3)
    ]
    rows += [
        (f"src/p{number:03d}.py", "calls", f"src/p{number:03d}.py.f", "popular", None, 2)
        for number in range(quality_review_scope.MAX_SCOPE_ROWS + 1)
    ]
    _add_edges(db, rows)

    wrapped = _build(
        tmp_path,
        canonical,
        baseline,
        "def lonely():\n    return 10\n\n\ndef popular():\n    return 20\n",
    )

    assert [row["path"] for row in _callers(wrapped)] == ["src/u0.py"]


def test_changed_file_caller_below_an_inserted_block_carries_the_candidate_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = "def target():\n    return 1\n\n\ndef caller():\n    return target()\n"
    canonical, _ = _index(tmp_path, monkeypatch, {MOD: baseline})
    candidate_text = baseline.replace(
        "    return 1\n",
        "    value = 1\n    value += 1\n    value += 2\n    return value\n",
    )

    wrapped = _build(tmp_path, canonical, baseline, candidate_text)

    (row,) = _callers(wrapped)
    assert (row["path"], row["line_start"]) == (MOD, 9)
    assert candidate_text.splitlines()[8] == "    return target()"

    cls = process_launcher.ProcessManager
    manager = SimpleNamespace(
        repo=canonical,
        **{
            name: getattr(cls, name)
            for name in (
                "_QUALITY_REVIEW_CALLER_CONTEXT_LINES",
                "_QUALITY_REVIEW_CALLER_CONTEXT_MAX_ROWS",
                "_QUALITY_REVIEW_CALLER_CONTEXT_ROW_MAX_BYTES",
                "_QUALITY_REVIEW_CALLER_CONTEXT_TOTAL_MAX_BYTES",
            )
        },
    )
    context = cls._quality_review_caller_context(
        manager,
        {MOD: hashlib.sha256(candidate_text.encode("utf-8")).hexdigest()},
        {"correctness": wrapped},
        candidate_root=tmp_path / "candidate",
    )
    (context_row,) = context["rows"]
    assert context["complete"] is True
    assert (context_row["source"], context_row["line"]) == ("candidate", 9)
    assert "    return target()" in context_row["text"]


def test_test_evidence_lists_files_with_an_edge_after_the_executed_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = "from src.mod import target\n\n\ndef test_one():\n    assert target() == 1\n"
    files = {MOD: BASE}
    files.update({f"tests/test_{name}.py": one for name in "abcdefghij"})
    files["tests/test_z.py"] = one + "".join(
        f"\n\ndef test_more_{number}():\n    assert target()\n" for number in range(2)
    )
    canonical, _ = _index(tmp_path, monkeypatch, files)

    wrapped = _build(
        tmp_path,
        canonical,
        BASE,
        "def target():\n    return 2\n",
        terminal_validation=[
            {"declared_command": "pytest -q", "returncode": 0, "stdout_tail": "1 passed\n"}
        ],
    )

    rows = wrapped["packet"]["test_evidence"]
    executed = [r for r in rows if r["description"].startswith("Executed validation")]
    assert len(executed) == 1  # never dropped by the file cap
    listed = [row["path"] for row in rows if row not in executed]
    assert len(listed) == quality_review_scope.MAX_TEST_EVIDENCE_FILES == 8
    assert len(set(listed)) == 8
    assert "tests/test_z.py" in listed  # most edges first
    assert set(listed) <= {f"tests/test_{name}.py" for name in "abcdefghijz"}
    assert "scope-rows-truncated-test_evidence" in _unknown_ids(wrapped)


def test_impact_is_unknown_only_when_the_graph_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical, _ = _index(tmp_path, monkeypatch, {MOD: BASE})
    candidate_text = "def target():\n    return 2\n"

    with_graph = _build(tmp_path, canonical, BASE, candidate_text)
    assert _callers(with_graph) == []
    assert "impact-unresolved" not in _unknown_ids(with_graph)

    monkeypatch.setattr(quality_review_scope, "_graph_connection", lambda repo: None)
    without_graph = _build(tmp_path, canonical, BASE, candidate_text)
    assert "impact-unresolved" in _unknown_ids(without_graph)
    assert "canonical-graph-unavailable" in _unknown_ids(without_graph)


# ---------------------------------------------------------------------------
# Projection: a long enclosing symbol is windowed, a short one is shown whole.
# ---------------------------------------------------------------------------

PATH = "pkg/module.py"
FILLERS = 10  # keeps even an 80-line function under half of the file
BIG_START = 3 + 14 * FILLERS  # 14-line filler functions follow the two header lines


def _module(body: int, edits: dict[int, str] | None = None) -> bytes:
    edits = edits or {}
    parts = ['"""Fixture module."""\n', "\n"]
    for name in (f"filler_{index}" for index in range(FILLERS)):
        parts.append(f"def {name}(value):\n")
        parts += [f"    value = value + {step}  # {name}\n" for step in range(10)]
        parts.append("    return value\n\n\n")
    parts.append("def big(value):\n")
    parts += [
        edits.get(step, f"    value = value + {step}  # big step {step}\n")
        for step in range(body)
    ]
    parts.append("    return value\n\n\n")
    parts.append("def omega(value):\n    return value\n")
    return "".join(parts).encode("utf-8")


def _projection_row(tmp_path: Path, body: int, first_step: int) -> dict[str, Any]:
    steps = range(first_step, first_step + 3)
    edits = {step: f"    value = value * {step}  # big step {step}\n" for step in steps}
    baseline = _module(body)
    candidate = _module(body, edits)
    old_bytes = sum(len(f"    value = value + {s}  # big step {s}\n") for s in steps)
    new_bytes = sum(len(text.encode("utf-8")) for text in edits.values())
    receipt = {
        "path_sha256": semantic_edit_path_identifier(PATH),
        "file_bytes": len(baseline),
        "range_count": 1,
        "old_region_bytes": old_bytes,
        "replacement_bytes": new_bytes,
        "model_reemitted_old_bytes": 0,
        "token_savings_claimed": False,
    }
    gate = {
        "verification": {
            "ok": True,
            "semantic_edit_apply_receipts": [receipt],
            "semantic_edit_exception_declarations": [],
        }
    }
    authority = tmp_path / "authority"
    candidate_root = tmp_path / "candidate"
    for root, data in ((authority, baseline), (candidate_root, candidate)):
        (root / PATH).parent.mkdir(parents=True, exist_ok=True)
        (root / PATH).write_bytes(data)
    hashes = {PATH: hashlib.sha256(candidate).hexdigest()}
    cls = process_launcher.ProcessManager
    manager = SimpleNamespace(
        repo=authority,
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=cls._QUALITY_REVIEW_SOURCE_CONTEXT_LINES,
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=cls._QUALITY_REVIEW_SOURCE_MAX_BYTES,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=cls._QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES,
    )
    evidence = quality_review_source_evidence(
        manager, SimpleNamespace(path=candidate_root), hashes
    )
    joins = semantic_edit_review_joins(
        hashes,
        candidate_root=candidate_root,
        baseline_root=authority,
        worker_mcp_gate=gate,
    )
    _, scope = quality_review_scope.project_review_scope(
        authority_repo=authority,
        candidate_repo=candidate_root,
        changed_path_hashes=hashes,
        source_evidence=evidence,
        edit_joins=joins,
    )
    row: dict[str, Any] = scope["paths"][PATH]
    assert row["review_scope"] == "semantic_projection", row
    return row


def test_a_three_line_change_in_a_long_function_projects_only_its_window(
    tmp_path: Path,
) -> None:
    body, first_step = 100, 40
    assert body + 2 > quality_review_scope.PROJECTION_MAX_SYMBOL_LINES == 80

    row = _projection_row(tmp_path, body, first_step)

    first_line = BIG_START + 1 + first_step
    context = quality_review_scope.PROJECTION_CONTEXT_LINES
    (window,) = row["ranges"]
    assert (window["start_line"], window["end_line"]) == (
        first_line - context,
        first_line + 2 + context,
    )
    assert [symbol.endswith("big") for symbol in window["symbols"]] == [True]
    assert row["projected_lines"] == 3 + 2 * context


def test_a_function_of_at_most_eighty_lines_is_still_shown_whole(
    tmp_path: Path,
) -> None:
    body = quality_review_scope.PROJECTION_MAX_SYMBOL_LINES - 2  # def + body + return

    row = _projection_row(tmp_path, body, 10)

    context = quality_review_scope.PROJECTION_CONTEXT_LINES
    (window,) = row["ranges"]
    assert (window["start_line"], window["end_line"]) == (
        BIG_START - context,
        BIG_START + body + 1 + context,
    )
    assert window["symbols"][0].endswith("big")
