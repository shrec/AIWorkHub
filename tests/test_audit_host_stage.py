"""Audit of ``aiworkhub.host_validation_stage`` (AUDIT_HOST_STAGE_20261229).

Every ``xfail`` below is strict, names the exact exception it expects and asserts the
CORRECT behaviour through a function production code calls. Each one has a plain
control test with the same setup and a neighbouring input that already works.
"""

from __future__ import annotations

import hashlib
import tracemalloc
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs

IMPL = "audit-implementation-digest"


def _spec(*commands: tuple[str, ...], tests: tuple[str, ...] = ()) -> hvs.HostStageSpec:
    return hvs.HostStageSpec(
        commands=tuple(tuple(command) for command in commands),
        sweep_tests=tests,
        sweep_processes=1 if tests else 0,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ----------------------------------------------------------------- 1. symlinked test input


def _link_setup(root: Path, *, linked: bool) -> tuple[Path, Path]:
    """``tests/test_a.py`` is a symlink (or a regular file) onto ``shared/test_real.py``."""
    real = root / "shared" / "test_real.py"
    _write(real, "def test_a():\n    assert 1\n")
    entry = root / "tests" / "test_a.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    if linked:
        try:
            entry.symlink_to(Path("..") / "shared" / "test_real.py")
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is not permitted on this host")
    else:
        entry.write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    return entry, real


def _digest_before_and_after_edit(root: Path, edited: Path) -> tuple[str, str]:
    spec = _spec(tests=("tests/test_a.py",))
    before = hvs.canonical_base_digest(root, spec)
    edited.write_text("def test_a():\n    assert 0\n", encoding="utf-8")
    return before, hvs.canonical_base_digest(root, spec)


def test_base_digest_follows_a_symlinked_test_input(tmp_path: Path) -> None:
    _entry, real = _link_setup(tmp_path, linked=True)
    before, after = _digest_before_and_after_edit(tmp_path, real)
    assert before and after
    assert before != after


def test_base_digest_follows_a_regular_test_input_control(tmp_path: Path) -> None:
    entry, _real = _link_setup(tmp_path, linked=False)
    before, after = _digest_before_and_after_edit(tmp_path, entry)
    assert before and after
    assert before != after


# ------------------------------------------------------------ 2. sweep id "." at creation


def _green_runner(argv: Any, cwd: Any) -> dict[str, Any]:
    return {
        "argv": list(argv),
        "returncode": 0,
        "timed_out": False,
        "stdout_tail": "1 passed\n",
        "stderr_tail": "",
    }


def _no_base_tree() -> hvs.TreeHandle:
    raise AssertionError("a green sweep builds no base tree")


def _declared_sweep_outcome(tree: Path, declared: str) -> dict[str, Any] | None:
    """Create the card field like ``card_host_fields``, then run it like the stage does."""
    try:
        tests, processes = hvs._sweep({"tests": [declared], "processes": 1})
    except hvs.HostStageError:
        return None  # refused at creation: no card exists that can never pass
    return hvs.run_sweep(
        tree,
        tests,
        processes,
        runner=_green_runner,
        python="python",
        build_base=_no_base_tree,
        base_oid="b" * 40,
        cpu_capacity=4,
    )


def test_sweep_of_the_tree_root_is_refused_at_creation_or_runs(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    record = _declared_sweep_outcome(tmp_path, ".")
    assert record is None or record.get("passed") is True, record.get("detail")


def test_sweep_of_a_test_directory_runs_control(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    record = _declared_sweep_outcome(tmp_path, "tests")
    assert record is not None
    assert record["passed"] is True
    assert "detail" not in record


# ------------------------------------------------------------ 3. state file removed mid-read


def _vanishing_read(target: Any, *_args: Any, **_kwargs: Any) -> bytes:
    Path(target).unlink()
    raise FileNotFoundError(str(target))


def test_state_file_removed_between_check_and_read_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / hvs.RESULT_FILE
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(hvs.platform_io, "retrying_read_bytes", _vanishing_read)
    assert hvs._read_json(path) is None


def test_state_file_present_or_absent_reads_plainly_control(tmp_path: Path) -> None:
    path = tmp_path / hvs.RESULT_FILE
    assert hvs._read_json(path) is None
    path.write_text('{"state": "passed"}', encoding="utf-8")
    assert hvs._read_json(path) == {"state": "passed"}


# ------------------------------------------------------------------ 4. whole-file hashing


def _peak_bytes_of_hashing(path: Path) -> tuple[str | None, int]:
    tracemalloc.start()
    try:
        digest = hvs._hash_path(path)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return digest, peak


def _zero_file(path: Path, mebibytes: int) -> str:
    block = b"\0" * (1024 * 1024)
    expected = hashlib.sha256()
    with open(path, "wb") as handle:
        for _ in range(mebibytes):
            handle.write(block)
            expected.update(block)
    return expected.hexdigest()


BOUND = 8 * 1024 * 1024


def test_hashing_a_large_generated_file_is_bounded_in_memory(tmp_path: Path) -> None:
    big = tmp_path / "artefact.bin"
    expected = _zero_file(big, 24)
    digest, peak = _peak_bytes_of_hashing(big)
    assert digest == expected
    assert peak < BOUND, peak


def test_hashing_a_small_generated_file_is_bounded_in_memory_control(tmp_path: Path) -> None:
    small = tmp_path / "artefact.bin"
    expected = _zero_file(small, 1)
    digest, peak = _peak_bytes_of_hashing(small)
    assert digest == expected
    assert peak < BOUND, peak


# ------------------------------------------------------------ 5. row digests hash sources


def _source_repo(root: Path) -> None:
    for name in ("mod_a", "mod_b"):
        _write(root / "src" / f"{name}.py", f"VALUE = '{name}'\n")
    for name in ("test_x", "test_y", "test_z"):
        _write(root / "tests" / f"{name}.py", "def test_t():\n    assert 1\n")


def _load_row_reuse(
    root: Path, directory: Path, commands: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> tuple[hvs.RowReuse, Counter[str]]:
    hashed: Counter[str] = Counter()
    real_hash = hvs._hash_path

    def counting_hash(path: Path) -> str | None:
        hashed[Path(path).resolve().relative_to(root.resolve()).as_posix()] += 1
        return real_hash(path)

    monkeypatch.setattr(hvs, "_hash_path", counting_hash)
    monkeypatch.setattr(hvs, "implementation_digest", lambda: IMPL)
    directory.mkdir(parents=True, exist_ok=True)
    reuse = hvs.RowReuse.load(
        directory,
        "req_audit_rows",
        _spec(*commands),
        base_root=root,
        sealed_hashes={"tests/test_x.py": "a" * 64},
        changed_digest="c" * 64,
    )
    return reuse, hashed


def test_row_digests_hash_each_canonical_source_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    _source_repo(root)
    commands = [("pytest", f"tests/test_{name}.py") for name in ("x", "y", "z")]
    reuse, hashed = _load_row_reuse(root, tmp_path / "stage", commands, monkeypatch)
    assert all(reuse.stamp(argv)["input_digest"] for argv in commands)
    assert hashed["src/mod_a.py"] <= 1, dict(hashed)


def test_row_digest_of_one_command_hashes_each_canonical_source_once_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    _source_repo(root)
    commands = [("pytest", "tests/test_x.py")]
    reuse, hashed = _load_row_reuse(root, tmp_path / "stage", commands, monkeypatch)
    assert all(reuse.stamp(argv)["input_digest"] for argv in commands)
    assert hashed["src/mod_a.py"] == 1, dict(hashed)


# ------------------------------------------------------------ 6. conftest chain probes


def _conftest_probes(root: Path, test_id: str, monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    probes: Counter[str] = Counter()
    real_contained = hvs._contained

    def counting_contained(base: Path, relative: str) -> Path:
        if relative.endswith("conftest.py"):
            probes[relative] += 1
        return real_contained(base, relative)

    monkeypatch.setattr(hvs, "_contained", counting_contained)
    entries = hvs._base_input_entries(root, _spec(tests=(test_id,)))
    assert "tests/conftest.py" in entries
    return probes


def _conftest_repo(root: Path) -> None:
    _write(root / "tests" / "conftest.py", "import pytest\n")
    for index in range(12):
        _write(root / "tests" / "unit" / f"test_{index:02d}.py", "def test_t():\n    assert 1\n")


def test_conftest_chain_is_probed_once_per_distinct_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _conftest_repo(tmp_path)
    probes = _conftest_probes(tmp_path, "tests/unit", monkeypatch)
    assert probes, "the conftest chain must be probed at all"
    assert max(probes.values()) <= 1, dict(probes)


def test_conftest_chain_of_one_test_is_probed_once_per_distinct_path_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _conftest_repo(tmp_path)
    probes = _conftest_probes(tmp_path, "tests/unit/test_00.py", monkeypatch)
    assert probes, "the conftest chain must be probed at all"
    assert max(probes.values()) <= 1, dict(probes)


def test_summary_node_reads_a_parametrize_id_with_a_spaced_dash() -> None:
    line = "FAILED tests/x.py::test_a[a - b] - boom"
    assert hvs._summary_node(line) == "tests/x.py::test_a[a - b]"
