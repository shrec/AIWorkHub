"""NF-2026-02513: the toolchain registry is discoverable without reading source.

``toolchain_registry.registry_status`` reports ``.aiworkhub/config/toolchains.json``
as absent/valid/invalid (with a stat-only reachability probe per toolchain),
manager bootstrap carries a compact fold of it, environment preflight carries
the full block, and docs/GETTING_STARTED.md documents a parseable example.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from aiworkhub import card_read_roots, core, mcp_summary_folds, toolchain_registry

server = importlib.import_module("aiworkhub.server")

_DOC = Path(__file__).resolve().parents[1] / "docs" / "GETTING_STARTED.md"
_REL = ".aiworkhub/config/toolchains.json"


@pytest.fixture(autouse=True)
def _tmp_path_may_lie_under_aiworkhub(monkeypatch):
    """A worker's temp directory is below ``.aiworkhub``; only ``.git`` stays forbidden here."""
    monkeypatch.setattr(card_read_roots, "_FORBIDDEN_COMPONENTS", frozenset({".git"}))


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub" / "config").mkdir(parents=True)
    return root


def _write_registry(root: Path, document: object) -> None:
    (root / toolchain_registry.REGISTRY_RELATIVE_PATH).write_text(
        json.dumps(document), encoding="utf-8"
    )


def _make_executable(directory: Path, name: str) -> None:
    """Create an empty executable without chmod (the mode is set at creation)."""

    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{name}.exe" if os.name == "nt" else name
    fd = os.open(directory / filename, os.O_CREAT | os.O_WRONLY, 0o755)
    os.close(fd)


def _entry(root_dir: Path, *executables: str, prepend: Path | None = None) -> dict:
    entry: dict = {"executables": list(executables), "roots": [str(root_dir)]}
    if prepend is not None:
        entry["path_prepend"] = [str(prepend)]
    return entry


# --- registry_status ---------------------------------------------------------


def test_absent_registry_names_path_schema_and_doc(tmp_path):
    status = toolchain_registry.registry_status(_repo(tmp_path))

    assert status["state"] == "absent"
    assert status["path"] == _REL
    assert status["schema"] == "aiworkhub.toolchains.v1"
    assert _REL in status["hint"]
    assert "aiworkhub.toolchains.v1" in status["hint"]
    assert "docs/GETTING_STARTED.md" in status["hint"]
    assert "toolchains" not in status


def test_absent_when_config_directory_missing(tmp_path):
    status = toolchain_registry.registry_status(tmp_path / "no-such-repo")

    assert status["state"] == "absent"


def test_valid_reachable_registry_reports_rows(tmp_path):
    root = _repo(tmp_path)
    tools = tmp_path / "tools"
    _make_executable(tools / "bin", "mycc")
    _write_registry(
        root,
        {
            "schema_id": "aiworkhub.toolchains.v1",
            "toolchains": {"mycc": _entry(tools, "mycc", prepend=tools / "bin")},
        },
    )

    status = toolchain_registry.registry_status(root)

    assert status["state"] == "valid"
    assert status["path"] == _REL
    assert status["schema"] == "aiworkhub.toolchains.v1"
    assert status["toolchains"] == [
        {"name": "mycc", "source": "repository", "reachable": True, "reason": "ok"}
    ]


def test_valid_registry_with_missing_root_or_executable_is_unreachable(tmp_path):
    root = _repo(tmp_path)
    present = tmp_path / "present"
    present.mkdir()
    _write_registry(
        root,
        {
            "schema_id": "aiworkhub.toolchains.v1",
            "toolchains": {
                "gone": _entry(tmp_path / "gone", "gonecc"),
                "noexe": _entry(present, "noexecc"),
            },
        },
    )

    rows = {row["name"]: row for row in toolchain_registry.registry_status(root)["toolchains"]}

    assert rows["gone"]["reachable"] is False
    assert rows["gone"]["reason"].startswith("root_missing:")
    assert rows["noexe"]["reachable"] is False
    assert rows["noexe"]["reason"] == "executable_not_found:noexecc"

def test_a_folder_validation_would_skip_is_named_not_reported_ok(tmp_path):
    root = _repo(tmp_path)
    tools = tmp_path / ".git" / "tools"
    _make_executable(tools, "ccache")
    _write_registry(
        root,
        {"schema_id": "aiworkhub.toolchains.v1", "toolchains": {"ccache": _entry(tools, "ccache")}},
    )

    (row,) = toolchain_registry.registry_status(root)["toolchains"]

    assert row["reachable"] is True
    assert row["reason"] == f"skipped_for_other_commands:forbidden_component:{tools}"


def test_reachability_ignores_an_executable_in_the_current_directory(tmp_path, monkeypatch):
    # shutil.which searches os.curdir on Windows even with an explicit path=,
    # unless NoDefaultCurrentDirectoryInExePath is set (some hosts set it).
    root = _repo(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    _make_executable(tmp_path / "cwd", "cwdcc")
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    _write_registry(
        root,
        {"schema_id": "aiworkhub.toolchains.v1", "toolchains": {"cwdcc": _entry(empty, "cwdcc")}},
    )

    rows = toolchain_registry.registry_status(root)["toolchains"]

    assert rows == [
        {
            "name": "cwdcc",
            "source": "repository",
            "reachable": False,
            "reason": "executable_not_found:cwdcc",
        }
    ]


def test_invalid_registry_carries_parse_refusal_reason(tmp_path):
    root = _repo(tmp_path)
    _write_registry(root, {"schema_id": "aiworkhub.toolchains.v0", "toolchains": {}})

    status = toolchain_registry.registry_status(root)

    assert status["state"] == "invalid"
    assert status["reason"] == "toolchain_registry_invalid:schema_id_mismatch"
    assert status["path"] == _REL
    assert "toolchains" not in status


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"{not json", "toolchain_registry_invalid:not_json"),
        (b" " * (toolchain_registry.MAX_REGISTRY_BYTES + 1), "toolchain_registry_invalid:too_large"),
    ],
    ids=["not_json", "too_large"],
)
def test_malformed_or_oversized_registry_is_invalid(tmp_path, raw, reason):
    root = _repo(tmp_path)
    (root / toolchain_registry.REGISTRY_RELATIVE_PATH).write_bytes(raw)

    status = toolchain_registry.registry_status(root)

    assert status == {"state": "invalid", "path": _REL, "schema": "aiworkhub.toolchains.v1", "reason": reason}


def test_unreadable_registry_is_invalid_not_absent(tmp_path):
    root = _repo(tmp_path)
    (root / toolchain_registry.REGISTRY_RELATIVE_PATH).mkdir()

    status = toolchain_registry.registry_status(root)

    assert status["state"] == "invalid"
    assert status["reason"].startswith("toolchain_registry_unreadable:")


def test_unexpected_failure_never_raises_and_is_never_valid(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _write_registry(root, {"schema_id": "aiworkhub.toolchains.v1", "toolchains": {}})

    def explode(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(toolchain_registry, "parse_registry", explode)

    status = toolchain_registry.registry_status(root)

    assert status["state"] == "invalid"
    assert status["reason"] == "toolchain_registry_status_failed:RuntimeError"


def test_reachability_probe_never_spawns_a_process(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    tools = tmp_path / "tools"
    _make_executable(tools, "mycc")
    _write_registry(
        root,
        {
            "schema_id": "aiworkhub.toolchains.v1",
            "toolchains": {"mycc": _entry(tools, "mycc"), "gone": _entry(tmp_path / "gone", "gonecc")},
        },
    )

    def no_spawn(*_args, **_kwargs):
        raise AssertionError("registry_status must not spawn a process")

    monkeypatch.setattr(subprocess, "run", no_spawn)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)

    status = toolchain_registry.registry_status(root)

    assert status["state"] == "valid"
    rows = {row["name"]: row["reachable"] for row in status["toolchains"]}
    assert rows == {"mycc": True, "gone": False}


# --- manager bootstrap -------------------------------------------------------


@pytest.fixture
def bootstrap_root(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    return root


def test_bootstrap_absent_carries_hint(bootstrap_root):
    entry = server._bootstrap_repository_rules()["toolchain_registry"]

    assert entry["state"] == "absent"
    assert entry["path"] == _REL
    assert entry["schema"] == "aiworkhub.toolchains.v1"
    assert entry["hint"] == toolchain_registry.REGISTRY_ABSENT_HINT
    # The duty and the format reach the manager whole: a hosted repository has no docs copy.
    assert "before the first card" in entry["hint"] and len(entry["hint"]) <= 700
    example = re.search(r"\{.*\}\}\}", entry["hint"])
    assert example, entry["hint"]
    document = json.loads(example.group(0).replace("<absolute directory>", bootstrap_root.parent.as_posix()))
    parsed = toolchain_registry.parse_registry(
        json.dumps(document).replace("<id>", "sdk").replace("<name>", "cc").encode(), bootstrap_root
    )
    assert [toolchain.executables for toolchain in parsed.toolchains] == [("cc",)]
    assert "docs/GETTING_STARTED.md" in entry["hint"]


def test_bootstrap_stops_asking_once_the_project_declares_it_needs_no_sdk(bootstrap_root):
    _write_registry(bootstrap_root, {"schema_id": "aiworkhub.toolchains.v1", "toolchains": {}})

    entry = server._bootstrap_repository_rules()["toolchain_registry"]

    assert entry["state"] == "valid" and entry["toolchain_count"] == 0
    assert "hint" not in entry


def test_bootstrap_valid_reachable(bootstrap_root, tmp_path):
    tools = tmp_path / "tools"
    _make_executable(tools, "mycc")
    _write_registry(
        bootstrap_root,
        {"schema_id": "aiworkhub.toolchains.v1", "toolchains": {"mycc": _entry(tools, "mycc")}},
    )

    entry = server._bootstrap_repository_rules()["toolchain_registry"]

    assert entry["state"] == "valid"
    assert entry["toolchain_count"] == 1
    assert entry["toolchains"] == [{"name": "mycc", "reachable": True, "reason": "ok"}]
    assert "hint" not in entry


def test_bootstrap_valid_unreachable(bootstrap_root, tmp_path):
    _write_registry(
        bootstrap_root,
        {"schema_id": "aiworkhub.toolchains.v1", "toolchains": {"gone": _entry(tmp_path / "gone", "gonecc")}},
    )

    entry = server._bootstrap_repository_rules()["toolchain_registry"]

    assert entry["state"] == "valid"
    assert entry["toolchains"][0]["name"] == "gone"
    assert entry["toolchains"][0]["reachable"] is False
    assert entry["toolchains"][0]["reason"].startswith("root_missing:")


def test_bootstrap_invalid(bootstrap_root):
    _write_registry(bootstrap_root, {"schema_id": "nope", "toolchains": {}})

    entry = server._bootstrap_repository_rules()["toolchain_registry"]

    assert entry == {
        "state": "invalid",
        "path": _REL,
        "schema": "aiworkhub.toolchains.v1",
        "reason": "toolchain_registry_invalid:schema_id_mismatch",
    }


def test_bootstrap_block_stays_compact(bootstrap_root, tmp_path):
    long_root = tmp_path / ("missing_" + "x" * 150)
    toolchains = {f"tc{i:02d}": _entry(long_root, f"cc{i:02d}") for i in range(12)}
    _write_registry(bootstrap_root, {"schema_id": "aiworkhub.toolchains.v1", "toolchains": toolchains})

    full = toolchain_registry.registry_status(bootstrap_root)
    entry = server._bootstrap_repository_rules()["toolchain_registry"]

    assert len(full["toolchains"]) == 12
    assert entry["toolchain_count"] == 12
    assert len(entry["toolchains"]) == server._BOOTSTRAP_TOOLCHAIN_ROWS_MAX == 8
    assert entry["toolchains_truncated"] is True
    assert all(len(row["reason"]) <= server._BOOTSTRAP_RULES_REASON_MAX_CHARS for row in entry["toolchains"])
    assert any(len(row["reason"]) > server._BOOTSTRAP_RULES_REASON_MAX_CHARS for row in full["toolchains"])


def test_bootstrap_status_failure_is_unknown_not_raised(bootstrap_root, monkeypatch):
    def explode(_root):
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "_bootstrap_toolchain_registry_entry", explode)

    block = server._bootstrap_repository_rules()

    assert block["toolchain_registry"]["state"] == "unknown"
    assert block["toolchain_registry"]["reason"].startswith("RuntimeError")


# --- environment preflight summary ------------------------------------------


def test_preflight_summary_fold_passes_registry_through(tmp_path):
    status = toolchain_registry.registry_status(_repo(tmp_path))

    folded = mcp_summary_folds.fold_preflight_summary({"toolchain_registry": status}, adapter_id=None)

    assert folded["toolchain_registry"] == status


# --- docs/GETTING_STARTED.md --------------------------------------------------


def _doc_section() -> str:
    text = _DOC.read_text(encoding="utf-8")
    match = re.search(r"^### Toolchain registry\n(.*?)(?=^#{2,3} )", text, flags=re.M | re.S)
    assert match, "docs/GETTING_STARTED.md lacks a '### Toolchain registry' section"
    return match.group(1)


def test_getting_started_documents_registry_and_the_other_file():
    section = _doc_section()

    assert _REL in section
    assert "aiworkhub.toolchains.v1" in section
    assert "aiworkhub.toolchain.json" in section
    assert "declares_toolchain" in section


def test_getting_started_example_parses(tmp_path):
    block = re.search(r"```json\n(.*?)```", _doc_section(), flags=re.S)
    assert block, "the Toolchain registry section has no ```json example"
    document = json.loads(block.group(1))
    assert document["schema_id"] == toolchain_registry.REGISTRY_SCHEMA_ID

    # The example uses one host's absolute paths; keep it verbatim where they
    # are absolute and map them under tmp_path elsewhere, so the schema, keys
    # and shape are what this asserts on every host.
    for entry in document["toolchains"].values():
        for field in ("roots", "path_prepend"):
            entry[field] = [
                item if os.path.isabs(item) else str(tmp_path / "abs" / item.replace(":", ""))
                for item in entry.get(field, [])
            ]

    registry = toolchain_registry.parse_registry(json.dumps(document).encode("utf-8"), tmp_path / "repo")

    assert len(registry.toolchains) == 1
    assert registry.toolchains[0].executables
