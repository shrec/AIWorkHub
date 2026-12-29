"""NF-2026-03376: a warm seed-closure call re-parses nothing that did not change.

``resolve_local_python_imports`` (modules that bind ``importlib``) and
``joined_path_segment_support`` (declared tests and their helpers) keep pure
per-file results in bounded process-local caches keyed by the sha256 of the
file text.  The rows, their order and the errors must not change.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

import pytest

from aiworkhub import python_import_closure as closure
from aiworkhub import worker_workspace
from aiworkhub import worker_workspace_path_segments as segments
from aiworkhub.worker_workspace import WorkspaceError

SEEDS = ("src/pkg/seed.py",)
DYNAMIC = "src/pkg/dyn.py"
PY_TEST = "tests/test_joined.py"
PY_HELPER = "tests/helper_mod.py"

DYN_TEXT = """\
import importlib
importlib.import_module("pkg.first")
importlib.import_module(".helpers", package="pkg")
importlib.import_module(".relative_pkg", __package__)
try:
    importlib.import_module("pkg.tried")
except ImportError:
    pass
if True:
    importlib.import_module("pkg.guarded")
from pkg.starred import *
importlib.import_module("pkg.after_star")


def later():
    return importlib.import_module("pkg.inside_function")


class Holder:
    attribute = importlib
"""

TRACKED = {
    "src/pkg/__init__.py": "",
    "src/pkg/plain.py": "import os\nfrom . import helpers\n",
    "src/pkg/helpers.py": "VALUE = 1\n",
    "src/pkg/relative_pkg.py": "RELATIVE = 1\n",
    "src/pkg/first.py": "FIRST = 1\n",
    "src/pkg/tried.py": "TRIED = 1\n",
    "src/pkg/guarded.py": "GUARDED = 1\n",
    "src/pkg/starred.py": "STARRED = 1\n",
    "src/pkg/after_star.py": "AFTER = 1\n",
    DYNAMIC: DYN_TEXT,
    "src/pkg/seed.py": "from . import plain, dyn\n",
    PY_TEST: (
        "from pathlib import Path\n"
        "from helper_mod import X\n"
        'DATA = Path(__file__).parent / "data" / "x.txt"\n'
    ),
    PY_HELPER: 'import os\nX = os.path.join("data", "y.txt")\n',
    "tests/data/x.txt": "x\n",
    "tests/data/y.txt": "y\n",
    "tests/data/z.txt": "z\n",
}


def _tracked(_repo: Path, paths: Iterable[str]) -> set[str]:
    """Every existing file counts as tracked (the sandbox lane cannot run git)."""
    return set(paths)


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _clear_caches() -> None:
    closure.clear_process_import_records()
    closure.clear_dynamic_import_records()
    segments.clear_path_segment_cache()


@pytest.fixture(autouse=True)
def _clean_caches():
    _clear_caches()
    yield
    _clear_caches()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for relative, text in TRACKED.items():
        _write(root, relative, text)
    # The cache under test sits in front of the existence and containment
    # checks, not of git.
    monkeypatch.setattr(worker_workspace, "_tracked_repository_paths", _tracked)
    return root


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = ast.parse

    def counting(source, filename="<unknown>", *args, **kwargs):
        calls.append(str(filename))
        return real(source, filename, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting)
    return calls


def _closure(repo: Path, seeds=SEEDS) -> tuple[str, ...]:
    return closure.resolve_local_python_imports(repo, seeds)


def _segments(repo: Path, tests=(PY_TEST,)) -> tuple[str, ...]:
    return segments.joined_path_segment_support(repo, tests)


def test_second_call_over_unchanged_files_parses_nothing(
    repo: Path, parsed: list[str]
) -> None:
    cold_closure = _closure(repo)
    cold_segments = _segments(repo)
    assert DYNAMIC in cold_closure and "src/pkg/first.py" in cold_closure
    assert "tests/data/x.txt" in cold_segments and "tests/data/y.txt" in cold_segments
    assert DYNAMIC in parsed and len(parsed) > 3
    parsed.clear()
    assert _closure(repo) == cold_closure
    assert _segments(repo) == cold_segments
    assert parsed == []
    # The cache changes how much is parsed, never what is returned.
    assert closure.resolve_local_python_imports(
        repo, SEEDS, use_cache=False
    ) == cold_closure


def test_changed_importlib_module_is_the_only_file_reparsed(
    repo: Path, parsed: list[str]
) -> None:
    _closure(repo)
    _write(repo, "src/pkg/second.py", "SECOND = 1\n")
    _write(repo, DYNAMIC, DYN_TEXT + 'importlib.import_module("pkg.second")\n')
    parsed.clear()
    warm = _closure(repo)
    assert parsed == [DYNAMIC]
    assert "src/pkg/second.py" not in warm  # sits behind the star import taint
    _write(repo, DYNAMIC, 'import importlib\nimportlib.import_module("pkg.second")\n')
    parsed.clear()
    warm = _closure(repo)
    # The changed file, plus the module it newly pulls in (never parsed before).
    assert sorted(parsed) == [DYNAMIC, "src/pkg/second.py"]
    assert "src/pkg/second.py" in warm
    _clear_caches()
    assert _closure(repo) == warm


def test_changed_plain_module_is_the_only_file_reparsed(
    repo: Path, parsed: list[str]
) -> None:
    _closure(repo)
    _write(repo, "src/pkg/plain.py", "import os\nfrom . import helpers\nEDITED = 1\n")
    parsed.clear()
    warm = _closure(repo)
    assert parsed == ["src/pkg/plain.py"]
    assert "src/pkg/helpers.py" in warm
    _clear_caches()
    assert _closure(repo) == warm


def test_changed_helper_is_the_only_segment_file_reparsed(
    repo: Path, parsed: list[str]
) -> None:
    before = _segments(repo)
    assert "tests/data/z.txt" not in before
    _write(repo, PY_HELPER, 'import os\nX = os.path.join("data", "z.txt")\n')
    parsed.clear()
    warm = _segments(repo)
    assert len(parsed) == 1
    assert "tests/data/z.txt" in warm and "tests/data/y.txt" not in warm
    _clear_caches()
    assert _segments(repo) == warm


def test_caches_never_grow_past_their_bound(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closure, "_DYNAMIC_MAX_ENTRIES", 3)
    monkeypatch.setattr(segments, "_SEGMENT_CACHE_MAX_ENTRIES", 3)
    seeds = []
    tests = []
    for index in range(8):
        _write(
            repo,
            f"src/pkg/many{index}.py",
            f"import importlib\nimportlib.import_module('pkg.helpers')\nN = {index}\n",
        )
        _write(repo, f"tests/test_many{index}.py", f"N = {index}\n")
        seeds.append(f"src/pkg/many{index}.py")
        tests.append(f"tests/test_many{index}.py")
    first = _closure(repo, tuple(seeds))
    assert 0 < len(closure._DYNAMIC_RECORDS) <= 3
    assert _closure(repo, tuple(seeds)) == first
    assert len(closure._DYNAMIC_RECORDS) <= 3
    first_segments = _segments(repo, tuple(tests))
    assert 0 < len(segments._SEGMENT_CACHE) <= 3
    assert _segments(repo, tuple(tests)) == first_segments
    assert len(segments._SEGMENT_CACHE) <= 3


def test_dynamic_cache_holds_no_tree_and_no_function_body(repo: Path) -> None:
    _closure(repo)
    assert closure._DYNAMIC_RECORDS
    for record in closure._DYNAMIC_RECORDS.values():
        for statement in record[2]:
            assert not isinstance(statement, ast.Module)
            assert not getattr(statement, "body", None)
            assert not getattr(statement, "decorator_list", None)


def test_dynamic_records_are_not_written_to_the_on_disk_store(repo: Path) -> None:
    runtime = repo / ".aiworkhub" / "runtime"
    runtime.mkdir(parents=True)
    _closure(repo)
    stored = (runtime / closure._CACHE_FILE).read_text(encoding="utf-8")
    assert "importlib" not in stored
    entries = closure.json.loads(stored)["entries"]
    digests = set(closure._DYNAMIC_RECORDS)
    assert digests and not digests & set(entries)


def test_syntax_error_answers_the_same_on_both_calls(
    repo: Path, parsed: list[str]
) -> None:
    _write(repo, "tests/test_broken.py", "def broken(:\n")
    tests = ("tests/test_broken.py", PY_TEST)
    first = _segments(repo, tests)
    assert "tests/data/x.txt" in first
    parsed.clear()
    assert _segments(repo, tests) == first
    assert parsed == []  # even the failed parse is a pure function of the text
    _write(repo, "src/pkg/broken.py", "def broken(:\n")
    _write(repo, "src/pkg/seed.py", "from . import broken\n")
    messages = []
    for _ in range(2):
        with pytest.raises(WorkspaceError) as caught:
            _closure(repo)
        messages.append(str(caught.value))
    assert messages[0] == messages[1]
    assert "validation_python_import_parse_failed:src/pkg/broken.py" in messages[0]
