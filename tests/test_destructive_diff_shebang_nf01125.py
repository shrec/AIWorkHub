"""NF-2026-01125: extensionless shebang scripts are measured by destructive-diff."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub.quality_evidence import (
    DESTRUCTIVE_SOURCE_SUFFIXES,
    STATUS_FAILED,
    destructive_shebang_suffix,
    run_destructive_diff_checks,
)


def _python_body() -> str:
    lines: list[str] = []
    for index in range(60):
        lines.extend([
            f"def public_{index}(value):",
            f"    total = value + {index}",
            "    return total",
            "",
        ])
    return "\n".join(lines) + "\n"


def _shell_body() -> str:
    return "\n".join(f"echo line_{index}" for index in range(250)) + "\n"


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _run(tmp_path: Path, relative: str, before: str, after: str):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    _write(baseline, relative, before)
    _write(candidate, relative, after)
    return run_destructive_diff_checks(baseline, candidate, changed_paths=[relative])


@pytest.mark.parametrize(
    ("first_line", "expected"),
    [
        ("#!/usr/bin/env python3", ".py"),
        ("#!/usr/bin/env python", ".py"),
        ("#!/usr/bin/python3.12", ".py"),
        ("#!/usr/bin/env -S python3 -u", ".py"),
        ("#! /usr/bin/env PYTHONUTF8=1 python3", ".py"),
        ("#!/bin/bash", ".sh"),
        ("#!/bin/sh -e", ".sh"),
        ("#!/usr/bin/env zsh", ".sh"),
        ("#!/bin/dash", ".sh"),
        ("#!/usr/bin/env node", ".js"),
        ("#!/usr/bin/ruby", ".rb"),
        ("#!/usr/bin/env perl", ".pl"),
        ("#!/usr/bin/python3\r", ".py"),
        ("#!/usr/bin/env lua", ""),
        ("#!/usr/bin/env", ""),
        ("#!", ""),
        ("# just a comment", ""),
        ("print('no shebang')", ""),
    ],
)
def test_shebang_suffix_mapping(tmp_path: Path, first_line: str, expected: str) -> None:
    path = tmp_path / "script"
    path.write_bytes((first_line + "\nrest\n").encode("utf-8"))
    assert destructive_shebang_suffix(path) == expected


def test_shebang_suffix_is_binary_safe_and_read_failure_is_empty(tmp_path: Path) -> None:
    binary = tmp_path / "blob"
    binary.write_bytes(b"\x00\xff\xfe#!/usr/bin/env python3\n")
    assert destructive_shebang_suffix(binary) == ""
    undecodable = tmp_path / "odd"
    undecodable.write_bytes(b"#!/usr/bin/\xffpython3\n")
    assert destructive_shebang_suffix(undecodable) == ""
    assert destructive_shebang_suffix(tmp_path / "missing") == ""
    assert destructive_shebang_suffix(tmp_path) == ""


def test_shebang_read_is_bounded(tmp_path: Path) -> None:
    path = tmp_path / "long"
    path.write_bytes(b"#!" + b" " * 4096 + b"/usr/bin/python3\n")
    assert destructive_shebang_suffix(path) == ""


def test_extensionless_python_flagged_like_py_file(tmp_path: Path) -> None:
    before = "#!/usr/bin/env python3\n" + _python_body()
    after = "#!/usr/bin/env python3\nprint('hollow')\n"
    script = _run(tmp_path / "a", "bin/foo", before, after)
    module = _run(tmp_path / "b", "bin/foo.py", before, after)
    assert len(script) == len(module) == 1
    assert script[0].status == module[0].status == STATUS_FAILED
    assert script[0].summary == module[0].summary
    assert "public_api_loss" in script[0].summary
    assert script[0].check_id == "builtin:destructive_diff:bin/foo"


def test_extensionless_bash_matches_sh_file(tmp_path: Path) -> None:
    before = "#!/bin/bash\n" + _shell_body()
    after = "#!/bin/bash\necho hollow\n"
    script = _run(tmp_path / "a", "bin/run", before, after)
    shell = _run(tmp_path / "b", "bin/run.sh", before, after)
    if ".sh" in DESTRUCTIVE_SOURCE_SUFFIXES:
        assert len(script) == len(shell) == 1
        assert script[0].status == shell[0].status == STATUS_FAILED
        assert script[0].summary == shell[0].summary
    else:
        assert script == shell == []


@pytest.mark.parametrize(
    "first_line",
    ["", "plain text header", "#!/usr/bin/env lua", "#!/usr/bin/ruby", "#!/usr/bin/perl"],
)
def test_extensionless_without_known_measured_shebang_is_skipped(
    tmp_path: Path, first_line: str
) -> None:
    before = first_line + "\n" + _shell_body()
    assert _run(tmp_path, "bin/tool", before, "x\n") == []


def test_extension_files_ignore_shebang(tmp_path: Path) -> None:
    before = "#!/usr/bin/env python3\n" + _python_body()
    assert _run(tmp_path / "a", "notes.txt", before, "x\n") == []
    flagged = _run(tmp_path / "b", "tool.py", before, "x\n")
    assert len(flagged) == 1 and flagged[0].status == STATUS_FAILED


def test_extensionless_missing_baseline_is_skipped(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    baseline.mkdir()
    _write(candidate, "bin/new", "#!/usr/bin/env python3\n" + _python_body())
    assert run_destructive_diff_checks(baseline, candidate, changed_paths=["bin/new"]) == []
