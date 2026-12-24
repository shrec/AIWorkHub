"""NF-2026-03110: the fit/held-out provenance gate for experiment run JSON."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import wall_clock_scale

from aiworkhub import fit_provenance_gate as fpg
from aiworkhub import quality_evidence as qe

SOURCE = "data/x.csv"


def _fit(ranges: list[list[Any]], *, source: str = SOURCE, c: Any = 0, v: Any = 0,
         component: Any = "scaler") -> dict[str, Any]:
    return {"component": component, "source": source, "ranges": ranges, "c": c, "v": v}


def _held(role: Any, ranges: list[list[Any]], *, source: str = SOURCE, c: Any = 0,
          v: Any = 0) -> dict[str, Any]:
    return {"role": role, "source": source, "ranges": ranges, "c": c, "v": v}


def _run(fit: list[dict[str, Any]], held: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"fit_provenance": fit, "held_out": held, **extra}


def _clean_run(**extra: Any) -> dict[str, Any]:
    return _run(
        [_fit([[0, 8000]], c=64, v=10)],
        [_held("CALIB", [[8100, 9000]], c=64, v=10), _held("TEST", [[9100, 10000]], c=64, v=10)],
        **extra,
    )


# --- check_run: touch spans -------------------------------------------------


def test_disjoint_ranges_whose_v_widening_meets_are_an_overlap() -> None:
    result = fpg.check_run(_run([_fit([[0, 100]], v=10)], [_held("TEST", [[105, 200]])]))
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert result["overlap_count"] == 1
    overlap = result["overlaps"][0]
    assert overlap["source"] == SOURCE
    assert overlap["interval"] == [105, 110]
    roles = sorted(side["role"] for side in overlap["sides"])
    assert roles == ["FIT", "TEST"]
    fit_side = next(side for side in overlap["sides"] if side["role"] == "FIT")
    assert fit_side["row"] == "fit_provenance[0]"
    assert fit_side["component"] == "scaler"
    assert fit_side["touch_span"] == [0, 110]
    test_side = next(side for side in overlap["sides"] if side["role"] == "TEST")
    assert test_side["row"] == "held_out[0]"


def test_disjoint_ranges_whose_c_widening_meets_are_an_overlap() -> None:
    result = fpg.check_run(_run([_fit([[0, 100]])], [_held("CALIB", [[105, 200]], c=10)]))
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert result["overlaps"][0]["interval"] == [95, 100]


def test_touch_spans_meeting_end_to_start_are_disjoint() -> None:
    result = fpg.check_run(
        _run([_fit([[0, 100]], v=10)], [_held("TEST", [[120, 200]], c=10)])
    )
    assert result["verdict"] == fpg.VERDICT_DISJOINT
    assert result["overlap_count"] == 0


def test_equal_ranges_on_different_sources_are_disjoint() -> None:
    result = fpg.check_run(
        _run([_fit([[0, 100]], source="data/a.csv")], [_held("TEST", [[0, 100]], source="data/b.csv")])
    )
    assert result["verdict"] == fpg.VERDICT_DISJOINT


def test_source_spelling_is_normalized_before_comparison() -> None:
    result = fpg.check_run(
        _run([_fit([[0, 100]], source=" data\\x.csv ")], [_held("TEST", [[50, 60]], source="./data/x.csv")])
    )
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert result["overlaps"][0]["source"] == "data/x.csv"


def test_calib_test_overlap_is_refused_but_same_role_overlap_is_not() -> None:
    same_role = _run(
        [_fit([[0, 100]]), _fit([[50, 150]], component="model")],
        [_held("CALIB", [[200, 300]]), _held("CALIB", [[250, 350]]), _held("TEST", [[400, 500]])],
    )
    assert fpg.check_run(same_role)["verdict"] == fpg.VERDICT_DISJOINT
    crossed = _run([_fit([[0, 100]])], [_held("CALIB", [[200, 300]]), _held("TEST", [[290, 400]])])
    result = fpg.check_run(crossed)
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert sorted(side["role"] for side in result["overlaps"][0]["sides"]) == ["CALIB", "TEST"]
    assert result["overlaps"][0]["interval"] == [290, 300]


def test_clean_run_is_disjoint() -> None:
    result = fpg.check_run(_clean_run())
    assert result["verdict"] == fpg.VERDICT_DISJOINT
    assert result["unproven"] == []
    assert result["span_count"] == 3


def test_top_level_array_checks_each_run_alone() -> None:
    first = _run([_fit([[0, 100]])], [_held("TEST", [[200, 300]])])
    second = _run([_fit([[200, 300]])], [_held("TEST", [[0, 100]])])
    assert fpg.check_run([first, second])["verdict"] == fpg.VERDICT_DISJOINT
    bad = _run([_fit([[0, 100]])], [_held("TEST", [[50, 300]])])
    result = fpg.check_run([first, bad])
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert result["overlaps"][0]["sides"][0]["row"].startswith("[1].")


# --- check_run: unproven ------------------------------------------------------


def _without(row: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != key}


UNPROVEN_CASES: dict[str, Any] = {
    "component_missing": _run([_without(_fit([[0, 10]]), "component")], [_held("TEST", [[20, 30]])]),
    "component_empty": _run([_fit([[0, 10]], component=" ")], [_held("TEST", [[20, 30]])]),
    "source_missing": _run([_without(_fit([[0, 10]]), "source")], [_held("TEST", [[20, 30]])]),
    "source_empty": _run([_fit([[0, 10]], source="")], [_held("TEST", [[20, 30]])]),
    "ranges_missing": _run([_without(_fit([[0, 10]]), "ranges")], [_held("TEST", [[20, 30]])]),
    "ranges_empty": _run([_fit([])], [_held("TEST", [[20, 30]])]),
    "c_missing": _run([_without(_fit([[0, 10]]), "c")], [_held("TEST", [[20, 30]])]),
    "v_missing": _run([_fit([[0, 10]])], [_without(_held("TEST", [[20, 30]]), "v")]),
    "c_empty": _run([_fit([[0, 10]], c="")], [_held("TEST", [[20, 30]])]),
    "role_other": _run([_fit([[0, 10]])], [_held("VALID", [[20, 30]])]),
    "role_lowercase": _run([_fit([[0, 10]])], [_held("test", [[20, 30]])]),
    "nan_bound": _run([_fit([[float("nan"), 10]])], [_held("TEST", [[20, 30]])]),
    "inf_bound": _run([_fit([[0, float("inf")]])], [_held("TEST", [[20, 30]])]),
    "bool_c": _run([_fit([[0, 10]], c=True)], [_held("TEST", [[20, 30]])]),
    "string_v": _run([_fit([[0, 10]], v="10")], [_held("TEST", [[20, 30]])]),
    "string_bound": _run([_fit([["0", 10]])], [_held("TEST", [[20, 30]])]),
    "start_equals_end": _run([_fit([[10, 10]])], [_held("TEST", [[20, 30]])]),
    "start_after_end": _run([_fit([[11, 10]])], [_held("TEST", [[20, 30]])]),
    "negative_c": _run([_fit([[0, 10]], c=-1)], [_held("TEST", [[20, 30]])]),
    "negative_v": _run([_fit([[0, 10]])], [_held("TEST", [[20, 30]], v=-2)]),
    "range_not_pair": _run([_fit([[0, 10, 20]])], [_held("TEST", [[20, 30]])]),
    "range_not_list": _run([_fit([5])], [_held("TEST", [[20, 30]])]),
    "row_not_object": _run(["scaler"], [_held("TEST", [[20, 30]])]),
    "fit_absent": {"held_out": [_held("TEST", [[20, 30]])]},
    "fit_empty": _run([], [_held("TEST", [[20, 30]])]),
    "fit_not_list": {"fit_provenance": {"a": 1}, "held_out": [_held("TEST", [[20, 30]])]},
    "held_absent": {"fit_provenance": [_fit([[0, 10]])]},
    "held_empty": _run([_fit([[0, 10]])], []),
    "neither_key": {"metrics": {"auc": 0.9}},
    "empty_array": [],
    "array_of_non_objects": [1, "x"],
}


@pytest.mark.parametrize("case", sorted(UNPROVEN_CASES))
def test_unknown_or_malformed_provenance_is_unproven(case: str) -> None:
    result = fpg.check_run(UNPROVEN_CASES[case])
    assert result["verdict"] == fpg.VERDICT_UNPROVEN, (case, result)
    assert result["unproven_count"] >= 1
    assert result["unproven"]


@pytest.mark.parametrize(
    "payload",
    [
        None, 0, 1.5, "text", True, [], [None], [[]], {}, {"fit_provenance": None},
        {"fit_provenance": "x", "held_out": 3}, {"fit_provenance": [None], "held_out": [[]]},
        {"fit_provenance": [{"ranges": [[10**400, 10**401]], "c": 1.5, "v": 0,
                             "source": "s", "component": "k"}],
         "held_out": [_held("TEST", [[0, 1]], source="s")]},
        {"fit_provenance": [{"ranges": [[1e308, 1.5e308]], "c": 0, "v": 1e308,
                             "source": "s", "component": "k"}],
         "held_out": [_held("TEST", [[0, 1]], source="s")]},
        {"fit_provenance": [{"ranges": {"a": 1}, "c": [], "v": {}, "source": 3}]},
    ],
)
def test_check_run_never_raises_and_never_calls_garbage_disjoint(payload: Any) -> None:
    result = fpg.check_run(payload)
    assert result["verdict"] == fpg.VERDICT_UNPROVEN
    json.dumps(result)


def test_check_run_survives_deep_nesting() -> None:
    payload: Any = []
    for _ in range(5000):
        payload = [payload]
    assert fpg.check_run({"fit_provenance": payload})["verdict"] == fpg.VERDICT_UNPROVEN


def test_huge_integer_spans_are_compared_exactly() -> None:
    big = 10**400
    result = fpg.check_run(
        _run([_fit([[big, big + 10]], v=1)], [_held("TEST", [[big + 10, big + 20]])])
    )
    assert result["verdict"] == fpg.VERDICT_OVERLAP


def test_overlap_between_readable_rows_wins_over_unproven() -> None:
    payload = _run(
        [_fit([[0, 100]]), _without(_fit([[500, 600]]), "c")],
        [_held("TEST", [[50, 60]]), _held("VALID", [[700, 800]])],
        held_out_verdict="unproven",
    )
    result = fpg.check_run(payload)
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert result["unproven_count"] >= 2
    assert result["stated_unproven"] is False


def test_defective_width_still_exposes_a_bare_range_overlap() -> None:
    payload = _run([_fit([[0, 100]], c="bad")], [_held("TEST", [[50, 60]])])
    result = fpg.check_run({**payload, "held_out_verdict": "unproven"})
    assert result["verdict"] == fpg.VERDICT_OVERLAP


def test_stated_unproven_flag_requires_the_top_level_statement() -> None:
    payload = UNPROVEN_CASES["c_missing"]
    assert fpg.check_run(payload)["stated_unproven"] is False
    assert fpg.check_run({**payload, "held_out_verdict": "unproven"})["stated_unproven"] is True
    assert fpg.check_run({**payload, "held_out_verdict": "disjoint"})["stated_unproven"] is False


# --- check_run: scale -------------------------------------------------------


@pytest.mark.wall_clock_bound
def test_identical_spans_worst_case_counts_without_enumerating_pairs() -> None:
    half = 50_000
    payload = _run(
        [_fit([[0, 10]] * half)],
        [_held("TEST", [[0, 10]] * half)],
    )
    started = time.monotonic()
    result = fpg.check_run(payload)
    elapsed = time.monotonic() - started
    assert result["verdict"] == fpg.VERDICT_OVERLAP
    assert result["overlap_count"] == half * half
    assert len(result["overlaps"]) == fpg.MAX_REPORTED_OVERLAPS
    assert elapsed < 60 * wall_clock_scale(), elapsed


@pytest.mark.wall_clock_bound
def test_hundred_thousand_disjoint_ranges_are_checked() -> None:
    count = 100_000
    fit_ranges = [[4 * i, 4 * i + 1] for i in range(count // 2)]
    test_ranges = [[4 * i + 2, 4 * i + 3] for i in range(count // 2)]
    payload = _run([_fit(fit_ranges, v=1)], [_held("TEST", test_ranges, c=0)])
    started = time.monotonic()
    result = fpg.check_run(payload)
    assert time.monotonic() - started < 60 * wall_clock_scale()
    assert result["verdict"] == fpg.VERDICT_DISJOINT
    assert result["span_count"] == count
    widened = _run([_fit(fit_ranges, v=2)], [_held("TEST", test_ranges, c=0)])
    widened_result = fpg.check_run(widened)
    assert widened_result["overlap_count"] == count // 2
    assert len(widened_result["overlaps"]) == fpg.MAX_REPORTED_OVERLAPS


# --- evaluate: which files --------------------------------------------------


def _write(root: Path, relative: str, payload: Any) -> str:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(text, encoding="utf-8")
    return relative


def test_ordinary_json_is_not_a_run(tmp_path: Path) -> None:
    changed = [
        _write(tmp_path, "cfg/plain.json", {"held_out": 5}),
        _write(tmp_path, "cfg/list.json", {"held_out": [1, 2]}),
        _write(tmp_path, "cfg/empty.json", {"held_out": []}),
        _write(tmp_path, "cfg/broken.json", "{not json"),
        _write(tmp_path, "cfg/top.json", [1, 2, 3]),
    ]
    assert fpg.evaluate(tmp_path, changed_paths=changed) == []


def test_run_json_detection_by_keys(tmp_path: Path) -> None:
    changed = [
        _write(tmp_path, "runs/a.json", _clean_run()),
        _write(tmp_path, "runs/b.json", {"held_out": [{"role": "TEST"}]}),
        _write(tmp_path, "runs/c.json", "{\"fit_provenance\": [broken"),
    ]
    rows = {row["path"]: row for row in fpg.evaluate(tmp_path, changed_paths=changed)}
    assert rows["runs/a.json"]["verdict"] == fpg.VERDICT_DISJOINT
    assert rows["runs/b.json"]["verdict"] == fpg.VERDICT_UNPROVEN
    assert rows["runs/c.json"]["unproven"][0]["reason"] == "run_json_invalid"


def test_glob_matched_file_without_keys_is_unproven(tmp_path: Path) -> None:
    changed = [
        _write(tmp_path, "runs/plain.json", {"metrics": 1}),
        _write(tmp_path, "runs/notes.txt", "free text"),
        _write(tmp_path, "runs/skip.json", {"metrics": 2}),
    ]
    rows = fpg.evaluate(tmp_path, changed_paths=changed, run_globs=("runs/*", "!runs/skip.json"))
    assert [row["path"] for row in rows] == ["runs/notes.txt", "runs/plain.json"]
    assert all(row["verdict"] == fpg.VERDICT_UNPROVEN for row in rows)


def test_deleted_files_are_ignored_and_escapes_refused(tmp_path: Path) -> None:
    rows = fpg.evaluate(
        tmp_path, changed_paths=["runs/gone.json", "../outside.json"], run_globs=("runs/*",)
    )
    assert [row["path"] for row in rows] == ["../outside.json"]
    assert rows[0]["verdict"] == fpg.VERDICT_UNPROVEN
    assert rows[0]["unproven"][0]["reason"] == "path_outside_repository"


def test_symlinked_run_json_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "real.json"
    target.write_text(json.dumps(_clean_run()), encoding="utf-8")
    link = tmp_path / "runs" / "link.json"
    link.parent.mkdir()
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable on this host")
    rows = fpg.evaluate(tmp_path, changed_paths=["runs/link.json"], run_globs=("runs/*",))
    assert rows and rows[0]["verdict"] == fpg.VERDICT_UNPROVEN
    assert rows[0]["stated_unproven"] is False


def test_oversized_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fpg, "MAX_RUN_JSON_BYTES", 64)
    monkeypatch.setattr(fpg, "_SCAN_CHUNK_BYTES", 16)
    _write(tmp_path, "data/big.json", json.dumps({"rows": list(range(200))}))
    _write(tmp_path, "data/bigrun.json", json.dumps({"pad": "x" * 100, **_clean_run()}))
    _write(tmp_path, "runs/big.json", json.dumps({"pad": "y" * 100}))
    rows = fpg.evaluate(
        tmp_path,
        changed_paths=["data/big.json", "data/bigrun.json", "runs/big.json"],
        run_globs=("runs/*.json",),
    )
    assert [row["path"] for row in rows] == ["data/bigrun.json", "runs/big.json"]
    for row in rows:
        assert row["verdict"] == fpg.VERDICT_UNPROVEN
        assert row["unproven"][0]["reason"].startswith("run_json_over_size_limit")


# --- run_json_paths config ----------------------------------------------------


def _write_config(root: Path, extra: dict[str, Any]) -> None:
    config = root / ".aiworkhub"
    config.mkdir(parents=True, exist_ok=True)
    (config / "quality.json").write_text(json.dumps({"checks": [], **extra}), encoding="utf-8")


@pytest.mark.parametrize(
    "value",
    ["runs/*.json", [""], [3], ["../x/*.json"], ["/abs/*.json"], ["!runs/*.json"],
     ["x"] * (fpg.MAX_RUN_GLOBS + 1)],
)
def test_malformed_run_json_paths_is_a_config_error(tmp_path: Path, value: Any) -> None:
    _write_config(tmp_path, {"run_json_paths": value})
    with pytest.raises(qe.MalformedConfigError):
        fpg.load_run_globs(tmp_path)


def test_run_json_paths_absent_or_valid(tmp_path: Path) -> None:
    assert fpg.load_run_globs(tmp_path) == ()
    _write_config(tmp_path, {"run_json_paths": ["runs\\*.json", "!runs/skip.json"]})
    assert fpg.load_run_globs(tmp_path) == ("runs/*.json", "!runs/skip.json")


# --- through the quality gate ---------------------------------------------------


def _gate(root: Path, changed: list[str], **kwargs: Any) -> dict[str, Any]:
    return qe.run_completion_quality_gate(root, changed_paths=changed, **kwargs)


def _fit_rows(gate: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in gate["checks"] if str(row["check_id"]).startswith("builtin:fit_provenance:")]


def test_gate_blocks_an_overlapping_run(tmp_path: Path) -> None:
    bad = _run([_fit([[0, 100]], v=10)], [_held("TEST", [[105, 200]])])
    relative = _write(tmp_path, "runs/r.json", bad)
    gate = _gate(tmp_path, [relative])
    (row,) = _fit_rows(gate)
    assert row["status"] == qe.STATUS_FAILED
    assert row["error"] == "fit_provenance_overlap"
    assert "touch spans" in row["summary"]
    assert "fit_provenance[0]" in row["summary"]
    assert row["check_id"] in gate["blocking_checks"]
    assert gate["passed"] is False


def test_gate_blocks_an_unproven_run(tmp_path: Path) -> None:
    relative = _write(tmp_path, "runs/r.json", UNPROVEN_CASES["c_missing"])
    gate = _gate(tmp_path, [relative])
    (row,) = _fit_rows(gate)
    assert row["status"] == qe.STATUS_FAILED
    assert row["error"] == "fit_provenance_unproven"
    assert "fit_provenance[0]" in row["summary"]
    assert "touch spans" in row["summary"]
    assert row["check_id"] in gate["blocking_checks"]


def test_gate_does_not_block_a_run_that_states_unproven(tmp_path: Path) -> None:
    payload = {**UNPROVEN_CASES["c_missing"], "held_out_verdict": "unproven"}
    relative = _write(tmp_path, "runs/r.json", payload)
    gate = _gate(tmp_path, [relative])
    (row,) = _fit_rows(gate)
    assert row["status"] == qe.STATUS_SKIPPED
    assert row["summary"].startswith("unproven")
    assert row["check_id"] not in gate["blocking_checks"]


def test_gate_blocks_an_overlapping_run_that_states_unproven(tmp_path: Path) -> None:
    payload = _run([_fit([[0, 100]])], [_held("TEST", [[50, 60]])], held_out_verdict="unproven")
    relative = _write(tmp_path, "runs/r.json", payload)
    gate = _gate(tmp_path, [relative])
    (row,) = _fit_rows(gate)
    assert row["status"] == qe.STATUS_FAILED
    assert row["error"] == "fit_provenance_overlap"
    assert row["check_id"] in gate["blocking_checks"]


def test_gate_passes_a_disjoint_run(tmp_path: Path) -> None:
    relative = _write(tmp_path, "runs/r.json", _clean_run())
    gate = _gate(tmp_path, [relative])
    (row,) = _fit_rows(gate)
    assert row["status"] == qe.STATUS_PASSED
    assert row["check_id"] not in gate["blocking_checks"]


def test_gate_blocks_glob_matched_file_without_keys(tmp_path: Path) -> None:
    _write_config(tmp_path, {"run_json_paths": ["runs/*.json"]})
    relative = _write(tmp_path, "runs/plain.json", {"metrics": 1})
    gate = _gate(tmp_path, [relative])
    (row,) = _fit_rows(gate)
    assert row["error"] == "fit_provenance_unproven"
    assert row["check_id"] in gate["blocking_checks"]


def test_gate_malformed_run_json_paths_fails_closed(tmp_path: Path) -> None:
    _write_config(tmp_path, {"run_json_paths": "runs/*.json"})
    relative = _write(tmp_path, "runs/plain.json", {"metrics": 1})
    gate = _gate(tmp_path, [relative])
    assert gate["passed"] is False
    assert "run_json_paths" in gate["config_error"]


def test_gate_reads_run_json_paths_from_policy_root(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate"
    policy = tmp_path / "policy"
    candidate.mkdir()
    _write_config(policy, {"run_json_paths": ["runs/*.json"]})
    relative = _write(candidate, "runs/plain.json", {"metrics": 1})
    assert _fit_rows(_gate(candidate, [relative])) == []
    gate = _gate(candidate, [relative], policy_root=policy)
    (row,) = _fit_rows(gate)
    assert row["error"] == "fit_provenance_unproven"
    assert row["check_id"] in gate["blocking_checks"]


def test_run_json_beyond_affected_path_cap_is_checked(tmp_path: Path) -> None:
    filler = [f"aa/f{index:04d}.txt" for index in range(qe.MAX_AFFECTED_PATHS + 50)]
    bad = _run([_fit([[0, 100]])], [_held("TEST", [[50, 60]])])
    relative = _write(tmp_path, "zz/run.json", bad)
    checks = qe.run_builtin_static_checks(tmp_path, changed_paths=[*filler, relative])
    fit = [check for check in checks if check.check_id == "builtin:fit_provenance:zz/run.json"]
    assert len(fit) == 1 and fit[0].status == qe.STATUS_FAILED


def test_no_run_json_adds_no_check(tmp_path: Path) -> None:
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    _write(tmp_path, "cfg/plain.json", {"held_out": [1, 2]})
    baseline = qe.run_builtin_static_checks(tmp_path, changed_paths=["module.py"])
    with_json = qe.run_builtin_static_checks(
        tmp_path, changed_paths=["module.py", "cfg/plain.json"]
    )
    assert not any(c.check_id.startswith("builtin:fit_provenance:") for c in with_json)
    assert [c.check_id for c in with_json] == [c.check_id for c in baseline]
    assert [c.status for c in with_json] == [c.status for c in baseline]


def test_declared_check_glob_matcher_is_shared() -> None:
    assert qe.split_negated_globs(["a/*", "! a/b"]) == (("a/*",), ("a/b",))
    assert qe.path_matches_globs("a\\c", ("a/*",)) is True
    assert qe.path_matches_globs("a/b", ("a/*",), ("a/b",)) is False


def test_directory_at_a_run_path_is_refused(tmp_path: Path) -> None:
    (tmp_path / "runs" / "d.json").mkdir(parents=True)
    rows = fpg.evaluate(tmp_path, changed_paths=["runs/d.json"], run_globs=("runs/*",))
    assert len(rows) == 1
    assert rows[0]["verdict"] == fpg.VERDICT_UNPROVEN
    assert rows[0]["unproven"][0]["reason"] == "path_not_a_regular_file"
    plain = fpg.evaluate(tmp_path, changed_paths=["runs/d.json"])
    assert plain[0]["unproven"][0]["reason"] == "path_not_a_regular_file"
