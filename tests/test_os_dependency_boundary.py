from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_os_dependency_boundary as checker


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".aiworkhub/config/development_rules.json"


def _symlink_or_skip(link: Path, target: Path) -> None:
    """Create a directory symlink, skipping only when the OS refuses the privilege."""

    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink creation not permitted")
        raise


@pytest.mark.parametrize("module", ["fcntl", "msvcrt"])
def test_ast_import_scanner_matches_valid_import_forms(tmp_path, module):
    positives = [
        f"import {module}; import os\n",
        f"if True: import {module}\n",
        f"import {module}.submodule as dependency\n",
        f"from {module}.submodule import (\n    value,\n)\n",
        f"import os, {module}, sys\n",
    ]
    for index, source in enumerate(positives):
        root, config = _fixture(tmp_path / str(index), {"sample.py": source}, [])
        counts = checker.scan_repository(root, checker.load_manifest(config))
        assert counts[("src/aiworkhub/sample.py", f"import_{module}")] == 1


@pytest.mark.parametrize("module", ["fcntl", "msvcrt"])
def test_ast_import_scanner_ignores_non_import_lookalikes(tmp_path, module):
    negatives = [
        f"import os as {module}\n",
        f"import prefix_{module}\n",
        f"import {module}_suffix\n",
        f"# import os, {module}\n",
        f'example = "import os, {module}"\n',
        f'example = """\nimport {module}\n"""\n',
        f"from .{module} import value\n",
    ]
    for index, source in enumerate(negatives):
        root, config = _fixture(tmp_path / str(index), {"sample.py": source}, [])
        assert checker.scan_repository(root, checker.load_manifest(config)) == {}


@pytest.mark.parametrize("module", ["fcntl", "msvcrt"])
def test_ast_import_scanner_fails_closed_on_syntax_error(tmp_path, module):
    root, config = _fixture(tmp_path, {"sample.py": f"if True import {module}\n"}, [])
    with pytest.raises(
        ValueError,
        match=r"invalid Python syntax in scan input: src/aiworkhub/sample\.py:1:\d+",
    ):
        checker.scan_repository(root, checker.load_manifest(config))


def _fixture(tmp_path: Path, files: dict[str, str], baseline: list[dict[str, object]]) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / "src/aiworkhub").mkdir(parents=True)
    for name, source in files.items():
        path = root / "src/aiworkhub" / name
        path.write_text(source, encoding="utf-8")
    raw = json.loads(CONFIG.read_text(encoding="utf-8"))
    raw["os_dependency_boundary"]["baseline"] = baseline
    total = sum(int(entry["count"]) for entry in baseline)
    raw["os_dependency_boundary"]["measurement"].update(reference_total=total, current_total=total, accepted_predecessor_delta=0)
    config = root / "rules.json"
    config.write_text(json.dumps(raw), encoding="utf-8")
    return root, config


def test_current_tree_passes_and_baseline_is_sorted():
    manifest = checker.load_manifest(CONFIG)
    assert checker.check(ROOT, CONFIG) == []
    boundary = manifest.os_dependency_boundary
    assert boundary is not None
    keys = [(entry.path, entry.pattern) for entry in boundary.baseline]
    # 153 -> 145: the scanner used to match its patterns against raw source, so
    # a docstring DESCRIBING an OS dependency was counted as one. Twelve of the
    # recorded matches were prose, including development_rules.py -- the file
    # that declares the rule -- recorded as violating it. The boundary now
    # measures code only, so the number finally means what it says.
    # 139 -> 143 on 2026-09-07: two new modules declared four real dependencies
    # against existing precedent -- db_writer.py takes a cross-process advisory
    # lock (import_fcntl + import_msvcrt, exactly as source_graph.py and
    # workspace_hygiene.py already do) and both it and tool_recipes_store.py
    # open sqlite, as every other *_store.py in the baseline does. The tree
    # still carries 18 FEWER OS dependencies than the reference commit.
    # 143 -> 135 on 2026-09-08, and the arithmetic is the point:
    #   +1 recipe_runner.py:os_name_eq -- a new module's single `_is_windows()`
    #      predicate, the precedent every other module already sets.
    #   +4 review_orchestrator.py:sqlite_connect 2 -> 6 -- four more
    #      `with closing(sqlite3.connect(...))` blocks in the queue work; all
    #      six close, so sqlite_context_managers_close still holds.
    #   -3 db_writer.py import_fcntl/import_msvcrt/sqlite_connect were never
    #      real. The module is byte-identical to the commit that recorded them,
    #      it opens no connection, and its line 110 says outright "There is
    #      deliberately no fcntl/msvcrt branching in this module": the three
    #      entries were read off prose. A decrease never fails the ratchet, so
    #      nothing ever challenged them -- the claim above about db_writer.py
    #      taking an advisory lock is the error, kept here as the record.
    #   -1 process_launcher.py:os_name_ne, -2 runtime_adapters.py:os_name_eq,
    #      -2 worker_workspace.py:os_name_eq (10 -> 8) and -5
    #      worker_workspace.py:os_name_ne (9 -> 4) -- real removals from this
    #      wave's refactors.
    # 143 + 5 - 3 - 10 = 135, now 26 FEWER than the reference commit.
    # 135 -> 136 on 2026-09-08, and the +1 is a SCOPE change, not a new
    # dependency: the seven operator recipe scripts moved from ``scripts/``,
    # which this scanner does not read, into ``src/aiworkhub/recipes/``, which
    # it does. They had to move -- their recipes' argv named
    # ``scripts/recipes/<name>.py``, a path that exists only in this checkout,
    # so every one of them was unrunnable in the repositories AIWorkHub
    # manages. Two dependencies came with them and only one survived review:
    #   +1 recipes/_common.py:sqlite_connect -- the task queue is opened
    #      ``mode=ro&immutable=1``, and ``sqlite_readonly.connect_readonly``
    #      cannot express ``immutable=1``. Dropping it would make an audit read
    #      take a lock and replay the WAL of a database a live launch is
    #      writing, which is exactly what these read-only modules must not do.
    #      The move was still an improvement: the URI is now built with
    #      ``Path.as_uri()`` instead of an f-string, closing the ``#``-in-path
    #      hole that opened a DIFFERENT file read-write, and ``PRAGMA
    #      query_only=ON`` was added -- both guarantees the facade documents.
    #   +0 recipes/repo_test_subset.py:sys_platform -- deleted rather than
    #      recorded. As a bare script it could not import the sanctioned
    #      facade; as a package module it can, and now calls
    #      ``platform_io.is_windows()``.
    # 136 -> 137 on 2026-09-11: process_launcher_launch_isolated.py's
    # ``launch_isolated`` gained one ``sys.platform`` read when the AppContainer
    # supervisor identity was propagated into it -- a real new dependency, not
    # a scope change.
    # 137 -> 130 on 2026-09-20: four existing identities fell by eight
    # measured occurrences (core.py os_name_ne -1, review_orchestrator.py
    # sqlite_connect -5, worker_workspace.py os_name_eq -1/sys_platform -1).
    # The new SDLC case store adds one SQLite connection, matching the existing
    # per-store connection precedent. Keep its identity explicit and ratchet
    # every real decrease instead of preserving stale allowance.
    # 130 -> 131 on 2026-10-30: card_read_roots.py takes one os_name_eq for
    # drive-relative path rejection. The module must stay import-free so the
    # direct-script worker supervisor can load it, so it cannot reach the
    # facade -- recipe_runner.py's single predicate is the precedent. The three
    # other new identities of the release (build_lane.py, toolchain_registry.py,
    # process_launcher_launch_isolated.py) were routed through
    # ``platform_io.is_windows()`` instead of recorded.
    # 131 -> 132 on 2026-11-06: tool_guard_hook.py opens the Source Graph
    # database read-only (as_uri + mode=ro + query_only) to decide indexed-ness.
    # It is copied byte-for-byte into .claude/hooks and must import nothing from
    # aiworkhub, so it cannot reach sqlite_readonly -- card_read_roots.py is the
    # precedent. storage_retention.py's new session-document reader was routed
    # through sqlite_readonly.connect_readonly instead of recorded.
    # 132 -> 133 on 2026-12-04: shared_store_guard.py opens one writable sqlite
    # connection as the backup-API destination of a snapshot/restore;
    # sqlite_readonly cannot be a backup target. Its reads go through
    # sqlite_readonly.connect_readonly and restore reuses _backup, so the module
    # records one identity, not three.
    # 133 -> 137 on 2026-12-05: process_launcher_supervisor_detach.py (NF-2026-02484)
    # is the supervisor trampoline, run by path. It parses the launcher's
    # ``--creationflags`` value and forwards it to Popen unchanged: four token
    # reads, no OS branch of its own -- the launcher still chooses the flags.
    # 137 -> 138 on 2026-12-12: tool_guard_hook.py's rehydrate_brief passes
    # CREATE_NO_WINDOW to the compaction-rehydrate child so no console window
    # opens. The hook is copied byte-for-byte into .claude/hooks and imports
    # nothing from aiworkhub, so it cannot reach platform_io -- the 131 -> 132
    # precedent.
    # 138 -> 136 on 2026-12-29: context_cache.py was deleted, and its two entries
    # (def_atomic, os_name_eq) left the baseline with it.
    assert sum(entry.count for entry in boundary.baseline) == 136


def test_new_identity_and_same_identity_growth_fail(tmp_path):
    baseline = [{"path": "src/aiworkhub/a.py", "pattern": "sys_platform", "count": 1}]
    root, config = _fixture(tmp_path, {"a.py": "sys.platform\nsys.platform\n", "b.py": "os.name == 'nt'\n"}, baseline)
    failures = checker.check(root, config)
    assert any("violation growth" in failure for failure in failures)
    assert any("new violation identity" in failure for failure in failures)


def test_offsetting_decrease_cannot_hide_growth_but_genuine_decrease_passes(tmp_path):
    baseline = [
        {"path": "src/aiworkhub/a.py", "pattern": "sys_platform", "count": 2},
        {"path": "src/aiworkhub/b.py", "pattern": "os_name_eq", "count": 1},
    ]
    root, config = _fixture(tmp_path, {"a.py": "sys.platform\n", "b.py": "os.name == 'nt'\nos.name == 'posix'\n"}, baseline)
    assert any("violation growth" in failure for failure in checker.check(root, config))
    (root / "src/aiworkhub/b.py").write_text("", encoding="utf-8")
    assert checker.check(root, config) == []


def test_missing_malformed_or_symlinked_inputs_fail_closed(tmp_path):
    with pytest.raises(ValueError):
        checker.load_manifest(tmp_path / "missing.json")
    malformed = tmp_path / "bad.json"
    malformed.write_text("{}", encoding="utf-8")
    with pytest.raises(Exception):
        checker.load_manifest(malformed)


def test_declared_scan_root_symlink_fails_closed_before_scanning(tmp_path):
    root, config = _fixture(tmp_path, {}, [])
    scan_root = root / "src/aiworkhub"
    scan_root.rmdir()
    alternate = root / "alternate"
    alternate.mkdir()
    (alternate / "would_scan.py").write_text("sys.platform\n", encoding="utf-8")
    _symlink_or_skip(scan_root, alternate)

    with pytest.raises(ValueError, match="scan root must not be a symlink"):
        checker.check(root, config)


def test_nested_directory_symlink_fails_closed_without_following_it(tmp_path):
    root, config = _fixture(tmp_path, {}, [])
    tracked_directory = root / "tracked"
    tracked_directory.mkdir()
    (tracked_directory / "violation.py").write_text("sys.platform\n", encoding="utf-8")
    nested = root / "src/aiworkhub/nested"
    nested.mkdir()
    _symlink_or_skip(nested / "linked", tracked_directory)

    with pytest.raises(ValueError, match="symlink in scan input"):
        checker.check(root, config)


def test_generator_cli_rejects_symlinked_root_with_exit_2(tmp_path):
    linked_root = tmp_path / "linked-root"
    _symlink_or_skip(linked_root, ROOT)

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/generate_os_dependency_boundary_baseline.py"),
            "--root",
            str(linked_root),
            "--check",
            str(CONFIG),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stdout == "baseline generation failed closed: repository root must not be a symlink\n"


def test_checker_cli_rejects_nonexistent_root_with_exit_2(tmp_path):
    missing_root = tmp_path / "missing-root"

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_os_dependency_boundary.py"),
            "--root",
            str(missing_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stdout.startswith("os-dependency boundary check failed closed: ")
    assert str(missing_root) in result.stdout
    assert "Traceback" not in result.stdout
    assert result.stderr == ""


def test_exemption_widening_is_rejected():
    raw = json.loads(CONFIG.read_text(encoding="utf-8"))
    raw["os_dependency_boundary"]["sanctioned_modules"].append("src/aiworkhub/anything.py")
    from aiworkhub.development_rules import ManifestValidationError, parse_manifest
    with pytest.raises(ManifestValidationError):
        parse_manifest(copy.deepcopy(raw))


def test_prose_that_describes_a_dependency_is_not_a_dependency(tmp_path):
    """A docstring naming a pattern must not be counted as using it."""
    source = (
        '"""This module explains why os.name == "nt" branches are avoided."""\n'
        "# also mentioned in a comment: sys.platform\n"
        "VALUE = 1\n"
    )
    root, config = _fixture(tmp_path, {"prose.py": source}, [])
    assert checker.scan_repository(root, checker.load_manifest(config)) == {}


def test_real_code_beside_prose_is_still_counted(tmp_path):
    """Stripping prose must not become stripping evidence."""
    source = (
        '"""Explains os.name == "nt" at length."""\n'
        "import os\n"
        "IS_WINDOWS = os.name == 'nt'\n"
    )
    root, config = _fixture(tmp_path, {"mixed.py": source}, [])
    counts = checker.scan_repository(root, checker.load_manifest(config))
    assert counts[("src/aiworkhub/mixed.py", "os_name_eq")] == 1


def test_an_untokenizable_file_fails_closed(tmp_path):
    """Never fall back to scanning raw text -- that restores the phantom counts."""
    root, config = _fixture(tmp_path, {"broken.py": 'x = "unterminated\n'}, [])
    with pytest.raises(ValueError, match="invalid Python syntax in scan input"):
        checker.scan_repository(root, checker.load_manifest(config))
