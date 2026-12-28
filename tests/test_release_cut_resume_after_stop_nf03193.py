"""NF-2026-03193: a stopped release cut undoes its own bump and repeats only what was not proven.

The bump undo runs against a real temporary git repository. The replay tests drive the replay
step through a fake runner keyed by corpus. The progress watch runs a real child process with the
stall budget shrunk, so a silent child is ended in about three seconds and a printing one is not.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Sequence

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_cut.py"
CURRENT = "0.12.99"
VERSION = "0.13.0"
GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git is not on PATH")
TREE = "1" * 40
CLONE_HEAD = "2" * 40
COMMIT = "3" * 40


@pytest.fixture(scope="module")
def loaded() -> ModuleType:
    """scripts/release_cut.py loaded by path, as every release cut test loads it."""

    spec = importlib.util.spec_from_file_location("aiworkhub_release_cut_nf03193", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        [GIT or "git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return done.stdout


def _content(cut: ModuleType, name: str, version: str) -> str:
    if name == cut.release_metadata.CANONICAL_VERSION_FILE:
        return f'__version__ = "{version}"\n'
    return f"{name} at {version}\n"


def _generated(cut: ModuleType) -> tuple[str, ...]:
    return (cut.release_metadata.CANONICAL_VERSION_FILE, *cut.release_metadata.PROJECTION_FILES)


def _repo(cut: ModuleType, root: Path) -> Path:
    """A committed repository at CURRENT whose generated files are the bump's."""

    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "release-test@example.invalid")
    _git(root, "config", "user.name", "release-test")
    for name in (*_generated(cut), "CHANGELOG.md", "README.md"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "# Changelog\n" if name == "CHANGELOG.md" else _content(cut, name, CURRENT)
        path.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _bump_effect(cut: ModuleType, root: Path) -> None:
    """What the bump wrote: every generated file and README at VERSION."""

    for name in (*_generated(cut), "README.md"):
        (root / name).write_text(_content(cut, name, VERSION), encoding="utf-8")


def _release(cut: ModuleType, root: Path, *, dry_run: bool = False, runner: Any = None):
    lines: list[str] = []
    host = cut.Host(
        root=root,
        runner=runner or cut.run_subprocess,
        python=sys.executable,
        cpu_count=4,
        env=dict(os.environ),
        is_windows=os.name == "nt",
        out=lines.append,
    )
    release = cut.ReleaseCut(cut.Options(VERSION, dry_run=dry_run), host)
    release.current = CURRENT
    return release, lines


def _stopped_bump(cut: ModuleType, root: Path) -> None:
    """A cut that bumped and recorded, then stopped before its commit."""

    _bump_effect(cut, root)
    release, _ = _release(cut, root)
    release._record_bump(["README.md"])


@needs_git
def test_stopped_bump_is_restored_and_one_line_says_which(loaded, tmp_path):
    root = _repo(loaded, tmp_path / "repo")
    (root / "CHANGELOG.md").write_text("# Changelog\nhand edit\n", encoding="utf-8")
    _stopped_bump(loaded, root)
    release, lines = _release(loaded, root)

    release._undo_stopped_bump()

    for name in _generated(loaded):
        assert (root / name).read_text(encoding="utf-8") == _content(loaded, name, CURRENT)
    assert (root / "README.md").read_text(encoding="utf-8") == _content(loaded, "README.md", VERSION)
    assert (root / "CHANGELOG.md").read_text(encoding="utf-8") == "# Changelog\nhand edit\n"
    assert len(lines) == 1 and lines[0].startswith("restored")
    for name in _generated(loaded):
        assert name in lines[0]
    assert not (release.scratch / loaded.BUMP_RECORD_NAME).exists()


@needs_git
def test_edited_generated_file_is_left_alone_and_the_refusal_names_it(loaded, tmp_path):
    root = _repo(loaded, tmp_path / "repo")
    _stopped_bump(loaded, root)
    edited = loaded.release_metadata.PROJECTION_FILES[-1]
    (root / edited).write_text("edited by a person\n", encoding="utf-8")
    release, lines = _release(loaded, root)

    release._undo_stopped_bump()

    assert (root / edited).read_text(encoding="utf-8") == "edited by a person\n"
    canonical = loaded.release_metadata.CANONICAL_VERSION_FILE
    assert (root / canonical).read_text(encoding="utf-8") == _content(loaded, canonical, CURRENT)
    assert "changed since the bump" in lines[0] and edited in lines[0]
    with pytest.raises(loaded.StepFailed) as refusal:
        release._step_worktree()
    assert edited in str(refusal.value)


@needs_git
def test_head_that_moved_restores_nothing(loaded, tmp_path):
    root = _repo(loaded, tmp_path / "repo")
    _stopped_bump(loaded, root)
    _git(root, "commit", "-q", "--allow-empty", "-m", "moved on")
    release, lines = _release(loaded, root)

    release._undo_stopped_bump()

    canonical = loaded.release_metadata.CANONICAL_VERSION_FILE
    assert (root / canonical).read_text(encoding="utf-8") == _content(loaded, canonical, VERSION)
    assert len(lines) == 1 and "nothing restored" in lines[0]


@needs_git
def test_head_that_carries_the_version_restores_nothing(loaded, tmp_path):
    root = _repo(loaded, tmp_path / "repo")
    _bump_effect(loaded, root)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "release")
    release, _ = _release(loaded, root)
    release._record_bump(["README.md"])
    release, lines = _release(loaded, root)

    release._undo_stopped_bump()

    canonical = loaded.release_metadata.CANONICAL_VERSION_FILE
    assert (root / canonical).read_text(encoding="utf-8") == _content(loaded, canonical, VERSION)
    assert len(lines) == 1 and "already carries" in lines[0]


@needs_git
def test_dry_run_names_what_it_would_restore_and_writes_nothing(loaded, tmp_path):
    root = _repo(loaded, tmp_path / "repo")
    _stopped_bump(loaded, root)
    release, lines = _release(loaded, root, dry_run=True)

    release._undo_stopped_bump()

    canonical = loaded.release_metadata.CANONICAL_VERSION_FILE
    assert (root / canonical).read_text(encoding="utf-8") == _content(loaded, canonical, VERSION)
    assert (release.scratch / loaded.BUMP_RECORD_NAME).is_file()
    assert len(lines) == 1 and "would restore" in lines[0]


def test_unusable_record_restores_nothing_and_runs_no_git(loaded, tmp_path):
    root = tmp_path / "repo"
    release, lines = _release(loaded, root, runner=lambda argv, **_: pytest.fail(f"{argv}"))
    release.scratch.mkdir(parents=True)
    (release.scratch / loaded.BUMP_RECORD_NAME).write_text("{not json", encoding="utf-8")

    release._undo_stopped_bump()

    assert len(lines) == 1 and "unusable (invalid_json)" in lines[0]


def test_no_record_runs_no_git(loaded, tmp_path):
    release, lines = _release(loaded, tmp_path, runner=lambda argv, **_: pytest.fail(f"{argv}"))

    release._undo_stopped_bump()

    assert lines == []


class ReplayHost:
    """Answers the git reads a replay makes and runs each replay child by its corpus."""

    def __init__(self, cut: ModuleType, *, failing: Sequence[str] = (), tree: str = TREE) -> None:
        self.cut = cut
        self.failing = set(failing)
        self.tree = tree
        self.children: list[str] = []

    def __call__(self, argv, *, cwd, env=None, timeout=None):
        argv = list(argv)
        if argv[:2] == ["git", "rev-parse"] and argv[-1] == "HEAD^{tree}":
            return self.cut.Completed(0, f"{self.tree}\n", "")
        if argv[:2] == ["git", "-C"]:
            return self.cut.Completed(0, f"{CLONE_HEAD}\n", "")
        if self.cut.FIRST_CONTACT_SCRIPT in argv:
            corpus = Path(argv[argv.index("--replay") + 1]).stem
            self.children.append(corpus)
            if corpus in self.failing:
                return self.cut.Completed(-1, "", "stalled 1200 s (no new output), tree ended")
            out = Path(cwd) / argv[argv.index("--out") + 1]
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"replay": {}, "steps": [], "room": {}}), encoding="utf-8")
            return self.cut.Completed(0, "", "")
        pytest.fail(f"unexpected command {argv!r}")


def _replay_setup(cut: ModuleType, root: Path, corpus: str, body: str = "{}") -> tuple[Path, Path]:
    baseline = root / "scripts" / "first_contact_baselines" / f"{corpus}.json"
    baseline.parent.mkdir(parents=True, exist_ok=True)
    baseline.write_text(body, encoding="utf-8")
    return baseline, root / ".aiworkhub" / "runtime" / "first_contact" / "sources" / corpus


def test_passed_corpus_is_not_replayed_again_for_the_same_tree_and_bytes(loaded, tmp_path):
    host = ReplayHost(loaded)
    release, _ = _release(loaded, tmp_path, runner=host)
    release.release_commit = COMMIT
    baseline, clone = _replay_setup(loaded, tmp_path, "alpha")

    first = release._replay_first_contact(baseline, "alpha", clone)
    second = release._replay_first_contact(baseline, "alpha", clone)

    assert host.children == ["alpha"]
    assert "no regression" in first and "reused" in second


def test_failed_corpus_leaves_no_verdict_so_the_retry_replays_only_it(loaded, tmp_path):
    host = ReplayHost(loaded, failing=("beta",))
    release, _ = _release(loaded, tmp_path, runner=host)
    release.release_commit = COMMIT
    alpha, alpha_clone = _replay_setup(loaded, tmp_path, "alpha")
    beta, beta_clone = _replay_setup(loaded, tmp_path, "beta")
    release._replay_first_contact(alpha, "alpha", alpha_clone)
    with pytest.raises(loaded.StepFailed) as stalled:
        release._replay_first_contact(beta, "beta", beta_clone)
    assert "beta" in str(stalled.value) and "stalled" in str(stalled.value)
    assert not (release.scratch / "first_contact_beta.verdict.json").exists()

    host.failing.clear()
    release._replay_first_contact(alpha, "alpha", alpha_clone)
    release._replay_first_contact(beta, "beta", beta_clone)

    assert host.children == ["alpha", "beta", "beta"]


def test_changed_corpus_bytes_or_tree_replays_again(loaded, tmp_path):
    host = ReplayHost(loaded)
    release, _ = _release(loaded, tmp_path, runner=host)
    release.release_commit = COMMIT
    baseline, clone = _replay_setup(loaded, tmp_path, "gamma")
    release._replay_first_contact(baseline, "gamma", clone)

    baseline.write_text('{"edited": true}', encoding="utf-8")
    release._replay_first_contact(baseline, "gamma", clone)
    host.tree = "4" * 40
    release._replay_first_contact(baseline, "gamma", clone)

    assert host.children == ["gamma", "gamma", "gamma"]


def test_silent_child_is_stopped_after_the_budget_and_a_printing_one_is_not(loaded, monkeypatch):
    # At the runner's own priority, as in test_release_cut_stall_watchdog_nf02312: beside busy
    # xdist workers a below-normal child may not print within a budget this short.
    priority = loaded._src_module("aiworkhub.validation_stall")
    monkeypatch.setattr(priority, "background_creationflags", lambda: 0)
    monkeypatch.setattr(priority, "lower_background_priority", lambda pid: None)
    monkeypatch.setattr(loaded, "STALL_BUDGET_SECONDS", 3.0)
    monkeypatch.setattr(loaded, "STALL_POLL_SECONDS", 0.2)
    silent = [sys.executable, "-c", "import time; time.sleep(60)", loaded.FIRST_CONTACT_SCRIPT]
    printing = [
        sys.executable,
        "-c",
        "import time\nfor i in range(20):\n    print(i, flush=True)\n    time.sleep(0.2)\n",
        loaded.FIRST_CONTACT_SCRIPT,
    ]

    stopped = loaded.run_subprocess(silent, cwd=ROOT)
    kept = loaded.run_subprocess(printing, cwd=ROOT)

    assert stopped.returncode == -1
    assert "stalled" in stopped.output and "no new output" in stopped.output
    assert kept.returncode == 0


class GitHost:
    """Answers HEAD, HEAD's canonical version file and a checkout: the undo's git, with no real git."""

    def __init__(self, cut: ModuleType, root: Path, *, head: str = COMMIT) -> None:
        self.cut = cut
        self.root = root
        self.head = head
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, cwd, env=None, timeout=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:2] == ["git", "rev-parse"] and argv[-1] == "HEAD":
            return self.cut.Completed(0, f"{self.head}\n", "")
        if argv[:2] == ["git", "show"]:
            canonical = self.cut.release_metadata.CANONICAL_VERSION_FILE
            return self.cut.Completed(0, _content(self.cut, canonical, CURRENT), "")
        if argv[:3] == ["git", "checkout", "HEAD"]:
            for name in argv[argv.index("--") + 1 :]:
                (self.root / name).write_text(_content(self.cut, name, CURRENT), encoding="utf-8")
            return self.cut.Completed(0, "", "")
        pytest.fail(f"unexpected command {argv!r}")


def _fake_stopped_bump(cut: ModuleType, root: Path, host: GitHost) -> None:
    """What a bump wrote at VERSION, recorded at HEAD by the bump step, with no real git."""

    for name in (*_generated(cut), "README.md"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    _bump_effect(cut, root)
    release, _ = _release(cut, root, runner=host)
    release._record_bump(["README.md"])


def test_bump_undo_restores_from_head_without_real_git(loaded, tmp_path):
    root = tmp_path / "repo"
    host = GitHost(loaded, root)
    _fake_stopped_bump(loaded, root, host)
    release, lines = _release(loaded, root, runner=host)

    release._undo_stopped_bump()

    for name in _generated(loaded):
        assert (root / name).read_text(encoding="utf-8") == _content(loaded, name, CURRENT)
    assert (root / "README.md").read_text(encoding="utf-8") == _content(loaded, "README.md", VERSION)
    assert len(lines) == 1 and lines[0].startswith("restored")
    assert not (release.scratch / loaded.BUMP_RECORD_NAME).exists()


def test_bump_undo_restores_nothing_when_head_moved_without_real_git(loaded, tmp_path):
    root = tmp_path / "repo"
    _fake_stopped_bump(loaded, root, GitHost(loaded, root))
    moved = GitHost(loaded, root, head="5" * 40)
    release, lines = _release(loaded, root, runner=moved)

    release._undo_stopped_bump()

    assert not any(call[1:2] == ["checkout"] for call in moved.calls)
    assert len(lines) == 1 and "nothing restored" in lines[0]
    canonical = loaded.release_metadata.CANONICAL_VERSION_FILE
    assert (root / canonical).read_text(encoding="utf-8") == _content(loaded, canonical, VERSION)
