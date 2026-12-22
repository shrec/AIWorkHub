"""Accept slot priority, reuse reasons and whole-accept time accounting (NF-2026-03014)."""

from __future__ import annotations

import inspect
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import host_heavy_slots as hs
from aiworkhub import process_launcher_accept_review as review
from aiworkhub import process_launcher_validation as pv

_SLEEP = 0.2


# -- (1) both declared-validation call sites acquire host slots in the accept class ----


def test_both_declared_validation_sites_go_through_one_accept_class_helper() -> None:
    source = inspect.getsource(review)
    decorated = (
        "@host_heavy_slots.slot_priority(host_heavy_slots.ACCEPT)\n"
        "            def _declared_validation_at_accept(validation_reuse):"
    )
    assert source.count(decorated) == 1
    # The two call sites (unlocked first run, re-validation under the promotion lock).
    assert source.count("= _declared_validation_at_accept(") == 2
    # The helper is the only place that starts the declared run and times it.
    assert source.count("_run_full_snapshot_validations(\n") == 1
    marker = "def _declared_validation_at_accept(validation_reuse):"
    helper = source.split(marker, 1)[1].split("\n\n", 1)[0]
    assert 'accept_phase("declared_validation")' in helper
    assert "_run_full_snapshot_validations(" in helper


def test_the_accept_class_is_what_the_helper_decorator_sets() -> None:
    seen: list[str] = []

    @hs.slot_priority(hs.ACCEPT)
    def helper() -> None:
        seen.append(hs.current_priority())

    helper()
    assert seen == [hs.ACCEPT]
    assert hs.current_priority() == hs.FINALIZATION


# -- (2) every declared run at accept is reused or says why it was not -----------------

_WORKSPACE = SimpleNamespace(request_id="r1", base_oid="b" * 40)


def _snapshot(**overrides: Any) -> dict[str, Any]:
    return {
        "request_id": "r1", "source_base_oid": "b" * 40, "validations_all_passed": True,
        "tree_identity_sha256": "ident", **overrides,
    }


def _reuse(snapshot: dict[str, Any] | None, rows: Any) -> dict[str, Any]:
    return {"full_validation_snapshot": snapshot, "validations": rows}


_PASSING = [{"command": "c", "returncode": 0, "timed_out": False}]


@pytest.mark.parametrize(
    ("reuse", "identity", "reason"),
    [
        (None, "ident", "no_reuse_candidate"),
        ({}, None, "tree_identity_unavailable"),
        ({}, "ident", "no_finalizer_receipt"),
        (_reuse(_snapshot(request_id="other"), _PASSING), "ident", "finalizer_receipt_other_request"),
        (_reuse(_snapshot(source_base_oid="c" * 40), _PASSING), "ident", "finalizer_receipt_other_base"),
        (
            _reuse(_snapshot(validations_all_passed=False), _PASSING),
            "ident", "finalizer_validations_not_all_passed",
        ),
        (_reuse(_snapshot(), []), "ident", "finalizer_row_count_mismatch:0!=1"),
        (
            _reuse(_snapshot(), [{"command": "c", "returncode": 1, "timed_out": False}]),
            "ident", "finalizer_row_not_passing",
        ),
    ],
)
def test_a_refused_reuse_names_its_cause(reuse: Any, identity: Any, reason: str) -> None:
    refusal: list[str] = []
    assert pv._reusable_finalizer_rows(
        reuse, identity=identity, workspace=_WORKSPACE, command_count=1, refusal=refusal
    ) is None
    assert refusal == [reason]
    # The signature without the out-parameter is unchanged.
    assert pv._reusable_finalizer_rows(
        reuse, identity=identity, workspace=_WORKSPACE, command_count=1
    ) is None


def test_a_reused_run_records_reused_and_no_refusal() -> None:
    refusal: list[str] = []
    rows, record = pv._reusable_finalizer_rows(
        _reuse(_snapshot(), _PASSING), identity="ident", workspace=_WORKSPACE,
        command_count=1, refusal=refusal,
    )
    assert record["reused"] is True and refusal == []
    assert len(rows) == 1


def test_an_executed_snapshot_run_carries_a_non_empty_refusal_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pv, "declared_validation_commands", lambda authority: ["c"])
    monkeypatch.setattr(pv, "combined_tree_identity", lambda *a, **k: None)
    monkeypatch.setattr(
        pv, "_run_declared_incrementally", lambda *a, **k: [dict(_PASSING[0])]
    )
    monkeypatch.setattr(neighbours, "prior_neighbour_reuse", lambda reuse: None)
    monkeypatch.setattr(neighbours, "run_finalization_neighbours", lambda *a, **k: None)
    workspace = SimpleNamespace(
        request_id="r1", base_oid="b" * 40, repo="repo", path="p", home="h"
    )
    snapshot = SimpleNamespace(base_oid="b" * 40, repo="repo", path="p", home="h")

    def run(reuse: Any) -> dict[str, Any]:
        _rows, record = pv.run_full_snapshot_validations(
            workspace, {}, {}, ["src/a.py"],
            create_snapshot=lambda *a: (snapshot, {"tree": "t"}),
            cleanup_workspace=lambda *a: None,
            run_validations=lambda *a, **k: [],
            route_resolver=lambda *a, **k: {},
            baseline_comparer=lambda *a, **k: [],
            reuse=reuse,
        )
        return record

    assert run(None)[pv.REUSE_REFUSAL_KEY] == "no_reuse_candidate"
    assert run({})[pv.REUSE_REFUSAL_KEY] == "tree_identity_unavailable"


# -- (3) the accept phases cover the whole accept ---------------------------------------


def test_neighbour_selection_is_timed_at_both_call_sites() -> None:
    source = inspect.getsource(review)
    assert source.count("neighbour_selection = _select_neighbour_tests()") == 2
    body = source.split("def _select_neighbour_tests():", 1)[1].split("\n\n", 1)[0]
    assert 'accept_phase("neighbour_selection")' in body


def test_declared_slot_wait_is_the_longest_batch_wait_and_never_a_guess() -> None:
    assert review.declared_slot_wait_seconds(None) == 0.0
    assert review.declared_slot_wait_seconds([{"command": "c"}]) == 0.0
    rows = [
        {"host_slot_wait_seconds": 1.5}, {"host_slot_wait_seconds": 4.0},
        {"host_slot_wait_seconds": True}, {"host_slot_wait_seconds": "9"},
    ]
    assert review.declared_slot_wait_seconds(rows) == 4.0


def test_a_credit_is_clamped_and_counts_each_moment_once() -> None:
    with review.accept_phases_recorded() as phases:
        started = review.accept_total_started()
        with review.accept_phase("declared_validation"):
            time.sleep(_SLEEP)
            credited = review.accept_phase_credit("declared_slot_wait", 3600.0)
        report = review.phases_with_unattributed(phases, started)
    assert 0.0 < credited <= phases["declared_validation"] + 1e-6
    assert report["declared_slot_wait"] == pytest.approx(credited)
    # Nothing is double counted: the credit came out of the phase's own seconds.
    assert report[review.ACCEPT_UNATTRIBUTED_KEY] < _SLEEP / 2
    assert review.accept_phase_credit("declared_slot_wait", 1.0) == 0.0  # no open phase


@pytest.mark.parametrize("seconds", [-1.0, 0.0])
def test_a_non_positive_credit_records_nothing(seconds: float) -> None:
    with review.accept_phases_recorded() as phases:
        with review.accept_phase("declared_validation"):
            assert review.accept_phase_credit("declared_slot_wait", seconds) == 0.0
    assert "declared_slot_wait" not in phases


class _SlowRunner:
    def __call__(self, workspace: Any, authority: Any, route_metadata: Any) -> Any:
        time.sleep(_SLEEP)
        return [{"command": "c", "returncode": 0, "timed_out": False, "stdout_tail": ""}]


def test_neighbour_slot_wait_and_run_are_separate_phases_that_cover_the_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def slow_hold(max_wait: float, **_kwargs: Any) -> Iterator[dict[str, Any]]:
        time.sleep(_SLEEP)
        yield {"waited_seconds": _SLEEP}

    monkeypatch.setattr(hs, "hold", slow_hold)
    selection = neighbours.NeighbourSelection(
        tests=("tests/test_a.py",), reason="", limit=12,
        production_paths=("src/aiworkhub/engine.py",), related_count=1,
    )
    card = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": ["x"]}
    with review.accept_phases_recorded() as phases:
        started = review.accept_total_started()
        with review.accept_phase(review.ACCEPT_CONTAINER_PHASE):
            with review.accept_phase("neighbour_tests"):
                neighbours.run_neighbour_tests(
                    selection, card, run=_SlowRunner(), workspace="union", route_metadata={},
                )
        report = review.phases_with_unattributed(phases, started)
    floor = _SLEEP * 0.9
    assert report["neighbour_slot_wait"] >= floor
    assert report["neighbour_run"] >= floor
    # The measured work (a slot wait and a run, ``_SLEEP`` each) is attributed, not left over.
    attributed = report["neighbour_slot_wait"] + report["neighbour_run"]
    assert attributed >= 2 * floor
    assert report[review.ACCEPT_UNATTRIBUTED_KEY] < _SLEEP
    # The enclosing phase still reports the whole stage, wait and run included.
    assert report["neighbour_tests"] >= attributed - 1e-6
