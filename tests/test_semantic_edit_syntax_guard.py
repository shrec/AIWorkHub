from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from aiworkhub import semantic_edit, semantic_edit_applier


@pytest.fixture(autouse=True)
def _fresh_js_availability_probe():
    # A monkeypatched node must never leave a cached verdict for the next test.
    semantic_edit.js_syntax_check_available.cache_clear()
    yield
    semantic_edit.js_syntax_check_available.cache_clear()


def _write(root: Path, name: str, text: str) -> Path:
    target = root / name
    target.write_text(text, encoding="utf-8")
    return target


def _prepare(root: Path, name: str, start: int, end: int):
    return semantic_edit.prepare_line_target(
        root,
        path=name,
        start_line=start,
        end_line=end,
        allowed_writes=[name],
    )


def test_python_dropped_except_header_is_refused_and_bytes_unchanged(tmp_path: Path):
    before = "try:\n    x = 1\nexcept Exception:\n    y = 2\n"
    _write(tmp_path, "x.py", before)
    target = _prepare(tmp_path, "x.py", 3, 3)
    before_bytes = (tmp_path / "x.py").read_bytes()
    with pytest.raises(semantic_edit.SemanticEditError) as excinfo:
        semantic_edit_applier.replace_prepared_range(
            tmp_path, target, "    y = 99\n", allowed_writes=["x.py"]
        )
    assert "semantic_edit_syntax_regression" in str(excinfo.value)
    assert (tmp_path / "x.py").read_bytes() == before_bytes


def test_valid_python_replacement_applies(tmp_path: Path):
    before = "try:\n    x = 1\nexcept Exception:\n    y = 2\n"
    _write(tmp_path, "x.py", before)
    target = _prepare(tmp_path, "x.py", 2, 2)
    next_text, _metrics = semantic_edit_applier.replace_prepared_range(
        tmp_path, target, "    x = 2\n", allowed_writes=["x.py"]
    )
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == (
        "try:\n    x = 2\nexcept Exception:\n    y = 2\n"
    )
    compile(next_text, "x.py", "exec", dont_inherit=True)


def test_invalid_preimage_still_applies(tmp_path: Path):
    before = "def f(:\n    pass\n"
    _write(tmp_path, "x.py", before)
    target = _prepare(tmp_path, "x.py", 1, 1)
    next_text, _metrics = semantic_edit_applier.replace_prepared_range(
        tmp_path, target, "def g():\n", allowed_writes=["x.py"]
    )
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "def g():\n    pass\n"


def test_js_guard_disabled_without_node(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    result = semantic_edit.syntax_regression(
        "foo.js", "async function f() {\n}\n", "broken\n{\n"
    )
    assert result == ""


def test_js_dropped_function_header_is_flagged_when_node_available():
    if not semantic_edit.js_syntax_check_available():
        pytest.skip("node syntax check unavailable here")
    before = "async function f() {\n  await g();\n}\n"
    after = "  await g();\n}\n"
    result = semantic_edit.syntax_regression("foo.js", before, after)
    assert result.startswith("semantic_edit_syntax_regression:foo.js:1:")
    assert result.endswith(
        " -- a replacement must re-emit every line of the prepared"
        " range it keeps; omitted lines are deleted"
    )


def test_js_guard_never_touches_system_temp_dir(monkeypatch):
    if not semantic_edit.js_syntax_check_available():
        pytest.skip("node syntax check unavailable here")

    def _refuse(*_args, **_kwargs):
        raise AssertionError("JS syntax guard must not use the system temp dir")

    for name in ("TemporaryDirectory", "mkdtemp", "mkstemp", "NamedTemporaryFile"):
        monkeypatch.setattr(tempfile, name, _refuse)
    before = "async function f() {\n  await g();\n}\n"
    after = "  await g();\n}\n"
    result = semantic_edit.syntax_regression("foo.js", before, after)
    assert result.startswith("semantic_edit_syntax_regression:foo.js:")
    assert semantic_edit.syntax_regression("foo.js", before, before) == ""


def test_js_mjs_and_cjs_use_module_aware_parse():
    if not semantic_edit.js_syntax_check_available():
        pytest.skip("node syntax check unavailable here")
    esm = "import x from 'y';\nexport const z = x;\n"
    assert semantic_edit.syntax_regression("m.mjs", esm, esm) == ""
    assert semantic_edit.syntax_regression("m.js", esm, esm) == ""
    assert semantic_edit.syntax_regression("m.mjs", esm, "export const = ;\n").startswith(
        "semantic_edit_syntax_regression:m.mjs:"
    )
    cjs = "const a = require('a');\nmodule.exports = a;\n"
    assert semantic_edit.syntax_regression("c.cjs", cjs, "const = ;\n").startswith(
        "semantic_edit_syntax_regression:c.cjs:"
    )


def test_node_that_cannot_run_is_not_a_regression_and_reports_unavailable(monkeypatch):
    calls: list[list[str]] = []

    def _fake_run(argv, *_args, **kwargs):
        calls.append(list(argv))
        assert "input" in kwargs
        return subprocess.CompletedProcess(argv, 1, b"", b"Access is denied.\r\n")

    monkeypatch.setattr(shutil, "which", lambda _name: "C:/fake/node.exe")
    monkeypatch.setattr(subprocess, "run", _fake_run)
    result = semantic_edit.syntax_regression(
        "foo.js", "const a = 1;\n", "  await g();\n}\n"
    )
    assert result == ""
    assert semantic_edit.js_syntax_check_available() is False
    assert calls
    for argv in calls:
        assert argv[0] == "C:/fake/node.exe"
        assert argv[-1] == "-"
        assert "--check" in argv


def test_baseline_syntax_error_still_skips_guard(monkeypatch):
    def _fake_run(argv, *_args, **_kwargs):
        return subprocess.CompletedProcess(
            argv, 1, b"", b"[stdin]:1\nfoo(\n   ^\n\nSyntaxError: Unexpected end of input\n"
        )

    monkeypatch.setattr(shutil, "which", lambda _name: "C:/fake/node.exe")
    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert semantic_edit.syntax_regression("foo.cjs", "foo(\n", "bar(\n") == ""
