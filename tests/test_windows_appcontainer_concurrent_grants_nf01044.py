"""NF-2026-01044: git getcwd fails in the validation lane -- grant invariants.

Hypothesis first examined: two launches of ONE container SID (parallel lanes
of one request) share ancestors, and A's teardown strips the traverse / modify
ACE B still needs.  Of the three candidates -- a shared SID, a DACL snapshot
restore, a revoke of an ACE B still needs -- the manager measured the loss on
the host and DISPROVED all of them as the cause, so the per-SID refcount that
was tried has been reverted.  What stays proven here: revoke re-reads the
CURRENT DACL and removes only this SID's explicit ACEs (a stale one included);
nothing is ever restored from a snapshot and no other SID is ever touched.

Measured root cause: a regression from NF-2026-01023 (0.13.18, "AIWorkHub
never defines a virtual (Z:) drive").  The lane used to run on the short
``Z:\\`` alias; it now runs on the real deep path
``<repo>\\.aiworkhub\\runtime\\worktrees\\union2_<h>_<s>\\home\\
vx_<s>\\b\\popen-gwN\\<test>0\\<x>``.  git's mingw getcwd calls
GetLongPathNameW, which lists the PARENT of every 8.3-shaped component; its
fallback, GetFinalPathNameByHandleW, does not work inside an AppContainer
(sitecustomize brokers it for Python only, git is native).  The exact failing
pattern: git's cwd is ``tmp_path/<name of 8 chars or fewer>``.  The same
regression put ``tmp_path`` inside the real worktrees root, which is why
:func:`test_windows_appcontainer._hermetic_sandbox_root` now exists.  The live
reproduction is ``test_windows_appcontainer_git_getcwd_live_nf01044``.

These tests drive the real ctypes grant/revoke layer
(``_CtypesWin32Api.grant_path_access`` / ``revoke_path_access``) against a
DACL-modelling advapi32 double built on the recording double of
``test_windows_appcontainer_ancestor_dacl_write``, with the process/job side
from ``test_windows_appcontainer.FakeWin32Api``.
"""

from __future__ import annotations

import ctypes
import os
import struct
import zlib

from aiworkhub.windows_appcontainer import _Identity, launch_appcontainer, request_scoped_grants
from test_windows_appcontainer import (  # noqa: F401  (autouse fixture)
    FakeWin32Api,
    _hermetic_sandbox_root,
    _sandbox,
    make_request,
)
from test_windows_appcontainer_ancestor_dacl_write import RecordingSecurityLib, _api

_GRANT, _REVOKE = 1, 4
_TRAVERSE = 0x000200A0
_REQUEST_TRAVERSE = _TRAVERSE | 0x00100001  # + list/synchronize (NF-2026-01027)
_MODIFY = 0x001301BF
_INHERIT = 0x3
# Another principal's ACE on every path: no revoke may ever touch it.
_FOREIGN_SID = bytes([1, 1, 0, 0, 0, 0, 0, 5]) + struct.pack("<I", 18)
_FOREIGN_ACE = (_FOREIGN_SID, 0x001F01FF, 0)


def _sid_length(address: int) -> int:
    return 8 + 4 * ctypes.string_at(address, 2)[1]


class DaclModelLib(RecordingSecurityLib):
    """advapi32 double that keeps one real ACE list per path.

    ``SetEntriesInAclW`` merges like the real API for one trustee:
    ``GRANT_ACCESS`` ORs the rights into the SID's ACE with the same
    inheritance (or appends one), ``REVOKE_ACCESS`` drops EVERY explicit ACE
    of that SID.  Both writers (propagating and object-only) store the merged
    list on the path.
    """

    def __init__(self) -> None:
        super().__init__()
        self.paths: dict[str, tuple[tuple[bytes, int, int], ...]] = {}
        self._acls: dict[int, tuple[tuple[bytes, int, int], ...]] = {}
        self._next = 1000

    def _handle(self, aces):
        self._next += 1
        self._acls[self._next] = tuple(aces)
        return self._next

    def aces(self, path) -> tuple[tuple[bytes, int, int], ...]:
        return self.paths.get(os.path.normcase(str(path)), ())

    def seed(self, path, *aces) -> None:
        self.paths[os.path.normcase(str(path))] = tuple(aces)

    def GetLengthSid(self, sid):
        return _sid_length(sid)

    def GetNamedSecurityInfoW(self, path, obj, info, owner, group, dacl, sacl, sd):
        sd._obj.value = 111
        dacl._obj.value = self._handle(self.aces(path))
        return 0

    def SetEntriesInAclW(self, count, entry, old_acl, new_acl):
        e = entry._obj
        sid = ctypes.string_at(e.Trustee.ptstrName, _sid_length(e.Trustee.ptstrName))
        aces = list(self._acls[old_acl.value])
        if e.grfAccessMode == _REVOKE:
            aces = [ace for ace in aces if ace[0] != sid]
        else:
            assert e.grfAccessMode == _GRANT
            for index, (owner, mask, inherit) in enumerate(aces):
                if owner == sid and inherit == e.grfInheritance:
                    aces[index] = (owner, mask | e.grfAccessPermissions, inherit)
                    break
            else:
                aces.append((sid, e.grfAccessPermissions, e.grfInheritance))
        new_acl._obj.value = self._handle(aces)
        return 0

    def SetNamedSecurityInfoW(self, path, obj, info, owner, group, dacl, sacl):
        super().SetNamedSecurityInfoW(path, obj, info, owner, group, dacl, sacl)
        self.paths[os.path.normcase(path)] = self._acls[getattr(dacl, "value", dacl)]
        return 0

    def SetFileSecurityW(self, path, info, descriptor):
        super().SetFileSecurityW(path, info, descriptor)
        self.paths[os.path.normcase(path)] = self._acls[descriptor._obj.Dacl]
        return 1


class SharedSidApi(FakeWin32Api):
    """Process/job side faked; the grant/revoke side is the real ctypes layer.

    ``derive_identity`` returns the same SID for the same container name, as
    ``DeriveAppContainerSidFromAppContainerName`` does.
    """

    def __init__(self, lib: DaclModelLib, monkeypatch) -> None:
        super().__init__()
        self.lib = lib
        self.real = _api(lib, monkeypatch)
        monkeypatch.setattr(self.real, "_grant_already_satisfied", self._satisfied)
        self._buffers: dict[str, ctypes.Array] = {}

    def _satisfied(self, sid, path, mask, inherit):
        for owner, have, have_inherit in self.lib.aces(path):
            if owner == sid and have & mask == mask and have_inherit == inherit:
                return "container_sid"
        return ""

    def derive_identity(self, name, display_name, description):
        self._maybe_fail("derive_appcontainer_sid")
        rid = zlib.crc32(name.encode())
        sid = bytes([1, 2, 0, 0, 0, 0, 0, 15]) + struct.pack("<II", 2, rid)
        buffer = self._buffers.setdefault(name, ctypes.create_string_buffer(sid, len(sid)))
        self.identity = _Identity(
            name, display_name, f"S-1-15-2-2-{rid}", ctypes.addressof(buffer), False
        )
        return self.identity

    def grant_path_access(self, identity, path, access, *, persistent=False):
        self.events.append(f"grant:{access}:{path}")
        return self.real.grant_path_access(identity, path, access, persistent=persistent)

    def revoke_path_access(self, grant):
        self.events.append(f"revoke:{grant.path}")
        self.real.revoke_path_access(grant)

    def sid(self) -> bytes:
        assert self.identity is not None
        return ctypes.string_at(self.identity.sid_token, 16)


def _layout(tmp_path):
    root, request = _sandbox(tmp_path)
    worktree = request / "worktree"
    paths = {"root": root, "request": request, "worktree": worktree, "tmp": request / "tmp"}
    for lane in ("a", "b"):
        paths[f"home_{lane}"] = request / f"home-{lane}"
        paths[f"tmp_{lane}"] = request / "tmp" / lane
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return paths


def _lane_request(paths, lane):
    env = {"HOME": str(paths[f"home_{lane}"]), "TMP": str(paths[f"tmp_{lane}"])}
    return make_request(
        filesystem_grants=request_scoped_grants(env, str(paths["worktree"])),
        working_directory=str(paths["worktree"]),
    )


def _own(lib, sid, path):
    return [(mask, inherit) for owner, mask, inherit in lib.aces(path) if owner == sid]


def _seeded(tmp_path, monkeypatch):
    paths = _layout(tmp_path)
    lib = DaclModelLib()
    for path in paths.values():
        lib.seed(path, _FOREIGN_ACE)
    return paths, lib, SharedSidApi(lib, monkeypatch)


def test_one_launch_grants_exact_sid_minimal_rights_and_revokes_only_its_own(
    tmp_path, monkeypatch
):
    """The invariants the disproved concurrency hypothesis was checked against."""
    paths, lib, api = _seeded(tmp_path, monkeypatch)

    launch = launch_appcontainer(_lane_request(paths, "a"), api=api)
    sid = api.sid()

    # Ancestors: exact SID, minimal, non-inheritable traverse (a request
    # directory inside the sandbox root also lists, NF-2026-01027).
    for name in ("request", "tmp"):
        assert _own(lib, sid, paths[name]) == [(_REQUEST_TRAVERSE, 0)], name
    assert _own(lib, sid, paths["root"]) == [(_TRAVERSE, 0)]
    # Its own worktree, HOME and temp: inheritable modify, nothing wider.
    for name in ("worktree", "home_a", "tmp_a"):
        assert _own(lib, sid, paths[name]) == [(_MODIFY, _INHERIT)], name

    launch.close()

    assert launch.grant_revoke_failures == []
    for name, path in paths.items():
        # The persistent sandbox-root traverse stays; every other ACE of this
        # SID is gone, and no other SID's ACE is ever removed.
        expected = [(_TRAVERSE, 0)] if name == "root" else []
        assert _own(lib, sid, path) == expected, name
        assert _FOREIGN_ACE in lib.aces(path)


def test_teardown_drops_a_stale_ace_of_its_own_sid_and_restores_no_snapshot(
    tmp_path, monkeypatch
):
    paths, lib, api = _seeded(tmp_path, monkeypatch)
    launch = launch_appcontainer(_lane_request(paths, "a"), api=api)
    sid = api.sid()
    # A stale ACE of this SID (a crashed launch) and a foreign ACE written
    # while the launch ran: a snapshot restore would drop the latter.
    late = (_FOREIGN_SID, 0x1, 0)
    lib.seed(paths["worktree"], *lib.aces(paths["worktree"]), (sid, 0x1, 0), late)

    launch.close()

    assert _own(lib, sid, paths["worktree"]) == []
    assert lib.aces(paths["worktree"]) == (_FOREIGN_ACE, late)
