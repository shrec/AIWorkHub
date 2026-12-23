"""NF-2026-00041: one AppContainer SID per launch, not per (repo, adapter).

The container SID used to be derived from ``(repo_id, worker_kind)`` alone,
so two concurrent workers of one repo and adapter ran under the same SID and
each could open the other's worktree, HOME and temp while both grants were
live.  Each launch now derives its own SID (``launch_scope``); persistent
install-root read grants go to one capability SID per (repo, kind) that every
launch carries, so they stay shared without an ACE per launch; a launch's own
profile -- and its SID's traverse ACE on the shared sandbox root -- go on
close, after its job; and the host-git no-live-writer gate reads every
protected directory beneath the worktree, each of which got its own grant.
"""

from __future__ import annotations

import os
import struct
from types import SimpleNamespace

import pytest

import aiworkhub.windows_appcontainer as wac
from aiworkhub.windows_appcontainer import (
    AppContainerError,
    AppContainerReason,
    ContainerGrant,
    launch_appcontainer,
    request_scoped_grants,
)
from test_windows_appcontainer import (  # noqa: F401  (autouse fixture)
    FakeWin32Api,
    _hermetic_sandbox_root,
    _sandbox,
    make_request,
)

# make_request's identity: one repo, one adapter, for every launch below.
REPO, KIND = "repo_57de971f", "claude_cli"
_FOREIGN = "S-1-5-18"  # another principal's ACE on every path


def _request_dirs(tmp_path, request_id):
    root, request = _sandbox(tmp_path, request_id)
    dirs = {name: request / name for name in ("worktree", "home", "tmp")}
    for path in dirs.values():
        path.mkdir()
    return root, request, dirs


def _lane(dirs, **overrides):
    env = {"HOME": str(dirs["home"]), "TMP": str(dirs["tmp"])}
    return make_request(
        filesystem_grants=request_scoped_grants(env, str(dirs["worktree"])),
        working_directory=str(dirs["worktree"]),
        **overrides,
    )


class _DaclModelApi(FakeWin32Api):
    """The fake boundary plus one ACE list per path, ``(sid, access)``.

    A grant appends an ACE naming exactly the identity it was given; a revoke
    removes every ACE of that SID on that path, as the real boundary does.
    """

    def __init__(self) -> None:
        super().__init__()
        self.acls: dict[str, list[tuple[str, str]]] = {}

    def seed(self, path, sid, access="full") -> None:
        self.acls.setdefault(os.path.normcase(str(path)), []).append((sid, access))

    def aces(self, path) -> list[tuple[str, str]]:
        return list(self.acls.get(os.path.normcase(str(path)), []))

    def grant_path_access(self, identity, path, access, *, persistent=False):
        applied = super().grant_path_access(identity, path, access, persistent=persistent)
        self.seed(path, identity.sid_string, access)
        if not persistent:
            applied.restore = (identity.sid_string, path)
        return applied

    def revoke_path_access(self, grant):
        if grant.restore is not None:
            sid, path = grant.restore
            key = os.path.normcase(str(path))
            self.acls[key] = [ace for ace in self.acls.get(key, []) if ace[0] != sid]
        super().revoke_path_access(grant)

    def can_open(self, token, path) -> bool:
        """The access check this model supports: an ACE on ``path`` names a
        SID in ``token`` (no ALL APPLICATION PACKAGES ACE is ever written)."""
        return any(sid in token for sid, _access in self.aces(path))


# ---------------------------------------------------------------------------
# The defect: two concurrent same-repo same-adapter launches
# ---------------------------------------------------------------------------


def test_two_concurrent_same_repo_same_adapter_workers_cannot_open_each_others_worktree(
    tmp_path,
):
    root, request_a, a = _request_dirs(tmp_path, "req-a")
    _root, request_b, b = _request_dirs(tmp_path, "req-b")
    api = _DaclModelApi()
    for path in (root, request_a, request_b, *a.values(), *b.values()):
        api.seed(path, _FOREIGN)

    launch_a = launch_appcontainer(_lane(a), api=api)
    launch_b = launch_appcontainer(_lane(b), api=api)
    sid_a, sid_b = launch_a.container_sid, launch_b.container_sid
    try:
        # Same repo_id, same worker_kind -- two SIDs, two profiles.
        assert sid_a != sid_b
        assert launch_a.container_name != launch_b.container_name
        for own_sid, own, other in ((sid_a, a, b), (sid_b, b, a)):
            for name in ("worktree", "home", "tmp"):
                assert (own_sid, "modify") in api.aces(own[name]), name
                assert api.can_open({own_sid}, own[name]), name
                # Both grants are live, yet nothing on the sibling's path
                # names this SID: it cannot open it.
                assert not api.can_open({own_sid}, other[name]), name
        assert not any(
            sid in (sid_a, sid_b) and access == "modify"
            for path in (root, request_a, request_b)
            for sid, access in api.aces(path)
        )

        # One closing never touches the other's grants.
        launch_a.close()
        for name in ("worktree", "home", "tmp"):
            assert (sid_b, "modify") in api.aces(b[name]), name
            assert not api.can_open({sid_a}, a[name]), name
            assert (_FOREIGN, "full") in api.aces(a[name])
    finally:
        launch_b.close()
        launch_a.close()


def test_install_root_grants_share_one_capability_while_each_launch_has_its_own_sid(
    tmp_path,
):
    provider, worktree = tmp_path / "provider", tmp_path / "worktree"
    provider.mkdir()
    worktree.mkdir()
    grants = [
        ContainerGrant(str(worktree), "modify"),
        ContainerGrant(str(provider), "read_execute", persistent=True),
    ]
    fake = FakeWin32Api()

    first = launch_appcontainer(make_request(filesystem_grants=grants), api=fake)
    first_caps = list(fake.security.native["caps"])
    second = launch_appcontainer(make_request(filesystem_grants=grants), api=fake)
    second_caps = list(fake.security.native["caps"])

    capability = wac.shared_capability_name(REPO, KIND)
    assert first.container_sid != second.container_sid
    assert fake.capability_names == [capability, capability]
    assert first.shared_capability == second.shared_capability == capability
    # The token carries the capability the install-root ACE names.
    assert first_caps == second_caps == [capability]
    modify = [sid for sid, path, access, _p in fake.grant_holders if access == "modify"]
    read = [sid for sid, path, access, _p in fake.grant_holders if path == str(provider)]
    assert modify == [first.container_sid, second.container_sid]
    assert all(sid.startswith("S-1-15-3-") for sid in read) and len(read) == 2
    assert not set(read) & {first.container_sid, second.container_sid}
    # The capability SID is released like any identity; nothing is revoked
    # from the shared install root.
    assert fake.capability_freed
    assert [grant.path for grant in first.grants] == [str(worktree)]


def test_a_launch_without_install_roots_carries_no_shared_capability(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    fake = FakeWin32Api()
    launch = launch_appcontainer(
        make_request(filesystem_grants=[ContainerGrant(str(worktree), "modify")]), api=fake
    )
    assert fake.capability_names == []
    assert fake.security.native["caps"] == []
    assert launch.shared_capability == ""
    assert launch.cleanup_evidence()["shared_capability"] == ""


def test_a_persistent_grant_never_gives_the_shared_capability_a_write_right(tmp_path):
    target = tmp_path / "install"
    target.mkdir()
    fake = FakeWin32Api()
    with pytest.raises(AppContainerError) as excinfo:
        launch_appcontainer(
            make_request(
                filesystem_grants=[ContainerGrant(str(target), "modify", persistent=True)]
            ),
            api=fake,
        )
    assert excinfo.value.reason is AppContainerReason.INVALID_REQUEST
    assert fake.capability_identity is None
    assert not [event for event in fake.events if event.startswith("grant:")]


# ---------------------------------------------------------------------------
# Identity derivation and the launch scope
# ---------------------------------------------------------------------------


def test_derive_container_identity_binds_the_launch_scope():
    one, two = wac.new_launch_scope(), wac.new_launch_scope()
    assert one != two
    name_one = wac.derive_container_identity(REPO, KIND, one)[0]
    name_two = wac.derive_container_identity(REPO, KIND, two)[0]
    unscoped = wac.derive_container_identity(REPO, KIND)[0]
    assert len({name_one, name_two, unscoped}) == 3
    assert wac.derive_container_identity(REPO, KIND, one)[0] == name_one
    for name in (name_one, name_two):
        assert name.startswith("aiworkhub.claude-cli.")
        assert len(name) <= 64
    assert "Launch-scoped" in wac.derive_container_identity(REPO, KIND, one)[2]
    # The capability is per (repo, kind), never a container moniker.
    capability = wac.shared_capability_name(REPO, KIND)
    assert capability == wac.shared_capability_name(REPO, KIND)
    assert capability != wac.shared_capability_name(REPO, "codex_cli")
    assert capability not in (name_one, name_two, unscoped)


def test_an_explicit_launch_scope_names_the_launch_sid_and_a_missing_one_is_fresh(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    scope = wac.new_launch_scope()
    grants = [ContainerGrant(str(worktree), "modify")]
    launch = launch_appcontainer(
        make_request(filesystem_grants=grants, launch_scope=scope), api=FakeWin32Api()
    )
    assert launch.container_name == wac.derive_container_identity(REPO, KIND, scope)[0]
    fresh = launch_appcontainer(make_request(filesystem_grants=grants), api=FakeWin32Api())
    assert fresh.container_name != launch.container_name
    assert fresh.container_name != wac.derive_container_identity(REPO, KIND)[0]


@pytest.mark.parametrize("scope", ["NOT-HEX-AT-ALL-0000", "abc", "A" * 32, "0" * 65])
def test_a_malformed_launch_scope_is_refused_before_any_win32_call(scope):
    fake = FakeWin32Api()
    with pytest.raises(AppContainerError) as excinfo:
        launch_appcontainer(make_request(launch_scope=scope), api=fake)
    assert excinfo.value.reason is AppContainerReason.INVALID_REQUEST
    assert fake.events == []


def test_container_sid_refuses_an_empty_scope():
    with pytest.raises(ValueError, match="launch_scope"):
        wac.container_sid(REPO, KIND, api=FakeWin32Api())


def test_container_sid_and_the_launch_agree_on_one_scope(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    scope = wac.new_launch_scope()
    names: list[str] = []

    class Recording(FakeWin32Api):
        def derive_identity(self, name, display_name, description):
            names.append(name)
            return super().derive_identity(name, display_name, description)

    wac.container_sid(REPO, KIND, launch_scope=scope, api=Recording())
    launch_appcontainer(
        make_request(
            filesystem_grants=[ContainerGrant(str(worktree), "modify")], launch_scope=scope
        ),
        api=Recording(),
    )
    assert len(names) == 2 and names[0] == names[1]


# ---------------------------------------------------------------------------
# Bounded profile cleanup
# ---------------------------------------------------------------------------


class _ReleasingApi(FakeWin32Api):
    """A boundary whose identities carry a profile release, as the real one's do."""

    release_result: list[tuple[str, int]] = []

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.released: list[tuple[str, ...]] = []

    def derive_identity(self, name, display_name, description):
        identity = super().derive_identity(name, display_name, description)
        identity.release = self._release
        return identity

    def _release(self, paths):
        self.events.append("release")
        self.released.append(tuple(paths))
        return list(self.release_result)


def _sandboxed_request(tmp_path):
    root, request = _sandbox(tmp_path)
    worktree = request / "worktree"
    worktree.mkdir()
    return root, make_request(
        filesystem_grants=request_scoped_grants({}, str(worktree)),
        working_directory=str(worktree),
    )


def test_close_deletes_the_launch_profile_once_after_the_job_and_every_revoke(tmp_path):
    root, request = _sandboxed_request(tmp_path)
    fake = _ReleasingApi()
    launch = launch_appcontainer(request, api=fake)
    assert fake.released == []

    launch.close()
    launch.close()

    assert len(fake.released) == 1
    # The SID's traverse of the shared sandbox root leaves with its profile.
    assert str(root) in fake.released[0]
    release = fake.events.index("release")
    assert fake.events.index("close_job") < release
    revokes = [i for i, event in enumerate(fake.events) if event.startswith("revoke:")]
    assert revokes and max(revokes) < release
    assert launch.grant_revoke_failures == []


def test_a_failed_profile_release_is_recorded_not_raised(tmp_path):
    _root, request = _sandboxed_request(tmp_path)
    fake = _ReleasingApi()
    fake.release_result = [("appcontainer_profile:x", 5)]
    launch = launch_appcontainer(request, api=fake)
    launch.close()
    assert ("appcontainer_profile:x", 5) in launch.grant_revoke_failures
    assert {"path": "appcontainer_profile:x", "win_error": 5} in launch.cleanup_evidence()[
        "grant_revoke_failures"
    ]


def test_a_failed_launch_deletes_its_profile_after_unwinding_every_grant(tmp_path):
    _root, request = _sandboxed_request(tmp_path)
    fake = _ReleasingApi(fail_at="create_process")
    with pytest.raises(AppContainerError):
        launch_appcontainer(request, api=fake)
    assert len(fake.released) == 1
    release = fake.events.index("release")
    revokes = [i for i, event in enumerate(fake.events) if event.startswith("revoke:")]
    assert revokes and max(revokes) < release


def test_the_supervisor_binds_pipe_deny_and_launch_to_one_scope_and_discards_it_on_failure(
    tmp_path, monkeypatch
):
    from aiworkhub import linux_read_roots, worker_supervisor

    seen: dict[str, object] = {}

    def _container_sid(repo_id, worker_kind, *, launch_scope):
        seen.setdefault("sid_scopes", []).append(launch_scope)
        return "S-1-15-2-1-2-3"

    def _launch(request):
        seen["request"] = request
        raise RuntimeError("stop before spawn")

    monkeypatch.setattr(worker_supervisor, "_worker_filesystem_grants", lambda *_a: [])
    monkeypatch.setattr(worker_supervisor, "_native_handle", lambda fd: fd)
    monkeypatch.setattr(worker_supervisor, "_native_worker_argv", lambda argv: list(argv))
    monkeypatch.setattr(linux_read_roots, "apply_appcontainer_deny", lambda *_a, **_k: [])
    monkeypatch.setattr(worker_supervisor.windows_appcontainer, "container_sid", _container_sid)
    monkeypatch.setattr(worker_supervisor.windows_appcontainer, "launch_appcontainer", _launch)
    monkeypatch.setattr(
        worker_supervisor.windows_appcontainer,
        "discard_launch_profile",
        lambda *args: seen.setdefault("discarded", args),
    )

    with pytest.raises(RuntimeError, match="stop before spawn"):
        worker_supervisor._launch_appcontainer_process(
            ["tool.exe"],
            str(tmp_path),
            {"repo_id": REPO, "worker_kind": KIND, "deny_read_paths": ["secret.txt"]},
        )

    (scope,) = seen["sid_scopes"]
    assert wac._LAUNCH_SCOPE.fullmatch(scope)
    assert seen["request"].launch_scope == scope
    assert seen["discarded"] == (REPO, KIND, scope)


# ---------------------------------------------------------------------------
# The no-live-writer gate reads protected descendants
# ---------------------------------------------------------------------------


def _sid(*subauthorities: int) -> bytes:
    return bytes([1, len(subauthorities), 0, 0, 0, 0, 0, 15]) + struct.pack(
        f"<{len(subauthorities)}I", *subauthorities
    )


@pytest.mark.skipif(os.name != "nt", reason="appcontainer_writers reads Windows DACLs")
def test_writers_gate_reads_every_protected_directory_beneath_the_worktree(
    tmp_path, monkeypatch
):
    worktree = tmp_path / "worktree"
    protected = worktree / "home" / "task_mcp_worker_runtime"
    plain = worktree / "src"
    protected.mkdir(parents=True)
    plain.mkdir()
    aces = {
        os.path.normcase(str(protected)): [
            SimpleNamespace(ace_type=0, mask=0x2, sid=_sid(2, 7)),
            SimpleNamespace(ace_type=0, mask=0x2, sid=_sid(3, 9)),  # a capability
            SimpleNamespace(ace_type=0, mask=0x1, sid=_sid(2, 8)),  # read only
        ],
    }
    read: list[str] = []

    def _snapshot(path):
        read.append(os.path.normcase(path))
        return SimpleNamespace(aces=aces.get(os.path.normcase(path), []))

    monkeypatch.setattr(wac, "snapshot_filesystem_acl", _snapshot)
    is_protected = lambda path: os.path.normcase(path) == os.path.normcase(str(protected))  # noqa: E731

    assert wac.appcontainer_writers(str(worktree), is_protected=is_protected) == [
        "S-1-15-2-7",
        "S-1-15-3-9",
    ]
    assert read == [os.path.normcase(str(worktree)), os.path.normcase(str(protected))]
    # Without the protected descendant there is nothing to report.
    aces.clear()
    assert wac.appcontainer_writers(str(worktree), is_protected=is_protected) == []


@pytest.mark.skipif(os.name != "nt", reason="appcontainer_writers reads Windows DACLs")
def test_writers_gate_refuses_past_the_walk_bound_instead_of_answering_empty(
    tmp_path, monkeypatch
):
    worktree = tmp_path / "worktree"
    (worktree / "a").mkdir(parents=True)
    (worktree / "b").mkdir()
    monkeypatch.setattr(wac, "_DESCENDANT_WALK_LIMIT", 1)
    monkeypatch.setattr(wac, "snapshot_filesystem_acl", lambda path: SimpleNamespace(aces=[]))
    with pytest.raises(OSError, match="more than 1 directories"):
        wac.appcontainer_writers(str(worktree), is_protected=lambda path: False)


def test_shared_sandbox_dacl_rewrite_is_serialized_across_handles(tmp_path):
    from aiworkhub import platform_io

    root = tmp_path / ".aiworkhub" / "runtime" / "worktrees"
    root.mkdir(parents=True)
    with wac._shared_dacl_lock(str(root)):
        fd = platform_io.open_lock_file(root.parent / "appcontainer_dacl.lock")
        try:
            with pytest.raises(OSError):
                platform_io.lock_fd(fd, blocking=False)
        finally:
            os.close(fd)
