"""Regression for NF-2026-02919: a stale-base candidate that never changed the
version line must not be refused as a version regression.

Measured: a card edited ``vscode-extension/extension.js`` for an unrelated UI
change while canonical moved EXPECTED_MCP_PACKAGE_VERSION 0.13.42 -> 0.13.43.
The candidate worktree still carried its stale base's 0.13.42 literal, so the
guard refused ``candidate=0.13.42:canonical=0.13.43`` although the accept-time
three-way merge would keep canonical's line.  A projection is a regression only
when the candidate CHANGED the value relative to its own base.
"""

import types

import pytest

from aiworkhub import process_launcher, process_launcher_promotion_guard as guard
from aiworkhub.process_launcher import ProcessManager, PromotionVersionRegression

RUNTIME_REL = "vscode-extension/extension.js"
VERSION_REL = "src/aiworkhub/_version.py"
BASE_OID = "a" * 40


def _js(value: str, ui: str = "old") -> str:
    return (
        f'const EXPECTED_MCP_PACKAGE_VERSION = "{value}";\n'
        f'const LABEL = "{ui}";\n'
    )


def _write(path, text) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _setup(tmp_path, *, base: str | None, candidate: str, canonical: str):
    repo = tmp_path / "canonical"
    worktree = tmp_path / "candidate"
    _write(repo / RUNTIME_REL, _js(canonical))
    _write(worktree / RUNTIME_REL, _js(candidate, ui="new"))
    base_text = None if base is None else _js(base)
    return repo, worktree, (lambda _relative: base_text)


def _projections(repo, worktree, reader):
    return guard._promotion_version_projections(
        repo, worktree, [RUNTIME_REL], base_reader=reader
    )


def test_untouched_version_line_against_newer_canonical_is_silent(tmp_path):
    repo, worktree, reader = _setup(
        tmp_path, base="0.13.42", candidate="0.13.42", canonical="0.13.43"
    )
    projections = _projections(repo, worktree, reader)
    assert projections == []
    report = guard.refuse_version_regression(projections)  # must not raise
    assert report["refused"] is False


def test_candidate_lowering_the_version_below_canonical_still_refuses(tmp_path):
    # base=X, candidate=X-1 (changed backwards), canonical=X.
    repo, worktree, reader = _setup(
        tmp_path, base="0.13.43", candidate="0.13.42", canonical="0.13.43"
    )
    projections = _projections(repo, worktree, reader)
    assert [p["candidate_version"] for p in projections] == ["0.13.42"]
    with pytest.raises(PromotionVersionRegression) as excinfo:
        guard.refuse_version_regression(projections)
    assert "candidate=0.13.42" in str(excinfo.value) or "0.13.42" in str(excinfo.value)


def test_candidate_changing_version_to_stale_value_still_refuses(tmp_path):
    # The candidate moved the line (0.13.40 -> 0.13.42) but stays behind canonical.
    repo, worktree, reader = _setup(
        tmp_path, base="0.13.40", candidate="0.13.42", canonical="0.13.43"
    )
    with pytest.raises(PromotionVersionRegression):
        guard.refuse_version_regression(_projections(repo, worktree, reader))


def test_without_a_base_the_guard_keeps_refusing_stale_candidate(tmp_path):
    repo, worktree, _ = _setup(
        tmp_path, base="0.13.42", candidate="0.13.42", canonical="0.13.43"
    )
    projections = guard._promotion_version_projections(repo, worktree, [RUNTIME_REL])
    assert len(projections) == 1
    with pytest.raises(PromotionVersionRegression):
        guard.refuse_version_regression(projections)


def test_base_file_absent_or_unreadable_keeps_refusing(tmp_path):
    repo, worktree, _ = _setup(
        tmp_path, base=None, candidate="0.13.42", canonical="0.13.43"
    )
    assert len(_projections(repo, worktree, lambda _r: None)) == 1

    def _broken(_relative):
        raise OSError("git_show_failed:128")

    assert len(_projections(repo, worktree, _broken)) == 1


def test_unparseable_candidate_stays_unverifiable_even_with_a_base(tmp_path):
    repo, worktree, reader = _setup(
        tmp_path, base="0.13.42", candidate="0.13.42", canonical="0.13.43"
    )
    _write(worktree / RUNTIME_REL, "const EXPECTED = 1;\n")
    projections = _projections(repo, worktree, reader)
    assert [p["candidate_version"] for p in projections] == [""]
    with pytest.raises(PromotionVersionRegression):
        guard.refuse_version_regression(projections)


def test_unparseable_base_keeps_refusing(tmp_path):
    repo, worktree, _ = _setup(
        tmp_path, base="0.13.42", candidate="0.13.42", canonical="0.13.43"
    )
    assert len(_projections(repo, worktree, lambda _r: "no version here\n")) == 1


def test_workspace_base_reader_requires_pinned_oid_and_repo(tmp_path):
    assert guard._workspace_version_base_reader(types.SimpleNamespace()) is None
    assert (
        guard._workspace_version_base_reader(
            types.SimpleNamespace(repo=str(tmp_path), base_oid="not-hex!")
        )
        is None
    )
    assert (
        guard._workspace_version_base_reader(
            types.SimpleNamespace(repo=str(tmp_path), base_oid=BASE_OID)
        )
        is not None
    )


def _production(tmp_path, monkeypatch, *, base, candidate, canonical):
    repo, worktree, reader = _setup(
        tmp_path, base=base, candidate=candidate, canonical=canonical
    )
    monkeypatch.setattr(guard, "_git_base_reader", lambda _root, _oid: reader)
    writes: list[list[str]] = []
    monkeypatch.setattr(
        process_launcher,
        "promote",
        lambda _ws, changed: writes.append(list(changed)) or list(changed),
    )
    workspace = types.SimpleNamespace(
        path=str(worktree), repo=str(repo), base_oid=BASE_OID
    )
    manager = ProcessManager(repo=repo, isolation_enabled=False)
    return manager, workspace, writes


def test_production_promotion_writes_stale_base_candidate_with_untouched_line(
    tmp_path, monkeypatch
):
    manager, workspace, writes = _production(
        tmp_path, monkeypatch, base="0.13.42", candidate="0.13.42", canonical="0.13.43"
    )
    manager._promote_accepted_candidate(workspace, [RUNTIME_REL])
    assert writes == [[RUNTIME_REL]]


def test_production_promotion_still_refuses_a_backwards_edit(tmp_path, monkeypatch):
    manager, workspace, writes = _production(
        tmp_path, monkeypatch, base="0.13.43", candidate="0.13.42", canonical="0.13.43"
    )
    with pytest.raises(PromotionVersionRegression):
        manager._promote_accepted_candidate(workspace, [RUNTIME_REL])
    assert writes == []
