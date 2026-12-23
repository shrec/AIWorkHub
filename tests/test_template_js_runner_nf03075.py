"""NF-2026-03075: JS/TS template validation follows the package's own runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import server, task_templates, worker_workspace

NODE = task_templates.COMMAND_NODE


def _manifest(directory: Path, data: Any) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data)
    (directory / "package.json").write_text(text, encoding="utf-8")


def _jest_package(directory: Path, **extra: Any) -> None:
    _manifest(directory, {"scripts": {"test": "jest"}, **extra})


def _expand(repo: Path | None, tests: list[str]) -> dict[str, Any]:
    return task_templates.expand_template(
        "bugfix_with_regression",
        production_paths=["src/aiworkhub/example.py"],
        test_paths=tests,
        repo_root=repo,
    )


def _js_rows(card: dict[str, Any]) -> list[str]:
    return [row for row in card["validation"] if row.startswith(("npm ", f"{NODE} "))]


def test_nested_package_runs_npm_with_prefix(tmp_path: Path) -> None:
    _jest_package(tmp_path / "web")
    rows = _js_rows(_expand(tmp_path, ["web/src/app.test.ts"]))
    assert rows == ["npm --prefix web test -- src/app.test.ts"]
    argv, _components = worker_workspace.parse_validation_command(rows[0])
    assert "--prefix" in argv and "test" in argv and argv[-1] == "src/app.test.ts"


def test_root_package_runs_plain_npm_test(tmp_path: Path) -> None:
    _manifest(tmp_path, {"scripts": {"test": "mocha"}})
    rows = _js_rows(_expand(tmp_path, ["a/x.test.js", "b/y.test.js"]))
    assert rows == ["npm test -- a/x.test.js b/y.test.js"]
    argv, _components = worker_workspace.parse_validation_command(rows[0])
    assert argv[-2:] == ["a/x.test.js", "b/y.test.js"][-2:]


@pytest.mark.parametrize(
    "manifest",
    [
        {"scripts": {"test": "tsc && echo ok"}},
        {"scripts": {"test": ""}},
        {"scripts": {"build": "jest"}},
        {"scripts": {"test": 5}},
        {"scripts": {"test": "jest-cli-wrapper"}},
        ["not", "an", "object"],
        "{ not json",
    ],
)
def test_unknown_runner_keeps_node_row(tmp_path: Path, manifest: Any) -> None:
    _manifest(tmp_path, manifest)
    card = _expand(tmp_path, ["a/x.test.js"])
    assert _js_rows(card) == [f"{NODE} --test a/x.test.js"]
    assert card["validation"] == _expand(None, ["a/x.test.js"])["validation"]


def test_runner_named_only_in_dev_dependencies(tmp_path: Path) -> None:
    _manifest(
        tmp_path, {"scripts": {"test": "run-tests"}, "devDependencies": {"vitest": "1"}}
    )
    assert _js_rows(_expand(tmp_path, ["x.test.ts"])) == ["npm test -- x.test.ts"]


def test_no_repo_root_or_no_manifest_is_byte_identical(tmp_path: Path) -> None:
    without_root = _expand(None, ["web/x.test.ts"])
    assert _js_rows(without_root) == [f"{NODE} --test web/x.test.ts"]
    assert _expand(tmp_path, ["web/x.test.ts"])["validation"] == without_root["validation"]


def test_oversized_manifest_is_skipped(tmp_path: Path) -> None:
    padding = "x" * (task_templates._MAX_PACKAGE_JSON_BYTES + 1)
    _jest_package(tmp_path, padding=padding)
    assert _js_rows(_expand(tmp_path, ["x.test.ts"])) == [f"{NODE} --test x.test.ts"]


def test_nearest_manifest_decides_and_does_not_climb(tmp_path: Path) -> None:
    _jest_package(tmp_path)
    _manifest(tmp_path / "pkg", {"scripts": {"test": "node run.js"}})
    rows = _js_rows(_expand(tmp_path, ["pkg/x.test.js"]))
    assert rows == [f"{NODE} --test pkg/x.test.js"]


def test_one_row_per_package_and_unknown_runners_share_a_row(tmp_path: Path) -> None:
    _jest_package(tmp_path / "web")
    _jest_package(tmp_path / "admin")
    tests = [
        "web/a.test.ts",
        "plain/p.test.js",
        "admin/b.test.ts",
        "web/c.test.ts",
        "other/q.test.js",
    ]
    assert _js_rows(_expand(tmp_path, tests)) == [
        "npm --prefix web test -- a.test.ts c.test.ts",
        f"{NODE} --test plain/p.test.js other/q.test.js",
        "npm --prefix admin test -- b.test.ts",
    ]


def test_manifest_outside_root_is_never_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _jest_package(outside)
    repo = tmp_path / "repo"
    repo.mkdir()
    try:
        (repo / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert _js_rows(_expand(repo, ["link/x.test.ts"])) == [f"{NODE} --test link/x.test.ts"]


def _stored_card(repo: Path, tests: list[str]) -> dict[str, Any]:
    card = _expand(repo, tests)
    provenance = task_templates.template_provenance_payload(
        card, classification_reason="explicit_template"
    )
    return {**card, "template_provenance": provenance}


def test_provenance_survives_without_repository_root(tmp_path: Path) -> None:
    _jest_package(tmp_path / "web")
    card = _stored_card(tmp_path, ["web/src/app.test.ts"])
    assert task_templates._authenticated_current_provenance(card) is not None


def test_provenance_survives_for_root_package_and_mixed_rows(tmp_path: Path) -> None:
    _jest_package(tmp_path / "web")
    card = _stored_card(tmp_path, ["web/a.test.ts", "plain/p.test.js"])
    assert len(_js_rows(card)) == 2
    assert task_templates._authenticated_current_provenance(card) is not None
    _jest_package(tmp_path)
    root_card = _stored_card(tmp_path, ["a/x.test.js"])
    assert task_templates._authenticated_current_provenance(root_card) is not None


@pytest.mark.parametrize(
    "edited",
    [
        "npm --prefix other test -- src/app.test.ts",
        "npm --prefix web test -- src/other.test.ts",
        "npm --prefix web run lint -- src/app.test.ts",
        "npm --prefix web test -- src/app.test.ts extra.test.ts",
        "npm test -- src/app.test.ts",
        "npm --prefix web test -- --watch src/app.test.ts",
    ],
)
def test_edited_npm_row_loses_provenance(tmp_path: Path, edited: str) -> None:
    _jest_package(tmp_path / "web")
    card = _stored_card(tmp_path, ["web/src/app.test.ts"])
    original = _js_rows(card)
    assert original == ["npm --prefix web test -- src/app.test.ts"]
    forged = {
        **card,
        "validation": [edited if row == original[0] else row for row in card["validation"]],
    }
    assert task_templates._authenticated_current_provenance(forged) is None


def test_server_tool_passes_repository_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _jest_package(tmp_path / "web")
    created: dict[str, Any] = {}

    def fake_create_task(**kwargs: Any) -> dict[str, Any]:
        created.update(kwargs)
        return {"ok": True, "task_id": kwargs["task_id"]}

    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    result = server.aiworkhub_task_create_from_template(
        task_id="nf03075-server-tool",
        title="Fix the grid hook",
        runner="claude_sonnet-5",
        topic="task_templates",
        objective="Repair the grid data hook and cover it with its test.",
        acceptance=["The hook returns the grid data."],
        template_id="bugfix_with_regression",
        production_paths=["web/src/app.ts"],
        test_paths=["web/src/app.test.ts"],
        echo_card=True,
    )
    assert result.get("ok") is not False, result
    assert "npm --prefix web test -- src/app.test.ts" in created["validation"]
    stored = {
        **created,
        "minimality_contract": task_templates.CANONICAL_MINIMALITY_CONTRACT,
    }
    assert task_templates._authenticated_current_provenance(stored) is not None
