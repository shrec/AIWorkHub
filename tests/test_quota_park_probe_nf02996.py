"""NF-2026-02996: one quota refusal parks a lane briefly and probes; only
repeated refusals park it up to the reported reset.

Measured (hosted): a single 429 on the claude_cli lane parked it until a reset
days ahead although the CLI still worked, and seven cards sat in quota_wait for
hours.  These tests pin the first-park cap (``QUOTA_FIRST_PARK_MAX_S``), the
doubling on each further refusal inside the window, and the lane release on a
successful launch.  The NF-2026-02499 helpers are imported, never restated.
"""

from __future__ import annotations

import importlib.util
from datetime import timedelta
from pathlib import Path


_SPEC = importlib.util.spec_from_file_location(
    "_nf02499_quota_wait_helpers",
    Path(__file__).resolve().parent / "test_provider_quota_wait_nf02499.py",
)
assert _SPEC is not None and _SPEC.loader is not None
nf02499 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(nf02499)

autolaunch = nf02499.autolaunch
task_store = nf02499.task_store
REFUSED_AT = nf02499.REFUSED_AT
JITTER = nf02499.JITTER
FIRST_PARK = timedelta(seconds=task_store.QUOTA_FIRST_PARK_MAX_S)
DAYS_AHEAD = REFUSED_AT + timedelta(days=3)


def _iso(value) -> str:
    return value.isoformat()


def _resume(root: Path, task_id: str):
    return nf02499._instant(nf02499._card(root, task_id)["retry_not_before"])


def test_first_park_max_is_a_named_fifteen_minute_constant():
    assert task_store.QUOTA_FIRST_PARK_MAX_S == 15 * 60


# --- (1) a first refusal never trusts a reset days ahead ------------------- #


def test_one_429_with_reset_days_ahead_parks_at_most_first_park_then_probes_once(
    tmp_path, monkeypatch,
):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "P1", runner="runner_p1")

    ok, state = nf02499._park(root, "P1", "runner_p1", reset_at=_iso(DAYS_AHEAD))

    assert (ok, state) == (True, "pending")
    card = nf02499._card(root, "P1")
    resume = nf02499._instant(card["retry_not_before"])
    assert REFUSED_AT + FIRST_PARK <= resume <= REFUSED_AT + FIRST_PARK + JITTER
    transient = card["transient_retry"]
    # The reported reset is kept, only not trusted for the park.
    assert nf02499._instant(transient["reset_at"]) == DAYS_AHEAD
    assert transient["reset_reported"] is True
    assert transient["probe_level"] == 0 and transient["park_capped"] is True
    assert transient["resume_at"] == card["retry_not_before"]

    calls: list[tuple[str, str, str]] = []
    clock = {"now": resume - timedelta(seconds=1)}
    monkeypatch.setattr(autolaunch, "_now", lambda: clock["now"].isoformat())
    early = autolaunch.reconcile_transient_due(root, launch=nf02499._fake_launch(root, calls))
    assert calls == [] and early["launched"] == []

    clock["now"] = resume + timedelta(seconds=1)
    due = autolaunch.reconcile_transient_due(root, launch=nf02499._fake_launch(root, calls))
    assert calls == [("P1", "runner_p1", "task_mcp")]
    assert [row["task_id"] for row in due["launched"]] == ["P1"]
    # The probe is one launch: the next pass finds nothing left to launch.
    again = autolaunch.reconcile_transient_due(root, launch=nf02499._fake_launch(root, calls))
    assert calls == [("P1", "runner_p1", "task_mcp")] and again["launched"] == []


def test_retry_after_longer_than_first_park_is_capped_too(tmp_path):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "P2", runner="runner_p2")

    ok, _ = nf02499._park(
        root, "P2", "runner_p2", refusal_kind="rate_limited", retry_after_seconds=6 * 3600,
    )

    assert ok
    resume = _resume(root, "P2")
    assert REFUSED_AT + FIRST_PARK <= resume <= REFUSED_AT + FIRST_PARK + JITTER


# --- (2) further refusals inside the window double, never past the reset --- #


def test_each_further_refusal_inside_the_window_doubles_the_park(tmp_path):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "P3", runner="runner_p3")

    now = REFUSED_AT
    parks: list[int] = []
    for _ in range(4):
        ok, _ = nf02499._park(root, "P3", "runner_p3", reset_at=_iso(DAYS_AHEAD), now=now)
        assert ok
        card = nf02499._card(root, "P3")
        resume = nf02499._instant(card["retry_not_before"])
        jitter = card["transient_retry"]["jitter_seconds"]
        parks.append(int((resume - now).total_seconds()) - jitter)
        assert resume < DAYS_AHEAD
        now = resume + timedelta(seconds=1)
        nf02499._reclaim(root, "P3", "runner_p3")

    first = task_store.QUOTA_FIRST_PARK_MAX_S
    assert parks == [first, 2 * first, 4 * first, 8 * first]
    assert nf02499._card(root, "P3")["transient_retry_attempts"] == 0


def test_second_refusal_inside_the_window_never_parks_past_the_reported_reset(tmp_path):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "P4", runner="runner_p4")
    near_reset = REFUSED_AT + timedelta(minutes=40)

    assert nf02499._park(root, "P4", "runner_p4", reset_at=_iso(near_reset))[0]
    assert _resume(root, "P4") <= REFUSED_AT + FIRST_PARK + JITTER
    nf02499._reclaim(root, "P4", "runner_p4")

    second_at = REFUSED_AT + timedelta(minutes=16)
    ok, _ = nf02499._park(root, "P4", "runner_p4", reset_at=_iso(near_reset), now=second_at)

    assert ok
    card = nf02499._card(root, "P4")
    resume = nf02499._instant(card["retry_not_before"])
    # Doubling would reach +46 min; the reported reset at +40 min bounds it.
    assert near_reset <= resume <= near_reset + JITTER
    assert card["transient_retry"]["probe_level"] == 1
    assert card["transient_retry"]["park_capped"] is False


def test_a_refusal_after_the_window_passed_starts_again_at_the_first_park(tmp_path):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "P5", runner="runner_p5")
    near_reset = REFUSED_AT + timedelta(minutes=40)
    assert nf02499._park(root, "P5", "runner_p5", reset_at=_iso(near_reset))[0]
    nf02499._reclaim(root, "P5", "runner_p5")

    later = near_reset + timedelta(minutes=1)
    ok, _ = nf02499._park(
        root, "P5", "runner_p5", reset_at=_iso(later + timedelta(days=2)), now=later,
    )

    assert ok
    card = nf02499._card(root, "P5")
    assert card["transient_retry"]["probe_level"] == 0
    resume = nf02499._instant(card["retry_not_before"])
    assert later + FIRST_PARK <= resume <= later + FIRST_PARK + JITTER


# --- (3) an accepted launch alone never releases the lane (NF-2026-03249) --- #
# The lane is released only once the provider SERVED a launch; the release
# itself is pinned in ``test_quota_lane_served_nf03249.py``.


def test_accepted_launch_on_the_lane_does_not_release_the_other_parked_cards(
    tmp_path, monkeypatch,
):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "L1", runner="runner_l1")
    # L1 is parked last (below): it is then the lane's newest refusal.
    # L2 (same lane) and L3 (another lane) were each refused twice: level 1.
    for task_id, provider in (("L2", "claude"), ("L3", "codex")):
        runner = f"runner_{task_id.lower()}"
        nf02499._insert_processing_card(root, task_id, runner=runner)
        assert nf02499._park(
            root, task_id, runner, reset_at=_iso(DAYS_AHEAD), provider=provider,
        )[0]
        nf02499._reclaim(root, task_id, runner)
        assert nf02499._park(
            root, task_id, runner, reset_at=_iso(DAYS_AHEAD), provider=provider,
            now=REFUSED_AT + timedelta(minutes=1),
        )[0]
    # L1 is the lane's newest refusal, so it is the lane's one probe.
    assert nf02499._park(
        root, "L1", "runner_l1", reset_at=_iso(DAYS_AHEAD), now=REFUSED_AT + timedelta(minutes=2),
    )[0]
    l1_resume = _resume(root, "L1")
    l2_before = nf02499._card(root, "L2")
    l3_before = nf02499._card(root, "L3")
    assert _resume(root, "L2") > l1_resume + timedelta(minutes=10)
    assert nf02499._instant(l3_before["retry_not_before"]) > l1_resume + timedelta(minutes=10)

    calls: list[tuple[str, str, str]] = []
    now = l1_resume + timedelta(seconds=1)
    monkeypatch.setattr(autolaunch, "_now", lambda: now.isoformat())
    outcome = autolaunch.reconcile_transient_due(root, launch=nf02499._fake_launch(root, calls))

    # L1's launch was accepted, which proves nothing about the provider: the
    # lane's other cards stay on their own resume instant.
    assert calls == [("L1", "runner_l1", "task_mcp")]
    assert "quota_lane_released" not in outcome
    for task_id, before in (("L2", l2_before), ("L3", l3_before)):
        card = nf02499._card(root, task_id)
        assert card["_status"] == "pending"
        assert card["retry_not_before"] == before["retry_not_before"]
        assert [row for row in outcome["delayed"] if row["task_id"] == task_id]
    # The quota record and its level are intact, so a refusal still doubles.
    assert nf02499._card(root, "L2")["transient_retry"]["probe_level"] == 1


def test_release_names_a_lane_or_releases_nothing(tmp_path):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "R1", runner="runner_r1")
    assert nf02499._park(root, "R1", "runner_r1", reset_at=_iso(DAYS_AHEAD))[0]
    before = nf02499._card(root, "R1")["retry_not_before"]
    released_at = REFUSED_AT + timedelta(minutes=1)

    assert task_store.release_quota_lane(root, "", now=released_at) == []
    assert task_store.release_quota_lane(root, "unknown", now=released_at) == []
    assert task_store.release_quota_lane(root, "codex", now=released_at) == []
    assert nf02499._card(root, "R1")["retry_not_before"] == before

    assert task_store.release_quota_lane(root, "Claude", now=released_at) == ["R1"]
    card = nf02499._card(root, "R1")
    assert nf02499._instant(card["retry_not_before"]) == released_at
    # Idempotent: an already-due card is not rewritten again.
    assert task_store.release_quota_lane(root, "claude", now=released_at) == []
    # The reroute receipt still reads the untouched quota record.
    assert task_store.quota_wait_reroute_receipt(root, "R1") is not None


def test_credential_rejected_and_non_quota_503_never_touch_the_lane(tmp_path):
    root = nf02499._init_repo(tmp_path)
    nf02499._insert_processing_card(root, "N1", runner="runner_n1")
    ok, _ = task_store.mark_transient_retry(
        root, "N1", runner="runner_n1", reason="provider_503_unavailable",
        refusal_kind="credential_rejected", provider="claude", now=REFUSED_AT,
    )
    assert ok
    card = nf02499._card(root, "N1")
    assert "kind" not in card["transient_retry"]
    assert card["transient_retry_attempts"] == 1
    assert task_store.release_quota_lane(root, "claude", now=REFUSED_AT) == []
