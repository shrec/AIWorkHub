"""NF-2026-01076: finalize demands only inputs the provisioning seed materialized.

Measured on card claude-advisor-settings-toggle: finalize ended with
``workspace_required_input_missing:field=immutable_inputs:index=0:path=
vscode-extension/test/header-insights-toggle.test.js`` although the stored
card declared ``immutable_inputs: []``.  The launch-widened card carried that
derived path, the preflight closure accepted it against the canonical source
root, but the sparse seed never materialized it -- and the post-materialization
recheck re-derived the requirement from the card instead of from the seed.
"""
from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_workspace  # noqa: E402

_DERIVED = "vscode-extension/test/header-insights-toggle.test.js"


def _tree(root: Path, *relatives: str) -> None:
    for relative in relatives:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x\n")


def _finalize_card() -> dict:
    # The finalize-time card: stored immutable_inputs was [], the launch path
    # widened it with a derived path, and no marker survived on this copy.
    return {
        "allowed_writes": ["src/out.py"],
        "required_outputs": ["src/out.py"],
        "immutable_inputs": [_DERIVED],
        "read_first": ["src/a.py:1-5"],
    }


def test_finalize_recheck_does_not_demand_unseeded_derived_input(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "canonical"
    sparse = tmp_path / "sparse"
    _tree(source_root, "src/a.py", _DERIVED)
    _tree(sparse, "src/a.py")
    card = _finalize_card()
    allowed = ("src/out.py",)
    # Preflight against the closure's source root accepts the present path.
    assert worker_workspace._exact_required_card_inputs(
        source_root, card, allowed
    ) == tuple(sorted(("src/a.py", _DERIVED)))
    # The seed closure materialized only src/a.py; the recheck uses the same
    # derivation, so the unseeded path is not demanded in the sparse worktree.
    result = worker_workspace._exact_required_card_inputs(
        sparse, card, allowed, materialized=frozenset({"src/a.py"})
    )
    assert result == ("src/a.py",)


def test_seeded_input_absent_after_materialization_fails_closed(
    tmp_path: Path,
) -> None:
    sparse = tmp_path / "sparse"
    _tree(sparse, "src/a.py")
    message = (
        "workspace_required_input_missing:field=immutable_inputs:index=0:path="
        + _DERIVED
    )
    with pytest.raises(worker_workspace.WorkspaceError, match=re.escape(message)):
        worker_workspace._exact_required_card_inputs(
            sparse,
            _finalize_card(),
            ("src/out.py",),
            materialized=frozenset({"src/a.py", _DERIVED}),
        )


def test_declared_input_truly_missing_still_fails_closed_at_preflight(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "canonical"
    _tree(source_root, "src/a.py")
    message = (
        "workspace_required_input_missing:field=immutable_inputs:index=0:path="
        + _DERIVED
    )
    with pytest.raises(worker_workspace.WorkspaceError, match=re.escape(message)):
        worker_workspace._exact_required_card_inputs(
            source_root, _finalize_card(), ("src/out.py",)
        )


def test_missing_seeded_read_first_still_fails_closed(tmp_path: Path) -> None:
    sparse = tmp_path / "sparse"
    sparse.mkdir()
    card = {"allowed_writes": [], "immutable_inputs": [], "read_first": ["src/a.py:1-5"]}
    message = "workspace_required_input_missing:field=read_first:index=0:path=src/a.py"
    with pytest.raises(worker_workspace.WorkspaceError, match=re.escape(message)):
        worker_workspace._exact_required_card_inputs(
            sparse, card, (), materialized=frozenset({"src/a.py"})
        )


def test_create_workspace_recheck_uses_the_seed_closure() -> None:
    source = inspect.getsource(worker_workspace.create_workspace)
    recheck = re.search(
        r"_exact_required_card_inputs\(\s*path,\s*card,\s*allowed,\s*"
        r"materialized=frozenset\(\(\*live_seeded, \*support_seeded, \*seeded\)\),?\s*\)",
        source,
    )
    assert recheck is not None
    # The bare card re-derivation against the sparse worktree is gone.
    assert "_exact_required_card_inputs(path, card, allowed)" not in source
