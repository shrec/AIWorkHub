"""NF-2026-02764: task_create names a forbidden glob that covers a declared input.

The worker read gate refuses a read of any path matched by a whitespace-free
``forbidden`` glob, so a glob over ``read_first``, ``immutable_inputs``,
``materialize`` or a validation file operand leaves the worker unable to read
what the card needs.  ``task_create`` warns (never refuses) with
``forbidden_overlaps_declared_input:<field>:<path>``, matching with the gate's
own ``linux_read_roots.glob_regex``.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    linux_read_roots,
    task_forbidden_overlap,
    task_store,
)

_CLAUDE_IDENTITY = {
    "provider": "claude",
    "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
    "window_id": "claude_vscode_4242",
}
_WARNING_KEY = "forbidden_overlap_warnings"


@pytest.fixture
def coord(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    (root / "src" / "aiworkhub").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "vendor").mkdir()
    (root / "src" / "aiworkhub" / "widget.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests" / "test_widget.py").write_text("def test_x(): pass\n", encoding="utf-8")
    (root / "vendor" / "lib.c").write_text("int lib(void) { return 1; }\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    token = tmp_path / "coordinator.token"
    token.write_text("coord-token\n", encoding="utf-8")
    os.chmod(token, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(_CLAUDE_IDENTITY))
    return root


def _create(**overrides):
    kwargs = dict(
        task_id="T_FORBIDDEN_OVERLAP",
        title="forbidden overlap card",
        runner="claude_coding",
        topic="coding",
        objective="change the widget",
        acceptance=["it works"],
        allowed_writes=["src/aiworkhub/widget.py"],
        required_outputs=["src/aiworkhub/widget.py"],
        validation=["python3 -m pytest -q tests/test_widget.py"],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
    )
    kwargs.update(overrides)
    return core.create_task(**kwargs)


def test_forbidden_glob_over_immutable_input_is_named_and_card_is_created(coord):
    result = _create(forbidden=["vendor/*.c"], immutable_inputs=["vendor/lib.c"])
    assert result["ok"] is True, result
    assert result["created"] is True
    assert result[_WARNING_KEY] == [
        "forbidden_overlaps_declared_input:immutable_inputs:vendor/lib.c"
    ]
    card = json.loads(result["stdout"])
    assert card["forbidden"] == ["vendor/*.c"]
    assert card["immutable_inputs"] == ["vendor/lib.c"]


def test_card_without_overlap_carries_no_warning(coord):
    result = _create(forbidden=["vendor/*.h"], immutable_inputs=["vendor/lib.c"])
    assert result["ok"] is True, result
    assert _WARNING_KEY not in result
    plain = _create(task_id="T_NO_FORBIDDEN", immutable_inputs=["vendor/lib.c"])
    assert plain["ok"] is True, plain
    assert _WARNING_KEY not in plain


def test_read_first_line_suffix_is_stripped_before_matching(coord):
    result = _create(forbidden=["vendor/*.c"], read_first=["vendor/lib.c:10-20"])
    assert result["ok"] is True, result
    # The warning names the path, not the :N-M line suffix.
    assert result[_WARNING_KEY] == [
        "forbidden_overlaps_declared_input:read_first:vendor/lib.c"
    ]
    single = _create(
        task_id="T_SINGLE_LINE", forbidden=["vendor/*.c"], read_first=["vendor/lib.c:7"]
    )
    assert single[_WARNING_KEY] == [
        "forbidden_overlaps_declared_input:read_first:vendor/lib.c"
    ]


def test_directory_glob_matches_by_prefix_like_the_read_gate(coord):
    result = _create(forbidden=["vendor/**"], immutable_inputs=["vendor/lib.c"])
    assert result[_WARNING_KEY] == [
        "forbidden_overlaps_declared_input:immutable_inputs:vendor/lib.c"
    ]
    by_dir = _create(
        task_id="T_DIR_PREFIX", forbidden=["vendor"], immutable_inputs=["vendor/lib.c"]
    )
    assert by_dir[_WARNING_KEY] == [
        "forbidden_overlaps_declared_input:immutable_inputs:vendor/lib.c"
    ]


def test_prose_forbidden_entry_is_not_a_path_glob(coord):
    result = _create(forbidden=["do not touch vendor/*.c"], immutable_inputs=["vendor/lib.c"])
    assert result["ok"] is True, result
    assert _WARNING_KEY not in result


def test_materialize_entry_is_checked(coord):
    result = _create(forbidden=["vendor/*.c"], materialize=["vendor/lib.c"])
    assert result["ok"] is True, result
    assert result[_WARNING_KEY] == [
        "forbidden_overlaps_declared_input:materialize:vendor/lib.c"
    ]


def test_validation_file_operand_is_checked_only_when_it_exists(coord):
    repo = coord
    names = task_forbidden_overlap.forbidden_overlap_warnings(
        repo, ["vendor/*.c"], [], [], [], ["python3 -m pytest -q vendor/lib.c"]
    )
    assert names == ["forbidden_overlaps_declared_input:validation:vendor/lib.c"]
    absent = task_forbidden_overlap.forbidden_overlap_warnings(
        repo, ["vendor/*.c"], [], [], [], ["python3 -m pytest -q vendor/absent.c"]
    )
    assert absent == []


def test_matcher_is_the_read_gates_glob_regex(coord, monkeypatch):
    seen: list[str] = []
    real = linux_read_roots.glob_regex

    def spy(glob: str):
        seen.append(glob)
        return real(glob)

    monkeypatch.setattr(linux_read_roots, "glob_regex", spy)
    warnings = task_forbidden_overlap.forbidden_overlap_warnings(
        coord, ["vendor/*.c"], [], ["vendor/lib.c"], [], []
    )
    assert seen == ["vendor/*.c"]
    assert warnings == ["forbidden_overlaps_declared_input:immutable_inputs:vendor/lib.c"]
