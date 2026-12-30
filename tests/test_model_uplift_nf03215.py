"""NF-2026-03215: scripts/model_uplift.py, offline.

No provider and no network: the arms are fakes (a fake ``claude`` script, a fake canary
script, or plain fake runners); the repositories are small local git repositories.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub.task_templates import CALLER_VALIDATION_TEMPLATE_NAME, classify_task_card

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "model_uplift.py"
DOC = ROOT / "docs" / "TOOL_BENEFIT_BENCHMARK.md"

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
HIDDEN = "import os\nimport sys\n\nsys.path.insert(0, os.getcwd())\nfrom pkg.calc import add\n\nassert add(1, 2) == 3\n"
SETTINGS = {"adapter_id": "claude_cli", "unit_budget": 3.0, "deadline": 60}
NEVER = "0123456789abcdef0123456789abcdef01234567"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd: Path, *args: str) -> str:
    argv = ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    argv += ["-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args]
    proc = subprocess.run(argv, capture_output=True, text=True)
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr.strip()}"
    return proc.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture()
def mu(tmp_path, monkeypatch):
    module = _load(SCRIPT, "model_uplift_nf03215")
    base = tmp_path / "hub" / ".aiworkhub" / "runtime" / "first_contact"
    monkeypatch.setattr(module.canary, "room_base", lambda: base)
    return module


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """A source repository with the fix commit and one commit per refusal case (only read by the tests)."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    src = tmp_path_factory.mktemp("world") / "src_repo"
    src.mkdir()
    _git(src, "init", "-q")
    branch = _git(src, "symbolic-ref", "--short", "HEAD")
    shas: dict[str, str] = {}

    def commit(name: str, files: dict[str, str]) -> None:
        for rel, text in files.items():
            _write(src, rel, text)
        _git(src, "add", "-A")
        _git(src, "commit", "-q", "-m", name)
        shas[name] = _git(src, "rev-parse", "HEAD")

    commit("root", {
        "README.md": "# tiny\n", "pkg/__init__.py": "", "pkg/calc.py": BUGGY, "tests/check_unchanged.py": "pass\n",
        ".gitattributes": "*.cmd text eol=crlf\nunshipped.txt export-ignore\n", "run.cmd": "echo\n", "unshipped.txt": "u\n",
    })
    commit("fix", {"pkg/calc.py": FIXED, "tests/check_calc.py": HIDDEN})
    commit("pass_on_base", {"tests/check_true.py": "pass\n", "one.txt": "1\n"})
    commit("fail_on_fix", {"tests/check_false.py": "raise SystemExit(1)\n", "two.txt": "2\n"})
    commit("readme", {"README.md": "# changed\n"})
    _git(src, "checkout", "-q", "-b", "side")
    commit("side", {"side.txt": "s\n"})
    _git(src, "checkout", "-q", branch)
    commit("other", {"other.txt": "o\n"})
    _git(src, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    shas["merge"] = _git(src, "rev-parse", "HEAD")
    commit("hub", {".aiworkhub/project.json": "{}\n"})
    commit("after_hub", {"pkg/calc.py": FIXED + "\n"})
    return type("World", (), {"source": src, "shas": shas})()


@pytest.fixture()
def plain(tmp_path):
    """The same task shape without a repository: for tests that never reach git."""
    return type("World", (), {"source": tmp_path / "no_such_repo", "shas": {"fix": NEVER}})()


def make_task(world, **over) -> dict:
    task = {
        "id": "calc-fix",
        "source": str(world.source),
        "fix_commit": world.shas["fix"],
        "objective": "Make add() return the sum of its arguments.",
        "acceptance": ["add(1, 2) == 3", "no other behaviour changes"],
        "allowed_writes": ["pkg/calc.py"],
        "hidden_tests": ["tests/check_calc.py"],
        "test_argv": ["python", "tests/check_calc.py"],
        "validation": 'python -c "import pkg.calc"',
    }
    task.update(over)
    return task


def write_task(tmp_path: Path, task: dict, name: str = "task.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(task), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# qualify
# --------------------------------------------------------------------------


def test_qualify_accepts_a_task_whose_hidden_tests_fail_on_base_and_pass_on_fix(mu, world, tmp_path, capsys):
    mu.qualify_task(mu.validate_task(make_task(world)))
    path = write_task(tmp_path, make_task(world))
    assert mu.main(["qualify", str(path)]) == 0
    assert "accepted: calc-fix" in capsys.readouterr().out
    assert not mu.rooms_base().exists() or not any(mu.rooms_base().iterdir())


REFUSALS = {
    "hidden_tests_pass_on_base": lambda w, t: {
        "fix_commit": w.shas["pass_on_base"], "allowed_writes": ["one.txt"],
        "hidden_tests": ["tests/check_true.py"], "test_argv": ["python", "tests/check_true.py"]},
    "hidden_tests_fail_on_fix": lambda w, t: {
        "fix_commit": w.shas["fail_on_fix"], "allowed_writes": ["two.txt"],
        "hidden_tests": ["tests/check_false.py"], "test_argv": ["python", "tests/check_false.py"]},
    "allowed_file_unchanged_by_fix": lambda w, t: {"allowed_writes": ["pkg/calc.py", "README.md"]},
    "hidden_test_unchanged_by_fix": lambda w, t: {
        "fix_commit": w.shas["readme"], "hidden_tests": ["tests/check_unchanged.py"], "test_argv": ["python", "tests/check_unchanged.py"]},
    "hidden_test_missing_in_fix": lambda w, t: {"hidden_tests": ["tests/nope.py"]},
    "fix_commit_is_root": lambda w, t: {"fix_commit": w.shas["root"]},
    "fix_commit_is_merge": lambda w, t: {"fix_commit": w.shas["merge"]},
    "fix_commit_unknown": lambda w, t: {"fix_commit": NEVER},
    "source_not_found": lambda w, t: {"source": str(t / "absent")},
    "source_not_git": lambda w, t: {"source": str(t)},
    "test_command_not_started": lambda w, t: {"test_argv": ["definitely-not-a-command-nf03215"]},
    "base_carries_aiworkhub": lambda w, t: {"fix_commit": w.shas["after_hub"]},
}


@pytest.mark.parametrize("name", sorted(REFUSALS))
def test_qualify_refuses_each_case_by_name(mu, world, tmp_path, capsys, name):
    plain = tmp_path / "plain"
    plain.mkdir()
    over = REFUSALS[name](world, plain if name == "source_not_git" else tmp_path)
    task = mu.validate_task(make_task(world, **over))
    with pytest.raises(mu.Refused) as caught:
        mu.qualify_task(task)
    assert caught.value.name == name
    path = write_task(tmp_path, make_task(world, **over))
    assert mu.main(["qualify", str(path)]) == 2
    assert f"refused: {path}: {name}" in capsys.readouterr().out


def test_qualify_refuses_a_hidden_test_command_that_times_out(mu, world, monkeypatch):
    monkeypatch.setattr(mu, "TEST_TIMEOUT_SECONDS", 2)
    task = mu.validate_task(make_task(world, test_argv=["python", "-c", "import time; time.sleep(60)"]))
    with pytest.raises(mu.Refused) as caught:
        mu.qualify_task(task)
    assert caught.value.name == "test_timeout"


@pytest.mark.parametrize(
    ("over", "name"),
    [
        ({"extra": 1}, "task_unknown_keys"),
        ({"hidden_tests": ["../escape.py"]}, "task_path_unsafe"),
        ({"hidden_tests": ["/abs/test.py"]}, "task_path_unsafe"),
        ({"allowed_writes": [".git/config"]}, "task_path_unsafe"),
        ({"fix_commit": "--output=x"}, "task_field_invalid"),
        ({"test_argv": []}, "task_field_invalid"),
        ({"id": "bad id"}, "task_field_invalid"),
        ({"validation": " "}, "task_field_invalid"),
        ({"allowed_writes": ["tests/check_calc.py"]}, "task_field_invalid"),
    ],
)
def test_task_shapes_are_refused_by_name(mu, plain, over, name):
    world = plain
    with pytest.raises(mu.Refused) as caught:
        mu.validate_task(make_task(world, **over))
    assert caught.value.name == name


def test_task_file_errors_are_named(mu, plain, tmp_path):
    world = plain
    with pytest.raises(mu.Refused) as caught:
        mu.load_task(tmp_path / "absent.json")
    assert caught.value.name == "task_unreadable"
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    with pytest.raises(mu.Refused) as caught:
        mu.load_task(bad)
    assert caught.value.name == "task_not_json"
    for key in ("objective", "validation"):
        task = make_task(world)
        del task[key]
        with pytest.raises(mu.Refused) as caught:
            mu.load_task(write_task(tmp_path, task))
        assert caught.value.name == "task_missing_keys"


# --------------------------------------------------------------------------
# Start repository
# --------------------------------------------------------------------------


def test_start_repo_is_one_commit_with_the_base_tree_and_no_fix(mu, world, tmp_path):
    task = mu.validate_task(make_task(world))
    dest = tmp_path / "start"
    info = mu.build_start_repo(task, dest, tmp_path / "tmp")
    fix, base = world.shas["fix"], world.shas["root"]
    assert _git(dest, "rev-list", "--all", "--count") == "1"
    assert _git(dest, "rev-list", "--count", "HEAD") == "1"
    assert _git(dest, "rev-parse", "HEAD^{tree}") == _git(world.source, "rev-parse", f"{base}^{{tree}}") == info["tree"]
    assert info["commit"] == _git(dest, "rev-parse", "HEAD")
    assert subprocess.run(["git", "-C", str(dest), "cat-file", "-e", fix], capture_output=True).returncode != 0
    blob = _git(world.source, "rev-parse", f"{fix}:tests/check_calc.py")
    assert subprocess.run(["git", "-C", str(dest), "cat-file", "-e", blob], capture_output=True).returncode != 0
    assert not (dest / "tests" / "check_calc.py").exists()
    assert (dest / "pkg" / "calc.py").read_bytes() == BUGGY.encode()
    # The project's own .gitattributes (eol=crlf, export-ignore) changes no byte and drops no file.
    assert (dest / "run.cmd").read_bytes() == b"echo\n" and (dest / "unshipped.txt").is_file()
    assert not list((tmp_path / "tmp").iterdir()) and not list((dest).glob("*.tar"))


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


def _fake_runners(calls: list, **result):
    def make(arm):
        def runner(ctx):
            calls.append(ctx.unit["unit_id"])
            return {"status": "not_delivered", "reason": "fake", "cost_usd": 1.0, "seconds": 2.0, "tree": None, **result}

        return runner

    return {"A0": make("A0"), "A3": make("A3")}


def _run_args(task_path: Path, out: Path, *extra: str, max_cost: str = "1000", repeats: str = "3", seed: str = "7") -> list[str]:
    return [
        "run", "--tasks", str(task_path), "--models", "m-a", "m-b", "--runner", "r", "--repeats", repeats, "--seed", seed,
        "--max-cost", max_cost, "--unit-budget", "5", "--deadline-seconds", "60", "--out", str(out), *extra,
    ]


def _summary(capsys) -> dict:
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return json.loads(lines[-1])


def test_unit_order_is_reproducible_from_the_seed(mu, plain):
    world = plain
    tasks = [mu.validate_task(make_task(world, id=f"t{i}")) for i in range(3)]
    models = [{"model": "m-a", "runner": "r"}, {"model": "m-b", "runner": "r"}]
    first = mu.plan_units(tasks, models, 3, 7)
    assert len(first) == 3 * 2 * 3 * 2
    assert len({u["unit_id"] for u in first}) == len(first)
    assert first == mu.plan_units(tasks, models, 3, 7)
    assert first == mu.plan_units(list(reversed(tasks)), list(reversed(models)), 3, 7)
    assert [u["unit_id"] for u in first] != [u["unit_id"] for u in mu.plan_units(tasks, models, 3, 8)]
    assert {u["arm"] for u in first} == {"A0", "A3"}


def test_run_executes_the_planned_order_then_skips_finished_units(mu, world, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mu, "claude_command", lambda: pytest.fail("no provider in this test"))
    task_path = write_task(tmp_path, make_task(world))
    out = tmp_path / "out"
    calls: list[str] = []
    monkeypatch.setattr(mu, "ARM_RUNNERS", _fake_runners(calls))
    # One repeat: every unit builds a real git repository, and 25 of them passed the 10-minute limit on a busy host.
    args = _run_args(task_path, out, repeats="1")
    assert mu.main(args) == 0
    first = _summary(capsys)
    plan = mu.plan_units([mu.load_task(task_path)], [{"model": "m-a", "runner": "r"}, {"model": "m-b", "runner": "r"}], 1, 7)
    assert calls == [u["unit_id"] for u in plan]
    assert first["ran"] == 4 and first["skipped"] == 0 and first["stopped"] is None
    assert len(list((out / "units").glob("*.json"))) == 4
    assert not mu.rooms_base().exists() or not any(mu.rooms_base().iterdir())
    # A second run starts nothing.
    assert mu.main(args) == 0
    second = _summary(capsys)
    assert second["ran"] == 0 and second["skipped"] == 4 and len(calls) == 4
    # One missing file is the only unit that runs again.
    victim = next((out / "units").glob("*.json"))
    victim.unlink()
    assert mu.main(args) == 0
    third = _summary(capsys)
    assert third["ran"] == 1 and len(calls) == 5 and calls[-1] == victim.stem
    # A changed input (the unit budget) never reuses a stored result.
    changed = list(args)
    changed[changed.index("--unit-budget") + 1] = "6"
    assert mu.main(changed) == 0
    assert _summary(capsys)["ran"] == 4


def test_max_cost_stops_new_units_and_counts_earlier_cost(mu, world, tmp_path, monkeypatch, capsys):
    task_path = write_task(tmp_path, make_task(world))
    out = tmp_path / "out"
    calls: list[str] = []
    monkeypatch.setattr(mu, "ARM_RUNNERS", _fake_runners(calls))
    assert mu.main(_run_args(task_path, out, max_cost="2.5")) == 0
    summary = _summary(capsys)
    assert len(calls) == 3 and summary["ran"] == 3 and summary["stopped"] == "max_cost" and summary["remaining"] == 9
    # The cost recorded by the earlier run still counts: nothing new starts.
    assert mu.main(_run_args(task_path, out, max_cost="2.5")) == 0
    assert len(calls) == 3 and _summary(capsys)["stopped"] == "max_cost"


def test_unknown_cost_counts_as_the_unit_budget(mu, world, tmp_path, monkeypatch, capsys):
    task_path = write_task(tmp_path, make_task(world))
    calls: list[str] = []
    monkeypatch.setattr(mu, "ARM_RUNNERS", _fake_runners(calls, cost_usd=None))
    assert mu.main(_run_args(task_path, tmp_path / "out", max_cost="7")) == 0
    assert len(calls) == 2 and _summary(capsys)["stopped"] == "max_cost"  # 5 + 5 >= 7


def test_dry_run_starts_nothing(mu, plain, tmp_path, monkeypatch, capsys):
    world = plain
    task_path = write_task(tmp_path, make_task(world))
    out = tmp_path / "out"
    calls: list[str] = []
    monkeypatch.setattr(mu, "ARM_RUNNERS", _fake_runners(calls))

    def refuse(*_a, **_k):
        raise AssertionError("a process was started")

    monkeypatch.setattr(mu.subprocess, "Popen", refuse)
    assert mu.main(_run_args(task_path, out, "--dry-run")) == 0
    text = capsys.readouterr().out
    assert calls == [] and text.count("would run") == 12
    assert not out.exists() and not mu.rooms_base().exists()


def test_arm_failure_and_timeout_are_recorded_units_that_count(mu, world, tmp_path, monkeypatch, capsys):
    task_path = write_task(tmp_path, make_task(world))
    out = tmp_path / "out"

    def boom(_ctx):
        raise RuntimeError("provider exploded")

    def slow(_ctx):
        return {"status": "timeout", "reason": "deadline_reached", "cost_usd": 2.0, "seconds": 60.0, "tree": None}

    monkeypatch.setattr(mu, "ARM_RUNNERS", {"A0": boom, "A3": slow})
    args = _run_args(task_path, out, repeats="1")
    args[args.index("--models") + 1:args.index("--runner")] = ["m-a"]
    assert mu.main(args) == 0
    units = {u["arm"]: u for u in mu.load_units(out)}
    assert units["A0"]["status"] == "failed" and "RuntimeError" in units["A0"]["reason"]
    assert units["A3"]["status"] == "timeout"
    assert not units["A0"]["solved"] and not units["A3"]["solved"]
    report = mu.build_report(list(units.values()))
    for arm in ("A0", "A3"):
        assert report["models"]["m-a"]["arms"][arm]["started"] == 1
        assert report["models"]["m-a"]["arms"][arm]["solved"] == 0


def test_run_refusals_are_named(mu, plain, tmp_path, capsys):
    world = plain
    task_path = write_task(tmp_path, make_task(world))
    args = _run_args(task_path, tmp_path / "out")
    del args[args.index("--runner"):args.index("--runner") + 2]
    assert mu.main(args) == 2
    assert "runner_missing" in capsys.readouterr().err
    assert mu.main(_run_args(task_path, tmp_path / "out", max_cost="0")) == 2
    assert "max_cost_invalid" in capsys.readouterr().err


def _unit_of(mu, task: dict, arm: str, model: str = "m-a") -> dict:
    return {"unit_id": mu.unit_id_of(task["id"], model, 1, arm), "task_id": task["id"], "model": model, "runner": "r", "repeat": 1, "arm": arm}


def test_delivered_tree_is_scored_with_the_hidden_tests_and_writes_are_checked(mu, world):
    task = mu.validate_task(make_task(world))

    def solver(ctx):
        room = mu.make_room(ctx)
        (room / "pkg" / "calc.py").write_bytes(FIXED.encode())
        (room / "notes.txt").write_text("stray\n", encoding="utf-8")
        return {"status": "delivered", "tree": room, "cost_usd": 0.5, "seconds": 3.0}

    def fumbler(ctx):
        return {"status": "delivered", "tree": mu.make_room(ctx), "decision": "accepted", "cost_usd": 1.0, "seconds": 4.0}

    solved = mu.execute_unit(task, _unit_of(mu, task, "A0"), SETTINGS, solver, "d")
    assert solved["status"] == "delivered" and solved["scored"] and solved["solved"]
    assert solved["score"]["returncode"] == 0
    assert solved["outside_allowed_writes"] == ["notes.txt"] and "pkg/calc.py" in solved["changed_paths"]
    assert not solved["false_accept"] and solved["cleanup_error"] == ""
    wrong = mu.execute_unit(task, _unit_of(mu, task, "A3"), SETTINGS, fumbler, "d")
    assert wrong["scored"] and not wrong["solved"] and wrong["accepted"] and wrong["false_accept"]
    assert not mu.rooms_base().exists() or not any(mu.rooms_base().iterdir())


# --------------------------------------------------------------------------
# A0: isolation, prompt and stream
# --------------------------------------------------------------------------


def test_a0_argv_holds_the_isolation_flags_and_no_permission_bypass(mu, plain):
    world = plain
    task = mu.validate_task(make_task(world))
    argv = mu.a0_argv(["claude"], task, "claude-x", 2.5)
    assert argv[:2] == ["claude", "-p"]
    for flag in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--verbose"):
        assert flag in argv
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--model") + 1] == "claude-x"
    assert argv[argv.index("--max-budget-usd") + 1] == "2.5"
    assert argv[argv.index("--tools") + 1].split(",") == ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]
    assert argv[argv.index("--allowedTools") + 1:] == ["Read", "Edit", "Write", "Glob", "Grep", f"Bash({task['validation']})"]
    joined = " ".join(argv).lower()
    for forbidden in ("dangerously", "bypass", "skip-permissions"):
        assert forbidden not in joined
    assert "--mcp-config" not in argv
    bare = mu.a0_argv(["claude"], {**task, "validation": ""}, "m", 1.0)
    assert not any(item.startswith("Bash(") for item in bare)


def test_both_arms_get_the_same_objective_acceptance_and_allowed_files(mu, plain):
    world = plain
    task = mu.validate_task(make_task(world))
    spec = mu.contract(task)
    card, prompt = mu.build_card(spec), mu.build_prompt(spec)
    mu.canary._validate_card(card)
    assert set(card) == {*mu.canary.CARD_REQUIRED_KEYS, "validation_roles"}
    assert not set(card) & set(mu.canary.CARD_CANARY_KEYS)
    assert card["objective"] == task["objective"] and card["acceptance"] == task["acceptance"]
    assert card["allowed_writes"] == task["allowed_writes"] and card["validation"] == [task["validation"]]
    assert "Your change must include these files:\n- pkg/calc.py\n" in prompt
    for text in [task["objective"], *task["acceptance"], *task["allowed_writes"], task["validation"]]:
        assert text in prompt
    for secret in (task["hidden_tests"][0], task["fix_commit"]):
        assert secret not in prompt and secret not in json.dumps(card)


def test_the_card_of_a_task_is_one_the_product_accepts(mu, plain):
    """A refused card would score AIWorkHub as unsolved on every task without launching a worker."""
    task = mu.validate_task(make_task(plain, allowed_writes=["pkg/calc.py", "tests/check_calc.py"]))
    card = mu.build_card(mu.contract(task))
    assert card["required_outputs"] == ["pkg/calc.py"]  # a hidden test is never demanded
    keys = ("allowed_writes", "required_outputs", "validation", "validation_roles")
    assert classify_task_card(**{key: card[key] for key in keys})["template_name"] == CALLER_VALIDATION_TEMPLATE_NAME


def _events(room: Path, *tools, servers=(), listed=("Read", "Edit")) -> list[dict]:
    events = [{"type": "system", "subtype": "init", "tools": list(listed), "mcp_servers": list(servers)}]
    for name, tool_input in tools:
        events.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": tool_input}]}})
    events.append({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.42,
                   "usage": {"input_tokens": 10, "output_tokens": 5}})
    return events


def _stream(path: Path, events: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n", encoding="utf-8")
    return path


def test_stream_reads_cost_tokens_and_calls_and_accepts_paths_inside_the_room(mu, tmp_path):
    room = tmp_path / "room"
    room.mkdir()
    events = _events(room, ("Read", {"file_path": "pkg/calc.py"}), ("Edit", {"file_path": str(room / "pkg" / "calc.py")}),
                     ("Glob", {"pattern": "**/*.py"}), ("Grep", {"pattern": "add", "path": "pkg"}))
    parsed = mu.parse_stream(_stream(tmp_path / "s.jsonl", events), room)
    assert parsed["contamination"] == []
    assert parsed["cost_usd"] == 0.42 and parsed["tokens"] == {"input_tokens": 10, "output_tokens": 5}
    assert parsed["tool_calls"] == {"Read": 1, "Edit": 1, "Glob": 1, "Grep": 1}
    assert parsed["result"] == {"is_error": False, "subtype": "success"}


@pytest.mark.parametrize(
    ("tools", "servers", "expected"),
    [
        ([("mcp__aiworkhub_manager_bootstrap", {})], (), "mcp_tool:mcp__aiworkhub_manager_bootstrap"),
        ([("Read", {"file_path": "OUTSIDE"})], (), "path_outside_room:Read"),
        ([("Read", {"file_path": "../sibling.txt"})], (), "path_outside_room:Read"),
        ([("Glob", {"pattern": "../*.py"})], (), "path_outside_room:Glob"),
        ([("Grep", {"pattern": "x", "path": "~/.ssh"})], (), "path_outside_room:Grep"),
        ([], ("aiworkhub",), "mcp_server_present"),
    ],
)
def test_stream_with_an_mcp_tool_or_a_path_outside_the_room_is_contaminated(mu, tmp_path, tools, servers, expected):
    room = tmp_path / "room"
    room.mkdir()
    tools = [(name, {k: str(tmp_path / "other.txt") if v == "OUTSIDE" else v for k, v in inp.items()}) for name, inp in tools]
    parsed = mu.parse_stream(_stream(tmp_path / "s.jsonl", _events(room, *tools, servers=servers)), room)
    assert any(reason.startswith(expected) for reason in parsed["contamination"]), parsed["contamination"]


FAKE_CLAUDE = r'''
import json, os, sys, time

scenario = os.environ["FAKE_SCENARIO"]
prompt = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "w", encoding="utf-8") as handle:
    json.dump({"argv": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd(), "env": sorted(os.environ)}, handle)


def emit(event):
    print(json.dumps(event), flush=True)


def tool(name, **tool_input):
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": tool_input}]}})


emit({"type": "system", "subtype": "init", "tools": ["Read", "Edit"], "mcp_servers": []})
if scenario == "hang":
    time.sleep(120)
if scenario == "mcp":
    tool("mcp__aiworkhub_manager_bootstrap")
else:
    with open(os.path.join("pkg", "calc.py"), "w", encoding="utf-8") as handle:
        handle.write("def add(a, b):\n    return a + b\n")
    tool("Edit", file_path="pkg/calc.py")
emit({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.42,
      "usage": {"input_tokens": 10, "output_tokens": 5}})
'''


@pytest.fixture()
def fake_claude(mu, tmp_path, monkeypatch):
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE, encoding="utf-8")
    log = tmp_path / "claude_log.json"
    monkeypatch.setattr(mu, "claude_command", lambda: [sys.executable, str(script)])
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("AIWORKHUB_REPO", str(tmp_path))
    monkeypatch.setenv("CLAUDECODE", "1")
    return log


def test_a0_runs_the_bare_model_in_a_room_and_is_scored(mu, world, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_SCENARIO", "fix")
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A0"), SETTINGS, mu.run_a0, "d")
    assert record["status"] == "delivered" and record["solved"] and not record["contaminated"]
    assert record["cost_usd"] == 0.42 and record["tokens"] == {"input_tokens": 10, "output_tokens": 5}
    assert record["tool_calls"] == {"Edit": 1} and record["accepted"] is False
    seen = json.loads(fake_claude.read_text(encoding="utf-8"))
    assert seen["prompt"] == mu.build_prompt(mu.contract(task))
    assert "--safe-mode" in seen["argv"] and "--strict-mcp-config" in seen["argv"]
    assert Path(seen["cwd"]).name == "room" and Path(seen["cwd"]).parent.parent == mu.rooms_base()
    assert "AIWORKHUB_REPO" not in seen["env"] and "CLAUDECODE" not in seen["env"]


def test_a0_with_an_mcp_tool_is_contaminated_and_not_scored(mu, world, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_SCENARIO", "mcp")
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A0"), SETTINGS, mu.run_a0, "d")
    assert record["status"] == "contaminated" and record["contaminated"] and not record["scored"]
    assert record["contamination"] == ["mcp_tool:mcp__aiworkhub_manager_bootstrap"]


def test_a0_past_the_deadline_is_a_recorded_timeout(mu, world, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_SCENARIO", "hang")
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A0"), {**SETTINGS, "deadline": 2}, mu.run_a0, "d")
    assert record["status"] == "timeout" and not record["solved"] and not record["scored"]


def test_a0_without_the_claude_cli_is_a_failed_unit_that_cost_nothing(mu, world, monkeypatch):
    monkeypatch.setattr(mu.shutil, "which", lambda _name: None)
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A0"), SETTINGS, mu.run_a0, "d")
    assert record["status"] == "failed" and record["reason"] == "claude_cli_not_found" and record["cost_usd"] == 0.0


# --------------------------------------------------------------------------
# A3: the canary as a subprocess
# --------------------------------------------------------------------------


FAKE_CANARY = r'''
import argparse, json, os, subprocess, sys

parser = argparse.ArgumentParser()
for name in ("--source", "--launch-card", "--runner", "--adapter-id", "--model", "--deadline-seconds", "--out"):
    parser.add_argument(name)
parser.add_argument("--keep", action="store_true")
args = parser.parse_args()
scenario = os.environ["FAKE_SCENARIO"]
run_id = "20260101T000000Z-ab12cd34"
room = os.path.join(os.environ["FAKE_ROOM_BASE"], run_id, "repo")
os.makedirs(os.path.dirname(room))


def git(*cmd):
    argv = ["git", "-C", room, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *cmd]
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()


subprocess.run(["git", "clone", "-q", args.source, room], check=True, capture_output=True)
commit = None
if scenario in ("accepted_fixed", "accepted_wrong"):
    path = os.path.join(room, "pkg", "calc.py")
    if scenario == "accepted_fixed":
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def add(a, b):\n    return a + b\n")
    else:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n# touched\n")
    git("add", "-A")
    git("commit", "-q", "-m", "accept")
    commit = git("rev-parse", "HEAD")
    with open(os.path.join(room, "AGENTS.md"), "w", encoding="utf-8") as handle:
        handle.write("AIWorkHub's own setup, not the model's change\n")
with open(args.launch_card, encoding="utf-8") as handle:
    card = json.load(handle)
outcome = {
    "decision": "accepted" if commit else "declined", "accepted_commit": commit,
    "decline_reasons": [] if commit else ["risk_tier_high"], "cost_usd": 1.5, "tokens": 1234,
    "elapsed_seconds": {"create_launch": 1.0, "worker": 10.0, "review": 2.0, "accept": 0.5},
}
steps = [{"name": "card", "state": "pass", "reason": ""}]
if scenario == "card_refused":
    outcome = {"decision": None, "accepted_commit": None, "request_ids": [], "cost_usd": None}
    steps.append({"name": "outcome_card", "state": "fail", "reason": "task_create_refused:why"})
with open(args.out, "w", encoding="utf-8") as handle:
    json.dump({"run_id": run_id, "outcome": outcome, "steps": steps}, handle)
with open(os.environ["FAKE_LOG"], "w", encoding="utf-8") as handle:
    json.dump({"argv": sys.argv[1:], "card": card, "env": sorted(os.environ)}, handle)
'''


@pytest.fixture()
def fake_canary(mu, tmp_path, monkeypatch):
    script = tmp_path / "fake_canary.py"
    script.write_text(FAKE_CANARY, encoding="utf-8")
    log = tmp_path / "canary_log.json"
    monkeypatch.setattr(mu, "CANARY_SCRIPT", script)
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("FAKE_ROOM_BASE", str(mu.canary.room_base()))
    monkeypatch.setenv("AIWORKHUB_REPO", str(tmp_path))
    return log


@pytest.mark.parametrize(
    ("scenario", "status", "solved", "false_accept"),
    [
        ("accepted_fixed", "delivered", True, False),
        ("accepted_wrong", "delivered", False, True),
        ("declined", "not_delivered", False, False),
    ],
)
def test_a3_takes_decision_cost_and_time_from_the_canary_artifact(
    mu, world, fake_canary, monkeypatch, scenario, status, solved, false_accept
):
    monkeypatch.setenv("FAKE_SCENARIO", scenario)
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A3"), SETTINGS, mu.run_a3, "d")
    assert record["status"] == status and record["solved"] is solved and record["false_accept"] is false_accept
    assert record["cost_usd"] == 1.5 and record["tokens"] == 1234 and record["seconds"] == 13.5
    assert record["accepted"] is (scenario != "declined") and record["scored"] is (status == "delivered")
    if scenario == "declined":
        assert record["reason"] == "declined:risk_tier_high"
    else:
        assert record["accepted_commit"]
        assert record["changed_paths"] == ["pkg/calc.py"] and record["outside_allowed_writes"] == []
    seen = json.loads(fake_canary.read_text(encoding="utf-8"))
    argv = seen["argv"]
    for flag in ("--source", "--launch-card", "--runner", "--adapter-id", "--model", "--deadline-seconds", "--out"):
        assert flag in argv
    assert "--keep" in argv and argv[argv.index("--model") + 1] == "m-a" and argv[argv.index("--runner") + 1] == "r"
    assert argv[argv.index("--adapter-id") + 1] == "claude_cli" and argv[argv.index("--deadline-seconds") + 1] == "60"
    mu.canary._validate_card(seen["card"])
    assert seen["card"] == mu.build_card(mu.contract(task))
    assert "AIWORKHUB_REPO" not in seen["env"]
    assert not (mu.canary.room_base() / "20260101T000000Z-ab12cd34").exists()


def test_a3_without_an_artifact_is_a_failed_unit(mu, world, tmp_path, monkeypatch):
    script = tmp_path / "silent.py"
    script.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
    monkeypatch.setattr(mu, "CANARY_SCRIPT", script)
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A3"), SETTINGS, mu.run_a3, "d")
    assert record["status"] == "failed" and record["reason"] == "canary_artifact_missing:exit_2"
    script.write_text("import sys\nprint('refused: source_x:why', file=sys.stderr)\nsys.exit(2)\n", encoding="utf-8")
    record = mu.execute_unit(task, _unit_of(mu, task, "A3"), SETTINGS, mu.run_a3, "d")
    assert record["reason"] == "canary_refused:source_x:why" and record["cost_usd"] == 0


def test_a3_that_never_reaches_a_decision_names_the_step_that_stopped_it(mu, world, fake_canary, monkeypatch):
    monkeypatch.setenv("FAKE_SCENARIO", "card_refused")
    task = mu.validate_task(make_task(world))
    record = mu.execute_unit(task, _unit_of(mu, task, "A3"), SETTINGS, mu.run_a3, "d")
    assert record["status"] == "failed" and not record["solved"]
    assert record["reason"] == "no_decision:outcome_card:task_create_refused:why"
    assert record["cost_usd"] == 0  # no worker was launched


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------


def _unit(mu, model, arm, task, solved, *, cost=1.0, seconds=10.0, status=None, accepted=None, contamination=None) -> dict:
    status = status or ("contaminated" if contamination else "delivered")
    return {
        "schema_id": mu.UNIT_SCHEMA, "unit_id": f"{task}__{model}__r1__{arm}", "task_id": task, "model": model, "arm": arm,
        "repeat": 1, "status": status, "solved": solved, "contaminated": bool(contamination),
        "contamination": contamination or [], "cost_usd": cost, "seconds": seconds,
        "accepted": (arm == "A3" and status == "delivered") if accepted is None else accepted,
        "outside_allowed_writes": [], "score": {"ran": True} if status == "delivered" else None,
    }


def _pairs(mu, model, a0_solved, a3_solved, n, *, a0_cost=0.5, a3_cost=2.0) -> list[dict]:
    units = []
    for i in range(n):
        units.append(_unit(mu, model, "A0", f"t{i:02d}", i < a0_solved, cost=a0_cost, seconds=30.0))
        units.append(_unit(mu, model, "A3", f"t{i:02d}", i < a3_solved, cost=a3_cost, seconds=100.0))
    return units


def test_report_gives_uplift_spread_leveling_and_false_accepts(mu):
    from aiworkhub.reviewer_eval import wilson_interval

    assert mu.wilson_interval is wilson_interval
    units = _pairs(mu, "m-strong", 9, 11, 12) + _pairs(mu, "m-weak", 3, 9, 12, a0_cost=0.25, a3_cost=1.0)
    units.append(_unit(mu, "m-strong", "A0", "t12", False, status="timeout", cost=None, seconds=60.0))
    units.append(_unit(mu, "m-weak", "A0", "t13", True, contamination=["mcp_tool:mcp__x"]))
    weak_unknown = next(u for u in units if u["unit_id"] == "t11__m-weak__r1__A3")
    weak_unknown["cost_usd"] = None
    report = mu.build_report(units)
    strong, weak = report["models"]["m-strong"], report["models"]["m-weak"]
    assert report["units"] == 50 and report["counted"] == 49 and report["ceiling"] is False
    assert strong["uplift"]["status"] == "OK" and strong["uplift"]["value"] == round(2 / 12, 6)
    assert weak["uplift"]["value"] == 0.5 and strong["pairs"] == 12
    # Intention to treat: the timeout stays in the denominator; pairs only use complete ones.
    assert strong["arms"]["A0"]["started"] == 13 and strong["arms"]["A0"]["solved"] == 9
    assert strong["arms"]["A0"]["wilson95"] == list(wilson_interval(9, 13))
    assert strong["arms"]["A3"]["wilson95"] == list(wilson_interval(11, 12))
    assert strong["arms"]["A0"]["statuses"] == {"delivered": 12, "timeout": 1}
    assert strong["arms"]["A0"]["cost_median_usd"] == 0.5 and strong["arms"]["A0"]["cost_unknown"] == 1
    assert weak["arms"]["A3"]["cost_median_usd"] == 1.0 and weak["arms"]["A3"]["cost_known"] == 11
    assert weak["arms"]["A0"]["started"] == 12 and strong["arms"]["A3"]["seconds_median"] == 100.0
    across = report["across_models"]
    assert across["status"] == "OK"
    assert across["spread_a0"] == 0.5 and across["spread_a3"] == round(2 / 12, 6)
    assert across["leveling"] == round(0.5 - 2 / 12, 6)
    assert strong["false_accept"] == {"count": 1, "accepted": 12, "unscored": 0}
    assert weak["false_accept"] == {"count": 3, "accepted": 12, "unscored": 0}
    assert report["false_accept"] == {"count": 4, "accepted": 24, "unscored": 0}
    assert [c["unit_id"] for c in report["contaminated"]] == ["t13__m-weak__r1__A0"]
    assert weak["contaminated"][0]["reasons"] == ["mcp_tool:mcp__x"]
    text = mu.render_report(report)
    assert "uplift +0.167" in text and "leveling +0.333" in text and "contaminated t13__m-weak__r1__A0" in text
    assert "INSUFFICIENT" not in text and "ceiling" not in text


def test_an_accept_the_hidden_tests_never_judged_is_not_a_false_accept(mu, world):
    task = mu.validate_task(make_task(world, test_argv=["no-such-program-nf03215"]))

    def deliver(ctx):
        return {"status": "delivered", "decision": "accepted", "tree": ctx.start_repo}

    record = mu.execute_unit(task, _unit_of(mu, task, "A3"), SETTINGS, deliver, "d")
    assert record["accepted"] and record["score"]["ran"] is False and not record["false_accept"]
    lost = _unit(mu, "m-a", "A3", "t0", False, status="failed", accepted=True)
    report = mu.build_report([record, lost, _unit(mu, "m-a", "A3", "t1", False)])
    assert report["false_accept"] == {"count": 1, "accepted": 3, "unscored": 2}
    assert "false accept 1/3 accepted, 2 not scored" in mu.render_report(report)


def test_below_ten_pairs_uplift_and_leveling_read_insufficient_with_counts(mu):
    units = _pairs(mu, "m-a", 5, 9, 9) + _pairs(mu, "m-b", 5, 9, 12)
    report = mu.build_report(units)
    assert report["models"]["m-a"]["uplift"] == {"status": "INSUFFICIENT", "pairs": 9, "needed": 10}
    assert report["models"]["m-b"]["uplift"]["status"] == "OK"
    assert report["across_models"] == {"status": "INSUFFICIENT", "pairs": {"m-a": 9, "m-b": 12}, "needed": 10, "models": 2}
    text = mu.render_report(report)
    assert "uplift INSUFFICIENT: 9 complete pairs" in text
    assert "spread/leveling INSUFFICIENT" in text
    single = mu.build_report(_pairs(mu, "m-a", 5, 9, 12))
    assert single["models"]["m-a"]["uplift"]["status"] == "OK" and single["across_models"]["status"] == "INSUFFICIENT"


def test_unpaired_units_are_not_pairs(mu):
    units = [u for u in _pairs(mu, "m-a", 5, 9, 12) if not (u["arm"] == "A3" and u["task_id"] == "t00")]
    assert mu.build_report(units)["models"]["m-a"]["pairs"] == 11


def test_ceiling_is_named_only_when_something_was_solved_everywhere(mu):
    everything = mu.build_report(_pairs(mu, "m-a", 12, 12, 12))
    assert everything["ceiling"] is True and "ceiling" in mu.render_report(everything)
    nothing = mu.build_report([])
    assert nothing["ceiling"] is False and nothing["units"] == 0
    assert mu.build_report(_pairs(mu, "m-a", 11, 12, 12))["ceiling"] is False


def test_report_command_reads_unit_files_and_writes_json(mu, tmp_path, capsys):
    out = tmp_path / "out"
    for unit in _pairs(mu, "m-a", 5, 9, 12):
        (out / "units").mkdir(parents=True, exist_ok=True)
        (out / "units" / f"{unit['unit_id']}.json").write_text(json.dumps(unit), encoding="utf-8")
    assert mu.main(["report", str(out)]) == 0
    text = capsys.readouterr().out
    assert "m-a" in text and "uplift +0.333 over 12 pairs" in text
    stored = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert stored["models"]["m-a"]["uplift"]["value"] == round(4 / 12, 6)
    assert mu.main(["report", str(tmp_path / "empty")]) == 2


def test_an_unreadable_unit_file_is_a_named_refusal_not_a_skip(mu, tmp_path, capsys):
    out = tmp_path / "out"
    (out / "units").mkdir(parents=True)
    (out / "units" / "broken.json").write_text("{nope", encoding="utf-8")
    with pytest.raises(mu.Refused) as caught:
        mu.load_units(out)
    assert caught.value.name == "unit_file_unreadable"
    (out / "units" / "broken.json").write_text(json.dumps({"schema_id": "other"}), encoding="utf-8")
    assert mu.main(["report", str(out)]) == 2
    assert "unit_file_invalid" in capsys.readouterr().err


# --------------------------------------------------------------------------
# Documentation
# --------------------------------------------------------------------------


def test_the_benchmark_doc_names_the_three_commands_and_keeps_crlf():
    data = DOC.read_bytes()
    # The checkout decides the ending (CRLF on Windows, LF elsewhere); a mix is the defect.
    assert data.count(b"\r\n") in (0, data.count(b"\n")), "mixed line endings in the file"
    text = data.decode("utf-8")
    for needle in ("scripts/model_uplift.py", "qualify", "run", "report", "ceiling", "INSUFFICIENT", "hidden_tests", "test_argv"):
        assert needle in text
