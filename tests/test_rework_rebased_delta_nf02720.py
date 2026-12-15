"""NF-2026-02720: a rework rebased onto a moved base reviews only the worker's own change.

The predecessor ran on base A and changed hunk H in file F.  Main then added an
unrelated hunk G to F (base B) and the rework, launched on B, kept H byte for
byte.  The two candidates' F hashes differ only by G, so a tree / full-file
hash comparison presented G as worker work.  The delta must instead compare
each attempt's own diff against its own base_oid and name both bases.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import mcp_summary_folds, process_launcher, quality_reviewer

F = "src/mod.py"
G_MARKER = "MAIN_ONLY_G_MARKER"

FILLER = "".join(f"filler_{index} = {index}\n" for index in range(12))
BASE_A = "import os\n\n" + FILLER + "def h():\n    return 1\n"
# Main's unrelated hunk G sits above H, so H's @@ numbers shift on base B.
BASE_B = f"import os\nimport sys  # {G_MARKER}\n\n" + FILLER + "def h():\n    return 1\n"
# Main's G lands inside H's three-line context window instead.
BASE_B_ADJACENT = "import os\n\n" + FILLER + f"# {G_MARKER}\ndef h():\n    return 1\n"


def _with_h(base: str) -> str:
    return base.replace("    return 1\n", "    return 2\n")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Authority:
    """The authority repo's object store, keyed by base_oid.

    Stands in for ``git show <base_oid>:<path>`` (the sandbox refuses
    ``git init``), behind the exact ``_git_base_reader(repo, oid)`` seam the
    launcher calls, so the wiring under test is the production one.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.commits: dict[str, dict[str, str]] = {}
        self.reads: list[tuple[str, str]] = []

    def __str__(self) -> str:
        return str(self.root)

    def reader(self, repo: Path, base_oid: str):
        assert Path(repo) == self.root, "base bytes must come from the authority repo"

        def read(relative: str) -> str | None:
            self.reads.append((base_oid, relative))
            if base_oid not in self.commits:
                raise OSError("git_ls_tree_failed:128")
            return self.commits[base_oid].get(relative)

        return read


def _commit(repo: _Authority, text: str, message: str) -> str:
    oid = hashlib.sha1(f"{message}\0{text}".encode()).hexdigest()  # noqa: S324 -- an oid, not a secret
    repo.commits[oid] = {F: text}
    return oid


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Authority:
    authority = _Authority(tmp_path / "authority")
    monkeypatch.setattr(process_launcher, "_git_base_reader", authority.reader)
    return authority


def _candidate(tmp_path: Path, text: str) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "candidate"
    target = root / F
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
    return root, {F: _sha(text.encode("utf-8"))}


def _candidate_delta(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    *,
    predecessor_text: str,
    predecessor_base: str,
    candidate_root: Path,
    candidate_hashes: dict[str, str],
    rework_base: str,
) -> dict:
    predecessor_bytes = predecessor_text.encode("utf-8")

    def verified(**kwargs):
        assert kwargs["expected_path_hashes"] == {F: _sha(predecessor_bytes)}
        return {F: predecessor_bytes}

    monkeypatch.setattr(
        process_launcher._worker_workspace, "verify_rework_delta_artifact", verified
    )
    card = {
        "allowed_writes": [F],
        "rework_predecessor": {
            "request_id": "req0",
            "task_id": "task1",
            "claim_epoch": 1,
            "changed_path_hashes": {F: _sha(predecessor_bytes)},
            "delta_artifact": {"path": "sealed.json", "digest": "0" * 64},
            "workspace": {"request_id": "req0", "base_oid": predecessor_base},
        },
    }
    workspace = SimpleNamespace(path=str(candidate_root), base_oid=rework_base)
    delta = process_launcher.ProcessManager._quality_review_candidate_delta(
        SimpleNamespace(repo=str(repo)), card, candidate_hashes, workspace
    )
    assert delta is not None
    return delta


def _prompt(delta: dict, candidate_hashes: dict[str, str]) -> str:
    packet = quality_reviewer.build_review_packet(
        request_id="req1",
        task_id="task1",
        claim_epoch=2,
        worker_provider="adapter-a",
        changed_path_hashes=candidate_hashes,
        candidate_delta=delta,
    )
    assert packet["candidate"]["delta"]["predecessor_base_oid"] == delta["predecessor_base_oid"]
    assert packet["candidate"]["delta"]["rework_base_oid"] == delta["rework_base_oid"]
    return quality_reviewer.build_review_prompt(packet, lens="correctness")


def _worker_lines(hunk: str) -> list[str]:
    return [
        line
        for line in hunk.splitlines()
        if line[:1] in {"+", "-"} and not line.startswith(("+++", "---"))
    ]


@pytest.mark.parametrize("base_b", [BASE_B, BASE_B_ADJACENT], ids=["g-above-h", "g-in-h-context"])
def test_rebased_rework_keeping_h_reports_no_change_and_never_shows_g(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_b: str
) -> None:
    base_a = _commit(git_repo, BASE_A, "base A")
    base_b_oid = _commit(git_repo, base_b, "main adds unrelated hunk G")
    root, hashes = _candidate(tmp_path, _with_h(base_b))
    predecessor_text = _with_h(BASE_A)
    # The bug's precondition: the full-file hashes differ only by main's G.
    assert hashes[F] != _sha(predecessor_text.encode("utf-8"))

    delta = _candidate_delta(
        monkeypatch,
        git_repo,
        predecessor_text=predecessor_text,
        predecessor_base=base_a,
        candidate_root=root,
        candidate_hashes=hashes,
        rework_base=base_b_oid,
    )

    assert delta["rework_delta_complete"] is True
    assert delta["paths"][F]["rework_hunks"] == ""
    assert delta["paths"][F]["unchanged_since_reviewed"] is True
    assert delta["predecessor_base_oid"] == base_a
    assert delta["rework_base_oid"] == base_b_oid
    assert G_MARKER not in json.dumps(delta)

    prompt = _prompt(delta, hashes)
    assert "REBASED REWORK" in prompt
    assert f"predecessor_base_oid {base_a}" in prompt
    assert f"rework_base_oid {base_b_oid}" in prompt
    assert G_MARKER not in prompt
    # Each attempt was diffed against its own base, read from the authority repo.
    assert {oid for oid, _ in git_repo.reads} == {base_a, base_b_oid}


def test_rebased_rework_that_changes_h_shows_only_its_own_diff(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_a = _commit(git_repo, BASE_A, "base A")
    base_b_oid = _commit(git_repo, BASE_B_ADJACENT, "main adds unrelated hunk G")
    root, hashes = _candidate(
        tmp_path, BASE_B_ADJACENT.replace("    return 1\n", "    return 3\n")
    )

    delta = _candidate_delta(
        monkeypatch,
        git_repo,
        predecessor_text=_with_h(BASE_A),
        predecessor_base=base_a,
        candidate_root=root,
        candidate_hashes=hashes,
        rework_base=base_b_oid,
    )

    hunk = delta["paths"][F]["rework_hunks"]
    assert delta["paths"][F]["unchanged_since_reviewed"] is False
    assert _worker_lines(hunk) == ["-    return 1", "+    return 3"]
    assert not any(G_MARKER in line for line in _worker_lines(hunk))


def test_rebased_rework_with_the_same_lines_elsewhere_is_a_change(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical -/+ text placed in another function is not the same change."""
    base = "def f():\n    pass\n\n" + FILLER + "def h():\n    pass\n"
    base_b = f"# {G_MARKER}\n" + base  # main only prepends G
    base_a = _commit(git_repo, base, "base A")
    base_b_oid = _commit(git_repo, base_b, "main adds unrelated hunk G")
    predecessor_text = base.replace("def f():\n", "def f():\n    check()\n")
    root, hashes = _candidate(
        tmp_path, base_b.replace("def h():\n", "def h():\n    check()\n")
    )

    delta = _candidate_delta(
        monkeypatch,
        git_repo,
        predecessor_text=predecessor_text,
        predecessor_base=base_a,
        candidate_root=root,
        candidate_hashes=hashes,
        rework_base=base_b_oid,
    )

    assert delta["paths"][F]["unchanged_since_reviewed"] is False
    assert _worker_lines(delta["paths"][F]["rework_hunks"]) == ["+    check()"]


def test_rebased_crlf_worktree_diffs_only_the_workers_lines(tmp_path: Path) -> None:
    """An LF base object under a CRLF worktree must not turn every line into '+'."""
    crlf = _with_h(BASE_B).replace("\n", "\r\n").replace("return 2", "return 3")
    root, hashes = _candidate(tmp_path, crlf)
    bases = {"A": BASE_A.encode(), "B": BASE_B.encode()}

    hunks = quality_reviewer.rework_delta_hunks(
        {F: _with_h(BASE_A).replace("\n", "\r\n").encode()},
        root,
        hashes,
        predecessor_base=lambda _path: bases["A"],
        candidate_base=lambda _path: bases["B"],
    )

    assert [line for line in hunks[F].split("\n") if line[:1] in {"+", "-"}][2:] == [
        "-    return 1\r",
        "+    return 3\r",
    ]


def test_rebased_rework_whose_base_cannot_be_read_fails_closed(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_a = _commit(git_repo, BASE_A, "base A")
    root, hashes = _candidate(tmp_path, _with_h(BASE_B))

    delta = _candidate_delta(
        monkeypatch,
        git_repo,
        predecessor_text=_with_h(BASE_A),
        predecessor_base=base_a,
        candidate_root=root,
        candidate_hashes=hashes,
        rework_base="f" * 40,  # not an object in the authority repo
    )

    assert delta["rework_delta_complete"] is False
    assert delta["rework_delta_fallback_reason"] == "rework_hunks_unavailable"
    assert delta["paths"][F]["unchanged_since_reviewed"] is False
    assert "rework_hunks" not in delta["paths"][F]
    assert delta["predecessor_base_oid"] == base_a


def test_unmoved_base_keeps_todays_delta_exactly(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_a = _commit(git_repo, BASE_A, "base A")
    predecessor_text = _with_h(BASE_A)
    candidate_text = BASE_A.replace("    return 1\n", "    return 3\n")
    root, hashes = _candidate(tmp_path, candidate_text)

    def explode(*_args, **_kwargs):
        raise AssertionError("an unmoved base must not read any base")

    monkeypatch.setattr(process_launcher, "_git_base_reader", explode)
    delta = _candidate_delta(
        monkeypatch,
        git_repo,
        predecessor_text=predecessor_text,
        predecessor_base=base_a,
        candidate_root=root,
        candidate_hashes=hashes,
        rework_base=base_a,
    )

    expected_hunk = "".join(
        difflib.unified_diff(
            predecessor_text.splitlines(keepends=True),
            candidate_text.splitlines(keepends=True),
            n=3,
        )
    )
    assert delta == {
        "predecessor_request_id": "req0",
        "paths": {
            F: {
                "unchanged_since_reviewed": False,
                "predecessor_sha256": _sha(predecessor_text.encode("utf-8")),
                "rework_hunks": expected_hunk,
            }
        },
        "rework_delta_complete": True,
    }
    packet = quality_reviewer.build_review_packet(
        request_id="req1",
        task_id="task1",
        claim_epoch=2,
        worker_provider="adapter-a",
        changed_path_hashes=hashes,
        candidate_delta=delta,
    )
    assert "predecessor_base_oid" not in packet["candidate"]["delta"]
    assert "REBASED REWORK" not in quality_reviewer.build_review_prompt(
        packet, lens="correctness"
    )


def test_rework_delta_hunks_without_base_readers_is_unchanged(tmp_path: Path) -> None:
    root, hashes = _candidate(tmp_path, _with_h(BASE_B))
    predecessor = {F: _with_h(BASE_A).encode("utf-8")}

    plain = quality_reviewer.rework_delta_hunks(predecessor, root, hashes)

    # Today's tree comparison: G is a '+' line, which is exactly why a moved
    # base must never take this path.
    assert any(G_MARKER in line for line in _worker_lines(plain[F]))


def test_packet_refuses_half_or_equal_base_oids() -> None:
    digest = _sha(b"x\n")
    row = {"unchanged_since_reviewed": False, "predecessor_sha256": None}
    for extra in (
        {"predecessor_base_oid": "a" * 40},
        {"predecessor_base_oid": "a" * 40, "rework_base_oid": "a" * 40},
        {"predecessor_base_oid": "A" * 40, "rework_base_oid": "b" * 40},
    ):
        with pytest.raises(quality_reviewer.ReviewerEvidenceError):
            quality_reviewer.build_review_packet(
                request_id="req1",
                task_id="task1",
                claim_epoch=2,
                worker_provider="adapter-a",
                changed_path_hashes={F: digest},
                candidate_delta={
                    "predecessor_request_id": "req0",
                    "paths": {F: row},
                    **extra,
                },
            )


def test_rework_predecessor_fold_names_both_base_oids_only_when_they_differ() -> None:
    predecessor = {
        "request_id": "req0",
        "task_id": "task1",
        "changed_path_hashes": {F: "0" * 64},
        "rework_delta": {"schema_id": "aiworkhub.rework_delta_descriptor.v1"},
        "workspace": {"request_id": "req0", "base_oid": "a" * 40},
    }

    moved = mcp_summary_folds.fold_rework_predecessor(predecessor, rework_base_oid="b" * 40)
    same = mcp_summary_folds.fold_rework_predecessor(predecessor, rework_base_oid="a" * 40)
    card = mcp_summary_folds.fold_task_card_facts(
        {
            "rework_predecessor": predecessor,
            "terminal_review": {"evidence": {"workspace": {"base_oid": "b" * 40}}},
        }
    )

    assert moved["outcome"] == "delta_reused"
    assert moved["predecessor_base_oid"] == "a" * 40
    assert moved["rework_base_oid"] == "b" * 40
    assert "predecessor_base_oid" not in same and "rework_base_oid" not in same
    assert "predecessor_base_oid" not in mcp_summary_folds.fold_rework_predecessor(predecessor)
    assert card["rework_predecessor"]["predecessor_base_oid"] == "a" * 40
    assert card["rework_predecessor"]["rework_base_oid"] == "b" * 40
