"""Weekly-limit reset window from the structured terminal result (NF-2026-02498).

The Claude CLI's terminal ``result`` event carries the structured refusal
(``api_error_status`` 429) AND the prose ``resets 4pm (UTC)``.  The launcher only
forwarded status and machine code, so the window was never seen; and on a host
with no tz database ``UTC`` fell back to the host's own clock.  These tests pin:
the prose is read ONLY for the window once a structured refusal exists, UTC and
fixed offsets resolve with no tz database and no host clock, and a parsed reset
is bounded to eight days.
"""

from __future__ import annotations

import json
import sys
import zoneinfo
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_provider_failures, runtime_adapters  # noqa: E402

NOW = datetime(2026, 12, 5, 23, 30, tzinfo=timezone.utc)
WEEKLY_PROSE = "You've hit your weekly limit · resets 4pm (UTC)"
WEEKLY_RESET_AT = "2026-12-06T16:00:00+00:00"
WEEKLY_EVENT = {
    "type": "result",
    "is_error": True,
    "api_error_status": 429,
    "api_error": "usage_limit_reached",
    "result": WEEKLY_PROSE,
}
RECOVERABLE_SUFFIX = "_recoverable_after_reported_window"


@pytest.fixture(params=["tzdata_present", "tzdata_absent"])
def tz_database(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run once as-is and once as a Windows host with no tz database."""

    if request.param == "tzdata_absent":

        def no_such_zone(name: str):
            raise zoneinfo.ZoneInfoNotFoundError(name)

        def host_clock_is_forbidden(*_args, **_kwargs):
            raise AssertionError("host-local time was consulted")

        monkeypatch.setattr(runtime_adapters, "ZoneInfo", no_such_zone)
        monkeypatch.setattr(zoneinfo, "available_timezones", lambda: set())
        # The host-local fallback must never be consulted for UTC or a fixed offset.
        monkeypatch.setattr(runtime_adapters, "_host_local_reset_at", host_clock_is_forbidden)
    return str(request.param)


def _classify(**kwargs) -> dict:
    return runtime_adapters.classify_provider_outcome(exit_code=1, now=NOW, **kwargs)


def _write_event(tmp_path: Path, event: dict) -> Path:
    stdout = tmp_path / "worker.stdout.jsonl"
    stdout.write_text(json.dumps(event) + "\n", encoding="utf-8")
    return stdout


# -- structured refusal + result prose ------------------------------------------


def test_structured_refusal_reads_the_window_from_the_result_prose(tz_database: str) -> None:
    outcome = _classify(message="http_status=429 usage_limit_reached", reset_text=WEEKLY_PROSE)

    assert outcome["refusal"] is True
    assert outcome["reason"].endswith(RECOVERABLE_SUFFIX)
    assert outcome["reset_at"] == WEEKLY_RESET_AT
    assert outcome["reset_reported"] is True


def test_launcher_forwards_the_terminal_result_prose_for_the_window_only(
    tmp_path: Path, tz_database: str
) -> None:
    event = {**WEEKLY_EVENT, "terminal_reason": "api_error"}
    failure = process_launcher_provider_failures._provider_auth_failure_from_output(
        _write_event(tmp_path, event), now=NOW
    )

    assert failure is not None
    assert failure["reason"].endswith(RECOVERABLE_SUFFIX)
    assert failure["recoverable"] is True
    assert failure["reset_at"] == WEEKLY_RESET_AT


def test_launcher_without_a_window_in_the_prose_stays_unreported(tmp_path: Path) -> None:
    event = {**WEEKLY_EVENT, "terminal_reason": "api_error", "result": "weekly limit hit"}
    failure = process_launcher_provider_failures._provider_auth_failure_from_output(
        _write_event(tmp_path, event), now=NOW
    )

    assert failure is not None
    assert failure["reason"].endswith("_recoverable_but_reset_window_unreported")
    assert "reset_at" not in failure


# -- prose alone is never a refusal ---------------------------------------------


def test_the_same_prose_without_a_structured_refusal_is_not_a_refusal() -> None:
    outcome = _classify(message=WEEKLY_PROSE)

    assert outcome["refusal"] is False
    assert outcome["reason"] == "worker_process_failure_no_provider_refusal_signal"
    assert outcome["reset_at"] is None


def test_reset_text_alone_never_makes_a_refusal() -> None:
    outcome = _classify(message="", reset_text=WEEKLY_PROSE)

    assert outcome["refusal"] is False
    assert outcome["reason"] == "worker_process_failure_no_provider_refusal_signal"
    assert outcome["reset_at"] is None


def test_launcher_ignores_a_result_event_with_prose_but_no_structured_refusal(
    tmp_path: Path,
) -> None:
    event = {"type": "result", "is_error": True, "terminal_reason": "api_error", "result": WEEKLY_PROSE}

    assert (
        process_launcher_provider_failures._provider_auth_failure_from_output(
            _write_event(tmp_path, event), now=NOW
        )
        is None
    )


def test_reset_text_cannot_change_the_refusal_kind() -> None:
    plain = _classify(message="http_status=429")
    with_text = _classify(message="http_status=429", reset_text="insufficient_balance " + WEEKLY_PROSE)

    assert with_text["refusal_kind"] == plain["refusal_kind"]


def test_reset_text_retry_after_is_bounded() -> None:
    outcome = _classify(message="http_status=429", reset_text="retry-after: 99999999")

    assert outcome["retry_after_seconds"] is None
    assert outcome["reset_reported"] is False


# -- fixed zones need no tz database ----------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resets 4pm (UTC)", "2026-12-06T16:00:00+00:00"),
        ("resets 4pm (GMT)", "2026-12-06T16:00:00+00:00"),
        ("resets 4pm (Etc/UTC)", "2026-12-06T16:00:00+00:00"),
        ("resets 4pm (Z)", "2026-12-06T16:00:00+00:00"),
        ("resets 4pm (utc)", "2026-12-06T16:00:00+00:00"),
        ("resets 4pm (UTC+4)", "2026-12-06T12:00:00+00:00"),
        ("resets 4pm (UTC+04:00)", "2026-12-06T12:00:00+00:00"),
        ("resets 4pm (+04:00)", "2026-12-06T12:00:00+00:00"),
        ("resets 4pm (+0400)", "2026-12-06T12:00:00+00:00"),
        ("resets 4pm (-05:30)", "2026-12-06T21:30:00+00:00"),
        ("resets 4pm (GMT-5)", "2026-12-06T21:00:00+00:00"),
        # 2:40am +04:00 on the 6th (22:40Z the 5th) has passed, so the next day's.
        ("resets 2:40am (UTC+4)", "2026-12-06T22:40:00+00:00"),
    ],
)
def test_utc_and_fixed_offsets_resolve_without_a_tz_database(
    tz_database: str, text: str, expected: str
) -> None:
    assert runtime_adapters._reset_window(text, NOW) == (None, expected)


@pytest.mark.parametrize("zone", ["UTC+15", "+14:60", "UTC+99", "Nowhere/Atlantis"])
def test_an_impossible_or_unknown_zone_stays_unreported_when_the_database_is_known(
    monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    monkeypatch.setattr(zoneinfo, "available_timezones", lambda: {"UTC", "Asia/Tbilisi"})

    assert runtime_adapters._reset_window(f"resets 4pm ({zone})", NOW) == (None, None)


# -- dated forms ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resets Dec 7, 4:30pm (UTC)", "2026-12-07T16:30:00+00:00"),
        ("resets Dec 7, 4:30pm (+04:00)", "2026-12-07T12:30:00+00:00"),
        ("resets Dec 7, 4:30pm (UTC+4)", "2026-12-07T12:30:00+00:00"),
        ("resets December 7 4pm (UTC)", "2026-12-07T16:00:00+00:00"),
        ("resets dec. 7, 12am (UTC)", "2026-12-07T00:00:00+00:00"),
        ("resets 2026-12-07, 16:30 (UTC)", "2026-12-07T16:30:00+00:00"),
        ("resets 2026-12-07, 4:30pm (UTC)", "2026-12-07T16:30:00+00:00"),
        ("resets Dec 7, 16:30 (+04:00)", "2026-12-07T12:30:00+00:00"),
        # No zone named: read at UTC-12, the latest instant that wall time can denote.
        ("resets Dec 7, 4:30pm", "2026-12-08T04:30:00+00:00"),
    ],
)
def test_dated_reset_forms_parse_exactly(tz_database: str, text: str, expected: str) -> None:
    assert runtime_adapters._reset_window(text, NOW) == (None, expected)


def test_a_date_rolls_to_next_year_when_this_years_has_passed() -> None:
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)

    assert runtime_adapters._reset_window("resets Jan 2, 4pm (UTC)", now) == (
        None,
        "2027-01-02T16:00:00+00:00",
    )


@pytest.mark.parametrize(
    "text",
    [
        "resets 14:40 (UTC)",
        "resets 16:30",
        "resets 4pm",
        "resets 4pm ()",
        "resets Dec 32, 4pm (UTC)",
        "resets Feb 30, 4pm (UTC)",
        "resets Foo 7, 4pm (UTC)",
        "resets 2026-13-07, 16:30 (UTC)",
        "resets Dec 7, 13pm (UTC)",
        "resets Dec 7, 25:00 (UTC)",
    ],
)
def test_malformed_or_ambiguous_forms_stay_unreported(text: str) -> None:
    assert runtime_adapters._reset_window(text, NOW) == (None, None)


# -- the eight-day horizon -----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resets Dec 13, 11:30pm (UTC)", "2026-12-13T23:30:00+00:00"),
        ("resets Dec 14, 12am (UTC)", None),
        ("resets Dec 20, 4pm (UTC)", None),
        ("resets 2027-03-01, 16:30 (UTC)", None),
        # Already past this year, so next year's: far beyond the horizon.
        ("resets Dec 1, 4pm (UTC)", None),
    ],
)
def test_a_reset_beyond_eight_days_is_ignored(text: str, expected: str | None) -> None:
    assert runtime_adapters._reset_window(text, NOW) == (None, expected)


def test_a_far_reset_leaves_the_refusal_recoverable_but_unreported() -> None:
    outcome = _classify(message="http_status=429", reset_text="resets Dec 20, 4pm (UTC)")

    assert outcome["reason"].endswith("_recoverable_but_reset_window_unreported")
    assert outcome["reset_at"] is None
    assert outcome["reset_reported"] is False


# -- every prose-derived reset is bounded to (now, now + 8 days] --------------------


@pytest.mark.parametrize(
    "reset_text",
    [
        # ISO reset_at five years ahead.
        "resets at 2031-12-05T23:30:00Z",
        # ISO reset_at in the past.
        "resets at 2026-12-01T00:00:00Z",
        # ISO reset_at exactly now: not a future reset.
        "resets at 2026-12-05T23:30:00Z",
        # Zone-less ISO reset_at read at UTC-12, which puts it five years ahead.
        "resets at 2031-12-05T23:30:00",
        # Wall-clock reset exactly now.
        "resets 11:30pm (UTC)",
    ],
)
def test_a_prose_reset_outside_the_window_is_unreported(reset_text: str) -> None:
    outcome = _classify(message="http_status=429 usage_limit_reached", reset_text=reset_text)

    assert outcome["refusal"] is True
    assert outcome["reason"].endswith("_recoverable_but_reset_window_unreported")
    assert outcome["reset_at"] is None
    assert outcome["retry_after_seconds"] is None
    assert outcome["reset_reported"] is False


def test_a_prose_iso_reset_inside_the_window_is_reported() -> None:
    outcome = _classify(message="http_status=429", reset_text="resets at 2026-12-06T16:00:00Z")

    assert outcome["reason"].endswith(RECOVERABLE_SUFFIX)
    assert outcome["reset_at"] == WEEKLY_RESET_AT


def test_an_out_of_window_reset_at_drops_its_retry_after_too() -> None:
    outcome = _classify(
        message="http_status=429",
        reset_text="retry-after: 60 resets at 2031-12-05T23:30:00Z",
    )

    assert outcome["retry_after_seconds"] is None
    assert outcome["reset_at"] is None
    assert outcome["reset_reported"] is False


def test_bounded_reset_excludes_now_and_includes_the_horizon() -> None:
    assert runtime_adapters._bounded_reset(NOW, NOW) is None
    assert runtime_adapters._bounded_reset(
        NOW + runtime_adapters.MAX_RESET_HORIZON, NOW
    ) == (NOW + runtime_adapters.MAX_RESET_HORIZON).isoformat()


# -- an earlier non-time ``resets <digits>`` cannot hide a later window -------------


def test_a_later_valid_wall_clock_reset_is_found(tz_database: str) -> None:
    text = "resets 12 items ... resets 4pm (UTC)"

    assert runtime_adapters._reset_window(text, NOW) == (None, WEEKLY_RESET_AT)
    outcome = _classify(message="http_status=429 usage_limit_reached", reset_text=text)
    assert outcome["reset_at"] == WEEKLY_RESET_AT
    assert outcome["reason"].endswith(RECOVERABLE_SUFFIX)


# -- an out-of-range fixed offset never falls back to host-local time ---------------


@pytest.mark.parametrize("zone", ["UTC+15", "UTC-13", "+14:30", "GMT+99", "+14:60"])
def test_an_out_of_range_offset_without_a_tz_database_stays_unreported(
    monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    def no_such_zone(name: str):
        raise zoneinfo.ZoneInfoNotFoundError(name)

    def host_clock_is_forbidden(*_args, **_kwargs):
        raise AssertionError("host-local time was consulted")

    monkeypatch.setattr(runtime_adapters, "ZoneInfo", no_such_zone)
    monkeypatch.setattr(zoneinfo, "available_timezones", lambda: set())
    monkeypatch.setattr(runtime_adapters, "_host_local_reset_at", host_clock_is_forbidden)

    assert runtime_adapters._reset_window(f"resets 4pm ({zone})", NOW) == (None, None)


@pytest.mark.parametrize(
    ("zone", "expected"),
    [("UTC+14", "2026-12-06T02:00:00+00:00"), ("UTC-12", "2026-12-06T04:00:00+00:00")],
)
def test_the_civil_offset_extremes_still_resolve(tz_database: str, zone: str, expected: str) -> None:
    assert runtime_adapters._reset_window(f"resets 4pm ({zone})", NOW) == (None, expected)


def test_an_iso_reset_past_the_datetime_range_names_no_window() -> None:
    # security-0-3027460f3bf1beaf: astimezone overflows past year 1 / 9999.
    assert runtime_adapters._bounded_iso_reset("0001-01-01T00:00:00+05:00", NOW) is None
    assert runtime_adapters._bounded_iso_reset("9999-12-31T23:59:59-05:00", NOW) is None
