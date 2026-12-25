"""NF-2026-03080: bodygrep over a sparse worktree never reports a false complete.

A composed overlay (manager request_id query, reviewer overlay, worker
worktree) lists every canonical file, but a git sparse checkout materializes
only a few of them.  The scan used to ``stat`` each listed file under the
worktree and silently ``continue`` on a miss, so a literal present in tracked
files came back as hit_count 0 with result_state complete.  These tests pin:
the canonical root serves unmaterialized files (literal and ``re:``), a changed
file is read only from the worktree and a deleted one yields nothing, a file no
root can read is counted and makes the reply incomplete, the fallback root's
literal index prunes without reading, and the plain canonical payload is
unchanged.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_literal_index as sgli
from aiworkhub import source_graph_partition
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.repository_state import bootstrap_repository

NEEDLE = "nf03080needle"
CHANGED = "src/changed.py"
DELETED = "src/deleted.py"
PLAIN = "src/plain.py"
CANON = {
    "src/alpha.py": f"A = 1\nB = '{NEEDLE}_1'\nC = 3\nD = '{NEEDLE}_2'\n",
    "src/beta.py": f"X = '{NEEDLE}_3'\n",
    CHANGED: f"OLD = '{NEEDLE}_4'\n",
    DELETED: f"GONE = '{NEEDLE}_5'\n",
    PLAIN: "P = 'nothing to see'\n",
    "src/linked/inner.py": f"IN = '{NEEDLE}_8'\n",
}
FILLERS = tuple(f"src/fill_{index:02d}.py" for index in range(10))
CHANGED_BODY = f"NEW = 1\nOTHER = 2\nAGAIN = '{NEEDLE}_7'\n"


@pytest.fixture(autouse=True)
def _settled_and_isolated(monkeypatch):
    # NF-2026-02555: fresh fixtures sit inside the racy-stat window and would
    # never be pruned; utime is denied in the sandbox, so the window is closed.
    monkeypatch.setattr(sgli, "RACY_STAT_WINDOW_NS", 0)
    sg._bodygrep_cache_clear()
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()
    yield
    sg._bodygrep_cache_clear()
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _sparse(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Canonical repo + sparse candidate worktree + composed overlay index."""

    canon = tmp_path / "canon"
    canon.mkdir()
    bootstrap_repository(canon, repo_name="canon")
    for relative, text in {**CANON, **{path: "F = 0\n" for path in FILLERS}}.items():
        _write(canon / relative, text)
    sg.build_index(canon, incremental=False)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    bootstrap_repository(worktree, repo_name="worktree")
    # Sparse: only the changed file is materialized; DELETED is gone.
    _write(worktree / CHANGED, CHANGED_BODY)
    overlay = tmp_path / "overlay" / "overlay.sqlite"
    overlay.parent.mkdir()
    changed_paths = [
        {"path": CHANGED, "sha256": hashlib.sha256(CHANGED_BODY.encode("utf-8")).hexdigest()},
        {"path": DELETED, "sha256": ""},
    ]
    source_graph_partition.build_partition(
        worktree, changed_paths, overlay, base_db_path=sg.resolve_db_path(canon),
    )
    return canon, worktree, overlay


def _rows(payload: dict) -> set[tuple[str, int]]:
    return {
        (str(row["file_path"]), int(row["line_start"]))
        for row in payload.get("matches") or []
    }


def _overlay_query(overlay: Path, worktree: Path, term: str, **kwargs) -> dict:
    with sg.database_path_override(overlay):
        return sg.bodygrep_query(worktree, term, 64, **kwargs)


def _record_reads(monkeypatch) -> list[Path]:
    reads: list[Path] = []
    real = sg._bodygrep_file_bytes

    def recording(candidate, file_stat):
        reads.append(Path(candidate).resolve())
        return real(candidate, file_stat)

    monkeypatch.setattr(sg, "_bodygrep_file_bytes", recording)
    return reads


def _unmaterialized_count(overlay: Path, worktree: Path) -> int:
    with sg.database_path_override(overlay):
        listed = list(sg._iter_bodygrep_candidates(
            worktree.resolve(), "", False, None,
        ))
    assert DELETED not in listed, "the composed index must drop a deleted path"
    return sum(1 for path in listed if not (worktree / path).exists())


@pytest.mark.parametrize("term", [NEEDLE, f"re:{NEEDLE}_[0-9]"])
def test_unmaterialized_hits_match_the_canonical_query(tmp_path: Path, term: str) -> None:
    canon, worktree, overlay = _sparse(tmp_path)

    canonical = sg.bodygrep_query(canon, term, 64)
    composed = _overlay_query(overlay, worktree, term, fallback_root=canon)

    expected = {row for row in _rows(canonical) if row[0] not in (CHANGED, DELETED)}
    assert {("src/alpha.py", 2), ("src/alpha.py", 4), ("src/beta.py", 1)} <= expected
    assert {row for row in _rows(composed) if row[0] != CHANGED} == expected
    # The changed file comes from the worktree (its new line), never canonical.
    assert {row for row in _rows(composed) if row[0] == CHANGED} == {(CHANGED, 3)}
    assert not any(path == DELETED for path, _ in _rows(composed))
    assert composed["result_state"] == "complete"
    assert "missing_files_skipped" not in composed


def test_changed_and_deleted_paths_are_never_read_from_the_fallback_root(
    tmp_path: Path, monkeypatch,
) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    reads = _record_reads(monkeypatch)

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=canon)

    assert (canon / CHANGED).resolve() not in reads
    assert (canon / DELETED).resolve() not in reads
    assert (worktree / CHANGED).resolve() in reads
    assert (canon / "src/beta.py").resolve() in reads
    assert composed["result_state"] == "complete"


def test_without_fallback_root_unmaterialized_files_are_counted_missing(
    tmp_path: Path,
) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    expected_missing = _unmaterialized_count(overlay, worktree)
    assert expected_missing >= 13

    composed = _overlay_query(overlay, worktree, NEEDLE)

    assert _rows(composed) == {(CHANGED, 3)}
    assert composed["result_state"] == "incomplete"
    assert composed["missing_files_skipped"] == expected_missing
    assert len(composed["missing_files"]) == 8
    assert "could not be read" in composed["hint"]


def test_unreadable_fallback_root_counts_missing_never_complete(tmp_path: Path) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    expected_missing = _unmaterialized_count(overlay, worktree)
    empty = tmp_path / "unreadable_canonical"
    empty.mkdir()

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=empty)

    assert composed["result_state"] == "incomplete"
    assert composed["missing_files_skipped"] == expected_missing
    assert f"{expected_missing} indexed file(s) could not be read" in composed["hint"]


def test_fallback_literal_index_prunes_without_reading(tmp_path: Path, monkeypatch) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    reads = _record_reads(monkeypatch)

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=canon)

    assert composed.get("fallback_literal_index") == sgli.STATUS_USED
    assert composed["literal_index_pruned"] >= 1 + len(FILLERS)
    for relative in (PLAIN, *FILLERS):
        assert (canon / relative).resolve() not in reads, relative
    assert ("src/beta.py", 1) in _rows(composed)


def _write_policy(repo: Path, *, deny: list[str] | None = None, raw: bytes | None = None) -> None:
    path = sg.ignore_config_path(repo)
    if raw is None:
        payload = (
            json.loads(path.read_text(encoding="utf-8")) if path.is_file()
            else {"schema_id": sg.IGNORE_SCHEMA_ID}
        )
        payload["deny_read"] = deny
        raw = json.dumps(payload).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def test_fallback_root_policy_denies_even_when_the_worktree_has_none(
    tmp_path: Path, monkeypatch,
) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    _write_policy(canon, deny=["src/beta.py"])
    assert sg._deny_read_globs(worktree) == ()
    reads = _record_reads(monkeypatch)

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=canon)

    assert not any(path == "src/beta.py" for path, _ in _rows(composed))
    assert (canon / "src/beta.py").resolve() not in reads
    assert ("src/alpha.py", 2) in _rows(composed)
    assert composed["result_state"] == "complete"


def test_worktree_deny_globs_apply_to_the_fallback_path(tmp_path: Path, monkeypatch) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    _write_policy(worktree, deny=["src/beta.py"])
    reads = _record_reads(monkeypatch)

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=canon)

    assert not any(path == "src/beta.py" for path, _ in _rows(composed))
    assert (canon / "src/beta.py").resolve() not in reads
    assert ("src/alpha.py", 2) in _rows(composed)


def test_unreadable_fallback_policy_counts_missing_never_complete(tmp_path: Path) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    expected_missing = _unmaterialized_count(overlay, worktree)
    _write_policy(canon, raw=b"{not json")

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=canon)

    assert _rows(composed) == {(CHANGED, 3)}
    assert composed["result_state"] == "incomplete"
    assert composed["missing_files_skipped"] == expected_missing


def _link_dir(link: Path, target: Path) -> None:
    """A directory symlink, else a Windows junction (no privilege needed)."""

    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi
    except ImportError:
        pytest.skip("validation_unsupported_in_sandbox: neither symlink nor junction available")
    try:
        _winapi.CreateJunction(str(target), str(link))
    except OSError as exc:
        pytest.skip(f"validation_unsupported_in_sandbox: junction refused: {exc}")


def test_link_escaping_the_fallback_root_is_not_read(tmp_path: Path, monkeypatch) -> None:
    canon, worktree, overlay = _sparse(tmp_path)
    outside = tmp_path / "outside_dir"
    _write(outside / "inner.py", f"ESCAPED = '{NEEDLE}_9'\n")
    linked = canon / "src/linked"
    (linked / "inner.py").unlink()
    linked.rmdir()
    _link_dir(linked, outside)
    assert (linked / "inner.py").resolve() == (outside / "inner.py").resolve()
    reads = _record_reads(monkeypatch)

    composed = _overlay_query(overlay, worktree, NEEDLE, fallback_root=canon)

    assert not any(path == "src/linked/inner.py" for path, _ in _rows(composed))
    assert (outside / "inner.py").resolve() not in reads
    assert ("src/alpha.py", 2) in _rows(composed)


def test_stale_canonical_row_counts_as_missing(tmp_path: Path) -> None:
    canon, _worktree, _overlay = _sparse(tmp_path)
    (canon / "src/beta.py").unlink()

    payload = sg.bodygrep_query(canon, NEEDLE, 64)

    assert ("src/alpha.py", 2) in _rows(payload)
    assert payload["result_state"] == "incomplete"
    assert payload["missing_files_skipped"] == 1
    assert payload["missing_files"] == ["src/beta.py"]
    assert "1 indexed file(s) could not be read" in payload["hint"]


def test_canonical_payload_without_fallback_is_unchanged(tmp_path: Path) -> None:
    canon, _worktree, _overlay = _sparse(tmp_path)

    payload = sg.bodygrep_query(canon, NEEDLE, 64)

    assert payload["result_state"] == "complete"
    for key in ("missing_files_skipped", "missing_files", "fallback_literal_index"):
        assert key not in payload
    assert "hint" not in payload


def test_missing_counts_sum_over_continuation_pages(tmp_path: Path, monkeypatch) -> None:
    calls: list[dict] = []
    pages = [
        {
            "mode": "bodygrep", "budget": 4, "matches": [], "files_scanned": 5,
            "scan_truncated": True, "next_cursor": "page-2", "target": None,
            "missing_files_skipped": 6, "missing_files": [f"a{i}" for i in range(6)],
        },
        {
            "mode": "bodygrep", "budget": 4, "matches": [], "files_scanned": 3,
            "scan_truncated": False, "next_cursor": None, "target": None,
            "missing_files_skipped": 5, "missing_files": [f"b{i}" for i in range(5)],
        },
    ]

    def fake_page(repo_root, term, budget, **kwargs):
        calls.append(kwargs)
        return dict(pages[len(calls) - 1])

    monkeypatch.setattr(sg, "_bodygrep_query_page", fake_page)
    monkeypatch.setattr(sg, "_bodygrep_indexed_file_count", lambda _root: 40)
    fallback = tmp_path / "canonical"

    payload = sg.bodygrep_query(tmp_path, "literal", 4, fallback_root=fallback)

    assert [call.get("fallback_root") for call in calls] == [fallback, fallback]
    assert payload["pages_scanned"] == 2
    assert payload["missing_files_skipped"] == 11
    assert payload["missing_files"] == [*(f"a{i}" for i in range(6)), "b0", "b1"]
    assert payload["result_state"] == "incomplete"
    assert "11 indexed file(s) could not be read" in payload["hint"]


def test_worker_overlay_binding_passes_the_canonical_root(tmp_path: Path) -> None:
    """The manager request_id path and the reviewer path share this worker call."""

    canon, worktree, overlay = _sparse(tmp_path)
    allowed = ("src/*.py",)
    ctx = w.WorkerToolContext(
        task_id="nf03080-task",
        runner="runner",
        topic="task_mcp",
        request_id="nf03080-request",
        repo=worktree,
        authority_repo=canon,
        source_graph_targets=allowed,
        allowed_writes=allowed,
        session_topic="task_mcp",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        contract_packet_path=None,
        rework_overlay_packet=None,
        rework_overlay_packet_path=None,
    )
    ctx = dataclasses.replace(ctx, source_graph_binding_override=w.AuthorityBinding(
        db_path=overlay,
        authority_source="candidate_overlay",
        authority_state="manager_review_readonly",
        authority_repo=worktree,
        target_request_id="nf03080-candidate",
        target_task_id="nf03080-task",
        packet_sha256="0" * 64,
    ))
    assert w._bodygrep_fallback_kwargs(ctx, worktree) == {"fallback_root": canon}
    assert w._bodygrep_fallback_kwargs(ctx, canon) == {}

    reply = w.source_graph_query(ctx, mode="bodygrep", query=NEEDLE, budget=16)

    assert reply["ok"] is True, reply
    content = reply["content"]
    content = content if isinstance(content, dict) else json.loads(content)
    if "hits" in content:  # the lean worker reply
        content = w._reapply_elided_defaults_in_payload(content, reply)
    assert ("src/beta.py", 1) in _rows(content)
    assert ("src/alpha.py", 2) in _rows(content)
    assert content.get("result_state") == "complete"
