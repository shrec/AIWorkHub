"""NF-2026-01202: reviewer routing follows the candidate's size and risk."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    completion_inbox,
    process_launcher,
    process_launcher_quality_reviewer,
    review_orchestrator,
    task_store,
)
import pytest  # noqa: E402

from tests.test_review_orchestrator import (  # noqa: E402
    NOW,
    _Manager,
    _review_status,
    _target_status,
)

HAIKU = {"runner": "claude_haiku", "adapter_id": "claude_cli", "model": "haiku"}
SONNET = {"runner": "claude_sonnet-5", "adapter_id": "claude_cli", "model": "sonnet"}
SMALL_LOW = {"risk_tier": "low", "largest_file_bytes": 2_000, "changed_bytes": 300}


def _routes(
    monkeypatch: pytest.MonkeyPatch,
    ranked: list[dict],
    *,
    excluded: list[tuple[dict, str]] = (),
    disabled: tuple[str, ...] = (),
) -> None:
    """Rank ``ranked`` in order; the host's own launch and policy checks pass."""
    review_orchestrator.reset_routing_catalog_cache()
    candidates = [
        {**route, "execution_runner": route["runner"], "excluded": False}
        for route in ranked
    ] + [
        {
            **route, "execution_runner": route["runner"], "excluded": True,
            "exclusion_reasons": [reason],
        }
        for route, reason in excluded
    ]
    catalog = review_orchestrator.workforce_catalog
    monkeypatch.setattr(catalog, "rank_task", lambda *_a, **_k: {"candidates": candidates})
    monkeypatch.setattr(catalog, "build_routing_catalog", lambda _repo: {})
    monkeypatch.setattr(catalog, "route_circuit_for", lambda *_a, **_k: {})
    monkeypatch.setattr(review_orchestrator, "fold_reviewer_runner", lambda r: (r, ""))
    monkeypatch.setattr(review_orchestrator, "reviewer_route_adapter_refusal", lambda _r: "")
    monkeypatch.setattr(
        review_orchestrator, "_review_route_policy_enabled",
        lambda _policy, route: route["model"] not in disabled,
    )


def _select(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: dict | None) -> dict:
    monkeypatch.setattr(
        review_orchestrator.task_store, "storage_readiness",
        lambda _repo: SimpleNamespace(ready=True, reason="ready", repo_id="repo-test"),
    )
    return dict(review_orchestrator.select_reviewer_route(
        tmp_path, "QUALITY_REVIEW_SIZE", "correctness", candidate_profile=profile,
    ))


def _candidate(tmp_path: Path, before: bytes, after: bytes, **card: object) -> dict:
    """A target card whose retained worktree changes ``big.py`` from ``before``."""
    repo, worktree = tmp_path / "repo", tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    (repo / "big.py").write_bytes(before)
    (worktree / "big.py").write_bytes(after)
    evidence = {"workspace": {"path": str(worktree)}, "changed_paths": ["big.py"]}
    return {**card, "terminal_review": {"evidence": evidence}}


@pytest.mark.parametrize("tier", ["high", "critical"])
def test_high_risk_candidate_derives_a_non_haiku_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    _routes(monkeypatch, [HAIKU, SONNET])

    route = _select(tmp_path, monkeypatch, {**SMALL_LOW, "risk_tier": tier})

    assert route == SONNET


def test_large_touched_file_derives_a_non_haiku_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = b"x = 1\n" * 76_800  # 450 KB, one appended line
    card = _candidate(tmp_path, before, before + b"y = 2\n", risk_tier="low")
    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)
    _routes(monkeypatch, [HAIKU, SONNET])

    assert profile["largest_file_bytes"] == len(before) + 6
    assert profile["changed_bytes"] == 6
    assert _select(tmp_path, monkeypatch, profile) == SONNET


def test_large_diff_derives_a_non_haiku_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    after = b"".join(b"value_%d = 1\n" % index for index in range(6_000))
    card = _candidate(tmp_path, b"", after, risk_tier="low")
    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)
    _routes(monkeypatch, [HAIKU, SONNET])

    assert profile["changed_bytes"] == len(after)
    assert len(after) > review_orchestrator.REVIEW_STRONG_DIFF_BYTES
    assert len(after) < review_orchestrator.REVIEW_STRONG_FILE_BYTES
    assert _select(tmp_path, monkeypatch, profile) == SONNET


def test_line_endings_alone_are_not_a_diff(tmp_path: Path) -> None:
    card = _candidate(tmp_path, b"a\r\nb\r\n", b"a\nb\n", risk_tier="low")

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert profile["changed_bytes"] == 0


def test_unreadable_candidate_is_never_read_as_small(tmp_path: Path) -> None:
    profile = review_orchestrator.candidate_review_profile(tmp_path, None)

    assert review_orchestrator.reviewer_floor_signals(profile) == (
        "risk_unknown", "large_file_unknown", "large_diff_unknown",
    )


@pytest.mark.parametrize("profile", [SMALL_LOW, None])
def test_small_low_risk_candidate_may_use_the_cheap_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: dict | None
) -> None:
    _routes(monkeypatch, [HAIKU, SONNET])

    assert _select(tmp_path, monkeypatch, profile) == HAIKU


def test_small_low_risk_card_is_measured_as_small(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _candidate(tmp_path, b"a = 1\n", b"a = 2\n", risk_tier="low")
    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)
    _routes(monkeypatch, [HAIKU, SONNET])

    assert review_orchestrator.reviewer_floor_signals(profile) == ()
    assert _select(tmp_path, monkeypatch, profile) == HAIKU


def test_a_linked_candidate_path_is_not_followed(tmp_path: Path) -> None:
    card = _candidate(tmp_path, b"a = 1\n", b"a = 1\n", risk_tier="low")
    target = tmp_path / "outside.py"
    target.write_bytes(b"a = 1\n")
    link = tmp_path / "worktree" / "big.py"
    link.unlink()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this host cannot create symlinks")

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert profile["largest_file_bytes"] is None
    assert profile["changed_bytes"] is None


def test_a_non_regular_candidate_path_is_unknown(tmp_path: Path) -> None:
    card = _candidate(tmp_path, b"a = 1\n", b"a = 1\n", risk_tier="low")
    (tmp_path / "worktree" / "big.py").unlink()
    (tmp_path / "worktree" / "big.py").mkdir()

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert review_orchestrator.reviewer_floor_signals(profile) == (
        "large_file_unknown", "large_diff_unknown",
    )


def test_ranker_excluded_fallback_prefers_the_stronger_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _routes(monkeypatch, [], excluded=[
        (HAIKU, "risk_exceeds_worker_limit"), (SONNET, "missing_tools:kb"),
    ])

    route = _select(tmp_path, monkeypatch, {**SMALL_LOW, "risk_tier": "high"})

    assert route["model"] == "sonnet"
    assert "route_downgrade" not in route


@pytest.mark.parametrize(
    ("stronger", "disabled", "reason"),
    [([], (), "route_unavailable"), ([SONNET], ("sonnet",), "cost_policy")],
    ids=("no-stronger-route", "disabled-by-model-settings"),
)
def test_forced_downgrade_names_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    stronger: list[dict], disabled: tuple[str, ...], reason: str,
) -> None:
    _routes(monkeypatch, [HAIKU, *stronger], disabled=disabled)

    route = _select(tmp_path, monkeypatch, {**SMALL_LOW, "risk_tier": "high"})

    assert route["model"] == "haiku"
    assert route["route_downgrade"]["reason"] == reason
    assert route["route_downgrade"]["signals"] == ["risk:high"]


@pytest.mark.parametrize(
    ("ranked", "expected"),
    [([HAIKU, SONNET], SONNET), ([HAIKU], HAIKU)],
    ids=("stronger-available", "forced-downgrade"),
)
def test_review_packet_shows_the_reviewer_model_and_downgrade_per_lens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ranked: list[dict], expected: dict,
) -> None:
    monkeypatch.setattr(
        review_orchestrator.task_engine, "archive_task",
        lambda _repo, task_id, **_kwargs: {"ok": True, "task_id": task_id},
    )
    _routes(monkeypatch, ranked)
    task_store.initialize_repository(tmp_path)
    manager = _Manager(tmp_path)
    manager.target_status = _target_status(risk_tier="high")
    for lens in review_orchestrator.LENSES:
        manager.status_results["review-request-" + lens] = _review_status(
            lens, route=expected
        )
    driver = review_orchestrator.ReviewOrchestrator(
        manager, db_path=tmp_path / "sized.sqlite"
    )
    driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
    )
    for _ in range(10):
        assert driver.drain(max_actions=1, now=NOW).completed == 1

    assert [launch["model"] for launch in manager.launches] == [expected["model"]] * 3
    rows = review_orchestrator.review_lifecycle.rows_for_test(tmp_path / "sized.sqlite")
    receipt = review_orchestrator.json.loads(rows[9]["receipt_json"])
    card = {
        "task_id": "TARGET", "claim_epoch": 1, "status": "review",
        "manager_ready_receipt": {"manager_ready": receipt["manager_ready"]},
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"request_identity": {"request_id": "target-request"}},
        },
    }
    packet = completion_inbox.review_packet("target-request", card=card, task_id="TARGET")

    reviews = packet["manager_ready"]["reviews"]
    assert [row["lens"] for row in reviews] == list(review_orchestrator.LENSES)
    assert {row["reviewer_model"] for row in reviews} == {expected["model"]}
    downgrades = [row.get("route_downgrade") for row in reviews]
    if expected == SONNET:
        assert downgrades == [None] * 3
    else:
        assert [row["reason"] for row in downgrades] == ["route_unavailable"] * 3


# --- rework: half-open routes, the card line, same-route retry, order, NUL -----

HIGH = {**SMALL_LOW, "risk_tier": "high"}
OPUS = {"runner": "claude_opus-5", "adapter_id": "claude_cli", "model": "opus"}
CREDENTIAL = review_orchestrator.CREDENTIAL_UNRECOVERED_REASON


def _half_open(monkeypatch: pytest.MonkeyPatch, *models: str) -> None:
    """Trip these models' circuits half-open on a quota failure kind."""
    catalog = review_orchestrator.workforce_catalog
    kind = sorted(catalog.QUOTA_REROUTE_FAILURE_KINDS)[0]
    monkeypatch.setattr(
        catalog, "route_circuit_for",
        lambda _repo, _adapter, model: (
            {"state": "half_open", "failure_kind": kind} if model in models else {}
        ),
    )


def test_an_equally_half_open_stronger_route_beats_the_cheapest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _routes(monkeypatch, [HAIKU, SONNET])
    _half_open(monkeypatch, "haiku", "sonnet")

    route = _select(tmp_path, monkeypatch, HIGH)

    assert route["model"] == "sonnet"
    assert route["route_fallback"] == {"reason": "credential_unrecovered_last_resort"}
    assert "route_downgrade" not in route


@pytest.mark.parametrize(
    ("ranked", "disabled", "reason", "refusals"),
    [
        ([HAIKU, SONNET], (), "route_unavailable", {CREDENTIAL}),
        ([HAIKU, SONNET, OPUS], ("opus",), "cost_policy", {CREDENTIAL, "policy_disabled"}),
    ],
    ids=("half-open-stronger", "half-open-and-disabled-stronger"),
)
def test_a_healthy_cheapest_route_still_wins_with_the_real_skip_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ranked: list[dict], disabled: tuple[str, ...], reason: str, refusals: set[str],
) -> None:
    _routes(monkeypatch, ranked, disabled=disabled)
    _half_open(monkeypatch, "sonnet")

    route = _select(tmp_path, monkeypatch, HIGH)

    assert route["model"] == "haiku"
    assert route["route_downgrade"]["reason"] == reason
    assert set(route["route_downgrade"]["stronger_route_refusals"]) == {
        text[:80] for text in refusals
    }


def test_reordered_lines_are_a_changed_diff(tmp_path: Path) -> None:
    lines = [b"value_%d = 1\n" % index for index in range(6_000)]
    card = _candidate(
        tmp_path, b"".join(lines), b"".join(reversed(lines)), risk_tier="low"
    )

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    signals = review_orchestrator.reviewer_floor_signals(profile)
    assert any(signal.startswith("large_diff:") for signal in signals)


def test_two_small_edits_far_apart_stay_small(tmp_path: Path) -> None:
    lines = [b"value_%d = 1\n" % index for index in range(6_000)]
    edited = [b"first = 2\n", *lines[1:-1], b"last = 2\n"]
    card = _candidate(tmp_path, b"".join(lines), b"".join(edited), risk_tier="low")

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert profile["changed_bytes"] == sum(
        len(line) for line in (lines[0], edited[0], lines[-1], edited[-1])
    )
    assert review_orchestrator.reviewer_floor_signals(profile) == ()


def test_a_path_with_an_embedded_nul_reads_as_unknown(tmp_path: Path) -> None:
    card = _candidate(tmp_path, b"a = 1\n", b"a = 1\n", risk_tier="low")
    card["terminal_review"]["evidence"]["changed_paths"] = ["bad\0name.py"]

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert review_orchestrator.reviewer_floor_signals(profile) == (
        "large_file_unknown", "large_diff_unknown",
    )


def _drive_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ranked: list[dict]
) -> _Manager:
    """Run one high-risk chain to completion on ``ranked`` and return its manager."""
    monkeypatch.setattr(
        review_orchestrator.task_engine, "archive_task",
        lambda _repo, task_id, **_kwargs: {"ok": True, "task_id": task_id},
    )
    _routes(monkeypatch, ranked)
    task_store.initialize_repository(tmp_path)
    manager = _Manager(tmp_path)
    manager.target_status = _target_status(risk_tier="high")
    for lens in review_orchestrator.LENSES:
        manager.status_results["review-request-" + lens] = _review_status(
            lens, route=ranked[-1]
        )
    driver = review_orchestrator.ReviewOrchestrator(
        manager, db_path=tmp_path / "forwarded.sqlite"
    )
    driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
    )
    for _ in range(10):
        assert driver.drain(max_actions=1, now=NOW).completed == 1
    return manager


def test_a_recorded_downgrade_is_passed_to_the_launcher_and_an_ordinary_route_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("forced", "ordinary"):
        (tmp_path / name).mkdir()
    forced = _drive_chain(tmp_path / "forced", monkeypatch, [HAIKU])
    ordinary = _drive_chain(tmp_path / "ordinary", monkeypatch, [HAIKU, SONNET])

    assert len(forced.launches) == 3
    assert [call["route_downgrade"]["reason"] for call in forced.launches] == [
        "route_unavailable"
    ] * 3
    assert len(ordinary.launches) == 3
    assert all("route_downgrade" not in call for call in ordinary.launches)


@pytest.mark.parametrize("downgrade", [None, {"reason": "cost_policy"}])
def test_the_launcher_forwards_a_downgrade_only_when_one_was_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downgrade: dict | None
) -> None:
    manager = process_launcher.ProcessManager(repo=tmp_path)
    bound: list[dict] = []
    monkeypatch.setattr(
        process_launcher_quality_reviewer, "fold_reviewer_runner",
        lambda _core, runner: (runner, ""),
    )
    monkeypatch.setattr(process_launcher, "_parse_card", lambda *_a, **_k: {})
    monkeypatch.setattr(manager, "_show_task", lambda _task_id: {})
    monkeypatch.setattr(
        manager, "_live_reviewer_receipt",
        lambda *_a, **_k: {"ok": True, "request_id": "existing-request"},
    )
    monkeypatch.setattr(
        manager, "_ensure_quality_reviewer_card_bound",
        lambda **kwargs: bound.append(kwargs) or {"ok": True},
    )

    manager.launch_quality_reviewer(
        target_request_id="target-request", target_task_id="TARGET",
        reviewer_task_id="REVIEWER", runner="claude_haiku", adapter_id="claude_cli",
        lens="correctness", **({"route_downgrade": downgrade} if downgrade else {}),
    )

    assert len(bound) == 1
    assert bound[0].get("route_downgrade") == downgrade
    assert ("route_downgrade" in bound[0]) is bool(downgrade)


class _CardCreated(Exception):
    """Stops ``ensure_quality_reviewer_card_bound`` right after ``create_task``."""


@pytest.mark.parametrize("downgrade", [None, {"reason": "cost_policy"}])
def test_the_reviewer_card_acceptance_names_the_downgrade_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downgrade: dict | None
) -> None:
    created: dict = {}

    def create_task(**kwargs: object) -> dict:
        created.update(kwargs)
        raise _CardCreated

    monkeypatch.setattr(
        process_launcher_quality_reviewer, "fold_reviewer_runner",
        lambda _core, runner: (runner, ""),
    )
    monkeypatch.setattr(process_launcher.core, "create_task", create_task)
    manager = process_launcher.ProcessManager(repo=tmp_path)

    with pytest.raises(_CardCreated):
        manager._ensure_quality_reviewer_card_bound(
            request_id="request-1", target_request_id="target-request",
            target_task_id="TARGET", reviewer_task_id="REVIEWER",
            runner="claude_haiku", adapter_id="claude_cli", lens="correctness",
            target_card={"adapter_id": "codex_cli"}, terminalize_on_failure=False,
            **({"route_downgrade": downgrade} if downgrade else {}),
        )

    lines = [line for line in created["acceptance"] if "downgraded" in line]
    if downgrade is None:
        assert lines == []
    else:
        assert lines == ["Reviewer route downgraded to claude_haiku: cost_policy"]


def test_a_same_route_retry_keeps_the_downgrade_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _routes(monkeypatch, [HAIKU, OPUS], disabled=("opus",))
    task_store.initialize_repository(tmp_path)
    manager = _Manager(tmp_path)
    manager.target_status = _target_status(risk_tier="high")
    db_path = tmp_path / "retry.sqlite"
    driver = review_orchestrator.ReviewOrchestrator(manager, db_path=db_path)
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
    )
    action = SimpleNamespace(
        chain_id=chain.chain_id, lens="correctness", action_type="launch",
        descriptor={"chain_identity": chain.chain_identity},
    )
    first = driver._plan_route_attempt(action)
    assert first["model"] == "haiku"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE review_orchestrator_route_attempts SET state='retired', "
            "failure_reason=? WHERE chain_id=? AND lens=? AND attempt_index=1",
            ("launch_failed:provider_unavailable:same_route_retry",
             int(chain.chain_id), "correctness"),
        )

    second = driver._plan_route_attempt(action)

    assert second["attempt_index"] == 2
    assert second["model"] == "haiku"
    assert driver._route_downgrade_fields(action, second)["route_downgrade"][
        "reason"
    ] == "cost_policy"


# --- rework: unique-line anchors, total read budget, containment, FIFO --------


def test_one_blank_line_inserted_near_the_top_is_one_changed_byte(
    tmp_path: Path,
) -> None:
    lines: list[bytes] = []
    for index in range(5_500):
        lines.append(b"value_%d = 1\n" % index)
        if index % 3 == 0:
            lines.append(b"\n")
    before = b"".join(lines)
    after = b"".join([*lines[:3], b"\n", *lines[3:]])
    card = _candidate(tmp_path, before, after, risk_tier="low")

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert len(before) > 75_000
    assert profile["changed_bytes"] == 1


def test_one_unique_line_moved_to_the_bottom_counts_once_per_side(
    tmp_path: Path,
) -> None:
    lines = [b"value_%d = 1\n" % index for index in range(2_000)]
    card = _candidate(
        tmp_path, b"".join(lines), b"".join([*lines[1:], lines[0]]), risk_tier="low"
    )

    profile = review_orchestrator.candidate_review_profile(tmp_path / "repo", card)

    assert profile["changed_bytes"] == 2 * len(lines[0])


def test_the_total_read_budget_marks_partial_and_reads_no_further_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree = tmp_path / "repo", tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    measured: list[str] = []

    def side(path: Path) -> tuple[int, bytes]:
        measured.append(path.name)
        return 8, b"1234567\n"

    monkeypatch.setattr(review_orchestrator, "_measured_side", side)
    paths = ["a.py", "b.py", "c.py"]
    assert review_orchestrator._candidate_byte_sizes(repo, worktree, paths) == (8, 0)
    measured.clear()
    monkeypatch.setattr(review_orchestrator, "_REVIEW_SIZE_TOTAL_LIMIT", 20)

    sizes = review_orchestrator._candidate_byte_sizes(repo, worktree, paths)

    assert sizes == (None, None)
    assert measured == ["a.py", "a.py", "b.py", "b.py"]


def test_a_changed_path_through_a_linked_directory_is_partial(tmp_path: Path) -> None:
    repo, worktree, outside = (tmp_path / name for name in ("repo", "worktree", "out"))
    for directory in (repo, worktree, outside):
        directory.mkdir()
    (outside / "big.py").write_bytes(b"a = 1\n" * 100_000)
    try:
        (worktree / "linked").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create directory symlinks")

    sizes = review_orchestrator._candidate_byte_sizes(repo, worktree, ["linked/big.py"])

    assert sizes == (None, None)


@pytest.mark.skipif(
    os.name == "nt" or not hasattr(os, "mkfifo"), reason="POSIX FIFO contract"
)
def test_a_fifo_at_the_changed_path_is_partial_without_blocking(tmp_path: Path) -> None:
    repo, worktree = tmp_path / "repo", tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    try:
        os.mkfifo(worktree / "big.py")
    except OSError:
        pytest.skip("this host cannot create a FIFO")

    sizes = review_orchestrator._candidate_byte_sizes(repo, worktree, ["big.py"])

    assert sizes == (None, None)
