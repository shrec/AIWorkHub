"""NF-2026-02547: env-skipped finalization-neighbour tests are routed to the host stage.

A green finalization neighbour run that the sandbox lane env-skipped records the
skipped items as ``env_skipped`` in ``quality_gate.full_validation_snapshot.
neighbour_tests``. ``card_with_env_skip_host_commands`` now adds ONE hub-minted
host argv (``accept_neighbour_tests.neighbour_command`` over exactly those files)
tagged ``source=finalization_neighbour``, so the host stage runs them with the
declared env-skip rows instead of first at the accept neighbour stage.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests
from aiworkhub import host_validation_stage as hvs
from aiworkhub import task_store
from aiworkhub import validation_skip_audit as audit
from aiworkhub import worker_workspace

REQUEST = "req_nf02547_neighbour_route"
TASK = "TASK_NF02547"
COMMAND = "pytest -q tests/x.py"
DECLARED_ARGV = ["pytest", "-q", "tests/x.py"]
FILES = ["tests/test_native_git.py", "tests/test_posix_only.py"]
ITEMS = [
    {"location": "tests/test_posix_only.py:12", "reason": "requires host"},
    {"location": "tests/test_native_git.py:41", "reason": "AppContainer lane cannot nest git"},
    {"location": "tests/test_native_git.py", "reason": "module-level host requirement"},
]
STILL_SKIPPED = (
    "..s\n"
    "=========================== short test summary info ===========================\n"
    "SKIPPED [1] tests/test_native_git.py:41: AppContainer lane cannot nest git\n"
    "2 passed, 1 skipped in 0.10s\n"
)
RED = (
    "FAILED tests/test_posix_only.py::test_fork_limit - assert 0\n"
    "1 failed, 2 passed in 0.10s\n"
)
GREEN = "3 passed in 0.10s\n"


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "candidate"
    tree.mkdir(exist_ok=True)
    (tree / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    return tree


def _minted(tree: Path | None) -> list[str]:
    return worker_workspace.validation_argv(
        accept_neighbour_tests.neighbour_command(FILES, tree=tree)
    )


def _evidence(env_skipped: Any = None, *, include: bool = True) -> dict[str, Any]:
    record: dict[str, Any] = {"selected": list(FILES), "passed": True}
    if include:
        record["env_skipped"] = env_skipped
    return {
        "validation": [],
        "quality_gate": {
            "full_validation_snapshot": {"tree_identity_sha256": "t" * 64, "neighbour_tests": record}
        },
    }


def _declared_row() -> dict[str, Any]:
    return {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        audit.ENV_SKIP_CANONICAL: ["tests/x.py"],
        audit.HOST_STAGE_COMMAND: COMMAND,
    }


def _routed(tmp_path: Path, card: dict[str, Any] | None = None) -> dict[str, Any]:
    return hvs.card_with_env_skip_host_commands(
        card if card is not None else {"task_id": TASK},
        [],
        evidence=_evidence([dict(item) for item in ITEMS]),
        tree=_tree(tmp_path),
    )


# ------------------------------------------------------------------ routing


def test_env_skipped_neighbours_route_one_hub_minted_argv(tmp_path: Path) -> None:
    card = _routed(tmp_path)
    argv = _minted(_tree(tmp_path))
    # hub-minted: the neighbour command over exactly the sorted distinct files
    assert "pytest" in argv and "-rfEs" in argv and "--config-file=pyproject.toml" in argv
    assert argv[-len(FILES) - 1 : -1] == FILES and argv[-1] == "-q"
    assert card["host_commands"] == [argv]
    assert card[hvs.HOST_ENV_SKIP_PATHS] == [
        {"argv": argv, "paths": FILES, "source": hvs.NEIGHBOUR_ENV_SKIP_SOURCE}
    ]
    assert hvs.NEIGHBOUR_ENV_SKIP_SOURCE == "finalization_neighbour"
    spec = hvs.parse_host_spec(card)
    assert spec is not None
    assert spec.commands == (tuple(argv),)
    assert spec.env_skip_paths == ((tuple(argv), tuple(FILES)),)
    assert spec.neighbour_env_skip_paths == tuple(FILES)
    assert hvs.host_command_argv(spec, argv) == [*argv, audit.SKIP_REPORT_FLAG]


def test_recorded_command_text_is_never_used(tmp_path: Path) -> None:
    evidence = _evidence([dict(item) for item in ITEMS])
    record = evidence["quality_gate"]["full_validation_snapshot"]["neighbour_tests"]
    record["command"] = "python -c \"import os; os.remove('x')\""
    card = hvs.card_with_env_skip_host_commands(
        {"task_id": TASK}, [], evidence=evidence, tree=_tree(tmp_path)
    )
    assert card["host_commands"] == [_minted(_tree(tmp_path))]


def test_declared_route_keeps_its_entry_and_neighbour_route_follows(tmp_path: Path) -> None:
    base = {"task_id": TASK, "validation": [COMMAND], "host_commands": [["git", "diff", "--check"]]}
    declared_only = hvs.card_with_env_skip_host_commands(base, [_declared_row()])
    card = hvs.card_with_env_skip_host_commands(
        base, [_declared_row()], evidence=_evidence([dict(item) for item in ITEMS]),
        tree=_tree(tmp_path),
    )
    argv = _minted(_tree(tmp_path))
    assert card["host_commands"] == [["git", "diff", "--check"], DECLARED_ARGV, argv]
    entries = card[hvs.HOST_ENV_SKIP_PATHS]
    assert entries[0] == declared_only[hvs.HOST_ENV_SKIP_PATHS][0]
    assert "source" not in entries[0]
    assert entries[1] == {"argv": argv, "paths": FILES, "source": hvs.NEIGHBOUR_ENV_SKIP_SOURCE}
    spec = hvs.parse_host_spec(card)
    assert spec is not None
    assert spec.neighbour_env_skip_paths == tuple(FILES)
    assert spec.env_skip_paths == (
        (tuple(DECLARED_ARGV), ("tests/x.py",)),
        (tuple(argv), tuple(FILES)),
    )


# ------------------------------------------------------- byte-identical default


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        {},
        {"quality_gate": "unreadable"},
        {"quality_gate": {"full_validation_snapshot": {"tree_identity_sha256": "x"}}},
        _evidence(include=False),
        _evidence(None),
        _evidence([]),
    ],
)
def test_no_env_skipped_neighbours_is_byte_identical(tmp_path: Path, evidence: Any) -> None:
    card = {"task_id": TASK, "validation": [COMMAND]}
    assert hvs.card_with_env_skip_host_commands(card, [], evidence=evidence, tree=tmp_path) is card
    before = hvs.card_with_env_skip_host_commands(card, [_declared_row()])
    after = hvs.card_with_env_skip_host_commands(
        card, [_declared_row()], evidence=evidence, tree=tmp_path
    )
    assert json.dumps(after) == json.dumps(before)
    spec = hvs.parse_host_spec(after)
    assert spec is not None and spec.neighbour_env_skip_paths == ()


# ---------------------------------------------------------------- fail closed


@pytest.mark.parametrize(
    "env_skipped",
    [
        [{"location": "/abs/tests/test_a.py:3", "reason": "r"}],
        [{"location": "../tests/test_a.py:1", "reason": "r"}],
        [{"location": "C:/repo/tests/test_a.py:2", "reason": "r"}],
        [{"location": "tests/data.txt:4", "reason": "r"}],
        [{"location": "", "reason": "r"}],
        [{"reason": "no location"}],
        [{"location": "tests/test_a.py:1", "reason": "r"}, {"location": "/abs/x.py", "reason": "r"}],
        "tests/test_a.py",
        {"location": "tests/test_a.py"},
        ["tests/test_a.py:1"],
        # whitespace would smuggle extra argv tokens, e.g. an option, into the host pytest
        [{"location": "tests/test a.py:1", "reason": "r"}],
        [{"location": "tests/x.py --basetemp=/tmp/x.py", "reason": "r"}],
    ],
)
def test_unroutable_neighbour_entries_fail_closed(tmp_path: Path, env_skipped: Any) -> None:
    card = hvs.card_with_env_skip_host_commands(
        {"task_id": TASK}, [], evidence=_evidence(env_skipped), tree=_tree(tmp_path)
    )
    assert card["host_commands"] == [[""]]
    entry = card[hvs.HOST_ENV_SKIP_PATHS][-1]
    assert entry["argv"] == [""] and entry["source"] == hvs.NEIGHBOUR_ENV_SKIP_SOURCE
    assert hvs.card_requests_host_stage(card)
    with pytest.raises(hvs.HostStageError, match="host_command_invalid:0:argv"):
        hvs.parse_host_spec(card)


# ------------------------------------------------------------ host verdicts


def test_routed_neighbour_still_skipped_or_red_fails_the_host_command(tmp_path: Path) -> None:
    spec = hvs.parse_host_spec(_routed(tmp_path))
    assert spec is not None
    argv = spec.commands[0]
    assert hvs.host_command_failed(
        spec, argv, {"returncode": 0, "stdout_tail": STILL_SKIPPED, "stderr_tail": ""}
    )
    assert hvs.host_command_failed(
        spec, argv, {"returncode": 1, "stdout_tail": RED, "stderr_tail": ""}
    )
    assert not hvs.host_command_failed(
        spec, argv, {"returncode": 0, "stdout_tail": GREEN, "stderr_tail": ""}
    )


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "runtime" / "task_queue.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(task_store.SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return db


def _run(tmp_path: Path, spec: hvs.HostStageSpec, stdout: str, returncode: int) -> dict[str, Any]:
    root = tmp_path / "tree"
    root.mkdir()

    def build() -> hvs.TreeHandle:
        return hvs.TreeHandle(path=root, record={}, changed=lambda: [], cleanup=lambda: None)

    def runner(argv: Any, cwd: Any) -> dict[str, Any]:
        return {
            "argv": list(argv),
            "returncode": returncode,
            "timed_out": False,
            "stdout_tail": stdout,
            "stderr_tail": "",
        }

    candidate_root = tmp_path / "candidate_root"
    candidate_root.mkdir()
    return hvs.run_host_stage(
        repo_root=tmp_path,
        request_id=REQUEST,
        task_id=TASK,
        spec=spec,
        tree_ops=hvs.TreeOps(build_candidate=build, build_base=build),
        base_oid="b" * 40,
        candidate_root=candidate_root,
        allowed_writes=("src/mod.py",),
        db_path=_db(tmp_path),
        runner=runner,
        python="python",
        cpu_capacity=4,
        resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
    )


@pytest.mark.parametrize(
    ("stdout", "returncode", "state"),
    [(GREEN, 0, "passed"), (STILL_SKIPPED, 0, "failed"), (RED, 1, "failed")],
)
def test_stage_result_and_review_section_list_routed_neighbours(
    tmp_path: Path, stdout: str, returncode: int, state: str
) -> None:
    spec = hvs.parse_host_spec(_routed(tmp_path))
    assert spec is not None
    result = _run(tmp_path, spec, stdout, returncode)
    assert result["state"] == state
    assert result[hvs.NEIGHBOUR_ENV_SKIP_RESULT_KEY] == FILES
    ran = result["host_commands"][0]
    assert ran["argv"][-1] == audit.SKIP_REPORT_FLAG
    if returncode:
        assert "tests/test_posix_only.py::test_fork_limit" in ran["stdout_tail"]
    # The stored card declares no host fields; the routed run still shows up.
    section = hvs.review_packet_section(tmp_path, REQUEST, {"task_id": TASK})
    assert section is not None
    assert section["state"] == state
    assert section[hvs.NEIGHBOUR_ENV_SKIP_RESULT_KEY] == FILES


def test_stage_without_neighbour_routes_keeps_result_and_section_shape(tmp_path: Path) -> None:
    card = {"task_id": TASK, "host_commands": [["git", "diff", "--check"]]}
    spec = hvs.parse_host_spec(card)
    assert spec is not None and spec.neighbour_env_skip_paths == ()
    result = _run(tmp_path, spec, "ok", 0)
    assert hvs.NEIGHBOUR_ENV_SKIP_RESULT_KEY not in result
    section = hvs.review_packet_section(tmp_path, REQUEST, card)
    assert section is not None and hvs.NEIGHBOUR_ENV_SKIP_RESULT_KEY not in section
    assert hvs.review_packet_section(tmp_path, REQUEST, {"task_id": TASK}) is None


# ------------------------------------------------------------- accept wiring


def test_accept_step_routes_from_terminal_evidence(tmp_path: Path) -> None:
    workspace = SimpleNamespace(path=str(_tree(tmp_path)))
    card = {"task_id": TASK}
    # No neighbour env-skips: a card without host fields needs no stage, as before.
    assert hvs.accept_step(tmp_path, card, REQUEST, TASK, workspace, _evidence([])) == ""
    # Routed: the stage is now required (no sealed paths here, so it refuses by name).
    routed = hvs.accept_step(
        tmp_path, card, REQUEST, TASK, workspace, _evidence([dict(item) for item in ITEMS])
    )
    assert routed == "host_validation_stage_candidate_empty"
    # Unroutable: refused through parse_host_spec, never silently dropped.
    refused = hvs.accept_step(
        tmp_path, card, REQUEST, TASK, workspace, _evidence([{"location": "/abs/x.py"}])
    )
    assert refused.startswith("host_validation_stage_spec_invalid:host_command_invalid:0:argv")


# ------------------------------------------- NF-2026-02599: unreadable placeholder


def test_unreadable_placeholder_only_record_names_its_cause_and_remedy(tmp_path: Path) -> None:
    placeholder = {"location": "", "reason": audit.SKIP_REASONS_UNREADABLE}
    workspace = SimpleNamespace(path=str(_tree(tmp_path)))
    for entries, count in (([dict(placeholder)], 1), ([dict(placeholder), dict(placeholder)], 2)):
        evidence = _evidence(entries)
        record = evidence["quality_gate"]["full_validation_snapshot"]["neighbour_tests"]
        with pytest.raises(hvs.HostStageError, match="neighbour_env_skips_unreadable") as raised:
            hvs._neighbour_env_skip_route(record, _tree(tmp_path))
        assert f"neighbour_env_skips_unreadable:{count};" in str(raised.value)
        assert "aiworkhub_agent_retry_finalization" in str(raised.value)
        refused = hvs.accept_step(tmp_path, {"task_id": TASK}, REQUEST, TASK, workspace, evidence)
        assert refused.startswith(f"neighbour_env_skips_unreadable:{count};")
        assert "re-finalize the candidate (aiworkhub_agent_retry_finalization)" in refused
        assert "host_command_invalid" not in refused


def test_mixed_record_keeps_the_readable_path_only(tmp_path: Path) -> None:
    placeholder = {"location": "", "reason": audit.SKIP_REASONS_UNREADABLE}
    readable = {"location": "tests/test_native_git.py:41", "reason": "host only"}
    card = hvs.card_with_env_skip_host_commands(
        {"task_id": TASK},
        [],
        evidence=_evidence([dict(placeholder), dict(readable)]),
        tree=_tree(tmp_path),
    )
    argv = worker_workspace.validation_argv(
        accept_neighbour_tests.neighbour_command(["tests/test_native_git.py"], tree=_tree(tmp_path))
    )
    assert card["host_commands"] == [argv]
    assert card[hvs.HOST_ENV_SKIP_PATHS] == [
        {"argv": argv, "paths": ["tests/test_native_git.py"], "source": hvs.NEIGHBOUR_ENV_SKIP_SOURCE}
    ]
    assert "" not in argv
    assert hvs.parse_host_spec(card) is not None
