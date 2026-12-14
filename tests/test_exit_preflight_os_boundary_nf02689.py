"""exit_preflight rehearses the OS-dependency boundary ratchet (NF-2026-02689).

A worker that adds a raw OS call used to learn it from an accept-time reject.
``exit_preflight_lint.os_boundary_findings`` counts the changed files with the
same ``os_dependency_scan.file_counts`` the ratchet uses and compares them with
the manifest baseline, in-process.
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
for _entry in (str(_SRC), str(_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import check_os_dependency_boundary as checker  # noqa: E402
from aiworkhub import development_rules as rules  # noqa: E402
from aiworkhub import exit_preflight_lint as lint  # noqa: E402
from aiworkhub import os_dependency_scan  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

REQUEST_ID = "req-nf02689"
MODULE = "src/aiworkhub/sample.py"
_PACKET: dict[str, Any] = {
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
def _mute_chmod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)


def _ctx(tmp_path: Path) -> w.WorkerToolContext:
    worktree = tmp_path / "worktree"
    (worktree / "src" / "aiworkhub").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    packet = worker_workspace.worker_contract_packet_path(home)
    packet.write_text(json.dumps(_PACKET), encoding="utf-8")
    return w.WorkerToolContext(
        task_id="TASK_NF02689", runner="claude_worker", topic="task_mcp",
        request_id=REQUEST_ID, repo=worktree, authority_repo=tmp_path,
        source_graph_targets=(), session_topic="task_mcp",
        audit_ledger_path=None, audit_hmac_key_path=None, contract_packet_path=packet,
    )


def _manifest(baseline: list[dict[str, object]]) -> dict[str, Any]:
    """A stand-in manifest document; ``_parse_stub`` turns it into the real boundary type.

    The sparse worker checkout carries no ``.aiworkhub/config`` file, so the
    tests build the boundary from the module's own dataclasses instead of
    copying the canonical manifest.
    """

    return {"os_dependency_boundary": {"baseline": baseline}}


def _parse_stub(data: bytes) -> Any:
    try:
        raw = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise rules.ManifestValidationError(rules.ReasonCode.MALFORMED_JSON, str(exc)) from exc
    if raw.get("inconsistent"):
        raise rules.ManifestValidationError(
            rules.ReasonCode.CONTRADICTORY_RULE,
            "$.os_dependency_boundary.measurement: totals or predecessor delta are inconsistent",
        )
    section = raw.get("os_dependency_boundary")
    if section is None:
        return SimpleNamespace(os_dependency_boundary=None)
    entries = tuple(
        rules.OSDependencyBaselineEntry(e["path"], e["pattern"], e["count"])
        for e in section["baseline"]
    )
    total = sum(entry.count for entry in entries)
    boundary = rules.OSDependencyBoundary(
        "src/aiworkhub", "src/aiworkhub/platform_io.py",
        rules.OS_DEPENDENCY_SANCTIONED_MODULES,
        tuple(sorted(rules.OS_DEPENDENCY_PATTERN_IDENTITIES)),
        entries, "0" * 40, total, total, 0,
    )
    return SimpleNamespace(os_dependency_boundary=boundary)


@pytest.fixture(autouse=True)
def _stub_manifest_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "parse_manifest_bytes", _parse_stub)


def _install(ctx: w.WorkerToolContext, text: str) -> None:
    target = ctx.repo / lint.MANIFEST_RELATIVE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _write(ctx: w.WorkerToolContext, source: str, relative: str = MODULE) -> None:
    (ctx.repo / relative).write_text(source, encoding="utf-8")


def _entry(identity: str, count: int, path: str = MODULE) -> dict[str, object]:
    return {"path": path, "pattern": identity, "count": count}


def test_real_os_name_code_without_a_baseline_entry_is_a_finding(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([])))
    _write(ctx, "import os\nIS_WINDOWS = os.name == 'nt'\n")

    findings, meta = lint.os_boundary_findings(ctx, [MODULE])

    [finding] = findings
    assert finding["failure_class"] == "os_dependency_boundary"
    assert finding["message"] == f"new violation identity {MODULE}:os_name_eq=1"
    assert "src/aiworkhub/platform_io.py" in finding["action"]
    assert "instead of adding a baseline entry" in finding["action"]
    assert meta["checked"] is True


def test_growth_above_the_baseline_is_a_finding(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([_entry("sys_platform", 1)])))
    _write(ctx, "import sys\nA = sys.platform\nB = sys.platform\n")

    findings, _meta = lint.os_boundary_findings(ctx, [MODULE])

    [finding] = findings
    assert finding["failure_class"] == "os_dependency_boundary"
    assert finding["message"] == f"violation growth {MODULE}:sys_platform 1->2"


def test_the_same_count_as_the_baseline_is_clean(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([_entry("sys_platform", 2)])))
    _write(ctx, "import sys\nA = sys.platform\nB = sys.platform\n")

    findings, meta = lint.os_boundary_findings(ctx, [MODULE])

    assert findings == []
    assert meta["checked"] is True


def test_a_docstring_that_only_mentions_the_pattern_is_clean(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([])))
    _write(ctx, '"""Explains why sys.platform and os.name == "nt" are avoided."""\n# sys.platform\nX = 1\n')

    findings, meta = lint.os_boundary_findings(ctx, [MODULE])

    assert findings == []
    assert meta["checked"] is True


def test_a_sanctioned_module_is_not_checked(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([])))
    sanctioned = "src/aiworkhub/platform_io.py"
    _write(ctx, "import os\nIS_WINDOWS = os.name == 'nt'\n", sanctioned)

    findings, _meta = lint.os_boundary_findings(ctx, [sanctioned])

    assert findings == []


def test_a_file_outside_the_scan_root_is_not_checked(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([])))
    (ctx.repo / "tools").mkdir()
    _write(ctx, "import os\nIS_WINDOWS = os.name == 'nt'\n", "tools/x.py")

    findings, _meta = lint.os_boundary_findings(ctx, ["tools/x.py"])

    assert findings == []


@pytest.mark.parametrize("broken", ["bookkeeping", "garbage"])
def test_an_unparseable_workspace_manifest_is_one_finding_and_never_raises(
    tmp_path: Path, broken: str
) -> None:
    ctx = _ctx(tmp_path)
    raw = _manifest([])
    if broken == "bookkeeping":
        # A baseline entry added without updating the measurement totals.
        raw["os_dependency_boundary"]["baseline"] = [_entry("sys_platform", 1)]
        raw["inconsistent"] = True
        _install(ctx, json.dumps(raw))
    else:
        _install(ctx, "{ not json")
    _write(ctx, "X = 1\n")

    findings, meta = lint.os_boundary_findings(ctx, [MODULE])

    [finding] = findings
    assert finding["failure_class"] == "os_dependency_boundary"
    assert finding["path"] == lint.MANIFEST_RELATIVE
    assert len(finding["message"]) <= lint.MAX_LINT_MESSAGE_CHARS + 40
    assert meta["reason"] == "workspace_manifest_unparseable"


def test_a_manifest_without_the_section_is_checked_with_no_findings(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    raw = _manifest([])
    del raw["os_dependency_boundary"]
    _install(ctx, json.dumps(raw))
    _write(ctx, "import os\nIS_WINDOWS = os.name == 'nt'\n")

    findings, meta = lint.os_boundary_findings(ctx, [MODULE])

    assert findings == []
    assert meta == {"checked": True, "reason": "no_boundary_declared"}


def test_a_missing_manifest_is_unchecked_not_a_pass(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _write(ctx, "import os\nIS_WINDOWS = os.name == 'nt'\n")

    findings, meta = lint.os_boundary_findings(ctx, [MODULE])

    assert findings == []
    assert meta["checked"] is False


def test_file_counts_equals_the_repository_scan_of_the_same_file(tmp_path: Path) -> None:
    source = (
        '"""Prose naming sys.platform and sqlite3.connect( must not count."""\n'
        "import fcntl\n"
        "import sqlite3\n"
        "# os.name == 'nt' in a comment\n"
        "CONN = sqlite3.connect(':memory:')\n"
    )
    expected = Counter({"import_fcntl": 1, "sqlite_connect": 1})
    assert os_dependency_scan.file_counts(source, MODULE) == expected

    root = tmp_path / "repo"
    (root / "src/aiworkhub").mkdir(parents=True)
    (root / MODULE).write_text(source, encoding="utf-8")
    scanned = checker.scan_repository(root, _parse_stub(json.dumps(_manifest([])).encode()))
    assert scanned == {(MODULE, identity): count for identity, count in expected.items()}
    # The checker keeps the moved names importable as attributes.
    assert checker.PATTERNS is os_dependency_scan.PATTERNS
    assert checker.file_counts is os_dependency_scan.file_counts


def test_exit_preflight_reports_the_os_boundary_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _install(ctx, json.dumps(_manifest([])))
    _write(ctx, "import os\nIS_WINDOWS = os.name == 'nt'\n")
    monkeypatch.setattr(worker_workspace, "changed_paths", lambda workspace: [MODULE])
    monkeypatch.setattr(lint, "lint_findings", lambda ctx_like, paths: ([], {"checked": True}))

    result = w.exit_preflight(ctx)

    [finding] = [f for f in result["findings"] if f["failure_class"] == "os_dependency_boundary"]
    assert finding["path"] == MODULE
    assert result["os_boundary"]["checked"] is True
    assert result["finding_count"] == len(result["findings"])


def test_os_dependency_boundary_is_an_exit_preflight_failure_class() -> None:
    assert "os_dependency_boundary" in w.EXIT_PREFLIGHT_FAILURE_CLASSES
    assert lint.OS_BOUNDARY_CLASS in w.EXIT_PREFLIGHT_FAILURE_CLASSES
