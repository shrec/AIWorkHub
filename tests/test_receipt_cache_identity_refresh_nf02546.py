"""NF-2026-02546: the first finalization re-mints a cache_identity-only drift.

``cache_identity`` folds in the canonical ``.git/index`` mtime/size, which any
parallel accept moves between launch preflight and finalization. A receipt
that fails ONLY there is re-minted after full verification; every other drift,
tamper and executable change still refuses (fail closed).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from aiworkhub import terminal_failure_classification, toolchain_authority, worker_workspace

_CACHE = "validation_toolchain_authority_receipt_cache_identity_mismatch"
_PATH = "validation_toolchain_authority_receipt_path_mismatch"
_EXEC = "validation_toolchain_authority_executable_identity_drift"


def _card() -> dict[str, object]:
    return {
        "task_id": "TASK_NF02546",
        "request_id": "nf02546-request-1",
        "validation": [f"{sys.executable} -m compileall -q src"],
    }


def _minted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], dict[str, object]]:
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("4e" * 32))
    index = tmp_path / ".git" / "index"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(b"DIRC-before")
    card = _card()
    authority = toolchain_authority.ToolchainAuthority(
        tmp_path, capability_probe=lambda _repo, _card: ()
    )
    receipt = toolchain_authority.authority_receipt(authority.evaluate(card), card)
    return receipt, card


def _touch_canonical_index(repo: Path) -> None:
    """A parallel accept rewrote the canonical index (size change, no utime)."""
    with (repo / ".git" / "index").open("ab") as handle:
        handle.write(b"-accepted-elsewhere")


def test_cache_identity_only_drift_is_reminted_with_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, card = _minted(tmp_path, monkeypatch)
    _touch_canonical_index(tmp_path)
    with pytest.raises(ValueError, match=_CACHE):
        toolchain_authority.verify_authority_receipt(receipt, tmp_path, card)

    fresh, evidence = worker_workspace._verify_authority_receipt(receipt, tmp_path, card)
    fact = evidence["toolchain_authority_receipt_refresh"]

    assert fresh is not None
    assert toolchain_authority.verify_authority_receipt(fresh, tmp_path, card)
    assert fresh["executables"] == receipt["executables"]
    assert isinstance(fact, dict)
    assert fact["refreshed_code"] == _CACHE
    assert fact["previous_cache_identity"] == receipt["cache_identity"]
    assert fact["cache_identity"] == fresh["cache_identity"]
    assert fact["cache_identity"] != fact["previous_cache_identity"]


def test_clean_receipt_is_returned_without_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, card = _minted(tmp_path, monkeypatch)

    verified, fact = toolchain_authority.reverify_cache_identity_drift(receipt, tmp_path, card)

    assert verified == receipt
    assert fact == {}
    assert worker_workspace._verify_authority_receipt(receipt, tmp_path, card) == (receipt, {})
    assert worker_workspace._verify_authority_receipt(None, tmp_path, card) == (None, {})


def test_executable_drift_still_refuses_after_index_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, card = _minted(tmp_path, monkeypatch)
    _touch_canonical_index(tmp_path)
    monkeypatch.setattr(
        toolchain_authority.ToolchainAuthority,
        "_executable_identities_match",
        staticmethod(lambda _snapshot: False),
    )

    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)

    assert str(caught.value) == _EXEC


@pytest.mark.parametrize(
    ("tamper", "code"),
    [
        ("mac", "validation_toolchain_authority_receipt_mac_mismatch"),
        ("stored_cache_identity", "validation_toolchain_authority_receipt_mac_mismatch"),
        ("request_id", "validation_toolchain_authority_receipt_request_id_mismatch"),
        ("schema", "validation_toolchain_authority_receipt_schema"),
    ],
)
def test_tampered_receipt_keeps_its_code_and_is_not_reminted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str, code: str
) -> None:
    receipt, card = _minted(tmp_path, monkeypatch)
    _touch_canonical_index(tmp_path)
    if tamper == "mac":
        receipt = {**receipt, "receipt_mac": "0" * 64}
    elif tamper == "stored_cache_identity":
        receipt = {**receipt, "cache_identity": "f" * 64}
    elif tamper == "request_id":
        card = {**card, "request_id": "nf02546-request-other"}
    else:
        receipt = {**receipt, "schema_id": "forged.schema"}

    with pytest.raises(ValueError) as caught:
        toolchain_authority.reverify_cache_identity_drift(receipt, tmp_path, card)

    assert str(caught.value) == code


def test_path_drift_refuses_as_receipt_refresh_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, card = _minted(tmp_path, monkeypatch)
    _touch_canonical_index(tmp_path)
    monkeypatch.setenv("PATH", os.environ.get("PATH", "") + os.pathsep + str(tmp_path / "moved"))

    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)

    assert str(caught.value) == f"receipt_refresh_required:{_PATH}"
    # A forged receipt that also drifted is never wrapped as refreshable.
    forged = {**receipt, "receipt_mac": "0" * 64}
    with pytest.raises(ValueError) as forged_caught:
        toolchain_authority.reverify_cache_identity_drift(forged, tmp_path, card)
    assert str(forged_caught.value) == _PATH


def test_refresh_codes_are_derived_from_the_drift_vocabulary() -> None:
    codes = toolchain_authority.RECEIPT_REFRESH_REQUIRED_CODES
    assert codes < toolchain_authority.RECEIPT_DRIFT_CODES
    assert _CACHE not in codes and _EXEC not in codes
    assert {
        _PATH,
        "validation_toolchain_authority_receipt_registry_fingerprint_mismatch",
        "validation_toolchain_authority_receipt_repository_fingerprint_mismatch",
    } <= codes


@pytest.mark.parametrize("state", ["validation_failed", "finalize_failed"])
def test_receipt_refresh_required_is_classified_before_the_wrapped_code(state: str) -> None:
    prefix = toolchain_authority.RECEIPT_REFRESH_REQUIRED_PREFIX
    error = f"validation_failed:{prefix}:{_PATH}:exit_code=0"

    assert terminal_failure_classification._control_plane_code(error) == prefix
    result = terminal_failure_classification.classify_terminal_failure(
        state=state, exit_code=0, error=error
    )
    assert "receipt_refresh_required" in str(result["diagnostic"])
    assert "unclassified" not in str(result["diagnostic"])
