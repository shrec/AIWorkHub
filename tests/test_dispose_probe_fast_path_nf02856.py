"""NF-2026-02856: a dismissal never waits out the probe deadline for nothing.

Two of two probe dismissals on one card ran the whole 120 s deadline in the
``probe`` phase and were stored UNRUNNABLE anyway. A LOW/MEDIUM dismissal whose
counter_evidence already cites the contract now skips the probe and records why
on the stored reproduction receipt; any other dismissal waits on a probe the
sandbox runner holds for ``DISPOSE_PROBE_LIMIT_SECONDS`` and is then refused as
pending, storing nothing until the probe finishes or is as old as the deadline.
The sandbox is the NF-2026-02095 fake that blocks behind ``release``, never a
real build.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import finding_reproduction as fr  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402,F401  (import order of the accept module)
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402


def _load_nf02095() -> Any:
    path = Path(__file__).resolve().with_name("test_dispose_reproduction_deadline_nf02095.py")
    spec = importlib.util.spec_from_file_location("_nf02095_fakes_nf02856", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FAKES = _load_nf02095()
KEY = _FAKES.KEY
DEADLINE = _FAKES.DEADLINE
CITED = "card:the contract requires subtraction here, see src/calc.py:12"
UNCITED = "the reviewer is wrong about this one"
FINDING = "finding-1"
FINDING_ID = f"reviewer:correctness:{FINDING}"


@pytest.fixture(autouse=True)
def _short_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr, "DISPOSE_REPRODUCTION_DEADLINE_SECONDS", DEADLINE)
    monkeypatch.setattr(fr, "DISPOSE_PROGRESS_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(fr, "_DISPOSE_RUNS", fr.DisposeRunRegistry())


def _receipt(severity: str) -> dict[str, Any]:
    receipt = _FAKES._receipt()
    for finding in receipt["report"]["findings"]:
        finding["severity"] = severity
    return receipt


def _reproducer(sandbox: Any, receipt: dict[str, Any], counter_evidence: str, **kwargs: Any):
    return fr.dispose_reproducer(
        coordinator_key=lambda: KEY,
        resolve_target=kwargs.pop("resolve_target", sandbox.target),
        skip_reason=lambda finding_id: accept_review.dismissal_probe_skip_reason(
            receipt, finding_id, counter_evidence
        ),
        **kwargs,
    )


def _dismiss(
    driver: Any,
    reproduce: Any,
    receipt: dict[str, Any],
    counter_evidence: str,
    **overrides: Any,
) -> dict[str, Any]:
    return _FAKES._dispose(
        driver,
        reproduce,
        FINDING,
        disposition="dismissed",
        counter_evidence=counter_evidence,
        reviewer_receipt=receipt,
        **overrides,
    )


# --------------------------------------------------------------------------
# a cited LOW/MEDIUM dismissal skips the probe and records why
# --------------------------------------------------------------------------
@pytest.mark.parametrize("severity", [qe.SEVERITY_LOW, qe.SEVERITY_MEDIUM])
def test_a_cited_low_or_medium_dismissal_skips_the_probe(tmp_path: Path, severity: str) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(severity)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, CITED)
    began = time.monotonic()
    try:
        result = _dismiss(driver, reproduce, receipt, CITED)
        elapsed = time.monotonic() - began
    finally:
        sandbox.drain()
    assert result["ok"] is True and result["idempotent"] is False, result
    # Far below the blocked sandbox's own 30 s, so a probe that ran cannot pass;
    # the first dispose in a process pays a cold sqlite setup, hence the slack.
    assert elapsed < _FAKES.BOUND, elapsed
    # Nothing was resolved, built or run for the skipped probe.
    assert sandbox.resolved == 0 and sandbox.created == []
    stored = _FAKES._stored(driver)[FINDING_ID]["reproduction_receipt"]
    assert stored == result["reproduction_receipt"]
    assert stored["skipped_reason"] == fr.SKIP_REASON_CONTRACT_CITATION
    assert stored["classification"] == fr.UNRUNNABLE
    assert stored["candidate"]["detail"] == fr.SKIPPED_DETAIL
    assert fr.is_skip_receipt(stored)
    assert not fr.is_deadline_receipt(stored) and not fr.is_counter_evidence(stored)
    assert fr.verify_receipt(stored, fr.receipt_key(KEY))
    assert _FAKES._stored(driver)[FINDING_ID]["disposition"] == "dismissed"


def test_a_replayed_skipped_dismissal_is_idempotent(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, CITED)
    try:
        first = _dismiss(driver, reproduce, receipt, CITED)
        replay = _dismiss(driver, reproduce, receipt, CITED)
    finally:
        sandbox.drain()
    assert replay["ok"] is True and replay["idempotent"] is True
    assert replay["reproduction_receipt"] == first["reproduction_receipt"]
    assert sandbox.resolved == 0


def test_a_skipped_dismissal_stands_even_when_the_probe_would_reproduce(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox(blocked=False)
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    reproduce = _reproducer(sandbox, receipt, CITED)
    result = _dismiss(_FAKES._driver(tmp_path), reproduce, receipt, CITED)
    assert result["ok"] is True
    assert fr.is_skip_receipt(result["reproduction_receipt"])
    assert sandbox.resolved == 0


# --------------------------------------------------------------------------
# everything else keeps its probe
# --------------------------------------------------------------------------
def test_a_high_dismissal_with_a_citation_keeps_its_probe(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_HIGH)
    reproduce = _reproducer(sandbox, receipt, CITED)
    try:
        result = _dismiss(_FAKES._driver(tmp_path), reproduce, receipt, CITED)
    finally:
        sandbox.drain()
    assert result["ok"] is True, result
    assert sandbox.resolved == 1
    assert not fr.is_skip_receipt(result["reproduction_receipt"])
    assert fr.is_deadline_receipt(result["reproduction_receipt"])


def test_an_uncited_medium_dismissal_keeps_its_probe(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    reproduce = _reproducer(sandbox, receipt, UNCITED)
    try:
        result = _dismiss(_FAKES._driver(tmp_path), reproduce, receipt, UNCITED)
    finally:
        sandbox.drain()
    assert result["ok"] is True, result
    assert sandbox.resolved == 1
    assert fr.is_deadline_receipt(result["reproduction_receipt"])


def test_a_reproduced_finding_is_still_refused_without_a_citation(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox(blocked=False)
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED)
    result = _dismiss(driver, reproduce, receipt, UNCITED)
    assert result["ok"] is False
    assert result["error"] == "review_finding_reproduced_not_dismissable"
    assert result["reproduction_receipt"]["classification"] == fr.REPRODUCED
    assert _FAKES._stored(driver) == {}


def test_a_removed_citation_reruns_the_probe_instead_of_replaying_the_skip(
    tmp_path: Path,
) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    try:
        first = _dismiss(driver, _reproducer(sandbox, receipt, CITED), receipt, CITED)
        assert fr.is_skip_receipt(first["reproduction_receipt"])
        second = _dismiss(
            driver,
            _reproducer(sandbox, receipt, UNCITED),
            receipt,
            UNCITED,
            reason="no contract citation after all",
        )
    finally:
        sandbox.drain()
    assert second["ok"] is True, second
    assert sandbox.resolved == 1
    assert fr.is_deadline_receipt(second["reproduction_receipt"])
    assert second["supersedes_receipt_sha256"] == first["receipt_sha256"]


def test_the_skip_decision_names_its_inputs() -> None:
    medium = _receipt(qe.SEVERITY_MEDIUM)
    reason = accept_review.dismissal_probe_skip_reason
    assert reason(medium, FINDING_ID, CITED) == fr.SKIP_REASON_CONTRACT_CITATION
    assert reason(medium, FINDING, "see src/calc.py:12-14") == fr.SKIP_REASON_CONTRACT_CITATION
    assert reason(medium, FINDING_ID, "kb: the quoted rule") == fr.SKIP_REASON_CONTRACT_CITATION
    assert reason(medium, FINDING_ID, UNCITED) is None
    assert reason(medium, FINDING_ID, "") is None
    assert reason(medium, "reviewer:correctness:nope", CITED) is None
    assert reason(_receipt(qe.SEVERITY_HIGH), FINDING_ID, CITED) is None
    assert reason(None, FINDING_ID, CITED) is None
    assert reason({"report": "not a report"}, FINDING_ID, CITED) is None


# --------------------------------------------------------------------------
# a probe still running returns in seconds and decides nothing
# --------------------------------------------------------------------------
PROBE_LIMIT = 0.3
# Far past the fake probe's own 30 s hold: a call that ignored the probe limit
# would see that hold expire and get a finished run, not a pending refusal.
LONG_DEADLINE = 3600.0
PENDING = (
    "review_finding_reproduction_failed:"
    "finding_reproduction_pending:probe_running:retry_returns_receipt"
)


@pytest.fixture
def probe_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr, "DISPOSE_REPRODUCTION_DEADLINE_SECONDS", LONG_DEADLINE)
    monkeypatch.setattr(fr, "DISPOSE_PROBE_LIMIT_SECONDS", PROBE_LIMIT)


def _finish_held_run(sandbox: Any) -> None:
    """Release the one held run and wait until the registry has settled it."""
    (run,) = fr._DISPOSE_RUNS._running.values()
    sandbox.release.set()
    assert run.finished.wait(10.0)


@pytest.mark.usefixtures("probe_limit")
def test_an_uncited_dismissal_is_pending_while_its_probe_runs(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED)
    try:
        first = _dismiss(driver, reproduce, receipt, UNCITED)
        again = _dismiss(driver, reproduce, receipt, UNCITED)
        cleaned_at_return = list(sandbox.cleaned)
    finally:
        sandbox.drain()
    # Both calls came back while the probe was still held, and joined one run.
    assert cleaned_at_return == [], cleaned_at_return
    assert first == again == {"ok": False, "error": PENDING}
    assert fr._DISPOSE_RUNS.started == 1
    assert _FAKES._stored(driver) == {}


@pytest.mark.usefixtures("probe_limit")
def test_a_late_reproduced_probe_refuses_the_retried_dismissal(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED)
    try:
        assert _dismiss(driver, reproduce, receipt, UNCITED)["error"] == PENDING
        _finish_held_run(sandbox)
        retried = _dismiss(driver, reproduce, receipt, UNCITED)
    finally:
        sandbox.drain()
    assert retried["ok"] is False, retried
    assert retried["error"] == "review_finding_reproduced_not_dismissable"
    assert retried["reproduction_receipt"]["classification"] == fr.REPRODUCED
    assert fr._DISPOSE_RUNS.started == 1
    assert _FAKES._stored(driver) == {}


@pytest.mark.usefixtures("probe_limit")
def test_a_late_not_reproduced_probe_lets_the_retried_dismissal_store(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox()

    def resolve(spec: fr.ReproductionSpec) -> fr.ReproductionTarget:
        def run(_workspace: str, commands: list[str]) -> list[dict[str, Any]]:
            sandbox.release.wait(30.0)
            return [{"command": commands[0], "returncode": 0, "timed_out": False}]

        return dataclasses.replace(sandbox.target(spec), run=run)

    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED, resolve_target=resolve)
    try:
        assert _dismiss(driver, reproduce, receipt, UNCITED)["error"] == PENDING
        _finish_held_run(sandbox)
        retried = _dismiss(driver, reproduce, receipt, UNCITED)
    finally:
        sandbox.drain()
    assert retried["ok"] is True, retried
    stored = _FAKES._stored(driver)[FINDING_ID]
    assert stored["disposition"] == "dismissed"
    assert stored["reproduction_receipt"] == retried["reproduction_receipt"]
    assert stored["reproduction_receipt"]["classification"] == fr.NOT_REPRODUCED
    assert fr.verify_receipt(stored["reproduction_receipt"], fr.receipt_key(KEY))
    assert fr._DISPOSE_RUNS.started == 1


@pytest.mark.usefixtures("probe_limit")
def test_a_probe_older_than_the_deadline_is_stored_unrunnable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _FAKES._SlowSandbox()
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED)
    try:
        assert _dismiss(driver, reproduce, receipt, UNCITED)["error"] == PENDING
        # The held probe is already PROBE_LIMIT old, so this deadline is behind it.
        monkeypatch.setattr(fr, "DISPOSE_REPRODUCTION_DEADLINE_SECONDS", PROBE_LIMIT / 2)
        result = _dismiss(driver, reproduce, receipt, UNCITED)
        cleaned_at_return = list(sandbox.cleaned)
    finally:
        sandbox.drain()
    assert cleaned_at_return == [], cleaned_at_return
    assert result["ok"] is True and result["idempotent"] is False, result
    stored = _FAKES._stored(driver)[FINDING_ID]["reproduction_receipt"]
    assert stored == result["reproduction_receipt"]
    assert stored["classification"] == fr.UNRUNNABLE
    assert stored["candidate"]["detail"] == fr.TIMEOUT_DETAIL
    assert stored["candidate"]["timeout_phase"] == fr.TIMEOUT_PHASE_PROBE
    assert stored["deadline_seconds"] == PROBE_LIMIT / 2
    assert fr.is_deadline_receipt(stored)
    assert fr.verify_receipt(stored, fr.receipt_key(KEY))
    assert _FAKES._stored(driver)[FINDING_ID]["disposition"] == "dismissed"


@pytest.mark.usefixtures("probe_limit")
def test_a_probe_that_finishes_still_stores_the_signed_receipt(tmp_path: Path) -> None:
    sandbox = _FAKES._SlowSandbox(blocked=False)
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED)
    result = _FAKES._dispose(driver, reproduce, FINDING)
    stored = _FAKES._stored(driver)[FINDING_ID]["reproduction_receipt"]
    assert result["ok"] is True and result["evidence_level"] == "reproduced"
    assert stored["classification"] == fr.REPRODUCED
    assert "deadline_seconds" not in stored and "skipped_reason" not in stored
    assert fr.verify_receipt(stored, fr.receipt_key(KEY))
    assert sandbox.cleaned == sandbox.created == ["candidate", "base"]


@pytest.mark.usefixtures("probe_limit")
def test_the_probe_limit_does_not_cut_a_run_still_starting_its_sandbox(
    tmp_path: Path,
) -> None:
    sandbox = _FAKES._SlowSandbox()

    def resolve(spec: fr.ReproductionSpec) -> fr.ReproductionTarget:
        target = sandbox.target(spec)

        def create() -> str:
            sandbox.release.wait(30.0)
            return "candidate"

        return dataclasses.replace(target, create_candidate=create)

    receipt = _receipt(qe.SEVERITY_MEDIUM)
    reproduce = _reproducer(
        sandbox, receipt, UNCITED, resolve_target=resolve, deadline_seconds=1.0
    )
    try:
        result = _dismiss(_FAKES._driver(tmp_path), reproduce, receipt, UNCITED)
    finally:
        sandbox.drain()
    stored = result["reproduction_receipt"]
    # Startup is bounded by the deadline alone: the probe never started.
    assert stored["deadline_seconds"] != PROBE_LIMIT
    assert stored["candidate"]["timeout_phase"] == fr.TIMEOUT_PHASE_SANDBOX_STARTUP
    assert stored["deadline_seconds"] == 1.0


@pytest.mark.parametrize("limit", [0, -1.0, float("nan"), float("inf"), True, "30"])
def test_an_invalid_probe_limit_is_refused_by_name_and_stores_nothing(
    tmp_path: Path, limit: Any
) -> None:
    sandbox = _FAKES._SlowSandbox(blocked=False)
    receipt = _receipt(qe.SEVERITY_MEDIUM)
    driver = _FAKES._driver(tmp_path)
    reproduce = _reproducer(sandbox, receipt, UNCITED, probe_limit_seconds=limit)
    result = _dismiss(driver, reproduce, receipt, UNCITED)
    assert result["ok"] is False
    assert "finding_reproduction_probe_limit_invalid" in result["error"]
    assert _FAKES._stored(driver) == {}
    assert sandbox.resolved == 0
