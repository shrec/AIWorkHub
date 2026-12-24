"""NF-2026-02603: the launch toolchain authority verdict is memoised by input digest.

Before (0.13.46, measured by the NeedFix on a real launch): ``toolchain_authority``
cost ~4.5 s wall / ~4.4 s thread CPU on EVERY launch, the dominant pre-claim
phase.  ``toolchain_authority.py`` records where that CPU goes: the capability
probe's sparse dependency closure (13.5 of 15.0 s in its own measurement).  Two
accidental costs sat in front of it -- a repository without
``aiworkhub.toolchain.json`` consulted no cache at all, and a snapshot loaded
from disk re-hashed every executable twice.

After: an unchanged input digest is a memo hit that never runs the probe; the
hit path is registry read + lockfile hash + command-head resolution + one
executable identity hash + one ``git status``.  ``test_phase_seconds_cold_versus_warm``
records the ``toolchain_authority`` phase seconds of a cold and a warm launch
with a probe that costs a fixed 1.0 s, and asserts the warm phase pays none of
it.  ``test_warm_hit_seconds_on_this_repository`` measures the warm hit on the
real repository, ``git status`` included, and reports it as a warning.  Real
coordinator before/after seconds are read from the ``launch_phase_timings`` of
coordinator launches; the recorder's ``toolchain_authority_cache`` and
``TOOLCHAIN_AUTHORITY_CACHE.stats()`` name each launch's memo outcome.

Review security-0-1faf546bf1fec00c: the probe follows imports through files the
card never declares and checks installed ``-m`` modules, so the key also holds
every ``git status`` entry with its stat state and the mtime of each
site-packages under the interpreter prefix; a non-git directory is uncacheable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import warnings
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import launch_phase_timing, toolchain_authority
from aiworkhub.toolchain_authority import ToolchainAuthority


class _Probe:
    """A counting capability probe standing in for the sparse closure."""

    def __init__(self, result: tuple[str, ...] = (), delay: float = 0.0) -> None:
        self.calls = 0
        self.result = result
        self.delay = delay

    def __call__(self, _repo: Path, _card: Any) -> tuple[str, ...]:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return self.result


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch: pytest.MonkeyPatch):
    cache = launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE
    monkeypatch.setattr(cache, "enabled", True)
    cache.clear()
    yield
    cache.clear()


def _git(root: Path, *args: str) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in toolchain_authority._MEMO_GIT_REDIRECT_ENV
    }
    env["GIT_CEILING_DIRECTORIES"] = str(root.parent)
    subprocess.run(
        [
            "git", "-c", "user.name=nf02603", "-c", "user.email=nf02603@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A committed git work tree; ``.aiworkhub/`` is ignored as in the real repo."""
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / ".gitignore").write_text(".aiworkhub/\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'pkg'\n", encoding="utf-8")
    (root / "src" / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "src" / "pkg" / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
    (root / "tests" / "test_target.py").write_text(
        "from pkg import helper\n\n\ndef test_value():\n    assert helper.HELPER\n",
        encoding="utf-8",
    )
    _git(root, "init", "-q")
    _git(root, "add", "--", ".gitignore", "pyproject.toml", "src", "tests")
    _git(root, "commit", "-q", "--no-verify", "-m", "fixture")
    return root


def _card(**extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": "nf02603-card",
        "validation": [f"{sys.executable} -m pytest -q tests/test_target.py"],
        "allowed_writes": ["src/pkg/mod.py", "tests/test_target.py"],
        "read_first": ["src/pkg/mod.py:1-5"],
        "required_outputs": ["tests/test_target.py"],
    }
    card.update(extra)
    return card


def _stats() -> dict[str, Any]:
    return launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE.stats()


def test_warm_launch_reuses_verdict_across_instances_and_matches_uncached(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe()
    first = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    # A new ProcessManager builds a new ToolchainAuthority: still a hit.
    second = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())

    assert first.available
    assert probe.calls == 1
    assert second.as_dict() == first.as_dict()
    assert _stats()["hits"] == 1 and _stats()["misses"] == 1

    monkeypatch.setattr(launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE, "enabled", False)
    uncached = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    assert probe.calls == 2
    assert uncached.as_dict() == first.as_dict()


def test_same_instance_hit_returns_the_identical_snapshot(repo: Path) -> None:
    probe = _Probe()
    authority = ToolchainAuthority(repo, capability_probe=probe)
    first = authority.evaluate(_card())
    second = authority.evaluate(_card())
    assert first is second
    assert probe.calls == 1


def test_launch_bookkeeping_fields_do_not_miss(repo: Path) -> None:
    probe = _Probe()
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    relaunch = _card(
        request_id="req-2",
        claimed_by="coordinator",
        claimed_request_id="req-2",
        **{toolchain_authority.RECEIPT_CARD_KEY: {"snapshot_digest": "stale"}},
    )
    ToolchainAuthority(repo, capability_probe=probe).evaluate(relaunch)
    assert probe.calls == 1


def _lockfile(repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    (repo / "requirements.txt").write_text("pytest>=8\n", encoding="utf-8")
    return card


def _path(repo: Path, card: dict[str, Any], mp: pytest.MonkeyPatch) -> dict[str, Any]:
    mp.setenv("PATH", str(repo / "extra-bin") + os.pathsep + os.environ.get("PATH", ""))
    return card


def _validation(_repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    card["validation"] = [f"{sys.executable} -m pytest -q -x tests/test_target.py"]
    return card


def _read_first(_repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    card["read_first"] = [*card["read_first"], "tests/test_target.py"]
    return card


def _allowed_writes(_repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    card["allowed_writes"] = [*card["allowed_writes"], "src/pkg/other.py"]
    return card


def _unknown_field(_repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    card["materialize"] = ["assets/**"]
    return card


def _declared_file(repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    (repo / "tests" / "test_target.py").write_text(
        "import missing_module\n\ndef test_value():\n    assert True\n", encoding="utf-8"
    )
    return card


def _registry(repo: Path, card: dict[str, Any], _mp: pytest.MonkeyPatch) -> dict[str, Any]:
    (repo / "aiworkhub.toolchain.json").write_text(
        json.dumps(
            {
                "schema_id": toolchain_authority.REGISTRY_SCHEMA_ID,
                "version": 1,
                "tools": {},
                "baseline": [],
            }
        ),
        encoding="utf-8",
    )
    return card


@pytest.mark.parametrize(
    "mutate",
    [
        _lockfile,
        _path,
        _validation,
        _read_first,
        _allowed_writes,
        _unknown_field,
        _declared_file,
        _registry,
    ],
    ids=lambda fn: fn.__name__.strip("_"),
)
def test_any_changed_input_misses_and_recomputes(
    repo: Path, monkeypatch: pytest.MonkeyPatch, mutate: Any
) -> None:
    probe = _Probe()
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    card = mutate(repo, _card(), monkeypatch)
    changed = ToolchainAuthority(repo, capability_probe=probe).evaluate(card)
    assert probe.calls == 2
    monkeypatch.setattr(launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE, "enabled", False)
    uncached = ToolchainAuthority(repo, capability_probe=probe).evaluate(card)
    assert changed.as_dict() == uncached.as_dict()


def test_substituted_probe_misses(repo: Path) -> None:
    first, second = _Probe(), _Probe()
    ToolchainAuthority(repo, capability_probe=first).evaluate(_card())
    ToolchainAuthority(repo, capability_probe=second).evaluate(_card())
    assert (first.calls, second.calls) == (1, 1)


def test_negative_verdict_is_never_memoised(repo: Path) -> None:
    probe = _Probe(result=("module:pytest",))
    first = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    second = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    assert not first.available and not second.available
    assert first.missing == second.missing
    assert probe.calls == 2
    assert _stats()["entries"] == 0


def test_undescribable_card_is_never_cached(repo: Path) -> None:
    probe = _Probe()
    card = _card(opaque={1, 2})
    ToolchainAuthority(repo, capability_probe=probe).evaluate(card)
    ToolchainAuthority(repo, capability_probe=probe).evaluate(card)
    assert probe.calls == 2
    assert _stats()["uncacheable"] == 2 and _stats()["entries"] == 0


def test_memo_is_a_bounded_lru(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    small = launch_phase_timing.CollisionVerdictCache(2)
    monkeypatch.setattr(launch_phase_timing, "TOOLCHAIN_AUTHORITY_CACHE", small)
    probe = _Probe()
    for task_id in ("a", "b", "c"):
        ToolchainAuthority(repo, capability_probe=probe).evaluate(_card(task_id=task_id))
    assert small.stats()["entries"] == 2
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card(task_id="c"))
    assert probe.calls == 3
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card(task_id="a"))
    assert probe.calls == 4  # evicted as least recently used


def test_loaded_snapshot_hashes_each_executable_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(repo, {}, monkeypatch)
    probe = _Probe()
    writer = ToolchainAuthority(repo, capability_probe=probe)
    snapshot = writer.evaluate(_card())
    assert snapshot.executables
    assert writer.repair(snapshot)

    original = toolchain_authority._executable_fact
    hashed: list[str] = []

    def counting(requested: str, resolved: str, **kwargs: Any) -> Any:
        hashed.append(resolved)
        return original(requested, resolved, **kwargs)

    monkeypatch.setattr(toolchain_authority, "_executable_fact", counting)
    loaded = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())

    assert loaded.digest == snapshot.digest
    assert probe.calls == 1
    assert len(hashed) == len(snapshot.executables)


def test_phase_seconds_cold_versus_warm(repo: Path) -> None:
    probe = _Probe(delay=1.0)
    reports = []
    outcomes = []
    for label in ("cold", "warm"):
        with launch_phase_timing.recording(label) as recorder:
            snapshot = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
            launch_phase_timing.lap("toolchain_authority")
            reports.append(recorder.snapshot())
            outcomes.append(dict(recorder.toolchain_authority_cache))
        assert snapshot.available
    cold, warm = reports
    cold_seconds = cold["phases"]["toolchain_authority"]
    warm_seconds = warm["phases"]["toolchain_authority"]
    print(f"NF-2026-02603 toolchain_authority phase: cold={cold_seconds:.3f}s warm={warm_seconds:.3f}s")
    assert probe.calls == 1
    assert cold_seconds >= 1.0
    # The warm hit pays one ``git status`` spawn, never the probe.
    assert warm_seconds < 1.0
    assert warm_seconds < cold_seconds / 2
    assert outcomes == [
        {"hits": 0, "misses": 1, "uncacheable": 0},
        {"hits": 1, "misses": 0, "uncacheable": 0},
    ]
    # The pinned report shape is unchanged (test_launch_phase_cpu_split_nf02696).
    assert "toolchain_authority_cache" not in warm
    assert _stats()["hit_rate"] == 0.5


def _edit_undeclared_import(repo: Path) -> None:
    (repo / "src" / "pkg" / "helper.py").write_text("HELPER = 2\n", encoding="utf-8")


def _new_untracked_file(repo: Path) -> None:
    (repo / "src" / "pkg" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")


def _delete_undeclared_import(repo: Path) -> None:
    (repo / "src" / "pkg" / "helper.py").unlink()


@pytest.mark.parametrize(
    "mutate",
    [_edit_undeclared_import, _new_untracked_file, _delete_undeclared_import],
    ids=lambda fn: fn.__name__.strip("_"),
)
def test_uncommitted_change_to_an_undeclared_file_misses(
    repo: Path, monkeypatch: pytest.MonkeyPatch, mutate: Any
) -> None:
    """security-0-1faf546bf1fec00c: the probe's closure reads undeclared files."""
    card = _card()
    assert "src/pkg/helper.py" not in toolchain_authority._memo_declared_paths(card)
    probe = _Probe()
    ToolchainAuthority(repo, capability_probe=probe).evaluate(card)
    mutate(repo)
    changed = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    assert probe.calls == 2
    assert _stats()["misses"] == 2 and _stats()["hits"] == 0
    monkeypatch.setattr(launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE, "enabled", False)
    uncached = ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    assert changed.as_dict() == uncached.as_dict()


def test_changed_site_packages_directory_misses(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``pip install``/``uninstall`` changes site-packages: never a stale hit."""
    site_packages = tmp_path / "venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    fake_head = str(tmp_path / "venv" / "Scripts" / "python.exe")
    original = toolchain_authority._memo_site_packages_state
    monkeypatch.setattr(
        toolchain_authority, "_memo_site_packages_state", lambda _head: original(fake_head)
    )
    probe = _Probe()
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    assert probe.calls == 1
    time.sleep(0.05)
    (site_packages / "validator-1.0.dist-info").mkdir()
    ToolchainAuthority(repo, capability_probe=probe).evaluate(_card())
    assert probe.calls == 2


def test_site_packages_state_covers_the_running_interpreter() -> None:
    import sysconfig

    rows = toolchain_authority._memo_site_packages_state(sys.executable)
    assert rows is not None
    recorded = {os.path.normcase(str(Path(str(row[0])).resolve())) for row in rows}
    purelib = os.path.normcase(str(Path(sysconfig.get_paths()["purelib"]).resolve()))
    assert purelib in recorded


def test_non_git_directory_is_uncacheable(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    (plain / "src" / "pkg").mkdir(parents=True)
    (plain / "tests").mkdir()
    (plain / "src" / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (plain / "tests" / "test_target.py").write_text(
        "def test_value():\n    assert True\n", encoding="utf-8"
    )
    assert toolchain_authority._memo_worktree_state(plain) is None
    probe = _Probe()
    ToolchainAuthority(plain, capability_probe=probe).evaluate(_card())
    ToolchainAuthority(plain, capability_probe=probe).evaluate(_card())
    assert probe.calls == 2
    assert _stats()["uncacheable"] == 2 and _stats()["entries"] == 0


def test_warm_hit_seconds_on_this_repository() -> None:
    """Measured warm-hit cost on the real repository, ``git status`` included.

    Concurrent writes to tracked files (task databases) between two calls
    legitimately miss, so up to three cold/warm pairs are tried.
    """
    root = Path(__file__).resolve().parents[1]
    if not (root / ".git").exists():
        pytest.skip("repository is not a git work tree")
    card = {
        "task_id": "nf02603-real-repo",
        "validation": [f"{sys.executable} -m pytest -q tests/test_process_launcher_security.py"],
        "allowed_writes": ["src/aiworkhub/toolchain_authority.py"],
    }
    measured: list[tuple[float, float, int]] = []
    for _attempt in range(3):
        launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE.clear()
        probe = _Probe()
        started = time.perf_counter()
        cold = ToolchainAuthority(root, capability_probe=probe).evaluate(card)
        cold_seconds = time.perf_counter() - started
        before = probe.calls
        started = time.perf_counter()
        warm = ToolchainAuthority(root, capability_probe=probe).evaluate(card)
        warm_seconds = time.perf_counter() - started
        measured.append((cold_seconds, warm_seconds, probe.calls - before))
        assert warm.available == cold.available
        if cold.available and probe.calls == before:
            break
    status_seconds = time.perf_counter()
    entries = toolchain_authority._memo_worktree_state(root)
    status_seconds = time.perf_counter() - status_seconds
    report = (
        f"NF-2026-02603 real repository toolchain_authority: attempts={measured} "
        f"(cold_s, warm_s, warm_probe_calls); git_status_s={status_seconds:.3f} "
        f"status_entries={None if entries is None else len(entries)} stats={_stats()}"
    )
    print(report)
    warnings.warn(report, stacklevel=1)
    if not cold.available:
        pytest.skip(f"this host lacks a repository requirement: {cold.missing}")
    if entries is None:
        # Unknown worktree state must recompute every time (fail closed) ...
        assert all(calls == 1 for _cold, _warm, calls in measured), report
        assert _stats()["entries"] == 0, report
        # ... but a working git that still yields ``None`` is a dead memo.
        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() not in toolchain_authority._MEMO_GIT_REDIRECT_ENV
        }
        env["GIT_CEILING_DIRECTORIES"] = str(root.parent)
        try:
            direct = subprocess.run(
                [
                    "git", "-C", str(root), "--no-optional-locks", "status",
                    "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                ],
                capture_output=True,
                check=False,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            pytest.skip(f"validation_unsupported_in_sandbox: git status unusable: {exc!r}"[:300])
        usable = (
            direct.returncode == 0
            and len(direct.stdout) <= toolchain_authority._MEMO_MAX_STATUS_BYTES
            and direct.stdout.count(b"\0") <= toolchain_authority._MEMO_MAX_STATUS_ENTRIES
        )
        if usable:
            pytest.fail("git status works but memo worktree state is None: " + report)
        stderr = direct.stderr.decode("utf-8", "replace")
        pytest.skip(f"validation_unsupported_in_sandbox: git status unusable: {stderr[:200]}")
    assert measured[-1][2] == 0, report
