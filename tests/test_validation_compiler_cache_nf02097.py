"""NF-2026-02097: validation lanes share one content-addressed compiler cache."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import toolchain_registry, worker_workspace
from aiworkhub import validation_compiler_cache as vcc
from aiworkhub.validation_interpreter_binds import validation_tree_binds
from aiworkhub.worker_workspace import VSCODE_LM_IN_PROCESS_BACKEND, WINDOWS_APPCONTAINER_BACKEND

REQUEST = "0123456789abcdef"
DIGEST = "k" * 30


def _which(bin_dir: Path, *present: str):
    def fake(name: str, path: str | None = None) -> str | None:
        return str(bin_dir / name) if name in present and str(bin_dir) in (path or "") else None

    return fake


def _cache_root(repo: Path) -> Path:
    return repo / ".aiworkhub" / "runtime" / "compiler-cache"


def _env(
    repo: Path, workspace: Path, *present: str, backend: str = VSCODE_LM_IN_PROCESS_BACKEND,
    declared: dict[str, str] | None = None, which=None,
) -> dict[str, str]:
    bin_dir = repo.parent / "bin"
    scratch = repo.parent / "scratch"
    scratch.mkdir(exist_ok=True)
    return vcc.compiler_cache_env(
        SimpleNamespace(repo=repo, path=workspace),
        backend,
        scratch,
        str(scratch),
        {"PATH": str(bin_dir), **(declared or {})},
        which=which or _which(bin_dir, *present),
    )


def _entry(store: Path, digest: str = DIGEST, text: str = "object", *, shard: str = "ab") -> Path:
    path = store / shard / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Never this host's own registered toolchains.
    monkeypatch.setenv(toolchain_registry.MACHINE_REGISTRY_ENV, str(tmp_path / "none.json"))
    root = tmp_path / "repo"
    root.mkdir()
    return root


def test_reproduction_ccache_env_reads_accepted_entries_and_writes_only_the_scratch(
    repo: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "worktree-a"

    env = _env(repo, workspace, "ccache", "sccache")

    private = tmp_path / "scratch" / vcc.PRIVATE_DIR
    accepted = _cache_root(repo) / "accepted"
    assert accepted.is_dir() and private.is_dir()
    assert env["CCACHE_REMOTE_STORAGE"].split(" ") == [
        f"{accepted.as_uri()}|read-only=true",
        (private / "new").as_uri(),
    ]
    assert env["CCACHE_REMOTE_ONLY"] == "1"
    assert Path(env["CCACHE_DIR"]).is_relative_to(private)
    assert env["CCACHE_BASEDIR"] == str(workspace)
    assert env["CCACHE_NOHASHDIR"] == "1"
    launcher = str(tmp_path / "bin" / "ccache")
    assert env["CMAKE_C_COMPILER_LAUNCHER"] == env["CMAKE_CXX_COMPILER_LAUNCHER"] == launcher
    assert not any(key.startswith("SCCACHE") or key == "RUSTC_WRAPPER" for key in env)


def test_reproduction_two_worktrees_read_the_same_entries(repo: Path, tmp_path: Path) -> None:
    first = _env(repo, tmp_path / "worktree-a", "ccache")
    second = _env(repo, tmp_path / "worktree-b", "ccache")

    assert first["CCACHE_REMOTE_STORAGE"] == second["CCACHE_REMOTE_STORAGE"]
    assert first["CCACHE_BASEDIR"] != second["CCACHE_BASEDIR"]


def test_a_remapped_worktree_is_the_base_directory_the_command_sees(
    repo: Path, tmp_path: Path
) -> None:
    env = _env(repo, tmp_path / "w", "ccache", backend="bubblewrap")

    assert env["CCACHE_BASEDIR"] == worker_workspace.SANDBOX_WORKSPACE


@pytest.mark.parametrize("present", [(), ("sccache",)])
def test_regression_without_ccache_nothing_changes(
    repo: Path, tmp_path: Path, present: tuple[str, ...]
) -> None:
    assert _env(repo, tmp_path / "w", *present) == {}
    assert not (repo / ".aiworkhub").exists()


def test_regression_relative_launcher_returns_empty_env(repo: Path, tmp_path: Path) -> None:
    assert _env(repo, tmp_path / "w", which=lambda name, path=None: "ccache") == {}
    assert not (repo / ".aiworkhub").exists()


def test_an_appcontainer_starts_a_registered_ccache_only(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On PATH only: the container may not execute it, so every compilation would fail.
    assert _env(repo, tmp_path / "w", "ccache", backend=WINDOWS_APPCONTAINER_BACKEND) == {}

    monkeypatch.setattr(
        toolchain_registry, "registered_read_dirs", lambda **_kw: [str(tmp_path / "bin")]
    )
    env = _env(repo, tmp_path / "w", "ccache", backend=WINDOWS_APPCONTAINER_BACKEND)
    assert env["CMAKE_CXX_COMPILER_LAUNCHER"] == str(tmp_path / "bin" / "ccache")


@pytest.mark.parametrize(
    "declared", [{"CCACHE_DISABLE": "1"}, {"CMAKE_C_COMPILER_LAUNCHER": "card-launcher"}]
)
def test_regression_a_row_that_configures_the_cache_itself_is_left_alone(
    repo: Path, tmp_path: Path, declared: dict[str, str]
) -> None:
    assert _env(repo, tmp_path / "w", "ccache", declared=declared) == {}


# --- links and odd directories ------------------------------------------------


def test_regression_symlinked_cache_dir_returns_empty_env(repo: Path, tmp_path: Path) -> None:
    runtime = repo / ".aiworkhub" / "runtime"
    runtime.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (runtime / "compiler-cache").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable on this host: {exc}")

    assert _env(repo, tmp_path / "w", "ccache") == {}
    assert vcc.read_root(repo) == []
    assert not any(outside.iterdir())


def _fake_lstat(attributes_for):
    real_lstat = os.lstat

    def fake(path):
        info = real_lstat(path)
        fields = {"st_mode": info.st_mode}
        attributes = attributes_for(Path(path))
        if attributes is not None:
            fields["st_file_attributes"] = attributes
        return SimpleNamespace(**fields)

    return fake


def _remove_is_junction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(type(tmp_path), "is_junction", None, raising=False)
    monkeypatch.setattr(vcc, "_WINDOWS", True)


def test_regression_junction_fallback_uses_reparse_point_attribute(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remove_is_junction(monkeypatch, tmp_path)
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    monkeypatch.setattr(
        vcc, "_lstat", _fake_lstat(lambda p: reparse if p.name == "compiler-cache" else 0)
    )

    assert _env(repo, tmp_path / "w", "ccache") == {}
    assert not (_cache_root(repo) / "accepted").exists()


def test_regression_junction_fallback_admits_real_directories(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remove_is_junction(monkeypatch, tmp_path)
    monkeypatch.setattr(vcc, "_lstat", _fake_lstat(lambda p: 0))

    assert _env(repo, tmp_path / "w", "ccache")
    assert (_cache_root(repo) / "accepted").is_dir()


def test_regression_no_junction_probe_at_all_refuses(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remove_is_junction(monkeypatch, tmp_path)
    monkeypatch.setattr(vcc, "_lstat", _fake_lstat(lambda p: None))
    (repo / ".aiworkhub").mkdir()

    assert _env(repo, tmp_path / "w", "ccache") == {}
    assert not (repo / ".aiworkhub" / "runtime").exists()


def test_regression_non_directory_cache_path_returns_empty_env(repo: Path, tmp_path: Path) -> None:
    _cache_root(repo).parent.mkdir(parents=True)
    _cache_root(repo).write_text("not a directory", encoding="utf-8")

    assert _env(repo, tmp_path / "w", "ccache") == {}


# --- who may read and who may keep entries ------------------------------------


def test_only_an_accept_makes_a_candidates_entries_visible_to_other_runs(
    repo: Path, tmp_path: Path
) -> None:
    scratch, accepted = tmp_path / "scratch", _cache_root(repo) / "accepted"
    own = _cache_root(repo) / "candidate" / REQUEST
    with vcc.candidate_entries(REQUEST):
        assert own.as_uri() not in _env(repo, tmp_path / "w", "ccache")["CCACHE_REMOTE_STORAGE"]
        _entry(scratch / vcc.PRIVATE_DIR / "new")
        vcc.keep_candidate_entries(repo, scratch)
        # The same candidate's next run (its accept) starts warm ...
        assert f"{own.as_uri()}|read-only=true" in (
            _env(repo, tmp_path / "w", "ccache")["CCACHE_REMOTE_STORAGE"].split(" ")
        )
    # ... and nobody else's does.
    assert own.as_uri() not in _env(repo, tmp_path / "w", "ccache")["CCACHE_REMOTE_STORAGE"]
    assert (own / "ab" / DIGEST).read_text(encoding="utf-8") == "object"
    assert not any(accepted.iterdir())

    vcc.accept_candidate_entries(repo, REQUEST)

    assert (accepted / "ab" / DIGEST).read_text(encoding="utf-8") == "object"
    assert not own.exists()


@pytest.mark.parametrize("request_id", [None, "", "../escape", "a/b", "."])
def test_a_run_without_a_sealed_candidate_keeps_nothing(
    repo: Path, tmp_path: Path, request_id: str | None
) -> None:
    _env(repo, tmp_path / "w", "ccache")
    _entry(tmp_path / "scratch" / vcc.PRIVATE_DIR / "new")

    vcc.keep_candidate_entries(repo, tmp_path / "scratch")  # a worker's own test run
    with vcc.candidate_entries(request_id):
        vcc.keep_candidate_entries(repo, tmp_path / "scratch")
    vcc.accept_candidate_entries(repo, str(request_id))

    assert [path.name for path in _cache_root(repo).iterdir()] == ["accepted"]


def test_an_accept_never_replaces_an_entry_and_takes_cache_files_only(
    repo: Path, tmp_path: Path
) -> None:
    _env(repo, tmp_path / "w", "ccache")
    accepted = _cache_root(repo) / "accepted"
    _entry(accepted, text="reviewed")
    new = tmp_path / "scratch" / vcc.PRIVATE_DIR / "new"
    _entry(new, text="other")
    _entry(new, "m" * 30)
    _entry(new, "CACHEDIR.TAG")
    _entry(new, "n" * 30, shard="abc")
    linked = new / "ab" / ("p" * 30)
    try:
        linked.symlink_to(repo.parent / "secret")
    except OSError:
        pass  # no symlink right on this Windows host; the other names still count

    with vcc.candidate_entries(REQUEST):
        vcc.keep_candidate_entries(repo, tmp_path / "scratch")
    vcc.accept_candidate_entries(repo, REQUEST)

    assert sorted(path.name for path in accepted.rglob("*")) == ["ab", DIGEST, "m" * 30]
    assert (accepted / "ab" / DIGEST).read_text(encoding="utf-8") == "reviewed"


def test_the_accepted_store_is_trimmed_oldest_first_and_old_candidates_go(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vcc, "ACCEPTED_MAX_BYTES", 12)
    accepted = _cache_root(repo) / "accepted"
    old = _entry(accepted, "a" * 30)
    os.utime(old, (1_000, 1_000))
    kept = _entry(accepted, "b" * 30)
    candidates = _cache_root(repo) / "candidate"
    _entry(candidates / REQUEST, "c" * 30)
    stale, fresh = candidates / "stale", candidates / "fresh"
    stale.mkdir()
    fresh.mkdir()
    before = stale.stat().st_mtime - vcc.CANDIDATE_STALE_SECONDS - 60
    os.utime(stale, (before, before))

    vcc.accept_candidate_entries(repo, REQUEST)

    assert not old.exists() and kept.exists() and (accepted / "ab" / ("c" * 30)).exists()
    assert not stale.exists() and fresh.is_dir()


# --- evidence and wiring ------------------------------------------------------


def test_a_row_reports_its_hits_and_misses_once(tmp_path: Path) -> None:
    log = tmp_path / vcc.PRIVATE_DIR / "stats.log"
    log.parent.mkdir()
    log.write_text(
        "# a.c\ncache_miss\ndirect_cache_miss\n# b.c\ndirect_cache_hit\n# c.c\npreprocessed_cache_hit\n",
        encoding="utf-8",
    )
    build = ["cmake", "--build", "out"]

    assert vcc.row_evidence(build, tmp_path, {}) == {"compiler_cache": {"hits": 2, "misses": 1}}
    assert vcc.row_evidence(build, tmp_path, {"CMAKE_C_COMPILER_LAUNCHER": "x"}) == {}


def test_a_cmake_build_without_the_cache_says_why(tmp_path: Path) -> None:
    off = {"compiler_cache": {"status": "off", "reason": "ccache_not_registered"}}

    assert vcc.row_evidence([r"C:\cmake\bin\cmake.exe", "--build", "out"], tmp_path, {}) == off
    assert vcc.row_evidence(["cmake", "--preset", "default"], tmp_path, {}) == {}
    assert vcc.row_evidence(["python", "x.py", "--build"], tmp_path, {}) == {}


def test_bubblewrap_binds_the_cache_read_only_once_it_exists(repo: Path, tmp_path: Path) -> None:
    root = str(_cache_root(repo))
    assert root not in validation_tree_binds(repo, tmp_path / "w")

    _env(repo, tmp_path / "w", "ccache")

    assert validation_tree_binds(repo, tmp_path / "w")[-3:] == ["--ro-bind", root, root]


def test_a_real_validation_run_reports_and_keeps_what_it_compiled(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run_validations`` end to end; the "compiler" stores an entry the way ccache does."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / ("ccache.exe" if os.name == "nt" else "ccache")
    launcher.write_text("", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setattr(toolchain_registry, "registered_read_dirs", lambda **_kw: [str(bin_dir)])
    workspace = worker_workspace.WorkerWorkspace(
        request_id=REQUEST, repo=repo, path=tmp_path / "worktree", home=tmp_path / "home",
        allowed_writes=(), parent_baseline={}, workspace_baseline={},
    )
    for path in (workspace.path, workspace.home):
        path.mkdir()
    (workspace.path / "compile.py").write_text(
        "import os, pathlib, urllib.request, urllib.parse\n"
        "url = os.environ['CCACHE_REMOTE_STORAGE'].split(' ')[-1]\n"
        "new = pathlib.Path(urllib.request.url2pathname(urllib.parse.urlsplit(url).path)) / 'ab'\n"
        "new.mkdir(parents=True)\n"
        f"(new / {DIGEST!r}).write_text('object')\n"
        "pathlib.Path(os.environ['CCACHE_STATSLOG']).write_text('# a.c\\ncache_miss\\n')\n",
        encoding="utf-8",
    )

    with vcc.candidate_entries(REQUEST):
        (row,) = worker_workspace.run_validations(
            workspace, [f"{Path(sys.executable).as_posix()} compile.py"],
            backend=VSCODE_LM_IN_PROCESS_BACKEND, adapter_id="vscode_lm",
        )

    assert row["returncode"] == 0, row
    assert row["compiler_cache"] == {"hits": 0, "misses": 1}
    assert (_cache_root(repo) / "candidate" / REQUEST / "ab" / DIGEST).is_file()
