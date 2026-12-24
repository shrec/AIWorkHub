"""NF-2026-01118: ``_create_payload_from_card`` must round-trip every card field.

``continue_capped`` builds a successor with
``core.create_task(task_id=successor, **core._create_payload_from_card(card))``.
The projection dropped ``host_commands``/``host_sweep``, so a ``-c1`` successor
lost its host validation stage. The round-trip guard below pins every
``create_task`` parameter: it is either read back by the projection (and set to
a non-default value here) or listed in ``NOT_ROUND_TRIPPED`` with a reason, so
the next card field added to ``create_task`` cannot be silently dropped.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import card_read_roots, core, quality_evidence, skill_registry  # noqa: E402
from aiworkhub import host_heavy_slots, task_store, task_templates  # noqa: E402

HOST_COMMANDS = [["python", "-m", "pytest", "-q", "tests/test_host_gpu.py"]]
HOST_SWEEP = {"tests": ["tests/test_host_gpu.py"], "processes": 2}
SESSION_ID = "123e4567-e89b-42d3-a456-426614174000"

# create_task parameters the projection deliberately does not read back.
NOT_ROUND_TRIPPED: dict[str, str] = {
    "task_id": "identity of the new card, chosen by the caller (successor id)",
    "callback_required": (
        "manager-route provenance, not card contract; idempotency ignores it"
    ),
    "custom_template_escape": (
        "re-derived: create_task folds it into template_provenance, which is read back"
    ),
    "validation_exemption": (
        "derived from read_only and the write scope (already compared); a card "
        "declaring validation cannot carry one"
    ),
    "apply_contract_patch": (
        "a by-reference input resolved into allow_unchanged_required_outputs, "
        "which is read back"
    ),
    "review_target_task_id": (
        "internal system-reviewer routing (NF-2026-01095), never a card field"
    ),
    "validate_only": (
        "a dry-run switch: create_task returns before any card is written, so "
        "there is no stored value to read back"
    ),
    "windows_host": (
        "a create-time check on the validation rows (NF-2026-03068); the card "
        "stores no such field"
    ),
}

# Read back by the projection but derived at create time rather than declared
# by this test: a first create cannot supply a template receipt for a card it
# has not created yet.
DERIVED_ON_CREATE: dict[str, str] = {
    "template_provenance": "classify_task_card binds it; the readback must re-create",
}


def _first(values: Any, *, not_: Any = None) -> Any:
    return sorted(value for value in values if value != not_)[0]


def _behavioral_kind() -> tuple[str, list[str]]:
    """A non-generic work kind and the roles it requires."""
    for kind in sorted(quality_evidence.WORK_KINDS):
        if kind == quality_evidence.WORK_KIND_GENERIC:
            continue
        roles = list(quality_evidence._REQUIRED_BEHAVIORAL_ROLES.get(kind, ()))
        if roles:
            return kind, roles
    kind = _first(quality_evidence.WORK_KINDS, not_=quality_evidence.WORK_KIND_GENERIC)
    return kind, [_first(quality_evidence.VALIDATION_ROLES)]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "repo"
    # Its own git anchor, so a read root beneath it is not a foreign repository.
    (root / ".git").mkdir(parents=True)
    task_store.initialize_repository(root)
    for rel in (
        "src/widget.py",
        "src/kept.py",
        "docs/notes.md",
        "data/input.json",
        "tests/test_widget.py",
        "tests/test_host_gpu.py",
    ):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    core.previewed_plan_cache_invalidate()
    # The projection is under test, not read-root policy: a basetemp that itself
    # lives under e.g. ``.aiworkhub`` (the worker sandbox) must not refuse the
    # read root. Only components of the tmp repo's own ancestry are exempted, so
    # in an ordinary temp directory this changes nothing.
    ancestry = {part.casefold() for part in root.parent.parts}
    monkeypatch.setattr(
        card_read_roots,
        "_FORBIDDEN_COMPONENTS",
        card_read_roots._FORBIDDEN_COMPONENTS - ancestry,
    )
    monkeypatch.setattr(core, "repo_root", lambda: root)
    # A verified callback origin, so the successor create runs with the default
    # callback_required=True exactly as continue_capped does under a live manager.
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": SESSION_ID, "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "ok"))
    # A binding names an active Roadmap wave goal; the Roadmap itself is not
    # under test, only that the binding survives the projection.
    monkeypatch.setattr(core, "_wave_goal_binding_preflight_refusal", lambda *a, **k: None)
    monkeypatch.setattr(core, "apply_wave_goal_binding", lambda *a, **k: {"state": "applied"})
    yield root
    core.previewed_plan_cache_invalidate()


def _stored(root: Path, task_id: str) -> dict[str, Any]:
    _readiness, db_path = task_store._require_ready(root)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    assert row is not None, task_id
    return json.loads(row[0])


def _writable_kwargs(task_id: str, repo: Path) -> dict[str, Any]:
    """Every card-contract parameter of create_task at a non-default value."""
    work_kind, roles = _behavioral_kind()
    validation = [
        f"python -m pytest -q tests/test_widget.py -k case{index}"
        for index in range(len(roles))
    ]
    return {
        "task_id": task_id,
        "title": "NF-01118 round-trip card",
        "runner": "claude-worker",
        "topic": "coding",
        "objective": "Every create_task field survives the projection.",
        "acceptance": ["the successor keeps every contract field"],
        "allowed_writes": ["src/widget.py", "src/kept.py"],
        "forbidden": ["docs/notes.md"],
        "required_outputs": ["src/widget.py", "src/kept.py"],
        "allow_empty_required_outputs": ["src/widget.py"],
        "allow_unchanged_required_outputs": ["src/kept.py"],
        "validation": validation,
        "priority": _first(task_templates.ALLOWED_PRIORITIES, not_="normal"),
        "callback_required": False,
        "task_type": "research",
        "depends_on": ["NF01118-DEP"],
        "read_first": ["docs/notes.md"],
        "immutable_inputs": ["data/input.json"],
        "read_only": False,
        "max_live_tokens": 123_456,
        "work_kind": work_kind,
        "validation_roles": roles,
        "risk_tier": _first(task_templates.ALLOWED_RISK_TIERS),
        "difficulty": _first(task_templates.ALLOWED_DIFFICULTIES),
        "skill_task_family": _first(skill_registry.SKILL_TASK_FAMILIES),
        "skill_stage": _first(skill_registry.SKILL_STAGES),
        "skill_triggers": [_first(skill_registry.SKILL_TRIGGERS)],
        "skill_applicability": [_first(skill_registry.SKILL_APPLICABILITY)],
        "skill_path_scope": "src/widget.py",
        "custom_template_escape": task_templates.AUDITED_CUSTOM_ESCAPE,
        "wave_goal_binding": {
            "roadmap_id": "RM-2026-00001",
            "goal_id": "goal-nf01118",
            "predecessor_task_id": "NF01118-PRED",
        },
        # A root must be an existing directory whose nearest git ancestor is
        # the repo itself (card_read_roots._check_root).
        "read_roots": [str(repo / "docs")],
        "deny_read": ["docs/secret*.md"],
        "host_commands": HOST_COMMANDS,
        "host_sweep": HOST_SWEEP,
        "materialize": ["data/**"],
        "checkout": "full",
        "evidence": "measured: REG_FIX_GPU_470_COMBINED_001-c1 accepted with no host stage",
        "blind": True,  # NF-2026-03051: project_context.blind, read back as a bool
        "resource_class": host_heavy_slots.RESOURCE_CLASSES[0],  # NF-2026-03041
    }


def _replay(payload: dict[str, Any]) -> dict[str, Any]:
    """The successor create, exactly as continue_capped builds it."""
    replay = dict(payload)
    provenance = replay.get("template_provenance")
    if (
        isinstance(provenance, dict)
        and provenance.get("template_name") == task_templates.CUSTOM_TEMPLATE_NAME
    ):
        # Mirrors capped_continuation.continue_capped: a custom-escape card is
        # re-derived from its copied contract rather than re-supplying the receipt.
        replay["template_provenance"] = None
        replay["custom_template_escape"] = task_templates.AUDITED_CUSTOM_ESCAPE
    return replay


def test_every_create_task_parameter_is_round_tripped_or_named() -> None:
    parameters = set(inspect.signature(core.create_task).parameters)
    projected = set(core._create_payload_from_card({}))
    assert not set(NOT_ROUND_TRIPPED) & projected
    unaccounted = parameters - projected - set(NOT_ROUND_TRIPPED)
    assert not unaccounted, (
        f"create_task parameters neither read back by _create_payload_from_card "
        f"nor listed in NOT_ROUND_TRIPPED: {sorted(unaccounted)}"
    )
    assert projected <= parameters, sorted(projected - parameters)
    # The writable fixture sets every round-tripped field it can declare.
    declared = set(_writable_kwargs("X", Path("unused"))) - set(NOT_ROUND_TRIPPED)
    assert projected - declared - set(DERIVED_ON_CREATE) == set()


def test_projection_reads_back_host_fields_in_create_task_shape() -> None:
    card = {"host_commands": HOST_COMMANDS, "host_sweep": HOST_SWEEP}
    payload = core._create_payload_from_card(card)
    assert payload["host_commands"] == HOST_COMMANDS
    assert payload["host_sweep"] == HOST_SWEEP
    bare = core._create_payload_from_card({})
    assert bare["host_commands"] is None
    assert bare["host_sweep"] is None


def _assert_round_trip(repo: Path, kwargs: dict[str, Any], successor: str) -> dict[str, Any]:
    created = core.create_task(**kwargs)
    assert created["ok"] is True, (created.get("stderr"), created.get("violations"))
    original = _stored(repo, kwargs["task_id"])
    payload = core._create_payload_from_card(original)

    recreated = core.create_task(task_id=successor, **_replay(payload))
    assert recreated["ok"] is True, (recreated.get("stderr"), recreated.get("violations"))
    copy = _stored(repo, successor)
    assert core._create_payload_from_card(copy) == payload
    return copy


def test_writable_card_round_trips_through_create_task(repo: Path) -> None:
    kwargs = _writable_kwargs("NF01118-ORIG", repo)
    # depends_on must name an existing card.
    dependency = core.create_task(**_idempotency_kwargs("NF01118-DEP"))
    assert dependency["ok"] is True, dependency.get("stderr")
    successor = _assert_round_trip(repo, kwargs, "NF01118-ORIG-c1")

    assert successor["host_commands"] == HOST_COMMANDS
    assert successor["host_sweep"] == HOST_SWEEP
    payload = core._create_payload_from_card(successor)
    for name in sorted(set(kwargs) - set(NOT_ROUND_TRIPPED)):
        assert payload[name] == kwargs[name], name
    # Every projected field carries a non-default value through the round trip;
    # read_only=True cannot share a card with allowed_writes and has its own case.
    empty = core._create_payload_from_card({})
    for name in sorted(set(empty) - {"read_only"}):
        assert payload[name] != empty[name], name


def test_read_only_card_round_trips_through_create_task(repo: Path) -> None:
    # read_only=True cannot share a card with allowed_writes, so it gets its own case.
    kwargs = {
        "task_id": "NF01118-RO",
        "title": "NF-01118 read-only round-trip card",
        "runner": "claude-worker",
        "topic": "coding",
        "objective": "A read-only card survives the projection.",
        "acceptance": ["the successor stays read-only"],
        "allowed_writes": [],
        "read_only": True,
        "validation": ["python -m pytest -q tests/test_widget.py"],
        "callback_required": False,
        "custom_template_escape": task_templates.AUDITED_CUSTOM_ESCAPE,
        "host_sweep": HOST_SWEEP,
    }
    successor = _assert_round_trip(repo, kwargs, "NF01118-RO-c1")
    assert successor["read_only"] is True
    assert successor["host_sweep"] == HOST_SWEEP
    assert "host_commands" not in successor


def _idempotency_kwargs(task_id: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "title": "NF-01118 idempotent card",
        "runner": "claude-worker",
        "topic": "coding",
        "objective": "Re-creating the same card is idempotent.",
        "acceptance": ["same card, same answer"],
        "allowed_writes": ["src/widget.py"],
        "required_outputs": ["src/widget.py"],
        "validation": ["python -m pytest -q tests/test_widget.py"],
        "callback_required": False,
        "custom_template_escape": task_templates.AUDITED_CUSTOM_ESCAPE,
    }


@pytest.mark.parametrize("with_host", [True, False], ids=["host", "no_host"])
def test_same_id_recreate_stays_idempotent(repo: Path, with_host: bool) -> None:
    kwargs = _idempotency_kwargs(f"NF01118-IDEM-{int(with_host)}")
    if with_host:
        kwargs.update(host_commands=HOST_COMMANDS, host_sweep=HOST_SWEEP)

    first = core.create_task(**kwargs)
    assert first["ok"] is True, first
    again = core.create_task(**kwargs)

    assert again["ok"] is True, again
    assert again["receipt_state"] == "existing_identical"


def test_same_id_recreate_with_different_host_commands_conflicts(repo: Path) -> None:
    kwargs = _idempotency_kwargs("NF01118-IDEM-CONFLICT")
    kwargs["host_commands"] = HOST_COMMANDS
    assert core.create_task(**kwargs)["ok"] is True
    kwargs["host_commands"] = [["python", "-m", "pytest", "-q", "tests/test_widget.py"]]

    again = core.create_task(**kwargs)

    assert again["ok"] is False
    assert again["conflict_fields"] == ["host_commands"]
