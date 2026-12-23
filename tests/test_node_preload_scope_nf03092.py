r"""NF-2026-03092: a node row works in a tree without a root package.json.

node resolves the lane's ``--require`` preload through trySelf, which walks up
from the working directory to the nearest package.json however the preload is
spelled.  In a tree without one the walk leaves the granted tree and meets an
ancestor's package.json (typically ``C:\Users\<user>\package.json``) that the
AppContainer may not read: ``Cannot read package config ...: operation not
permitted``.  The lane now places a minimal ``package.json`` in the request
root -- the tree's parent, which the lane already grants read-only -- when no
package.json exists from the working directory up to the tree root.  These
tests pin the placement rules (never in the tree, nothing above the tree
looked at, a tree with its own package.json untouched), the production lane
(same argv, env and grants as without the file), and a live AppContainer row
that fails without the file and passes with it.  The live test skips by name
off Windows, inside an AppContainer, or without node.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import test_appcontainer_native_build_canary_nf02670 as canary
from test_appcontainer_native_build_canary_nf02670 import short_root  # noqa: F401  (fixture)
from test_node_local_pipe_nf03087 import _Captured, _fake_node

from aiworkhub import windows_appcontainer as wac, windows_build_env as wbe

MARKER = b"{}\n"
ARGV = ["node", "--test", "a.mjs", "b.mjs"]


@pytest.fixture(autouse=True)
def _fresh_copy_cache() -> Any:
    wbe._NODE_COPY_CACHE.clear()
    yield
    wbe._NODE_COPY_CACHE.clear()


# ---------------------------------------------------------------------------
# the placement (windows_build_env.node_package_scope_marker)
# ---------------------------------------------------------------------------


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    """``ancestor/package.json`` above ``ancestor/req/{worktree,home}``."""
    ancestor = tmp_path / "ancestor"
    scratch = ancestor / "req"
    worktree = scratch / "worktree"
    (scratch / "home").mkdir(parents=True)
    worktree.mkdir()
    sentinel = ancestor / "package.json"
    sentinel.write_text('{"name": "ancestor"}\n', encoding="utf-8")
    return {"ancestor": ancestor, "scratch": scratch, "worktree": worktree, "sentinel": sentinel}


def test_a_tree_without_a_package_json_gets_the_marker_in_the_request_root_only(
    layout: dict[str, Path]
) -> None:
    placed = wbe.node_package_scope_marker(layout["scratch"], layout["worktree"], layout["worktree"])
    assert placed == layout["scratch"] / "package.json"
    assert placed.read_bytes() == MARKER
    assert wbe.is_node_scope_marker(layout["scratch"])
    assert list(layout["worktree"].iterdir()) == []  # nothing in the candidate tree
    assert sorted(path.name for path in layout["scratch"].iterdir()) == [
        "home", "package.json", "worktree",
    ]
    again = wbe.node_package_scope_marker(layout["scratch"], layout["worktree"], layout["worktree"])
    assert again == placed and placed.read_bytes() == MARKER


def test_a_subdirectory_cwd_is_covered_when_no_package_json_lies_between(
    layout: dict[str, Path]
) -> None:
    cwd = layout["worktree"] / "pkg" / "sub"
    cwd.mkdir(parents=True)
    placed = wbe.node_package_scope_marker(layout["scratch"], layout["worktree"], cwd)
    assert placed == layout["scratch"] / "package.json"


@pytest.mark.parametrize("where", ["root", "sub"])
def test_a_tree_with_its_own_package_json_is_left_as_it_is(
    layout: dict[str, Path], where: str
) -> None:
    cwd = layout["worktree"] / "pkg"
    cwd.mkdir()
    (layout["worktree"] if where == "root" else cwd).joinpath("package.json").write_text(
        "{}\n", encoding="utf-8"
    )
    assert wbe.node_package_scope_marker(layout["scratch"], layout["worktree"], cwd) is None
    assert not (layout["scratch"] / "package.json").exists()


def test_the_marker_is_not_placed_when_the_scratch_is_not_the_trees_parent_or_cwd_is_outside(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    scratch, tree = layout["scratch"], layout["worktree"]
    assert wbe.node_package_scope_marker(other, tree, tree) is None
    assert wbe.node_package_scope_marker(tree, tree, tree) is None
    assert wbe.node_package_scope_marker(scratch, tree, other) is None
    assert wbe.node_package_scope_marker(scratch, tree, scratch) is None
    assert not (scratch / "package.json").exists() and not (other / "package.json").exists()


def test_a_different_file_in_the_request_root_is_never_replaced(layout: dict[str, Path]) -> None:
    target = layout["scratch"] / "package.json"
    target.write_text('{"name": "someone else"}\n', encoding="utf-8")
    assert wbe.node_package_scope_marker(layout["scratch"], layout["worktree"], layout["worktree"]) is None
    assert target.read_text(encoding="utf-8") == '{"name": "someone else"}\n'
    assert not wbe.is_node_scope_marker(layout["scratch"])


def test_nothing_above_the_tree_is_looked_at_opened_or_changed(
    layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = layout["sentinel"]
    before = (sentinel.read_bytes(), sentinel.stat().st_mtime_ns)
    allowed = (layout["scratch"], layout["worktree"])
    seen: list[str] = []
    real_lexists, real_bytes = os.path.lexists, wbe._bounded_bytes

    def lexists(path: Any) -> bool:
        seen.append(str(path))
        return real_lexists(path)

    def bounded(path: Any, limit: int | None = None) -> bytes | None:
        seen.append(str(path))
        return real_bytes(path, limit)

    cwd = layout["worktree"] / "a" / "b"
    cwd.mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "lexists", lexists)
        patch.setattr(wbe, "_bounded_bytes", bounded)
        wbe.node_package_scope_marker(layout["scratch"], layout["worktree"], cwd)
    assert seen, "the walk looked at nothing"
    for name in seen:
        path = Path(name)
        assert path != sentinel, name
        assert any(path.parent == root or root in path.parents for root in allowed), name
    assert (sentinel.read_bytes(), sentinel.stat().st_mtime_ns) == before


# ---------------------------------------------------------------------------
# the production lane (worker_workspace._run_appcontainer_validation)
# ---------------------------------------------------------------------------


def _capture(request: Any) -> Any:
    raise _Captured(request)


def _prepared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    if os.name != "nt":
        pytest.skip("not_windows: the AppContainer validation lane composes only on Windows")
    monkeypatch.setattr(wbe, "_node_copy_answers", lambda source, copy: True)
    monkeypatch.setattr(wac, "launch_appcontainer", _capture)
    request = canary._request(tmp_path)
    tools = tmp_path / "tools"
    _fake_node(tools)
    key = next((name for name in request.env if name.upper() == "PATH"), "PATH")
    request.env[key] = f"{tools}{os.pathsep}{request.env.get(key, '')}"
    return request


def _launched(request: Any) -> tuple[Any, ...]:
    """What the lane hands the container: ``(argv, environment, grants)``.

    The ancestor facts are the host's ``lstat`` of live directories, whose
    times and sizes move between two launches, so only their keys are kept.
    """
    from aiworkhub import worker_workspace

    with pytest.raises(_Captured) as excinfo:
        worker_workspace._run_appcontainer_validation(
            list(ARGV), workspace=request.workspace, adapter_id="claude_cli",
            cwd=request.worktree, env=dict(request.env), timeout_seconds=60,
        )
    launch = excinfo.value.request
    grants = [(g.path, g.access, g.persistent) for g in launch.filesystem_grants]
    environment = dict(launch.environment)
    facts = json.loads(environment[wac.APPCONTAINER_ANCESTORS_ENV])
    environment[wac.APPCONTAINER_ANCESTORS_ENV] = ",".join(sorted(facts))
    return tuple(launch.argv), environment, grants


def _without_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wbe, "node_package_scope_marker", lambda *args, **kwargs: None)


def test_a_tree_with_its_own_root_package_json_runs_with_the_same_argv_env_and_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _prepared(tmp_path, monkeypatch)
    (request.worktree / "package.json").write_text("{}\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        _without_the_marker(patch)
        before = _launched(request)
    after = _launched(request)
    assert after == before
    assert "node-local-pipe" in " ".join(before[0])  # the row really ran the lane's node copy
    assert sorted(os.listdir(request.worktree.parent)) == ["home", "worktree"]
    assert sorted(path.name for path in request.worktree.iterdir()) == ["package.json"]


def test_a_tree_without_a_package_json_runs_with_the_same_argv_env_and_grants_plus_the_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _prepared(tmp_path, monkeypatch)
    root = request.worktree.parent
    with monkeypatch.context() as patch:
        _without_the_marker(patch)
        before = _launched(request)
    assert sorted(os.listdir(root)) == ["home", "worktree"]
    first = _launched(request)
    assert first == before  # the request root stays one read_execute grant
    assert (root / "package.json").read_bytes() == MARKER
    assert any(path == str(root) and access == "read_execute" for path, access, _ in first[2])
    assert list(request.worktree.iterdir()) == []  # never a file in the candidate tree
    assert _launched(request) == first  # the marker does not change what the root grant covers


# ---------------------------------------------------------------------------
# live: node --test in a tree without a package.json under an unreadable ancestor
# ---------------------------------------------------------------------------

_TEST_FILE = """import { test } from 'node:test';
import assert from 'node:assert/strict';

test('a row in a tree without a root package.json runs', () => {
  assert.equal(1 + 1, 2);
});
"""


def test_live_node_row_without_a_root_package_json_passes_inside_the_appcontainer(
    short_root: Path,  # noqa: F811  (the canary's fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import worker_workspace

    tools = canary._require_live("node")
    installed = Path(tools["node"])
    # The ancestor's package.json lies above the repository, outside every grant.
    ancestor = short_root / "package.json"
    ancestor.write_text('{"name": "ancestor"}\n', encoding="utf-8")
    ancestor_before = (ancestor.read_bytes(), ancestor.stat().st_mtime_ns)
    request = canary._request(short_root / "r")
    (request.worktree / "a.test.mjs").write_text(_TEST_FILE, encoding="utf-8")
    tree_before = sorted(path.name for path in request.worktree.rglob("*"))

    def run() -> Any:
        return worker_workspace._run_appcontainer_validation(
            [str(installed), "--test", "a.test.mjs"],
            workspace=request.workspace, adapter_id="claude_cli", cwd=request.worktree,
            env=dict(request.env), timeout_seconds=60,
        )

    # Without the marker the walk reaches the ancestor: the base commit's behaviour.
    with monkeypatch.context() as patch:
        _without_the_marker(patch)
        base = run()
    base_text = f"{base.stdout}\n{base.stderr}"
    if base.returncode == 0:
        pytest.skip(f"ancestor_readable_by_container: {ancestor} did not stop the row without the marker")
    assert "package config" in base_text, base_text[-2000:]
    completed = run()
    evidence = (completed.returncode, completed.stdout[-4000:], completed.stderr[-4000:])
    assert completed.returncode == 0, evidence
    assert (request.worktree.parent / "package.json").read_bytes() == MARKER
    assert sorted(path.name for path in request.worktree.rglob("*")) == tree_before
    assert (ancestor.read_bytes(), ancestor.stat().st_mtime_ns) == ancestor_before
