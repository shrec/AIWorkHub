"""NF-2026-01045: the sparse worktree seeds every file a triggered gate reads.

The blocking ``release-metadata`` quality check runs
``scripts/release_metadata.py check`` inside the sparse worker worktree. It
used to die with ``[Errno 2] ... CHANGELOG.md`` (or server.json) because only
declared/closure paths were seeded. A quality.json check row now declares the
tracked ``inputs`` its command reads, and they are seeded whenever the row's
``paths`` selector matches a path the card touches.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import quality_evidence, worker_workspace  # noqa: E402
from aiworkhub import worker_workspace_gate_seed as gate_seed  # noqa: E402
from aiworkhub.worker_workspace import WorkspaceError  # noqa: E402

RELEASE_SCRIPT = "scripts/release_metadata.py"
VERSION = "1.2.3"

# Consistent release metadata for VERSION, keyed by repo-relative path.  Every
# entry of the real ``release-metadata`` row's ``inputs`` must have a fixture
# here (asserted below), so a declared input is never silently absent.
RELEASE_FIXTURE: dict[str, str] = {
    "CHANGELOG.md": f"# Changelog\n\n## [{VERSION}] - 2026-12-01\n\n- probe\n",
    "README.md": f"# Probe\n\n## What's new in {VERSION}\n\n- probe\n",
    "server.json": json.dumps(
        {"name": "probe", "version": VERSION, "packages": [{"version": VERSION}]}
    )
    + "\n",
    "pyproject.toml": '[project]\nname = "probe"\n',
    "src/aiworkhub/__init__.py": '"""probe."""\n',
    "src/aiworkhub/_version.py": f'__version__ = "{VERSION}"\n',
    "vscode-extension/package.json": json.dumps({"name": "probe", "version": VERSION})
    + "\n",
    "vscode-extension/package-lock.json": json.dumps(
        {"version": VERSION, "packages": {"": {"version": VERSION}}}
    )
    + "\n",
    "vscode-extension/extension.js": (
        f'const EXPECTED_MCP_PACKAGE_VERSION = "{VERSION}";\n'
    ),
    "vscode-extension/README.md": f"# Probe\n\n## What's new in {VERSION}\n\n- probe\n",
    "vscode-extension/CHANGELOG.md": f"# Changelog\n\n## {VERSION} — 2026-12-01\n\n- probe\n",
}


def _real_quality_config() -> dict:
    return json.loads(
        (REPO_ROOT / ".aiworkhub" / "quality.json").read_text(encoding="utf-8")
    )


def _real_release_row() -> dict:
    (row,) = [c for c in _real_quality_config()["checks"] if c["id"] == "release-metadata"]
    return row


def _release_module():
    spec = importlib.util.spec_from_file_location(
        "release_metadata_nf01045", REPO_ROOT / RELEASE_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="")


def _quality(root: Path, checks: list[dict]) -> None:
    _write(root, ".aiworkhub/quality.json", json.dumps({"checks": checks}))


def _row(**extra) -> dict:
    return {
        "id": "probe",
        "kind": "build",
        "command": ["{python}", "probe.py"],
        "paths": ["vscode-extension/package.json"],
        **extra,
    }


# --- the real declaration ---------------------------------------------------


def test_release_row_declares_every_file_check_opens() -> None:
    row = _real_release_row()
    quality_evidence._validate_declared_check(row)
    module = _release_module()
    opened = {
        module.CANONICAL_VERSION_FILE,
        *module.PROJECTION_FILES,
        *module.RELEASE_DOCUMENTS,
        RELEASE_SCRIPT,
    }
    assert opened <= set(row["inputs"]), opened - set(row["inputs"])
    assert set(row["inputs"]) <= set(RELEASE_FIXTURE) | {RELEASE_SCRIPT}


# --- unit: selection and refusal -------------------------------------------


def test_absent_quality_config_adds_nothing(tmp_path: Path) -> None:
    assert gate_seed.quality_gate_input_support(
        tmp_path, ("vscode-extension/package.json",)
    ) == set()


def test_row_without_inputs_adds_nothing(tmp_path: Path) -> None:
    _quality(tmp_path, [_row()])
    assert gate_seed.quality_gate_input_support(
        tmp_path, ("vscode-extension/package.json",)
    ) == set()


def test_untouched_paths_seed_nothing(tmp_path: Path) -> None:
    _write(tmp_path, "CHANGELOG.md", "x\n")
    _quality(tmp_path, [_row(inputs=["CHANGELOG.md"])])
    assert gate_seed.quality_gate_input_support(tmp_path, ("src/app.py",)) == set()
    assert gate_seed.quality_gate_input_support(tmp_path, ()) == set()


def test_touched_path_seeds_declared_inputs(tmp_path: Path) -> None:
    _write(tmp_path, "CHANGELOG.md", "x\n")
    _write(tmp_path, "docs/server.json", "{}\n")
    _quality(tmp_path, [_row(inputs=["CHANGELOG.md", "docs\\server.json"])])
    assert gate_seed.quality_gate_input_support(
        tmp_path, ("src/app.py", "vscode-extension/package.json")
    ) == {"CHANGELOG.md", "docs/server.json"}


def test_matcher_is_the_gate_selector_with_negation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "CHANGELOG.md", "x\n")
    row = _row(
        inputs=["CHANGELOG.md"],
        paths=["vscode-extension/**", "!vscode-extension/*.md"],
        minimum_risk="critical",
    )
    _quality(tmp_path, [row])
    calls: list[tuple[str, ...]] = []
    owner = quality_evidence._declared_check_applicability

    def spy(entry, *, changed_paths, effective_risk_tier):
        calls.append(tuple(changed_paths))
        return owner(
            entry, changed_paths=changed_paths, effective_risk_tier=effective_risk_tier
        )

    monkeypatch.setattr(quality_evidence, "_declared_check_applicability", spy)
    assert gate_seed.quality_gate_input_support(
        tmp_path, ("vscode-extension/README.md",)
    ) == set()
    # A minimum_risk never narrows seeding: the paths alone decide.
    assert gate_seed.quality_gate_input_support(
        tmp_path, ("vscode-extension/src/x.js",)
    ) == {"CHANGELOG.md"}
    assert calls == [("vscode-extension/README.md",), ("vscode-extension/src/x.js",)]


@pytest.mark.parametrize(
    "declared",
    [
        "server.json",  # missing
        "/etc/passwd",
        "C:/data/x.json",
        "a/../CHANGELOG.md",
        "../outside.json",
        ".git/config",
        ".aiworkhub/quality.json",
        "",
        7,
    ],
)
def test_unsafe_or_missing_input_refuses(tmp_path: Path, declared) -> None:
    _write(tmp_path, "CHANGELOG.md", "x\n")
    _quality(tmp_path, [_row(inputs=["CHANGELOG.md", declared])])
    with pytest.raises(WorkspaceError) as caught:
        gate_seed.quality_gate_input_support(tmp_path, ("vscode-extension/package.json",))
    assert str(caught.value).startswith("quality_gate_input_missing:")


def test_symlinked_input_refuses(tmp_path: Path) -> None:
    _write(tmp_path, "CHANGELOG.md", "x\n")
    try:
        os.symlink(tmp_path / "CHANGELOG.md", tmp_path / "server.json")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink_unavailable:{exc}")
    _quality(tmp_path, [_row(inputs=["server.json"])])
    with pytest.raises(WorkspaceError, match="^quality_gate_input_missing:server.json$"):
        gate_seed.quality_gate_input_support(tmp_path, ("vscode-extension/package.json",))


def test_malformed_inputs_field_and_config_refuse(tmp_path: Path) -> None:
    _quality(tmp_path, [_row(inputs="CHANGELOG.md")])
    with pytest.raises(WorkspaceError, match="^quality_gate_inputs_invalid:probe$"):
        gate_seed.quality_gate_input_support(tmp_path, ("vscode-extension/package.json",))
    _write(tmp_path, ".aiworkhub/quality.json", "{not json")
    with pytest.raises(WorkspaceError, match="^quality_gate_config_malformed:"):
        gate_seed.quality_gate_input_support(tmp_path, ("vscode-extension/package.json",))


# --- end to end: the sparse worker workspace --------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _release_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    _write(repo, ".gitignore", ".aiworkhub/runtime/\n")
    _write(repo, "src/app.py", "VALUE = 1\n")
    for relative, text in RELEASE_FIXTURE.items():
        _write(repo, relative, text)
    _write(
        repo,
        RELEASE_SCRIPT,
        (REPO_ROOT / RELEASE_SCRIPT).read_text(encoding="utf-8"),
    )
    # The real row, verbatim: a wrong or missing declaration fails here.
    _quality(repo, [_real_release_row()])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _card(allowed: list[str]) -> dict:
    return {
        "allowed_writes": allowed,
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
    }


@pytest.fixture
def workspaces():
    created: list = []
    yield created
    for workspace in created:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def test_package_json_card_workspace_runs_release_metadata_check(
    tmp_path: Path, workspaces
) -> None:
    repo = _release_repo(tmp_path)
    workspace = worker_workspace.create_workspace(
        repo, "nf01045-release", _card(["vscode-extension/package.json"]), "validation"
    )
    workspaces.append(workspace)
    root = Path(workspace.path)
    for relative in _real_release_row()["inputs"]:
        assert (root / relative).is_file(), relative
    completed = subprocess.run(
        [sys.executable, RELEASE_SCRIPT, "check"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert json.loads(completed.stdout)["ok"] is True


def test_unrelated_card_workspace_gets_no_release_inputs(
    tmp_path: Path, workspaces
) -> None:
    repo = _release_repo(tmp_path)
    card = {**_card(["src/app.py"]), "checkout": "sparse"}
    workspace = worker_workspace.create_workspace(repo, "nf01045-unrelated", card, "validation")
    workspaces.append(workspace)
    root = Path(workspace.path)
    for relative in ("CHANGELOG.md", "server.json", "vscode-extension/CHANGELOG.md"):
        assert not (root / relative).exists(), relative


def test_missing_declared_input_refuses_provisioning(tmp_path: Path) -> None:
    repo = _release_repo(tmp_path)
    _git(repo, "rm", "-q", "server.json")
    _git(repo, "commit", "-q", "-m", "drop server.json")
    with pytest.raises(WorkspaceError, match="quality_gate_input_missing:server.json"):
        worker_workspace.create_workspace(
            repo, "nf01045-missing", _card(["vscode-extension/package.json"]), "validation"
        )
