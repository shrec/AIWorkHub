"""NF-2026-00432: a required_outputs entry naming a directory is refused up front.

Before this, an entry naming an existing directory (or ending in ``/``) passed
card creation and pending-card amend, a full provider run was spent, and only
finalization refused it with ``non_file_promotion_target``.  One helper,
``launch_preflight.required_output_directory_refusal``, now refuses it with
``required_output_is_directory:<path>`` and a ``<path>/**`` hint at creation,
at amend and -- for cards already stored -- at the launch preflight.  Files,
not-yet-existing paths and globs are unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    launch_preflight,
    manager_card_amend,
    task_store,
)

CODE = "required_output_is_directory"


# ------------------------------------------------------------------ helper


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("out/", f"{CODE}:out"),
        ("out\\", f"{CODE}:out"),
        ("missing/dir/", f"{CODE}:missing/dir"),  # trailing slash needs no disk
        ("out", f"{CODE}:out"),  # an existing directory
        ("out/nested", f"{CODE}:out/nested"),
        ("out/file.txt", None),  # an existing file
        ("out/new.txt", None),  # a path that does not exist yet
        ("out/**", None),  # globs are never judged as directories
        ("out/*", None),
        ("out/[ab].txt", None),
    ],
)
def test_helper_refuses_directories_only(tmp_path: Path, raw: str, expected: str | None) -> None:
    (tmp_path / "out" / "nested").mkdir(parents=True)
    (tmp_path / "out" / "file.txt").write_text("x\n", encoding="utf-8")
    assert launch_preflight.required_output_directory_refusal(tmp_path, raw) == expected


def test_hint_names_the_recursive_glob() -> None:
    hint = launch_preflight.required_output_directory_hint(f"{CODE}:out/nested")
    assert "out/nested/**" in hint


def test_amend_helper_is_the_preflight_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def sentinel(_root: Any, raw: str) -> str | None:
        seen.append(raw)
        return f"sentinel:{raw}" if raw == "b" else None

    monkeypatch.setattr(launch_preflight, "required_output_directory_refusal", sentinel)
    assert manager_card_amend.required_output_directory(tmp_path, ["a", "b", "c"]) == "sentinel:b"
    assert seen == ["a", "b"]


# ---------------------------------------------------------------- creation


@pytest.fixture
def writable_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    result = task_store.initialize_repository(root)
    assert result["ok"], result
    (root / "reports" / "sub").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "example.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
            "window_id": "claude_vscode_123",
        },
    )
    return root


def _create(task_id: str, allowed_writes: list[str], required_outputs: list[str]) -> dict[str, Any]:
    return core.create_task(
        task_id=task_id,
        title="Directory required output",
        runner="claude_worker",
        topic="coding",
        objective="Refuse a directory required output before any provider run.",
        acceptance=["one canonical row"],
        allowed_writes=allowed_writes,
        required_outputs=required_outputs,
        validation=["python -m pytest -q"],
        custom_template_escape="audited_custom_unclassified",
    )


@pytest.mark.parametrize(
    ("entry", "path"),
    [("reports", "reports"), ("reports/sub", "reports/sub"), ("reports/", "reports"),
     ("newdir/", "newdir")],
)
def test_create_refuses_directory_entry(writable_repo: Path, entry: str, path: str) -> None:
    result = _create(
        "TASK_DIR_OUTPUT", ["src/example.py", "reports/**", "newdir/**"], ["src/example.py", entry]
    )

    assert result["ok"] is False
    assert result["stderr"] == f"{CODE}:{path}"
    assert result["required_output_index"] == 1
    assert result["required_output"] == entry
    assert f"{path}/**" in result["contract_hint"]
    assert task_store.get_task(writable_repo, "TASK_DIR_OUTPUT") is None


@pytest.mark.parametrize(
    "outputs",
    [["src/example.py"], ["src/brand_new.py"], ["reports/**"]],
)
def test_create_keeps_files_new_paths_and_globs(writable_repo: Path, outputs: list[str]) -> None:
    result = _create("TASK_FILE_OUTPUT", ["src/example.py", "src/brand_new.py", "reports/**"], outputs)

    assert not str(result.get("stderr") or "").startswith(CODE), result
    if outputs != ["reports/**"]:
        assert result["ok"] is True, result


# ------------------------------------------------------------ launch preflight


@pytest.fixture
def _ample_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    ample = SimpleNamespace(total=1 << 40, used=0, free=1 << 40)
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", lambda _path: ample)


def _card(required_outputs: list[str]) -> dict[str, Any]:
    return {
        "task_id": "B",
        "runner": "runner_x",
        "topic": "topic_x",
        "status": "pending",
        "worker_status": "unclaimed",
        "allowed_writes": ["out/**"],
        "required_outputs": required_outputs,
    }


@pytest.mark.parametrize(("entry", "path"), [("out", "out"), ("out/", "out"), ("out/a", "out/a")])
def test_stored_directory_card_is_refused_at_launch(
    tmp_path: Path, _ample_disk: None, entry: str, path: str
) -> None:
    (tmp_path / "out" / "a").mkdir(parents=True)
    card = _card([entry])

    assert launch_preflight.launch_refusal(tmp_path, card) == f"{CODE}:{path}"
    with pytest.raises(RuntimeError, match=f"^{CODE}:{path}$"):
        launch_preflight.refuse_unwinnable_launch(tmp_path, card, RuntimeError)


@pytest.mark.parametrize("outputs", [["out/**"], ["out/a.txt"], ["out/new.txt"]])
def test_stored_file_or_glob_card_launches_as_before(
    tmp_path: Path, _ample_disk: None, outputs: list[str]
) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a.txt").write_text("x\n", encoding="utf-8")

    assert launch_preflight.launch_refusal(tmp_path, _card(outputs)) is None
