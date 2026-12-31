"""NF-2026-03342: the direct-importer scan decides by text and parses only what text cannot.

An import line that binds a module decides the file with no parse; ``ast`` decides only the
files whose text match is not conclusive. The text answer is a superset of the ``ast``
answer, so no importer is missed: a test that names a module only inside a string literal
runs one more test, never one less.
"""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from aiworkhub import accept_neighbour_direct as direct_mod
from aiworkhub import accept_neighbour_tests as neighbours

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET = "aiworkhub.target_mod"
HUB = "aiworkhub.core"
SMALL = "aiworkhub.accept_neighbour_direct"

# The fifteen spellings of a direct binding of ``aiworkhub.target_mod`` (NF-2026-02390).
SPELLINGS = (
    "from aiworkhub import target_mod\n",
    "from aiworkhub import target_mod as tm\n",
    "from aiworkhub import other, target_mod, third\n",
    "import aiworkhub.target_mod\n",
    "import aiworkhub.target_mod as tm\n",
    "from aiworkhub.target_mod import VALUE\n",
    "from aiworkhub.target_mod import (\n    VALUE,\n    OTHER,\n)\n",
    "def test_inner(monkeypatch):\n    from aiworkhub import target_mod\n",
    "def test_patch(monkeypatch):\n    monkeypatch.setattr('aiworkhub.target_mod.VALUE', 2)\n",
    "import importlib\nMOD = importlib.import_module('aiworkhub.target_mod')\n",
    "import pytest\nfrom aiworkhub import target_mod  # noqa: F401\n",
    "if True:\n    import aiworkhub.target_mod\n",
    "try:\n    from aiworkhub import target_mod\nexcept ImportError:\n    target_mod = None\n",
    'PATCH = "aiworkhub.target_mod.helper"\n',
    "class TestX:\n    def test_y(self):\n        from aiworkhub.target_mod import helper\n",
)

# Look-alikes that bind nothing.
LOOKALIKES = (
    "from aiworkhub import reexporter\n",
    "from aiworkhub import target_mod_extra\nX = 'target_mod'\n",
    "import aiworkhub.target_modular\n",
)

# Import-list shapes, each with whether ``ast`` binds the module.
SHAPES = (
    ("from aiworkhub import (  # noqa: F401\n    other,\n    target_mod,\n)\n", True),
    ("from aiworkhub import other, \\\n    target_mod\n", True),
    ("from aiworkhub import (\r\n    other,\r\n    target_mod,\r\n)\r\n", True),
    ("from aiworkhub import (\n    other,  # target_mod\n    third,\n)\n", False),
    ("from aiworkhub import other  # target_mod\n", False),
    ("from aiworkhub import (\n    other,  # the store (canonical)\n    target_mod,\n)\n", True),
    ("from aiworkhub import (\n    other,  # the store (canonical)\n    third,\n)\ntarget_mod = 1\n", False),
    ("import sys\r\nfrom aiworkhub import target_mod\r\n", True),
    ("x = 1; import aiworkhub.target_mod\n", True),
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _ast_answer(text: str, modules: tuple[str, ...]) -> frozenset[str]:
    return direct_mod.bound_modules(ast.parse(text.encode("utf-8")), modules)


def _parse_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real_parse = ast.parse

    def counting(source: object, *args: object, **kwargs: object) -> ast.AST:
        calls.append("parse")
        return real_parse(source, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(direct_mod.ast, "parse", counting)
    return calls


@pytest.mark.parametrize("text", SPELLINGS)
def test_every_spelling_binds_the_module(tmp_path: Path, text: str) -> None:
    path = _write(tmp_path / "tests" / "test_spelling.py", text)
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset({TARGET})
    assert _ast_answer(text, (TARGET,)) == frozenset({TARGET})


@pytest.mark.parametrize("text", LOOKALIKES)
def test_lookalikes_bind_nothing(tmp_path: Path, text: str) -> None:
    path = _write(tmp_path / "tests" / "test_lookalike.py", text)
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset()
    assert _ast_answer(text, (TARGET,)) == frozenset()


@pytest.mark.parametrize(("text", "binds"), SHAPES)
def test_import_list_shapes_keep_the_ast_answer(tmp_path: Path, text: str, binds: bool) -> None:
    path = _write(tmp_path / "tests" / "test_shape.py", text)
    expected = frozenset({TARGET}) if binds else frozenset()
    assert _ast_answer(text, (TARGET,)) == expected
    assert direct_mod.direct_bindings(path, (TARGET,)) == expected


def test_an_import_line_inside_a_string_counts_as_bound(tmp_path: Path) -> None:
    text = 'WRITE = """\nfrom aiworkhub import target_mod\n"""\n'
    path = _write(tmp_path / "tests" / "test_writer.py", text)
    # Text binds it (one test more); ``ast`` sees only a string constant.
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset({TARGET})
    assert _ast_answer(text, (TARGET,)) == frozenset()


def test_a_plain_from_import_is_decided_with_no_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _parse_calls(monkeypatch)
    path = _write(tmp_path / "tests" / "test_plain.py", "from aiworkhub import target_mod\n")
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset({TARGET})
    assert calls == []


def test_a_name_only_in_a_string_is_parsed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _parse_calls(monkeypatch)
    path = _write(tmp_path / "tests" / "test_string.py", 'PATCH = "aiworkhub.target_mod.helper"\n')
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset({TARGET})
    assert len(calls) == 1


def test_a_syntax_error_with_a_sure_import_line_is_bound_without_a_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _parse_calls(monkeypatch)
    path = _write(tmp_path / "tests" / "test_broken.py", "from aiworkhub import target_mod\ndef (:\n")
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset({TARGET})
    assert calls == []


def test_a_syntax_error_that_neither_pattern_matches_is_not_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _parse_calls(monkeypatch)
    path = _write(tmp_path / "tests" / "test_broken.py", "def (:\nX = 'target_mod'\n")
    assert direct_mod.direct_bindings(path, (TARGET,)) == frozenset()
    assert calls == []


def test_an_unreadable_file_binds_every_module(tmp_path: Path) -> None:
    missing = tmp_path / "tests" / "test_missing.py"
    assert direct_mod.direct_bindings(missing, (TARGET, HUB)) == frozenset({TARGET, HUB})


def test_an_oversized_file_binds_each_module_it_mentions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _parse_calls(monkeypatch)
    big = "# target_mod\n" + " " * direct_mod.DIRECT_SCAN_MAX_BYTES
    path = _write(tmp_path / "tests" / "test_big.py", big)
    assert direct_mod.direct_bindings(path, (TARGET, HUB)) == frozenset({TARGET})
    assert calls == []


def _timed(path: Path, data: bytes) -> float:
    """The best of three runs of ``direct_bindings`` on ``data``; the answer must be empty."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        bound = direct_mod.direct_bindings(path, (TARGET,))
        best = min(best, time.perf_counter() - started)
    assert bound == frozenset()
    return best


def test_a_megabyte_line_without_a_match_is_not_quadratic(tmp_path: Path) -> None:
    small = b"from aiworkhub import " + b"a, " * 21_250 + b"target_mod_x\n"
    big = b"from aiworkhub import " + b"a, " * 340_000 + b"target_mod_x\n"
    t_small = _timed(tmp_path / "tests" / "small.py", small)
    t_big = _timed(tmp_path / "tests" / "big.py", big)
    # Linear: 16x the bytes costs about 16x the time; quadratic would cost about 256x. The
    # bound lies 4x from both, so a busy machine does not decide the answer.
    assert t_big <= 64 * t_small + 0.01


def test_an_unclosed_import_list_of_100000_names_is_not_quadratic(tmp_path: Path) -> None:
    def unclosed(count: int) -> bytes:
        names = b"".join(b"    name_%d,\n" % index for index in range(count))
        return b"from aiworkhub import (\n" + names + b"target_mod_x\n"

    t_small = _timed(tmp_path / "tests" / "small.py", unclosed(6_250))
    t_big = _timed(tmp_path / "tests" / "big.py", unclosed(100_000))
    assert t_big <= 64 * t_small + 0.01


def test_the_result_keeps_candidate_order_for_any_worker_count(tmp_path: Path) -> None:
    names = ("tests/test_z.py", "tests/test_a.py", "tests/test_m.py", "tests/test_b.py")
    candidates = tuple(
        (name, _write(tmp_path / name, "from aiworkhub import target_mod\n")) for name in names
    )
    sequential = direct_mod.scan_direct_bindings(candidates, (TARGET,), workers=1)
    assert tuple(test for test, _bound in sequential) == names
    for workers in (2, 3, 8):
        assert direct_mod.scan_direct_bindings(candidates, (TARGET,), workers=workers) == sequential


def test_is_direct_importer_is_gone() -> None:
    assert not hasattr(direct_mod, "is_direct_importer")


def test_text_first_never_misses_an_importer_in_any_collected_test_file() -> None:
    modules = (HUB, SMALL)
    checked = 0
    for _test, path in neighbours._collected_tests(REPO_ROOT, bounded=False):
        try:
            tree = ast.parse(path.read_bytes())
        except (OSError, SyntaxError, ValueError):
            continue
        expected = direct_mod.bound_modules(tree, modules)
        missed = expected - direct_mod.direct_bindings(path, modules)
        assert not missed, f"{path.name} binds {sorted(missed)} by ast; the text scan missed it"
        checked += 1
    assert checked > 0
