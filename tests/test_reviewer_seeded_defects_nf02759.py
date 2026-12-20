"""Seeded-defect reviewer eval (NF-2026-02759): fixtures, scoring, cost gate, models.

Every reviewer here is a deterministic stub: no test launches a provider.
"""

import json
import threading

import pytest

from aiworkhub import quality_reviewer
from aiworkhub import reviewer_eval_replay as rr
from aiworkhub import reviewer_seeded_defects as seeded

LENSES = tuple(sorted(quality_reviewer.REVIEWER_LENSES))
ONE = ("correctness",)
BUGS = [item for item in seeded.FIXTURES if item.defect_class is not None]
CONTROLS = [item for item in seeded.FIXTURES if item.defect_class is None]
BY_ID = {item.fixture_id: item for item in seeded.FIXTURES}


def _issue(path, start, end):
    return {
        "severity": "high",
        "actionable": True,
        "evidence_reference": {"kind": "source", "path": path, "line_start": start, "line_end": end},
    }


def _finds_every_defect(request):
    item = BY_ID[request["case_id"]]
    return [] if item.defect_span is None else [_issue(item.path, *item.defect_span)]


def _flags_everything(request):
    return [_issue(BY_ID[request["case_id"]].path, 1, 1)]


class Stub:
    def __init__(self, answer, *, fail=False):
        self.answer = answer
        self.fail = fail
        self.requests = []
        self._lock = threading.Lock()

    def __call__(self, request):
        with self._lock:
            self.requests.append(request)
        if self.fail:
            raise RuntimeError("provider went away")
        return {"findings": self.answer(request), "cost_usd": 0.25}


@pytest.fixture
def ws(tmp_path):
    return rr.Workspace.at(tmp_path / "replay")


def _run(ws, run_id, runner, *, model="model-a", **kwargs):
    kwargs.setdefault("max_workers", 2)
    return rr.run_seeded(workspace=ws, run_id=run_id, runner=runner, model=model, **kwargs)


def test_fixtures_cover_every_class_and_point_at_their_defect():
    assert len(BUGS) >= 8 and len(CONTROLS) >= 4
    assert {item.defect_class for item in BUGS} == set(seeded.DEFECT_CLASSES)
    assert len(BY_ID) == len(seeded.FIXTURES)
    for item in BUGS:
        start, end = item.defect_span
        lines = item.content.splitlines()
        assert 1 <= start <= end <= len(lines)
        assert item.marker in lines[start - 1], item.fixture_id
    for item in seeded.FIXTURES:
        compile(item.content, item.path, "exec")


def test_what_the_reviewer_reads_carries_the_diff_and_never_the_answer():
    telltale = (*seeded.DEFECT_CLASSES, "seed", "defect", "control")
    for case in seeded.seeded_cases():
        item = BY_ID[case["case_id"]]
        visible = " ".join((case["task_id"], case["request_id"], item.path, item.content)).lower()
        assert not [word for word in telltale if word in visible], case["case_id"]
        packet = rr.build_case_packet(case, texts=rr.default_texts())
        for lens in LENSES:
            lens_packet = quality_reviewer.build_lens_packet(packet, lens=lens)
            row = lens_packet["candidate"]["source_evidence"][0]
            assert row["diff_complete"] is True
            assert [line[1:] for line in row["excerpt"].splitlines()[1:]] == item.content.splitlines()
            prompt = quality_reviewer.build_review_prompt(lens_packet, lens=lens)
            assert lens_packet["packet_sha256"] in prompt


def test_a_stub_that_finds_every_seeded_defect_scores_full_catch_and_no_false_alarm(ws):
    runner = Stub(_finds_every_defect)
    card = _run(ws, "perfect", runner)
    assert (card["model"], card["status"], card["complete"]) == ("model-a", rr.RUN_COMPLETE, True)
    assert sorted(card["lenses"]) == list(LENSES)
    for lens in LENSES:
        row = card["lenses"][lens]
        assert (row["caught"], row["missed"], row["false_alarms"]) == (len(BUGS), 0, 0)
        assert row["catch_rate"]["rate"] == 1.0
        assert row["false_alarm_rate"]["rate"] == 0.0
    assert len(runner.requests) == len(seeded.FIXTURES) * len(LENSES)
    assert {request["model"] for request in runner.requests} == {"model-a"}


def test_a_stub_that_flags_everything_scores_false_alarms_on_the_controls(ws):
    card = _run(ws, "noisy", Stub(_flags_everything), lenses=ONE)
    row = card["lenses"]["correctness"]
    assert row["false_alarms"] == len(CONTROLS)
    assert sorted(row["false_alarm_cases"]) == sorted(item.fixture_id for item in CONTROLS)
    assert row["false_alarm_rate"]["rate"] == 1.0


def test_a_silent_stub_names_every_missed_class(ws):
    row = _run(ws, "silent", Stub(lambda request: []), lenses=ONE)["lenses"]["correctness"]
    assert (row["caught"], row["missed"], row["false_alarms"]) == (0, len(BUGS), 0)
    assert {case["defect_class"] for case in row["missed_cases"]} == set(seeded.DEFECT_CLASSES)


def test_the_cost_gate_refuses_before_any_reviewer_call(ws):
    runner = Stub(_finds_every_defect)
    with pytest.raises(rr.ReplayError) as refused:
        _run(ws, "dear", runner, lenses=ONE, max_cost=0.5, unit_costs=[0.2])
    assert refused.value.reason == "cost_limit_below_lowest_estimate"
    assert runner.requests == []
    assert not (ws.runs / "dear.json").exists()


def test_each_model_is_reviewed_and_recorded_on_its_own(ws):
    _run(ws, "a", Stub(_finds_every_defect), lenses=ONE)
    silent = Stub(lambda request: [])
    other = _run(ws, "b", silent, model="model-b", lenses=ONE)
    assert (other["invocation"]["hits"], other["invocation"]["misses"]) == (0, len(seeded.FIXTURES))
    assert other["lenses"]["correctness"]["caught"] == 0
    again = _run(ws, "a2", silent, lenses=ONE)
    assert again["invocation"]["hits"] == len(seeded.FIXTURES)
    assert again["lenses"]["correctness"]["caught"] == len(BUGS)
    for name in (None, "  "):
        with pytest.raises(rr.ReplayError) as unnamed:
            _run(ws, "c", silent, model=name)
        assert unnamed.value.reason == "model_missing"


def test_a_partial_run_has_no_rates_and_only_its_own_model_continues_it(ws):
    card = _run(ws, "p", Stub(_finds_every_defect, fail=True), lenses=ONE, max_workers=1)
    assert (card["status"], card["complete"]) == (rr.RUN_PARTIAL, False)
    assert card["lenses"]["correctness"]["catch_rate"] is None
    assert card["lenses"]["correctness"]["false_alarm_rate"] is None
    with pytest.raises(rr.ReplayError) as other:
        _run(ws, "p", Stub(_finds_every_defect), model="model-b", resume=True)
    assert other.value.reason == "model_mismatch"
    done = _run(ws, "p", Stub(_finds_every_defect), resume=True)
    assert done["complete"] is True
    assert done["lenses"]["correctness"]["catch_rate"]["rate"] == 1.0


def test_an_excluded_fixture_leaves_the_rates_unmeasured(ws, monkeypatch):
    cases = seeded.seeded_cases()
    broken = next(case for case in cases if case["kind"] == "bug")
    path = next(iter(broken["source_evidence"]))
    broken["source_evidence"][path]["candidate_sha256"] = "0" * 64
    monkeypatch.setattr(rr.reviewer_seeded_defects, "seeded_cases", lambda: cases)
    card = _run(ws, "x", Stub(_finds_every_defect), lenses=ONE)
    assert [row["case_id"] for row in card["excluded"]] == [broken["case_id"]]
    assert card["complete"] is False
    assert card["lenses"]["correctness"]["catch_rate"] is None


def test_a_reviewer_prompt_regression_is_measured_against_the_same_model_only(ws):
    def answer(request):
        return [] if "SLEEP." in request["prompt"] else _finds_every_defect(request)

    sleepy = rr.merge_texts(rr.default_texts(), {"lens_instructions": {"correctness": "SLEEP.\n"}})
    _run(ws, "base", Stub(answer), lenses=ONE)
    _run(ws, "rep", Stub(answer), lenses=ONE, replicate=1)
    _run(ws, "new", Stub(answer), lenses=ONE, texts=sleepy)
    _run(ws, "other", Stub(answer), model="model-b", lenses=ONE, texts=sleepy)
    verdict = rr.compare_runs(ws, baseline="base", replicate="rep", candidate="new")
    assert (verdict["verdict"], verdict["rule"]) == (rr.VERDICT_TAKE_BACK, "loss")
    with pytest.raises(rr.ReplayError) as mixed:
        rr.compare_runs(ws, baseline="base", replicate="rep", candidate="other")
    assert mixed.value.reason == "model_mismatch"


def test_an_edited_fixture_is_never_mixed_into_an_older_run(ws, monkeypatch):
    _run(ws, "base", Stub(_finds_every_defect), lenses=ONE)
    _run(ws, "rep", Stub(_finds_every_defect), lenses=ONE, replicate=1)
    _run(ws, "half", Stub(_finds_every_defect, fail=True), lenses=ONE, max_workers=1, replicate=2)
    cases = seeded.seeded_cases()
    cases[0]["receipt"]["receipt_id"] += "-edited"
    monkeypatch.setattr(rr.reviewer_seeded_defects, "seeded_cases", lambda: cases)
    sleepy = rr.merge_texts(rr.default_texts(), {"lens_instructions": {"correctness": "SLEEP.\n"}})
    _run(ws, "new", Stub(_finds_every_defect), lenses=ONE, texts=sleepy)
    runner = Stub(_finds_every_defect)
    with pytest.raises(rr.ReplayError) as resumed:
        _run(ws, "half", runner, resume=True)
    assert (resumed.value.reason, runner.requests) == ("corpus_changed", [])
    with pytest.raises(rr.ReplayError) as compared:
        rr.compare_runs(ws, baseline="base", replicate="rep", candidate="new")
    assert compared.value.reason == "case_set_mismatch"


def test_the_cli_seeded_mode_runs_the_fixtures_without_loading_a_corpus(ws, monkeypatch, capsys, tmp_path):
    target = type("Target", (), {"root": tmp_path})()
    monkeypatch.setattr(rr.reviewer_eval, "_resolve_target", lambda repo: target)
    monkeypatch.setattr(rr, "open_workspace", lambda target: ws)
    monkeypatch.setattr(rr, "ledger_unit_costs", lambda root: [0.2])
    monkeypatch.setattr(rr, "load_corpus", lambda *args, **kwargs: pytest.fail("seeded mode read history"))
    monkeypatch.setattr(rr, "_import_callable", lambda spec, role: Stub(_finds_every_defect) if spec else None)
    argv = ["--mode", "seeded", "--run-id", "cli", "--runner", "aiworkhub.stub:run", "--lenses", "correctness"]

    assert rr.main([*argv, "--model", "model-a"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["schema_id"], report["model"]) == (rr.SEEDED_SCHEMA_ID, "model-a")
    assert report["lenses"]["correctness"]["caught"] == len(BUGS)

    assert rr.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "model_missing"
    assert rr.main(["--mode", "baseline", "--model", "model-a"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "argument_unexpected"
