"""NF-2026-02989: multi-line pre-existing skipif marks and every routed command runs.

Measured on request b5223efb42104328b951d52b706e6c0a: the host run exited 0
(329 passed, 53 skipped) yet the row was stored rc 1 with no
``host_platform_skips``: ``pytest -rs`` reports a ``skipif`` mark at its first
decorator line (``@pytest.mark.skipif(``) while the reason sits on a later line
of the same statement, so the single-line rule never matched.  The stage also
broke at that first "failed" command, so the second routed command never ran,
and the failure row named nothing but a passing tail.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import validation_failed_packet, validation_runner, validation_skip_audit as audit

REQUEST = "req_nf02989_0123456789"
TASK = "TASK_NF02989"
TEST_FILE = "tests/test_worker_workspace_like.py"
OTHER_FILE = "tests/test_validation_tree_like.py"
COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {TEST_FILE}"
OTHER_COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {OTHER_FILE}"
CARD: dict[str, Any] = {"task_id": TASK, "validation": [COMMAND]}
TWO_CARD: dict[str, Any] = {"task_id": TASK, "validation": [COMMAND, OTHER_COMMAND]}
REASON = "bubblewrap is a Linux sandbox"
SKIP_BLOCK = f"""\
@pytest.mark.skipif(
    os.name == "nt",
    reason="{REASON}",
)
"""
BASE_SOURCE = f"""\
import os

import pytest


{SKIP_BLOCK}def test_bubblewrap_mount():
    assert True
"""
SKIP_LINENO = 6  # the first decorator line; the reason sits on line 8
CANDIDATE_SOURCE = BASE_SOURCE + "\n\ndef test_added_by_the_candidate():\n    assert True\n"
LOCATION = f"{TEST_FILE}:{SKIP_LINENO}"


def _skip_output(location: str = LOCATION, reason: str = REASON) -> str:
    return f"""\
s.
=========================== short test summary info ===========================
SKIPPED [1] {location}: {reason}
1 passed, 1 skipped in 0.10s
"""


SKIP_OUTPUT = _skip_output()
GREEN = ".\n1 passed in 0.10s\n"
OTHER_RED = f"""\
F
=========================== short test summary info ===========================
FAILED {OTHER_FILE}::test_other - assert 0
1 failed in 0.10s
"""
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _routed_row(command: str, test_file: str) -> dict[str, Any]:
    """A lane row whose hint skip in the candidate-changed *test_file* routes *command*."""
    output = _skip_output(f"{test_file}:{SKIP_LINENO}")
    row = {
        "command": command,
        "declared_command": command,
        "returncode": 0,
        "sandbox_backend": "windows_appcontainer",
        "stdout_tail": output,
        **validation_runner.pytest_validation_evidence(output, 0),
    }
    routed = audit.apply_env_skip_audit(row, output, changed_paths=lambda: (TEST_FILE, OTHER_FILE))
    assert routed[audit.HOST_STAGE_COMMAND] == command
    return routed


def _evidence(two: bool = False) -> dict[str, Any]:
    rows = [_routed_row(COMMAND, TEST_FILE)]
    hashes = {TEST_FILE: "0" * 64}
    if two:
        rows.append(_routed_row(OTHER_COMMAND, OTHER_FILE))
        hashes[OTHER_FILE] = "1" * 64
    return {"validation": rows, "changed_path_hashes": hashes}


def _spec() -> hvs.HostStageSpec:
    spec = hvs.parse_host_spec(
        hvs.card_with_env_skip_host_commands(CARD, [_routed_row(COMMAND, TEST_FILE)])
    )
    assert spec is not None
    return spec


class _Stage:
    """The real stage on a fake candidate tree; the host runner answers per routed file."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tree = root / "cand_tree"
        self.db = root / "runtime" / "hub.sqlite"
        self.outputs: dict[str, dict[str, Any]] = {
            TEST_FILE: {"returncode": 0, "stdout_tail": SKIP_OUTPUT},
            OTHER_FILE: {"returncode": 0, "stdout_tail": GREEN},
        }
        self.calls: list[str] = []

    def build_candidate(self) -> hvs.TreeHandle:
        (self.tree / "tests").mkdir(parents=True, exist_ok=True)
        return hvs.TreeHandle(path=self.tree, record={}, changed=lambda: [], cleanup=lambda: None)

    def ops(self) -> hvs.TreeOps:
        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(build_candidate=self.build_candidate, build_base=build_base)

    def runner(self, argv, cwd):  # noqa: ANN001, ARG002
        (test_file,) = [path for path in (TEST_FILE, OTHER_FILE) if path in list(argv)]
        self.calls.append(test_file)
        answer = self.outputs[test_file]
        return {
            "argv": list(argv),
            "timed_out": False,
            "stderr_tail": "",
            **answer,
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


def _write(root: Path, text: str, test_file: str = TEST_FILE) -> None:
    target = root / test_file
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


def _workspace(root: Path, allowed: tuple[str, ...]) -> Any:
    candidate = _candidate(root)
    candidate.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=allowed,
        repo=root,
        home=root / "home",
    )


def _run(root: Path, two: bool = False) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    card = TWO_CARD if two else CARD
    allowed = (TEST_FILE, OTHER_FILE) if two else (TEST_FILE,)
    evidence = _evidence(two)
    result = hvs.run_env_skip_stage_before_review(
        root, card, REQUEST, TASK, _workspace(root, allowed), evidence
    )
    assert result is not None
    return result, hvs.env_skip_run_record(card, evidence, result), evidence


# ------------------------------------- (1) multi-line skipif identical in base: exempt


def test_skip_statement_span_covers_the_bracketed_statement():
    lines = BASE_SOURCE.encode("utf-8").splitlines()
    assert audit.skip_statement_span(lines, SKIP_LINENO) == 4
    single = f'@pytest.mark.skipif(os.name == "nt", reason="{REASON}")'.encode()
    assert audit.skip_statement_span([single], 1) == 1
    assert audit.skip_statement_span(lines, 1) is None  # "import os" starts no skip
    assert audit.skip_statement_span(lines, 999) is None


def test_multiline_skipif_identical_in_base_is_exempt_and_the_row_passes(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE)  # the canonical base
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)  # candidate changed the file, not the mark
    result, record, evidence = _run(tmp_path)
    assert result["state"] == "passed"
    (host_row,) = result["host_commands"]
    expected = [{"location": LOCATION, "reason": REASON}]
    assert host_row[audit.HOST_PLATFORM_SKIPS] == expected
    assert record["passed"] == [TEST_FILE] and record["failed"] == []
    (known,) = record["known_unknown"]
    assert known["skips"] == expected
    assert hvs.env_skip_failure_rows(CARD, evidence, result) == []


def test_reason_with_brackets_inside_the_string_is_still_one_statement(tmp_path):
    reason = "bubblewrap (a Linux sandbox) is absent"
    base = BASE_SOURCE.replace(REASON, reason)
    candidate, base_root = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, base + "\n\ndef test_new():\n    pass\n")
    _write(base_root, base)
    assert audit.is_preexisting_platform_skip(LOCATION, reason, {TEST_FILE}, candidate, base_root)


def test_indented_method_decorator_in_a_class_is_exempt(tmp_path):
    """The measured shape may decorate a method: the statement starts indented."""
    indented = "".join(f"    {line}\n" for line in SKIP_BLOCK.splitlines())
    base = (
        "import os\n\nimport pytest\n\n\nclass TestBubblewrap:\n"
        f"{indented}    def test_mount(self):\n        assert True\n"
    )
    candidate, base_root = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, base + "\n\ndef test_new():\n    pass\n")
    _write(base_root, base)
    location = f"{TEST_FILE}:7"  # the indented "@pytest.mark.skipif(" line
    assert audit.skip_statement_span(base.encode().splitlines(), 7) == 4
    assert audit.is_preexisting_platform_skip(location, REASON, {TEST_FILE}, candidate, base_root)


# --------------------------------- (2) mark added or changed by the candidate: fails


def test_multiline_skipif_added_by_the_candidate_fails_and_names_the_location(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE.replace(SKIP_BLOCK, ""))  # the base test had no mark
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    result, record, evidence = _run(tmp_path)
    assert result["state"] == "failed"
    assert audit.HOST_PLATFORM_SKIPS not in result["host_commands"][0]
    assert record["failed"] == [TEST_FILE] and "known_unknown" not in record
    (row,) = hvs.env_skip_failure_rows(CARD, evidence, result)
    assert row["returncode"] == 1 and row["host_returncode"] == 0
    assert row[hvs.UNEXEMPT_HOST_SKIPS] == [{"location": LOCATION, "reason": REASON}]
    assert row["stdout_tail"].rstrip().endswith(f"{LOCATION} ({REASON})")
    # The packet keeps the LAST bytes of stderr-then-stdout: a long stderr never hides it.
    row = dict(row, stderr_tail="noise\n" * 5_000)
    packet = validation_failed_packet.packet_from_evidence(
        task_id=TASK, request_id=REQUEST, evidence={"validation": [row]}, roles=[]
    )
    assert any(LOCATION in entry["tail"] for entry in packet["failing"])


@pytest.mark.parametrize(
    "case", ["condition_changed", "reason_changed", "copied_onto_new_test", "unclosed_past_bound"]
)
def test_changed_copied_or_unbounded_multiline_mark_is_never_exempt(tmp_path, case):
    base, candidate_text = BASE_SOURCE, CANDIDATE_SOURCE
    if case == "condition_changed":
        base = BASE_SOURCE.replace('os.name == "nt"', 'sys.platform == "win32"')
    elif case == "reason_changed":
        base = BASE_SOURCE.replace(REASON, "bubblewrap needs Linux")
    elif case == "copied_onto_new_test":
        candidate_text = BASE_SOURCE + f"\n\n{SKIP_BLOCK}def test_copied():\n    assert True\n"
    else:
        filler = '    os.name == "nt" and\n' * (audit.MAX_SKIP_STATEMENT_LINES + 2)
        block = f'@pytest.mark.skipif(\n{filler}    True,\n    reason="{REASON}",\n)\n'
        base = BASE_SOURCE.replace(SKIP_BLOCK, block)
        candidate_text = base + "\n\ndef test_new():\n    pass\n"
    candidate, base_root = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, candidate_text)
    _write(base_root, base)
    assert not audit.is_preexisting_platform_skip(LOCATION, REASON, {TEST_FILE}, candidate, base_root)


def test_unit_rule_and_host_verdict_agree_on_the_multiline_mark(tmp_path):
    spec = _spec()
    argv = spec.commands[0]
    candidate, base_root = _candidate(tmp_path), tmp_path / "base"
    _write(candidate, CANDIDATE_SOURCE)
    _write(base_root, BASE_SOURCE)
    row = {"returncode": 0, "stdout_tail": SKIP_OUTPUT, "stderr_tail": ""}
    assert hvs.unexempt_host_skips(spec, argv, row) == [{"location": LOCATION, "reason": REASON}]
    hvs._record_platform_skips(spec, argv, row, candidate, base_root)
    assert row[audit.HOST_PLATFORM_SKIPS] == [{"location": LOCATION, "reason": REASON}]
    assert hvs.unexempt_host_skips(spec, argv, row) == []
    assert hvs.host_command_failed(spec, argv, row) is False


# ------------------------------------------- (3) every routed command runs


def test_a_failed_first_command_does_not_stop_the_second(tmp_path, stage):
    # The first routed file's mark was added by the candidate: that row fails.
    _write(tmp_path, BASE_SOURCE.replace(SKIP_BLOCK, ""))
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    result, record, evidence = _run(tmp_path, two=True)
    assert stage.calls == [TEST_FILE, OTHER_FILE]
    assert len(result["host_commands"]) == 2
    assert result["state"] == "failed"
    assert record["failed"] == [TEST_FILE]
    assert record["passed"] == [OTHER_FILE]
    (row,) = hvs.env_skip_failure_rows(TWO_CARD, evidence, result)
    assert row["command"] == COMMAND
    assert row[hvs.UNEXEMPT_HOST_SKIPS] == [{"location": LOCATION, "reason": REASON}]


def test_a_red_first_command_still_runs_a_red_second_and_both_are_listed(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE)
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    stage.outputs[TEST_FILE] = {"returncode": 1, "stdout_tail": SKIP_OUTPUT}
    stage.outputs[OTHER_FILE] = {"returncode": 1, "stdout_tail": OTHER_RED}
    result, record, evidence = _run(tmp_path, two=True)
    assert stage.calls == [TEST_FILE, OTHER_FILE]
    assert result["state"] == "failed"
    assert record["passed"] == []
    rows = hvs.env_skip_failure_rows(TWO_CARD, evidence, result)
    assert [row["command"] for row in rows] == [COMMAND, OTHER_COMMAND]
    # A red row names its own failure: its (pre-existing) skip is never blamed.
    assert all(hvs.UNEXEMPT_HOST_SKIPS not in row for row in rows)
    assert not rows[0]["stdout_tail"].rstrip().endswith(f"({REASON})")


def test_a_timed_out_command_stops_the_stage(tmp_path, stage):
    _write(tmp_path, BASE_SOURCE)
    _write(_candidate(tmp_path), CANDIDATE_SOURCE)
    stage.outputs[TEST_FILE] = {"returncode": None, "stdout_tail": "", "timed_out": True}
    result, _record, _evidence_used = _run(tmp_path, two=True)
    assert stage.calls == [TEST_FILE]
    assert len(result["host_commands"]) == 1
    assert result["state"] == "failed"
