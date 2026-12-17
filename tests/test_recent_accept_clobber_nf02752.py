"""NF-2026-02752: flag a candidate that silently undoes a recent accept's lines.

A temp git repository holds a base commit, then an accept commit carrying the
``AIWorkHub-Task:``/``AIWorkHub-Request:`` trailers accept_commit writes. The
candidate worktree is a plain directory built on the older base.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import auto_accept_lane, completion_inbox, promotion_merge  # noqa: E402
from aiworkhub import recent_accept_clobber as clobber  # noqa: E402

REL = "pkg/mod.py"
BASE_TEXT = "alpha\nbeta\ngamma\ndelta\nepsilon\n"
ACCEPT_TEXT = "alpha\nbeta\naccepted_line = 1\ngamma\ndelta\nepsilon\n"
ACCEPT_MESSAGE = (
    "accept T-ACCEPT\n\nAIWorkHub-Task: T-ACCEPT\nAIWorkHub-Request: R-ACCEPT\n"
)


def _git(repo: Path, *argv: str) -> str:
    result = subprocess.run(
        [
            "git", "-c", "core.autocrlf=false", "-c", "user.name=clobber-test",
            "-c", "user.email=clobber-test@example.invalid", "-c", "commit.gpgsign=false",
            *argv,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, f"git {argv}: {result.returncode}: {result.stderr}"
    return result.stdout.strip()


def _commit(repo: Path, text: str, message: str) -> str:
    path = repo / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    _git(repo, "add", REL)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _candidate(tmp_path: Path, text: str) -> Path:
    root = tmp_path / "candidate"
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / REL).write_bytes(text.encode("utf-8"))
    return root


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Hermetic: no host system/global git config reaches the fixture or the detector.
    global_config = tmp_path / "gitconfig"
    global_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    root = tmp_path / "canonical"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _accepted(repo: Path, accept_text: str = ACCEPT_TEXT) -> tuple[str, str]:
    """``(base, accept)`` commits: the candidate's base and a later accept."""
    base = _commit(repo, BASE_TEXT, "base")
    accept = _commit(repo, accept_text, ACCEPT_MESSAGE)
    return base, accept


def test_candidate_reverting_a_later_accepts_added_line_is_a_finding(
    repo: Path, tmp_path: Path
) -> None:
    base, accept = _accepted(repo)
    # The recorded merge ancestor already carries the accept (it was canonical at
    # launch) while the candidate, built on the older base, does not: the merge
    # is conflict-free and takes the candidate's side.
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    candidate = _candidate(tmp_path, BASE_TEXT.replace("epsilon", "EPSILON"))

    section = clobber.detect(
        repo, base_oid=base, candidate_root=candidate, changed=[REL],
        ancestor_blobs={REL: ancestor},
    )

    assert section["state"] == clobber.STATE_CLOBBER
    assert section["notes"] == []
    assert section["findings"] == [{
        "kind": clobber.FINDING_KIND,
        "task_id": "T-ACCEPT",
        "request_id": "R-ACCEPT",
        "commit": accept,
        "path": REL,
        "line_start": 3,
        "line_end": 3,
    }]
    refusal = clobber.lane_refusal(clobber.packet_section({clobber.PREVIEW_KEY: section}))
    assert refusal == f"{clobber.FINDING_KIND}:T-ACCEPT:{REL}:3-3"


def test_candidate_restoring_a_changed_lines_pre_accept_content_is_a_finding(
    repo: Path, tmp_path: Path
) -> None:
    base, accept = _accepted(repo, BASE_TEXT.replace("gamma", "gamma_v2"))
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    candidate = _candidate(tmp_path, BASE_TEXT + "zeta\n")

    section = clobber.detect(
        repo, base_oid=base, candidate_root=candidate, changed=[REL],
        ancestor_blobs={REL: ancestor},
    )

    found = [(row["task_id"], row["line_start"], row["line_end"]) for row in section["findings"]]
    assert found == [("T-ACCEPT", 3, 3)]


def test_candidate_editing_a_different_hunk_of_the_same_file_is_clear(
    repo: Path, tmp_path: Path
) -> None:
    base, accept = _accepted(repo)
    edited = BASE_TEXT.replace("epsilon", "EPSILON")

    # Merged against its own base: the accept's line survives the merge.
    from_base = clobber.detect(
        repo, base_oid=base, candidate_root=_candidate(tmp_path, edited), changed=[REL]
    )
    assert from_base["state"] == clobber.STATE_CLEAR
    assert from_base["findings"] == [] and from_base["notes"] == []
    assert from_base["accept_commits_checked"] == 1

    # Built with the accept's line and editing elsewhere: nothing is undone.
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    kept = clobber.detect(
        repo, base_oid=base,
        candidate_root=_candidate(tmp_path, ACCEPT_TEXT.replace("epsilon", "EPSILON")),
        changed=[REL], ancestor_blobs={REL: ancestor},
    )
    assert kept["state"] == clobber.STATE_CLEAR and kept["findings"] == []
    assert clobber.lane_refusal(kept) == ""


def test_no_intervening_accept_is_clear(repo: Path, tmp_path: Path) -> None:
    _base, accept = _accepted(repo)
    candidate = _candidate(tmp_path, BASE_TEXT.replace("epsilon", "EPSILON"))

    # Base is HEAD: no commit since the candidate's base at all.
    at_head = clobber.detect(repo, base_oid=accept, candidate_root=candidate, changed=[REL])
    assert at_head["state"] == clobber.STATE_CLEAR
    assert at_head["accept_commits_checked"] == 0

    # A later commit without the accept trailers is not an accepted card.
    plain = _commit(repo, ACCEPT_TEXT + "plain_line\n", "a manual commit")
    ancestor = _git(repo, "rev-parse", f"{plain}:{REL}")
    manual = clobber.detect(
        repo, base_oid=accept, candidate_root=_candidate(tmp_path, ACCEPT_TEXT),
        changed=[REL], ancestor_blobs={REL: ancestor},
    )
    assert manual["state"] == clobber.STATE_CLEAR and manual["findings"] == []


def test_unreadable_history_is_a_named_note_never_a_pass(repo: Path, tmp_path: Path) -> None:
    _accepted(repo)
    candidate = _candidate(tmp_path, BASE_TEXT)

    unknown = clobber.detect(repo, base_oid="0" * 40, candidate_root=candidate, changed=[REL])
    assert unknown["state"] == clobber.STATE_UNAVAILABLE
    assert unknown["notes"] and unknown["notes"][0].startswith(f"{clobber.NOTE_UNAVAILABLE}:")

    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    missing = clobber.detect(
        not_a_repo, base_oid="1" * 40, candidate_root=candidate, changed=[REL]
    )
    assert missing["state"] == clobber.STATE_UNAVAILABLE

    unrecorded = clobber.preview_section(repo, {}, [REL])
    assert unrecorded["notes"] == [f"{clobber.NOTE_UNAVAILABLE}:workspace_unavailable"]
    assert clobber.lane_refusal(unrecorded).startswith(f"{clobber.NOTE_UNAVAILABLE}:")
    # Nothing changed: nothing to clobber, and no git spawned.
    assert clobber.preview_section(repo, {}, [])["state"] == clobber.STATE_CLEAR


def _packet() -> dict[str, Any]:
    """The clean low-risk packet of tests/test_auto_accept_lane_nf02103.py."""
    return {
        "ok": True,
        "risk": {"effective_tier": "low", "required_reviewer_lenses": ["correctness"]},
        "gates": {
            "quality_gate_passed": True,
            "worker_mcp_gate": {
                "present": True, "gated": True, "satisfied": True,
                "receipt_conformance_blocking": False,
            },
            "destructive_diff_checks": [],
        },
        "review": {
            "lenses": [{
                "lens": "correctness", "usable": True, "required": True, "selected": True,
                "finding_count": 0, "observation_count": 0,
            }],
            "findings": [],
            "observations": [],
            "refine_required": False,
        },
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "truncation": {"dropped_sections": []},
        "diff": {"changed_path_count": 1},
        auto_accept_lane.PACKET_AUTO_SCOPE_TESTS: [],
    }


FINDING = {
    "kind": clobber.FINDING_KIND, "task_id": "T-ACCEPT", "request_id": "R-ACCEPT",
    "commit": "a" * 40, "path": REL, "line_start": 3, "line_end": 4,
}


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ({"state": clobber.STATE_CLEAR, "findings": [], "notes": []}, None),
        (
            {"state": clobber.STATE_CLOBBER, "findings": [FINDING], "notes": []},
            f"{auto_accept_lane.REASON_RECENT_ACCEPT_CLOBBER}:T-ACCEPT:{REL}:3-4",
        ),
        (
            {"state": clobber.STATE_UNAVAILABLE, "findings": [],
             "notes": [f"{clobber.NOTE_UNAVAILABLE}:git_history_unreadable"]},
            f"{auto_accept_lane.REASON_CLOBBER_CHECK_UNAVAILABLE}:git_history_unreadable",
        ),
        ("garbage", f"{auto_accept_lane.REASON_CLOBBER_CHECK_UNAVAILABLE}:malformed"),
    ],
)
def test_lane_refuses_a_clobber_finding_with_a_named_reason(
    section: Any, expected: str | None
) -> None:
    packet = _packet()
    packet[auto_accept_lane.PACKET_RECENT_ACCEPT_CLOBBER] = section
    eligible, reasons = auto_accept_lane.eligibility(packet)
    if expected is None:
        assert (eligible, reasons) == (True, [])
    else:
        assert (eligible, reasons) == (False, [expected])
        assert reasons[0].split(":", 1)[0] in auto_accept_lane.ELIGIBILITY_REASONS
    # A packet built elsewhere, without the key, is decided as before.
    assert auto_accept_lane.eligibility(_packet()) == (True, [])


class _PreviewManager:
    def __init__(self, preview: dict[str, Any]) -> None:
        self._preview = preview

    def accept_preview(self, _request_id: str, _task_id: str) -> dict[str, Any]:
        return self._preview


def test_build_review_packet_carries_the_preview_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(completion_inbox, "review_packet", lambda *_a, **_k: _packet())
    monkeypatch.setattr(auto_accept_lane, "auto_scope_packet_facts", lambda *_a: {})
    preview = {
        "evaluated": True, "blocked": False, "blockers": [], "reviewer_request_ids": [],
        clobber.PREVIEW_KEY: {"state": clobber.STATE_CLOBBER, "findings": [FINDING], "notes": []},
    }
    packet = auto_accept_lane.build_review_packet(
        _PreviewManager(preview), request_id="R-1", task_id="T-1"
    )
    assert packet[auto_accept_lane.PACKET_RECENT_ACCEPT_CLOBBER] == {
        "state": clobber.STATE_CLOBBER, "findings": [FINDING], "notes": [],
    }
    eligible, reasons = auto_accept_lane.eligibility(packet)
    assert eligible is False
    assert reasons == [f"{auto_accept_lane.REASON_RECENT_ACCEPT_CLOBBER}:T-ACCEPT:{REL}:3-4"]


def _changed_accept(repo: Path) -> tuple[str, str, str]:
    """``(base, accept, ancestor blob)``: the accept changes line 3 ``gamma`` to ``gamma_v2``."""
    base, accept = _accepted(repo, BASE_TEXT.replace("gamma", "gamma_v2"))
    return base, accept, _git(repo, "rev-parse", f"{accept}:{REL}")


def _detect(repo: Path, base: str, candidate: Path, ancestor: str) -> dict[str, Any]:
    return clobber.detect(
        repo, base_oid=base, candidate_root=candidate, changed=[REL],
        ancestor_blobs={REL: ancestor},
    )


def _rows(section: dict[str, Any]) -> list[tuple[str, int, int]]:
    return [(row["task_id"], row["line_start"], row["line_end"]) for row in section["findings"]]


def test_restoring_a_pre_accept_line_while_editing_its_neighbour_is_a_finding(
    repo: Path, tmp_path: Path
) -> None:
    base, accept, ancestor = _changed_accept(repo)
    # One replace hunk: ``beta`` -> ``BETA`` (new) and ``gamma_v2`` -> ``gamma`` (restored).
    candidate = _candidate(tmp_path, BASE_TEXT.replace("beta", "BETA"))

    section = _detect(repo, base, candidate, ancestor)

    assert section["notes"] == []
    assert _rows(section) == [("T-ACCEPT", 3, 3)]
    assert section["findings"][0]["commit"] == accept


def test_dropping_an_added_line_while_editing_its_neighbour_is_a_finding(
    repo: Path, tmp_path: Path
) -> None:
    # The accept adds ``accepted_line = 1`` directly after ``beta``.
    base, accept = _accepted(repo)
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    # One replace hunk: ``beta`` -> ``BETA`` drops the accept's added line with it.
    candidate = _candidate(tmp_path, BASE_TEXT.replace("beta", "BETA"))

    section = _detect(repo, base, candidate, ancestor)

    assert section["notes"] == []
    assert section["state"] == clobber.STATE_CLOBBER
    assert [(row["path"], row["commit"]) for row in section["findings"]] == [(REL, accept)]
    assert _rows(section) == [("T-ACCEPT", 3, 3)]


def test_dropping_a_line_added_beside_a_changed_line_is_a_finding(
    repo: Path, tmp_path: Path
) -> None:
    # One accept replace hunk: ``gamma`` -> ``gamma_v2`` plus a new ``added_line``.
    base, accept = _accepted(repo, BASE_TEXT.replace("gamma", "gamma_v2\nadded_line"))
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    # A stale rewrite of the changed line drops the added line with it.
    candidate = _candidate(tmp_path, BASE_TEXT.replace("gamma", "gamma_v3"))

    section = _detect(repo, base, candidate, ancestor)

    assert section["notes"] == []
    assert section["state"] == clobber.STATE_CLOBBER
    assert _rows(section) == [("T-ACCEPT", 4, 4)]
    assert section["findings"][0]["commit"] == accept


def test_unreadable_pre_accept_blob_is_a_note_and_a_finding(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, _accept, ancestor = _changed_accept(repo)
    candidate = _candidate(tmp_path, BASE_TEXT.replace("gamma", "gamma_v3"))
    # Readable: new content is not a restore of the pre-accept line.
    assert _detect(repo, base, candidate, ancestor)["state"] == clobber.STATE_CLEAR

    real = clobber._base_blob

    def _pre_accept_unreadable(repo_path: Path, rev: str, rel: str) -> bytes | None:
        return None if rev.endswith("^") else real(repo_path, rev, rel)

    monkeypatch.setattr(clobber, "_base_blob", _pre_accept_unreadable)
    section = _detect(repo, base, candidate, ancestor)

    assert section["notes"] == [f"{clobber.NOTE_UNAVAILABLE}:pre_accept_unreadable:{REL}"]
    assert _rows(section) == [("T-ACCEPT", 3, 3)]
    assert section["state"] == clobber.STATE_CLOBBER


def test_restoring_the_base_line_over_two_chained_accepts_is_a_finding(repo: Path, tmp_path: Path) -> None:
    base, _first = _accepted(repo, BASE_TEXT.replace("gamma", "gamma_v2"))
    second = _commit(repo, BASE_TEXT.replace("gamma", "gamma_v3"), "accept T-SECOND\n\nAIWorkHub-Task: T-SECOND\nAIWorkHub-Request: R-SECOND\n")
    ancestor = _git(repo, "rev-parse", f"{second}:{REL}")
    restored = _detect(repo, base, _candidate(tmp_path, BASE_TEXT + "zeta\n"), ancestor)
    assert restored["notes"] == []
    assert _rows(restored) == [("T-SECOND", 3, 3)]
    assert restored["findings"][0]["commit"] == second
    rewritten = _candidate(tmp_path, BASE_TEXT.replace("gamma", "gamma_new"))
    assert _detect(repo, base, rewritten, ancestor)["state"] == clobber.STATE_CLEAR


@pytest.mark.parametrize("oid", ["HEAD:../x", "-x", "HEAD", "a" * 39, "A" * 40])
def test_a_non_oid_ancestor_is_refused_before_git(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, oid: str
) -> None:
    base, _accept = _accepted(repo)
    candidate = _candidate(tmp_path, BASE_TEXT.replace("epsilon", "EPSILON"))

    def _no_cat(*_args: Any) -> bytes:
        raise AssertionError(f"unvalidated ancestor {oid!r} reached git")

    monkeypatch.setattr(promotion_merge, "_cat_blob", _no_cat)
    section = _detect(repo, base, candidate, oid)

    assert section["findings"] == []
    assert section["notes"] == [f"{clobber.NOTE_UNAVAILABLE}:ancestor_unreadable:{REL}"]
    assert section["state"] == clobber.STATE_UNAVAILABLE


def test_an_oversized_file_is_refused_before_it_is_read(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, accept = _accepted(repo)
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    candidate = _candidate(tmp_path, BASE_TEXT)

    def _no_read(self: Path) -> bytes:
        raise AssertionError(f"{self} was read before it was sized")

    monkeypatch.setattr(clobber, "MAX_FILE_BYTES", 8)
    monkeypatch.setattr(Path, "read_bytes", _no_read)
    section = _detect(repo, base, candidate, ancestor)

    assert section["findings"] == []
    assert section["notes"] == [f"{clobber.NOTE_UNAVAILABLE}:file_too_large:{REL}:8"]


def test_a_symlinked_candidate_parent_is_refused(repo: Path, tmp_path: Path) -> None:
    base, accept = _accepted(repo)
    ancestor = _git(repo, "rev-parse", f"{accept}:{REL}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_bytes(BASE_TEXT.encode("utf-8"))
    root = tmp_path / "linked"
    root.mkdir()
    try:
        (root / "pkg").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this host")

    section = _detect(repo, base, root, ancestor)

    assert section["findings"] == []
    assert section["notes"] == [f"{clobber.NOTE_UNAVAILABLE}:candidate_outside_worktree:{REL}"]
