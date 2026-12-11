"""NF-2026-02618: the sparse fill applies the snapshot's own .gitattributes.

With ``core.autocrlf=true`` git turns an LF blob into CRLF on checkout unless a
``.gitattributes`` rule says ``eol=lf``. The sparse validation tree has no
``.gitattributes`` on disk, so the fill must stage the snapshot's attribute
files (root and nested) into its private index; a path with no rule keeps the
autocrlf behaviour. The attribute files themselves are not written out unless
they are ordinary missing entries.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from aiworkhub import quality_evidence

_GIT = shutil.which("git")
requires_git = pytest.mark.skipif(_GIT is None, reason="git executable unavailable")

ROOT_ATTRIBUTES = b"*.js text eol=lf\n"
NESTED_ATTRIBUTES = b"*.cfg text eol=lf\n"
LF_BODY = b"first\nsecond\n"
CRLF_BODY = b"first\r\nsecond\r\n"

EOL_LF_FILES = ("src/web/app.js", "src/web/nested/conf.cfg")
NO_ATTRIBUTE_FILE = "src/web/notes.txt"


def _git(root: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_")}
    completed = subprocess.run(
        [str(_GIT), "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.test",
         *args],
        check=False, capture_output=True, stdin=subprocess.DEVNULL, timeout=60, env=env,
    )
    assert completed.returncode == 0, (args, completed.stderr.decode("utf-8", "replace"))


def _write(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _canonical(tmp_path: Path) -> Path:
    """A committed repo on autocrlf=true whose attributes force LF for some files."""

    canonical = tmp_path / "canonical"
    canonical.mkdir()
    _git(canonical, "init", "-q")
    _git(canonical, "config", "core.autocrlf", "true")
    _write(canonical, ".gitattributes", ROOT_ATTRIBUTES)
    _write(canonical, "src/web/nested/.gitattributes", NESTED_ATTRIBUTES)
    for relative in (*EOL_LF_FILES, NO_ATTRIBUTE_FILE):
        _write(canonical, relative, LF_BODY)
    _git(canonical, "add", "--", ".gitattributes", "src")
    _git(canonical, "commit", "-q", "-m", "snapshot")
    return canonical


def _require_native_git(request: pytest.FixtureRequest) -> None:
    """Apply the repo's native-git probe when the suite provides it.

    Only the real-git test needs it; the git-free tests below must run in every
    lane, so the probe is requested on demand instead of module-wide.
    """

    try:
        request.getfixturevalue("native_git_cwd_or_skip")
    except pytest.FixtureLookupError:
        pytest.skip("native-git probe fixture unavailable in this lane")


@requires_git
def test_fill_applies_snapshot_eol_attributes_and_keeps_autocrlf_elsewhere(
    tmp_path: Path, request: pytest.FixtureRequest,
) -> None:
    _require_native_git(request)
    canonical = _canonical(tmp_path)
    union = tmp_path / "union"
    union.mkdir()

    result = quality_evidence._fill_sparse_toolchain_inputs(union, canonical, [])

    assert not result.error, result.error
    for relative in EOL_LF_FILES:
        assert relative in result.filled
        # eol=lf from the snapshot's root / nested .gitattributes wins.
        assert (union / relative).read_bytes() == LF_BODY, relative
    # No attribute: today's autocrlf behaviour is unchanged.
    assert (union / NO_ATTRIBUTE_FILE).read_bytes() == CRLF_BODY
    # The root attribute file is staged for conversion only, never written.
    assert not (union / ".gitattributes").exists()
    assert ".gitattributes" not in result.filled


# --- git-free tests: these run inside the sandbox validation lane -------------

OID_ROOT_ATTR = "a" * 40
OID_NESTED_ATTR = "b" * 40
OID_APP = "c" * 40
OID_CONFLICT_ATTR = "d" * 40
OID_CONFLICT_ENTRY = "e" * 40
OID_NOTES = "f" * 40


class _GitRecorder:
    """Stand-in for ``_sparse_fill_git``: records calls, fakes checkout-index."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(self, git_root, args, *, label="git_ls_files", stdin_bytes=None,
                 extra_env=None):
        args = tuple(args)
        self.calls.append({
            "args": args, "label": label, "stdin": stdin_bytes,
            "env": dict(extra_env or {}), "git_root": git_root,
        })
        if args[0] == "checkout-index":
            prefix = next(a for a in args if a.startswith("--prefix=")).split("=", 1)[1]
            for name in (stdin_bytes or b"").split(b"\0"):
                if not name:
                    continue
                target = Path(prefix + name.decode("utf-8"))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"blob:" + name)
        return subprocess.CompletedProcess(list(args), 0, b"", b""), ""

    def by_command(self, command: str) -> dict[str, object]:
        matches = [call for call in self.calls if call["args"][0] == command]
        assert len(matches) == 1, (command, [c["args"] for c in self.calls])
        return matches[0]


@pytest.fixture
def scratch_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Request-scoped scratch under tmp_path so no real runtime temp is touched."""

    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    state = {"count": 0}

    def short_temp_dir(repo, request_id=None):
        state["count"] += 1
        directory = scratch_root / f"s{state['count']}"
        directory.mkdir()
        return directory

    def dispose_request_temp(path, repo=None):
        shutil.rmtree(path, ignore_errors=True)

    monkeypatch.setattr(quality_evidence.runtime_temp, "short_temp_dir", short_temp_dir)
    monkeypatch.setattr(
        quality_evidence.runtime_temp, "dispose_request_temp", dispose_request_temp
    )
    return scratch_root


def test_checkout_stages_attribute_entries_but_writes_only_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_in_tmp: Path
) -> None:
    recorder = _GitRecorder()
    monkeypatch.setattr(quality_evidence, "_sparse_fill_git", recorder)
    git_root = tmp_path / "git-root"
    git_root.mkdir()
    entries = [
        ("src/web/app.js", OID_APP, False),
        ("conflict.txt", OID_CONFLICT_ENTRY, True),
    ]
    attribute_entries = [
        (".gitattributes", OID_ROOT_ATTR, False),
        ("sub/.gitattributes", OID_NESTED_ATTR, False),
        ("conflict.txt", OID_CONFLICT_ATTR, False),
    ]

    blobs, error = quality_evidence._checkout_sparse_blobs(
        git_root, tmp_path, entries, attribute_entries=attribute_entries,
    )

    assert error == ""
    # Only the wanted entries come back; attribute files are staging-only.
    assert sorted(blobs) == ["conflict.txt", "src/web/app.js"]
    assert blobs["src/web/app.js"] == b"blob:src/web/app.js"

    update = recorder.by_command("update-index")
    assert update["args"] == ("update-index", "-z", "--index-info")
    staged = [
        record.decode("utf-8") for record in update["stdin"].split(b"\0") if record
    ]
    # Every entry plus both attribute files, sorted by path; an entry wins
    # over an attribute entry on the same path.
    assert staged == [
        f"100644 {OID_ROOT_ATTR}\t.gitattributes",
        f"100755 {OID_CONFLICT_ENTRY}\tconflict.txt",
        f"100644 {OID_APP}\tsrc/web/app.js",
        f"100644 {OID_NESTED_ATTR}\tsub/.gitattributes",
    ]

    checkout = recorder.by_command("checkout-index")
    written = [name.decode("utf-8") for name in checkout["stdin"].split(b"\0") if name]
    assert written == ["src/web/app.js", "conflict.txt"]
    assert not any(name.endswith(".gitattributes") for name in written)
    # Both steps share one private index.
    assert update["env"]["GIT_INDEX_FILE"] == checkout["env"]["GIT_INDEX_FILE"]


def test_checkout_without_attribute_entries_stages_only_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_in_tmp: Path
) -> None:
    recorder = _GitRecorder()
    monkeypatch.setattr(quality_evidence, "_sparse_fill_git", recorder)

    blobs, error = quality_evidence._checkout_sparse_blobs(
        tmp_path, tmp_path, [(NO_ATTRIBUTE_FILE, OID_NOTES, False)],
    )

    assert error == ""
    assert list(blobs) == [NO_ATTRIBUTE_FILE]
    staged = recorder.by_command("update-index")["stdin"].split(b"\0")
    assert [record for record in staged if record] == [
        f"100644 {OID_NOTES}\t{NO_ATTRIBUTE_FILE}".encode("utf-8")
    ]


class _ListingRecorder:
    def __init__(self, attribute_error: str = "") -> None:
        self.calls: list[dict[str, object]] = []
        self.attribute_error = attribute_error

    def __call__(self, source, git_root, oid, *, paths=("docs",), basename=""):
        self.calls.append(
            {"source": source, "git_root": git_root, "oid": oid,
             "paths": tuple(paths), "basename": basename}
        )
        if basename == ".gitattributes":
            if self.attribute_error:
                return (), "", self.attribute_error
            return (
                ((".gitattributes", OID_ROOT_ATTR, False),
                 ("sub/.gitattributes", OID_NESTED_ATTR, False)),
                "attr-digest", "",
            )
        return ((("src/web/app.js", OID_APP, False),), "entry-digest", "")


def _patch_snapshot_probes(
    monkeypatch: pytest.MonkeyPatch, head_oid: str, listing: _ListingRecorder
) -> None:
    monkeypatch.setattr(quality_evidence, "_sparse_is_own_toplevel", lambda _root: (False, ""))
    monkeypatch.setattr(quality_evidence, "_sparse_head_oid", lambda _root: (head_oid, ""))
    monkeypatch.setattr(quality_evidence, "_sparse_snapshot_listing", listing)


def test_snapshot_lists_gitattributes_of_same_oid_and_passes_to_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = _ListingRecorder()
    head = "1" * 40
    _patch_snapshot_probes(monkeypatch, head, listing)
    validation = tmp_path / "validation"
    toolchain = tmp_path / "toolchain"
    validation.mkdir()
    toolchain.mkdir()

    snapshot, error = quality_evidence._resolve_sparse_snapshot(
        validation, toolchain, with_entries=True
    )

    assert error == ""
    assert snapshot is not None
    assert len(listing.calls) == 2
    attribute_call = listing.calls[1]
    assert attribute_call["basename"] == ".gitattributes"
    assert attribute_call["paths"] == ()
    assert attribute_call["oid"] == head == listing.calls[0]["oid"]
    assert attribute_call["source"] == listing.calls[0]["source"]
    assert snapshot.attribute_entries == (
        (".gitattributes", OID_ROOT_ATTR, False),
        ("sub/.gitattributes", OID_NESTED_ATTR, False),
    )

    seen: dict[str, object] = {}

    def fake_checkout(git_root, temp_repo, entries, *, attribute_entries=()):
        seen["entries"] = list(entries)
        seen["attribute_entries"] = list(attribute_entries)
        return {relative: b"x" for relative, _oid, _exe in entries}, ""

    monkeypatch.setattr(quality_evidence, "_checkout_sparse_blobs", fake_checkout)
    fill_root = tmp_path / "fill"
    fill_root.mkdir()
    result = quality_evidence._fill_sparse_snapshot(fill_root, snapshot, set(), toolchain)

    assert seen["attribute_entries"] == list(snapshot.attribute_entries)
    assert seen["entries"] == [("src/web/app.js", OID_APP, False)]
    assert result.filled == ("src/web/app.js",)
    assert not (fill_root / ".gitattributes").exists()


def test_snapshot_toolchain_index_lists_attributes_with_empty_oid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = _ListingRecorder()
    _patch_snapshot_probes(monkeypatch, "", listing)
    validation = tmp_path / "validation"
    toolchain = tmp_path / "toolchain"
    validation.mkdir()
    toolchain.mkdir()

    snapshot, error = quality_evidence._resolve_sparse_snapshot(
        validation, toolchain, with_entries=True
    )

    assert error == ""
    assert snapshot is not None
    attribute_call = listing.calls[-1]
    assert attribute_call["basename"] == ".gitattributes"
    assert attribute_call["paths"] == ()
    assert attribute_call["oid"] == ""
    assert snapshot.attribute_entries


def test_snapshot_fails_closed_when_attribute_listing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = _ListingRecorder(attribute_error="git_ls_files_failed:returncode=128")
    _patch_snapshot_probes(monkeypatch, "2" * 40, listing)
    validation = tmp_path / "validation"
    toolchain = tmp_path / "toolchain"
    validation.mkdir()
    toolchain.mkdir()

    snapshot, error = quality_evidence._resolve_sparse_snapshot(
        validation, toolchain, with_entries=True
    )

    assert snapshot is None
    assert error == "git_ls_files_failed:returncode=128"

    result = quality_evidence._fill_sparse_toolchain_inputs(validation, toolchain, [])
    assert result.error == "git_ls_files_failed:returncode=128"
    assert not result.filled
