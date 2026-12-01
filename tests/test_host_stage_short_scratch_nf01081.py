"""NF-2026-01081: the host stage's per-command TEMP is short enough for nested helpers.

On a 16-character Windows repository root the old ``.aiworkhub/temp/host_stage/
<32 hex>/<8 hex>/t`` TEMP left no room under the 258-character Windows cwd limit
for the AppContainer helper temp plus pytest's tmp_path plus the private LSP cwd
(WinError 267). Fakes only: no host stage runs on the canonical repository.
"""

from __future__ import annotations

import getpass
import os
import threading
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import windows_appcontainer as wac
from aiworkhub.validation_runner import projected_nested_lsp_cwd_length

REQUEST = "0123456789abcdef0123456789abcdef"  # a 32-hex coordinator request id
CANONICAL_REPO = PureWindowsPath("C:\\" + "x" * 13)  # a neutral 16-character root
WINDOWS_CWD_LIMIT = 258


def _workspace(tmp_path: Path) -> SimpleNamespace:
    tree = tmp_path / "cand"
    tree.mkdir(exist_ok=True)
    home = tmp_path / "home"
    return SimpleNamespace(path=tree, repo=tmp_path / "repo", home=home)


def _temp(tmp_path: Path, argv: list[str]) -> tuple[Path, list[str], Path]:
    workspace = _workspace(tmp_path)
    scratch_root = hvs.neutral_scratch_root(workspace.repo, REQUEST)
    tokens, env = hvs.validation_command(workspace, argv, scratch_root)
    temps = {env[key] for key in ("TEMP", "TMP", "TMPDIR")}
    assert len(temps) == 1
    return Path(temps.pop()), tokens, Path(workspace.repo)


def _on_canonical_repo(temp: Path, repo: Path) -> PureWindowsPath:
    return CANONICAL_REPO.joinpath(*temp.relative_to(repo).parts)


def test_per_command_temp_root_is_at_most_repo_plus_40_characters(tmp_path):
    temp, _tokens, repo = _temp(tmp_path, ["pytest", "-q", "tests"])
    assert temp.is_dir()
    assert len(str(temp)) - len(str(repo)) <= 40
    # The layout is <repo>/.aiworkhub/temp/<5 base36>/<1 base36>: 24 characters.
    assert len(str(temp)) - len(str(repo)) == len("/.aiworkhub/temp/abcde/0")
    assert len(str(_on_canonical_repo(temp, repo))) == len(str(CANONICAL_REPO)) + 24


def test_nested_lsp_cwd_from_the_new_temp_fits_on_the_canonical_repo_path(tmp_path):
    temp, _tokens, repo = _temp(tmp_path, ["pytest", "-q", "tests"])
    user = getpass.getuser() or "unknown"
    canonical = str(_on_canonical_repo(temp, repo))
    assert projected_nested_lsp_cwd_length(canonical, user) <= WINDOWS_CWD_LIMIT


def test_appcontainer_helper_temp_under_the_new_temp_still_fits(tmp_path):
    # Mirrors tests/test_windows_appcontainer.py's WinError 267 plan: a sandbox
    # root ``<TEMP>/s<pid>/.aiworkhub/runtime/worktrees`` gets the short helper
    # temp ``awh-helper/<hex>``; the nested LSP cwd under it must still fit.
    temp, _tokens, repo = _temp(tmp_path, ["pytest", "-q", "tests"])
    user = getpass.getuser() or "unknown"
    anchor = _on_canonical_repo(temp, repo) / f"s{os.getpid()}" / ".aiworkhub" / "runtime" / "worktrees"
    helper = anchor / wac._HELPER_TEMP_PARENT / ("0" * (2 * wac._HELPER_TEMP_LEAF_BYTES))
    assert projected_nested_lsp_cwd_length(str(helper), user) <= WINDOWS_CWD_LIMIT


def test_all_scratch_stays_under_the_repository_temp_area(tmp_path):
    temp, tokens, repo = _temp(tmp_path, ["pytest", "-q", "tests"])
    area = repo / ".aiworkhub" / "temp"
    (basetemp,) = [token for token in tokens if token.startswith("--basetemp=")]
    basetemp_path = Path(basetemp.split("=", 1)[1])
    assert temp.is_relative_to(area)
    assert basetemp_path.parent == temp
    assert not temp.is_relative_to(repo / ".aiworkhub" / "runtime")
    assert hvs.legacy_scratch_root(repo, REQUEST).is_relative_to(area)


def test_scratch_root_is_deterministic_and_distinct_per_request(tmp_path):
    first = hvs.neutral_scratch_root(tmp_path, REQUEST)
    assert first == hvs.neutral_scratch_root(tmp_path, REQUEST)
    assert first.parent == tmp_path / ".aiworkhub" / "temp"
    assert len(first.name) == hvs.SCRATCH_KEY_CHARS
    # Ids sharing a long prefix still get different roots.
    others = {hvs.neutral_scratch_root(tmp_path, REQUEST[:-1] + c).name for c in "0123456789"}
    assert len(others) == 10
    assert first.name != hvs.LEGACY_HOST_STAGE_SCRATCH


def test_concurrent_commands_claim_distinct_leaves(tmp_path):
    scratch_root = hvs.neutral_scratch_root(tmp_path, REQUEST)
    claimed: list[Path] = []
    lock = threading.Lock()

    def claim() -> None:
        leaf = hvs._claim_scratch_leaf(scratch_root)
        with lock:
            claimed.append(leaf)

    threads = [threading.Thread(target=claim) for _ in range(48)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(claimed) == 48 and len(set(claimed)) == 48
    assert all(leaf.parent == scratch_root and len(leaf.name) <= 2 for leaf in claimed)


def test_a_stale_leaf_is_skipped_and_exhaustion_is_refused_by_name(tmp_path, monkeypatch):
    scratch_root = hvs.neutral_scratch_root(tmp_path, REQUEST)
    (scratch_root / "0").mkdir(parents=True)
    assert hvs._claim_scratch_leaf(scratch_root).name == "1"
    monkeypatch.setattr(hvs, "MAX_SCRATCH_LEAVES", 2)
    with pytest.raises(hvs.HostStageError, match="host_stage_scratch_leaves_exhausted"):
        hvs._claim_scratch_leaf(scratch_root)


@pytest.mark.parametrize("bad", ["", "../escape", "a/b"])
def test_legacy_root_rejects_unsafe_request_ids(tmp_path, bad):
    with pytest.raises(hvs.HostStageError):
        hvs.legacy_scratch_root(tmp_path, bad)
