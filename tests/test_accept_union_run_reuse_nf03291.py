"""NF-2026-03291: the accept's union run stands for the second declared run.

An unrelated uncommitted canonical file that appeared after the union run no longer
makes the second declared run execute; a drift that touches the closure, a contract
tier rule, or is unknown still does.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import accept_revalidation as revalidation
from aiworkhub import process_launcher_validation as validation
from aiworkhub.worker_workspace import cleanup_workspace, create_workspace

_REQUEST = "nf03291-request"
_COMMAND = "python -c \"print('probe')\""
_CARD = {
    "allowed_writes": ["pkg/feature.py"],
    "read_first": ["scripts/helper.py"],
    "immutable_inputs": [],
    "required_outputs": [],
    "validation": [_COMMAND],
}
_CANDIDATE = ["pkg/feature.py"]


class _Ran(Exception):
    """Raised by the fake snapshot factory: the declared validations would have run."""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture()
def accept_workspace(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    for relative, text in {
        "scripts/helper.py": "MARKER = 'ok'\n",
        "pkg/__init__.py": "",
        "pkg/feature.py": "VALUE = 1\n",
        "docs/notes.md": "notes\n",
    }.items():
        _write(repo, relative, text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    ws = create_workspace(repo, _REQUEST, _CARD, "validation")
    (ws.path / "pkg" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    yield ws
    cleanup_workspace(ws.repo, ws.path, ws.home)


def _route(metadata):
    return {"backend": metadata.get("backend")}


def _identity(ws):
    return validation.combined_tree_identity(ws, _CARD, {}, _CANDIDATE, route_resolver=_route)


def _union_record(ws, **source):
    identity = _identity(ws)
    snapshot = {
        "schema_id": "aiworkhub.full_validation_snapshot.v1",
        "request_id": ws.request_id,
        "repo": str(ws.repo),
        "source_base_oid": ws.base_oid,
        "snapshot_base_oid": ws.base_oid,
        "combined_tree": {"merged_paths": {}, "candidate_paths": _CANDIDATE},
        "tree_identity_sha256": str(identity),
        **validation._identity_record_fields(identity),
        "validations_all_passed": True,
    }
    return {
        "full_validation_snapshot": snapshot,
        "validations": [{"command": _COMMAND, "returncode": 0, "timed_out": False}],
        "reused_from": validation.ACCEPT_UNION_REUSE_SOURCE,
        **source,
    }


def _run_full(ws, reuse):
    ran: list[int] = []

    def create_snapshot(*_args):
        ran.append(1)
        raise _Ran

    result = None
    try:
        result = validation.run_full_snapshot_validations(
            ws, _CARD, {}, _CANDIDATE,
            create_snapshot=create_snapshot,
            cleanup_workspace=lambda *args: None,
            run_validations=lambda *_a, **_k: [],
            route_resolver=_route,
            baseline_comparer=lambda *a, **k: [],
            reuse=reuse,
        )
    except _Ran:
        pass
    return result, bool(ran)


def _reuse(ws, record, *, drift=("docs/notes.md",), touched=False, head=None):
    return revalidation.union_run_reuse(
        record,
        repo=ws.repo,
        drift=None if drift is None else set(drift),
        touched=touched,
        request_id=ws.request_id,
        base=ws.base_oid,
        canonical_head=head or _git(ws.repo, "rev-parse", "HEAD"),
    )


def test_an_unrelated_uncommitted_file_no_longer_causes_a_second_run(accept_workspace) -> None:
    ws = accept_workspace
    record = _union_record(ws)
    (ws.repo / "docs" / "notes.md").write_text("eval output\n", encoding="utf-8")
    # Baseline: the moved canonical delta changes the digest, so it runs.
    assert _run_full(ws, record)[1]
    reuse = _reuse(ws, record)
    head = _git(ws.repo, "rev-parse", "HEAD")
    assert reuse[revalidation.DECISION_KEY] == {
        "mode": "reuse_receipt", "tests": [], "base": ws.base_oid, "head": head,
        "request_id": ws.request_id,
    }
    result, ran = _run_full(ws, reuse)
    assert not ran
    rows, snapshot = result
    assert rows == record["validations"]
    assert snapshot["reused"] is True and snapshot["revalidation_reuse"] is True
    assert snapshot["tree_identity_head_moved"] is None


def test_a_moved_head_with_an_unrelated_uncommitted_file_is_covered(accept_workspace) -> None:
    ws = accept_workspace
    record = _union_record(ws)
    _write(ws.repo, "docs/other.md", "peer\n")
    _git(ws.repo, "add", "docs/other.md")
    _git(ws.repo, "commit", "-m", "peer")
    (ws.repo / "docs" / "notes.md").write_text("eval output\n", encoding="utf-8")
    moved = _git(ws.repo, "rev-parse", "HEAD")
    assert moved != ws.base_oid
    reuse = _reuse(ws, record, drift=("docs/other.md", "docs/notes.md"))
    assert reuse[revalidation.DECISION_KEY]["head"] == moved
    assert not _run_full(ws, reuse)[1]
    # A decision bound to another HEAD never stands for this tree.
    assert _run_full(ws, _reuse(ws, record, head=ws.base_oid))[1]


def test_a_closure_path_drift_still_runs_the_second_run(accept_workspace) -> None:
    ws = accept_workspace
    record = _union_record(ws)
    (ws.repo / "scripts" / "helper.py").write_text("MARKER = 'moved'\n", encoding="utf-8")
    reuse = _reuse(ws, record, drift=("scripts/helper.py",))
    assert _run_full(ws, reuse)[1]


@pytest.mark.parametrize(
    "overrides",
    [
        {"touched": True},
        {"drift": None},
        {"head": "not-an-oid"},
    ],
)
def test_touched_unknown_or_malformed_inputs_leave_reuse_unchanged(
    accept_workspace, overrides
) -> None:
    record = _union_record(accept_workspace)
    assert _reuse(accept_workspace, record, **overrides) is record


def test_only_this_accepts_own_union_run_gets_a_decision(accept_workspace) -> None:
    ws = accept_workspace
    finalizer = _union_record(ws, reused_from="finalization")
    assert _reuse(ws, finalizer) is finalizer
    assert _reuse(ws, None) is None


def test_a_contract_tier_rule_input_in_the_drift_leaves_reuse_unchanged(accept_workspace) -> None:
    ws = accept_workspace
    record = _union_record(ws)
    rule = next(rule for rule in neighbours.CONTRACT_TIER_RULES if rule.paths or rule.tests)
    path = (rule.paths or rule.tests)[0]
    assert neighbours.contract_tier_drift([path], [path], repo_root=ws.repo)
    assert _reuse(ws, record, drift=(path,)) is record


def test_a_raising_contract_tier_table_leaves_reuse_unchanged(
    accept_workspace, monkeypatch
) -> None:
    record = _union_record(accept_workspace)

    def broken(*_args, **_kwargs):
        raise ValueError("unknown contract tier trigger")

    monkeypatch.setattr(neighbours, "contract_tier_drift", broken)
    assert _reuse(accept_workspace, record) is record
