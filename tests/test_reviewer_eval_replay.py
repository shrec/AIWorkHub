"""Reviewer eval phase 2 (NF-2026-02715): replay, cost, resume, margin, verdict, judge.

Every reviewer here is a deterministic fake runner: no test launches a provider.
"""

import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path

import pytest

from aiworkhub import quality_reviewer, reviewer_eval
from aiworkhub import reviewer_eval_replay as rr

ONE = ("correctness",)
TWO = ("correctness", "security")


def _hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bug(case_id, path="src/a.py", span=(10, 12)):
    return {
        "case_id": case_id,
        "kind": "bug",
        "task_id": f"T-{case_id}",
        "request_id": f"req-{case_id}",
        "receipt": {
            "receipt_id": "sha256:" + _hex(case_id),
            "base_oid": "a" * 40,
            "claim_epoch": 1,
            "changed_path_hashes": {path: _hex(path + case_id)},
        },
        "defect_ranges": {path: [list(span)]},
    }


def _control(task_id, path="src/c.py"):
    return {
        "case_id": f"control:{task_id}",
        "kind": "control",
        "task_id": task_id,
        "request_id": f"req-{task_id}",
        "receipt": {"receipt_id": "sha256:" + _hex(task_id), "changed_path_hashes": {path: _hex(task_id)}},
    }


def _issue(path, line, severity="high"):
    return {
        "severity": severity,
        "actionable": True,
        "evidence_reference": {"kind": "source", "path": path, "line_start": line, "line_end": line},
    }


class FakeReviewer:
    """Deterministic, thread-safe stand-in for the reviewer launch path."""

    def __init__(self, answer, *, fail_on=None, raise_type=RuntimeError, cost=0.25):
        self.answer = answer
        self.fail_on = fail_on
        self.raise_type = raise_type
        self.cost = cost
        self.calls = []
        self.requests = []
        self._lock = threading.Lock()

    def __call__(self, request):
        with self._lock:
            self.calls.append((request["case_id"], request["lens"], request["replicate"]))
            self.requests.append(request)
            count = len(self.calls)
        if self.fail_on is not None and count == self.fail_on:
            raise self.raise_type("provider went away")
        return {"findings": self.answer(request), "cost_usd": self.cost}


class FakeJudge:
    def __init__(self, verdicts):
        self.verdicts = verdicts
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, request):
        with self._lock:
            self.calls.append(request["case_id"])
        return {"verdict": self.verdicts[request["case_id"]]}


@pytest.fixture
def ws(tmp_path):
    return rr.Workspace.at(tmp_path / "replay")


def _plain(report):
    return {key: value for key, value in report.items() if key != "invocation"}


def _rows(report):
    return {row["case_id"]: row for row in report["cases"]}


# ---------------------------------------------------------------------------
# 1. Replay + phase-1 matcher, hand-computed
# ---------------------------------------------------------------------------


def test_replay_scores_bug_and_control_through_the_phase1_matcher(ws):
    def answer(request):
        table = {
            ("NF-1", "correctness"): [_issue("src/a.py", 11)],  # blocking on the defect
            ("NF-1", "security"): [],
            ("NF-2", "correctness"): [_issue("src/b.py", 40)],  # blocking, 35 lines off
            ("NF-2", "security"): [_issue("src/b.py", 6, "low")],  # nit inside the window
            ("control:CTRL-1", "correctness"): [_issue("src/c.py", 1)],
            ("control:CTRL-1", "security"): [],
        }
        return table[(request["case_id"], request["lens"])]

    cases = [_bug("NF-1"), _bug("NF-2", path="src/b.py", span=(5, 5)), _control("CTRL-1")]
    runner = FakeReviewer(answer)
    report = rr.run_replay(cases, workspace=ws, run_id="base", runner=runner, lenses=TWO, max_workers=1)

    assert report["status"] == rr.RUN_COMPLETE
    rows = _rows(report)
    assert (rows["NF-1"]["outcome"], rows["NF-1"]["by_lens"]) == (
        "caught", {"correctness": "caught", "security": "missed"},
    )
    assert (rows["NF-2"]["outcome"], rows["NF-2"]["by_lens"]) == (
        "raised_as_nit", {"correctness": "wrong_location", "security": "raised_as_nit"},
    )
    assert (rows["control:CTRL-1"]["outcome"], rows["control:CTRL-1"]["by_lens"]) == (
        "noisy", {"correctness": "noisy", "security": "quiet"},
    )
    recall, noise = report["recall"]["overall"], report["noise"]["overall"]
    assert (recall["numerator"], recall["denominator"]) == (1, 2)
    assert (noise["numerator"], noise["denominator"]) == (1, 1)
    assert report["recall"]["by_lens"]["security"]["numerator"] == 0
    assert len(runner.calls) == 6
    assert report["spend_usd"] == pytest.approx(1.5)

    # The packet is the rebuilt, sealed lens packet for the accepted receipt.
    request = next(r for r in runner.requests if (r["case_id"], r["lens"]) == ("NF-1", "security"))
    packet = request["packet"]
    assert packet["target"]["task_id"] == "T-NF-1"
    assert packet["target"]["request_id"] == "req-NF-1"
    assert [row["path"] for row in packet["candidate"]["changed_paths"]] == ["src/a.py"]
    body = {key: value for key, value in packet.items() if key != "packet_sha256"}
    assert quality_reviewer._canonical_digest(body) == packet["packet_sha256"]
    assert "Review lens: security." in request["prompt"]
    assert quality_reviewer.default_lens_instruction("security") in request["prompt"]


def test_the_lens_instruction_seam_is_byte_identical_by_default_and_carries_a_change():
    case = _bug("NF-9")
    packet = rr.build_case_packet(case, texts=rr.default_texts())
    for lens in sorted(quality_reviewer.REVIEWER_LENSES):
        lens_packet = quality_reviewer.build_lens_packet(packet, lens=lens)
        default = quality_reviewer.build_review_prompt(lens_packet, lens=lens)
        explicit = quality_reviewer.build_review_prompt(
            lens_packet, lens=lens, lens_instruction=quality_reviewer.default_lens_instruction(lens)
        )
        assert default == explicit
        changed = quality_reviewer.build_review_prompt(lens_packet, lens=lens, lens_instruction="FOCUS-ON-XYZ.\n")
        assert "FOCUS-ON-XYZ." in changed and "FOCUS-ON-XYZ." not in default


def test_a_tuned_lens_instruction_and_rule_text_reach_the_reviewer(ws):
    runner = FakeReviewer(lambda request: [])
    cases = [_bug("NF-1")]
    rr.run_replay(cases, workspace=ws, run_id="base", runner=runner, lenses=ONE, max_workers=1)
    tuned = rr.merge_texts(rr.default_texts(), {"lens_instructions": {"correctness": "HUNT-OFF-BY-ONE.\n"}})
    report = rr.run_replay(
        cases, workspace=ws, run_id="tune", runner=runner, lenses=ONE, texts=tuned, against="base",
        max_workers=1,
    )
    assert report["change"] == {"kind": "lens_instruction", "key": "correctness"}
    assert "HUNT-OFF-BY-ONE." in runner.requests[-1]["prompt"]

    ruled = rr.merge_texts(rr.default_texts(), {"development_rules": {"fail_closed_default": "RULE-TEXT-Q"}})
    rr.run_replay(cases, workspace=ws, run_id="rule", runner=runner, lenses=ONE, texts=ruled, against="base",
                  max_workers=1)
    packet = runner.requests[-1]["packet"]
    assert packet["development_rules"]["rules"] == [{"id": "fail_closed_default", "text": "RULE-TEXT-Q"}]


# ---------------------------------------------------------------------------
# 2. Cost: deterministic sample, max-cost refusal, ledger
# ---------------------------------------------------------------------------


def test_sample_is_the_case_id_hash_order_and_stable(ws):
    cases = [_bug(f"NF-{index}") for index in range(10)]
    first = rr.plan_replay(cases, workspace=ws, sample=3)
    second = rr.plan_replay(list(reversed(cases)), workspace=ws, sample=3)
    expected = sorted(sorted((c["case_id"] for c in cases), key=_hex)[:3])
    assert first["selected"] == second["selected"] == expected


def test_max_cost_below_the_lowest_estimate_refuses_before_any_runner_call(ws):
    cases = [_bug(f"NF-{index}") for index in range(10)]
    runner = FakeReviewer(lambda request: [])
    with pytest.raises(rr.ReplayError) as refused:
        rr.run_replay(cases, workspace=ws, run_id="r1", runner=runner, sample=3, lenses=ONE,
                      max_cost=0.5, unit_costs=[0.9, 0.2])
    assert refused.value.reason == "cost_limit_below_lowest_estimate"
    assert "lowest=0.600000" in refused.value.detail
    with pytest.raises(rr.ReplayError) as unknown:
        rr.run_replay(cases, workspace=ws, run_id="r1", runner=runner, sample=3, lenses=ONE,
                      max_cost=5.0, unit_costs=[])
    assert unknown.value.reason == "cost_estimate_unavailable"
    with pytest.raises(rr.ReplayError) as unconfigured:
        rr.run_replay(cases, workspace=ws, run_id="r1", runner=None, lenses=ONE)
    assert unconfigured.value.reason == "reviewer_runner_unconfigured"
    assert runner.calls == []
    assert not (ws.runs / "r1.json").exists()
    plan = rr.plan_replay(cases, workspace=ws, sample=3, lenses=ONE, max_cost=0.5, unit_costs=[0.2])
    assert plan["refusal"]["reason"] == "cost_limit_below_lowest_estimate"


def test_spend_stops_a_run_at_the_limit_and_it_stays_partial(ws):
    cases = [_bug(f"NF-{index}") for index in range(3)]
    runner = FakeReviewer(lambda request: [])
    report = rr.run_replay(cases, workspace=ws, run_id="r", runner=runner, lenses=ONE,
                           max_cost=0.6, unit_costs=[0.2], max_workers=1)
    assert report["status"] == rr.RUN_PARTIAL
    assert report["reason"].startswith("cost_limit_reached")
    assert len(runner.calls) == 2


def test_lowest_unit_cost_is_read_from_the_task_cost_ledger(tmp_path, monkeypatch):
    # The ledger's own two tables, without a git repository: the query and the
    # per-reviewer-task aggregation are what is under test here.
    db_path = tmp_path / "ledger.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE tasks(task_id TEXT PRIMARY KEY, topic TEXT)")
        conn.execute(
            "CREATE TABLE task_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, "
            "event TEXT, payload_json TEXT)"
        )
        conn.executemany(
            "INSERT INTO tasks(task_id, topic) VALUES (?, ?)",
            [("QR-1", "quality_review"), ("QR-2", "quality_review"), ("W-1", "code")],
        )
        conn.executemany(
            "INSERT INTO task_events(task_id, event, payload_json) VALUES (?, ?, ?)",
            [("QR-1", "usage_record", json.dumps({"cost_usd": 0.4})),
             ("QR-2", "usage_record", json.dumps({"cost_usd": 0.1})),
             ("QR-2", "usage_record", json.dumps({"cost_usd": 0.2})),
             ("QR-2", "accept_review", json.dumps({"cost_usd": 9.0})),
             ("W-1", "usage_record", json.dumps({"cost_usd": 0.05})),
             ("W-2", "usage_record", json.dumps({"cost_usd": 0.07, "topic": "quality_review"}))],
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(rr.task_store, "canonical_db_path", lambda root: db_path)
    monkeypatch.setattr(rr.task_store, "_connect", lambda path, readonly: sqlite3.connect(str(path)))
    assert rr.ledger_unit_costs(tmp_path) == pytest.approx([0.07, 0.3, 0.4])
    assert rr.cost_gate(3, rr.ledger_unit_costs(tmp_path), None)["lowest_estimate_usd"] == pytest.approx(0.21)


# ---------------------------------------------------------------------------
# 3. Partial runs: never compared, --continue reruns only unfinished cases
# ---------------------------------------------------------------------------


def test_an_interrupted_run_is_partial_refused_by_compare_and_continued(ws):
    cases = [_bug(f"NF-{index}") for index in range(5)]
    failing = FakeReviewer(lambda request: [], fail_on=3)
    report = rr.run_replay(cases, workspace=ws, run_id="p", runner=failing, lenses=ONE, max_workers=1)
    assert report["status"] == rr.RUN_PARTIAL
    assert report["reason"].startswith("case_failed:")
    assert report["finished"] == 2

    with pytest.raises(rr.ReplayError) as refused:
        rr.compare_runs(ws, baseline="p", replicate="q", candidate="c")
    assert refused.value.reason == "run_not_comparable"

    healthy = FakeReviewer(lambda request: [])
    resumed = rr.run_replay(cases, workspace=ws, run_id="p", runner=healthy, resume=True, max_workers=1)
    assert resumed["status"] == rr.RUN_COMPLETE
    done_first = {case_id for case_id, _lens, _rep in failing.calls[:2]}
    assert len(healthy.calls) == 3
    assert {case_id for case_id, _lens, _rep in healthy.calls} == {c["case_id"] for c in cases} - done_first
    with pytest.raises(rr.ReplayError) as again:
        rr.run_replay(cases, workspace=ws, run_id="p", runner=healthy, resume=True)
    assert again.value.reason == "run_already_complete"


def test_a_keyboard_interrupt_leaves_the_run_partial(ws):
    cases = [_bug(f"NF-{index}") for index in range(3)]
    runner = FakeReviewer(lambda request: [], fail_on=2, raise_type=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        rr.run_replay(cases, workspace=ws, run_id="k", runner=runner, lenses=ONE, max_workers=1)
    state = rr.load_run(ws, "k")
    assert state["status"] == rr.RUN_PARTIAL
    assert state["reason"] == "interrupted:KeyboardInterrupt"
    assert len(state["results"]) == 1


def test_finished_cases_are_reused_by_digest_in_a_new_run(ws):
    cases = [_bug(f"NF-{index}") for index in range(4)]
    runner = FakeReviewer(lambda request: [])
    rr.run_replay(cases, workspace=ws, run_id="a", runner=runner, lenses=ONE, max_workers=1)
    again = rr.run_replay(cases, workspace=ws, run_id="b", runner=runner, lenses=ONE, max_workers=1)
    assert len(runner.calls) == 4
    assert (again["invocation"]["hits"], again["invocation"]["misses"]) == (4, 0)
    with pytest.raises(rr.ReplayError) as exists:
        rr.run_replay(cases, workspace=ws, run_id="b", runner=runner, lenses=ONE)
    assert exists.value.reason == "run_exists"


# ---------------------------------------------------------------------------
# 4. Held-out test split
# ---------------------------------------------------------------------------


def test_from_twenty_bug_cases_a_hash_third_is_held_out_as_totals_only(ws):
    cases = [_bug(f"NF-{index:02d}") for index in range(21)] + [_control("CTRL-1")]
    held = rr.holdout_ids(cases)
    bug_ids = sorted(c["case_id"] for c in cases if c["kind"] == "bug")
    assert held == sorted(sorted(bug_ids, key=lambda case_id: _hex("holdout:" + case_id))[:7])
    assert rr.holdout_ids(list(reversed(cases))) == held
    assert rr.holdout_ids(cases[:19] + cases[21:]) == []

    runner = FakeReviewer(lambda request: [_issue("src/a.py", 11)] if request["kind"] == "bug" else [])
    report = rr.run_replay(cases, workspace=ws, run_id="h", runner=runner, lenses=ONE, max_workers=2)
    assert report["test_split"] == {"minimum_bug_cases": 20, "held_out": 7, "scored": 7, "caught": 7}
    listed = set(_rows(report))
    assert not listed & set(held)
    assert len(listed) == 15  # 14 train bug cases + 1 control
    assert report["recall"]["overall"]["denominator"] == 14


# ---------------------------------------------------------------------------
# 5. Chance margin and the four verdict rules
# ---------------------------------------------------------------------------


def test_verdict_rule_loss_takes_back():
    margin = {"recall": 0.1, "noise": 0.05, "test_caught": 1}
    assert rr.decide({"recall": -0.3, "noise": 0.0, "test_caught": 0}, margin) == (rr.VERDICT_TAKE_BACK, "loss")
    assert rr.decide({"recall": 0.5, "noise": 0.2, "test_caught": 0}, margin) == (rr.VERDICT_TAKE_BACK, "loss")


def test_verdict_rule_test_total_drop_is_not_yet():
    margin = {"recall": 0.1, "noise": 0.0, "test_caught": 1}
    assert rr.decide({"recall": 0.5, "noise": 0.0, "test_caught": -2}, margin) == (
        rr.VERDICT_NOT_YET, "test_total_drop",
    )


def test_verdict_rule_gain_within_chance_is_not_yet():
    margin = {"recall": 0.2, "noise": 0.1, "test_caught": None}
    assert rr.decide({"recall": 0.1, "noise": -0.05, "test_caught": None}, margin) == (
        rr.VERDICT_NOT_YET, "within_chance",
    )


def test_verdict_rule_gain_beyond_chance_keeps():
    margin = {"recall": 0.1, "noise": None, "test_caught": None}
    assert rr.decide({"recall": 0.3, "noise": None, "test_caught": None}, margin) == (
        rr.VERDICT_KEEP, "gain_beyond_chance",
    )


def test_two_unchanged_runs_give_the_margin_and_compare_follows_the_rules(ws):
    cases = [_bug(f"NF-{index}") for index in range(6)]

    def answer(request):
        index = int(request["case_id"].split("-")[1])
        if "SLEEP." in request["prompt"]:
            caught = set()
        elif "HUNT." in request["prompt"]:
            caught = {0, 1, 2, 3, 4}
        else:
            caught = {0, 1, 2} if request["replicate"] == 1 else {0, 1}
        return [_issue("src/a.py", 11)] if index in caught else []

    runner = FakeReviewer(answer)
    rr.run_replay(cases, workspace=ws, run_id="base", runner=runner, lenses=ONE, max_workers=1)
    rr.run_replay(cases, workspace=ws, run_id="rep", runner=runner, lenses=ONE, replicate=1, max_workers=1)
    # Both unchanged runs really ran: a shared digest would make the margin 0.
    assert sorted(rep for _case, _lens, rep in runner.calls) == [0] * 6 + [1] * 6

    for run_id, text in (("hunt", "HUNT.\n"), ("sleep", "SLEEP.\n")):
        texts = rr.merge_texts(rr.default_texts(), {"lens_instructions": {"correctness": text}})
        rr.run_replay(cases, workspace=ws, run_id=run_id, runner=runner, lenses=ONE, texts=texts,
                      against="base", max_workers=1)

    keep = rr.compare_runs(ws, baseline="base", replicate="rep", candidate="hunt")
    assert keep["margin"]["recall"] == pytest.approx(1 / 6, abs=1e-5)
    assert keep["delta"]["recall"] == pytest.approx(0.5, abs=1e-5)
    assert (keep["verdict"], keep["rule"]) == (rr.VERDICT_KEEP, "gain_beyond_chance")
    assert keep["change"] == {"kind": "lens_instruction", "key": "correctness"}
    back = rr.compare_runs(ws, baseline="base", replicate="rep", candidate="sleep")
    assert (back["verdict"], back["rule"]) == (rr.VERDICT_TAKE_BACK, "loss")
    with pytest.raises(rr.ReplayError) as same:
        rr.compare_runs(ws, baseline="base", replicate="hunt", candidate="sleep")
    assert same.value.reason == "replicate_changed_texts"


# ---------------------------------------------------------------------------
# 6. A tuning run changes exactly one text
# ---------------------------------------------------------------------------


def test_a_tuning_run_changing_more_than_one_text_is_refused(ws):
    cases = [_bug("NF-1")]
    runner = FakeReviewer(lambda request: [])
    rr.run_replay(cases, workspace=ws, run_id="base", runner=runner, lenses=ONE, max_workers=1)
    two = rr.merge_texts(
        rr.default_texts(),
        {"lens_instructions": {"correctness": "A.\n"}, "development_rules": {"coding_baseline": "B"}},
    )
    with pytest.raises(rr.ReplayError) as refused:
        rr.run_replay(cases, workspace=ws, run_id="tune", runner=runner, lenses=ONE, texts=two, against="base")
    assert refused.value.reason == "tuning_change_count"
    assert refused.value.detail.startswith("2 texts changed")
    with pytest.raises(rr.ReplayError) as none:
        rr.run_replay(cases, workspace=ws, run_id="tune", runner=runner, lenses=ONE,
                      texts=rr.default_texts(), against="base")
    assert none.value.reason == "tuning_change_count"
    assert len(runner.calls) == 1
    assert not (ws.runs / "tune.json").exists()
    with pytest.raises(rr.ReplayError) as lens:
        rr.merge_texts(rr.default_texts(), {"lens_instructions": {"style": "x"}})
    assert lens.value.reason == "texts_invalid"


def test_a_tuning_run_changing_a_lens_it_does_not_review_is_refused(ws):
    # The run would replay the baseline's cached reviews unchanged and score
    # an experiment that never ran.
    cases = [_bug("NF-1")]
    runner = FakeReviewer(lambda request: [])
    rr.run_replay(cases, workspace=ws, run_id="base", runner=runner, lenses=ONE, max_workers=1)
    other = rr.merge_texts(rr.default_texts(), {"lens_instructions": {"security": "Hunt harder.\n"}})
    with pytest.raises(rr.ReplayError) as refused:
        rr.run_replay(cases, workspace=ws, run_id="tune", runner=runner, lenses=ONE, texts=other, against="base")
    assert refused.value.reason == "tuning_change_not_reviewed"
    assert len(runner.calls) == 1
    assert not (ws.runs / "tune.json").exists()


def test_an_interrupted_parallel_chunk_keeps_the_reviews_already_paid_for(ws):
    cases = [_bug("NF-1"), _bug("NF-2")]
    runner = FakeReviewer(lambda request: [], fail_on=1, raise_type=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        rr.run_replay(cases, workspace=ws, run_id="cut", runner=runner, lenses=ONE, max_workers=2)
    state = rr.load_run(ws, "cut")
    assert (state["status"], state["reason"]) == (rr.RUN_PARTIAL, "interrupted:KeyboardInterrupt")
    assert len(state["results"]) == 1
    assert state["spend_usd"] == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# 7. Judge: only the ambiguous cases, verdicts reused by digest
# ---------------------------------------------------------------------------


def test_the_judge_sees_only_wrong_location_or_missed_on_a_defective_file(ws):
    cases = [_bug("B1"), _bug("B2"), _bug("B3"), _bug("B4"), _control("CTRL-1")]
    answers = {
        "B1": [_issue("src/other.py", 3)],  # wrong_location
        "B2": [_issue("src/a.py", 100, "low")],  # missed, but on the defective file
        "B3": [_issue("src/a.py", 11)],  # caught
        "B4": [],  # missed, nothing on the defective file
        "control:CTRL-1": [_issue("src/c.py", 1)],
    }
    runner = FakeReviewer(lambda request: answers[request["case_id"]])
    judge = FakeJudge({"B1": "caught", "B2": "not_caught"})
    first = rr.run_replay(cases, workspace=ws, run_id="j1", runner=runner, lenses=ONE, judge=judge, max_workers=1)
    assert sorted(judge.calls) == ["B1", "B2"]
    rows = _rows(first)
    assert (rows["B1"]["outcome"], rows["B2"]["outcome"]) == ("wrong_location", "missed")
    assert rows["B3"]["judge_verdict"] is None and rows["B4"]["judge_verdict"] is None
    assert first["judge"]["judged"] == 2 and first["judge"]["judged_caught"] == 1
    assert first["judge"]["recall_with_judge"]["numerator"] == 2

    second = rr.run_replay(cases, workspace=ws, run_id="j2", runner=runner, lenses=ONE, judge=judge, max_workers=1)
    assert sorted(judge.calls) == ["B1", "B2"]
    assert len(runner.calls) == 5
    assert (second["invocation"]["judge_hits"], second["invocation"]["judge_calls"]) == (2, 0)
    assert _rows(second)["B1"]["judge_verdict"] == "caught"

    off = rr.run_replay(cases, workspace=ws, run_id="j3", runner=runner, lenses=ONE, max_workers=1)
    assert all(row["judge_verdict"] is None for row in off["cases"])


def test_a_runner_outside_the_package_is_refused_before_any_import():
    for spec in ("os:system", "subprocess:run", "aiworkhubx.evil:run"):
        with pytest.raises(rr.ReplayError) as refused:
            rr._import_callable(spec, "runner")
        assert refused.value.reason == "runner_outside_package"
    with pytest.raises(rr.ReplayError) as shape:
        rr._import_callable("aiworkhub.reviewer_eval_replay", "judge")
    assert shape.value.reason == "judge_unresolvable"
    assert rr._import_callable(None, "runner") is None
    assert rr._import_callable("aiworkhub.reviewer_eval_replay:decide", "judge") is rr.decide


# ---------------------------------------------------------------------------
# 9. Parallel == sequential; repository-agnostic source
# ---------------------------------------------------------------------------


def test_parallel_and_sequential_runs_give_identical_results(tmp_path):
    cases = [_bug(f"NF-{index:02d}") for index in range(22)] + [_control(f"C-{i}") for i in range(4)]

    def answer(request):
        if _hex(request["case_id"] + request["lens"])[0] in "0123456":
            return [_issue("src/a.py", 11)]
        return [_issue("src/z.py", 2, "medium")]

    reports = []
    for workers, name in ((1, "seq"), (4, "par")):
        workspace = rr.Workspace.at(tmp_path / name)
        runner = FakeReviewer(answer)
        reports.append(rr.run_replay(cases, workspace=workspace, run_id="r", runner=runner, lenses=TWO,
                                     max_workers=workers))
        assert len(runner.calls) == len(cases) * 2
    assert reports[1]["invocation"]["workers"] == 4
    assert _plain(reports[0]) == _plain(reports[1])
    assert json.loads((tmp_path / "seq" / "runs" / "r.json").read_text(encoding="utf-8")) == json.loads(
        (tmp_path / "par" / "runs" / "r.json").read_text(encoding="utf-8")
    )


def test_replay_module_is_repository_agnostic():
    source = Path(rr.__file__).read_text(encoding="utf-8")
    assert ".aiworkhub" not in source
    assert "AIWorkHub" not in source
    assert not re.search(r"repo_[0-9a-f]{32}", source)
    # The cache helpers are imported from phase 1, never restated.
    assert "class _CaseCache" not in source
    assert rr.reviewer_eval is reviewer_eval
