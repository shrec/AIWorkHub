"""NF-2026-02906: content-addressed artifacts, mounted read-only by digest."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import artifact_store, host_job, worker_materialize, worker_workspace  # noqa: E402

DATA = b"weights\r\n\x00\x01" * 1000
DIGEST = hashlib.sha256(DATA).hexdigest()
MOUNT = "models/w.bin"
WRITE_BITS = 0o222


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd), env=worker_workspace._git_environment(), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, (args, done.stderr[-2000:])
    return done.stdout


def _fake_run(argv, *, input_text=None, **_kwargs) -> subprocess.CompletedProcess:
    """The Git runner of a repository that ignores ``/models/`` and nothing else."""
    out, code = "", 0
    if argv[1] == "check-ignore":
        ignored = [path for path in input_text.split("\0") if path.startswith("models/")]
        out, code = "".join(f"{path}\0" for path in ignored), 0 if ignored else 1
    elif argv[1] == "rev-parse":
        out = "a" * 40
    elif argv[1:3] == ["worktree", "add"]:
        Path(argv[4]).mkdir()
    return subprocess.CompletedProcess(argv, code, out, "")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.fixture
def git_repo(repo: Path) -> Path:
    probe = subprocess.run(
        ["git", "init"], cwd=str(repo), env=worker_workspace._git_environment(),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
    )
    if "unable to get current working directory" in probe.stderr:
        pytest.skip("validation_unsupported_in_sandbox: git cannot read its working directory")
    assert probe.returncode == 0, probe.stderr[-2000:]
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_text(".aiworkhub/\n/models/\n", encoding="utf-8")
    (repo / "kept.txt").write_text("kept\n", encoding="utf-8")
    (repo / "other.txt").write_text("other\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "w.bin"
    path.write_bytes(DATA)
    return path


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "trees" / "req1" / "worktree"
    path.mkdir(parents=True)
    return path


def _finish(repo: Path, tree: Path, run=_fake_run) -> None:
    policy = worker_materialize.checkout_policy({}, repo)
    policy.finish(tree, run=run, timeout=60, failure=RuntimeError)


def _corrupt(repo: Path) -> None:
    blob = artifact_store.blob_path(repo, DIGEST)
    assert blob.is_file()
    blob.write_bytes(b"damaged")


# --- put / verify ---------------------------------------------------------------


def test_put_stores_by_digest_and_verify_passes(repo: Path, source: Path) -> None:
    assert artifact_store.put(source, repo=repo, mount_path=MOUNT) == DIGEST
    assert artifact_store.blob_path(repo, DIGEST).read_bytes() == DATA
    assert json.loads(artifact_store.manifest_path(repo).read_text(encoding="utf-8")) == {
        "schema_id": artifact_store.SCHEMA_ID, "artifacts": {MOUNT: DIGEST},
    }
    assert artifact_store.verify(repo) == {
        "ok": True, "entries": [{"mount_path": MOUNT, "sha256": DIGEST, "state": "ok"}],
    }
    assert source.read_bytes() == DATA
    assert not list((artifact_store.store_dir(repo) / artifact_store.TMP_DIR).iterdir())


def test_verify_names_a_damaged_blob_and_put_repairs_it(repo: Path, source: Path) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    _corrupt(repo)
    reply = artifact_store.verify(repo)
    assert reply["ok"] is False
    assert reply["entries"][0]["state"] == "artifact_digest_mismatch"
    artifact_store.put(source, repo=repo)
    assert artifact_store.verify(repo)["ok"] is True


@pytest.mark.parametrize("bad", ["../x", "/x", "a/../b", "C:/x", ".git/x", "a:b", ""])
def test_unsafe_mount_paths_are_refused(repo: Path, source: Path, bad: str) -> None:
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_mount_path_invalid"):
        artifact_store.put(source, repo=repo, mount_path=bad)


def test_a_directory_is_not_an_artifact(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_source_not_a_file"):
        artifact_store.put(tmp_path, repo=repo)


def test_command_line_put_verify_gc(repo: Path, source: Path, capsys) -> None:
    base = ["--repo", str(repo)]
    assert artifact_store.main([*base, "put", str(source), "--mount-path", MOUNT]) == 0
    assert json.loads(capsys.readouterr().out)["sha256"] == DIGEST
    assert artifact_store.main([*base, "verify"]) == 0
    assert artifact_store.main([*base, "gc"]) == 0
    capsys.readouterr()
    _corrupt(repo)
    assert artifact_store.main([*base, "verify"]) == 1
    artifact_store.manifest_path(repo).write_text("{", encoding="utf-8")
    capsys.readouterr()
    assert artifact_store.main([*base, "gc"]) == 1
    assert json.loads(capsys.readouterr().out)["reason_code"] == "artifact_manifest_invalid"


# --- worker and validation trees --------------------------------------------------


@pytest.mark.parametrize("linkable", [True, False])
def test_worker_tree_gets_a_read_only_mount_and_a_receipt(
    repo: Path, source: Path, tree: Path, monkeypatch, linkable: bool
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    if not linkable:
        def refuse(*_args, **_kwargs):
            raise OSError("cross-device link")
        monkeypatch.setattr(artifact_store.os, "link", refuse)

    _finish(repo, tree)

    mounted = tree / MOUNT
    assert mounted.read_bytes() == DATA
    assert mounted.stat().st_mode & WRITE_BITS == 0
    shared = os.path.samefile(mounted, artifact_store.blob_path(repo, DIGEST))
    method = "hardlink" if shared else "copy"
    assert linkable or method == "copy"
    receipt = artifact_store.receipt_path(repo, tree)
    assert receipt.name == "req1.json"
    assert json.loads(receipt.read_text(encoding="utf-8"))["mounts"] == [
        {"mount_path": MOUNT, "sha256": DIGEST, "method": method}
    ]


def test_validation_tree_is_mounted_and_a_second_mount_is_accepted(
    repo: Path, source: Path, tree: Path
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    _finish(repo, tree)
    worker_materialize.expand_full_tree(
        tree, {}, repo, run=_fake_run, timeout=60, failure=RuntimeError
    )
    assert (tree / MOUNT).read_bytes() == DATA
    rows = json.loads(artifact_store.receipt_path(repo, tree).read_text(encoding="utf-8"))["mounts"]
    assert rows == [{"mount_path": MOUNT, "sha256": DIGEST, "method": "existing"}]


def test_digest_mismatch_refuses_before_mounting(repo: Path, source: Path, tree: Path) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    _corrupt(repo)
    with pytest.raises(RuntimeError, match=f"^artifact_digest_mismatch:{MOUNT}:{DIGEST}$"):
        _finish(repo, tree)
    assert not (tree / MOUNT).exists()
    assert not artifact_store.receipt_path(repo, tree).exists()


def test_missing_blob_refuses(repo: Path, source: Path, tree: Path) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    artifact_store.blob_path(repo, DIGEST).unlink()
    with pytest.raises(RuntimeError, match=f"^artifact_blob_missing:{MOUNT}:{DIGEST}$"):
        _finish(repo, tree)


@pytest.mark.parametrize("mount_path", ["plain/w.bin", "kept.txt"])
def test_a_path_git_would_report_is_refused(
    repo: Path, source: Path, tree: Path, mount_path: str
) -> None:
    artifact_store.put(source, repo=repo, mount_path=mount_path)
    with pytest.raises(RuntimeError, match="^artifact_mount_not_ignored:"):
        _finish(repo, tree)


def test_different_content_at_the_mount_path_is_never_overwritten(
    repo: Path, source: Path, tree: Path
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    (tree / "models").mkdir()
    (tree / MOUNT).write_bytes(b"mine")
    with pytest.raises(RuntimeError, match="^artifact_mount_conflict:"):
        _finish(repo, tree)
    assert (tree / MOUNT).read_bytes() == b"mine"


@pytest.mark.parametrize(
    "text",
    ["{", "[]", '{"artifacts": {}}', json.dumps({"schema_id": artifact_store.SCHEMA_ID}),
     json.dumps({"schema_id": artifact_store.SCHEMA_ID, "artifacts": {MOUNT: "abc"}})],
)
def test_a_malformed_manifest_refuses(repo: Path, tree: Path, text: str) -> None:
    manifest = artifact_store.manifest_path(repo)
    manifest.parent.mkdir(parents=True)
    manifest.write_text(text, encoding="utf-8")
    with pytest.raises(RuntimeError, match="^artifact_(manifest|digest)_invalid"):
        _finish(repo, tree)


def test_without_a_manifest_nothing_runs_and_the_policy_is_unchanged(tmp_path: Path) -> None:
    policy = worker_materialize.checkout_policy({"checkout": "sparse"}, tmp_path)
    assert policy == worker_materialize.CheckoutPolicy()

    def no_git(*_args, **_kwargs):
        raise AssertionError("no Git call expected")

    policy.finish(tmp_path, run=no_git, timeout=5, failure=RuntimeError)
    assert not artifact_store.store_dir(tmp_path).exists()


# --- host jobs ---------------------------------------------------------------------


def _start(repo: Path, tmp_path: Path) -> dict:
    copy = "import shutil; shutil.copyfile('models/w.bin', 'seen.bin')"
    return host_job.start(
        repo, [{"name": "use", "argv": [sys.executable, "-c", copy]}],
        db_path=tmp_path / "hub.db", resource_wait_seconds=30, spawn=False,
    )


@pytest.fixture
def fake_job_git(monkeypatch) -> None:
    monkeypatch.setattr(worker_workspace, "_run", _fake_run)


def _run_pinned_job(repo: Path, source: Path, tmp_path: Path) -> tuple[dict, dict]:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    reply = _start(repo, tmp_path)
    artifact_store.manifest_path(repo).unlink()  # a later manifest change is not this job's
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_COMPLETED, (record.get("error"), record["rows"])
    job_tree = Path(reply["tree"])
    assert (job_tree / "seen.bin").read_bytes() == DATA
    assert (job_tree / MOUNT).stat().st_mode & WRITE_BITS == 0
    receipt = json.loads(host_job.receipt_path(repo, reply["job_id"]).read_text(encoding="utf-8"))
    assert [(row["mount_path"], row["sha256"]) for row in receipt["artifact_mounts"]] == [
        (MOUNT, DIGEST)
    ]
    return reply, record


def test_host_job_mounts_the_digests_pinned_at_start(
    repo: Path, source: Path, tmp_path: Path, fake_job_git
) -> None:
    _run_pinned_job(repo, source, tmp_path)


def test_host_job_with_a_damaged_blob_fails_before_its_first_step(
    repo: Path, source: Path, tmp_path: Path, fake_job_git
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    reply = _start(repo, tmp_path)
    _corrupt(repo)
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_FAILED
    assert "artifact_digest_mismatch" in record["error"]
    assert record["rows"] == []


def test_host_job_start_refuses_a_missing_blob(
    repo: Path, source: Path, tmp_path: Path, fake_job_git
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    artifact_store.blob_path(repo, DIGEST).unlink()
    with pytest.raises(host_job.HostJobError, match="^artifact_blob_missing:"):
        _start(repo, tmp_path)
    assert _pins(repo) == []  # a refused start leaves no pin behind


# --- end to end with real Git ---------------------------------------------------------


def test_real_git_sparse_worker_tree_then_full_validation_tree(
    git_repo: Path, source: Path, tmp_path: Path
) -> None:
    artifact_store.put(source, repo=git_repo, mount_path=MOUNT)
    # A sparse worktree that holds neither the .gitignore nor the manifest.
    tree = tmp_path / "trees" / "req1" / "worktree"
    tree.parent.mkdir(parents=True)
    _git(git_repo, "worktree", "add", "--detach", "--no-checkout", str(tree), "HEAD")
    _git(tree, "sparse-checkout", "set", "--no-cone", "/kept.txt")
    _git(tree, "read-tree", "-mu", "HEAD")
    assert (tree / "kept.txt").is_file() and not (tree / ".gitignore").exists()

    _finish(git_repo, tree, worker_workspace._run)
    assert (tree / MOUNT).read_bytes() == DATA
    # The scope check lists untracked files exactly like this: a mount is no change.
    assert _git(tree, "ls-files", "--others", "--exclude-standard") == ""

    worker_materialize.expand_full_tree(
        tree, {}, git_repo, run=worker_workspace._run, timeout=60, failure=RuntimeError
    )
    assert (tree / "other.txt").is_file()
    assert (tree / MOUNT).read_bytes() == DATA
    assert _git(tree, "status", "--porcelain") == ""

    for refused in ("plain/w.bin", "kept.txt"):  # untracked but not ignored; tracked
        artifact_store.put(source, repo=git_repo, mount_path=refused)
        with pytest.raises(RuntimeError, match="^artifact_mount_not_ignored:"):
            _finish(git_repo, tree, worker_workspace._run)
        artifact_store.manifest_path(git_repo).unlink()


def test_real_git_host_job_discards_its_link_but_not_the_blob(
    git_repo: Path, source: Path, tmp_path: Path
) -> None:
    reply, record = _run_pinned_job(git_repo, source, tmp_path)
    assert record["changed_files"] == ["seen.bin"]
    assert _pins(git_repo) == [f"{reply['job_id']}.json"]
    host_job.discard_tree(git_repo, reply["job_id"])
    assert not Path(reply["tree"]).exists()
    assert artifact_store.blob_path(git_repo, DIGEST).read_bytes() == DATA
    assert _pins(git_repo) == []  # the job can no longer resume, so gc may take the blob


def test_real_git_ignores_the_store_without_any_repository_rule(
    git_repo: Path, source: Path
) -> None:
    (git_repo / ".gitignore").write_text("", encoding="utf-8")
    artifact_store.put(source, repo=git_repo)
    assert "artifacts" not in _git(git_repo, "ls-files", "--others", "--exclude-standard")


# --- gc -------------------------------------------------------------------------------


def test_gc_removes_only_unreferenced_blobs(
    repo: Path, source: Path, tree: Path, tmp_path: Path
) -> None:
    old = tmp_path / "old.bin"
    old.write_bytes(b"old")
    old_digest = artifact_store.put(old, repo=repo, mount_path=MOUNT)
    _finish(repo, tree)  # the blob is now read-only and shared with a live mount
    artifact_store.put(source, repo=repo, mount_path=MOUNT)

    assert artifact_store.gc(repo) == {"ok": True, "removed": [old_digest], "kept": 1}
    assert not artifact_store.blob_path(repo, old_digest).exists()
    assert artifact_store.verify(repo)["ok"] is True
    assert (tree / MOUNT).read_bytes() == b"old"
    assert (tree / MOUNT).stat().st_mode & WRITE_BITS == 0


def test_gc_without_a_manifest_refuses_instead_of_emptying_the_store(
    repo: Path, source: Path
) -> None:
    artifact_store.put(source, repo=repo)
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_manifest_missing"):
        artifact_store.gc(repo)
    assert artifact_store.blob_path(repo, DIGEST).is_file()


def _pins(repo: Path) -> list[str]:
    return sorted(p.name for p in (artifact_store.store_dir(repo) / artifact_store.PIN_DIR).glob("*"))


def test_gc_keeps_a_pinned_blob_until_it_is_unpinned(
    repo: Path, source: Path, tmp_path: Path
) -> None:
    old = tmp_path / "old.bin"
    old.write_bytes(b"old")
    old_digest = artifact_store.put(old, repo=repo, mount_path=MOUNT)
    artifact_store.pin(repo, "job-1", [old_digest])
    artifact_store.put(source, repo=repo, mount_path=MOUNT)  # the manifest moves on

    assert artifact_store.gc(repo) == {"ok": True, "removed": [], "kept": 2}
    assert artifact_store.blob_path(repo, old_digest).read_bytes() == b"old"

    assert artifact_store.unpin(repo, "job-1") is True
    assert _pins(repo) == []
    assert artifact_store.gc(repo) == {"ok": True, "removed": [old_digest], "kept": 1}
    assert not artifact_store.blob_path(repo, old_digest).exists()
    assert artifact_store.unpin(repo, "job-1") is False


@pytest.mark.parametrize(
    "text",
    ["{", "[]", "\xff", json.dumps({"digests": []}),
     json.dumps({"schema_id": artifact_store.PIN_SCHEMA_ID, "digests": ["abc"]}),
     json.dumps({"schema_id": artifact_store.PIN_SCHEMA_ID, "digests": "x"})],
)
def test_gc_refuses_an_unreadable_pin(
    repo: Path, source: Path, tmp_path: Path, text: str
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    old = tmp_path / "old.bin"
    old.write_bytes(b"old")
    old_digest = artifact_store.put(old, repo=repo)  # unreferenced: gc would remove it
    pins = artifact_store.store_dir(repo) / artifact_store.PIN_DIR
    pins.mkdir()
    (pins / "x.json").write_text(text, encoding="latin-1")
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_pin_unreadable:x.json$"):
        artifact_store.gc(repo)
    assert artifact_store.blob_path(repo, old_digest).is_file()


@pytest.mark.parametrize("owner", ["", "../x", "a/b", "a\\b", ".x", "x.json", "a:b", 7])
def test_a_pin_owner_must_be_a_plain_name(repo: Path, owner) -> None:
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_pin_owner_invalid"):
        artifact_store.pin(repo, owner, [DIGEST])
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_pin_owner_invalid"):
        artifact_store.unpin(repo, owner)


def test_a_pin_refuses_a_malformed_digest(repo: Path) -> None:
    with pytest.raises(artifact_store.ArtifactStoreError, match="^artifact_digest_invalid"):
        artifact_store.pin(repo, "job-1", ["abc"])
    assert not artifact_store.store_dir(repo).exists()


def test_host_job_pins_its_digests_against_gc(
    repo: Path, source: Path, tmp_path: Path, fake_job_git
) -> None:
    artifact_store.put(source, repo=repo, mount_path=MOUNT)
    reply = _start(repo, tmp_path)
    assert _pins(repo) == [f"{reply['job_id']}.json"]
    newer = tmp_path / "newer.bin"
    newer.write_bytes(b"newer")
    artifact_store.put(newer, repo=repo, mount_path=MOUNT)
    assert artifact_store.gc(repo)["removed"] == []

    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED, (record.get("error"), record["rows"])
    assert (Path(reply["tree"]) / "seen.bin").read_bytes() == DATA
