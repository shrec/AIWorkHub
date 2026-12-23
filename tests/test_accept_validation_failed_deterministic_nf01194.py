"""NF-2026-01194: a validation_failed correction passes the deterministic gate.

``task_fsm.deterministic_verification`` reports ``applicable=True, pass=False``
for every non-success substatus, so ``accept_review`` refused a
``validation_failed`` candidate offered WITH a manager correction at the
deterministic_verification gate even though ``accept_preview`` said it was not
blocked. These tests drive the real ``accept_review`` through the
NF-2026-01845 harness (imported, not copied):

* with a correction the gate no longer refuses ``deterministic_verification_failed``;
* without a correction the refusal is unchanged
  (``terminal_substatus_not_review_ready:validation_failed``);
* a ``claim_epoch`` mismatch is still refused, correction or not.
"""

from __future__ import annotations

import sys
from pathlib import Path
from pathlib import Path
from typing import Any
import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402
import test_manager_correction_validation_failed_nf01845 as _nf01845  # noqa: E402

TASK_ID = _nf01436.TASK_ID
CLAIM_EPOCH = 3
DETERMINISTIC_FAILED = "deterministic_verification_failed"
EPOCH_MISMATCH = "deterministic_verification_claim_epoch_mismatch"


def _env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, observed_epoch: int = CLAIM_EPOCH
):
    """A validation_failed card sealed with the task_fsm deterministic verdict."""
    manager = _nf01845._validation_failed_env(tmp_path, monkeypatch)
    card = manager.cards[TASK_ID]
    card["claim_epoch"] = CLAIM_EPOCH
    card["deterministic_verification"] = {
        "applicable": True,
        "pass": False,
        "substatus": "validation_failed",
        "claim_epoch": observed_epoch,
    }
    _nf01845._persist_target_card(manager)
    return manager


def _refusal(result: dict[str, Any]) -> str:
    """The refusal code, without the card state the accept appends to it."""
    return str(result["error"]).split(":status=")[0]


def test_correction_is_not_refused_at_the_deterministic_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _env(tmp_path, monkeypatch)

    result = _nf01845._accept(manager, manager_correction=_nf01845._correction())

    assert result.get("error") != DETERMINISTIC_FAILED, result
    # The corrected bytes pass the re-run validation, so the accept lands.
    assert result["ok"] is True, result.get("error")


def test_without_a_correction_the_refusal_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _env(tmp_path, monkeypatch)

    result = _nf01845._accept(manager)

    assert result["ok"] is False
    assert _refusal(result) == "terminal_substatus_not_review_ready:validation_failed"
    _nf01845._assert_nothing_landed(manager)


def test_non_validation_failed_substatus_is_still_refused_with_a_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only validation_failed is exempt: a worker_failed card with a failed
    # deterministic verdict is refused by the substatus pre-check as before.
    manager = _env(tmp_path, monkeypatch)
    manager.cards[TASK_ID]["terminal_review"]["substatus"] = "worker_failed"
    _nf01845._persist_target_card(manager)

    result = _nf01845._accept(manager, manager_correction=_nf01845._correction())

    assert result["ok"] is False
    assert _refusal(result) == "terminal_substatus_not_review_ready:worker_failed"
    _nf01845._assert_nothing_landed(manager)


@pytest.mark.parametrize("with_correction", [True, False])
def test_claim_epoch_mismatch_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_correction: bool
) -> None:
    manager = _env(tmp_path, monkeypatch, observed_epoch=CLAIM_EPOCH + 1)
    kwargs = (
        {"manager_correction": _nf01845._correction()} if with_correction else {}
    )

    result = _nf01845._accept(manager, **kwargs)

    assert result["ok"] is False
    if with_correction:
        assert result["error"].startswith(EPOCH_MISMATCH), result["error"]
    else:
        # No correction: the substatus pre-check refuses first, as before.
        assert _refusal(result) == "terminal_substatus_not_review_ready:validation_failed"
    _nf01845._assert_nothing_landed(manager)
