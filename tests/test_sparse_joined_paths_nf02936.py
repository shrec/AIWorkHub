"""NF-2026-02936: the sparse seed closure follows joined path segments.

``vscode-extension/test/extension-static.test.js`` reads
``path.join(root, 'media', 'app.css')`` and ``tests/test_exchange_client_nf02841.py``
loads ``exchange_server/aiworkhub_exchange.py`` through the
``spec_from_file_location`` loader of its local helper
``tests/test_exchange_server.py``.  Neither names a whole path literal, so the
sparse worker tree lacked both files and correct candidates went red with
ENOENT / FileNotFoundError.  The closure now seeds the tracked files such
segments spell (in the test and its local test helpers) and every tracked
non-code file under a JS test's package root -- with no project.json
``worker_materialize`` default, tracked files only, never an unsafe path.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub.worker_workspace_path_segments import (  # noqa: E402
    anchored_candidates,
    joined_path_segment_support,
    js_segment_runs,
    js_tokens,
    python_segment_runs,
)
from aiworkhub.worker_workspace_validation_authority import (  # noqa: E402
    _declared_workspace_seed_closure,
)

JS_TEST = "vscode-extension/test/extension-static.test.js"
PY_TEST = "tests/test_exchange_client_nf02841.py"

JS_TEST_TEXT = """\
"use strict";
const fs = require("fs");
const path = require("path");
const helper = require("./helper");
const root = path.resolve(__dirname, "..");
const read = (rel) => fs.readFileSync(path.join(root, rel), "utf8");
// path.join(root, "..", "docs", "commented.txt") is a comment, not a call
const css = fs.readFileSync(path.join(root, 'media', 'app.css'), "utf8");
const vsix = read("test/package-vsix.js");
const html = fs.readFileSync(path.join(root, "..", "docs", "dashboard", "index.html"), "utf8");
const pattern = /["'`]/g;
const escape = path.join(root, "..", "..", "..", "outside.txt");
const hidden = path.join(root, ".secret", "token.txt");
const untracked = path.join(root, "media", "untracked.css");
const quoted = 'path.join(root, "..", "docs", "never.txt")';
"""

JS_HELPER_TEXT = """\
const path = require("path");
module.exports = path.join(__dirname, "..", "..", "shared", "helper-data.txt");
"""

PY_CLIENT_TEXT = """\
from typing import Any

import pytest


@pytest.fixture(scope="module")
def exchange() -> Any:
    from test_exchange_server import _load_module

    return _load_module()


def test_loaded(exchange: Any) -> None:
    assert exchange.VALUE == 1
"""

PY_SERVER_TEXT = """\
import importlib.util
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "exchange_server" / "aiworkhub_exchange.py"
SCHEMA = Path(REPO_ROOT, "exchange_server", "schema.sql")
NOTES = os.path.join(str(REPO_ROOT), "exchange_server", "notes.txt")
LOCAL_ONLY = REPO_ROOT / "exchange_server" / "local_only.py"
SECRET = REPO_ROOT / "exchange_server" / ".env"
ESCAPE = REPO_ROOT / ".." / ".." / ".." / "outside.txt"
JOINED = "/".join(["exchange_server", "unrelated.txt"])
MODULE_NAME = "aiworkhub_exchange_under_test"


def _load_module():
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _legacy_spec():
    return importlib.util.spec_from_file_location("legacy", "exchange_server/legacy.py")
"""

TRACKED = {
    "src/app.py": "VALUE = 1\n",
    "vscode-extension/package.json": '{"name": "fixture-extension"}\n',
    JS_TEST: JS_TEST_TEXT,
    "vscode-extension/test/helper.js": JS_HELPER_TEXT,
    "vscode-extension/test/package-vsix.js": "module.exports = {};\n",
    "vscode-extension/media/app.css": "body {}\n",
    "vscode-extension/media/logo.svg": "<svg/>\n",
    "vscode-extension/src/unrelated.js": "module.exports = 1;\n",
    "vscode-extension/.secret/token.txt": "secret\n",
    "docs/dashboard/index.html": "<html></html>\n",
    "docs/never.txt": "only named inside a string\n",
    "docs/commented.txt": "only named inside a comment\n",
    "shared/helper-data.txt": "data\n",
    PY_TEST: PY_CLIENT_TEXT,
    "tests/test_exchange_server.py": PY_SERVER_TEXT,
    "tests/test_unrelated.py": (
        "from pathlib import Path\n"
        'P = Path(__file__).parents[1] / "exchange_server" / "unrelated.txt"\n'
    ),
    "exchange_server/aiworkhub_exchange.py": "VALUE = 1\n",
    "exchange_server/schema.sql": "create table t (x);\n",
    "exchange_server/notes.txt": "notes\n",
    "exchange_server/legacy.py": "LEGACY = True\n",
    "exchange_server/unrelated.txt": "not referenced by a declared test\n",
    "exchange_server/.env": "TOKEN=1\n",
}
UNTRACKED = (
    "exchange_server/local_only.py",
    "vscode-extension/media/untracked.css",
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    for relative, text in TRACKED.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    for relative in UNTRACKED:  # canonical files git does not track
        (repo / relative).write_text("untracked\n", encoding="utf-8", newline="\n")
    (tmp_path / "outside.txt").write_text("outside\n", encoding="utf-8")
    assert not (repo / ".aiworkhub" / "config" / "project.json").exists()
    return repo


def _card(*validation: str) -> dict:
    return {
        "allowed_writes": ["src/app.py"],
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        "validation": list(validation),
    }


def _seeded(repo: Path, card: dict) -> set[str]:
    _live, _support, seeded = _declared_workspace_seed_closure(
        repo, card, tuple(card["allowed_writes"])
    )
    return set(seeded)


NEVER_SEEDED = {
    *UNTRACKED,
    "vscode-extension/.secret/token.txt",
    "exchange_server/.env",
    "outside.txt",
    "docs/never.txt",
    "docs/commented.txt",
}


def test_js_validation_test_seeds_joined_media_and_repository_files(tmp_path):
    repo = _repo(tmp_path)
    seeded = _seeded(repo, _card(f"node --test {JS_TEST}"))
    assert "vscode-extension/media/app.css" in seeded
    assert "vscode-extension/test/package-vsix.js" in seeded
    assert "docs/dashboard/index.html" in seeded
    assert "shared/helper-data.txt" in seeded  # through the local ./helper
    assert not NEVER_SEEDED & seeded
    assert not any(row.startswith("..") or row.startswith("/") for row in seeded)


def test_js_package_root_seeds_tracked_non_code_assets_only(tmp_path):
    repo = _repo(tmp_path)
    seeded = _seeded(repo, _card(f"node --test {JS_TEST}"))
    assert "vscode-extension/media/logo.svg" in seeded  # never named, still seeded
    assert "vscode-extension/package.json" in seeded
    assert "vscode-extension/src/unrelated.js" not in seeded  # code, not an asset
    assert "vscode-extension/media/untracked.css" not in seeded
    assert "vscode-extension/.secret/token.txt" not in seeded


def test_pytest_helper_loader_seeds_exchange_server_module(tmp_path):
    repo = _repo(tmp_path)
    seeded = _seeded(repo, _card(f"python -m pytest -q {PY_TEST}"))
    assert "exchange_server/aiworkhub_exchange.py" in seeded
    assert "tests/test_exchange_server.py" in seeded
    assert "exchange_server/schema.sql" in seeded  # Path(ROOT, ...)
    assert "exchange_server/notes.txt" in seeded  # os.path.join
    assert "exchange_server/legacy.py" in seeded  # spec_from_file_location literal
    assert "exchange_server/local_only.py" not in seeded  # untracked
    assert "exchange_server/.env" not in seeded  # dot-prefixed
    assert "exchange_server/unrelated.txt" not in seeded  # str.join, undeclared test
    assert not NEVER_SEEDED & seeded


def test_only_declared_tests_are_scanned(tmp_path):
    repo = _repo(tmp_path)
    seeded = _seeded(repo, _card(f"python -m pytest -q {PY_TEST}"))
    # tests/test_unrelated.py names exchange_server/unrelated.txt, but it is not
    # a declared validation test: no repository-wide content scan reaches it.
    assert "exchange_server/unrelated.txt" not in seeded
    assert "vscode-extension/media/app.css" not in seeded
    without_validation = _seeded(repo, _card())
    assert "exchange_server/aiworkhub_exchange.py" not in without_validation
    assert "vscode-extension/media/app.css" not in without_validation


def _loose_tree(tmp_path: Path) -> Path:
    loose = tmp_path / "loose"
    (loose / "tests").mkdir(parents=True)
    (loose / "data").mkdir()
    (loose / "data" / "x.txt").write_text("x\n", encoding="utf-8")
    (loose / "tests" / "test_x.py").write_text(
        'from pathlib import Path\nP = Path(__file__).parents[1] / "data" / "x.txt"\n',
        encoding="utf-8",
    )
    return loose


def test_untracked_repository_yields_no_segment_seeds(tmp_path, monkeypatch):
    # NF-2026-03251: git answers successfully with no rows (the files exist but
    # no index tracks them): an empty listing, not an error.  Scripted, so it
    # holds on hosts where native git cannot run.
    from aiworkhub import worker_workspace

    loose = _loose_tree(tmp_path)
    monkeypatch.setattr(
        worker_workspace,
        "_run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    assert joined_path_segment_support(loose, ["tests/test_x.py"]) == ()


def test_failed_listing_is_an_environment_error_not_an_empty_seed(tmp_path, monkeypatch):
    from aiworkhub import worker_workspace, worker_workspace_ext

    loose = _loose_tree(tmp_path)
    monkeypatch.setattr(worker_workspace_ext, "TRACKED_LISTING_RETRY_PAUSE_SECONDS", 0)
    monkeypatch.setattr(
        worker_workspace,
        "_run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 128, "", "fatal: not a git repository"),
    )
    with pytest.raises(worker_workspace_ext.TrackedListingError):
        joined_path_segment_support(loose, ["tests/test_x.py"])


def test_js_tokens_skip_comments_strings_and_regex_literals():
    tokens = js_tokens(JS_TEST_TEXT)
    runs = js_segment_runs(tokens)
    assert ("media", "app.css") in runs
    assert ("..", "docs", "dashboard", "index.html") in runs
    assert ("test/package-vsix.js",) in runs
    assert not any("commented.txt" in run for run in runs)
    assert not any("never.txt" in run for run in runs)
    assert ("str", "use strict") in tokens


def test_python_runs_cover_path_builders_but_not_str_join():
    runs = python_segment_runs(ast.parse(PY_SERVER_TEXT))
    assert ("exchange_server", "aiworkhub_exchange.py") in runs
    assert ("exchange_server", "schema.sql") in runs
    assert ("exchange_server", "notes.txt") in runs
    assert ("exchange_server/legacy.py",) in runs
    assert not any("unrelated.txt" in run for run in runs)


def test_anchored_candidates_never_escape_the_repository():
    assert anchored_candidates("a/b/t.js", ("..", "..", "..", "x")) == set()
    assert anchored_candidates("a/t.py", ("/etc", "passwd")) == set()
    assert anchored_candidates("a/t.py", ("C:\\Windows", "x")) == set()
    assert anchored_candidates("a/b/t.js", ("media", "app.css")) == {
        "a/b/media/app.css",
        "a/media/app.css",
        "media/app.css",
    }


def _plain_tree(tmp_path: Path) -> Path:
    """The fixture layout without git, for hosts where ``git init`` is denied."""
    root = tmp_path / "plain"
    for relative, text in TRACKED.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    for relative in UNTRACKED:
        (root / relative).write_text("untracked\n", encoding="utf-8", newline="\n")
    (tmp_path / "outside.txt").write_text("outside\n", encoding="utf-8")
    return root


def _fake_index(monkeypatch) -> list[tuple[str, ...]]:
    """Stand in for ``git ls-files``: TRACKED is the index; pathspecs may be dirs."""
    from aiworkhub import worker_workspace

    calls: list[tuple[str, ...]] = []

    def tracked(_repo: Path, candidates) -> set[str]:
        paths = tuple(candidates)
        calls.append(paths)
        rows: set[str] = set()
        for spec in paths:
            rows |= {
                row
                for row in TRACKED
                if spec == "." or row == spec or row.startswith(f"{spec}/")
            }
        return rows

    monkeypatch.setattr(worker_workspace, "_tracked_repository_paths", tracked)
    return calls


def test_segment_pipeline_against_a_fake_index(tmp_path, monkeypatch):
    root = _plain_tree(tmp_path)
    calls = _fake_index(monkeypatch)
    js_rows = set(joined_path_segment_support(root, [JS_TEST]))
    assert {
        "vscode-extension/media/app.css",
        "vscode-extension/media/logo.svg",
        "vscode-extension/package.json",
        "vscode-extension/test/package-vsix.js",
        "vscode-extension/test/helper.js",
        "docs/dashboard/index.html",
        "shared/helper-data.txt",
    } <= js_rows
    assert "vscode-extension/src/unrelated.js" not in js_rows
    assert not NEVER_SEEDED & js_rows
    assert all(len(paths) <= 128 for paths in calls)  # chunked git argv
    py_rows = set(joined_path_segment_support(root, [PY_TEST]))
    assert {
        "tests/test_exchange_server.py",
        "exchange_server/aiworkhub_exchange.py",
        "exchange_server/schema.sql",
        "exchange_server/notes.txt",
        "exchange_server/legacy.py",
    } <= py_rows
    assert "exchange_server/unrelated.txt" not in py_rows
    assert not NEVER_SEEDED & py_rows
    assert not any(row.startswith(("..", "/")) for row in js_rows | py_rows)


def test_segment_seeds_reach_the_closure_against_a_fake_index(tmp_path, monkeypatch):
    root = _plain_tree(tmp_path)
    _fake_index(monkeypatch)
    js_seeded = _seeded(root, _card(f"node --test {JS_TEST}"))
    assert "vscode-extension/media/app.css" in js_seeded
    py_seeded = _seeded(root, _card(f"python -m pytest -q {PY_TEST}"))
    assert "exchange_server/aiworkhub_exchange.py" in py_seeded
    assert not NEVER_SEEDED & (js_seeded | py_seeded)


def test_package_assets_that_do_not_fit_are_left_out_not_refused(tmp_path, monkeypatch):
    from aiworkhub import worker_workspace

    names = ("package.json", "test/a.test.js", "a.css", "b.css")
    for name in names:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        worker_workspace, "_tracked_repository_paths", lambda _repo, _paths: set(names)
    )
    assert "a.css" in joined_path_segment_support(tmp_path, ["test/a.test.js"])
    monkeypatch.setattr(worker_workspace, "MAX_SEED_FILES", 2)
    assert joined_path_segment_support(tmp_path, ["test/a.test.js"]) == ()


def test_python_run_joins_a_path_constructor_head():
    runs = python_segment_runs(ast.parse('Path("exchange_server") / "x.py"'))
    assert ("exchange_server", "x.py") in runs
