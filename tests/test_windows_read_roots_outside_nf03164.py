"""NF-2026-03164: a read root outside the repository reaches a Windows worker.

``read_root_seed_paths`` used to refuse every root outside the repository as
``outside_repository``.  On the AppContainer backend such a root now takes the
in-repository path: its files are copied under
``<repo>/.scratch/read_roots/<request_id>/<n>-<basename>/`` (git-excluded, never
a candidate change), seeded into the worktree and named in the prompt.  The
staging directory is deleted as soon as the workspace exists; the repository
root itself, links, special entries and the shared caps still refuse, before
the first byte is copied.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import card_read_roots, worker_workspace  # noqa: E402
from aiworkhub.card_read_roots import (  # noqa: E402
    READ_ROOT_SEED_KEY,
    SEEDED_READ_ROOT_BACKEND,
    plan_read_root_seed,
    read_root_seed_paths,
    remove_read_root_stage,
)
from test_windows_read_roots_nf03047 import (  # noqa: E402,F401  (fixture by name)
    OWNER_CAP,
    _card,
    _create,
    _dir_with,
    _refusal,
    _repo,
    workspaces,
)

REQUEST_ID = "req-nf03164"
STAGE = f".scratch/read_roots/{REQUEST_ID}"
OUTSIDE_FILES = {"input.md": "# outside input\n", "sub/data.json": '{"rows": 3}\n'}


def _stage_dir(repo: Path, request_id: str = REQUEST_ID) -> Path:
    return repo / ".scratch" / "read_roots" / request_id


def _plan(repo: Path, roots: list[str], **extra) -> tuple[list[str], str]:
    kwargs = {"request_id": REQUEST_ID, "owner_prompt": "owner text", **extra}
    return plan_read_root_seed(
        SEEDED_READ_ROOT_BACKEND,
        roots,
        repo_root=repo,
        owner_prompt_cap=kwargs.pop("owner_prompt_cap", OWNER_CAP),
        **kwargs,
    )


def test_outside_root_is_staged_seeded_and_named_in_the_prompt(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)

    seed, owner = _plan(repo, [str(outside)])

    assert seed == [f"{STAGE}/0-outside/input.md", f"{STAGE}/0-outside/sub/data.json"]
    assert (repo / seed[1]).read_text(encoding="utf-8") == OUTSIDE_FILES["sub/data.json"]
    assert f"{outside} -> {STAGE}/0-outside/ (2 files)" in owner
    assert owner.startswith("owner text\n\n")


def test_outside_root_reaches_the_worker_tree_and_leaves_no_candidate_delta(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    seed, _owner = _plan(repo, [str(outside)])

    workspace = _create(
        repo,
        REQUEST_ID,
        _card(read_roots=[str(outside)], **{READ_ROOT_SEED_KEY: seed}),
        workspaces,
    )
    remove_read_root_stage(repo, REQUEST_ID)

    for name, text in OUTSIDE_FILES.items():
        assert (workspace.path / STAGE / "0-outside" / name).read_text(
            encoding="utf-8"
        ) == text
    assert worker_workspace.changed_paths(workspace) == []
    assert not _stage_dir(repo).exists()


def test_planning_creates_nothing_when_every_root_is_inside_the_repository(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"data/a.txt": "a"})
    seed, owner = _plan(repo, [str(repo / "data")])
    assert seed == ["data/a.txt"]
    assert "-> data/ (1 files)" in owner
    assert not (repo / ".scratch").exists()


def test_stage_false_checks_and_names_but_copies_nothing(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    seed, _owner = _plan(repo, [str(outside)], stage=False)
    assert len(seed) == 2
    assert not (repo / ".scratch").exists()


def test_outside_root_without_a_plain_request_id_refuses(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    for bad in (None, "", "a/b", "a\\b", "..", "x..y"):
        with pytest.raises(ValueError) as exc:
            _plan(repo, [str(outside)], request_id=bad)
        assert _refusal(exc) == "stage_request_id_invalid"
    assert not (repo / ".scratch").exists()


def test_root_directory_name_is_sanitised_and_indexed(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    first = _dir_with(tmp_path / "one", {"x": "1"})
    odd = _dir_with(tmp_path / ".hid den[1]", {"y": "2"})
    seed, _owner = _plan(repo, [str(first), str(odd)])
    assert seed == [f"{STAGE}/0-one/x", f"{STAGE}/1-hid_den_1_/y"]


def test_caps_count_inside_and_outside_roots_together_and_refuse_before_copying(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"data/a": "1" * 10, "data/b": "2" * 10})
    outside = _dir_with(tmp_path / "outside", {"c": "3" * 10, "d": "4" * 10})
    roots = [str(repo / "data"), str(outside)]

    with pytest.raises(ValueError) as exc:
        read_root_seed_paths(roots, repo_root=repo, request_id=REQUEST_ID, max_files=3)
    assert _refusal(exc) == "file_limit"
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths(roots, repo_root=repo, request_id=REQUEST_ID, max_bytes=39)
    assert _refusal(exc) == "byte_limit"
    assert not _stage_dir(repo).exists()

    assert len(
        read_root_seed_paths(
            roots, repo_root=repo, request_id=REQUEST_ID, max_files=4, max_bytes=40
        )
    ) == 4
    assert _stage_dir(repo).is_dir()


def test_forbidden_component_and_glob_character_beneath_an_outside_root_refuse(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    git = _dir_with(tmp_path / "git_root", {"ok": "1", ".git/config": "secret"})
    glob = _dir_with(tmp_path / "glob_root", {"ok": "1", "a[1].txt": "2"})
    with pytest.raises(ValueError) as exc:
        _plan(repo, [str(git)])
    assert _refusal(exc) == "forbidden_component"
    with pytest.raises(ValueError) as exc:
        _plan(repo, [str(glob)])
    assert _refusal(exc) == "glob_character_in_path"
    assert not (repo / ".scratch").exists()


def test_link_beneath_an_outside_root_refuses_and_leaves_no_stage(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", {"ok": "1"})
    elsewhere = _dir_with(tmp_path / "elsewhere", {"b": "2"})
    try:
        os.symlink(elsewhere, outside / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted here")
    with pytest.raises(ValueError) as exc:
        _plan(repo, [str(outside)])
    assert _refusal(exc) == "link_beneath_root"
    assert not (repo / ".scratch").exists()


def test_the_repository_root_still_refuses_as_outside_repository(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    with pytest.raises(ValueError) as exc:
        _plan(repo, [str(repo)])
    assert _refusal(exc) == "outside_repository"
    assert not (repo / ".scratch").exists()


@pytest.mark.parametrize("backend", ["landlock", "bubblewrap", "none", ""])
def test_other_backends_stay_a_no_op(tmp_path, backend):
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    assert plan_read_root_seed(
        backend,
        [str(outside)],
        repo_root=tmp_path / "repo",
        owner_prompt="keep",
        owner_prompt_cap=1,
        request_id=REQUEST_ID,
    ) == ([], "keep")
    assert not (tmp_path / "repo").exists()


def test_a_copy_failure_deletes_the_partial_stage_and_refuses_as_unreadable(
    tmp_path, monkeypatch
):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    real_copy = shutil.copyfile
    calls: list[str] = []

    def flaky(source, destination, **kwargs):
        calls.append(str(source))
        if len(calls) == 2:
            raise PermissionError("denied")
        return real_copy(source, destination, **kwargs)

    monkeypatch.setattr(card_read_roots.shutil, "copyfile", flaky)
    with pytest.raises(ValueError) as exc:
        _plan(repo, [str(outside)])
    assert _refusal(exc) == "unreadable"
    assert len(calls) == 2
    assert not _stage_dir(repo).exists()


def test_a_refusal_after_the_copy_deletes_the_stage(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    with pytest.raises(ValueError) as exc:
        _plan(repo, [str(outside)], owner_prompt_cap=40)
    assert _refusal(exc) == "owner_prompt_limit"
    assert not _stage_dir(repo).exists()


def test_stage_guard_deletes_on_an_error_and_keeps_the_error(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    seed, _owner = _plan(repo, [str(outside)])
    assert card_read_roots.read_root_seed_is_staged(seed, REQUEST_ID)
    assert not card_read_roots.read_root_seed_is_staged(["data/a"], REQUEST_ID)
    with pytest.raises(RuntimeError, match="refused later"):
        with card_read_roots.read_root_stage_guard(repo, REQUEST_ID, active=True):
            raise RuntimeError("refused later")
    assert not _stage_dir(repo).exists()


def test_delete_helper_removes_only_the_request_stage(tmp_path):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    mine = _dir_with(_stage_dir(repo), {"0-x/f": "1"})
    sibling = _dir_with(_stage_dir(repo, "req-other"), {"0-x/f": "2"})
    remove_read_root_stage(repo, REQUEST_ID)
    remove_read_root_stage(repo, REQUEST_ID)  # already gone: a no-op
    assert not mine.exists()
    assert (sibling / "0-x" / "f").is_file()
    assert (repo / "a.txt").is_file()


@pytest.mark.parametrize("bad", ["", ".", "..", "../repo", "a/b", "a\\b", "x..y", ".hidden"])
def test_delete_helper_refuses_a_request_id_that_is_not_a_plain_token(tmp_path, bad):
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    _dir_with(_stage_dir(repo), {"f": "1"})
    with pytest.raises(ValueError, match="read_root_stage_invalid_request_id"):
        remove_read_root_stage(repo, bad)
    assert (_stage_dir(repo) / "f").is_file()
    assert (repo / "a.txt").is_file()


# --- the production launch path (process_launcher_launch_isolated) -----------
# The fake manager and seam patches are the NF-2026-00452 AppContainer harness.
import aiworkhub.launch_preflight as launch_preflight  # noqa: E402
import aiworkhub.process_launcher as process_launcher  # noqa: E402
import aiworkhub.process_launcher_launch_isolated as launch_module  # noqa: E402
from test_process_launcher_appcontainer_spec import (  # noqa: E402
    CANONICAL_REPO_ID,
    _FakeManager,
    _patch_launch_seams,
)


class _RootsManager(_FakeManager):
    def __init__(self, tmp_path: Path, *, repo: Path, card: dict) -> None:
        super().__init__(tmp_path, repo=str(repo))
        self._card = card

    def _preflight_card(self, task_id, runner, topic, adapter_id, **_kwargs):
        return dict(self._card)

    def _admission_deferral(self, *_args):
        return None  # a refusal is reported, never queued


def _staged_children(repo: Path) -> list[str]:
    parent = repo / ".scratch" / "read_roots"
    return sorted(path.name for path in parent.iterdir()) if parent.is_dir() else []


def _launch(monkeypatch, tmp_path, *, binding=None, create=None):
    """Drive the real ``launch_isolated`` on AppContainer with one outside root.

    ``create(original, repo, request_id, card, adapter_id)`` replaces the
    harness's fake ``create_workspace``.
    """
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    outside = _dir_with(tmp_path / "outside", OUTSIDE_FILES)
    _patch_launch_seams(
        monkeypatch,
        tmp_path,
        sandbox_backend=SEEDED_READ_ROOT_BACKEND,
        canonical_repo_id=CANONICAL_REPO_ID,
    )
    monkeypatch.setattr(process_launcher, "write_json_0600", lambda *_a: None)
    # Create-time validation is NF-2026-01857's tested surface; where pytest's
    # tmp dir sits inside another git repository it would refuse this root.
    monkeypatch.setattr(
        card_read_roots, "validate_read_roots", lambda raw, *, repo_root: list(raw)
    )
    if create is not None:
        harness_create = process_launcher.create_workspace
        monkeypatch.setattr(
            process_launcher,
            "create_workspace",
            lambda *args: create(harness_create, *args),
        )
    manager = _RootsManager(tmp_path, repo=repo, card={"read_roots": [str(outside)]})
    try:
        outcome = launch_module.launch_isolated(
            manager,
            task_id="task-1",
            runner="runner-1",
            topic="topic-1",
            adapter_id="claude_cli",
            model=None,
            owner_prompt="do the thing",
            timeout_seconds=60,
            quality_review_binding=binding,
        )
    except Exception as exc:  # noqa: BLE001 -- the error itself is the outcome
        outcome = exc
    return repo, outcome


def test_launch_deletes_the_stage_after_create_workspace_returned(monkeypatch, tmp_path):
    seen: dict = {}

    def create(original, repo, request_id, card, adapter_id):
        seen.update(
            request_id=request_id,
            stage_existed=_stage_dir(Path(repo), request_id).is_dir(),
            seed=list(card[READ_ROOT_SEED_KEY]),
        )
        return original(repo, request_id, card, adapter_id)

    repo, outcome = _launch(monkeypatch, tmp_path, create=create)

    assert seen, repr(outcome)
    assert seen["stage_existed"], outcome
    prefix = f".scratch/read_roots/{seen['request_id']}/0-outside/"
    assert seen["seed"] == [f"{prefix}input.md", f"{prefix}sub/data.json"]
    assert _staged_children(repo) == []


def test_launch_deletes_the_stage_when_create_workspace_raises(monkeypatch, tmp_path):
    seen: dict = {}

    def create(_original, repo, request_id, _card, _adapter_id):
        seen["stage_existed"] = _stage_dir(Path(repo), request_id).is_dir()
        raise RuntimeError("boom-create")

    repo, outcome = _launch(monkeypatch, tmp_path, create=create)

    assert seen["stage_existed"]
    assert "boom-create" in repr(outcome)
    assert _staged_children(repo) == []


def test_launch_deletes_the_stage_when_a_later_refusal_precedes_create_workspace(
    monkeypatch, tmp_path
):
    seen: dict = {}

    def refuse(repo, card, exc_type):
        seen["staged"] = _staged_children(Path(repo))
        raise exc_type("nf03164_preflight_refused")

    monkeypatch.setattr(launch_preflight, "refuse_unwinnable_launch", refuse)
    repo, outcome = _launch(monkeypatch, tmp_path)

    assert len(seen["staged"]) == 1, outcome
    assert "nf03164_preflight_refused" in repr(outcome)
    assert _staged_children(repo) == []


def test_reviewer_launch_with_seeded_roots_is_refused_before_anything_is_copied(
    monkeypatch, tmp_path
):
    repo, outcome = _launch(monkeypatch, tmp_path, binding={"lens": "x"})
    assert "quality_review_unsupported" in repr(outcome)
    assert not (repo / ".scratch").exists()


# NF-2026-03178: AppContainer roots are worktree copies, so the supervisor spec
# carries no host path (the supervisor would ACL it for the shared worker SID).
@pytest.mark.parametrize(
    ("backend", "platform_name", "inside", "expect_roots"),
    [
        (SEEDED_READ_ROOT_BACKEND, "win32", False, False),
        (SEEDED_READ_ROOT_BACKEND, "win32", True, False),
        ("landlock", "linux", False, True),
        ("landlock", "linux", True, True),
    ],
)
def test_supervisor_spec_read_roots_only_off_the_seeded_backend(
    monkeypatch, tmp_path, backend, platform_name, inside, expect_roots
):
    import sys

    from aiworkhub import linux_read_roots

    from test_process_launcher_appcontainer_spec import _supervisor_specs

    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    root = _dir_with(
        repo / "ignored" if inside else tmp_path / "outside", OUTSIDE_FILES
    )
    monkeypatch.setattr(sys, "platform", platform_name)
    _patch_launch_seams(
        monkeypatch,
        tmp_path,
        sandbox_backend=backend,
        canonical_repo_id=CANONICAL_REPO_ID,
    )
    writes: list[tuple[object, dict]] = []
    monkeypatch.setattr(
        process_launcher, "write_json_0600", lambda path, payload: writes.append((path, payload))
    )
    monkeypatch.setattr(
        card_read_roots, "validate_read_roots", lambda raw, *, repo_root: list(raw)
    )
    if backend != SEEDED_READ_ROOT_BACKEND:
        # The Landlock read layer is NF-2026-02238's surface, not this spec's.
        monkeypatch.setattr(
            linux_read_roots, "check_read_allowlist", lambda *_a, **_k: "enforced"
        )
        monkeypatch.setattr(
            linux_read_roots,
            "prepare_launch_visibility",
            lambda **kwargs: (kwargs["worker_argv"], {}, {}),
        )
    manager = _RootsManager(tmp_path, repo=repo, card={"read_roots": [str(root)]})
    outcome = launch_module.launch_isolated(
        manager,
        task_id="task-1",
        runner="runner-1",
        topic="topic-1",
        adapter_id="claude_cli",
        model=None,
        owner_prompt="do the thing",
        timeout_seconds=60,
    )
    assert outcome["ok"] is True, outcome
    spec = _supervisor_specs(writes)[0]
    assert ("read_roots" in spec) is expect_roots
    if expect_roots:
        assert spec["read_roots"] == [str(root)]
