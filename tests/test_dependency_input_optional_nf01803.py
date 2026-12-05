"""NF-01803: a dependency-derived immutable input that is absent is optional."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher, worker_workspace  # noqa: E402

_FILTERS = "UnitTests/UnitTests.vcxproj.filters"


def _tree(tmp_path: Path, *relatives: str) -> None:
    for relative in relatives:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")


def _card(**extra: object) -> dict:
    card = {
        "immutable_inputs": ["src/a.py", _FILTERS],
        "dependency_materialized_inputs": [_FILTERS],
    }
    card.update(extra)
    return card


def test_absent_derived_input_is_skipped(tmp_path: Path) -> None:
    _tree(tmp_path, "src/a.py")
    result = worker_workspace._exact_required_card_inputs(tmp_path, _card(), ())
    assert result == ("src/a.py",)


def test_present_derived_input_is_still_returned(tmp_path: Path) -> None:
    _tree(tmp_path, "src/a.py", _FILTERS)
    result = worker_workspace._exact_required_card_inputs(tmp_path, _card(), ())
    assert result == tuple(sorted(("src/a.py", _FILTERS)))


def test_card_declared_missing_input_still_fails_closed(tmp_path: Path) -> None:
    _tree(tmp_path, "src/a.py")
    card = _card(dependency_materialized_inputs=[])
    message = (
        "workspace_required_input_missing:field=immutable_inputs:index=1:path="
        + _FILTERS
    )
    with pytest.raises(worker_workspace.WorkspaceError, match=re.escape(message)):
        worker_workspace._exact_required_card_inputs(tmp_path, card, ())


def test_dependency_composition_does_not_block_launch(tmp_path: Path) -> None:
    dep = {
        "task_id": "DEP",
        "allowed_writes": ["out/made.txt", _FILTERS],
        "required_outputs": ["out/made.txt"],
    }
    mgr = process_launcher.ProcessManager(
        repo=tmp_path,
        process_dir=tmp_path / "proc",
        show_task=lambda task_id: {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps(dep),
            "stderr": "",
        },
        isolation_enabled=False,
    )
    _tree(tmp_path, "src/a.py", "out/made.txt")
    child = {
        "task_id": "CHILD",
        "depends_on": ["DEP"],
        "immutable_inputs": ["src/a.py"],
        "allowed_writes": ["out/final.txt"],
    }
    enriched = mgr._with_dependency_inputs(child)
    assert _FILTERS in enriched["dependency_materialized_inputs"]
    result = worker_workspace._exact_required_card_inputs(tmp_path, enriched, ())
    assert result == ("out/made.txt", "src/a.py")


def _launch_metadata(**extra: object) -> dict:
    # NF-2026-01945: finalize validates against the launch METADATA, not the
    # stored card, so the metadata must carry the widened immutable_inputs and
    # the dependency_materialized_inputs marker together.
    metadata = {
        "task_id": "CHILD",
        "required_outputs": ["out/final.txt"],
        "allowed_writes": ["out/final.txt"],
        "immutable_inputs": ["src/a.py", _FILTERS],
        "dependency_materialized_inputs": [_FILTERS],
        "immutable_input_manifest": {},
    }
    metadata.update(extra)
    return metadata


def test_launch_metadata_with_marker_skips_unproduced_dependency_output(
    tmp_path: Path,
) -> None:
    _tree(tmp_path, "src/a.py")
    result = worker_workspace._exact_required_card_inputs(
        tmp_path, _launch_metadata(), ()
    )
    assert result == ("src/a.py",)


def test_launch_metadata_without_marker_fails_closed(tmp_path: Path) -> None:
    _tree(tmp_path, "src/a.py")
    metadata = _launch_metadata()
    del metadata["dependency_materialized_inputs"]
    message = (
        "workspace_required_input_missing:field=immutable_inputs:index=1:path="
        + _FILTERS
    )
    with pytest.raises(worker_workspace.WorkspaceError, match=re.escape(message)):
        worker_workspace._exact_required_card_inputs(tmp_path, metadata, ())


_DEP_OUTPUT = "dep/not_yet_produced.txt"
_LAUNCH_HARNESS = Path(__file__).resolve().parent / "test_process_launcher_launch_isolated.py"


def _load_launch_isolated_harness(monkeypatch: pytest.MonkeyPatch) -> object:
    """Reuse the repo's existing fake-launch fixtures instead of a new harness."""
    # A moved harness must fail, never skip: this is the only behavioural
    # check of the launch_isolated writer.
    assert _LAUNCH_HARNESS.is_file(), f"launch_isolated fixtures missing: {_LAUNCH_HARNESS}"
    monkeypatch.syspath_prepend(str(_LAUNCH_HARNESS.parent))
    spec = importlib.util.spec_from_file_location(
        "nf02493_launch_isolated_harness", _LAUNCH_HARNESS
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_launch_isolated_metadata_persists_dependency_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # NF-2026-02493: the claim-card swap replaces the dependency-enriched card
    # with the committed one, which never stores the widened inputs.  The
    # launch metadata must still carry the dependency's not-yet-existing path
    # in BOTH immutable_inputs and dependency_materialized_inputs.
    launch_tests = _load_launch_isolated_harness(monkeypatch)

    harness = launch_tests._prepare_opencode_launch(monkeypatch, tmp_path, "landlock")
    harness.manager._with_dependency_inputs = lambda card: {
        **card,
        "immutable_inputs": [_DEP_OUTPUT],
        "dependency_materialized_inputs": [_DEP_OUTPUT],
    }
    assert not (harness.authority / _DEP_OUTPUT).exists()
    launched = launch_tests._launch_opencode(harness)
    assert launched["ok"] is True, launched.get("blocked_reason")
    metadata = launch_tests._request_metadata(harness)
    assert metadata["immutable_inputs"] == [_DEP_OUTPUT]
    assert metadata["dependency_materialized_inputs"] == [_DEP_OUTPUT]


def test_validation_only_replay_metadata_persists_dependency_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        process_launcher.ProcessManager, "_terminal_authority_key", lambda self: b"t" * 32
    )
    request_id = "nf02493-replay"
    digest = "a" * 64
    authorization = {
        "task_id": "CHILD",
        "actor": process_launcher.core.CODEX_RUNNER,
        "predecessor_request_id": "nf02493-predecessor",
        "changed_path_hashes": {"out/final.txt": digest},
        "next_claim_epoch": 2,
        "one_episode_binding": True,
    }
    stored = {
        "task_id": "CHILD",
        "runner": "claude_worker_b1",
        "topic": "task_mcp",
        "allowed_writes": ["out/final.txt"],
        "required_outputs": ["out/final.txt"],
        "claim_epoch": 2,
        "rework_predecessor": {
            "request_id": authorization["predecessor_request_id"],
            "changed_path_hashes": {"out/final.txt": digest},
        },
    }
    manager = process_launcher.ProcessManager(
        repo=tmp_path,
        process_dir=tmp_path / "proc",
        show_task=lambda task_id: {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps(stored),
            "stderr": "",
        },
        isolation_enabled=False,
    )
    workspace_path = tmp_path / "replay-worktree"
    workspace_home = tmp_path / "replay-home"
    workspace_path.mkdir()
    workspace_home.mkdir()
    workspace = SimpleNamespace(
        request_id=request_id,
        repo=tmp_path,
        path=workspace_path,
        home=workspace_home,
        allowed_writes=("out/final.txt",),
        as_metadata=lambda: {"request_id": request_id},
    )
    monkeypatch.setattr(process_launcher, "create_workspace", lambda *_a, **_k: workspace)
    monkeypatch.setattr(
        process_launcher, "build_residual_contract_manifest", lambda *_a, **_k: {}
    )
    monkeypatch.setattr(process_launcher, "_path_manifest", lambda *_a, **_k: {})
    monkeypatch.setattr(
        process_launcher, "_write_terminal_authority_grant", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        manager, "_validation_replay_predecessor_mcp_receipt", lambda *_a, **_k: None
    )
    monkeypatch.setattr(manager, "_finalize_isolated_request", lambda *_a, **_k: None)
    committed = {
        **stored,
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": stored["runner"],
        "launch_request_id": request_id,
        "validation_only_replay_authorization": {
            **authorization,
            "request_id": request_id,
            "repo": str(tmp_path.resolve()),
        },
    }
    monkeypatch.setattr(
        process_launcher.task_engine,
        "claim_start_exact",
        lambda *_a, **_k: {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps(committed),
            "stderr": "",
        },
    )
    # The launch-local card carries the widened inputs; ``committed`` does not.
    launch_card = {
        **stored,
        "immutable_inputs": [_DEP_OUTPUT],
        "dependency_materialized_inputs": [_DEP_OUTPUT],
    }
    assert not (tmp_path / _DEP_OUTPUT).exists()
    launched = manager._launch_validation_only_replay(
        task_id="CHILD",
        runner=stored["runner"],
        topic=stored["topic"],
        adapter_id="claude_cli",
        model=None,
        timeout_seconds=30,
        card=launch_card,
        authorization=authorization,
        request_id=request_id,
    )
    assert launched["ok"] is True, launched.get("blocked_reason")
    metadata = json.loads(
        (manager.process_dir / f"{request_id}.request.json").read_text(encoding="utf-8")
    )
    assert metadata["immutable_inputs"] == [_DEP_OUTPUT]
    assert metadata["dependency_materialized_inputs"] == [_DEP_OUTPUT]
