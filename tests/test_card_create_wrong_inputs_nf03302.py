"""Card creation names an input the launch would refuse or the worker cannot use.

NF-2026-03302: an oversized ``read_roots`` folder used to be refused only at
launch, without naming a file.  NF-2026-03303: an ``allowed_writes`` file under a
wrong directory cost a whole worker run.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import card_read_roots, core, core_task_create, task_store
from aiworkhub.card_read_roots import read_root_seed_paths, refuse_unseedable_read_roots
from aiworkhub.task_create_warnings import ALLOWED_WRITES_ELSEWHERE_MAX, allowed_writes_elsewhere


def _write(path: Path, text: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if any(part.casefold() in {".git", ".aiworkhub"} for part in tmp_path.resolve().parts):
        pytest.skip("basetemp below .aiworkhub/.git: read_roots forbids that component")
    root = tmp_path.resolve() / "repo"
    _write(root / "native" / "chat" / "engine.c")
    _write(root / "third_party" / "copy" / "engine.c")
    _write(root / "tests" / "test_ok.py", "def test_ok():\n    assert True\n")
    for index in range(ALLOWED_WRITES_ELSEWHERE_MAX + 1):
        _write(root / f"pkg{index}" / "__init__.py")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    task_store.initialize_repository(root)
    # The release cut's basetemp lies inside a git checkout: not what is tested here.
    monkeypatch.setattr(card_read_roots, "_nearest_git_ancestor", lambda _key: None)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": "SESSION-A", "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "test_route"))
    return root


def _create(allowed_writes: list[str], **extra: Any) -> dict[str, Any]:
    return core_task_create.create_task(
        "WRONG_INPUTS",
        "nf03302",
        "claude_opus-5",
        "coding",
        "do the thing",
        ["it works"],
        allowed_writes,
        validation=["pytest -q tests/test_ok.py"],
        required_outputs=allowed_writes[:1],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
        **extra,
    )


def _data_root(tmp_path: Path) -> Path:
    data = tmp_path.resolve() / "data"
    _write(data / "a_small.txt", "s" * 10)
    _write(data / "b_large.txt", "l" * 100)
    return data


def test_the_byte_refusal_names_the_largest_file(tmp_path: Path) -> None:
    data = _data_root(tmp_path)
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths([str(data)], repo_root=tmp_path, max_bytes=50)
    assert str(exc.value).endswith(":byte_limit:110>50:largest_file=100:data/b_large.txt")


def test_a_folder_the_launch_would_refuse_is_refused_at_creation(
    repo: Path, tmp_path: Path
) -> None:
    data = _data_root(tmp_path)
    with (data / "b_large.txt").open("r+b") as handle:
        handle.truncate(card_read_roots.MAX_SEEDED_READ_ROOT_BYTES)
    with pytest.raises(ValueError, match="read_roots_windows_unreadable:byte_limit:") as exc:
        refuse_unseedable_read_roots([str(data)], repo_root=repo, windows=True)
    assert "MiB" in exc.value.fields["read_roots_hint"]  # type: ignore[attr-defined]
    # Elsewhere a read root is granted in place, whatever its size.
    refuse_unseedable_read_roots([str(data)], repo_root=repo, windows=False)

    result = _create(["native/chat/engine.c"], read_roots=[str(data)])
    if os.name == "nt":
        assert result["ok"] is False
        assert "data/b_large.txt" in json.dumps(result), result
        assert result["read_roots_hint"] == card_read_roots.READ_ROOTS_HINT
        assert task_store.get_task(repo, "WRONG_INPUTS") is None
    else:
        assert result["ok"] is True, result
    assert not (repo / ".scratch").exists()  # the check copies nothing


def test_a_folder_that_fits_is_accepted(repo: Path, tmp_path: Path) -> None:
    result = _create(["native/chat/engine.c"], read_roots=[str(_data_root(tmp_path))])
    assert result["ok"] is True, result
    assert "read_roots_hint" not in result


def test_a_wrong_directory_names_where_the_file_is(repo: Path) -> None:
    result = _create(["src/tools/engine.c", "native/chat/engine.c", "src/tools/new.c"])
    assert result["ok"] is True, result
    assert result["allowed_writes_elsewhere"] == [
        {
            "path": "src/tools/engine.c",
            "exists_at": ["native/chat/engine.c", "third_party/copy/engine.c"],
        }
    ]
    assert "exists_at" in result["allowed_writes_hint"]


def test_new_files_globs_and_common_names_stay_quiet(repo: Path) -> None:
    quiet = ["native/chat/engine.c", "src/new.c", "src/tools/engine.*", "src/__init__.py"]
    assert allowed_writes_elsewhere(repo, quiet) == []
    result = _create(quiet)
    assert result["ok"] is True, result
    assert "allowed_writes_elsewhere" not in result
