"""NF-2026-03225: an initialized repository keeps the managed hook and settings current.

The compaction window is written only where nobody chose one; a bootstrap
refreshes a repository whose managed files are older than this package, and
leaves a missing hook, the source tree and a newer runtime's files alone.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

import aiworkhub.core as core
from aiworkhub import manager_recipe_tools as mrt
from aiworkhub import provider_tool_guards as guards
from aiworkhub._version import __version__
from test_recipe_seed_on_init_nf02873 import light_bootstrap  # noqa: F401  (fixture)

_HOOK = guards.CLAUDE_TOOL_GUARD_HOOK_REL.as_posix()
_SETTINGS = guards.CLAUDE_SETTINGS_REL.as_posix()
_FORMS: list[dict[str, Any]] = [
    {"autoCompactWindow": 123456},
    {"modelSettings": {"some-model": {"autoCompactWindow": 5000}}},
    {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "90000"}},
    {"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "60"}},
]


@pytest.fixture(autouse=True)
def _user_settings_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the user-level settings at an empty folder so the host's own never counts."""

    folder = tmp_path / "user-claude"
    folder.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def _settings(repo: Path) -> dict[str, Any]:
    return json.loads((repo / _SETTINGS).read_text(encoding="utf-8"))


def _snapshot(repo: Path) -> dict[str, bytes]:
    return {
        path.relative_to(repo).as_posix(): path.read_bytes()
        for path in sorted(repo.rglob("*"))
        if path.is_file()
    }


def _installed(repo: Path) -> Path:
    """An initialized repository whose hook copy then went stale."""

    guards.apply_repository_guards(repo)
    (repo / _HOOK).write_bytes(b"# stale copy\n")
    return repo


def _marker(repo: Path) -> Path:
    return repo / guards.MANAGED_GUARDS_MARKER_REL


def test_window_is_written_once_and_a_second_merge_changes_nothing(root: Path) -> None:
    first = guards.apply_repository_guards(root)
    assert _settings(root)["autoCompactWindow"] == guards.CLAUDE_AUTO_COMPACT_WINDOW == 280000
    assert _SETTINGS in first["changed"]
    before = _snapshot(root)

    second = guards.apply_repository_guards(root)

    assert second["changed"] == []
    assert _snapshot(root) == before


@pytest.mark.parametrize("form", _FORMS)
def test_a_project_choice_is_kept_and_nothing_is_added(root: Path, form: dict[str, Any]) -> None:
    (root / ".claude").mkdir()
    (root / _SETTINGS).write_text(json.dumps(form), encoding="utf-8")

    guards.apply_repository_guards(root)
    guards.apply_repository_guards(root)

    payload = _settings(root)
    assert payload.get("autoCompactWindow") == form.get("autoCompactWindow")
    for key, value in form.items():
        assert payload[key] == value


@pytest.mark.parametrize("form", _FORMS)
def test_a_user_level_choice_leaves_the_payload_without_a_window(
    root: Path, _user_settings_dir: Path, form: dict[str, Any]
) -> None:
    (_user_settings_dir / "settings.json").write_text(json.dumps(form), encoding="utf-8")

    guards.apply_repository_guards(root)

    assert "autoCompactWindow" not in _settings(root)
    assert "env" not in _settings(root)


def test_a_host_without_a_home_folder_counts_as_nothing_set(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setattr(guards.Path, "home", no_home)

    guards.apply_repository_guards(root)

    assert _settings(root)["autoCompactWindow"] == 280000


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", ""])
def test_a_malformed_user_file_counts_as_nothing_set(
    root: Path, _user_settings_dir: Path, text: str
) -> None:
    (_user_settings_dir / "settings.json").write_text(text, encoding="utf-8")

    guards.apply_repository_guards(root)

    assert _settings(root)["autoCompactWindow"] == 280000
    assert "env" not in _settings(root)


def test_a_differing_hook_is_replaced_and_the_second_bootstrap_is_current(root: Path) -> None:
    _installed(root)

    first = guards.refresh_repository_guards(root)

    assert first["state"] == "refreshed"
    assert _HOOK in first["changed"]
    assert guards.claude_tool_guard_installed(root)
    record = json.loads(_marker(root).read_text(encoding="utf-8"))
    # NF-2026-03359: the marker also names the runtime a hosted project's hook starts.
    assert set(record) == {
        "version", "hook_sha256", "python", "runtime_entry", "package_parent"
    }
    assert record["version"] == __version__
    assert record["hook_sha256"] == hashlib.sha256((root / _HOOK).read_bytes()).hexdigest()
    assert record["python"] == sys.executable
    before = _snapshot(root)

    assert guards.refresh_repository_guards(root) == {"state": "current"}
    assert _snapshot(root) == before


def test_a_stale_hook_under_a_current_marker_is_refreshed_again(root: Path) -> None:
    _installed(root)
    guards.refresh_repository_guards(root)
    (root / _HOOK).write_bytes(b"# stale again\n")

    assert guards.refresh_repository_guards(root)["state"] == "refreshed"
    assert guards.claude_tool_guard_installed(root)


def test_a_repository_without_the_hook_is_not_brought_back(root: Path) -> None:
    (root / ".claude").mkdir()
    (root / _SETTINGS).write_text("{}", encoding="utf-8")
    before = _snapshot(root)

    assert guards.refresh_repository_guards(root) == {"state": "skipped", "reason": "not_installed"}
    assert _snapshot(root) == before


def test_the_source_repository_is_left_byte_identical(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(root)
    monkeypatch.setattr(guards.instructions, "aiworkhub_source_repo", lambda _root: True)
    before = _snapshot(root)

    assert guards.refresh_repository_guards(root) == {
        "state": "skipped",
        "reason": "source_repository",
    }
    assert _snapshot(root) == before


@pytest.mark.parametrize("newer", ["999.0.0", "%d.0.0" % (int(__version__.split(".")[0]) + 1)])
def test_a_newer_runtime_marker_is_never_overwritten(root: Path, newer: str) -> None:
    _installed(root)
    marker = _marker(root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"version": newer, "hook_sha256": "x"}), encoding="utf-8")
    before = _snapshot(root)

    assert guards.refresh_repository_guards(root) == {"state": "skipped", "reason": "newer_runtime"}
    assert _snapshot(root) == before


@pytest.mark.parametrize("text", ["{broken", "[]", json.dumps({"version": "x.y"}), json.dumps({})])
def test_an_unreadable_marker_counts_as_older(root: Path, text: str) -> None:
    _installed(root)
    marker = _marker(root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(text, encoding="utf-8")

    assert guards.refresh_repository_guards(root)["state"] == "refreshed"
    assert json.loads(marker.read_text(encoding="utf-8"))["version"] == __version__


def test_versions_compare_as_integer_tuples() -> None:
    assert guards._version_tuple("0.10.0") > guards._version_tuple("0.9.0")
    assert guards._version_tuple("1.2") == (1, 2)
    assert guards._version_tuple("1.x") is None
    assert guards._version_tuple(None) is None


def test_malformed_settings_give_failed_and_no_marker(root: Path) -> None:
    _installed(root)
    (root / _SETTINGS).write_text("{not json", encoding="utf-8")

    result = guards.refresh_repository_guards(root)

    assert result["state"] == "failed"
    assert result["reason"].startswith("claude_settings_invalid")
    assert not _marker(root).exists()


def test_an_unwritable_runtime_folder_still_returns(root: Path) -> None:
    _installed(root)
    (root / ".aiworkhub").write_text("a file where the folder should be", encoding="utf-8")

    result = guards.refresh_repository_guards(root)

    assert result["state"] == "refreshed"
    assert guards.claude_tool_guard_installed(root)


def test_route_gate_calls_never_refresh(light_bootstrap, monkeypatch):  # noqa: F811
    calls: list[object] = []
    monkeypatch.setattr(guards, "refresh_repository_guards", lambda r: calls.append(r) or {})

    reply = core.manager_bootstrap()

    assert "guard_refresh" not in reply
    assert calls == []


def test_a_bootstrap_refreshes_in_place(light_bootstrap, monkeypatch):  # noqa: F811
    calls: list[object] = []
    monkeypatch.setattr(mrt, "schedule_seed", lambda _root: {})
    monkeypatch.setattr(core, "_schedule_claude_capture", lambda _root: {})
    monkeypatch.setattr(
        guards, "refresh_repository_guards", lambda r: calls.append(r) or {"state": "current"}
    )

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["guard_refresh"] == {"state": "current"}
    assert calls == [light_bootstrap]
