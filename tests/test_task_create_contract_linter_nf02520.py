"""NF-2026-02520: contract_advice lints validation paths and carries one flat findings list.

- ``validation_paths`` reports ``validation_path_missing`` for a path a validation
  command names that is neither on disk nor covered by allowed_writes, and
  ``validation_path_outside_repo`` for ``..``/absolute tokens (never resolved).
- ``findings`` merges that with the testmap and ratchet parts as sorted,
  deduplicated ``{code, path, detail}`` rows; a clean card gets ``[]``.
- ``task_amend_pending`` replies with the advice of the card AFTER the amendment.
- Everything is advisory; a part that raises reports ``unavailable``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import card_contract_advice, core, manager_card_amend, task_store  # noqa: E402

EXISTING = "tests/test_widget.py"
MISSING = "tests/test_new_widget.py"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / EXISTING).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    return root


def _advice(root: Path, allowed: list[str], validation: list[str]) -> dict[str, Any]:
    return card_contract_advice.contract_advice(
        root, {"allowed_writes": allowed, "validation": validation}
    )


def _codes(advice: dict[str, Any]) -> list[tuple[str, str]]:
    return [(row["code"], row["path"]) for row in advice["findings"]]


def test_missing_unwritable_path_is_a_finding_naming_path_and_command(repo: Path) -> None:
    command = f"python -m pytest -q {MISSING}"
    advice = _advice(repo, [EXISTING], [command])

    part = advice["validation_paths"]
    assert part["status"] == "ok", part
    assert part["missing"] == [{"path": MISSING, "command": command}]
    assert advice["findings"] == [
        {
            "code": "validation_path_missing",
            "path": MISSING,
            "detail": f"{command!r} names a path that is not on disk and not writable",
        }
    ]


def test_clean_card_has_empty_findings(repo: Path) -> None:
    advice = _advice(repo, [EXISTING], [f"python -m pytest -q {EXISTING}::test_ok"])
    assert advice["findings"] == []
    assert advice["validation_paths"]["missing"] == []
    assert "unavailable_parts" not in advice


@pytest.mark.parametrize(
    ("allowed", "validation"),
    [
        ([MISSING], [f"python -m pytest -q {MISSING}"]),
        (["tests/test_new_*.py"], [f"python -m pytest -q {MISSING}"]),
        (["tests/"], [f"python -m pytest -q {MISSING}"]),
        ([], ["python -m pytest -q tests/"]),
        ([], ["python -m pytest -q tests/test_wid*.py"]),
        ([], [f".venv/bin/python -m pytest -q -p no:cacheprovider {EXISTING}"]),
        ([], []),
    ],
)
def test_existing_or_writable_paths_are_not_flagged(
    repo: Path, allowed: list[str], validation: list[str]
) -> None:
    assert _advice(repo, allowed, validation)["findings"] == []


@pytest.mark.parametrize(
    "token", ["../outside/test_a.py", "/abs/test_a.py", "C:/abs/test_a.py", "tests/../../x.py"]
)
def test_escaping_token_is_outside_repo_and_not_resolved(repo: Path, token: str) -> None:
    command = f"python -m pytest -q {token}"
    # Even a writable-looking allowed_writes entry cannot legitimise an escape.
    advice = _advice(repo, [token, "tests/"], [command])
    assert advice["validation_paths"]["outside_repo"] == [{"path": token, "command": command}]
    assert [row["code"] for row in advice["findings"]] == ["validation_path_outside_repo"]
    assert advice["findings"][0]["path"] == token


def test_findings_are_sorted_and_deduplicated(repo: Path) -> None:
    first = "python -m pytest -q tests/test_b.py tests/test_a.py"
    second = "python -m pytest -q tests/test_a.py::test_x"
    advice = _advice(repo, [], [first, second])
    assert _codes(advice) == [
        ("validation_path_missing", "tests/test_a.py"),
        ("validation_path_missing", "tests/test_b.py"),
    ]
    assert advice["findings"][0]["detail"].startswith(repr(first))


def test_findings_merge_testmap_and_ratchet_parts(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        card_contract_advice,
        "_testmap_part",
        lambda *_a: {
            "status": "ok",
            "suggested_validation_tests": [
                {"test": "tests/test_z.py", "score": 8, "production_path": "src/aiworkhub/z.py"}
            ],
            "allowed_writes_missing_tests": ["tests/test_z.py"],
        },
    )
    monkeypatch.setattr(
        card_contract_advice,
        "_ratchet_part",
        lambda *_a: {
            "status": "ok",
            "ratchet_headroom_warnings": [
                {"path": "src/aiworkhub/z.py", "lines": 95, "ceiling": 100, "headroom": 5}
            ],
        },
    )
    advice = _advice(repo, ["src/aiworkhub/z.py"], [f"python -m pytest -q {MISSING}"])
    assert _codes(advice) == [
        ("ratchet_headroom", "src/aiworkhub/z.py"),
        ("testmap_test_not_writable", "tests/test_z.py"),
        ("validation_path_missing", MISSING),
    ]
    by_code = {row["code"]: row["detail"] for row in advice["findings"]}
    assert "src/aiworkhub/z.py" in by_code["testmap_test_not_writable"]
    assert "95" in by_code["ratchet_headroom"]
    # The pre-existing keys are untouched.
    assert advice["testmap"]["allowed_writes_missing_tests"] == ["tests/test_z.py"]
    assert advice["advisory"] is True


def test_raising_part_is_unavailable_never_clean(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: Any) -> dict[str, Any]:
        raise RuntimeError("disk gone")

    monkeypatch.setattr(card_contract_advice, "_validation_paths_part", boom)
    advice = _advice(repo, [], [f"python -m pytest -q {MISSING}"])
    assert advice["validation_paths"] == {
        "status": "unavailable",
        "reason": "validation_paths_failed:RuntimeError",
    }
    assert advice["findings"] == []
    assert "validation_paths" in advice["unavailable_parts"]


def test_malformed_part_result_degrades_findings_to_unavailable(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        card_contract_advice,
        "_ratchet_part",
        lambda *_a: {"status": "ok", "ratchet_headroom_warnings": [{"lines": 1}]},
    )
    advice = _advice(repo, [], [])
    assert advice["findings"] == []
    assert advice["findings_reason"].startswith("findings_failed:")
    assert "findings" in advice["unavailable_parts"]


def test_non_mapping_plan_keeps_the_unavailable_shape(repo: Path) -> None:
    advice = card_contract_advice.contract_advice(repo, None)  # type: ignore[arg-type]
    assert advice["testmap"]["status"] == "unavailable"
    assert advice["ratchet"]["status"] == "unavailable"
    assert "findings" not in advice


def test_validation_paths_over_the_cap_are_partial(repo: Path) -> None:
    names = " ".join(f"tests/test_n{index}.py" for index in range(70))
    advice = _advice(repo, [], [f"python -m pytest -q {names}"])
    part = advice["validation_paths"]
    assert part["status"] == "partial"
    assert part["paths_checked"] == card_contract_advice.MAX_VALIDATION_PATHS
    assert part["omitted_paths"] == 70 - card_contract_advice.MAX_VALIDATION_PATHS
    # The unchecked tail is a finding, never a silently clean result.
    over = [row for row in advice["findings"] if row["code"] == "validation_paths_over_cap"]
    assert len(over) == 1, advice["findings"]
    assert f"{part['omitted_paths']} validation paths were not checked" in over[0]["detail"]


# --- task_amend_pending carries the advice of the amended card ------------------------


@pytest.fixture
def manager_repo(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (repo / ".git").mkdir()
    task_store.initialize_repository(repo)
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": "SESSION-A", "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "test_route"))
    return repo


def _insert_card(repo: Path, task_id: str) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": "claude",
        "topic": "coding",
        "status": "pending",
        "worker_status": "unclaimed",
        "objective": "add widget test",
        "allowed_writes": [EXISTING],
        "required_outputs": [EXISTING],
        "read_first": [],
        "forbidden": [],
        "validation": [f"pytest -q {EXISTING}"],
        "validation_roles": ["generic"],
        "work_kind": "generic",
        "needfix_ids": ["NF-2026-02520"],
        "history": [{"event": "created"}],
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at, started_at, claimed_by) "
            "VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, '', NULL, NULL)",
            (
                task_id, card["runner"], card["topic"], card["status"], card["worker_status"],
                card["objective"], json.dumps(card), "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_amend_reply_advice_is_computed_after_the_amendment(manager_repo: Path) -> None:
    _insert_card(manager_repo, "T_LINT")
    command = f"pytest -q {MISSING}"

    first = manager_card_amend.amend_pending("T_LINT", validation=[command])
    assert first["ok"] is True, first
    assert [(row["code"], row["path"]) for row in first["contract_advice"]["findings"]] == [
        ("validation_path_missing", MISSING)
    ]

    second = manager_card_amend.amend_pending("T_LINT", allowed_writes=[MISSING])
    assert second["ok"] is True, second
    advice = second["contract_advice"]
    assert advice["validation_paths"]["missing"] == []
    assert "validation_path_missing" not in {row["code"] for row in advice["findings"]}
    # The reply stdout stays the original three-key receipt.
    assert set(json.loads(second["stdout"])) == {"task_id", "state", "fields"}


def test_amend_advice_failure_is_unavailable_and_never_fails_the_amend(
    manager_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_card(manager_repo, "T_LINT2")

    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("advice down")

    monkeypatch.setattr(card_contract_advice, "contract_advice", boom)
    result = manager_card_amend.amend_pending("T_LINT2", validation=[f"pytest -q {MISSING}"])
    assert result["ok"] is True, result
    advice = result["contract_advice"]
    assert advice["status"] == "unavailable"
    assert advice["reason"] == "contract_advice_failed:RuntimeError"
    assert "findings" not in advice
    assert advice["testmap"]["status"] == "unavailable"
