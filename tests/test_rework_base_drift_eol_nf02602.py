"""NF-2026-02602: base-drift rework rebase keeps the on-disk line-ending style.

Under ``core.autocrlf=true`` without ``.gitattributes`` the rebase used to
render every drifted path through ``git cat-file --filters``, so an LF text
file came back CRLF and the reviewer's raw-byte diff showed every line
changed. The destructive-diff gate now also flags such an EOL-only flip.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import promotion_merge  # noqa: E402
from aiworkhub import quality_evidence  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

RESULT = "out/result.txt"
_LINES = tuple(f"line-{index}\n" for index in range(1, 9))


def _bytes(**replaced: str) -> bytes:
    lines = list(_LINES)
    for key, value in replaced.items():
        lines[int(key.removeprefix("line")) - 1] = value
    return "".join(lines).encode("utf-8")


def _crlf(data: bytes) -> bytes:
    return data.replace(b"\n", b"\r\n")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=False,
        timeout=120,
    )


def _commit(repo: Path, content: bytes, message: str) -> None:
    (repo / RESULT).write_bytes(content)
    assert _git(repo, "add", RESULT).returncode == 0
    assert _git(repo, "commit", "-q", "-m", message).returncode == 0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A canonical repo with core.autocrlf=true and no .gitattributes."""

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    root = tmp_path / "canonical"
    (root / "out").mkdir(parents=True)
    for argv in (
        ("init", "-q"),
        ("config", "user.email", "nf02602@example.invalid"),
        ("config", "user.name", "NF-2026-02602"),
        ("config", "commit.gpgsign", "false"),
        # The Windows default under test, pinned so every host reproduces it.
        ("config", "core.autocrlf", "true"),
        # A global safecrlf=true would refuse LF files under autocrlf.
        ("config", "core.safecrlf", "false"),
    ):
        assert _git(root, *argv).returncode == 0
    assert not (root / ".gitattributes").exists()
    return root


def _rebase(
    repo: Path, base: bytes, drifted: bytes, theirs: bytes
) -> tuple[bytes | None, bytes]:
    """Rebase ``theirs`` (launched on ``base``) onto the ``drifted`` commit.

    Returns the rebased bytes and what plain ``--filters`` renders for the
    drifted blob in the successor worktree (the pre-fix behaviour).
    """

    _commit(repo, base, "base")
    scope = {"allowed_writes": [RESULT]}
    predecessor = worker_workspace.create_workspace(repo, "eol-predecessor", scope, "validation")
    try:
        _commit(repo, drifted, "canonical drift")
        head = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
        successor = worker_workspace.create_workspace(repo, "eol-successor", scope, "validation")
        try:
            rebase = promotion_merge.rework_base_drift_rebase(repo, successor.path, predecessor)
            assert rebase is not None
            merged = rebase([(RESULT, theirs)])
            legacy = _git(
                successor.path,
                f"--attr-source={head}",
                "cat-file",
                "--filters",
                f"--path={RESULT}",
                f"{head}:{RESULT}",
            )
            assert legacy.returncode == 0
            return merged[RESULT], legacy.stdout
        finally:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
    finally:
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def test_lf_file_disjoint_merge_stays_lf_under_autocrlf(repo: Path) -> None:
    merged, legacy = _rebase(
        repo,
        _bytes(),
        _bytes(line8="canonical-8\n"),
        _bytes(line1="predecessor-1\n"),
    )
    # Not vacuous: plain --filters really renders this LF blob as CRLF.
    assert b"\r\n" in legacy
    assert merged == _bytes(line1="predecessor-1\n", line8="canonical-8\n")
    assert merged is not None and b"\r\n" not in merged


def test_crlf_working_file_merge_comes_back_crlf(repo: Path) -> None:
    merged, _ = _rebase(
        repo,
        _crlf(_bytes()),
        _crlf(_bytes(line8="canonical-8\n")),
        _crlf(_bytes(line1="predecessor-1\n")),
    )
    assert merged == _crlf(_bytes(line1="predecessor-1\n", line8="canonical-8\n"))


def test_path_resolving_to_ours_keeps_lf_bytes(repo: Path) -> None:
    # theirs equals the launch bytes: no predecessor change, result is ours.
    merged, legacy = _rebase(repo, _bytes(), _bytes(line8="canonical-8\n"), _bytes())
    assert b"\r\n" in legacy
    assert merged == _bytes(line8="canonical-8\n")


@pytest.mark.parametrize("canonical_crlf", [False, True], ids=["lf_canonical", "crlf_canonical"])
def test_merge_drifted_seed_normalises_sides_and_keeps_canonical_style(
    repo: Path, tmp_path: Path, canonical_crlf: bool
) -> None:
    _commit(repo, _bytes(), "base")
    base_oid = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    canonical = _bytes(line8="canonical-8\n")
    (repo / RESULT).write_bytes(_crlf(canonical) if canonical_crlf else canonical)
    worktree = tmp_path / "seeded"
    (worktree / "out").mkdir(parents=True)
    (worktree / RESULT).write_bytes(_bytes(line1="predecessor-1\n"))
    source = SimpleNamespace(
        base_oid=base_oid,
        parent_baseline={RESULT: f"file:{hashlib.sha256(_bytes()).hexdigest()}"},
    )
    hashes: dict[str, str] = {}
    promotion_merge._merge_drifted_seed(  # noqa: SLF001
        repo, worktree, source, [RESULT], rebased_hashes=hashes  # type: ignore[arg-type]
    )
    expected = _bytes(line1="predecessor-1\n", line8="canonical-8\n")
    if canonical_crlf:
        expected = _crlf(expected)
    assert (worktree / RESULT).read_bytes() == expected
    assert hashes[RESULT] == hashlib.sha256(expected).hexdigest()


def _write(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _eol_rows(checks: list[quality_evidence.EvidenceCheck]) -> list[quality_evidence.EvidenceCheck]:
    return [check for check in checks if check.check_id.startswith("builtin:eol_style:")]


@pytest.mark.parametrize("flip", ["lf_to_crlf", "crlf_to_lf"])
def test_destructive_gate_flags_eol_only_flip(tmp_path: Path, flip: str) -> None:
    relative = "docs/notes.txt"
    lf, crlf = _bytes(), _crlf(_bytes())
    before, after = (lf, crlf) if flip == "lf_to_crlf" else (crlf, lf)
    _write(tmp_path / "baseline", relative, before)
    _write(tmp_path / "candidate", relative, after)
    checks = quality_evidence.run_destructive_diff_checks(
        tmp_path / "baseline", tmp_path / "candidate", changed_paths=[relative]
    )
    (row,) = _eol_rows(checks)
    assert row.check_id == f"builtin:eol_style:{relative}"
    assert row.status == quality_evidence.STATUS_FAILED
    assert row.affected_paths == (relative,)
    counts = (0, 8, 8, 0) if flip == "lf_to_crlf" else (8, 0, 0, 8)
    assert (
        f"baseline_crlf_lines={counts[0]}; baseline_lf_lines={counts[1]}; "
        f"candidate_crlf_lines={counts[2]}; candidate_lf_lines={counts[3]}"
    ) in row.summary
    assert row.error == (
        "line-ending style flipped (eol-only rewrite) requires explicit manager confirmation"
    )


def test_destructive_gate_emits_no_eol_row_for_unchanged_style(tmp_path: Path) -> None:
    changed = {
        "docs/notes.txt": (_bytes(), _bytes(line1="edited\n")),
        "docs/win.txt": (_crlf(_bytes()), _crlf(_bytes(line1="edited\n"))),
        "pkg/module.py": (_bytes(), _bytes(line1="edited\n")),
        "data/blob.bin": (b"\0\n" * 4, b"\0\r\n" * 4),
    }
    for relative, (before, after) in changed.items():
        _write(tmp_path / "baseline", relative, before)
        _write(tmp_path / "candidate", relative, after)
    checks = quality_evidence.run_destructive_diff_checks(
        tmp_path / "baseline", tmp_path / "candidate", changed_paths=list(changed)
    )
    assert _eol_rows(checks) == []
    # The destructive rows themselves are unchanged: one passed row for the .py.
    assert [check.check_id for check in checks] == ["builtin:destructive_diff:pkg/module.py"]
    assert checks[0].status == quality_evidence.STATUS_PASSED


def test_eol_check_fails_closed_on_an_unreadable_path(tmp_path: Path, monkeypatch) -> None:
    candidate = tmp_path / "candidate"
    for root in (tmp_path / "baseline", candidate):
        _write(root, "docs/notes.txt", _bytes())
    real_read = Path.read_bytes

    def locked(path: Path) -> bytes:
        if candidate in path.parents:
            raise PermissionError("locked")
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", locked)
    row = quality_evidence._eol_style_check(tmp_path / "baseline", candidate, "docs/notes.txt")
    assert row is not None and row.status == quality_evidence.STATUS_FAILED
    assert row.summary == "unreadable=PermissionError"
