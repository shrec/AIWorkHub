"""exit_preflight and the prompt state each module's real line limit (NF-2026-02648).

``process_launcher.py`` has a limit of its own below the global ratchet ceiling.
These tests pin: the one effective-limit function, the ``MODULE_SIZE_BUDGET``
row and closing line that use it, the launch-time seal of ``{path: limit}`` into
the contract packet (also with no parked launch, never blocking), and the
advisory ``module_size_ratchet_exceeded`` finding the worker reads on exit.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import card_contract_advice as advice  # noqa: E402
from aiworkhub import process_launcher_live_call_gate as gate_module  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_prompt_size_budget as budget  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUEST_ID = "req-nf02648"
LIMITS_KEY = w.PACKET_MODULE_LIMITS_KEY
FAILURE_CLASS = "module_size_ratchet_exceeded"
LAUNCHER = "src/aiworkhub/process_launcher.py"
LAUNCHER_TEST = "tests/test_process_launcher_extraction_seams_nf01729.py"
GLOBAL_CEILING = 100
LAUNCHER_LIMIT = 40
_BASE_PACKET: dict[str, Any] = {
    "schema_id": worker_workspace.WORKER_CONTRACT_PACKET_SCHEMA,
    "request_id": REQUEST_ID,
    "allowed_writes": [],
    "required_outputs": [],
    "allow_empty_required_outputs": [],
    "allow_unchanged_required_outputs": [],
    "validation": [],
    "validation_roles": [],
    "read_only": False,
    "parent_baseline": {},
    "workspace_baseline": {},
    "inherited_rework_paths": [],
    "residual_contract_manifest": [],
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)
    with gate_module._LAUNCH_CONTEXTS_LOCK:
        gate_module._LAUNCH_CONTEXTS.clear()
    yield
    with gate_module._LAUNCH_CONTEXTS_LOCK:
        gate_module._LAUNCH_CONTEXTS.clear()


def _lines(count: int) -> bytes:
    # CRLF and no trailing newline: splitlines() counts exactly ``count``.
    return "\r\n".join(f"x{index} = {index}" for index in range(count)).encode("utf-8")


def _authority(
    tmp_path: Path, *, ratchet: bool = True, launcher_test: bool = True
) -> Path:
    root = tmp_path / "authority"
    (root / "tests").mkdir(parents=True)
    package = root / "src" / "aiworkhub"
    package.mkdir(parents=True)
    if ratchet:
        (root / advice.RATCHET_TEST_PATH).write_text(
            f"{advice.RATCHET_CEILING_NAME} = {GLOBAL_CEILING}\n", encoding="utf-8"
        )
    if launcher_test:
        (root / LAUNCHER_TEST).write_text(
            f"PROCESS_LAUNCHER_MAX_LINES = {LAUNCHER_LIMIT}\n", encoding="utf-8"
        )
    (package / "alpha.py").write_bytes(_lines(3))
    (package / "process_launcher.py").write_bytes(_lines(30))
    return root


def _ctx(tmp_path: Path, **packet_fields: Any) -> w.WorkerToolContext:
    worktree = tmp_path / "worktree"
    (worktree / "src" / "aiworkhub").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    packet = worker_workspace.worker_contract_packet_path(home)
    packet.write_text(json.dumps({**_BASE_PACKET, **packet_fields}), encoding="utf-8")
    return w.WorkerToolContext(
        task_id="TASK_NF02648", runner="claude_worker", topic="task_mcp",
        request_id=REQUEST_ID, repo=worktree, authority_repo=tmp_path,
        source_graph_targets=(), session_topic="task_mcp",
        audit_ledger_path=None, audit_hmac_key_path=None, contract_packet_path=packet,
    )


def _size_findings(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in result["findings"] if f["failure_class"] == FAILURE_CLASS]


def _packet(ctx: w.WorkerToolContext) -> dict[str, Any]:
    return json.loads(ctx.contract_packet_path.read_text(encoding="utf-8"))


def _seal(ctx: w.WorkerToolContext, authority: Path, allowed: list[str] | None) -> None:
    workspace = SimpleNamespace(home=ctx.contract_packet_path.parent)
    if allowed is not None:
        workspace.allowed_writes = allowed
    gate_module._apply_launch_expectation(workspace, REQUEST_ID, authority)


# (a) exit_preflight names an over-limit module; at the limit it says nothing.


def test_an_over_limit_module_is_named_with_lines_limit_and_lines_to_move(
    tmp_path: Path,
) -> None:
    ctx = _ctx(
        tmp_path,
        **{LIMITS_KEY: {"src/aiworkhub/big.py": 10, "src/aiworkhub/exact.py": 10}},
    )
    package = ctx.repo / "src" / "aiworkhub"
    (package / "big.py").write_bytes(_lines(13))
    (package / "exact.py").write_bytes(_lines(10))

    result = w.exit_preflight(ctx)

    findings = _size_findings(result)
    assert len(findings) == 1
    finding = findings[0]
    assert finding["path"] == "src/aiworkhub/big.py"
    assert (finding["lines"], finding["limit"], finding["lines_to_move"]) == (13, 10, 3)
    assert "13 lines" in finding["action"]
    assert "limit is 10" in finding["action"]
    assert "move at least 3 lines" in finding["action"]
    assert "module named in allowed_writes" in finding["action"]
    assert result["module_size"] == {
        "checked": True, "modules": 2, "over_limit": 1, "unreadable": [],
    }
    assert result["satisfies_nothing"] is True
    assert FAILURE_CLASS in result["failure_classes"]


def test_a_module_at_its_limit_reports_nothing(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, **{LIMITS_KEY: {"src/aiworkhub/exact.py": 10}})
    (ctx.repo / "src" / "aiworkhub" / "exact.py").write_bytes(_lines(10))

    result = w.exit_preflight(ctx)

    assert _size_findings(result) == []
    assert result["module_size"]["over_limit"] == 0


def test_a_removed_module_is_not_counted(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, **{LIMITS_KEY: {"src/aiworkhub/gone.py": 10}})

    result = w.exit_preflight(ctx)

    assert _size_findings(result) == []
    assert result["module_size"]["checked"] is True


def test_unsafe_and_unreadable_paths_are_listed_not_judged(tmp_path: Path) -> None:
    ctx = _ctx(
        tmp_path,
        **{LIMITS_KEY: {"../outside.py": 1, "/abs.py": 1, "src/aiworkhub/bad.py": 1}},
    )
    (ctx.repo / "src" / "aiworkhub" / "bad.py").write_bytes(b"\xff\xfe\x00bad")

    result = w.exit_preflight(ctx)

    assert _size_findings(result) == []
    assert result["module_size"]["unreadable"] == [
        "../outside.py", "/abs.py", "src/aiworkhub/bad.py",
    ]


# (b) an absent or malformed key gives no finding and says why.


def test_a_packet_without_the_key_gives_no_finding_and_says_why(tmp_path: Path) -> None:
    result = w.exit_preflight(_ctx(tmp_path))

    assert _size_findings(result) == []
    assert result["module_size"] == {"checked": False, "reason": "no_module_limits_sealed"}


@pytest.mark.parametrize(
    "value",
    [
        ["src/aiworkhub/big.py"],
        "src/aiworkhub/big.py",
        {"src/aiworkhub/big.py": "10"},
        {"src/aiworkhub/big.py": True},
        {"src/aiworkhub/big.py": 0},
        {"src/aiworkhub/big.py": -4},
        {f"src/aiworkhub/m{i}.py": 1 for i in range(w.MAX_SEALED_MODULE_LIMITS + 1)},
    ],
    ids=["list", "str", "str_limit", "bool_limit", "zero", "negative", "over_bound"],
)
def test_a_malformed_value_gives_no_finding_and_says_why(
    tmp_path: Path, value: Any
) -> None:
    ctx = _ctx(tmp_path, **{LIMITS_KEY: value})
    (ctx.repo / "src" / "aiworkhub" / "big.py").write_bytes(_lines(50))

    result = w.exit_preflight(ctx)

    assert _size_findings(result) == []
    assert result["module_size"] == {"checked": False, "reason": "module_limits_malformed"}


def test_the_failure_class_is_pinned_and_the_worker_server_only_compares_numbers() -> None:
    assert w.MODULE_SIZE_FAILURE_CLASS == FAILURE_CLASS
    assert w.EXIT_PREFLIGHT_FAILURE_CLASSES.count(FAILURE_CLASS) == 1
    tree = ast.parse(Path(w.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not {
        name for name in imported
        if name.startswith("process_launcher") or name.endswith("card_contract_advice")
        or name == "card_contract_advice"
    }


# (c) effective limit: the global ceiling, or the module's own lower limit.


def test_the_effective_limit_is_the_global_ceiling_for_an_ordinary_module(
    tmp_path: Path,
) -> None:
    root = _authority(tmp_path)

    assert advice._effective_module_limit(root, "src/aiworkhub/alpha.py") == (
        GLOBAL_CEILING, "", "",
    )


def test_the_effective_limit_is_the_modules_own_lower_limit_read_from_its_test(
    tmp_path: Path,
) -> None:
    root = _authority(tmp_path)

    assert advice._effective_module_limit(root, LAUNCHER) == (LAUNCHER_LIMIT, "", LAUNCHER_TEST)


def test_an_own_limit_above_the_ceiling_or_unreadable_never_loosens_it(
    tmp_path: Path,
) -> None:
    root = _authority(tmp_path)
    (root / LAUNCHER_TEST).write_text("PROCESS_LAUNCHER_MAX_LINES = 500\n", encoding="utf-8")
    assert advice._effective_module_limit(root, LAUNCHER) == (GLOBAL_CEILING, "", "")
    (root / LAUNCHER_TEST).write_text("def broken(:\n", encoding="utf-8")
    assert advice._effective_module_limit(root, LAUNCHER) == (GLOBAL_CEILING, "", "")
    (root / LAUNCHER_TEST).unlink()
    assert advice._effective_module_limit(root, LAUNCHER) == (GLOBAL_CEILING, "", "")


def test_the_real_process_launcher_limit_is_read_from_its_test_not_copied() -> None:
    test_file = REPO_ROOT / LAUNCHER_TEST
    if not test_file.is_file():  # a sparse worker checkout; the full repository decides
        pytest.skip(f"validation_unsupported_in_sandbox:{LAUNCHER_TEST}_not_checked_out")
    text = test_file.read_text(encoding="utf-8")
    literal = int(re.search(r"^PROCESS_LAUNCHER_MAX_LINES = (\d+)$", text, re.M).group(1))

    limit, reason, own = advice._effective_module_limit(REPO_ROOT, LAUNCHER)

    assert (limit, reason, own) == (literal, "", LAUNCHER_TEST)
    assert advice.MODULE_OWN_LIMITS == {
        LAUNCHER: (LAUNCHER_TEST, "PROCESS_LAUNCHER_MAX_LINES")
    }


# (d) the MODULE_SIZE_BUDGET block.


def _rows(block: str) -> list[str]:
    return [line for line in block.splitlines() if line.startswith("- ")]


def _card(*paths: str) -> dict[str, Any]:
    return {"objective": "grow a module", "allowed_writes": list(paths)}


def test_the_block_states_the_launchers_own_limit_and_names_its_test(
    tmp_path: Path,
) -> None:
    root = _authority(tmp_path)

    block = budget.render_module_size_budget_block(root, _card(LAUNCHER, "src/aiworkhub/alpha.py"))

    assert _rows(block)[:2] == [
        f"- src/aiworkhub/alpha.py: lines=3 ceiling={GLOBAL_CEILING} headroom=97",
        f"- {LAUNCHER}: lines=30 ceiling={LAUNCHER_LIMIT} headroom=10",
    ]
    assert f"{LAUNCHER} is held to its own lower limit by {LAUNCHER_TEST}" in block


def test_a_card_without_the_launcher_keeps_the_block_byte_identical(tmp_path: Path) -> None:
    root = _authority(tmp_path)

    block = budget.render_module_size_budget_block(root, _card("src/aiworkhub/alpha.py"))

    assert block == (
        "\n\nMODULE_SIZE_BUDGET:\n"
        f"- src/aiworkhub/alpha.py: lines=3 ceiling={GLOBAL_CEILING} headroom=97\n"
        f"Lines are counted as {advice.RATCHET_TEST_PATH} counts them "
        "(read_text().splitlines()) against MAX_AIWORKHUB_MODULE_LINES. Stay "
        "under the ceiling; when the headroom is insufficient for your change, put "
        "the new code in a new module named in allowed_writes instead of growing "
        f"this file, and run {advice.RATCHET_TEST_PATH} before finishing.\n"
        "END_MODULE_SIZE_BUDGET"
    )


def test_a_repository_without_the_launchers_test_gets_no_new_prompt_text(
    tmp_path: Path,
) -> None:
    root = _authority(tmp_path, launcher_test=False)

    block = budget.render_module_size_budget_block(root, _card(LAUNCHER))

    assert _rows(block) == [f"- {LAUNCHER}: lines=30 ceiling={GLOBAL_CEILING} headroom=70"]
    assert "own lower limit" not in block
    assert LAUNCHER_TEST not in block


# (e) the launch seals the limits.


def test_the_launch_seals_limits_for_existing_modules_with_no_parked_launch(
    tmp_path: Path,
) -> None:
    authority = _authority(tmp_path)
    ctx = _ctx(tmp_path)

    _seal(
        ctx, authority,
        [
            "src/aiworkhub/alpha.py", LAUNCHER, "src/aiworkhub/new_module.py",
            "src/aiworkhub/sub/*.py", "src/aiworkhub/pkg/", "tests/test_x.py",
        ],
    )

    packet = _packet(ctx)
    assert packet[LIMITS_KEY] == {
        "src/aiworkhub/alpha.py": GLOBAL_CEILING, LAUNCHER: LAUNCHER_LIMIT,
    }
    assert {k: v for k, v in packet.items() if k != LIMITS_KEY} == _BASE_PACKET


def test_the_limits_are_read_from_the_sealed_packet_when_the_workspace_has_none(
    tmp_path: Path,
) -> None:
    authority = _authority(tmp_path)
    ctx = _ctx(tmp_path, allowed_writes=[LAUNCHER])

    _seal(ctx, authority, None)

    assert _packet(ctx)[LIMITS_KEY] == {LAUNCHER: LAUNCHER_LIMIT}


def test_a_launch_that_writes_no_module_leaves_the_packet_untouched(tmp_path: Path) -> None:
    authority = _authority(tmp_path)
    ctx = _ctx(tmp_path)

    _seal(ctx, authority, ["tests/test_x.py", "docs/readme.md"])

    assert _packet(ctx) == _BASE_PACKET


def test_a_repository_without_these_tests_seals_nothing_and_finds_nothing(
    tmp_path: Path,
) -> None:
    authority = _authority(tmp_path, ratchet=False, launcher_test=False)
    ctx = _ctx(tmp_path)

    _seal(ctx, authority, [LAUNCHER, "src/aiworkhub/alpha.py"])

    assert _packet(ctx) == _BASE_PACKET
    assert _size_findings(w.exit_preflight(ctx)) == []


def test_a_failure_computing_the_limits_leaves_the_launch_and_the_packet_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    authority = _authority(tmp_path)
    ctx = _ctx(tmp_path)
    tool_lists = {
        w.PACKET_REQUIRED_MCP_TOOLS_KEY: ["kb"],
        w.PACKET_COORDINATOR_SATISFIED_KEY: [],
    }
    monkeypatch.setattr(gate_module, "_launch_gate_expectation", lambda *a: dict(tool_lists))
    gate_module._remember_launch_context(
        {"request_id": REQUEST_ID}, SimpleNamespace(metadata={})
    )

    def explode(_root: Path) -> tuple[int | None, str]:
        raise RuntimeError("boom")

    monkeypatch.setattr(advice, "_ratchet_ceiling", explode)

    _seal(ctx, authority, [LAUNCHER])

    assert _packet(ctx) == {**_BASE_PACKET, **tool_lists}
    assert REQUEST_ID not in gate_module._LAUNCH_CONTEXTS


def test_a_parked_launch_and_the_limits_are_sealed_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    authority = _authority(tmp_path)
    ctx = _ctx(tmp_path)
    tool_lists = {
        w.PACKET_REQUIRED_MCP_TOOLS_KEY: ["kb"],
        w.PACKET_COORDINATOR_SATISFIED_KEY: ["kb"],
    }
    monkeypatch.setattr(gate_module, "_launch_gate_expectation", lambda *a: dict(tool_lists))
    gate_module._remember_launch_context(
        {"request_id": REQUEST_ID}, SimpleNamespace(metadata={})
    )

    _seal(ctx, authority, [LAUNCHER])

    assert _packet(ctx) == {**_BASE_PACKET, **tool_lists, LIMITS_KEY: {LAUNCHER: LAUNCHER_LIMIT}}


def test_a_sealed_launch_then_an_over_limit_worker_file_is_named_by_the_preflight(
    tmp_path: Path,
) -> None:
    authority = _authority(tmp_path)
    ctx = _ctx(tmp_path)
    _seal(ctx, authority, [LAUNCHER])
    (ctx.repo / LAUNCHER).write_bytes(_lines(LAUNCHER_LIMIT + 7))

    findings = _size_findings(w.exit_preflight(ctx))

    assert [(f["path"], f["lines"], f["limit"], f["lines_to_move"]) for f in findings] == [
        (LAUNCHER, LAUNCHER_LIMIT + 7, LAUNCHER_LIMIT, 7)
    ]
    (ctx.repo / LAUNCHER).write_bytes(_lines(LAUNCHER_LIMIT))
    assert _size_findings(w.exit_preflight(ctx)) == []
