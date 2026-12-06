"""NF-2026-01007: a large but unsplittable candidate must yield a bounded packet.

A candidate whose changed files total several megabytes but whose git diff is
small must not be refused for size: the packet carries diff-sized excerpts, and
a large data file is carried by path, size and sha256 only.  A packet that is
still over the bound is refused with a reason naming the measured size and the
limit.  Every excerpt here is produced by the real source-evidence producer
(``ProcessManager._quality_review_source_evidence``), never a raw file body, so
the reducer and the integrity checks see exactly the unified-diff form the
launcher ships.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    process_launcher,
    process_launcher_launch_isolated as launch,
    quality_reviewer,
    worker_ai_tools_mcp,
)
from aiworkhub.quality_reviewer import ReviewerEvidenceError

# The production caps, imported so the bounds this test asserts are the ones
# the reviewer enforces, not copies of them.
PACKET_BOUND = worker_ai_tools_mcp.MAX_QUALITY_REVIEW_PACKET_BYTES
PER_PATH_CHARS = quality_reviewer.MAX_SOURCE_EVIDENCE_CHARS
DATA_CHARS = quality_reviewer.MAX_DATA_FILE_EXCERPT_CHARS
CONTEXT = quality_reviewer.HUNK_CONTEXT_LINES
MARKER = quality_reviewer.HUNK_CONTEXT_DROPPED_MARKER
SEPARATOR = quality_reviewer.OMISSION_REASON_SEPARATOR
LARGE_JSON_PATH = "data/fixtures/large_fixture.json"
CODE_PATH = "src/pkg/big_module.py"
_PM = process_launcher.ProcessManager
_WIDE = 1024 * 1024


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _produce(
    tmp_path: Path,
    baseline: dict[str, str],
    candidate: dict[str, str],
    *,
    context_lines: int | None = None,
    path_max: int | None = None,
    total_max: int | None = None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], Path]:
    """Run the real source-evidence producer: canonical tree vs candidate tree."""
    canonical = tmp_path / "canonical"
    worktree = tmp_path / "candidate"
    canonical.mkdir(parents=True, exist_ok=True)
    worktree.mkdir(parents=True, exist_ok=True)
    for root, files in ((canonical, baseline), (worktree, candidate)):
        for rel, text in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
    hashes = {rel: _sha(text.encode("utf-8")) for rel, text in candidate.items()}
    manager = SimpleNamespace(
        repo=canonical,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=(
            total_max or _PM._QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES
        ),
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=path_max or _PM._QUALITY_REVIEW_SOURCE_MAX_BYTES,
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=(
            _PM._QUALITY_REVIEW_SOURCE_CONTEXT_LINES
            if context_lines is None
            else context_lines
        ),
    )
    evidence = _PM._quality_review_source_evidence(
        manager, SimpleNamespace(path=worktree), hashes
    )
    return hashes, evidence, worktree


def _table(rows: int, changed: frozenset[int] = frozenset()) -> str:
    return "".join(
        f"ROW_{index:05d} = {'new' if index in changed else 'old'}_{index}\n"
        for index in range(rows)
    )


def _json_lines(rows: int, changed: frozenset[int] = frozenset()) -> str:
    body = "".join(
        f'  "k{index:05d}": "{"changed" if index in changed else "value"}_{index}",\n'
        for index in range(rows)
    )
    return "{\n" + body + '  "end": 0\n}\n'


def _json_fixture(changed: range = range(0)) -> str:
    """A >4 MB JSON fixture, one ~1 KB row per line."""
    rows = "".join(
        f'  "{index:06d}{("b" if index in changed else "a") * 1000}",\n'
        for index in range(4300)
    )
    return '{"rows": [\n' + rows + '  "end"\n]}\n'


def _build(hashes: dict[str, str], evidence: dict[str, dict[str, Any]]) -> dict:
    return quality_reviewer.build_review_packet(
        request_id="req-nf01007",
        task_id="task-nf01007",
        claim_epoch=1,
        worker_provider="claude",
        changed_path_hashes=hashes,
        objective="Bounded reviewer packet for a large candidate.",
        acceptance=["Packet stays within the bound."],
        source_evidence=evidence,
    )


def _row(packet: dict, path: str) -> dict[str, Any]:
    rows = {row["path"]: row for row in packet["candidate"]["source_evidence"]}
    return rows[path]


def _large_candidate(tmp_path: Path) -> tuple[dict[str, str], dict[str, dict[str, Any]], Path]:
    """55 changed files: a >4 MB JSON fixture with a 10-row change, 54 small code files."""
    baseline = {LARGE_JSON_PATH: _json_fixture()}
    candidate = {LARGE_JSON_PATH: _json_fixture(range(2000, 2010))}
    for index in range(54):
        candidate[f"src/pkg/module_{index:02d}.py"] = (
            f"def value_{index}():\n    return {index}\n"
        )
    return _produce(tmp_path, baseline, candidate)


def _changed_lines(excerpt: str) -> list[str]:
    return [
        line
        for line in excerpt.splitlines(keepends=True)
        if line.startswith(("@@", "+", "-"))
    ]


def _context_runs(excerpt: str) -> list[int]:
    runs: list[int] = []
    current = 0
    for line in excerpt.splitlines(keepends=True):
        if line.startswith(" "):
            current += 1
            continue
        if current:
            runs.append(current)
        current = 0
    if current:
        runs.append(current)
    return runs


def test_large_candidate_with_small_diff_builds_packet_within_bound(tmp_path: Path):
    hashes, evidence, worktree = _large_candidate(tmp_path)
    assert (worktree / LARGE_JSON_PATH).stat().st_size > 4 * 1024 * 1024

    packet = _build(hashes, evidence)

    assert len(quality_reviewer._canonical_bytes(packet)) <= PACKET_BOUND
    assert len(packet["candidate"]["source_evidence"]) == 55


def test_large_json_file_is_carried_by_path_size_and_sha256_only(tmp_path: Path):
    hashes, evidence, worktree = _large_candidate(tmp_path)
    json_body = (worktree / LARGE_JSON_PATH).read_bytes()

    packet = _build(hashes, evidence)
    row = _row(packet, LARGE_JSON_PATH)

    assert row["candidate_sha256"] == _sha(json_body)
    assert row["source_bytes"] == len(json_body)
    assert row["excerpt"] == ""
    assert row["omission_reason"].split(SEPARATOR)[-1] == "data_file_omitted"
    assert row["diff_complete"] is False
    assert "a" * 1000 not in json.dumps(packet)


def test_packet_refusal_names_measured_bytes_and_limit(tmp_path: Path):
    packet_path = tmp_path / "packet.json"
    packet_path.write_bytes(b"x" * 2048)

    with pytest.raises(ReviewerEvidenceError) as caught:
        quality_reviewer.verify_review_packet_candidate(
            packet_path, tmp_path, max_packet_bytes=1024
        )

    assert str(caught.value) == "quality_review_packet_too_large:bytes=2048:limit=1024"


def test_char_bound_refusal_labels_its_unit_honestly():
    assert quality_reviewer.packet_too_large_refusal(5, 4, unit="chars") == (
        "quality_review_packet_too_large:chars=5:limit_chars=4"
    )
    assert quality_reviewer.packet_too_large_refusal(5, 4) == (
        "quality_review_packet_too_large:bytes=5:limit=4"
    )


def test_multi_hunk_diff_over_the_per_path_bound_keeps_every_changed_line(
    tmp_path: Path,
):
    changed = frozenset({1000, 3000, 5000})
    hashes, evidence, _ = _produce(
        tmp_path,
        {CODE_PATH: _table(6000)},
        {CODE_PATH: _table(6000, changed)},
        context_lines=400,
        path_max=_WIDE,
        total_max=4 * _WIDE,
    )
    produced = evidence[CODE_PATH]["excerpt"]
    assert produced.count("@@ path:") == 3
    assert len(produced) > PER_PATH_CHARS

    packet = _build(hashes, evidence)
    row = _row(packet, CODE_PATH)
    excerpt = row["excerpt"]

    assert len(quality_reviewer._canonical_bytes(packet)) <= PACKET_BOUND
    assert len(excerpt) <= PER_PATH_CHARS
    # Every header and every '+'/'-' line survives, in order.
    assert _changed_lines(excerpt) == _changed_lines(produced)
    for index in changed:
        assert f"-ROW_{index:05d} = old_{index}\n" in excerpt
        assert f"+ROW_{index:05d} = new_{index}\n" in excerpt
    # At most CONTEXT context lines on each side; one marker per dropped run.
    assert all(run <= CONTEXT for run in _context_runs(excerpt))
    assert excerpt.count(MARKER) == 6
    assert f" ROW_{1000 - CONTEXT:05d} = old_{1000 - CONTEXT}\n" in excerpt
    assert f"ROW_{1000 - CONTEXT - 1:05d}" not in excerpt
    assert row["omission_reason"] == "hunks_with_context"
    assert row["diff_complete"] is False


def test_added_data_file_in_production_form_passes_the_integrity_check(
    tmp_path: Path,
):
    path = "data/added.json"
    # NF-2026-02450: over the added-data-file keep bound, so still omitted.
    hashes, evidence, worktree = _produce(
        tmp_path, {}, {path: _json_lines(3000)}, path_max=_WIDE, total_max=4 * _WIDE
    )
    produced = evidence[path]
    assert produced["source_bytes"] > quality_reviewer.MAX_ADDED_DATA_FILE_KEEP_BYTES
    # An added file's unified diff is larger than the file itself.
    assert produced["excerpt"].startswith("@@ path:")
    assert produced["excerpt_bytes"] > produced["source_bytes"]
    assert len(produced["excerpt"]) > PER_PATH_CHARS

    row = _row(_build(hashes, evidence), path)

    assert row["excerpt"] == ""
    assert row["omission_reason"] == "data_file_omitted"
    assert row["excerpt_bytes"] == produced["excerpt_bytes"]
    assert row["source_bytes"] == produced["source_bytes"]
    # Carried by path, size and sha256 even though its content is omitted.
    assert row["path"] == path
    assert row["candidate_sha256"] == _sha((worktree / path).read_bytes())


def test_added_data_file_under_the_keep_bound_keeps_its_whole_content(
    tmp_path: Path,
):
    # NF-2026-02450: an added data file between the 8 KB data bound and the
    # 64 KB keep bound is no longer reduced to its digest.
    path = "eval/added.json"
    hashes, evidence, worktree = _produce(
        tmp_path, {}, {path: _json_lines(1000)}, path_max=_WIDE, total_max=4 * _WIDE
    )
    produced = evidence[path]
    body = (worktree / path).read_bytes()
    assert DATA_CHARS < len(produced["excerpt"])
    assert len(body) <= quality_reviewer.MAX_ADDED_DATA_FILE_KEEP_BYTES

    row = _row(_build(hashes, evidence), path)

    assert row["excerpt"] == produced["excerpt"]
    assert "omission_reason" not in row
    assert row["diff_complete"] is True
    assert row["candidate_sha256"] == _sha(body)
    assert row["source_bytes"] == len(body)


def test_added_code_file_over_the_bound_is_refused_by_size_not_integrity(
    tmp_path: Path,
):
    path = "src/pkg/added_big.py"
    hashes, evidence, _ = _produce(
        tmp_path, {}, {path: _table(2000)}, path_max=_WIDE, total_max=4 * _WIDE
    )
    excerpt = evidence[path]["excerpt"]
    assert evidence[path]["excerpt_bytes"] > evidence[path]["source_bytes"]
    assert len(excerpt) > PER_PATH_CHARS

    with pytest.raises(ReviewerEvidenceError) as caught:
        _build(hashes, evidence)

    assert str(caught.value) == quality_reviewer.packet_too_large_refusal(
        len(excerpt), PER_PATH_CHARS, unit="chars"
    )


def test_large_data_file_keeps_its_hunks_when_they_fit_the_data_bound(
    tmp_path: Path,
):
    path = "data/table.json"
    hashes, evidence, _ = _produce(
        tmp_path,
        {path: _json_lines(3000)},
        {path: _json_lines(3000, frozenset({1500}))},
        context_lines=400,
        path_max=_WIDE,
        total_max=4 * _WIDE,
    )
    assert DATA_CHARS < len(evidence[path]["excerpt"]) <= PER_PATH_CHARS

    row = _row(_build(hashes, evidence), path)

    assert row["omission_reason"] == "hunks_with_context"
    assert len(row["excerpt"]) <= DATA_CHARS
    assert '+  "k01500": "changed_1500",\n' in row["excerpt"]
    assert '-  "k01500": "value_1500",\n' in row["excerpt"]


def test_policy_file_under_aiworkhub_is_never_dropped(tmp_path: Path):
    path = ".aiworkhub/quality.json"
    hashes, evidence, _ = _produce(
        tmp_path,
        {path: _json_lines(3000)},
        {path: _json_lines(3000, frozenset({1500}))},
        context_lines=400,
        path_max=_WIDE,
        total_max=4 * _WIDE,
    )
    produced = evidence[path]["excerpt"]
    assert DATA_CHARS < len(produced) <= PER_PATH_CHARS

    row = _row(_build(hashes, evidence), path)

    assert row["excerpt"] == produced
    assert "omission_reason" not in row
    assert row["diff_complete"] is True


def test_reduction_appends_to_an_existing_omitted_hunk_count(tmp_path: Path):
    hashes, evidence, _ = _produce(
        tmp_path,
        {CODE_PATH: _table(8000)},
        {CODE_PATH: _table(8000, frozenset({1000, 4000, 7000}))},
        context_lines=600,
        path_max=40 * 1024,
        total_max=4 * _WIDE,
    )
    produced = evidence[CODE_PATH]
    assert produced["omission_reason"].startswith("changed_hunks_omitted:")
    assert len(produced["excerpt"]) > PER_PATH_CHARS

    row = _row(_build(hashes, evidence), CODE_PATH)

    assert row["omission_reason"] == (
        produced["omission_reason"] + SEPARATOR + "hunks_with_context"
    )
    assert quality_reviewer._omitted_hunks_in_reason(row["omission_reason"]) == int(
        produced["omission_reason"].split(":", 1)[1]
    )
    assert row["diff_complete"] is False


def test_launch_packet_path_gets_past_packet_build_for_one_oversized_file(
    tmp_path: Path,
):
    # Production producer limits: one ~650 KB changed file, a one-line diff.
    hashes, evidence, worktree = _produce(
        tmp_path,
        {CODE_PATH: _table(30_000)},
        {CODE_PATH: _table(30_000, frozenset({15_000}))},
    )
    assert (worktree / CODE_PATH).stat().st_size > PER_PATH_CHARS
    packet = _build(hashes, evidence)
    runtime = tmp_path / "home" / "task_mcp_worker_runtime"
    runtime.mkdir(parents=True)
    packet_path = runtime / "quality_review_packet.json"
    # The launcher's own writer, then the packet verification prewarm runs
    # first (the step a size refusal would come from).
    process_launcher.write_json_0600(packet_path, packet)
    assert packet_path.stat().st_size <= PACKET_BOUND

    _, request_id, _, _, changed = (
        worker_ai_tools_mcp._verify_quality_review_packet_binding(packet_path, worktree)
    )

    assert request_id == "req-nf01007"
    assert [row["path"] for row in changed] == [CODE_PATH]


def test_reducer_splits_only_on_newline_so_a_changed_line_stays_whole():
    # One '+' line holding bare \r is still one changed line, never context.
    body = "+a" + "\r x" * 5 + "\n"
    excerpt = "@@ -1,16 +1,16 @@\n" + " ctx\n" * 8 + body + " ctx\n" * 8
    reduced = quality_reviewer._hunks_with_context(excerpt)
    assert reduced is not None
    assert body in reduced
    assert reduced.count(MARKER) == 2
