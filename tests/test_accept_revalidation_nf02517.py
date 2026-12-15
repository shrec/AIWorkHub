"""NF-2026-02517: the accept revalidation selection API (slice 1).

Synthetic drift in a tmp git repository: no drift and drift outside the
validation closure reuse the finalizer receipt; a guard input or a module a test
imports selects tests; anything unknown is ``("revalidate", None)``. The accept
honours only ``reuse_receipt``, through the identity override, and never across
a manager correction.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import accept_revalidation as revalidation
from aiworkhub import process_launcher_validation as validation
from aiworkhub.worker_workspace import cleanup_workspace, create_workspace

_REQUEST = "nf02517-request"
_CARD = {
    "allowed_writes": ["src/pkg/feature.py"],
    "read_first": ["src/pkg/mod.py", "data/config.json"],
    "immutable_inputs": [],
    "required_outputs": [],
    "validation": ["python -m pytest -q tests/test_declared.py"],
}
_REUSE = ("reuse_receipt", ())
_FULL = ("revalidate", None)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, relative: str, text: str) -> str:
    _write(repo, relative, text)
    _git(repo, "add", relative)
    _git(repo, "commit", "-m", f"touch {relative}")
    return _git(repo, "rev-parse", "HEAD")


def _init(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    for relative, text in files.items():
        _write(repo, relative, text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return _git(repo, "rev-parse", "HEAD")


def _write_request(process_dir: Path, metadata: dict) -> None:
    process_dir.mkdir(parents=True, exist_ok=True)
    path = process_dir / f"{metadata['request_id']}{revalidation.REQUEST_METADATA_SUFFIX}"
    path.write_text(json.dumps(metadata), encoding="utf-8")


def _metadata(repo: Path, base: str, card: dict = _CARD, request_id: str = _REQUEST) -> dict:
    workspace = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(repo.parent / "worktree"),
        "home": str(repo.parent / "home"),
        "allowed_writes": list(card["allowed_writes"]),
        "parent_baseline": {},
        "base_oid": base,
    }
    fields = ("validation", "read_first", "allowed_writes", "immutable_inputs")
    return {"request_id": request_id, "workspace": workspace, **{k: card[k] for k in fields}}


@pytest.fixture()
def drift(tmp_path: Path):
    """A repo at the candidate's base, its request metadata, and the process dir."""

    repo = tmp_path / "repo"
    base = _init(
        repo,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/feature.py": "VALUE = 1\n",
            "src/pkg/mod.py": "VALUE = 1\n",
            "src/pkg/other.py": "VALUE = 1\n",
            "data/config.json": "{}\n",
            "docs/notes.md": "notes\n",
            "README.md": "readme\n",
            "tests/test_declared.py": "def test_declared():\n    assert True\n",
            "tests/test_mod.py": "import pkg.mod\n\n\ndef test_mod():\n    assert pkg.mod.VALUE\n",
            "tests/test_public_docs.py": "def test_docs():\n    assert True\n",
        },
    )
    process_dir = tmp_path / "processes"
    _write_request(process_dir, _metadata(repo.resolve(), base))
    return repo, base, process_dir


def _select(repo: Path, head: str, process_dir: Path, **kwargs):
    return revalidation.select_revalidation(
        repo, _REQUEST, head, process_dir=process_dir, **kwargs
    )


# --- request_base_commit -------------------------------------------------------


def test_request_base_commit_reads_the_recorded_workspace_base(drift) -> None:
    repo, base, process_dir = drift
    assert revalidation.request_base_commit(_REQUEST, repo=repo, process_dir=process_dir) == base


@pytest.mark.parametrize(
    ("request_id", "cause"),
    [("nf02517-missing", "request_unknown"), ("../escape", "request_id_invalid"),
     (" nf02517-request", "request_id_invalid")],
)
def test_request_base_commit_names_an_unknown_request(drift, request_id, cause) -> None:
    repo, _base, process_dir = drift
    with pytest.raises(revalidation.RevalidationInputError) as raised:
        revalidation.request_base_commit(request_id, repo=repo, process_dir=process_dir)
    assert raised.value.cause == cause


def test_request_base_commit_refuses_metadata_without_a_hex_base(drift) -> None:
    repo, _base, process_dir = drift
    _write_request(process_dir, _metadata(repo.resolve(), "--output=x"))
    with pytest.raises(revalidation.RevalidationInputError) as raised:
        revalidation.request_base_commit(_REQUEST, repo=repo, process_dir=process_dir)
    assert raised.value.cause == "base_oid_unknown"


def test_request_base_commit_refuses_another_repository(drift, tmp_path) -> None:
    repo, base, process_dir = drift
    _write_request(process_dir, _metadata(tmp_path / "elsewhere", base))
    with pytest.raises(revalidation.RevalidationInputError) as raised:
        revalidation.request_base_commit(_REQUEST, repo=repo, process_dir=process_dir)
    assert raised.value.cause == "workspace_identity_mismatch"


# --- select_revalidation: the decision ------------------------------------------


def test_no_drift_reuses_the_receipt(drift) -> None:
    repo, base, process_dir = drift
    assert _select(repo, base, process_dir) == _REUSE


def test_drift_outside_the_closure_reuses_the_receipt(drift) -> None:
    repo, _base, process_dir = drift
    _commit(repo, "docs/notes.md", "moved by a peer card\n")
    head = _commit(repo, "src/pkg/other.py", "VALUE = 2\n")
    assert _select(repo, head, process_dir) == _REUSE


def test_guard_affecting_drift_selects_that_guard_test(drift) -> None:
    repo, _base, process_dir = drift
    head = _commit(repo, "README.md", "readme, edited by a peer\n")
    mode, tests = _select(repo, head, process_dir)
    assert mode == "revalidate"
    assert tests is not None and "tests/test_public_docs.py" in tests
    assert list(tests) == sorted(tests)


def test_drift_in_a_module_a_test_imports_selects_that_test(drift) -> None:
    repo, _base, process_dir = drift
    head = _commit(repo, "src/pkg/mod.py", "VALUE = 2\n")
    mode, tests = _select(repo, head, process_dir)
    assert mode == "revalidate"
    assert tests is not None and "tests/test_mod.py" in tests
    assert "tests/test_public_docs.py" not in tests


def test_uncommitted_peer_paths_join_the_delta(drift) -> None:
    repo, base, process_dir = drift
    _write(repo, "src/pkg/mod.py", "VALUE = 3\n")  # promoted, not yet auto-committed
    mode, tests = _select(repo, base, process_dir, extra_paths=["src/pkg/mod.py"])
    assert mode == "revalidate" and tests is not None and "tests/test_mod.py" in tests
    assert _select(repo, base, process_dir, extra_paths=["docs/notes.md"]) == _REUSE


def test_an_unmapped_closure_path_is_the_full_run(drift) -> None:
    repo, _base, process_dir = drift
    head = _commit(repo, "data/config.json", '{"changed": true}\n')
    assert _select(repo, head, process_dir) == _FULL


# --- select_revalidation: fail closed -------------------------------------------


def test_an_unknown_request_is_the_full_run(drift) -> None:
    repo, base, process_dir = drift
    assert revalidation.select_revalidation(
        repo, "nf02517-missing", base, process_dir=process_dir
    ) == _FULL


@pytest.mark.parametrize("head", ["HEAD", "--output=x", "0" * 40, ""])
def test_a_non_hex_or_unknown_commit_is_the_full_run(drift, head) -> None:
    repo, _base, process_dir = drift
    assert _select(repo, head, process_dir) == _FULL


def test_an_unknown_base_commit_is_the_full_run(drift) -> None:
    repo, _base, process_dir = drift
    _write_request(process_dir, _metadata(repo.resolve(), "f" * 40))
    head = _git(repo, "rev-parse", "HEAD")
    assert _select(repo, head, process_dir) == _FULL


def test_a_git_error_is_the_full_run(drift, monkeypatch) -> None:
    repo, _base, process_dir = drift
    head = _commit(repo, "docs/notes.md", "moved\n")
    monkeypatch.setattr(validation, "committed_delta_paths", lambda *a, **k: None)
    assert _select(repo, head, process_dir) == _FULL


def test_an_underivable_closure_is_the_full_run(drift, monkeypatch) -> None:
    repo, _base, process_dir = drift
    head = _commit(repo, "docs/notes.md", "moved\n")
    monkeypatch.setattr(validation, "validation_closure_paths", lambda *a, **k: None)
    assert _select(repo, head, process_dir) == _FULL


def test_metadata_without_validation_operands_is_the_full_run(drift) -> None:
    repo, base, process_dir = drift
    metadata = _metadata(repo.resolve(), base)
    del metadata["validation"]
    _write_request(process_dir, metadata)
    head = _commit(repo, "docs/notes.md", "moved\n")
    assert _select(repo, head, process_dir) == _FULL


def test_a_raising_selection_is_the_full_run(drift, monkeypatch) -> None:
    repo, _base, process_dir = drift
    head = _commit(repo, "src/pkg/mod.py", "VALUE = 2\n")

    def boom(*_a, **_k):
        raise RuntimeError("selection exploded")

    monkeypatch.setattr(neighbours, "select_neighbour_tests", boom)
    assert _select(repo, head, process_dir) == _FULL


# --- the guard predicate reuses CONTRACT_TIER_RULES -----------------------------


def test_contract_tier_drift_reads_the_owner_table() -> None:
    rules = {rule.rule for rule in neighbours.CONTRACT_TIER_RULES}
    hits = neighbours.contract_tier_drift(
        ["README.md", "src/aiworkhub/worker_workspace.py", "tests/test_new.py"],
        added_paths=["tests/test_new.py"],
    )
    assert set(hits) <= rules
    assert hits["readme"] == ("README.md",)
    assert hits["worker_workspace_import"] == ("src/aiworkhub/worker_workspace.py",)
    assert hits["host_path_guard"] == ("tests/test_new.py",)
    # A modified (not added) test file is no host-path guard input.
    assert "host_path_guard" not in neighbours.contract_tier_drift(["tests/test_old.py"])


def test_contract_tier_drift_selects_the_tree_inventory_for_any_path_under_its_root() -> None:
    # NF-2026-02698: a modified test file is under the tree guard's scanned root.
    hits = neighbours.contract_tier_drift(["tests/test_old.py", "tests/sub/test_deep.py"])
    assert hits["tree_inventory"] == ("tests/test_old.py",)
    assert "tree_inventory" not in neighbours.contract_tier_drift(["docs/notes.md"])
    assert "tree_inventory" not in neighbours.contract_tier_drift(["src/aiworkhub/server.py"])


# --- the accept: reuse_receipt stands for the declared run ----------------------

_WS_COMMAND = "python -c \"print('probe')\""
_WS_CARD = {
    "allowed_writes": ["pkg/feature.py"],
    "read_first": ["scripts/helper.py"],
    "immutable_inputs": [],
    "required_outputs": [],
    "validation": [_WS_COMMAND],
}
_WS_CANDIDATE = ["pkg/feature.py"]


class _Ran(Exception):
    """Raised by the fake snapshot factory: the declared validations would have run."""


@pytest.fixture()
def accept_workspace(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    _init(
        repo,
        {
            "scripts/helper.py": "MARKER = 'ok'\n",
            "pkg/__init__.py": "",
            "pkg/feature.py": "VALUE = 1\n",
            "docs/notes.md": "notes\n",
        },
    )
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    ws = create_workspace(repo, _REQUEST, _WS_CARD, "validation")
    (ws.path / "pkg" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    process_dir = tmp_path / "processes"
    _write_request(
        process_dir,
        {"request_id": ws.request_id, "workspace": ws.as_metadata(), **_WS_CARD},
    )
    yield ws, process_dir
    cleanup_workspace(ws.repo, ws.path, ws.home)


def _route(metadata):
    return {"backend": metadata.get("backend")}


def _identity(ws):
    return validation.combined_tree_identity(
        ws, _WS_CARD, {}, _WS_CANDIDATE, route_resolver=_route
    )


def _recorded(ws, identity, **overrides):
    snapshot = {
        "schema_id": "aiworkhub.full_validation_snapshot.v1",
        "request_id": ws.request_id,
        "repo": str(ws.repo),
        "source_base_oid": ws.base_oid,
        "snapshot_base_oid": ws.base_oid,
        "combined_tree": {"merged_paths": {}, "candidate_paths": _WS_CANDIDATE},
        "tree_identity_sha256": str(identity),
        **validation._identity_record_fields(identity),
        "validations_all_passed": True,
        **overrides,
    }
    return {
        "full_validation_snapshot": snapshot,
        "validations": [{"command": _WS_COMMAND, "returncode": 0, "timed_out": False}],
    }


def _run_full(ws, reuse):
    ran: list[int] = []

    def create_snapshot(*_args):
        ran.append(1)
        raise _Ran

    result = None
    try:
        result = validation.run_full_snapshot_validations(
            ws, _WS_CARD, {}, _WS_CANDIDATE,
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


def _decision(ws, process_dir):
    head = _git(ws.repo, "rev-parse", "HEAD")
    return head, revalidation.accept_decision(
        ws.repo,
        request_id=ws.request_id,
        base=ws.base_oid,
        canonical_head=head,
        process_dir=process_dir,
        authority=_WS_CARD,
        candidate_paths=_WS_CANDIDATE,
    )


def _drift_outside_closure(ws):
    """A peer promotion outside the closure, not yet auto-committed."""

    before = _identity(ws)
    (ws.repo / "docs" / "notes.md").write_text("promoted by a peer\n", encoding="utf-8")
    after = _identity(ws)
    assert before.key == after.key == validation.CLOSURE_KEY
    assert after != before and after.stable == before.stable
    return before


def test_reuse_receipt_skips_the_declared_run_that_ran_before(accept_workspace) -> None:
    ws, process_dir = accept_workspace
    recorded = _recorded(ws, _drift_outside_closure(ws))
    # Baseline: today the moved canonical delta changes the digest, so it runs.
    _result, ran = _run_full(ws, recorded)
    assert ran
    head, decision = _decision(ws, process_dir)
    assert decision == {"mode": "reuse_receipt", "tests": [], "base": ws.base_oid, "head": head}
    reuse = revalidation.receipt_reuse(
        recorded, decision, request_id=ws.request_id, canonical_head=head, corrected=False
    )
    result, ran = _run_full(ws, reuse)
    assert not ran
    rows, snapshot = result
    assert rows == recorded["validations"]
    assert snapshot["reused"] is True and snapshot["revalidation_reuse"] is True
    # The waived delta moved the tree: neighbours must not take "HEAD unmoved" reuse.
    assert snapshot["tree_identity_head_moved"] is not False


def test_a_manager_correction_still_disables_receipt_reuse(accept_workspace) -> None:
    ws, process_dir = accept_workspace
    recorded = _recorded(ws, _drift_outside_closure(ws))
    head, decision = _decision(ws, process_dir)
    reuse = revalidation.receipt_reuse(
        recorded, decision, request_id=ws.request_id, canonical_head=head, corrected=True
    )
    assert revalidation.DECISION_KEY not in reuse
    _result, ran = _run_full(ws, reuse)
    assert ran


def test_a_decision_never_covers_a_snapshot_without_the_stable_digest(accept_workspace) -> None:
    ws, process_dir = accept_workspace
    before = _drift_outside_closure(ws)
    recorded = _recorded(ws, before)
    del recorded["full_validation_snapshot"]["tree_identity_stable_sha256"]
    head, decision = _decision(ws, process_dir)
    reuse = revalidation.receipt_reuse(
        recorded, decision, request_id=ws.request_id, canonical_head=head, corrected=False
    )
    _result, ran = _run_full(ws, reuse)
    assert ran


def test_a_decision_for_another_head_or_a_red_receipt_runs(accept_workspace) -> None:
    ws, process_dir = accept_workspace
    before = _drift_outside_closure(ws)
    head, decision = _decision(ws, process_dir)
    stale = revalidation.receipt_reuse(
        _recorded(ws, before), decision, request_id=ws.request_id,
        canonical_head="0" * 40, corrected=False,
    )
    assert revalidation.DECISION_KEY not in stale
    assert _run_full(ws, stale)[1]
    red = revalidation.receipt_reuse(
        _recorded(ws, before, validations_all_passed=False), decision,
        request_id=ws.request_id, canonical_head=head, corrected=False,
    )
    assert _run_full(ws, red)[1]


def test_revalidate_mode_carries_no_decision(accept_workspace) -> None:
    ws, _process_dir = accept_workspace
    recorded = _recorded(ws, _identity(ws))
    head = _git(ws.repo, "rev-parse", "HEAD")
    decision = {"mode": "revalidate", "tests": None, "base": ws.base_oid, "head": head}
    assert revalidation.receipt_reuse(
        recorded, decision, request_id=ws.request_id, canonical_head=head, corrected=False
    ) is recorded


# --- performance metric: declared commands the accept re-runs ------------------


def _emit_metric(role: str, value: int, record_property) -> None:
    """Print the metric line and record it as the ``aiworkhub_metric`` user property.

    An xdist worker's print never reaches the controller; tests/conftest.py
    (AIWORKHUB_METRIC_PROPERTY, NF-2026-01823) prints the recorded copy there.
    pytest's own ``record_property`` writes that property, so this needs no
    conftest fixture to run.
    """

    line = "AIWORKHUB_METRIC:" + json.dumps(
        {
            "metric": "accept_declared_validation_commands_rerun",
            "unit": "commands",
            "value": value,
            "direction": "lower",
            "max_regression_percent": 0,
            "role": role,
        }
    )
    print(line)
    record_property("aiworkhub_metric", line)


def _declared_rerun_count(ws, reuse) -> int:
    """Declared commands the accept re-runs: all of them once the snapshot is built."""

    _result, ran = _run_full(ws, reuse)
    return len(validation.declared_validation_commands(_WS_CARD)) if ran else 0


# The metric rows run in the AppContainer lane, where native git cannot read its
# cwd (NF-2026-01044), so they build no repository: the same scenario as
# test_reuse_receipt_skips_the_declared_run_that_ran_before, with each git-reading
# seam fed its already-computed answer and any git spawn failing the test.
_METRIC_BASE = "a" * 40
_METRIC_CLOSURE = frozenset({"pkg/feature.py", "scripts/helper.py"})
_METRIC_DRIFT = ["docs/notes.md"]  # a peer promotion outside the closure, uncommitted


def _forbid_git(monkeypatch) -> None:
    """A missed seam fails here (AssertionError), never as a lane skip."""

    import os

    real_popen = subprocess.Popen

    def guarded(args, *rest, **kwargs):
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        first = os.fsdecode(argv[0]) if argv else ""
        if isinstance(args, (str, bytes)):
            first = (first.split() or [""])[0].strip('"')
        name = first.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if name in ("git", "git.exe"):
            raise AssertionError(f"metric test spawned git: {argv!r}")
        return real_popen(args if isinstance(args, (str, bytes, os.PathLike)) else argv,
                          *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded)


@pytest.fixture()
def metric_workspace(tmp_path: Path, monkeypatch):
    """A git-free accept: uncommitted drift outside the closure at an unmoved HEAD."""

    from aiworkhub import worker_workspace
    from aiworkhub.worker_workspace import WorkerWorkspace

    _forbid_git(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    metadata = _metadata(repo.resolve(), _METRIC_BASE, card=_WS_CARD)
    ws = WorkerWorkspace.from_metadata(metadata["workspace"])
    process_dir = tmp_path / "processes"
    _write_request(process_dir, metadata)

    def identity(digest: str):
        return validation.TreeIdentity(
            digest, key=validation.CLOSURE_KEY, head_oid=_METRIC_BASE,
            closure=_METRIC_CLOSURE, stable="5" * 64,
        )

    before, after = identity("1" * 64), identity("2" * 64)
    # The drift moved only the uncommitted canonical input: digest differs, stable not.
    assert before != after and before.stable == after.stable
    monkeypatch.setattr(validation, "combined_tree_identity", lambda *a, **k: after)
    monkeypatch.setattr(validation, "validation_closure_paths", lambda *a, **k: _METRIC_CLOSURE)
    monkeypatch.setattr(revalidation, "_is_commit", lambda *a, **k: True)
    monkeypatch.setattr(
        worker_workspace, "_canonical_worktree_delta_paths", lambda *a, **k: list(_METRIC_DRIFT)
    )
    return ws, process_dir, _recorded(ws, before)


def test_metric_baseline_declared_rerun(metric_workspace, record_property) -> None:
    ws, _process_dir, recorded = metric_workspace
    # Before: the finalizer receipt alone, whose digest the moved delta changed.
    count = _declared_rerun_count(ws, recorded)
    assert count >= 1
    _emit_metric("baseline", count, record_property)


def test_metric_delta_reuse_receipt(metric_workspace, record_property) -> None:
    ws, process_dir, recorded = metric_workspace
    decision = revalidation.accept_decision(
        ws.repo,
        request_id=ws.request_id,
        base=ws.base_oid,
        canonical_head=_METRIC_BASE,
        process_dir=process_dir,
        authority=_WS_CARD,
        candidate_paths=_WS_CANDIDATE,
    )
    assert decision == {
        "mode": "reuse_receipt", "tests": [], "base": _METRIC_BASE, "head": _METRIC_BASE,
    }
    reuse = revalidation.receipt_reuse(
        recorded, decision, request_id=ws.request_id, canonical_head=_METRIC_BASE,
        corrected=False,
    )
    # After: the same green receipt plus the reuse_receipt decision re-runs nothing.
    count = _declared_rerun_count(ws, reuse)
    assert count == 0
    _emit_metric("delta", count, record_property)
