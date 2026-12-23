"""NF-2026-03059: host-stage reuse misses when the canonical source a selected test imports changed.

Another card accepted between the pre-review stage and accept edits a source
module the stage tests import; the stored result and rows must not be reused.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import host_validation_stage as hvs

TEST = "tests/test_thing.py"
SOURCE = "src/pkg/mod.py"
CARD = {"task_id": "TASK_NF03059", "host_commands": [["python", "-m", "pytest", "-q", TEST]]}
SEALED = {"src/pkg/other.py": "1" * 64}
CHANGED = "2" * 64


def _write(root: Path, relative: str, data: bytes) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    _write(tmp_path, TEST, b"from pkg import mod\n\n\ndef test_t():\n    assert mod.VALUE\n")
    _write(tmp_path, "tests/conftest.py", b"import pytest\n")
    _write(tmp_path, SOURCE, b"VALUE = 1\n")
    _write(tmp_path, "src/pkg/__init__.py", b"")
    _write(tmp_path, "docs/guide.md", b"hello\n")
    return tmp_path


def _base(root: Path) -> str:
    return hvs.card_canonical_base_digest(root, CARD)


def _row(root: Path) -> str:
    spec = hvs.parse_host_spec(CARD)
    return hvs.row_input_digest(
        spec,
        spec.commands[0],
        base_root=root,
        sealed_hashes=SEALED,
        changed_digest=CHANGED,
    )


def test_a_canonical_source_edit_changes_both_digests(root: Path) -> None:
    base, row = _base(root), _row(root)
    assert base and row
    _write(root, SOURCE, b"VALUE = 2\n")  # test, conftest chain and candidate unchanged
    assert _base(root) not in ("", base)
    assert _row(root) not in ("", row)


def test_a_new_canonical_source_module_changes_both_digests(root: Path) -> None:
    base, row = _base(root), _row(root)
    _write(root, "src/pkg/added.py", b"X = 1\n")
    assert _base(root) not in ("", base)
    assert _row(root) not in ("", row)


def test_an_unchanged_tree_reuses_and_non_source_changes_do_not_break_reuse(root: Path) -> None:
    base, row = _base(root), _row(root)
    assert base == _base(root) and row == _row(root)
    _write(root, "docs/guide.md", b"changed\n")
    _write(root, "docs/extra.py", b"Y = 2\n")
    _write(root, ".aiworkhub/state/note.py", b"Z = 3\n")
    _write(root, ".scratch/tmp.py", b"W = 4\n")
    _write(root, "tests/test_other.py", b"def test_o():\n    pass\n")
    _write(root, "src/pkg/__pycache__/mod.cpython-312.pyc", b"\0")
    assert _base(root) == base and _row(root) == row


def test_an_unreadable_source_input_yields_the_empty_digest(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = hvs._hash_path

    def unreadable(path):
        if Path(path).name == "mod.py":
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(hvs, "_hash_path", unreadable)
    assert _base(root) == ""
    assert _row(root) == ""


def test_a_source_tree_beyond_the_file_bound_yields_the_empty_digest(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hvs, "MAX_BASE_INPUT_FILES", 2)
    assert _base(root) == ""
