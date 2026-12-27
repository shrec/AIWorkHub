"""NF-2026-03252: card creation seeds an explicitly named ``.scratch`` glob,
names a materialize glob that seeds nothing, and accepts read_first files a
``depends_on`` card will create.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, core_task_create, task_store  # noqa: E402
from aiworkhub import toolchain_authority  # noqa: E402
from aiworkhub.worker_materialize import (  # noqa: E402
    MATERIALIZE_UNSEEDED_MAX,
    MATERIALIZE_UNSEEDED_TEXT_MAX,
    materialize_overlay_seedable,
    materialize_scratch_prefix,
    materialize_unseeded_entries,
)
from aiworkhub.worker_workspace_validation_authority import (  # noqa: E402
    _declared_workspace_seed_closure,
)

TEST_FILE = "tests/test_widget.py"
VALIDATION = f"pytest -q {TEST_FILE}"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _write(path: Path, text: str = "bytes\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def seed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "seedrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    _write(repo / "src" / "app.py", "VALUE = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    scratch = repo / ".scratch" / "d1"
    _write(scratch / "data" / "a.txt")
    _write(scratch / "data" / "sub" / "b.txt")
    _write(scratch / ".venv" / "x")
    _write(scratch / ".env", "SECRET=1\n")
    _write(scratch / "data" / ".env.local", "SECRET=2\n")
    _write(scratch / "data" / ".venv" / "y")
    return repo


def _seeded(repo: Path, globs: list[str]) -> list[str]:
    card = {
        "allowed_writes": ["src/app.py"],
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        "materialize": globs,
    }
    return list(_declared_workspace_seed_closure(repo, card, ("src/app.py",))[2])


def _scratch_rows(rows: list[str]) -> list[str]:
    return sorted(row for row in rows if row.startswith(".scratch/"))


# ------------------------------------------------- 1. explicit .scratch seeding


def test_a_scratch_glob_the_card_names_seeds_its_regular_files(seed_repo: Path) -> None:
    rows = _scratch_rows(_seeded(seed_repo, [".scratch/d1/data/**"]))

    assert rows == [".scratch/d1/data/a.txt", ".scratch/d1/data/sub/b.txt"]


def test_denylisted_names_and_symlinks_stay_refused_inside_scratch(seed_repo: Path) -> None:
    link = seed_repo / ".scratch" / "d1" / "data" / "link.txt"
    try:
        os.symlink(seed_repo / ".scratch" / "d1" / "data" / "a.txt", link)
    except (OSError, NotImplementedError):
        link = None  # symlinks unavailable on this host: the rest still holds

    rows = _scratch_rows(_seeded(seed_repo, [".scratch/d1/**"]))

    assert ".scratch/d1/data/a.txt" in rows
    assert not [row for row in rows if "/.venv/" in row or "/.env" in row]
    if link is not None:
        assert ".scratch/d1/data/link.txt" not in rows


@pytest.mark.parametrize("glob", ["**", "**/*.txt", ".scratch/**", ".scratch/*/data/**"])
def test_a_broad_glob_never_seeds_scratch(seed_repo: Path, glob: str) -> None:
    assert _scratch_rows(_seeded(seed_repo, [glob])) == []


def test_the_scratch_prefix_needs_two_leading_literal_components() -> None:
    assert materialize_scratch_prefix(".scratch/d1/data/**") == ".scratch/d1"
    assert materialize_scratch_prefix("./.scratch/d1") == ".scratch/d1"
    for glob in ("**", ".scratch", ".scratch/**", ".scratch/*/x", "src/.scratch/d1/**"):
        assert materialize_scratch_prefix(glob) is None, glob


def test_seedable_lifts_only_the_named_scratch_rows(seed_repo: Path) -> None:
    owned = frozenset({".scratch/d1/data/a.txt", ".scratch/d1/.venv/x"})

    assert not materialize_overlay_seedable(seed_repo, ".scratch/d1/data/a.txt")
    assert materialize_overlay_seedable(seed_repo, ".scratch/d1/data/a.txt", scratch_rows=owned)
    assert not materialize_overlay_seedable(
        seed_repo, ".scratch/d1/data/sub/b.txt", scratch_rows=owned
    )
    assert not materialize_overlay_seedable(seed_repo, ".scratch/d1/.venv/x", scratch_rows=owned)


# --------------------------------------------- 2. materialize_unseeded advisory


def test_unseeded_entries_name_nothing_matched_and_denied_path(seed_repo: Path) -> None:
    _write(seed_repo / "only_denied" / ".env", "SECRET=1\n")
    _write(seed_repo / "fine" / "ok.txt")

    entries = materialize_unseeded_entries(
        seed_repo, ["missing/dir/**", "only_denied/**", "fine/**", "src/app.py"]
    )

    assert entries == ["nothing_matched:missing/dir/**", "denied_path:only_denied/**"]


def test_unseeded_entries_are_bounded(seed_repo: Path) -> None:
    globs = [f"none{i}/**" for i in range(MATERIALIZE_UNSEEDED_MAX + 5)]
    long_glob = "/".join(["a"] * 150) + "/x"

    entries = materialize_unseeded_entries(seed_repo, [long_glob, *globs])

    assert len(entries) == MATERIALIZE_UNSEEDED_MAX
    assert all(len(entry) <= MATERIALIZE_UNSEEDED_TEXT_MAX for entry in entries)
    assert all(entry.startswith("nothing_matched:") for entry in entries)


@pytest.fixture
def manager_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / TEST_FILE).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _write(root / "docs" / "notes.md", "one\ntwo\n")
    _write(root / "denied" / ".env", "SECRET=1\n")
    task_store.initialize_repository(root)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": "SESSION-A", "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "test_route"))
    return root


def _create(task_id: str, read_first: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return core_task_create.create_task(
        task_id,
        "nf03252",
        "claude_opus-5",
        "coding",
        "do the thing",
        ["it works"],
        ["src/widget.py"],
        validation=[VALIDATION],
        read_first=read_first or [],
        required_outputs=["src/widget.py"],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
        **extra,
    )


def test_creation_names_a_glob_that_matches_nothing(manager_repo: Path) -> None:
    result = _create("MU_NOTHING", materialize=["gen/out/**"])

    assert result.get("ok") is True, json.dumps(result, default=str)[:1500]
    assert result["materialize_unseeded"] == ["nothing_matched:gen/out/**"]


def test_creation_names_a_glob_whose_only_matches_are_denied(manager_repo: Path) -> None:
    result = _create("MU_DENIED", materialize=["denied/**"])

    assert result.get("ok") is True, json.dumps(result, default=str)[:1500]
    assert result["materialize_unseeded"] == ["denied_path:denied/**"]


def test_creation_with_a_seedable_glob_has_no_advisory(manager_repo: Path) -> None:
    result = _create("MU_FINE", materialize=["docs/**"])

    assert result.get("ok") is True, json.dumps(result, default=str)[:1500]
    assert "materialize_unseeded" not in result


# ------------------------------------------- 3. read_first from a depends_on card


def _insert_card(repo: Path, task_id: str, **overrides: Any) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": "claude-worker",
        "topic": "coding",
        "status": "pending",
        "worker_status": "unclaimed",
        "objective": "produce it",
        "allowed_writes": ["src/dep_mod.py"],
        "required_outputs": [],
        "read_first": [],
        "forbidden": [],
        "validation": [VALIDATION],
        "validation_roles": ["generic"],
        "work_kind": "generic",
        "history": [{"event": "created"}],
    }
    card.update(overrides)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '')",
            (
                task_id, card["runner"], card["topic"], card["status"], card["worker_status"],
                json.dumps(card), "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_the_shared_check_accepts_dependency_covered_paths(manager_repo: Path) -> None:
    entries = ["gen/a.py", "gen/deep/b.py:1-3", "other.py"]

    assert toolchain_authority.read_first_missing_entries(
        manager_repo, entries, (), ["gen/a.py", "gen/deep/*.py"]
    ) == ("other.py",)
    assert toolchain_authority.read_first_missing_entries(manager_repo, entries) == tuple(entries)


def test_creation_accepts_read_first_a_dependency_output_will_create(
    manager_repo: Path,
) -> None:
    _insert_card(manager_repo, "DEP_OUT", required_outputs=["gen/made.py"])
    _insert_card(manager_repo, "DEP_GLOB", allowed_writes=["gen/more/*.py"])

    result = _create(
        "RF_DEP", ["gen/made.py", "gen/more/x.py:1-4"], depends_on=["DEP_OUT", "DEP_GLOB"]
    )

    assert result.get("ok") is True, json.dumps(result, default=str)[:1500]


def test_creation_without_the_dependency_still_refuses_the_same_read_first(
    manager_repo: Path,
) -> None:
    _insert_card(manager_repo, "DEP_OUT", required_outputs=["gen/made.py"])

    result = _create("RF_NODEP", ["gen/made.py"])

    assert result["ok"] is False
    assert "read_first_path_missing:gen/made.py" in json.dumps(result)


def test_creation_refuses_a_path_no_dependency_covers_or_an_unknown_dependency(
    manager_repo: Path,
) -> None:
    _insert_card(manager_repo, "DEP_OUT", required_outputs=["gen/made.py"])

    uncovered = _create("RF_OTHER", ["gen/other.py"], depends_on=["DEP_OUT"])
    unknown = _create("RF_UNKNOWN", ["gen/made.py"], depends_on=["NO_SUCH_CARD"])

    assert uncovered["ok"] is False
    assert "read_first_path_missing:gen/other.py" in json.dumps(uncovered)
    assert unknown["ok"] is False
    assert "read_first_path_missing:gen/made.py" in json.dumps(unknown)
