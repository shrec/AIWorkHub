"""NF-2026-03218: ``posix_replay`` with ``candidate``, ``patch`` and ``where``.

The candidate resolver, the overlay and ``git archive``/``git apply`` are real.
Only the process that would run pytest (``pr._pytest_native``, or the ``wsl``
argv lists through ``_fake_wsl``) is substituted, so each test can look at the
tree or the archive that process would have been handed.
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

# One fixture owner each: the replay suite, the candidate suite and the git helper.
from test_host_job_candidate_nf01018 import REQUEST_ID, _install  # noqa: E402
from test_host_job_nf02500 import _git  # noqa: E402
from test_recipe_posix_replay import (  # noqa: E402,F401
    _done,
    _fake_wsl,
    _init_repo,
    _run_main,
    needs_git,
    scratch_root,
)

from aiworkhub import host_job, process_launcher, storage_retention  # noqa: E402
from aiworkhub import manager_recipe_tools as mrt  # noqa: E402
from aiworkhub import tool_recipes as tr  # noqa: E402
from aiworkhub.recipes import posix_replay as pr  # noqa: E402
from aiworkhub.recipes import posix_replay_candidate as composer  # noqa: E402

pytestmark = needs_git

_FILES = {
    "tests/test_ok.py": "def test_ok():\n    pass\n",
    "version.txt": "v1\n",
    "gone.txt": "old\n",
    "bin/run.sh": "#!/bin/sh\necho v1\n",
}
_PASSED = "1 passed in 0.01s\n"
_FAILED = "1 failed in 0.02s\n"
_ON_HEAD = "diff --git a/version.txt b/version.txt\n--- a/version.txt\n+++ b/version.txt\n@@ -1 +1 @@\n-v1\n+patched\n"
_ON_CANDIDATE = _ON_HEAD.replace("-v1\n", "-candidate\n")
_ADD_AND_DELETE = (
    "diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\n--- a/gone.txt\n+++ /dev/null\n"
    "@@ -1 +0,0 @@\n-old\n"
    "diff --git a/fresh.txt b/fresh.txt\nnew file mode 100644\n--- /dev/null\n+++ b/fresh.txt\n"
    "@@ -0,0 +1 @@\n+fresh\n"
)
_NOT_APPLYING = _ON_HEAD.replace("-v1\n", "-nothing like this\n")


@pytest.fixture
def world(tmp_path, monkeypatch, scratch_root):
    """HEAD, an uncommitted ``delta.txt``, and a review_ready candidate for it."""
    repo = tmp_path / "repo"
    _init_repo(repo, _FILES)
    # The same bytes on every host: no CRLF conversion in the commit or in the export.
    (repo / ".gitattributes").write_bytes(b"* -text\n")
    for name, body in _FILES.items():
        (repo / name).write_bytes(body.encode("utf-8"))
    _git(repo, "add", "--", ".gitattributes", *_FILES)
    _git(repo, "update-index", "--chmod=+x", "bin/run.sh")
    _git(repo, "commit", "-q", "-m", "exec bit and plain bytes")
    made = _install(repo, monkeypatch)
    monkeypatch.setattr(host_job, "_canonical_delta", lambda _root: ["delta.txt"])
    (repo / "delta.txt").write_text("uncommitted", encoding="utf-8")
    (made.worktree / "bin").mkdir()
    made.seal(
        {
            "version.txt": "candidate\n",
            "added.txt": "new\n",
            "bin/run.sh": "#!/bin/sh\necho candidate\n",
            "gone.txt": None,
        }
    )
    monkeypatch.setattr(pr, "_is_windows", lambda: False)
    monkeypatch.chdir(tmp_path)  # a replay names its repository; it never reads the cwd
    return SimpleNamespace(repo=repo, made=made, scratch=scratch_root, tmp=tmp_path)


@pytest.fixture
def native(monkeypatch):
    """Stands in for the pytest process; records the tree it was handed."""
    seen: list[Any] = []
    results = {"posix": _done(0, _PASSED), "local": _done(0, _PASSED)}

    def fake(tree, interpreter, tests, *, scrub_repo_env=False):
        side = "local" if scrub_repo_env else "posix"
        files = {p.relative_to(tree).as_posix(): p.read_bytes() for p in Path(tree).rglob("*") if p.is_file()}
        seen.append(SimpleNamespace(side=side, tree=Path(tree), interpreter=interpreter, files=files))
        return results[side]

    monkeypatch.setattr(pr, "_pytest_native", fake)
    return SimpleNamespace(seen=seen, results=results)


def _replay(world, ref="HEAD", **kwargs):
    return pr.replay(ref, "tests/test_ok.py", "python3", "all", repo=world.repo, **kwargs)


def _patch(world, name, text):
    folder = world.repo / ".scratch" / "s1"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(text.encode("utf-8"))
    return f".scratch/s1/{name}"


def _snapshot(base):
    return {
        p.relative_to(base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(base.rglob("*"))
        if p.is_file() and not {".git", ".aiworkhub"} & set(p.relative_to(base).parts)
    }


def _wsl(monkeypatch, *, present=True):
    monkeypatch.setattr(pr, "_is_windows", lambda: True)
    monkeypatch.setattr(pr.shutil, "which", lambda name: "wsl.exe" if present and name == "wsl" else None)


def _capture_wsl_archive(monkeypatch, unpacked):
    """Record the archive WSL is told to extract, and unpack it before it is removed."""
    grabbed: dict[str, Any] = {}
    inner = pr.run_argv

    def spy(argv, **kwargs):
        if argv[0] == "wsl":
            tail = argv[argv.index("-e") + 1 :]
            if tail[0] == "tar":
                source = Path(argv[argv.index("--cd") + 1]) / tail[2]
                grabbed["bytes"] = source.read_bytes()
                with tarfile.open(source) as archive:
                    members = archive.getmembers()
                grabbed["members"] = {m.name: m for m in members}
                grabbed["names"] = [m.name for m in members]
                unpacked.mkdir()
                pr.safe_extract(source, unpacked)
        return inner(argv, **kwargs)

    monkeypatch.setattr(pr, "run_argv", spy)
    return grabbed


def _refused(world, native, payload, reason):
    assert (payload["state"], payload["reason"]) == ("error", reason), payload
    assert native.seen == []  # no test process started
    assert list(world.scratch.iterdir()) == []


# --- the default path --------------------------------------------------------------


def test_without_the_new_parameters_nothing_of_the_composer_runs(world, native, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("the composer must not run without the new parameters")

    monkeypatch.setattr(composer, "prepare", boom)
    monkeypatch.setattr(composer, "run", boom)
    payload = _replay(world)
    assert payload["state"] == "passed" and payload["passed"] == 1
    assert not {"where", "candidate", "patch", "exit_code", "changed_path_count"} & set(payload)
    (call,) = native.seen
    assert call.side == "posix" and call.interpreter == "python3"
    assert call.files["version.txt"] == b"v1\n" and "added.txt" not in call.files
    assert payload["temp_removed"] is True and list(world.scratch.iterdir()) == []


def test_default_wsl_run_hands_over_the_plain_export_and_the_same_commands(
    world, monkeypatch, tmp_path
):
    _wsl(monkeypatch)
    calls = _fake_wsl(monkeypatch)
    grabbed = _capture_wsl_archive(monkeypatch, tmp_path / "unpacked")
    payload = _replay(world)
    sha = pr.resolve_commit("HEAD", repo=world.repo)[1]
    pr.export_archive(world.repo, sha, tmp_path / "plain.tar")
    assert payload["state"] == "passed" and "where" not in payload
    assert [c[c.index("-e") + 1] for c in calls] == ["mktemp", "tar", "python3", "env", "rm"]
    assert grabbed["bytes"] == (tmp_path / "plain.tar").read_bytes()


# --- refusals come before any test process -----------------------------------------


def test_unknown_not_ready_drifted_or_malformed_candidates_are_refused_by_name(world, native):
    other = _replay(world, candidate_raw="d" * 32)
    _refused(world, native, other, "candidate_request_not_found")
    _refused(world, native, _replay(world, candidate_raw="not-an-id"), "invalid_candidate")

    world.made.card["terminal_substatus"] = "validation_failed"
    _refused(world, native, _replay(world, candidate_raw=REQUEST_ID), "candidate_not_review_ready")
    world.made.card["terminal_substatus"] = "review_ready"

    (world.made.worktree / "version.txt").write_bytes(b"drifted\n")
    _refused(world, native, _replay(world, candidate_raw=REQUEST_ID), "candidate_hashes_drifted")


def test_a_candidate_refusal_starts_no_wsl_command_either(world, monkeypatch):
    _wsl(monkeypatch)
    calls = _fake_wsl(monkeypatch)
    payload = _replay(world, candidate_raw="d" * 32)
    assert payload["reason"] == "candidate_request_not_found" and calls == []
    assert list(world.scratch.iterdir()) == []


def test_a_candidate_needs_head_and_where_must_be_known(world, native):
    sha = pr.resolve_commit("HEAD", repo=world.repo)[1]
    _refused(world, native, _replay(world, ref=sha, candidate_raw=REQUEST_ID), "candidate_requires_head_ref")
    _refused(world, native, _replay(world, where_raw="sideways"), "invalid_where")
    # A sealed candidate is not needed to apply a patch to another ref.
    rel = _patch(world, "fix.patch", _ON_HEAD)
    assert _replay(world, ref=sha, patch_raw=rel, where_raw="local")["state"] == "passed"


@pytest.mark.parametrize(
    "raw",
    [".git/config", "README.md", "../outside.patch", ".scratch/../README.md", ".scratch", "C:/x.patch", "/etc/passwd"],
)
def test_a_patch_outside_the_allowed_roots_is_refused(world, native, raw):
    _refused(world, native, _replay(world, patch_raw=raw), "patch_path_not_allowed")


def test_a_missing_patch_is_refused(world, native):
    _refused(world, native, _replay(world, patch_raw=".scratch/s1/missing.patch"), "patch_not_found")


def test_a_patch_that_does_not_apply_carries_gits_bounded_message(world, native):
    rel = _patch(world, "bad.patch", _NOT_APPLYING)
    payload = _replay(world, patch_raw=rel, where_raw="local")
    assert (payload["state"], payload["reason"]) == ("error", "patch_does_not_apply")
    assert 0 < len(payload["tail"]) <= 400 and "version.txt" in payload["tail"]
    assert native.seen == [] and payload["temp_removed"] is True
    assert list(world.scratch.iterdir()) == []
    # A patch written against HEAD does not apply after a candidate that changed the file.
    stale = _patch(world, "stale.patch", _ON_HEAD)
    after = _replay(world, candidate_raw=REQUEST_ID, patch_raw=stale)
    assert after["reason"] == "patch_does_not_apply" and native.seen == []


# --- the composed tree ---------------------------------------------------------------


def test_local_run_composes_candidate_then_patch_and_leaves_the_sources_untouched(world, native):
    rel = _patch(world, "fix.patch", _ON_CANDIDATE)
    before = _snapshot(world.repo)
    sealed = _snapshot(world.made.worktree)
    payload = _replay(world, candidate_raw=REQUEST_ID.upper(), patch_raw=rel, where_raw="local")
    assert payload["state"] == "passed" and payload["where"] == "local"
    assert (payload["passed"], payload["exit_code"]) == (1, 0)
    assert payload["candidate"]["request_id"] == REQUEST_ID
    assert payload["candidate"]["candidate_sha256"] == world.made.digest()
    assert payload["patch"] == rel and payload["changed_path_count"] == 5
    (call,) = native.seen
    assert (call.side, call.interpreter) == ("local", sys.executable)
    assert call.files["version.txt"] == b"patched\n"  # patch after candidate
    assert call.files["added.txt"] == b"new\n"
    assert call.files["delta.txt"] == b"uncommitted"
    assert call.files["bin/run.sh"] == b"#!/bin/sh\necho candidate\n"
    assert "gone.txt" not in call.files
    assert payload["temp_removed"] is True and list(world.scratch.iterdir()) == []
    assert _snapshot(world.repo) == before  # the canonical repo
    assert _snapshot(world.made.worktree) == sealed  # the candidate worktree


def test_a_patch_alone_applies_to_head_from_the_runtime_root_too(world, native):
    runtime = world.repo / ".aiworkhub" / "runtime"
    (runtime / "fix.patch").write_bytes(_ON_HEAD.encode("utf-8"))
    payload = _replay(world, patch_raw=".aiworkhub/runtime/fix.patch", where_raw="local")
    assert payload["state"] == "passed" and "candidate" not in payload
    assert native.seen[0].files["version.txt"] == b"patched\n"
    assert "delta.txt" not in native.seen[0].files  # canonical's delta only comes with a candidate


def test_the_posix_side_alone_runs_the_composed_tree_natively(world, native):
    payload = _replay(world, candidate_raw=REQUEST_ID)
    assert payload["where"] == "posix" and payload["state"] == "passed"
    (call,) = native.seen
    assert call.side == "posix" and call.interpreter == "python3"
    assert call.files["version.txt"] == b"candidate\n"


@pytest.mark.parametrize(
    ("result", "state", "reason"),
    [
        (_done(0, _PASSED), "passed", None),
        (_done(1, _FAILED), "failed", None),
        (_done(None, "partial", timed_out=True), None, "pytest_timeout"),
    ],
)
def test_the_temp_tree_is_removed_after_success_failure_and_timeout(world, native, result, state, reason):
    native.results["local"] = result
    payload = _replay(world, candidate_raw=REQUEST_ID, where_raw="local")
    if state is not None:
        assert payload["state"] == state
    if reason is not None:
        assert payload["reason"] == reason
    assert payload["temp_removed"] is True and list(world.scratch.iterdir()) == []


def test_the_resolver_is_bound_to_the_repository_and_its_sweep_is_suppressed(world, native, monkeypatch):
    seen: dict[str, Any] = {}
    made = world.made

    def spying():
        seen["env"] = (os.environ.get("AIWORKHUB_REPO_ROOT"), os.environ.get("AIWORKHUB_REPO"))
        seen["sweep_suppressed"] = getattr(storage_retention._JANITOR_ACTIVE, "active", False)
        return made

    monkeypatch.setattr(process_launcher, "default_manager", spying)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", "elsewhere")
    monkeypatch.setenv("AIWORKHUB_REPO", "elsewhere")
    storage_retention._JANITOR_ACTIVE.active = False
    assert _replay(world, candidate_raw=REQUEST_ID, where_raw="local")["state"] == "passed"
    assert seen["env"] == (str(world.repo.resolve()),) * 2
    assert seen["sweep_suppressed"] is True
    assert (os.environ["AIWORKHUB_REPO_ROOT"], os.environ["AIWORKHUB_REPO"]) == ("elsewhere", "elsewhere")
    assert storage_retention._JANITOR_ACTIVE.active is False


# --- the archive WSL receives ------------------------------------------------------------


def test_wsl_archive_holds_the_composed_bytes_with_modes_and_deletions(world, monkeypatch, tmp_path):
    _wsl(monkeypatch)
    _fake_wsl(monkeypatch)
    grabbed = _capture_wsl_archive(monkeypatch, tmp_path / "unpacked")
    payload = _replay(world, candidate_raw=REQUEST_ID)
    assert (payload["state"], payload["where"], payload["exit_code"]) == ("passed", "posix", 0)
    tree = tmp_path / "unpacked"
    assert (tree / "version.txt").read_bytes() == b"candidate\n"
    assert (tree / "added.txt").read_bytes() == b"new\n"
    assert (tree / "delta.txt").read_bytes() == b"uncommitted"
    assert (tree / "bin" / "run.sh").read_bytes() == b"#!/bin/sh\necho candidate\n"
    assert (tree / "tests" / "test_ok.py").read_bytes() == _FILES["tests/test_ok.py"].encode()
    assert not (tree / "gone.txt").exists()  # a deleted path is absent after extraction
    assert len(grabbed["names"]) == len(set(grabbed["names"]))
    # Git's own tar umask decides HEAD's modes; the replaced member must keep whatever it had.
    sha = pr.resolve_commit("HEAD", repo=world.repo)[1]
    pr.export_archive(world.repo, sha, tmp_path / "plain.tar")
    with tarfile.open(tmp_path / "plain.tar") as plain:
        head_mode = plain.getmember("bin/run.sh").mode
    assert head_mode & 0o111  # HEAD records the executable bit
    assert grabbed["members"]["bin/run.sh"].mode == head_mode  # the replaced member keeps it
    assert grabbed["members"]["added.txt"].mode == 0o644
    assert list(world.scratch.iterdir()) == []


def test_wsl_archive_carries_a_patchs_additions_and_deletions(world, monkeypatch, tmp_path):
    _wsl(monkeypatch)
    _fake_wsl(monkeypatch)
    grabbed = _capture_wsl_archive(monkeypatch, tmp_path / "unpacked")
    rel = _patch(world, "shape.patch", _ADD_AND_DELETE)
    assert _replay(world, patch_raw=rel)["state"] == "passed"
    tree = tmp_path / "unpacked"
    assert (tree / "fresh.txt").read_bytes() == b"fresh\n"
    assert not (tree / "gone.txt").exists()
    assert (tree / "version.txt").read_bytes() == b"v1\n"
    assert len(grabbed["names"]) == len(set(grabbed["names"]))


def test_an_unchanged_composition_hands_wsl_the_plain_export(world, monkeypatch, tmp_path):
    _wsl(monkeypatch)
    _fake_wsl(monkeypatch)
    grabbed = _capture_wsl_archive(monkeypatch, tmp_path / "unpacked")
    native_calls: list[Any] = []
    monkeypatch.setattr(
        pr, "_pytest_native", lambda *a, **k: native_calls.append(k) or _done(0, _PASSED)
    )
    assert _replay(world, where_raw="both")["state"] == "passed"
    sha = pr.resolve_commit("HEAD", repo=world.repo)[1]
    pr.export_archive(world.repo, sha, tmp_path / "plain.tar")
    assert grabbed["bytes"] == (tmp_path / "plain.tar").read_bytes()
    assert len(native_calls) == 1


def _tar_with(path, members):
    with tarfile.open(path, "w") as archive:
        for name, (body, mode) in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(body), mode
            archive.addfile(info, io.BytesIO(body))


def test_build_archive_replaces_in_one_pass_and_extracts_to_the_composed_bytes(tmp_path):
    source = tmp_path / "in.tar"
    _tar_with(
        source,
        {
            "keep.txt": (b"keep", 0o644),
            "run.sh": (b"old", 0o755),
            "gone.txt": (b"x", 0o644),
            "odd.txt": (b"o", 0o640),
        },
    )
    tree = tmp_path / "tree"
    tree.mkdir()
    for name, body in {"keep.txt": b"keep", "run.sh": b"new", "fresh.txt": b"f", "odd.txt": b"o2"}.items():
        (tree / name).write_bytes(body)
    out = tmp_path / "out.tar"
    composer.build_archive(source, tree, ["run.sh", "gone.txt", "fresh.txt", "odd.txt"], out)
    with tarfile.open(out) as archive:
        members = archive.getmembers()
    names = [m.name for m in members]
    assert sorted(names) == ["fresh.txt", "keep.txt", "odd.txt", "run.sh"] and len(names) == 4
    modes = {m.name: m.mode for m in members}
    assert (modes["run.sh"], modes["odd.txt"], modes["fresh.txt"]) == (0o755, 0o640, 0o644)
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    pr.safe_extract(out, unpacked)
    assert {p.name: p.read_bytes() for p in unpacked.iterdir()} == {
        "keep.txt": b"keep", "run.sh": b"new", "fresh.txt": b"f", "odd.txt": b"o2",
    }


def test_build_archive_refuses_a_changed_path_that_is_not_a_regular_file(tmp_path):
    source = tmp_path / "in.tar"
    _tar_with(source, {"a.txt": (b"a", 0o644)})
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    with pytest.raises(pr.Refusal) as caught:
        composer.build_archive(source, tree, ["sub"], tmp_path / "out.tar")
    assert caught.value.reason == "changed_path_not_regular"


# --- where=both ------------------------------------------------------------------------------


def test_both_on_a_posix_host_runs_two_disjoint_trees_and_is_green_when_both_are(
    world, native, monkeypatch, capsys
):
    monkeypatch.chdir(world.repo)
    code, payload = _run_main(
        capsys, "--ref", "HEAD", "--wsl-user", "all", "--tests", "tests/test_ok.py",
        "--candidate", REQUEST_ID, "--where", "both",
    )
    assert (code, payload["ok"], payload["state"]) == (0, True, "passed")
    assert payload["where"] == "both" and payload["passed"] == 2
    assert [payload[side]["exit_code"] for side in ("posix", "local")] == [0, 0]
    assert payload["posix"]["state"] == payload["local"]["state"] == "passed"
    posix, local = sorted(native.seen, key=lambda call: call.side == "local")
    assert posix.tree != local.tree
    assert posix.files == local.files and posix.files["version.txt"] == b"candidate\n"
    assert (posix.interpreter, local.interpreter) == ("python3", sys.executable)
    assert payload["temp_removed"] is True and list(world.scratch.iterdir()) == []


def test_both_with_one_failing_side_is_not_green_and_keeps_each_sides_result(
    world, native, monkeypatch, capsys
):
    native.results["local"] = _done(1, _FAILED)
    monkeypatch.chdir(world.repo)
    code, payload = _run_main(
        capsys, "--ref", "HEAD", "--wsl-user", "all", "--tests", "tests/test_ok.py",
        "--candidate", REQUEST_ID, "--where", "both",
    )
    assert (code, payload["ok"], payload["state"]) == (0, False, "failed")
    assert (payload["posix"]["state"], payload["posix"]["exit_code"], payload["posix"]["passed"]) == ("passed", 0, 1)
    assert (payload["local"]["state"], payload["local"]["exit_code"], payload["local"]["failed"]) == ("failed", 1, 1)
    assert "1 failed" in payload["local"]["tail"] and "1 failed" not in payload["posix"]["tail"]
    assert (payload["passed"], payload["failed"]) == (1, 1)


def test_both_on_windows_runs_wsl_on_the_composed_archive_and_the_interpreter_locally(
    world, native, monkeypatch, tmp_path
):
    _wsl(monkeypatch)
    _fake_wsl(monkeypatch)
    grabbed = _capture_wsl_archive(monkeypatch, tmp_path / "unpacked")
    payload = _replay(world, candidate_raw=REQUEST_ID, where_raw="both")
    assert payload["state"] == "passed"
    assert (payload["posix"]["exit_code"], payload["local"]["exit_code"]) == (0, 0)
    assert [call.side for call in native.seen] == ["local"]
    assert native.seen[0].files["version.txt"] == b"candidate\n"
    assert (tmp_path / "unpacked" / "version.txt").read_bytes() == b"candidate\n"
    assert "gone.txt" not in grabbed["names"]
    assert list(world.scratch.iterdir()) == []


def test_both_without_wsl_names_the_missing_side_and_still_runs_the_other(world, native, monkeypatch):
    _wsl(monkeypatch, present=False)
    payload = _replay(world, candidate_raw=REQUEST_ID, where_raw="both")
    assert (payload["state"], payload["reason"]) == ("unavailable", "wsl_not_found")
    assert payload["posix"]["state"] == "unavailable" and payload["posix"]["exit_code"] is None
    assert payload["local"]["state"] == "passed" and payload["local"]["exit_code"] == 0
    assert payload["temp_removed"] is True and list(world.scratch.iterdir()) == []


# --- the recipe ------------------------------------------------------------------------------


def test_recipe_schema_lists_the_new_parameters_and_the_version_is_raised():
    recipe = {r.id: r for r in mrt.CANONICAL_RECIPES}["aiworkhub.operator.posix_replay"]
    assert recipe.version == "1.1.0"
    defaults = {p.name: p.default for p in recipe.parameters}
    assert (defaults["candidate"], defaults["patch"], defaults["where"]) == ("all", "all", "posix")
    argv = tr.build_argv(
        recipe, {"candidate": REQUEST_ID, "patch": ".scratch/s1/fix.patch", "where": "both"}
    )
    assert argv[-6:] == ("--candidate", REQUEST_ID, "--patch", ".scratch/s1/fix.patch", "--where", "both")
