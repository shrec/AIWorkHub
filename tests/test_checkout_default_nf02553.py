"""NF-2026-02553: hosted repos get a checkout their quality gate can run.

(1) ``repo_default_checkout`` resolves ``"full"`` for a repo whose root holds a
    non-Python build manifest (CMake, ...) and no Python manifest; a Python or
    empty repo stays sparse. ``worker_checkout`` in ``project.json`` overrides
    the derived default both ways; a malformed value refuses naming the key.
(2) task_create warns (non-blocking) when a card states ``checkout=sparse`` on
    a repo whose default is full.
(3) task_amend_pending switches ``checkout``/``materialize`` on an amendable
    pending card and records old/new values; a launched card still refuses.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, manager_card_amend, task_store, worker_materialize  # noqa: E402
from aiworkhub.worker_materialize import CardCheckoutError, CheckoutPolicy  # noqa: E402

WARNING_CODE = "checkout_sparse_on_non_python_build_repo"


def _cmake(root: Path) -> Path:
    (root / "CMakeLists.txt").write_text("project(x)\n", encoding="utf-8")
    (root / "CMakePresets.json").write_text('{"version": 6}\n', encoding="utf-8")
    return root


def _project_config(root: Path, payload: Any) -> None:
    config = root.joinpath(*worker_materialize.PROJECT_CONFIG_RELATIVE)
    config.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    config.write_text(text, encoding="utf-8")


def _card(allowed: str, **extra: Any) -> dict[str, Any]:
    return {"allowed_writes": [allowed], "required_outputs": [], "read_first": [], **extra}


# --- (1) the repo default ---------------------------------------------------


def test_cmake_repo_defaults_to_full(tmp_path: Path) -> None:
    _cmake(tmp_path)
    assert worker_materialize.repo_default_checkout(tmp_path) == "full"


@pytest.mark.parametrize(
    "manifest",
    sorted(worker_materialize.NON_PYTHON_BUILD_MANIFESTS),
)
def test_each_non_python_manifest_defaults_to_full(tmp_path: Path, manifest: str) -> None:
    (tmp_path / manifest).write_text("x\n", encoding="utf-8")
    assert worker_materialize.repo_default_checkout(tmp_path) == "full"


@pytest.mark.parametrize("python_manifest", ["pyproject.toml", "setup.py", "setup.cfg"])
def test_python_manifest_keeps_sparse_even_beside_a_build_manifest(
    tmp_path: Path, python_manifest: str
) -> None:
    (tmp_path / python_manifest).write_text("x\n", encoding="utf-8")
    assert worker_materialize.repo_default_checkout(tmp_path) == "sparse"
    _cmake(tmp_path)
    assert worker_materialize.repo_default_checkout(tmp_path) == "sparse"


def test_empty_repo_stays_sparse(tmp_path: Path) -> None:
    assert worker_materialize.repo_default_checkout(tmp_path) == "sparse"


def test_manifest_directory_is_not_a_marker(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").mkdir()
    assert worker_materialize.repo_default_checkout(tmp_path) == "sparse"


def test_dart_stays_full_beside_a_python_manifest(tmp_path: Path) -> None:
    (tmp_path / "pubspec.yaml").write_text("name: x\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert worker_materialize.repo_default_checkout(tmp_path) == "full"


def test_project_config_overrides_the_derived_default_both_ways(tmp_path: Path) -> None:
    cmake = tmp_path / "cmake"
    cmake.mkdir()
    _cmake(cmake)
    _project_config(cmake, {"worker_checkout": "sparse"})
    assert worker_materialize.repo_default_checkout(cmake) == "sparse"
    python = tmp_path / "python"
    python.mkdir()
    (python / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    _project_config(python, {"worker_checkout": "FULL"})
    assert worker_materialize.repo_default_checkout(python) == "full"


@pytest.mark.parametrize("value", ["shallow", "", None, 1, ["full"]])
def test_invalid_worker_checkout_refuses_naming_the_key(tmp_path: Path, value: Any) -> None:
    _cmake(tmp_path)
    _project_config(tmp_path, {"worker_checkout": value})
    with pytest.raises(CardCheckoutError, match=r"^worker_checkout_invalid:unknown_value:") as info:
        worker_materialize.repo_default_checkout(tmp_path)
    assert info.value.field == "worker_checkout"


def test_malformed_project_config_refuses(tmp_path: Path) -> None:
    _cmake(tmp_path)
    _project_config(tmp_path, "{not json")
    with pytest.raises(CardCheckoutError, match="worker_checkout_invalid:config_invalid_json"):
        worker_materialize.repo_default_checkout(tmp_path)
    # checkout_policy keeps the worker_materialize refusal it always produced.
    with pytest.raises(CardCheckoutError, match="worker_materialize_invalid:config_invalid_json"):
        worker_materialize.checkout_policy(_card("src/a.cpp"), tmp_path)


def test_checkout_policy_without_checkout_on_cmake_repo_is_full(tmp_path: Path) -> None:
    _cmake(tmp_path)
    policy = worker_materialize.checkout_policy(_card("src/a.cpp"), tmp_path)
    assert policy.checkout == "full"
    assert policy.sparse_patterns(["/src/a.cpp"]) == ["/*"]
    stated = worker_materialize.checkout_policy(_card("src/a.cpp", checkout="sparse"), tmp_path)
    assert stated == CheckoutPolicy()


# --- (2) task_create warning ------------------------------------------------


@pytest.fixture
def create_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "taskrepo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _cmake(repo)
    # Both doors point at the tmp repo, whichever one repo_root() prefers.
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    # Manager identity, write gate and coordinator capability are not under
    # test (same admissions as nf01955/nf02237, minus the chmod'd token file).
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
            "window_id": "claude_vscode_4242",
        },
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda *_a, **_k: (True, ""))
    return repo


def _create(task_id: str, **extra: Any) -> dict[str, Any]:
    return core.create_task(
        task_id=task_id,
        title="cmake card",
        runner="claude_coding",
        topic="coding",
        objective="exercise the checkout default",
        acceptance=["created"],
        allowed_writes=["src/a.cpp"],
        required_outputs=["src/a.cpp"],
        validation=["pytest -q tests/test_a.py"],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
        **extra,
    )


def _codes(result: dict[str, Any]) -> list[str]:
    return [str(item.get("code")) for item in result.get("warnings") or []]


def test_explicit_sparse_on_cmake_repo_warns_but_creates(create_repo: Path) -> None:
    result = _create("NF02553_SPARSE", checkout="sparse")
    assert result["ok"] is True, result
    assert WARNING_CODE in _codes(result)
    stored = task_store.get_task(create_repo, "NF02553_SPARSE")
    assert stored["checkout"] == "sparse"


def test_absent_checkout_on_cmake_repo_does_not_warn(create_repo: Path) -> None:
    result = _create("NF02553_ABSENT")
    assert result["ok"] is True, result
    assert WARNING_CODE not in _codes(result)
    stored = task_store.get_task(create_repo, "NF02553_ABSENT")
    assert "checkout" not in stored
    assert worker_materialize.checkout_policy(stored, create_repo).checkout == "full"


def test_unresolvable_repo_default_is_an_advisory_not_a_failed_create(
    create_repo: Path,
) -> None:
    # The card is committed before the advisory runs: a malformed
    # worker_checkout must not raise out of task_create nor undo the card.
    _project_config(create_repo, {"worker_checkout": "shallow"})
    result = _create("NF02553_BADCFG", checkout="sparse")
    assert result["ok"] is True, result
    assert result["created"] is True
    stored = task_store.get_task(create_repo, "NF02553_BADCFG")
    assert stored["checkout"] == "sparse"
    rows = [
        row
        for row in result.get("warnings") or []
        if row.get("code") == "checkout_advisory_unavailable"
    ]
    assert len(rows) == 1, result.get("warnings")
    assert rows[0]["field"] == "worker_checkout"
    assert str(rows[0]["error"]).startswith("worker_checkout_invalid:unknown_value:")
    assert WARNING_CODE not in _codes(result)


# --- (3) task_amend_pending -------------------------------------------------


@pytest.fixture
def manager_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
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


def _insert_card(repo: Path, task_id: str, **overrides: Any) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": "claude",
        "topic": "coding",
        "status": "pending",
        "worker_status": "unclaimed",
        "objective": "build the cmake project",
        "allowed_writes": ["src/a.cpp"],
        "required_outputs": ["src/a.cpp"],
        "read_first": [],
        "forbidden": [],
        "validation": ["cmake --workflow --preset gnu"],
        "validation_roles": ["generic"],
        "work_kind": "generic",
        "history": [{"event": "created"}],
    }
    card.update(overrides)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at, started_at, claimed_by) "
            "VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id, card["runner"], card["topic"], card["status"], card["worker_status"],
                card["objective"], json.dumps(card), "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00", "", overrides.get("started_at"),
                overrides.get("claimed_by"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _stored(repo: Path, task_id: str) -> dict[str, Any]:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


def test_amend_pending_switches_checkout_to_full(manager_repo: Path) -> None:
    _insert_card(manager_repo, "T_CO", checkout="sparse")
    result = manager_card_amend.amend_pending("T_CO", checkout="FULL")
    assert result["ok"] is True, result
    assert result["state"] == "amended"
    assert result["fields"] == ["checkout"]
    assert (result["checkout_before"], result["checkout_after"]) == ("sparse", "full")
    card = _stored(manager_repo, "T_CO")
    assert card["checkout"] == "full"
    last = card["history"][-1]
    assert last["event"] == task_store.CARD_AMENDED_PENDING_EVENT
    assert last["fields"] == ["checkout"]
    assert (last["checkout_before"], last["checkout_after"]) == ("sparse", "full")
    assert task_store.unlaunched_pending_refusal(card, card) == ""


def test_amend_pending_states_sparse_on_a_card_without_checkout(manager_repo: Path) -> None:
    _insert_card(manager_repo, "T_ABSENT")
    result = manager_card_amend.amend_pending("T_ABSENT", checkout="sparse")
    assert result["ok"] is True, result
    assert result["fields"] == ["checkout"]
    assert result["checkout_before"] is None
    assert _stored(manager_repo, "T_ABSENT")["checkout"] == "sparse"


def test_amend_pending_same_checkout_is_unchanged(manager_repo: Path) -> None:
    _insert_card(manager_repo, "T_SAME", checkout="full")
    before = _stored(manager_repo, "T_SAME")
    result = manager_card_amend.amend_pending("T_SAME", checkout="full")
    assert result["ok"] is True, result
    assert result["state"] == "unchanged"
    assert _stored(manager_repo, "T_SAME") == before


def test_amend_pending_replaces_and_clears_materialize(manager_repo: Path) -> None:
    _insert_card(manager_repo, "T_MAT", materialize=["cmake/**"])
    result = manager_card_amend.amend_pending("T_MAT", materialize=["CMakePresets.json"])
    assert result["ok"] is True, result
    assert result["fields"] == ["materialize"]
    assert result["materialize_before"] == ["cmake/**"]
    assert _stored(manager_repo, "T_MAT")["materialize"] == ["CMakePresets.json"]
    cleared = manager_card_amend.amend_pending("T_MAT", materialize=[])
    assert cleared["ok"] is True, cleared
    assert "materialize" not in _stored(manager_repo, "T_MAT")


@pytest.mark.parametrize(
    ("amendment", "prefix"),
    [
        ({"checkout": "shallow"}, "checkout_invalid:unknown_value:"),
        ({"checkout": ""}, "checkout_invalid:unknown_value:"),
        ({"materialize": ["/abs"]}, "materialize_invalid:absolute:"),
    ],
)
def test_amend_pending_refuses_invalid_checkout_values(
    manager_repo: Path, amendment: dict[str, Any], prefix: str
) -> None:
    _insert_card(manager_repo, "T_BAD")
    before = _stored(manager_repo, "T_BAD")
    result = manager_card_amend.amend_pending("T_BAD", **amendment)
    assert result["ok"] is False
    assert str(result["error"]).startswith(prefix), result
    assert _stored(manager_repo, "T_BAD") == before


@pytest.mark.parametrize(
    "launch",
    [
        {"status": "processing"},
        {"started_at": "2026-01-02T00:00:00+00:00", "launch_request_id": "R1"},
    ],
)
def test_amend_pending_checkout_on_launched_card_refuses(
    manager_repo: Path, launch: dict[str, Any]
) -> None:
    _insert_card(manager_repo, "T_LAUNCHED", **launch)
    before = _stored(manager_repo, "T_LAUNCHED")
    result = manager_card_amend.amend_pending("T_LAUNCHED", checkout="full")
    assert result["ok"] is False
    assert str(result["error"]).startswith("task_amend_pending_refused:"), result
    assert _stored(manager_repo, "T_LAUNCHED") == before


def test_mcp_tool_exposes_and_passes_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiworkhub import server

    target = inspect.unwrap(server.aiworkhub_task_amend_pending)
    parameters = inspect.signature(target).parameters
    assert "checkout" in parameters and "materialize" in parameters
    captured: dict[str, Any] = {}

    def _fake(task_id: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(task_id=task_id, **kwargs)
        return {"ok": False, "error": "captured"}

    monkeypatch.setattr(manager_card_amend, "amend_pending", _fake)
    assert target("T_MCP", checkout="full", materialize=["x/**"]) == {
        "ok": False,
        "error": "captured",
    }
    assert captured["checkout"] == "full"
    assert captured["materialize"] == ["x/**"]
