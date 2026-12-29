"""NF-2026-02933: a pre-existing platform skip the host reproduces is not a candidate failure.

Measured on needfix-NF-2026-02932: a candidate-changed test file held canonical
``skipif(os.name == "nt", reason="bubblewrap is a Linux sandbox")`` skips.  The
sandbox hint (NF-2026-02630) routed them to the host, the Windows host skipped
them for the same platform reason, and the stage failed an exit-0 run.  Such a
skip -- its source line byte-identical in the canonical base and naming the
reason -- is now a ``known_unknown`` ``host_platform_skip`` judged by the
returncode; a skip line the candidate added or changed still fails closed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import validation_runner, validation_skip_audit as audit

REQUEST = "req_nf02933_0123456789"
TASK = "TASK_NF02933"
TEST_FILE = "tests/test_launch_isolated.py"
COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {TEST_FILE}"
CARD: dict[str, Any] = {"task_id": TASK, "validation": [COMMAND]}
REASON = "bubblewrap is a Linux sandbox"
SKIP_LINE = f'@pytest.mark.skipif(os.name == "nt", reason="{REASON}")'
BASE_SOURCE = f"""\
import os

import pytest


{SKIP_LINE}
def test_bubblewrap_mount():
    assert True
"""
SKIP_LINENO = 6
# The candidate changed the file (a new test) but not the skip line.
CANDIDATE_SOURCE = BASE_SOURCE + "\n\ndef test_added_by_the_candidate():\n    assert True\n"
LOCATION = f"{TEST_FILE}:{SKIP_LINENO}"
SKIP_OUTPUT = f"""\
s.
=========================== short test summary info ===========================
SKIPPED [1] {LOCATION}: {REASON}
1 passed, 1 skipped in 0.10s
"""
HOST_GREEN = "..\n2 passed in 0.10s\n"
HOST_RED = f"""\
.F
=========================== short test summary info ===========================
FAILED {TEST_FILE}::test_added_by_the_candidate - assert 0
1 failed, 1 passed in 0.10s
"""
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _row(stdout: str) -> dict[str, Any]:
    return {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "sandbox_backend": "windows_appcontainer",
        "stdout_tail": stdout,
        **validation_runner.pytest_validation_evidence(stdout, 0),
    }


def _routed_row() -> dict[str, Any]:
    """The lane row: the hint skip in the candidate-changed file routes it to the host."""
    row = audit.apply_env_skip_audit(_row(SKIP_OUTPUT), SKIP_OUTPUT, changed_paths=lambda: (TEST_FILE,))
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [TEST_FILE]
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND
    return row


def _evidence() -> dict[str, Any]:
    return {"validation": [_routed_row()], "changed_path_hashes": {TEST_FILE: "0" * 64}}


def _spec() -> hvs.HostStageSpec:
    spec = hvs.parse_host_spec(hvs.card_with_env_skip_host_commands(CARD, [_routed_row()]))
    assert spec is not None
    return spec


class _Stage:
    """The real stage on a fake candidate tree whose host runner prints *output*."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tree = root / "cand_tree"
        self.db = root / "runtime" / "hub.sqlite"
        self.output = SKIP_OUTPUT
        self.returncode = 0
        self.extra: dict[str, Any] = {}

    def build_candidate(self) -> hvs.TreeHandle:
        (self.tree / "tests").mkdir(parents=True, exist_ok=True)
        return hvs.TreeHandle(path=self.tree, record={}, changed=lambda: [], cleanup=lambda: None)

    def ops(self) -> hvs.TreeOps:
        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(build_candidate=self.build_candidate, build_base=build_base)

    def runner(self, argv, cwd):  # noqa: ANN001, ARG002
        return {
            "argv": list(argv),
            "returncode": self.returncode,
            "timed_out": False,
            "stdout_tail": self.output,
            "stderr_tail": "",
            **self.extra,
        }

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.update(
            tree_ops=self.ops(),
            runner=self.runner,
            python="python",
            db_path=self.db,
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )
        return _REAL_RUN_HOST_STAGE(**kwargs)


def _write(root: Path, text: str) -> None:
    target = root / TEST_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Stage:
    fake = _Stage(tmp_path)
    monkeypatch.setattr(hvs, "run_host_stage", fake)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda *_a, **_kw: fake.ops())
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: fake.db)
    return fake


def _candidate(root: Path) -> Path:
    return root / "candidate"


def _workspace(root: Path) -> Any:
    from types import SimpleNamespace

    candidate = _candidate(root)
    candidate.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=(TEST_FILE,),
        repo=root,
        home=root / "home",
    )


def _run(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    evidence = _evidence()
    result = hvs.run_env_skip_stage_before_review(root, CARD, REQUEST, TASK, _workspace(root), evidence)
    assert result is not None
    return result, hvs.env_skip_run_record(CARD, evidence, result)


# ------------------------------------------------- (1) pre-existing platform skip: passed


def test_preexisting_platform_skip_the_host_reproduces_passes_as_known_unknown(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE)  # the canonical base
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)  # the sealed candidate changed the file
    result, record = _run(tmp_path)
    assert result["state"] == "passed"
    (host_row,) = result["host_commands"]
    expected = [{"location": LOCATION, "reason": REASON}]
    assert host_row[audit.HOST_PLATFORM_SKIPS] == expected
    assert record["state"] == "passed"
    assert record["passed"] == [TEST_FILE] and record["failed"] == []
    (known,) = record["known_unknown"]
    assert known["kind"] == audit.HOST_PLATFORM_SKIP == "host_platform_skip"
    assert known["skips"] == expected
    assert hvs.env_skip_failure_rows(CARD, _evidence(), result) == []


def test_preexisting_platform_skip_with_a_red_returncode_is_still_failed(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE)
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    stage.output, stage.returncode = SKIP_OUTPUT + HOST_RED, 1
    result, record = _run(tmp_path)
    assert result["state"] == "failed"
    assert record["failed"] and record["passed"] == []
    (row,) = hvs.env_skip_failure_rows(CARD, _evidence(), result)
    assert row["returncode"] == 1 and row["host_returncode"] == 1


# --------------------------------------------- (2) candidate-added or changed skip: failed


@pytest.mark.parametrize(
    "base",
    [
        # the candidate added the skip line: the base test had none
        BASE_SOURCE.replace(SKIP_LINE + "\n", ""),
        # the candidate changed the skip line's condition
        BASE_SOURCE.replace('os.name == "nt"', 'sys.platform == "win32"'),
        # the candidate changed the reason
        BASE_SOURCE.replace(REASON, "bubblewrap needs Linux"),
    ],
    ids=["added", "condition_changed", "reason_changed"],
)
def test_candidate_added_or_changed_skip_line_still_fails_closed(tmp_path, stage, base):
    _write(tmp_path, base)
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    result, record = _run(tmp_path)
    assert result["state"] == "failed"
    assert audit.HOST_PLATFORM_SKIPS not in result["host_commands"][0]
    assert record["failed"] == [TEST_FILE] and record["passed"] == []
    assert "known_unknown" not in record
    (row,) = hvs.env_skip_failure_rows(CARD, _evidence(), result)
    assert row["returncode"] == 1 and row["host_returncode"] == 0


def test_a_runner_supplied_platform_skip_list_never_survives(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE.replace(SKIP_LINE + "\n", ""))
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    stage.extra = {audit.HOST_PLATFORM_SKIPS: [{"location": LOCATION, "reason": REASON}]}
    result, record = _run(tmp_path)
    assert result["state"] == "failed"
    assert audit.HOST_PLATFORM_SKIPS not in result["host_commands"][0]
    assert "known_unknown" not in record


# --------------------------------------- (3) host does not reproduce: plain returncode


@pytest.mark.parametrize(
    ("output", "returncode", "state"), [(HOST_GREEN, 0, "passed"), (HOST_RED, 1, "failed")]
)
def test_skip_the_host_does_not_reproduce_gets_the_plain_returncode_judgment(
    tmp_path, stage, output, returncode, state
):
    _write(tmp_path, BASE_SOURCE)
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    stage.output, stage.returncode = output, returncode
    result, record = _run(tmp_path)
    assert result["state"] == state
    assert audit.HOST_PLATFORM_SKIPS not in result["host_commands"][0]
    assert "known_unknown" not in record


# ------------------------------------------------- (4) unknown or unreadable: failed


def _host_row(stdout: str = SKIP_OUTPUT) -> dict[str, Any]:
    return {"returncode": 0, "stdout_tail": stdout, "stderr_tail": ""}


def test_unreadable_base_fails_closed(tmp_path):
    spec = _spec()
    argv = spec.commands[0]
    candidate, base = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, CANDIDATE_SOURCE)
    (base / TEST_FILE).mkdir(parents=True)  # a directory where the base file should be
    row = _host_row()
    assert hvs.host_platform_skips(spec, argv, row, candidate, base) == []
    hvs._record_platform_skips(spec, argv, row, candidate, base)
    assert audit.HOST_PLATFORM_SKIPS not in row
    assert hvs.host_command_failed(spec, argv, row) is True


@pytest.mark.parametrize(
    "case", ["base_unknown", "base_missing", "candidate_missing", "oversized", "line_out_of_range"]
)
def test_unknown_base_or_unreadable_file_is_never_preexisting(tmp_path, monkeypatch, case):
    spec = _spec()
    argv = spec.commands[0]
    candidate, base = _candidate(tmp_path), tmp_path / "base"
    if case != "candidate_missing":
        _write(candidate, CANDIDATE_SOURCE)
    if case != "base_missing":
        _write(base, BASE_SOURCE)
    base_root: Path | None = None if case == "base_unknown" else base
    stdout = SKIP_OUTPUT
    if case == "oversized":
        monkeypatch.setattr(audit, "MAX_SKIP_SOURCE_BYTES", 16)
    if case == "line_out_of_range":
        stdout = SKIP_OUTPUT.replace(LOCATION, f"{TEST_FILE}:999")
    row = _host_row(stdout)
    assert hvs.host_platform_skips(spec, argv, row, candidate, base_root) == []
    assert hvs.host_command_failed(spec, argv, row) is True


def test_the_unit_rule_matches_the_stage(tmp_path):
    spec = _spec()
    argv = spec.commands[0]
    candidate, base = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, CANDIDATE_SOURCE)
    _write(base, BASE_SOURCE)
    row = _host_row()
    hvs._record_platform_skips(spec, argv, row, candidate, base)
    assert row[audit.HOST_PLATFORM_SKIPS] == [{"location": LOCATION, "reason": REASON}]
    assert hvs.host_command_failed(spec, argv, row) is False
    # Without the stage's own record the same output still fails (NF-2026-02630).
    assert hvs.host_command_failed(spec, argv, _host_row()) is True


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        (LOCATION, "requires host"),  # a marker reason is a real environment skip
        (TEST_FILE, REASON),  # module-level: no line to compare
        (f"tests/test_other.py:{SKIP_LINENO}", REASON),  # not a routed file
        (LOCATION, audit.SKIP_REASONS_UNREADABLE),
        (LOCATION, "needs a posix platform"),  # no sandbox hint: not this rule's skip
    ],
)
def test_only_a_routed_hint_skip_with_a_line_can_be_preexisting(tmp_path, location, reason):
    candidate, base = _candidate(tmp_path), tmp_path / "base"
    marker_line = SKIP_LINE.replace(REASON, reason)
    _write(candidate, CANDIDATE_SOURCE.replace(SKIP_LINE, marker_line))
    _write(base, BASE_SOURCE.replace(SKIP_LINE, marker_line))
    assert not audit.is_preexisting_platform_skip(location, reason, {TEST_FILE}, candidate, base)


def test_marker_reason_with_an_identical_line_still_fails_the_stage(tmp_path):
    marker = "requires host sandbox"
    output = SKIP_OUTPUT.replace(REASON, marker)
    spec = _spec()
    argv = spec.commands[0]
    candidate, base = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, CANDIDATE_SOURCE.replace(REASON, marker))
    _write(base, BASE_SOURCE.replace(REASON, marker))
    row = _host_row(output)
    hvs._record_platform_skips(spec, argv, row, candidate, base)
    assert audit.HOST_PLATFORM_SKIPS not in row
    assert hvs.host_command_failed(spec, argv, row) is True


def test_measured_pytest_skip_call_line_is_preexisting(tmp_path):
    """The other measured shape: ``pytest.skip(reason)`` reported at its own line."""
    call = f'        pytest.skip("{REASON}")'
    base_text = f"import os\nimport pytest\n\n\ndef test_x(backend):\n    if os.name == 'nt':\n{call}\n"
    candidate_text = base_text + "\n\ndef test_new():\n    pass\n"
    candidate, base = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, candidate_text)
    _write(base, base_text)
    assert audit.is_preexisting_platform_skip(f"{TEST_FILE}:7", REASON, {TEST_FILE}, candidate, base)
    assert not audit.is_preexisting_platform_skip(f"{TEST_FILE}:6", REASON, {TEST_FILE}, candidate, base)


def test_skip_decorator_copied_onto_a_new_test_still_fails_closed(tmp_path, stage):
    """A copied pre-existing skip line hides the candidate's new test: never exempt."""
    copied = BASE_SOURCE + f"\n\n{SKIP_LINE}\ndef test_copied_by_the_candidate():\n    assert True\n"
    _write(tmp_path, BASE_SOURCE)
    _write(_candidate(tmp_path), copied)
    stage.output = f"""\
ss
=========================== short test summary info ===========================
SKIPPED [1] {LOCATION}: {REASON}
SKIPPED [1] {TEST_FILE}:11: {REASON}
2 skipped in 0.10s
"""
    result, record = _run(tmp_path)
    assert result["state"] == "failed"
    assert audit.HOST_PLATFORM_SKIPS not in result["host_commands"][0]
    assert "known_unknown" not in record
    assert record["failed"] == [TEST_FILE]


# --------------------------- NF-2026-03337: a fixture skip reported at the test's def line

FIXTURE_DECORATOR = "@pytest.fixture(autouse=True)"
FIXTURE_SKIP = f'        pytest.skip("{REASON}")'


def _fixture_source(*, decorator: str = FIXTURE_DECORATOR, body: str = FIXTURE_SKIP, tests: str = "") -> str:
    return (
        "import os\nimport pytest\n\n\n"
        f"{decorator}\ndef _gate():\n    if os.name == 'nt':\n{body}\n\n\n"
        f"def test_old():\n    assert True\n{tests}"
    )


def _fixture_verdict(tmp_path, candidate_text, base_text, location):
    _write(_candidate(tmp_path), candidate_text)
    _write(tmp_path / "base", base_text)
    return audit.is_preexisting_platform_skip(
        location, REASON, {TEST_FILE}, _candidate(tmp_path), tmp_path / "base"
    )


OLD_DEF_LOCATION = f"{TEST_FILE}:11"
EDITED_TEST = "\n\ndef test_edited():\n    assert True\n"


def test_old_fixture_skip_at_the_def_line_is_preexisting_when_another_test_is_edited(tmp_path):
    base = _fixture_source()
    assert base.splitlines()[10].startswith("def test_old")
    assert _fixture_verdict(tmp_path, _fixture_source(tests=EDITED_TEST), base, OLD_DEF_LOCATION)


def test_fixture_skip_at_a_def_line_new_in_the_candidate_is_not_preexisting(tmp_path):
    base = _fixture_source()
    candidate = _fixture_source(tests=EDITED_TEST)
    new_line = candidate.splitlines().index("def test_edited():") + 1
    assert not _fixture_verdict(tmp_path, candidate, base, f"{TEST_FILE}:{new_line}")


def test_fixture_skip_with_a_changed_fixture_body_is_not_preexisting(tmp_path):
    changed = FIXTURE_SKIP + "  # changed"
    candidate = _fixture_source(body=changed, tests=EDITED_TEST)
    assert not _fixture_verdict(tmp_path, candidate, _fixture_source(), OLD_DEF_LOCATION)


@pytest.mark.parametrize("decorator", [FIXTURE_DECORATOR, '@pytest.fixture(scope="session")'])
def test_fixture_skip_with_a_changed_fixture_decorator_is_not_preexisting(tmp_path, decorator):
    base = _fixture_source(decorator="@pytest.fixture")
    candidate = _fixture_source(decorator=decorator, tests=EDITED_TEST)
    assert not _fixture_verdict(tmp_path, candidate, base, OLD_DEF_LOCATION)


def test_fixture_skip_with_a_second_skip_statement_of_the_same_reason_is_not_preexisting(tmp_path):
    second = f'\n\ndef test_second():\n    pytest.skip("{REASON}")\n'
    candidate = _fixture_source(tests=second)
    assert not _fixture_verdict(tmp_path, candidate, _fixture_source(), OLD_DEF_LOCATION)


def test_fixture_skip_whose_reason_is_in_no_skip_statement_is_not_preexisting(tmp_path):
    body = "        return None"
    candidate = _fixture_source(body=body, tests=EDITED_TEST)
    assert not _fixture_verdict(tmp_path, candidate, _fixture_source(body=body), OLD_DEF_LOCATION)


def test_fixture_skip_in_a_file_with_a_syntax_error_is_not_preexisting(tmp_path):
    candidate = _fixture_source(tests="\n\ndef broken(:\n")
    assert not _fixture_verdict(tmp_path, candidate, _fixture_source(), OLD_DEF_LOCATION)
