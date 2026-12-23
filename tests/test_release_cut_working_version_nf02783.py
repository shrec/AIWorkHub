"""NF-2026-02783: a release whose version equals the local-VSIX working version.

After a local VSIX build the working version X is already written into the version files
with no tag vX. ``release_cut`` accepts X as the cut's version then (the bump is a no-op),
and still refuses a version below X, a version whose tag exists and a successor that breaks
the x.y.99 -> x.(y+1).0 rollover.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, Sequence

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
WORKING = "1.4.7"
VERSION_FILE = "src/aiworkhub/_version.py"


def _load(name: str) -> ModuleType:
    module_name = f"nf02783_{name}"
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module  # dataclasses resolve their module through sys.modules
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


@pytest.fixture(scope="module")
def release_cut() -> ModuleType:
    return _load("release_cut")


@pytest.fixture(scope="module")
def release_metadata() -> ModuleType:
    return _load("release_metadata")


def _write_repo(root: Path, version: str) -> None:
    """A fixture repository whose version files and CHANGELOG all name ``version``."""

    (root / "src" / "aiworkhub").mkdir(parents=True)
    (root / VERSION_FILE).write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "vscode-extension").mkdir()
    package = {"name": "aiworkhub", "version": version}
    lock = {"version": version, "packages": {"": {"version": version}}}
    (root / "vscode-extension" / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (root / "vscode-extension" / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    (root / "vscode-extension" / "extension.js").write_text(
        f'const EXPECTED_MCP_PACKAGE_VERSION = "{version}";\n', encoding="utf-8"
    )
    server = {"version": version, "packages": [{"version": version}]}
    (root / "server.json").write_text(json.dumps(server), encoding="utf-8")
    (root / "CHANGELOG.md").write_text(f"## [{version}]\n\nnotes\n", encoding="utf-8")


def _cut(release_cut: ModuleType, root: Path, version: str, tags: Sequence[str]) -> Any:
    """A ReleaseCut over ``root`` whose git answers only ``rev-parse`` for ``tags``."""

    calls: list[list[str]] = []

    def runner(
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        command = list(argv)
        calls.append(command)
        if command[:2] == ["git", "status"]:
            # NF-2026-02888: the local build check asks for the release files' status; a dirty
            # release document gives the release commit its content, so the step goes on.
            return release_cut.Completed(0, " M CHANGELOG.md\0")
        assert command[:2] == ["git", "rev-parse"], f"unexpected command {command}"
        found = command[-1].removeprefix("refs/tags/") in tags
        return release_cut.Completed(0 if found else 1)

    host = release_cut.Host(
        root=root,
        runner=runner,
        python=sys.executable,
        cpu_count=4,
        env={},
        is_windows=False,
        out=lambda line: None,
    )
    cut = release_cut.ReleaseCut(release_cut.Options(version=version), host)
    cut.git_calls = calls
    return cut


def test_equal_working_version_without_tag_proceeds_with_no_bump(
    release_cut: ModuleType, release_metadata: ModuleType, tmp_path: Path
) -> None:
    _write_repo(tmp_path, WORKING)
    cut = _cut(release_cut, tmp_path, WORKING, tags=[])

    detail = cut._step_version()

    assert detail == f"working version already at {WORKING} (local build), no tag"
    assert cut.current == WORKING
    before = {
        path: (tmp_path / path).read_bytes()
        for path in (VERSION_FILE, *release_metadata.PROJECTION_FILES)
    }
    cut._step_bump()
    after = {path: (tmp_path / path).read_bytes() for path in before}
    assert after == before
    assert release_metadata.canonical_version(tmp_path) == WORKING


def test_equal_working_version_with_tag_is_refused(
    release_cut: ModuleType, tmp_path: Path
) -> None:
    _write_repo(tmp_path, WORKING)
    cut = _cut(release_cut, tmp_path, WORKING, tags=[f"v{WORKING}"])

    with pytest.raises(release_cut.StepFailed, match=f"tag v{WORKING} already exists"):
        cut._step_version()


def test_lower_version_is_refused(release_cut: ModuleType, tmp_path: Path) -> None:
    _write_repo(tmp_path, WORKING)
    cut = _cut(release_cut, tmp_path, "1.4.6", tags=[])

    with pytest.raises(release_cut.StepFailed, match="not greater than the current version"):
        cut._step_version()
    assert cut.git_calls == []


def test_successor_still_passes_and_rollover_rule_is_kept(
    release_cut: ModuleType, release_metadata: ModuleType, tmp_path: Path
) -> None:
    _write_repo(tmp_path, WORKING)
    assert _cut(release_cut, tmp_path, "1.4.8", tags=[])._step_version() == f"{WORKING} -> 1.4.8"
    with pytest.raises(ValueError, match="rolls over"):
        release_metadata.validate_release("1.4.99", "1.4.100", tag_exists=False)
    assert release_metadata.validate_release("1.4.99", "1.5.0", tag_exists=False) is False


def test_bump_still_refuses_a_lower_version(
    release_metadata: ModuleType, tmp_path: Path
) -> None:
    _write_repo(tmp_path, WORKING)

    with pytest.raises(ValueError, match="not greater than the current version"):
        release_metadata.bump(tmp_path, "1.4.6")
    assert release_metadata.canonical_version(tmp_path) == WORKING
