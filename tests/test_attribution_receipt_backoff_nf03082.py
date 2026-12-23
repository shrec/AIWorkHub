"""NF-2026-03082: optional receipt fields are admitted; failed attribution backs off.

(1) A receipt carrying ``manager_correction`` / ``promotion_merge`` /
``hand_promotion`` is well formed for needfix_store and external_qualification
alike, from ONE definition shared with task_engine; unknown, missing,
non-mapping or resigned-without-rehash receipts are still refused.

(2) ``sdlc_sync`` persists a failed attribution's attempt count, bounded reason
and next attempt time, skips it -- without loading the accepted catalog --
until due, retries it after the window and clears the record on success.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    external_qualification as eq,
    needfix_store,
    sdlc_sync,
    task_engine,
    task_store,
)
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402

TASK_ID = "needfix-NF-2026-09999-r1"
REQUEST_ID = "req-nf03082"
REPOSITORY_ID = "repo-nf03082"
OPTIONAL = {
    "manager_correction": {"origin": "validation_failed", "finding_ids": ["F-1"]},
    "promotion_merge": {"merged_paths": ["src/a.py"]},
    "hand_promotion": {"reason": "manager hand promotion"},
}


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


def _seal(receipt: dict) -> dict:
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_id"}
    return {**unsigned, "receipt_id": "sha256:" + _digest(unsigned)}


def _receipt(**optional: object) -> dict:
    hashes = {"src/a.py": "a" * 64}
    base_oid = "b" * 40
    return _seal({
        "schema_id": needfix_store.ACCEPTED_OUTCOME_RECEIPT_SCHEMA_ID,
        "task_id": TASK_ID,
        "request_id": REQUEST_ID,
        "claim_epoch": 1,
        "base_oid": base_oid,
        "promoted_paths": ["src/a.py"],
        "changed_path_hashes": hashes,
        "attempt_artifact_manifest_id": "c" * 64,
        "repository_revision": "sha256:" + _digest(
            {"base_oid": base_oid, "changed_path_hashes": hashes}
        ),
        **optional,
    })


def _well_formed(receipt: object) -> bool:
    return needfix_store.accepted_outcome_receipt_is_well_formed(
        receipt, task_id=TASK_ID, request_id=REQUEST_ID
    )


def _eq_admit(receipt: dict) -> dict:
    return eq._validate_accepted_outcome_receipt(
        receipt, task_id=TASK_ID, request_id=REQUEST_ID,
        field="accepted_outcome_receipt", error=eq.InvalidRunArtifactError,
    )


def _identity(receipt: dict) -> dict:
    return {
        "schema_id": needfix_store.CAUSED_BY_SCHEMA_ID,
        "repository_id": REPOSITORY_ID,
        "task_id": TASK_ID,
        "request_id": REQUEST_ID,
        "accepted_outcome_receipt": receipt,
    }


def _accepted(identity):
    return {**identity, "outcome": "accepted"}


OPTIONAL_CASES = [
    pytest.param({name: OPTIONAL[name]}, id=name) for name in sorted(OPTIONAL)
] + [pytest.param(dict(OPTIONAL), id="all_optional")]


# --- (1) one definition of the receipt field set -------------------------


def test_optional_fields_have_one_definition_shared_by_all_three_readers():
    optional = needfix_store.ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS
    assert optional == frozenset({"manager_correction", "promotion_merge", "hand_promotion"})
    assert eq.ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS is optional
    assert task_engine.ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS is optional
    required = needfix_store.ACCEPTED_OUTCOME_RECEIPT_FIELDS
    assert eq.ACCEPTED_OUTCOME_RECEIPT_FIELDS is required
    assert task_engine.ACCEPTED_OUTCOME_RECEIPT_FIELDS is required
    assert not optional & required


def test_receipt_without_optional_fields_is_still_well_formed():
    receipt = _receipt()
    assert _well_formed(receipt)
    assert _eq_admit(receipt) == dict(sorted(receipt.items()))


@pytest.mark.parametrize("optional", OPTIONAL_CASES)
def test_receipt_with_optional_fields_is_admitted_everywhere(optional):
    receipt = _receipt(**optional)
    assert _well_formed(receipt)
    identity = needfix_store.validate_caused_by(
        _identity(receipt), repository_id=REPOSITORY_ID, verify_accepted_outcome=_accepted,
    )
    assert identity["accepted_outcome_receipt"] == receipt
    assert _eq_admit(receipt) == dict(sorted(receipt.items()))


@pytest.mark.parametrize("optional", OPTIONAL_CASES)
def test_receipt_id_covers_the_optional_fields(optional):
    receipt = _receipt(**optional)
    name = sorted(optional)[0]
    # A changed optional value under the old receipt_id no longer hashes to it.
    tampered = {**receipt, name: {**receipt[name], "tampered": True}}
    assert not _well_formed(tampered)
    with pytest.raises(eq.InvalidRunArtifactError, match="receipt_id"):
        _eq_admit(tampered)
    # Dropping an optional field without resealing is refused too.
    dropped = {key: value for key, value in receipt.items() if key != name}
    assert not _well_formed(dropped)
    with pytest.raises(eq.InvalidRunArtifactError, match="receipt_id"):
        _eq_admit(dropped)


def test_unknown_extra_key_is_refused_even_when_resealed():
    receipt = _seal({**_receipt(**OPTIONAL), "manager_decision": {"outcome": "accepted"}})
    assert not _well_formed(receipt)
    with pytest.raises(needfix_store.NeedFixValidationError, match="malformed"):
        needfix_store.validate_caused_by(
            _identity(receipt), repository_id=REPOSITORY_ID, verify_accepted_outcome=_accepted,
        )
    with pytest.raises(eq.InvalidRunArtifactError, match=r"unexpected=\['manager_decision'\]"):
        _eq_admit(receipt)


@pytest.mark.parametrize(
    "missing", sorted(needfix_store.ACCEPTED_OUTCOME_RECEIPT_FIELDS - {"receipt_id"})
)
def test_missing_required_key_is_refused_with_optional_fields_present(missing):
    full = _receipt(**OPTIONAL)
    receipt = _seal({key: value for key, value in full.items() if key != missing})
    assert not _well_formed(receipt)
    with pytest.raises(eq.InvalidRunArtifactError, match="field set required"):
        _eq_admit(receipt)


@pytest.mark.parametrize("name", sorted(OPTIONAL))
@pytest.mark.parametrize("value", [None, "text", ["list"], 7])
def test_non_mapping_optional_value_is_refused(name, value):
    receipt = _receipt(**{name: value})
    assert not _well_formed(receipt)
    with pytest.raises(needfix_store.NeedFixValidationError, match="malformed"):
        needfix_store.validate_caused_by(
            _identity(receipt), repository_id=REPOSITORY_ID, verify_accepted_outcome=_accepted,
        )
    with pytest.raises(eq.InvalidRunArtifactError, match="optional_not_mapping"):
        _eq_admit(receipt)


# --- (2) attribution backoff ---------------------------------------------


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    bootstrap_repository(root, repo_name="nf03082")
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        task_store.initialize_repository(root)
        readiness = task_store.storage_readiness(root)
    assert readiness.ready
    return SimpleNamespace(
        root=root, repo_id=readiness.repo_id, state=root.joinpath(*sdlc_sync.STATE_DB_REL)
    )


@pytest.fixture
def harness(repo, monkeypatch):
    calls = SimpleNamespace(catalog=0, attributed=[], failing=set(), clock=[1_000_000.0])

    def load_accepted_catalog(root, repository_id, *, deadline=None):
        calls.catalog += 1
        return object()

    def attribute_needfix(root, repository_id, needfix_id, *, catalog, deadline=None):
        calls.attributed.append(needfix_id)
        if needfix_id in calls.failing:
            raise RuntimeError("attribution exploded " + "x" * 500)
        return SimpleNamespace(attributed=True, reason="")

    monkeypatch.setattr(sdlc_sync.sdlc_attribution, "load_accepted_catalog", load_accepted_catalog)
    monkeypatch.setattr(sdlc_sync.sdlc_attribution, "attribute_needfix", attribute_needfix)
    monkeypatch.setattr(sdlc_sync.sdlc_control_bands, "evaluate", lambda root, rid: {})
    monkeypatch.setattr(sdlc_sync.sdlc_control_bands, "file_breaches", lambda root, rid, r: [])
    monkeypatch.setattr(sdlc_sync, "_now", lambda: calls.clock[0])
    return calls


def _attribution(repo) -> dict:
    return sdlc_sync.sync_once(repo.root, repo.repo_id)["parts"]["attribution"]


def test_failed_id_backs_off_without_loading_the_catalog_then_clears(repo, harness):
    interval = sdlc_sync._attribution_base_interval()
    assert interval > 0
    sdlc_sync._write_state(repo.state, pending_add={"NF-2026-09999"})
    harness.failing.add("NF-2026-09999")

    first = _attribution(repo)
    assert first["state"] == "partial"
    reason = first["failed"]["NF-2026-09999"]
    assert reason.startswith("RuntimeError: attribution exploded")
    assert len(reason) == sdlc_sync.ATTRIBUTION_REASON_MAX_CHARS
    record = sdlc_sync._read_attribution_backoff(repo.state)["NF-2026-09999"]
    assert record == (1, reason, harness.clock[0] + interval)
    assert harness.catalog == 1 and harness.attributed == ["NF-2026-09999"]

    # Inside the window: neither attribute_needfix nor load_accepted_catalog runs.
    harness.clock[0] += interval - 1
    waiting = _attribution(repo)
    assert waiting["state"] == "backoff" and waiting["waiting"] == 1
    assert harness.catalog == 1 and harness.attributed == ["NF-2026-09999"]
    assert sdlc_sync._read_pending(repo.state) == {"NF-2026-09999"}

    # After the window it is retried; a second failure doubles the delay.
    harness.clock[0] += 1
    _attribution(repo)
    assert harness.catalog == 2 and harness.attributed == ["NF-2026-09999"] * 2
    attempts, _, next_at = sdlc_sync._read_attribution_backoff(repo.state)["NF-2026-09999"]
    assert attempts == 2 and next_at == harness.clock[0] + 2 * interval

    harness.clock[0] += 2 * interval - 1
    assert _attribution(repo)["state"] == "backoff"
    assert harness.catalog == 2

    # A fixed cause succeeds: record and pending id are both gone.
    harness.failing.clear()
    harness.clock[0] += 1
    done = _attribution(repo)
    assert done == {"state": "ok", "attributed": {"NF-2026-09999": "attributed"}}
    assert sdlc_sync._read_pending(repo.state) == set()
    assert sdlc_sync._read_attribution_backoff(repo.state) == {}
    assert _attribution(repo) == {"state": "idle"}
    assert harness.catalog == 3


def test_backoff_grows_and_is_capped_at_six_hours():
    cap = sdlc_sync.ATTRIBUTION_BACKOFF_MAX_SECONDS
    assert cap == 6 * 60 * 60
    delays = [sdlc_sync._attribution_retry_delay(attempts, 30.0) for attempts in range(1, 200)]
    assert delays[0] == 30.0 and delays[1] == 60.0 and delays[2] == 120.0
    assert all(later >= earlier for earlier, later in zip(delays, delays[1:]))
    assert max(delays) == cap and delays[-1] == cap


def test_capped_retry_still_happens_and_due_ids_run_in_the_same_pass(repo, harness):
    now = harness.clock[0]
    sdlc_sync._write_state(
        repo.state,
        pending_add={"NF-2026-00001", "NF-2026-00002", "NF-2026-00003"},
        pending_failed={
            # Waiting at the cap after many failures.
            "NF-2026-00001": (40, "RuntimeError: old", now + 100.0),
            # Failed before and due now.
            "NF-2026-00002": (3, "RuntimeError: old", now),
        },
    )
    summary = _attribution(repo)
    assert summary["state"] == "ok" and summary["waiting"] == 1
    assert sorted(harness.attributed) == ["NF-2026-00002", "NF-2026-00003"]
    assert sdlc_sync._read_pending(repo.state) == {"NF-2026-00001"}

    # Never dropped: once its capped retry time passes it is attempted again.
    harness.clock[0] += 100.0
    harness.failing.add("NF-2026-00001")
    _attribution(repo)
    attempts, _, next_at = sdlc_sync._read_attribution_backoff(repo.state)["NF-2026-00001"]
    assert attempts == 41
    assert next_at == harness.clock[0] + sdlc_sync.ATTRIBUTION_BACKOFF_MAX_SECONDS


def test_retry_time_beyond_the_cap_is_due_after_a_clock_jump(repo, harness):
    far = harness.clock[0] + 10 * sdlc_sync.ATTRIBUTION_BACKOFF_MAX_SECONDS
    sdlc_sync._write_state(
        repo.state, pending_add={"NF-2026-00004"},
        pending_failed={"NF-2026-00004": (2, "RuntimeError: old", far)},
    )
    assert _attribution(repo)["state"] == "ok"
    assert harness.attributed == ["NF-2026-00004"]


def test_state_db_of_the_previous_schema_keeps_pending_ids_and_gains_fields(repo, harness):
    repo.state.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(repo.state))
    try:
        conn.execute("CREATE TABLE pending_attribution (needfix_id TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO pending_attribution(needfix_id) VALUES (?)",
            [("NF-2026-00005",), ("NF-2026-00006",)],
        )
        conn.commit()
    finally:
        conn.close()
    assert sdlc_sync._read_pending(repo.state) == {"NF-2026-00005", "NF-2026-00006"}
    assert sdlc_sync._read_attribution_backoff(repo.state) == {}

    harness.failing.add("NF-2026-00005")
    summary = _attribution(repo)
    assert summary["state"] == "partial"
    assert sorted(harness.attributed) == ["NF-2026-00005", "NF-2026-00006"]
    assert sdlc_sync._read_pending(repo.state) == {"NF-2026-00005"}
    conn = sqlite3.connect(str(repo.state))
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(pending_attribution)")}
    finally:
        conn.close()
    assert {"needfix_id", "attempts", "last_reason", "next_attempt_at"} <= columns
    assert sdlc_sync._read_attribution_backoff(repo.state)["NF-2026-00005"][0] == 1


def test_previous_schema_migrates_on_any_write_without_losing_ids(tmp_path):
    state = tmp_path / "sdlc_sync.sqlite"
    conn = sqlite3.connect(str(state))
    try:
        conn.execute("CREATE TABLE pending_attribution (needfix_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO pending_attribution(needfix_id) VALUES ('NF-2026-00007')")
        conn.commit()
    finally:
        conn.close()
    sdlc_sync._write_state(state, cursors={"probe": 1})
    assert sdlc_sync._read_pending(state) == {"NF-2026-00007"}
    assert sdlc_sync._read_attribution_backoff(state) == {}
