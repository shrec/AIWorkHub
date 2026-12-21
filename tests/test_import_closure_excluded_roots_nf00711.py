"""NF-2026-00711: excluded-by-policy Python inputs are inert closure references.

A ``.py`` path Source Graph excludes by policy (``archive/`` trees,
``.aiworkhub/handoffs``) may be declared as an immutable/read_first reference.
It is still copied (returned by the closure) but is never a Python import
closure seed.  Live code keeps failing closed, and the refusal names the
closure edge that pulled the unresolved file in.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub.python_import_closure import resolve_local_python_imports
from aiworkhub.source_graph_lsp import path_excluded_from_workspace
from aiworkhub.worker_workspace import WorkspaceError

BROKEN_RELATIVE = "from . import missing_sibling\n"
HANDOFF_PKG = ".aiworkhub/handoffs/multifile-r3-x/candidate/src/aiworkhub"


def _write(repo: Path, relative: str, text: str) -> str:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return relative


def _resolve(repo: Path, seeds: list[str]) -> tuple[str, ...]:
    return resolve_local_python_imports(repo, seeds, use_cache=False)


@pytest.mark.parametrize(
    "relative",
    [
        "archive/old_tool/mod.py",
        f"{HANDOFF_PKG}/vscode_lm_bridge.py",
    ],
)
def test_excluded_seed_with_broken_relative_import_is_inert(
    tmp_path: Path, relative: str
) -> None:
    assert path_excluded_from_workspace(relative)
    _write(tmp_path, relative, BROKEN_RELATIVE)

    rows = _resolve(tmp_path, [relative])

    # Still returned, so still copied as a reference input; never refused.
    assert relative in rows


def test_handoff_candidate_package_is_inert_even_with_package_context(
    tmp_path: Path,
) -> None:
    init = _write(tmp_path, f"{HANDOFF_PKG}/__init__.py", "")
    bridge = _write(
        tmp_path, f"{HANDOFF_PKG}/vscode_lm_bridge.py", "from .missing import thing\n"
    )

    rows = _resolve(tmp_path, [init, bridge])

    assert set(rows) == {init, bridge}


def test_live_seed_with_same_relative_import_refuses_naming_root(
    tmp_path: Path,
) -> None:
    live = _write(tmp_path, "lib/mod.py", BROKEN_RELATIVE)
    assert not path_excluded_from_workspace(live)

    with pytest.raises(WorkspaceError) as caught:
        _resolve(tmp_path, [live])

    message = str(caught.value)
    assert message.startswith(
        "validation_python_relative_import_unresolved:lib/mod.py:level=1"
    )
    assert ":root=lib/mod.py" in message
    assert ":via=lib/mod.py" in message


def test_refusal_names_transitive_closure_edge(tmp_path: Path) -> None:
    _write(tmp_path, "src/pkg/__init__.py", "")
    seed = _write(tmp_path, "src/pkg/a.py", "from pkg import b\n")
    _write(tmp_path, "src/pkg/b.py", "from pkg import c\n")
    _write(tmp_path, "src/pkg/c.py", "from .missing import thing\n")

    with pytest.raises(WorkspaceError) as caught:
        _resolve(tmp_path, [seed])

    message = str(caught.value)
    assert message.startswith(
        "validation_python_relative_import_unresolved:src/pkg/c.py:pkg.missing"
    )
    assert f":root={seed}" in message
    assert ":via=src/pkg/b.py" in message


def test_excluded_seed_mixed_with_live_seed_keeps_live_fail_closed(
    tmp_path: Path,
) -> None:
    archived = _write(tmp_path, "archive/old/mod.py", BROKEN_RELATIVE)
    live = _write(tmp_path, "lib/mod.py", BROKEN_RELATIVE)

    with pytest.raises(WorkspaceError) as caught:
        _resolve(tmp_path, [archived, live])

    message = str(caught.value)
    assert "validation_python_relative_import_unresolved:lib/mod.py" in message
    assert ":root=lib/mod.py" in message
    assert archived not in message


def test_live_import_of_excluded_seed_promotes_it_and_fails_closed(
    tmp_path: Path,
) -> None:
    archived = _write(tmp_path, "archive/old.py", BROKEN_RELATIVE)
    live = _write(tmp_path, "lib/live.py", "import archive.old\n")

    with pytest.raises(WorkspaceError) as caught:
        _resolve(tmp_path, [archived, live])

    message = str(caught.value)
    assert message.startswith(
        f"validation_python_relative_import_unresolved:{archived}:level=1"
    )
    assert ":root=lib/live.py" in message
    assert ":via=lib/live.py" in message


def test_excluded_package_does_not_shadow_live_absolute_imports(
    tmp_path: Path,
) -> None:
    init = _write(tmp_path, f"{HANDOFF_PKG}/__init__.py", "")
    bridge = _write(tmp_path, f"{HANDOFF_PKG}/vscode_lm_bridge.py", "")
    archived_helper = _write(tmp_path, f"{HANDOFF_PKG}/helper.py", "")
    live = _write(tmp_path, "lib/live.py", "import aiworkhub.helper\n")

    rows = _resolve(tmp_path, [init, bridge, live])

    assert archived_helper not in rows
    assert set(rows) == {init, bridge, live}
