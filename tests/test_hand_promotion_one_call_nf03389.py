"""NF-2026-03389: one corrected ``hand_promotion`` call is enough.

``aiworkhub_agent_accept_review(hand_promotion=...)`` refused one finding or
one path at a time. These tests drive the real ``accept_review_hand_promotion``
over NF-2026-02524's environment (a real git repository, imported not restated):

* ``finding_ids`` entries may be ``reviewer:<lens>:<id>@<path>``; the path is a
  file the commit changed, the lifted record keeps plain ids and records
  ``finding_fix_paths``; a finding named with two paths is refused;
* ``allowed_writes_amendment`` admits exactly the named commit paths, judged by
  the rules ``manager_correction`` uses, and never bypasses the protected-path gate;
* one refusal names every untouched finding / outside path, bounded to 32 with
  the number left out, and carries ``next_call``;
* calls without the new forms record exactly as before.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    process_launcher_accept_review,
    process_launcher_acceptance,
    protected_paths_gate,
    quality_evidence,
    task_engine,
    task_store,
)

import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402
import test_hand_promotion_accept_nf02524 as _nf02524  # noqa: E402
import test_hand_promotion_findings_nf03275 as _nf03275  # noqa: E402

TARGET = _nf02524.TARGET
OUTSIDE = _nf02524.OUTSIDE
OUTSIDE2 = "src/demo/also_outside.py"
TASK_ID = _nf02524.TASK_ID
REASON = _nf02524.REASON
LANDED = _nf02524.LANDED
FINDING_ID = _nf03275.FINDING_ID
UNTOUCHED = _nf03275.UNTOUCHED
LENS = quality_evidence.LENS_CORRECTNESS
OUTSIDE_ERROR = process_launcher_acceptance.HAND_PROMOTION_PATH_OUTSIDE
NOT_TOUCHED = process_launcher_acceptance.HAND_PROMOTION_FINDING_PATH_NOT_TOUCHED


def _payload(sha: str, **extra) -> dict:
    return {"commit_sha": sha, "reason": REASON, **extra}


def _refused(env, before: tuple, result: dict, prefix: str) -> None:
    _nf03275._assert_refused_by_name(env, before, result, prefix)


def _two_findings_env(tmp_path, monkeypatch, paths: dict[str, str | None]):
    """Confirmed medium correctness findings ``{raw id: cited path}`` over the accept env."""
    unread_card = _nf01436._reviewer_card

    def _read_card(findings: list[dict]) -> dict:
        card = unread_card(findings)
        report = card["terminal_review"]["evidence"]["quality_review_receipt"]["report"]
        report[quality_evidence.REVIEWER_INSPECTED_FILES_KEY] = [
            {"path": TARGET, "sha256": _nf01436.CANDIDATE_DIGEST}
        ]
        return card

    monkeypatch.setattr(_nf01436, "_reviewer_card", _read_card)
    rows = [{**_nf03275._finding(path=path), "id": raw} for raw, path in paths.items()]
    dispositions = [
        _nf01436._disposition(f"reviewer:{LENS}:{raw}", disposition="confirmed") for raw in paths
    ]
    return _nf02524._make_env(tmp_path, monkeypatch, findings=rows, dispositions=dispositions)


# ---------------------------------------------------------------------------
# finding_ids@path
# ---------------------------------------------------------------------------
def test_finding_with_fix_path_lifts_a_finding_citing_an_untouched_path(tmp_path, monkeypatch):
    env = _nf03275._env(tmp_path, monkeypatch, path=UNTOUCHED)
    sha = _nf03275._hand_commit(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[f"{FINDING_ID}@{TARGET}"]))

    assert result["ok"] is True, result
    record = result["hand_promotion"]
    assert record["finding_ids"] == [FINDING_ID]
    assert record["finding_fix_paths"] == {FINDING_ID: TARGET}
    payload, _disposition = env.manager.retention_events[-1]
    assert payload["hand_promotion"]["finding_fix_paths"] == {FINDING_ID: TARGET}
    receipt = result["accepted_outcome_receipt"]
    assert set(receipt["hand_promotion"]) == {"commit_sha", "reason", "actor", "commit_paths"}
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")


def test_finding_citing_no_path_is_lifted_only_with_a_fix_path(tmp_path, monkeypatch):
    env = _nf03275._env(tmp_path, monkeypatch, path=None)
    sha = _nf03275._hand_commit(env)
    before = _nf02524._observed(env)

    plain = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))
    _refused(env, before, plain, f"{NOT_TOUCHED}:{FINDING_ID}")

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[f"{FINDING_ID}@{TARGET}"]))
    assert result["ok"] is True, result
    assert result["hand_promotion"]["finding_fix_paths"] == {FINDING_ID: TARGET}


def test_fix_path_outside_the_commit_is_refused(tmp_path, monkeypatch):
    env = _nf03275._env(tmp_path, monkeypatch)
    sha = _nf03275._hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(
        env, hand_promotion=_payload(sha, finding_ids=[f"{FINDING_ID}@{UNTOUCHED}"])
    )

    _refused(env, before, result, f"{NOT_TOUCHED}:{FINDING_ID}")
    assert result["untouched_findings"] == [{"finding_id": FINDING_ID, "cited_path": UNTOUCHED}]


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"severity": "critical"}, f"finding_blocking_severity:{FINDING_ID}"),
        ({"disposition": "dismissed"}, f"finding_dismissed:{FINDING_ID}"),
    ],
)
def test_fix_path_never_lifts_a_critical_or_dismissed_finding(tmp_path, monkeypatch, kwargs, error):
    env = _nf03275._env(tmp_path, monkeypatch, **kwargs)
    sha = _nf03275._hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[f"{FINDING_ID}@{TARGET}"]))

    _refused(env, before, result, error)


@pytest.mark.parametrize(
    "entries",
    [
        [f"{FINDING_ID}@{TARGET}", f"{FINDING_ID}@{OUTSIDE}"],
        [FINDING_ID, f"{FINDING_ID}@{TARGET}"],
    ],
)
def test_one_finding_named_with_two_paths_is_refused(tmp_path, monkeypatch, entries):
    env = _nf03275._env(tmp_path, monkeypatch)
    sha = _nf03275._hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=entries))

    _refused(env, before, result, f"hand_promotion_finding_path_conflict:{FINDING_ID}")


def test_the_same_entry_named_twice_is_one_entry(tmp_path, monkeypatch):
    env = _nf03275._env(tmp_path, monkeypatch, path=UNTOUCHED)
    sha = _nf03275._hand_commit(env)
    entry = f"{FINDING_ID}@{TARGET}"

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[entry, entry]))

    assert result["ok"] is True, result
    assert result["hand_promotion"]["finding_ids"] == [FINDING_ID]


def test_two_untouched_findings_are_named_by_one_refusal_with_next_call(tmp_path, monkeypatch):
    env = _two_findings_env(tmp_path, monkeypatch, {"dup-a": UNTOUCHED, "dup-b": None})
    sha = _nf03275._hand_commit(env)
    first, second = f"reviewer:{LENS}:dup-a", f"reviewer:{LENS}:dup-b"
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[second, first]))

    _refused(env, before, result, f"{NOT_TOUCHED}:{first}")
    assert result["untouched_findings"] == [
        {"finding_id": first, "cited_path": UNTOUCHED},
        {"finding_id": second, "cited_path": ""},
    ]
    assert result["touched_paths"] == [TARGET]
    assert result["next_call"] == {"finding_ids": [f"{first}@<path>", f"{second}@<path>"]}

    # The call the refusal asks for, <path> chosen from touched_paths, finishes it.
    resend = [entry.replace("<path>", TARGET) for entry in result["next_call"]["finding_ids"]]
    finished = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=resend))
    assert finished["ok"] is True, finished
    assert finished["hand_promotion"]["finding_ids"] == [first, second]
    assert finished["hand_promotion"]["finding_fix_paths"] == {first: TARGET, second: TARGET}


def test_entry_split_is_at_the_last_at_and_only_for_an_unknown_whole_entry():
    known = {"reviewer:correctness:a@b": {}}
    split = process_launcher_accept_review._hand_finding_entry
    assert split("reviewer:correctness:a@b", known) == ("reviewer:correctness:a@b", None)
    assert split("reviewer:correctness:a@b@src/x.py", known) == (
        "reviewer:correctness:a@b",
        "src/x.py",
    )
    assert split("reviewer:correctness:z@.\\src\\x.py", known) == (
        "reviewer:correctness:z",
        "src/x.py",
    )
    assert split("reviewer:correctness:z", known) == ("reviewer:correctness:z", None)
    assert split("@src/x.py", known) == ("@src/x.py", None)
    assert split("reviewer:correctness:z@", known) == ("reviewer:correctness:z@", None)


# ---------------------------------------------------------------------------
# allowed_writes_amendment
# ---------------------------------------------------------------------------
def _wide_commit(env, *extra: str) -> str:
    files = {TARGET: LANDED, **{path: "x = 1\n" for path in extra}}
    return _nf02524._commit(env.repo, files, "wider hand commit")


def test_two_outside_paths_are_named_by_one_refusal_and_next_call_finishes(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _wide_commit(env, OUTSIDE2, OUTSIDE)
    before = _nf02524._observed(env)
    outside = sorted([OUTSIDE, OUTSIDE2])

    result = _nf02524._accept(env, hand_promotion=_payload(sha))

    _refused(env, before, result, f"{OUTSIDE_ERROR}:{outside[0]}")
    assert result["outside_paths"] == outside
    assert result["touched_paths"] == sorted([TARGET, *outside])
    assert result["next_call"] == {"allowed_writes_amendment": outside}

    finished = _nf02524._accept(
        env, hand_promotion=_payload(sha, **result["next_call"])
    )
    assert finished["ok"] is True, finished
    record = finished["hand_promotion"]
    assert record["allowed_writes_amendment"] == outside
    receipt = finished["accepted_outcome_receipt"]
    assert set(receipt["hand_promotion"]) == {"commit_sha", "reason", "actor", "commit_paths"}
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")
    assert set(outside) <= set(card["allowed_writes"])
    assert card["allowed_writes_amendments"][-1]["paths"] == outside


def test_refused_finalize_leaves_allowed_writes_as_they_were(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _wide_commit(env, OUTSIDE)
    before = _nf02524._observed(env)
    payload = _payload(sha, allowed_writes_amendment=[OUTSIDE])

    with monkeypatch.context() as patched:
        patched.setattr(
            task_engine, "_validate_accepted_outcome_receipt", lambda *_a, **_k: (None, "receipt_refused")
        )
        result = _nf02524._accept(env, hand_promotion=payload)

    _refused(env, before, result, "hand_promotion_finalize_failed:receipt_refused")
    card = task_store.get_task(env.repo, TASK_ID)
    assert card["allowed_writes"] == [TARGET]
    assert "allowed_writes_amendments" not in card

    assert _nf02524._accept(env, hand_promotion=payload)["ok"] is True


def test_amendment_admits_only_the_named_paths(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _wide_commit(env, OUTSIDE2, OUTSIDE)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, allowed_writes_amendment=[OUTSIDE]))

    _refused(env, before, result, f"{OUTSIDE_ERROR}:{OUTSIDE2}")
    assert result["outside_paths"] == [OUTSIDE2]
    # The whole amendment to send back: the path already named plus the missing one.
    assert result["next_call"] == {"allowed_writes_amendment": sorted([OUTSIDE, OUTSIDE2])}


def test_amended_path_the_commit_did_not_change_is_refused(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _nf03275._hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, allowed_writes_amendment=[OUTSIDE]))

    _refused(env, before, result, f"allowed_writes_amendment_path_untouched:{OUTSIDE}")
    assert result["untouched_amendment_paths"] == [OUTSIDE]
    assert result["touched_paths"] == [TARGET]
    assert result["next_call"] == {"allowed_writes_amendment": ["<path>"]}


@pytest.mark.parametrize(
    "amendment", [["src/demo/*.py"], [".aiworkhub/config/x.json"], ["../escape.py"], [""], []]
)
def test_glob_reserved_or_malformed_amendment_is_refused(tmp_path, monkeypatch, amendment):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _wide_commit(env, OUTSIDE)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, allowed_writes_amendment=amendment))

    assert result["ok"] is False and result["error"]
    assert _nf02524._observed(env) == before
    assert task_store.get_task(env.repo, TASK_ID)["allowed_writes"] == [TARGET]


def test_amendment_never_bypasses_the_protected_path_gate(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _wide_commit(env, OUTSIDE)
    monkeypatch.setattr(protected_paths_gate, "load_protected_patterns", lambda _repo: [OUTSIDE])
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, allowed_writes_amendment=[OUTSIDE]))

    _refused(env, before, result, f"protected_path_requires_literal_allowed_writes:{OUTSIDE}")
    assert task_store.get_task(env.repo, TASK_ID)["allowed_writes"] == [TARGET]


def test_amendment_and_fix_path_in_one_call(tmp_path, monkeypatch):
    env = _nf03275._env(tmp_path, monkeypatch, path=UNTOUCHED)
    sha = _wide_commit(env, OUTSIDE)

    result = _nf02524._accept(
        env,
        hand_promotion=_payload(
            sha, finding_ids=[f"{FINDING_ID}@{OUTSIDE}"], allowed_writes_amendment=[OUTSIDE]
        ),
    )

    assert result["ok"] is True, result
    assert result["hand_promotion"]["finding_fix_paths"] == {FINDING_ID: OUTSIDE}
    assert result["hand_promotion"]["allowed_writes_amendment"] == [OUTSIDE]


@pytest.mark.parametrize("amendment", [[], "src/a.py", [7], [""], ["a"] * 51, ["x" * 301], None])
def test_malformed_amendment_is_refused_before_any_read(amendment):
    refusal = process_launcher_acceptance.hand_promotion_payload_refusal(
        {"commit_sha": "a" * 40, "reason": REASON, "allowed_writes_amendment": amendment}, None
    )

    assert refusal == "hand_promotion_invalid:allowed_writes_amendment"
    assert "allowed_writes_amendment" in process_launcher_acceptance.HAND_PROMOTION_KEYS


# ---------------------------------------------------------------------------
# bounds, and the old forms
# ---------------------------------------------------------------------------
def test_refusal_lists_are_bounded_to_32_with_the_number_left_out(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    extra = [f"src/demo/gen/f{index:02d}.py" for index in range(40)]
    sha = _wide_commit(env, *extra)
    before = _nf02524._observed(env)
    limit = process_launcher_acceptance.HAND_PROMOTION_LIST_MAX
    assert limit == 32

    result = _nf02524._accept(env, hand_promotion=_payload(sha))

    _refused(env, before, result, f"{OUTSIDE_ERROR}:{extra[0]}")
    assert result["outside_paths"] == extra[:limit]
    assert result["outside_paths_omitted"] == 8
    assert len(result["touched_paths"]) == limit
    assert result["touched_paths_omitted"] == 41 - limit
    assert result["next_call"]["allowed_writes_amendment"] == extra[:limit]
    assert result["next_call"]["allowed_writes_amendment_omitted"] == 8


def test_calls_without_the_new_forms_record_exactly_as_before(tmp_path, monkeypatch):
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _nf03275._hand_commit(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha))

    assert result["ok"] is True, result
    assert set(result["hand_promotion"]) == {"commit_sha", "reason", "actor", "commit_paths"}
    assert "allowed_writes_amendment" not in result


def test_plain_untouched_finding_refusal_keeps_its_error_and_adds_the_lists(tmp_path, monkeypatch):
    env = _nf03275._env(tmp_path, monkeypatch, path=UNTOUCHED)
    sha = _nf03275._hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    _refused(env, before, result, f"{NOT_TOUCHED}:{FINDING_ID}")
    assert result["error"] == f"{NOT_TOUCHED}:{FINDING_ID}"
    assert result["next_call"] == {"finding_ids": [f"{FINDING_ID}@<path>"]}
