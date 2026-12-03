"""NF-01155: an unreadable Claude projects root yields no matching dirs.

In the AppContainer lane, ``is_dir``/``iterdir`` on the projects root raise
``PermissionError`` (WinError 5). ``_matching_project_dirs`` must treat that as
"no matching project directories" instead of propagating the error.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import claude_code_usage  # noqa: E402


def test_unreadable_root_is_dir_yields_no_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "projects"
    root.mkdir()
    (root / "slug").mkdir()
    original_is_dir = Path.is_dir

    def fake_is_dir(self: Path, *args: object, **kwargs: object) -> bool:
        if self == root:
            raise PermissionError(5, "Access is denied", str(self))
        return original_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)

    assert claude_code_usage._matching_project_dirs(root, "slug") == []


def test_unreadable_root_iterdir_yields_no_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "projects"
    root.mkdir()
    (root / "slug").mkdir()
    original_iterdir = Path.iterdir

    def fake_iterdir(self: Path) -> object:
        if self == root:
            raise PermissionError(5, "Access is denied", str(self))
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)

    assert claude_code_usage._matching_project_dirs(root, "slug") == []
