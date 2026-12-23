"""NF-2026-03112: scripts/first_contact_canary.py --replay and --with-card.

The comparison is a pure function and is tested on its own, one rule at a time. The
refusals are decided before any source is read, so they need no clone. The runs that
measure again use a small local git repository and the fake stdio MCP server of the
NF-2026-03074 tests: no provider, no network.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "first_contact_canary.py"
HELPERS = ROOT / "tests" / "test_first_contact_canary_nf03069.py"
OUTCOME = ROOT / "tests" / "test_first_contact_outcome_nf03074.py"
BASELINES = ROOT / "scripts" / "first_contact_baselines"
SCHEMA = "aiworkhub.first_contact.v1"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helpers = _load(HELPERS, "first_contact_canary_nf03069_for_nf03112")
outcome_tests = _load(OUTCOME, "first_contact_outcome_nf03074_for_nf03112")
requires_git = helpers.requires_git
CARD = outcome_tests.CARD
STEP_NAMES = helpers.STEP_NAMES
OUTCOME_STEP_NAMES = outcome_tests.OUTCOME_STEP_NAMES


@pytest.fixture()
def canary(tmp_path, monkeypatch):
    module = _load(SCRIPT, "first_contact_canary_nf03112")
    base = tmp_path / "hub" / ".aiworkhub" / "runtime" / "first_contact"
    monkeypatch.setattr(module, "room_base", lambda: base)
    monkeypatch.setattr(module, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(module, "events_db", lambda room: room / ".aiworkhub" / "fake_task_events.sqlite")
    return module


# -- the comparison: a pure function, one rule per test -------------------------------


def _row(name: str, state: str = "pass", elapsed: float = 1.0, **facts: Any) -> dict[str, Any]:
    return {"name": name, "state": state, "reason": "", "elapsed_seconds": elapsed, "facts": facts}


INDEX = {"files_seen": 1000, "entities_written": 10000, "error_count": 0}


def _index(elapsed: float = 1.0, state: str = "pass", **changes: int) -> dict[str, Any]:
    return _row("index_cold", state, elapsed, **{**INDEX, **changes})


def _artifact(*rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_id": SCHEMA,
        "run_id": "run-base",
        "aiworkhub_revision": "rev-base",
        "repository_revision": "b" * 40,
        "steps": list(rows),
    }


def _compare(canary, baseline: list[dict[str, Any]], new: list[dict[str, Any]]) -> dict[str, Any]:
    return canary.compare_replay(_artifact(*baseline), _artifact(*new))


def test_a_replay_that_matches_its_baseline_has_no_regression_and_names_the_baseline(canary):
    rows = [_row("clean_room"), _index(), _row("card")]

    result = _compare(canary, rows, rows)

    assert result["regressions"] == [] and result["improvements"] == []
    assert result["baseline_run_id"] == "run-base"
    assert result["baseline_aiworkhub_revision"] == "rev-base"
    assert set(result["elapsed_seconds"]) == {"clean_room", "index_cold", "card"}


@pytest.mark.parametrize(
    ("before", "after"), [("pass", "unknown"), ("pass", "fail"), ("unknown", "fail")]
)
def test_a_step_whose_state_ranks_lower_is_a_regression(canary, before, after):
    result = _compare(canary, [_row("toolchain", before)], [_row("toolchain", after)])

    assert result["regressions"] == [f"toolchain: state {before} -> {after}"]
    assert result["improvements"] == []


@pytest.mark.parametrize(
    ("before", "after"), [("unknown", "pass"), ("fail", "pass"), ("fail", "unknown")]
)
def test_a_step_whose_state_ranks_higher_is_an_improvement_not_a_regression(canary, before, after):
    result = _compare(canary, [_row("toolchain", before)], [_row("toolchain", after)])

    assert result["regressions"] == []
    assert result["improvements"] == [f"toolchain: state {before} -> {after}"]


def test_fewer_files_seen_in_the_cold_index_is_a_regression(canary):
    result = _compare(canary, [_index()], [_index(files_seen=999)])
    assert result["regressions"] == ["index_cold: files_seen 1000 -> 999"]
    assert _compare(canary, [_index()], [_index(files_seen=1001)])["regressions"] == []


def test_entities_written_may_drop_by_one_percent_and_no_more(canary):
    # 1 percent of 10000 is exactly 100: a drop of 100 is tolerated, a drop of 101 is not.
    assert _compare(canary, [_index()], [_index(entities_written=9900)])["regressions"] == []
    result = _compare(canary, [_index()], [_index(entities_written=9899)])
    assert result["regressions"] == ["index_cold: entities_written 10000 -> 9899"]
    assert result["improvements"] == []


def test_entities_written_rising_by_more_than_one_percent_is_an_improvement(canary):
    assert _compare(canary, [_index()], [_index(entities_written=10100)])["improvements"] == []
    result = _compare(canary, [_index()], [_index(entities_written=10101)])
    assert result["regressions"] == []
    assert result["improvements"] == ["index_cold: entities_written 10000 -> 10101"]


def test_a_higher_error_count_in_the_cold_index_is_a_regression(canary):
    result = _compare(canary, [_index()], [_index(error_count=1)])
    assert result["regressions"] == ["index_cold: error_count 0 -> 1"]
    better = _compare(canary, [_index(error_count=2)], [_index(error_count=1)])
    assert better["regressions"] == [] and better["improvements"] == ["index_cold: error_count 2 -> 1"]


def test_an_index_fact_the_new_run_lacks_is_a_regression_not_a_skip(canary):
    result = _compare(canary, [_index()], [_row("index_cold")])
    assert result["regressions"] == [f"index_cold: {key} {value} -> missing" for key, value in INDEX.items()]


def test_a_fact_the_baseline_lacks_is_not_compared(canary):
    assert _compare(canary, [_row("index_cold")], [_index(files_seen=1)])["regressions"] == []


def test_the_index_rules_apply_to_index_cold_only(canary):
    baseline = _row("index_warm", **INDEX)
    worse = _row("index_warm", **{**INDEX, "files_seen": 1, "error_count": 9})
    assert _compare(canary, [baseline], [worse])["regressions"] == []


def test_a_failed_cold_index_is_one_state_regression_and_not_a_pile_of_missing_facts(canary):
    result = _compare(canary, [_index()], [_row("index_cold", "fail")])
    assert result["regressions"] == ["index_cold: state pass -> fail"]


def test_a_slower_run_alone_is_never_a_regression_and_both_times_are_reported(canary):
    baseline = [_row("clean_room", elapsed=1.0), _index(elapsed=150.0)]
    new = [_row("clean_room", elapsed=100.0), _index(elapsed=15000.0)]

    result = _compare(canary, baseline, new)

    assert result["regressions"] == [] and result["improvements"] == []
    assert result["elapsed_seconds"]["index_cold"] == {"baseline": 150.0, "new": 15000.0}
    assert result["elapsed_seconds"]["clean_room"] == {"baseline": 1.0, "new": 100.0}


def test_only_the_steps_the_replay_ran_are_compared(canary):
    baseline = [_row("clean_room"), _row("outcome_worker"), _row("outcome_decision")]
    new = [_row("clean_room"), _row("card")]

    result = _compare(canary, baseline, new)

    assert result["regressions"] == []
    assert set(result["elapsed_seconds"]) == {"clean_room"}  # no baseline row for card, no new row for outcome_*


# -- the tracked baselines parse without a clone --------------------------------------

TRACKED = sorted(BASELINES.glob("*.json"))


def test_baselines_are_tracked_for_the_measured_repositories():
    assert "py-airflow" in {path.stem for path in TRACKED}


@pytest.mark.parametrize("path", TRACKED, ids=lambda path: path.stem)
def test_a_tracked_baseline_loads_through_the_replay_parser(canary, path):
    artifact = canary.load_replay(path)

    assert artifact["corpus_id"] == path.stem
    assert "index_cold" in {row["name"] for row in artifact["steps"]}
    assert canary.compare_replay(artifact, artifact)["regressions"] == []
    # It also replays with its card, and the corpus pin still names the revision it measured.
    assert canary._replay_card(artifact)["title"]
    from aiworkhub import external_qualification

    pins = {entry["corpus_id"]: entry for entry in external_qualification.fixed_corpus_manifest()["entries"]}
    assert pins[artifact["corpus_id"]]["repository_revision"] == artifact["repository_revision"]


# -- refusals: named, and before a room or an artifact exists ----------------------


def _write_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


def _stored(**changes: Any) -> dict[str, Any]:
    """A minimal replayable artifact; a ``None`` change removes that key."""
    artifact: dict[str, Any] = {
        "schema_id": SCHEMA,
        "run_id": "20260101T000000Z-aaaaaaaa",
        "aiworkhub_revision": "a" * 40,
        "corpus_id": None,
        "repository_revision": "b" * 40,
        "steps": [_row("clean_room")],
        "outcome": {
            "runner": "claude_opus-5",
            "adapter_id": "claude_cli",
            "model": None,
            "deadline_seconds": 45,
            "card": dict(CARD),
        },
    }
    for key, value in changes.items():
        if value is None:
            artifact.pop(key, None)
        else:
            artifact[key] = value
    return artifact


def _assert_refused(canary, capsys, tmp_path: Path, argv: list[str], name: str) -> None:
    out = tmp_path / "out" / "artifact.json"
    # The source is absent on purpose: a replay refusal never gets as far as the source.
    code = canary.main(["--source", str(tmp_path / "no_such_source"), *argv, "--out", str(out)])
    err = capsys.readouterr().err
    assert code == 2 and f"refused: {name}" in err, err
    assert not out.exists() and not out.parent.exists()
    assert not canary.room_base().exists()


def test_an_unreadable_replay_is_refused(canary, capsys, tmp_path):
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(tmp_path / "absent.json")], "replay_unreadable")
    broken = _write_json(tmp_path / "broken.json", "{not json")
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(broken)], "replay_unreadable")
    directory = tmp_path / "a_directory"
    directory.mkdir()
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(directory)], "replay_unreadable")


@pytest.mark.parametrize(
    "value",
    [
        [1, 2],
        {"schema_id": "aiworkhub.other.v1", "steps": [_row("clean_room")]},
        _stored(schema_id=None),
        _stored(steps=[]),
        _stored(steps=[{"name": "clean_room", "state": "great", "facts": {}}]),
        _stored(steps=["clean_room"]),
        _stored(corpus_id=7),
    ],
    ids=["a_list", "other_schema", "no_schema", "no_steps", "unknown_state", "step_not_an_object", "corpus_id_type"],
)
def test_a_file_that_is_not_a_first_contact_artifact_is_refused(canary, capsys, tmp_path, value):
    path = _write_json(tmp_path / "other.json", value)
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(path)], "replay_not_a_first_contact_artifact")


@pytest.mark.parametrize("revision", [None, "", "   ", 5])
def test_an_artifact_without_a_revision_is_refused(canary, capsys, tmp_path, revision):
    artifact = _stored()
    if revision is None:
        del artifact["repository_revision"]
    else:
        artifact["repository_revision"] = revision
    path = _write_json(tmp_path / "norev.json", artifact)
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(path)], "replay_lacks_revision")


@pytest.mark.parametrize(
    "outcome",
    [
        None,
        {"runner": "r", "adapter_id": "a"},
        {"card": "a card"},
        {"card": {**CARD, "task_id": "x"}},
        {"card": {**CARD, "bogus": 1}},
    ],
    ids=["no_outcome", "outcome_without_card", "card_not_an_object", "card_sets_task_id", "card_unknown_key"],
)
def test_with_card_refuses_an_artifact_that_stored_no_usable_card(canary, capsys, tmp_path, outcome):
    path = _write_json(tmp_path / "nocard.json", _stored(outcome=outcome))
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(path), "--with-card"], "replay_lacks_card")


def test_a_missing_card_is_no_refusal_without_with_card(canary, capsys, tmp_path):
    path = _write_json(tmp_path / "nocard.json", _stored(outcome=None))
    code = canary.main(["--source", str(tmp_path / "no_such_source"), "--replay", str(path)])
    assert code == 2 and "refused: source_not_a_directory" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("options", "named"),
    [
        (["--corpus-id", "py-airflow"], "--corpus-id"),
        (["--revision", "abc123"], "--revision"),
        (["--launch-card", "CARD.json"], "--launch-card"),
        (["--revision", "abc", "--corpus-id", "x"], "--corpus-id,--revision"),
        (["--launch-card", "c.json", "--revision", "r", "--corpus-id", "x"], "--corpus-id,--revision,--launch-card"),
    ],
)
def test_a_replay_takes_its_corpus_and_revision_from_the_artifact_and_refuses_them_beside_it(
    canary, capsys, tmp_path, options, named
):
    path = _write_json(tmp_path / "ok.json", _stored())
    _assert_refused(canary, capsys, tmp_path, ["--replay", str(path), *options], f"replay_conflicts_with:{named}")


def test_with_card_without_replay_is_refused(canary, capsys, tmp_path):
    _assert_refused(canary, capsys, tmp_path, ["--with-card"], "with_card_requires_replay")
    card = _write_json(tmp_path / "card.json", CARD)
    _assert_refused(
        canary,
        capsys,
        tmp_path,
        ["--with-card", "--launch-card", str(card), "--runner", "r", "--adapter-id", "a"],
        "with_card_requires_replay",
    )


@requires_git
def test_launch_options_beside_a_token_free_replay_are_refused_before_anything_is_written(
    canary, capsys, tmp_path
):
    source = helpers._fake_clone(tmp_path / "src_repo")
    path = _write_json(tmp_path / "ok.json", _stored())
    out = tmp_path / "out" / "artifact.json"

    code = canary.main(["--source", str(source), "--replay", str(path), "--runner", "x", "--out", str(out)])

    assert code == 2 and "launch_options_without_launch_card:runner" in capsys.readouterr().err
    assert not out.exists() and not canary.room_base().exists()


@requires_git
def test_with_card_needs_a_runner_and_an_adapter_from_the_artifact_or_the_command_line(
    canary, capsys, tmp_path
):
    source = helpers._fake_clone(tmp_path / "src_repo")
    stored = _stored()
    del stored["outcome"]["runner"]
    path = _write_json(tmp_path / "norunner.json", stored)
    out = tmp_path / "out" / "artifact.json"

    code = canary.main(["--source", str(source), "--replay", str(path), "--with-card", "--out", str(out)])

    assert code == 2 and "launch_card_requires_runner" in capsys.readouterr().err
    assert not out.exists() and not canary.room_base().exists()


@requires_git
def test_the_pinned_corpus_of_the_artifact_is_checked_against_the_source(canary, capsys, tmp_path):
    """A replay of a tracked baseline measures the revision the artifact names, never HEAD."""
    source = helpers._make_source(tmp_path / "src_repo")
    out = tmp_path / "out" / "artifact.json"

    code = canary.main(["--source", str(source), "--replay", str(BASELINES / "py-airflow.json"), "--out", str(out)])

    assert code == 2 and "source_lacks_corpus_revision:py-airflow" in capsys.readouterr().err
    assert not out.exists()
    assert not any(canary.room_base().iterdir())


# -- measuring again through main -------------------------------------------------------


def _stub_steps(monkeypatch, canary, *, toolchain: str = "pass", **index: int) -> None:
    """The steps after clean_room are covered by the NF-2026-03069 tests; here they answer at once."""
    facts = {**INDEX, **index}
    monkeypatch.setattr(canary, "_index_cold", lambda _ctx: ("pass", "", dict(facts)))
    monkeypatch.setattr(canary, "_toolchain", lambda _ctx: (toolchain, "stubbed" if toolchain != "pass" else "", {}))
    for name in ("_index_warm", "_exclusions", "_validation", "_card"):
        monkeypatch.setattr(canary, name, lambda _ctx: ("pass", "", {"stubbed": True}))


def _measure(canary, source: Path, out: Path, *argv: str) -> tuple[int, dict[str, Any]]:
    code = canary.main(["--source", str(source), *argv, "--out", str(out)])
    return code, json.loads(out.read_text(encoding="utf-8"))


@requires_git
def test_a_replay_whose_steps_all_match_exits_0_with_no_regressions(canary, tmp_path, monkeypatch):
    _stub_steps(monkeypatch, canary)
    source = helpers._make_source(tmp_path / "src_repo")
    head = helpers._git(source, "rev-parse", "HEAD")
    code, first = _measure(canary, source, tmp_path / "first.json")
    assert code == 0 and "replay" not in first

    code, again = _measure(canary, source, tmp_path / "again.json", "--replay", str(tmp_path / "first.json"))

    assert code == 0 and again["exit_code"] == 0, again["steps"]
    assert again["repository_revision"] == head
    assert again["replay"]["regressions"] == []
    assert again["replay"]["baseline_run_id"] == first["run_id"]
    assert again["replay"]["baseline_aiworkhub_revision"] == first["aiworkhub_revision"]
    assert [row["name"] for row in again["steps"]] == STEP_NAMES
    for name, times in again["replay"]["elapsed_seconds"].items():
        assert set(times) == {"baseline", "new"} and times["new"] is not None, name


@requires_git
def test_a_regression_prints_one_line_each_and_makes_the_exit_code_1(
    canary, tmp_path, monkeypatch, capsys
):
    _stub_steps(monkeypatch, canary)
    source = helpers._make_source(tmp_path / "src_repo")
    _measure(canary, source, tmp_path / "first.json")
    capsys.readouterr()
    _stub_steps(monkeypatch, canary, toolchain="unknown", files_seen=9, error_count=2)

    code, again = _measure(canary, source, tmp_path / "again.json", "--replay", str(tmp_path / "first.json"))

    expected = [
        "toolchain: state pass -> unknown",
        "index_cold: files_seen 1000 -> 9",
        "index_cold: error_count 0 -> 2",
    ]
    assert code == 1 and again["exit_code"] == 1
    assert sorted(again["replay"]["regressions"]) == sorted(expected)
    printed = [line for line in capsys.readouterr().out.splitlines() if line.startswith("regression: ")]
    assert sorted(printed) == sorted(f"regression: {line}" for line in expected)
    assert all(row["state"] != "fail" for row in again["steps"])  # only the replay made it exit 1


@requires_git
def test_a_replay_that_is_only_slower_exits_0(canary, tmp_path, monkeypatch):
    _stub_steps(monkeypatch, canary)
    source = helpers._make_source(tmp_path / "src_repo")
    _, first = _measure(canary, source, tmp_path / "first.json")
    for row in first["steps"]:
        row["elapsed_seconds"] = 0.0
    baseline = _write_json(tmp_path / "fast_baseline.json", first)

    code, again = _measure(canary, source, tmp_path / "again.json", "--replay", str(baseline))

    assert code == 0 and again["replay"]["regressions"] == []


@requires_git
def test_a_baseline_that_failed_a_step_and_a_cleanup_still_replays(canary, tmp_path, monkeypatch):
    """py-airflow's tracked baseline has exit_code 1 and a room cleanup_error."""
    _stub_steps(monkeypatch, canary)
    source = helpers._make_source(tmp_path / "src_repo")
    _, first = _measure(canary, source, tmp_path / "first.json")
    first.update(exit_code=1, room={"cleanup_error": "PermissionError: busy", "kept": False, "removed": False})
    baseline = _write_json(tmp_path / "noisy.json", first)

    code, again = _measure(canary, source, tmp_path / "again.json", "--replay", str(baseline))

    assert code == 0 and again["replay"]["regressions"] == []


# -- --launch-card stores the card; --replay --with-card sends exactly that card --------


@pytest.fixture()
def launched(canary, tmp_path, monkeypatch):
    """A run with --launch-card against the fake server: its artifact is the baseline."""
    code, artifact, _text, _entries = outcome_tests._run(canary, tmp_path, monkeypatch, "accepted")
    assert code == 0, artifact["steps"]
    return artifact, tmp_path / "out" / "artifact.json"


def _replay(canary, tmp_path, monkeypatch, baseline: Path, *extra: str, serve: bool = True):
    log = tmp_path / "replay_log.jsonl"
    if serve:
        fake = tmp_path / "fake_server.py"
        monkeypatch.setattr(canary, "server_command", lambda: [sys.executable, str(fake), "accepted", str(log)])
    else:

        def no_server():
            raise AssertionError("a token-free replay starts no server")

        monkeypatch.setattr(canary, "server_command", no_server)
    out = tmp_path / "out" / "replayed.json"
    out.unlink(missing_ok=True)
    code, artifact = _measure(canary, tmp_path / "src_repo", out, "--replay", str(baseline), *extra)
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    log.unlink(missing_ok=True)
    return code, artifact, entries


def _created_card(entries: list[dict[str, Any]]) -> dict[str, Any]:
    (call,) = [e for e in entries if e["kind"] == "call" and e["tool"] == "aiworkhub_task_create"]
    return call["arguments"]


@requires_git
def test_a_launch_card_run_stores_the_card_it_sent_without_the_canary_fields(launched):
    artifact, _path = launched

    assert artifact["outcome"]["card"] == CARD
    assert not {"task_id", "runner", "topic"} & set(artifact["outcome"]["card"])


@requires_git
def test_a_launch_card_run_that_refused_its_card_stores_none(canary, tmp_path, monkeypatch):
    code, artifact, _text, _entries = outcome_tests._run(
        canary, tmp_path, monkeypatch, "accepted", card={**CARD, "bogus": 1}
    )
    assert code == 1 and artifact["outcome"]["card"] is None


@requires_git
def test_a_replay_without_with_card_runs_the_token_free_steps_only(canary, tmp_path, monkeypatch, launched):
    _artifact, baseline = launched

    code, again, entries = _replay(canary, tmp_path, monkeypatch, baseline, serve=False)

    assert code == 0, again["steps"]
    assert [row["name"] for row in again["steps"]] == STEP_NAMES  # no outcome_* step ran
    assert "outcome" not in again and again["provider_tokens"] == 0 and again["network_used"] is False
    assert again["replay"]["regressions"] == []  # the baseline's outcome_* steps are not compared
    assert "outcome_worker" not in again["replay"]["elapsed_seconds"]
    assert entries == []


@requires_git
def test_with_card_starts_exactly_the_stored_card_with_the_stored_route(canary, tmp_path, monkeypatch, launched):
    artifact, baseline = launched

    code, again, entries = _replay(canary, tmp_path, monkeypatch, baseline, "--with-card")

    assert code == 0, again["steps"]
    assert [row["name"] for row in again["steps"]] == STEP_NAMES + OUTCOME_STEP_NAMES
    created = _created_card(entries)
    sent = {key: value for key, value in created.items() if key not in ("task_id", "runner", "topic")}
    assert sent == artifact["outcome"]["card"] == CARD
    assert created["runner"] == "claude_opus-5" and created["task_id"].startswith("first_contact_")
    (launch,) = [e for e in entries if e["kind"] == "call" and e["tool"] == "aiworkhub_agent_launch_task"]
    assert launch["arguments"]["runner"] == "claude_opus-5"
    assert launch["arguments"]["adapter_id"] == "claude_cli" and "model" not in launch["arguments"]
    outcome = again["outcome"]
    assert (outcome["runner"], outcome["adapter_id"], outcome["model"], outcome["deadline_seconds"]) == (
        "claude_opus-5",
        "claude_cli",
        None,
        45,
    )
    assert outcome["card"] == CARD  # a replayed run stores its card again
    assert again["replay"]["regressions"] == []


@requires_git
def test_with_card_options_override_the_stored_route_one_by_one(canary, tmp_path, monkeypatch, launched):
    _artifact, baseline = launched

    code, again, entries = _replay(
        canary,
        tmp_path,
        monkeypatch,
        baseline,
        "--with-card",
        "--runner",
        "claude_sonnet-5",
        "--model",
        "m-1",
        "--deadline-seconds",
        "30",
    )

    assert code == 0, again["steps"]
    outcome = again["outcome"]
    assert (outcome["runner"], outcome["adapter_id"], outcome["model"], outcome["deadline_seconds"]) == (
        "claude_sonnet-5",
        "claude_cli",  # not given: the artifact's own
        "m-1",
        30,
    )
    assert _created_card(entries)["runner"] == "claude_sonnet-5"
    (launch,) = [e for e in entries if e["kind"] == "call" and e["tool"] == "aiworkhub_agent_launch_task"]
    assert launch["arguments"]["model"] == "m-1" and launch["arguments"]["adapter_id"] == "claude_cli"
