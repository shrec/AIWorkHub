"""Audit of src/aiworkhub/core_task_create.py: proven defects and their controls.

Every ``xfail`` test asserts the CORRECT behaviour through ``core.create_task``
(the function ``aiworkhub_task_create``, ``aiworkhub_task_create_plan`` and the
NeedFix convert path call) and is strict.  Each has a passing control that
uses the same setup with a neighbouring input that already works.  The tests
after the defect pairs are passing tests for branches no other test covers.

One task store is built per module (initialising it dominates the run time in
the sandbox), so every test names its own task ids.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, core_task_create, quality_evidence, task_store, task_templates  # noqa: E402

SESSION_ID = "123e4567-e89b-42d3-a456-426614174000"
_IDS = itertools.count(1)


@pytest.fixture(scope="module")
def _store_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("audit_task_create") / "repo"
    (root / ".git").mkdir(parents=True)
    task_store.initialize_repository(root)
    for rel in ("src/widget.py", "src/kept.py", "tests/test_widget.py", "data/input.json"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    return root


@pytest.fixture
def repo(_store_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    core.previewed_plan_cache_invalidate()
    monkeypatch.setattr(core, "repo_root", lambda: _store_root)
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": SESSION_ID, "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "ok"))
    yield _store_root
    core.previewed_plan_cache_invalidate()


@pytest.fixture
def plain_repo(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "input.json").write_text("{}\n", encoding="utf-8")
    return tmp_path


def _create(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "task_id": f"AUDIT-TC-{next(_IDS)}",
        "title": "audit card",
        "runner": "claude-worker",
        "topic": "coding",
        "objective": "Change the widget.",
        "acceptance": ["it works"],
        "allowed_writes": ["src/widget.py"],
        "required_outputs": ["src/widget.py"],
        "validation": ["python -m pytest -q tests/test_widget.py"],
        "callback_required": False,
        "custom_template_escape": task_templates.AUDITED_CUSTOM_ESCAPE,
    }
    kwargs.update(overrides)
    return core.create_task(**kwargs)


def _db_path(root: Path) -> Path:
    _readiness, db_path = task_store._require_ready(root)
    return Path(db_path)


# --- 1. validate_only (the plan's check stage) passes a card create refuses ----


def test_control_validate_only_agrees_with_create_for_a_worker_runner(repo: Path) -> None:
    preview = _create(validate_only=True)
    assert preview["ok"] is True and preview["receipt_state"] == "validated", preview
    refused = _create(runner="codex")
    assert refused["ok"] is False
    assert refused["stderr"] == "worker_runner_required:coordinator_codex_forbidden"
    created = _create()
    assert created["ok"] is True and created["created"] is True, created


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/core_task_create.py:1632-1642 validate_only returns "
        "'validated' before the coordinator-runner refusal at :1667-1680, so "
        "aiworkhub_task_create_plan's check stage passes a card whose create is then "
        "refused after earlier plan cards exist, breaking its 'nothing exists afterwards' promise"
    ),
)
def test_validate_only_refuses_the_coordinator_runner_like_create(repo: Path) -> None:
    preview = _create(runner="codex", validate_only=True)
    assert preview["ok"] is False, preview  # create refuses this same card (see the control)


# --- 2. a retry after a lost answer loses the receipt warnings -----------------


def test_control_identical_retry_of_a_short_title_reconciles(repo: Path) -> None:
    first = _create(task_id="AUDIT-RETRY-SHORT")
    retry = _create(task_id="AUDIT-RETRY-SHORT")
    assert first["ok"] is True and "warnings" not in first
    assert retry["reconciled"] is True and retry["receipt_state"] == "existing_identical"
    assert "warnings" not in retry


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/core_task_create.py:1592-1613 reconcile_existing answers an "
        "identical retry without the title_truncated warning (and validation_auto_appended / "
        "validation_normalization), so a manager whose first aiworkhub_task_create answer was "
        "lost never learns the title was clipped"
    ),
)
def test_identical_retry_repeats_the_title_truncated_warning(repo: Path) -> None:
    long_title = " ".join(["abcdefghi"] * 50)
    first = _create(task_id="AUDIT-RETRY-LONG", title=long_title)
    assert first["warnings"][0]["code"] == "title_truncated"
    retry = _create(task_id="AUDIT-RETRY-LONG", title=long_title)
    assert retry["reconciled"] is True
    assert retry.get("warnings") == first["warnings"], retry


# --- 3. a declared risk_tier below the derived floor makes a retry a conflict --

_AUTH = {"allowed_writes": ["src/auth_gate.py"], "required_outputs": ["src/auth_gate.py"]}


def test_control_retry_with_a_declared_tier_equal_to_the_floor_reconciles(repo: Path) -> None:
    first = _create(task_id="AUDIT-TIER-HIGH", **_AUTH, risk_tier="high")
    assert first["ok"] is True, first
    card = json.loads(first["stdout"])
    assert card["risk_tier"] == "high" and card["risk_tier_origin"] == "declared"
    retry = _create(task_id="AUDIT-TIER-HIGH", **_AUTH, risk_tier="high")
    assert retry["reconciled"] is True, retry


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/core_task_create.py:1400 requested_payload compares the "
        "DECLARED tier while the card stores the raised EFFECTIVE tier (:1325) and "
        "_create_payload_from_card:104-112 reads that back, so an identical retry of "
        "aiworkhub_task_create / aiworkhub_task_create_plan (declared low on an auth path) is "
        "answered task_already_exists with conflict_fields ['risk_tier']"
    ),
)
def test_identical_retry_with_a_declared_tier_below_the_floor_reconciles(repo: Path) -> None:
    first = _create(task_id="AUDIT-TIER-LOW", **_AUTH, risk_tier="low")
    assert first["ok"] is True, first
    stored = json.loads(first["stdout"])
    assert stored["risk_tier"] == "high" and stored["risk_tier_origin"] == "declared"
    retry = _create(task_id="AUDIT-TIER-LOW", **_AUTH, risk_tier="low")
    assert retry["reconciled"] is True, retry.get("conflict_fields")


# --- 4. list-item refusals name neither the limit nor the item -----------------


def test_control_acceptance_item_at_the_limit_is_created(repo: Path) -> None:
    result = _create(acceptance=["x" * 1000])
    assert result["ok"] is True, result
    assert json.loads(result["stdout"])["acceptance"] == ["x" * 1000]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/core_task_create.py:620-652 (core.py:3841-3850 raises the bare "
        "ValueError) refuses a 1001-character acceptance item as plain invalid_acceptance with no "
        "limit and no item index, the exact one-word refusal the :435-444 comment measured for "
        "title/objective; aiworkhub_task_create managers must guess which of up to 128 items"
    ),
)
def test_over_long_list_item_refusal_names_the_limit(repo: Path) -> None:
    result = _create(acceptance=["it works", "x" * 1001])
    assert result["ok"] is False and result["stderr"] == "invalid_acceptance"
    assert "1000" in json.dumps(result), result


# --- 5. the output exceptions compare unnormalized spellings -------------------

_EXC = {"allowed_writes": ["src/widget.py", "src/kept.py"]}


def test_control_unchanged_output_exception_in_canonical_spelling_is_created(repo: Path) -> None:
    result = _create(
        **_EXC,
        required_outputs=["src/kept.py"],
        allow_unchanged_required_outputs=["src/kept.py"],
    )
    assert result["ok"] is True, result


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/core_task_create.py:1004-1011,1019-1026 compare the normalized "
        "exception path with the RAW required_outputs/allowed_writes text, so a Windows manager "
        "spelling src\\kept.py identically in both lists is refused as "
        "allow_unchanged_required_output_not_in_required_outputs although it is the same file "
        "(process_launcher.py:2235-2236 repeats the comparison)"
    ),
)
def test_unchanged_output_exception_spelled_with_backslashes_is_the_same_file(repo: Path) -> None:
    result = _create(
        **_EXC,
        required_outputs=["src\\kept.py"],
        allow_unchanged_required_outputs=["src\\kept.py"],
    )
    assert result["ok"] is True, result.get("stderr")


# --- passing tests for branches no other test covers --------------------------

_MISSING = "missing_in_repo_and_not_produced_by_card"
_ABSOLUTE = "not_repository_relative:absolute_or_empty"


@pytest.mark.parametrize(
    ("entry", "declared", "has_depends_on", "expected"),
    [
        ("canonical_head=abc123", [], False, "not_a_repository_path:contains_equals"),
        ("/etc/passwd", [], False, _ABSOLUTE),
        ("C:/data/input.json", [], False, _ABSOLUTE),
        ("  ", [], False, _ABSOLUTE),
        ("data/../../x.json", [], False, "escapes_repository:parent_segment"),
        ("data\\..\\..\\x.json", [], False, "escapes_repository:parent_segment"),
        ("gen/out.json", [], False, _MISSING),
        ("gen/out.json", ["gen/other.json"], False, _MISSING),
        ("gen/out.json", ["gen/out.json"], True, None),
        ("data/input.json", [], False, None),
        ("data\\input.json", [], False, None),
        ("./data/input.json", [], False, None),
        ("gen/out.json", ["gen/out.json"], False, None),
        ("./gen/out.json", ["gen/out.json"], False, None),
        ("gen/out.json", ["gen/*.json"], False, None),
        ("gen/out.json", [], True, None),
        ("gen/*.json", [], False, None),
    ],
)
def test_immutable_input_violation_reasons(
    plain_repo: Path, entry: str, declared: list[str], has_depends_on: bool, expected: str | None
) -> None:
    found = core_task_create.immutable_input_violations(plain_repo, [entry], declared, has_depends_on)
    assert found == ([] if expected is None else [(entry, expected)])


def test_immutable_input_violations_reports_every_bad_entry_in_order(plain_repo: Path) -> None:
    entries = ["x=1", "data/input.json", "/abs", "../up", "gen/none.json"]
    found = core_task_create.immutable_input_violations(plain_repo, entries)
    assert [entry for entry, _reason in found] == ["x=1", "/abs", "../up", "gen/none.json"]


def test_create_payload_from_an_empty_card_reads_back_every_default() -> None:
    payload = core_task_create._create_payload_from_card({})
    assert payload["title"] == "" and payload["priority"] == "normal"
    assert payload["task_type"] == "code" and payload["checkout"] == "sparse"
    assert payload["risk_tier"] is None and payload["difficulty"] is None
    assert payload["validation_roles"] == [] and payload["max_live_tokens"] is None
    assert payload["work_kind"] == quality_evidence.WORK_KIND_GENERIC
    assert payload["blind"] is False and payload["read_only"] is False


def test_create_payload_reads_back_declared_tier_but_not_a_derived_one() -> None:
    declared = core_task_create._create_payload_from_card(
        {"risk_tier": " HIGH ", "risk_tier_origin": "declared", "difficulty": " Standard "}
    )
    derived = core_task_create._create_payload_from_card(
        {"risk_tier": "high", "risk_tier_origin": " Derived "}
    )
    assert declared["risk_tier"] == "high" and declared["difficulty"] == "standard"
    assert derived["risk_tier"] is None


def test_create_payload_defaults_one_generic_role_per_validation_row() -> None:
    payload = core_task_create._create_payload_from_card(
        {"validation": ["a", "b"], "token_budget": {"cap_tokens": 5}, "project_context": {"blind": True}}
    )
    assert payload["validation_roles"] == [quality_evidence.VALIDATION_ROLE_GENERIC] * 2
    assert payload["max_live_tokens"] == 5 and payload["blind"] is True


def test_dependency_declared_writes_and_the_read_first_exemption(repo: Path) -> None:
    dep = {
        "task_id": "AUDIT-DEP",
        "allowed_writes": ["src/dep_out.py"],
        "required_outputs": ["src/dep_out.py"],
    }
    assert _create(**dep)["ok"] is True
    ids = ["AUDIT-DEP", "AUDIT-UNKNOWN"]
    assert core_task_create._dependency_declared_writes([], core._canonical_connect) == []
    found = core_task_create._dependency_declared_writes(ids, core._canonical_connect)
    assert found.count("src/dep_out.py") == 2  # required_outputs, then allowed_writes

    def unavailable() -> Any:
        raise task_store.TaskStoreError("store_unavailable")

    assert core_task_create._dependency_declared_writes(ids, unavailable) == []

    consumer = {"task_id": "AUDIT-USER", "read_first": ["src/dep_out.py"]}
    refused = _create(**consumer)
    assert refused["ok"] is False and refused["stderr"].startswith("read_first_path_missing:")
    assert refused["read_first_missing"] == ["src/dep_out.py"]
    accepted = _create(**consumer, depends_on=["AUDIT-DEP"])
    assert accepted["ok"] is True, accepted

    conn = sqlite3.connect(_db_path(repo))
    try:
        conn.execute("UPDATE tasks SET archived_at='2026-01-01T00:00:00+00:00' WHERE task_id='AUDIT-DEP'")
        conn.commit()
    finally:
        conn.close()
    assert core_task_create._dependency_declared_writes(ids, core._canonical_connect) == []


def test_georgian_title_and_objective_are_stored_bounded_and_reconcile(repo: Path) -> None:
    title = ("ქართული სათაური " * 18).strip()  # 3 bytes per Georgian letter
    objective = ("შეცვალე ვიჯეტი. " * 100).strip()
    assert len(title) <= task_templates.MAX_TITLE_LENGTH and len(title.encode()) > 600
    assert len(objective) <= task_templates.MAX_OBJECTIVE_LENGTH
    first = _create(task_id="AUDIT-GEORGIAN", title=title, objective=objective)
    assert first["ok"] is True, first
    card = json.loads(first["stdout"])
    assert card["title"] == title and card["objective"] == objective
    session_topic = card["project_context"]["session"]["topic"]
    assert session_topic and len(session_topic.encode()) <= 128
    assert len(card["project_context"]["ai_memory"]["query"].encode()) <= 512
    retry = _create(task_id="AUDIT-GEORGIAN", title=title, objective=objective)
    assert retry["reconciled"] is True and retry["receipt_state"] == "existing_identical"
    limit = task_templates.MAX_OBJECTIVE_LENGTH
    too_long = _create(objective="ა" * (limit + 1))
    assert too_long["ok"] is False
    assert "too_long" in too_long["stderr"] and too_long["limits"]["objective"] == limit


def test_create_work_counts_for_one_new_card(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Measured on a fresh card: 27 repo_root() calls, 7 sqlite3.connect, 2 subprocesses."""
    counts = {"repo_root": 0, "sqlite_connect": 0, "popen": 0}
    real_root, real_connect, real_popen = core.repo_root, sqlite3.connect, subprocess.Popen

    def counting_root() -> Path:
        counts["repo_root"] += 1
        return real_root()

    def counting_connect(*args: Any, **kwargs: Any) -> Any:
        counts["sqlite_connect"] += 1
        return real_connect(*args, **kwargs)

    class CountingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            counts["popen"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(core, "repo_root", counting_root)
    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    monkeypatch.setattr(subprocess, "Popen", CountingPopen)
    assert _create()["ok"] is True
    assert 1 <= counts["repo_root"] <= 60, counts
    assert 1 <= counts["sqlite_connect"] <= 12, counts
    assert counts["popen"] <= 6, counts
