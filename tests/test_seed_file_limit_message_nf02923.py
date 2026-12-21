"""``seed_file_limit_exceeded`` names its limit, source, entry and example files."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from aiworkhub import worker_workspace as ww
from aiworkhub.validation_inputs import (
    CONFIG_RELATIVE_PATH,
    SCHEMA_ID,
    repo_validation_input_paths,
)
from aiworkhub.worker_workspace import WorkspaceError, seed_file_limit_error
from aiworkhub.worker_workspace_include_seed import _resolve_local_quoted_includes


def _write(repo: Path, relative: str, source: str = "") -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _assert_no_host_path(message: str, tmp_path: Path) -> None:
    assert str(tmp_path) not in message
    assert tmp_path.as_posix() not in message
    assert "\\" not in message


def test_helper_keeps_prefix_and_adds_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ww, "MAX_SEED_FILES", 7)
    error = seed_file_limit_error(
        9,
        source="workspace",
        entry="docs/**",
        files=["d.txt", "c.txt", "b.txt", "a.txt", "e.txt"],
    )
    assert isinstance(error, WorkspaceError)
    assert str(error) == (
        "seed_file_limit_exceeded:9 limit=7 source=workspace entry=docs/** "
        "files=a.txt,b.txt,c.txt"
    )


def test_helper_never_emits_an_absolute_host_path(tmp_path: Path) -> None:
    absolute = tmp_path / "secret" / "leak.txt"
    foreign = "\\".join(["C:", "Users", "someone", "x.txt"])
    message = str(
        seed_file_limit_error(
            4,
            source="native seed",
            entry=str(tmp_path),
            files=[str(absolute), foreign, "rel/ok.txt"],
        )
    )
    assert message.startswith("seed_file_limit_exceeded:4 ")
    _assert_no_host_path(message, tmp_path)
    assert "someone" not in message
    assert "rel/ok.txt" in message


def test_include_seed_message_names_source_limit_entry_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "h/a.h", '#include "b.h"\n')
    _write(tmp_path, "h/b.h", '#include "c.h"\n')
    _write(tmp_path, "h/c.h", '#include "d.h"\n')
    _write(tmp_path, "h/d.h")
    monkeypatch.setattr(ww, "MAX_SEED_FILES", 3)
    with pytest.raises(WorkspaceError) as caught:
        _resolve_local_quoted_includes(tmp_path, ["h/a.h"])
    message = str(caught.value)
    assert message.startswith("seed_file_limit_exceeded:4 ")
    assert " limit=3 " in message
    assert " source=include_seed " in message
    assert re.search(r" entry=h/[a-c]\.h ", message)
    assert message.endswith(" files=h/a.h,h/b.h,h/c.h")
    _assert_no_host_path(message, tmp_path)


def test_import_closure_message_names_source_limit_entry_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "src/pkg/__init__.py")
    _write(
        tmp_path,
        "src/pkg/seed.py",
        "import importlib\nimportlib.import_module('pkg.one')\n",
    )
    _write(tmp_path, "src/pkg/one.py")
    monkeypatch.setattr(ww, "MAX_SEED_FILES", 2)
    with pytest.raises(WorkspaceError) as caught:
        ww._resolve_local_python_imports(tmp_path, ("src/pkg/seed.py",))
    message = str(caught.value)
    assert message.startswith("seed_file_limit_exceeded:3 ")
    assert " limit=2 " in message
    assert " source=import_closure " in message
    assert re.search(r" entry=src/pkg/(one|__init__)\.py ", message)
    assert "files=src/pkg/__init__.py,src/pkg/one.py,src/pkg/seed.py" in message
    _assert_no_host_path(message, tmp_path)


def test_validation_inputs_message_names_source_limit_entry_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path,
        CONFIG_RELATIVE_PATH,
        json.dumps({"schema_id": SCHEMA_ID, "include": ["a", "b", "c", "d"]}),
    )
    monkeypatch.setattr(ww, "MAX_SEED_FILES", 2)
    with pytest.raises(WorkspaceError) as caught:
        repo_validation_input_paths(tmp_path)
    message = str(caught.value)
    assert message == (
        "seed_file_limit_exceeded:4 limit=2 source=validation_inputs "
        f"entry={CONFIG_RELATIVE_PATH} files=a,b,c"
    )
    _assert_no_host_path(message, tmp_path)


def test_workspace_expansion_names_the_heaviest_declared_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "one.txt")
    for index in range(3):
        _write(tmp_path, f"fx/{index}.txt")
    monkeypatch.setattr(ww, "MAX_SEED_FILES", 2)
    with pytest.raises(WorkspaceError) as caught:
        ww._expand_declared(tmp_path, ["one.txt", "fx/**"])
    message = str(caught.value)
    assert message.startswith("seed_file_limit_exceeded:4 limit=2 source=workspace ")
    assert " entry=fx/** " in message
    assert message.endswith(" files=fx/0.txt,fx/1.txt,fx/2.txt")
    _assert_no_host_path(message, tmp_path)
