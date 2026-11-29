"""NF-2026-01040: an automatic validation_environment replay is keyed on the canonical base."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import validation_replay_policy as policy  # noqa: E402

_TASK = "TASK_REPLAY_BASE"
_PREDECESSOR = {"request_id": "req-pred-0001", "changed_path_hashes": {"src/x.py": "a" * 64}}
_BASE_A = "a" * 40
_BASE_B = "b" * 40


def _terminal(base_oid: Any = None) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "error": "sandbox launch failed",
        "validation": [
            {"declared_command": "python -m pytest -q tests/test_x.py", "returncode": 2,
             "failure_class": "tool_unavailable"}
        ],
    }
    if base_oid is not None:
        evidence["workspace"] = {"base_oid": base_oid}
    return {"substatus": "validation_environment", "evidence": evidence}


def _key(base_oid: Any = None) -> dict[str, Any]:
    return policy.replay_key(_TASK, _PREDECESSOR, _terminal(base_oid), "validation_environment")


def test_key_carries_base_oid_as_plain_string() -> None:
    assert _key(_BASE_A)["base_oid"] == _BASE_A
    assert _key(f"  {_BASE_A}\n")["base_oid"] == _BASE_A
    assert _key()["base_oid"] == ""
    assert policy.base_oid(None) == ""
    assert policy.base_oid({"evidence": {"workspace": "nope"}}) == ""
    assert policy.base_oid({"evidence": {"workspace": {"base_oid": {"x": 1}}}}) == ""
    # the base is not part of the failure signature: the signature stays comparable
    assert _key(_BASE_A)["failure_signature"] == _key(_BASE_B)["failure_signature"]
    assert _key(_BASE_A)["failure_signature"] == _key()["failure_signature"]


def test_same_signature_same_base_is_repeated() -> None:
    assert policy.same_failure(_key(_BASE_A), _key(_BASE_A)) is True


def test_same_signature_different_base_allows_replay() -> None:
    assert policy.same_failure(_key(_BASE_A), _key(_BASE_B)) is False
    assert policy.same_failure(_key(_BASE_B), _key(_BASE_A)) is False


def test_missing_base_on_either_side_is_repeated() -> None:
    assert policy.same_failure(_key(), _key(_BASE_A)) is True
    assert policy.same_failure(_key(_BASE_A), _key()) is True
    assert policy.same_failure(_key(), _key()) is True
    assert policy.same_failure(_key(""), _key(_BASE_A)) is True


def test_legacy_key_without_base_oid_stays_comparable() -> None:
    legacy = {k: v for k, v in _key().items() if k != "base_oid"}
    assert "base_oid" not in legacy and legacy["schema_id"] == policy.KEY_SCHEMA_ID
    assert policy.same_failure(legacy, _key(_BASE_A)) is True
    assert policy.same_failure(legacy, _key()) is True


def test_different_base_does_not_bypass_other_fields() -> None:
    prior = _key(_BASE_A)
    other_signature = {**_key(_BASE_B), "failure_signature": "f" * 64}
    assert policy.same_failure(prior, other_signature) is False
    other_task = {**_key(_BASE_A), "task_id": "OTHER"}
    assert policy.same_failure(prior, other_task) is False
    assert policy.same_failure({**prior, "schema_id": "other"}, _key(_BASE_A)) is False
