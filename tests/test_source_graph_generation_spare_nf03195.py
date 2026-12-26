"""NF-2026-03195: the generation a publication retires seeds the next candidate.

Publishing keeps the retired generation as a spare.  The next staging file is
made from it by writing only the 64 KiB blocks that differ from live, so the
candidate is byte-identical to a full copy.  A spare that anyone else can
still see -- an open reader, a pin's second hard link, or live itself after a
failed publication -- is never written: that candidate is a full copy, and the
build receipt names the reason.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import random
import sqlite3
import sys
from pathlib import Path

import pytest

from aiworkhub import platform_io
from aiworkhub import source_graph as sg
from aiworkhub import source_graph_generation_spare as sgspare
from aiworkhub.repository_state import bootstrap_repository

BLOCK = sgspare.SPARE_BLOCK_BYTES
THRESHOLD = sg.SOURCE_GRAPH_STAGED_COMPACT_FREELIST_RATIO
RECEIPT_KEYS = {"source", "seconds", "bytes_total", "bytes_written", "fallback_reason"}
LIVE_LENGTH = 5 * BLOCK + 1000
IS_LINUX = sys.platform.startswith("linux")


def _new_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name=name)
    return root


def _write_modules(root: Path, count: int, *, start: int = 0) -> list[Path]:
    paths = []
    for index in range(start, start + count):
        path = root / f"module_{index:03d}.py"
        body = "".join(
            f"def symbol_{index}_{fn}(value):\n    return value + {fn}\n\n"
            for fn in range(40)
        )
        path.write_text(body, encoding="utf-8")
        paths.append(path)
    return paths


def _add_function(path: Path, name: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"def {name}(value):\n    return value\n")


def _two_generations(tmp_path: Path, modules: int = 8) -> tuple[Path, Path, list[Path]]:
    """Publish a full build and an incremental one: live plus its retired spare."""

    repo = _new_repo(tmp_path)
    paths = _write_modules(repo, modules)
    sg.build_index(repo, incremental=False)
    _add_function(paths[0], "second_generation_marker")
    sg.build_index(repo, incremental=True)
    return repo, sg.resolve_db_path(repo), paths


def _require_hard_links(directory: Path) -> None:
    probe = directory / "nf03195_link_probe"
    second_name = directory / "nf03195_link_probe_second_name"
    probe.write_bytes(b"probe")
    try:
        os.link(probe, second_name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"hard links unsupported here: {type(exc).__name__}: {exc}")
    finally:
        second_name.unlink(missing_ok=True)
        probe.unlink(missing_ok=True)


def _require_exclusive_open(directory: Path) -> None:
    probe = directory / "nf03195_exclusive_probe"
    probe.write_bytes(b"probe")
    try:
        descriptor = platform_io.open_exclusive(probe)
    except OSError as exc:
        pytest.skip(f"open_exclusive unsupported here: {type(exc).__name__}: {exc}")
    else:
        os.close(descriptor)
    finally:
        probe.unlink(missing_ok=True)


def _require_exclusive_spares(directory: Path) -> None:
    _require_hard_links(directory)
    _require_exclusive_open(directory)


def _staging_leftovers(canonical: Path) -> list[str]:
    prefix = sg._staging_prefix(canonical)
    return sorted(p.name for p in canonical.parent.iterdir() if p.name.startswith(prefix))


def _stored_staging(canonical: Path) -> dict:
    conn = sg.connect(canonical, read_only=True)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()
    finally:
        conn.close()
    return json.loads(row[0])["staging"]


def _mutate(generation: Path) -> None:
    conn = sqlite3.connect(str(generation))
    try:
        conn.execute("CREATE TABLE nf03195_mutation(value TEXT)")
        conn.execute("INSERT INTO nf03195_mutation VALUES('staging only')")
        conn.commit()
    finally:
        conn.close()


def _reader_view(conn: sqlite3.Connection) -> tuple:
    return (
        conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0],
        conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()[0],
    )


def _generation_files(directory: Path, live: bytes, spare: bytes) -> tuple[Path, Path, Path]:
    canonical = directory / "graph.sqlite3"
    canonical.write_bytes(live)
    spare_name = sgspare.spare_path(canonical)
    spare_name.write_bytes(spare)
    staging = canonical.with_name(f"{sg._staging_prefix(canonical)}nf03195")
    staging.write_bytes(b"")
    return canonical, spare_name, staging


def _shaped_spare(live: bytes, shape: str) -> bytes:
    spare = bytearray(live)
    if shape == "longer_one_block_changed":
        spare[2 * BLOCK + 10] ^= 0xFF
        spare += random.Random(2).randbytes(3 * BLOCK + 77)
    elif shape == "shorter_first_block_changed":
        del spare[2 * BLOCK + 500 :]
        spare[10] ^= 0xFF
    elif shape == "tail_changed":
        spare[-1] ^= 0xFF
    return bytes(spare)


# --- (a) the spare becomes the next candidate -------------------------------


def test_third_build_stages_from_the_spare_and_records_the_receipt(tmp_path):
    _require_exclusive_spares(tmp_path)
    repo = _new_repo(tmp_path)
    modules = _write_modules(repo, 64)
    first = sg.build_index(repo, incremental=False)
    canonical = sg.resolve_db_path(repo)
    _add_function(modules[0], "second_generation_marker")
    sg.build_index(repo, incremental=True)
    spare = sgspare.spare_path(canonical)
    assert spare.is_file()
    assert not os.path.samestat(spare.stat(), canonical.stat())
    _add_function(modules[1], "third_generation_marker")

    third = sg.build_index(repo, incremental=True)

    assert first.staging["source"] == "empty"
    staging = third.to_json()["staging"]
    assert set(staging) == RECEIPT_KEYS
    assert staging["source"] == "spare", staging
    assert staging["fallback_reason"] == ""
    # Only the blocks the second build changed are written.
    assert 0 < staging["bytes_written"] < staging["bytes_total"]
    assert _stored_staging(canonical) == staging
    assert sg.focus(repo, "second_generation_marker", budget=8)["matches"]
    assert sg.focus(repo, "third_generation_marker", budget=8)["matches"]
    assert not _staging_leftovers(canonical)


@pytest.mark.parametrize("shape", ["live_longer", "live_shorter"])
def test_spare_staging_is_byte_identical_to_live_and_leaves_live_untouched(tmp_path, shape):
    _require_exclusive_spares(tmp_path)
    repo = _new_repo(tmp_path)
    modules = _write_modules(repo, 40)
    sg.build_index(repo, incremental=False)
    canonical = sg.resolve_db_path(repo)
    if shape == "live_longer":
        _write_modules(repo, 16, start=40)
    else:
        # Deleting most modules bloats the candidate, which is compacted
        # before publication: live ends up shorter than the spare.
        for path in modules[2:]:
            path.unlink()
    sg.build_index(repo, incremental=True)
    spare = sgspare.spare_path(canonical)
    spare_size = spare.stat().st_size
    live_bytes = canonical.read_bytes()
    live_mtime = canonical.stat().st_mtime_ns
    if shape == "live_longer":
        assert len(live_bytes) > spare_size
    else:
        assert len(live_bytes) < spare_size
    assert sg._generation_freelist_ratio(canonical) < THRESHOLD

    receipt: dict = {}
    with sg._staged_generation(canonical, copy_existing=True, receipt=receipt) as staging:
        assert receipt["source"] == "spare", receipt
        assert receipt["fallback_reason"] == ""
        assert receipt["bytes_total"] == len(live_bytes)
        assert 0 < receipt["bytes_written"] <= receipt["bytes_total"]
        if shape == "live_longer":
            assert receipt["bytes_written"] < receipt["bytes_total"]
        assert staging.read_bytes() == live_bytes
        assert not spare.exists()
        assert canonical.read_bytes() == live_bytes
        assert canonical.stat().st_mtime_ns == live_mtime
    assert canonical.read_bytes() == live_bytes
    assert canonical.stat().st_mtime_ns == live_mtime
    assert not _staging_leftovers(canonical)


@pytest.mark.parametrize(
    ("shape", "written"),
    [
        ("identical", 0),
        ("longer_one_block_changed", BLOCK),
        # Block 0 differs, block 1 matches, block 2 is cut short, and blocks
        # 3-4 plus the tail are missing: every block but one is written.
        ("shorter_first_block_changed", 4 * BLOCK + 1000),
        ("tail_changed", 1000),
    ],
)
def test_adopt_spare_writes_only_the_blocks_that_differ(tmp_path, shape, written):
    _require_exclusive_open(tmp_path)
    live = random.Random(1).randbytes(LIVE_LENGTH)
    canonical, spare, staging = _generation_files(tmp_path, live, _shaped_spare(live, shape))

    result = sgspare.adopt_spare(canonical, staging)

    assert result == {
        "ok": True,
        "reason": "",
        "bytes_total": LIVE_LENGTH,
        "bytes_written": written,
    }
    assert staging.read_bytes() == live
    assert canonical.read_bytes() == live
    assert not spare.exists()


# --- (b) a failed publication keeps its candidate as the spare --------------


def test_failed_publication_keeps_its_candidate_as_the_next_spare(tmp_path, monkeypatch):
    _require_exclusive_spares(tmp_path)
    repo = _new_repo(tmp_path)
    modules = _write_modules(repo, 8)
    sg.build_index(repo, incremental=False)
    canonical = sg.resolve_db_path(repo)
    _add_function(modules[0], "unpublished_marker")

    def refuse_publication(source: Path, destination: Path) -> None:
        raise OSError(errno.EIO, "NF-2026-03195 publication refused")

    with monkeypatch.context() as patched:
        patched.setattr(sg, "atomic_replace", refuse_publication)
        with pytest.raises(OSError, match="publication refused"):
            sg.build_index(repo, incremental=True)

    spare = sgspare.spare_path(canonical)
    assert spare.is_file()
    assert not os.path.samestat(spare.stat(), canonical.stat())
    assert canonical.stat().st_nlink == 1
    live_bytes = canonical.read_bytes()
    live_mtime = canonical.stat().st_mtime_ns
    receipt: dict = {}
    with sg._staged_generation(canonical, copy_existing=True, receipt=receipt) as staging:
        # The next candidate is patched, not copied, and holds none of the
        # unpublished rows.
        assert receipt["source"] == "spare", receipt
        assert receipt["bytes_written"] < receipt["bytes_total"] == len(live_bytes)
        assert staging.read_bytes() == live_bytes
        _mutate(staging)
        assert staging.read_bytes() != live_bytes
        assert canonical.read_bytes() == live_bytes
    assert canonical.read_bytes() == live_bytes
    assert canonical.stat().st_mtime_ns == live_mtime
    assert not spare.exists()
    assert not _staging_leftovers(canonical)
    assert not sg.focus(repo, "unpublished_marker", budget=8)["matches"]


def test_private_overlay_publication_keeps_no_spare(tmp_path):
    repo = _new_repo(tmp_path)
    modules = _write_modules(repo, 2)
    overlay = tmp_path / "overlay" / "candidate.sqlite"
    overlay.parent.mkdir()
    with sg.database_path_override(overlay):
        for path in modules:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            sg.index_file(repo, path.name, digest)
    assert not sgspare.spare_path(overlay).exists()


def test_adopt_spare_refuses_a_pinned_or_live_spare_before_writing(tmp_path):
    _require_exclusive_spares(tmp_path)
    live = random.Random(4).randbytes(2 * BLOCK + 3)
    retired = random.Random(5).randbytes(2 * BLOCK + 3)
    canonical, spare, staging = _generation_files(tmp_path, live, retired)
    pin = tmp_path / "pin.sqlite3"
    os.link(spare, pin)

    pinned = sgspare.adopt_spare(canonical, staging)

    assert pinned["ok"] is False
    assert pinned["reason"] == "spare_has_other_links:2"
    assert pin.read_bytes() == retired
    assert pin.stat().st_nlink == 1
    assert not staging.exists()

    os.link(canonical, spare)
    staging.write_bytes(b"")
    aliased = sgspare.adopt_spare(canonical, staging)

    assert aliased["ok"] is False
    assert aliased["reason"] == "spare_is_live_generation"
    assert canonical.read_bytes() == live
    assert canonical.stat().st_nlink == 1
    assert not staging.exists()

    staging.write_bytes(b"")
    missing = sgspare.adopt_spare(canonical, staging)

    assert missing == {"ok": False, "reason": "no_spare", "bytes_total": 0, "bytes_written": 0}
    assert not staging.exists()


def test_adopt_spare_never_writes_through_a_symlink(tmp_path):
    _require_exclusive_open(tmp_path)
    victim = tmp_path / "victim.bin"
    victim_bytes = b"V" * (BLOCK + 9)
    victim.write_bytes(victim_bytes)
    canonical, spare, staging = _generation_files(tmp_path, b"L" * (BLOCK + 9), b"")
    spare.unlink()
    try:
        spare.symlink_to(victim)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable here: {type(exc).__name__}: {exc}")

    result = sgspare.adopt_spare(canonical, staging)

    assert result["ok"] is False
    assert result["reason"].startswith("spare_open_exclusive_failed:"), result
    assert victim.read_bytes() == victim_bytes
    assert not os.path.lexists(staging)


# --- (c) a spare someone else can see keeps its bytes -----------------------


def test_spare_held_open_by_a_reader_keeps_its_bytes_and_snapshot(tmp_path):
    _require_exclusive_spares(tmp_path)
    _repo, canonical, _modules = _two_generations(tmp_path)
    spare = sgspare.spare_path(canonical)
    spare_bytes = spare.read_bytes()
    live_bytes = canonical.read_bytes()
    held = spare.open("rb")
    reader = sqlite3.connect(f"{spare.as_uri()}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        snapshot = _reader_view(reader)
        receipt: dict = {}
        with sg._staged_generation(canonical, copy_existing=True, receipt=receipt) as staging:
            assert receipt["source"] == "copy", receipt
            assert receipt["fallback_reason"]
            assert staging.read_bytes() == live_bytes
            _mutate(staging)
        assert _reader_view(reader) == snapshot
        held.seek(0)
        assert held.read() == spare_bytes
    finally:
        reader.close()
        held.close()
    assert canonical.read_bytes() == live_bytes
    assert not _staging_leftovers(canonical)


@pytest.mark.skipif(not IS_LINUX, reason="only POSIX publishes over a generation a reader holds")
def test_reader_of_a_retired_generation_keeps_its_snapshot(tmp_path):
    _require_exclusive_spares(tmp_path)
    repo, canonical, modules = _two_generations(tmp_path)
    reader = sqlite3.connect(f"{canonical.as_uri()}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        snapshot = _reader_view(reader)
        _add_function(modules[1], "third_generation_marker")
        sg.build_index(repo, incremental=True)
        _add_function(modules[2], "fourth_generation_marker")
        report = sg.build_index(repo, incremental=True)
        assert report.staging["source"] == "copy", report.staging
        assert report.staging["fallback_reason"].startswith("spare_open_exclusive_failed:")
        assert _reader_view(reader) == snapshot
    finally:
        reader.close()
    assert sg.focus(repo, "fourth_generation_marker", budget=8)["matches"]
    assert not _staging_leftovers(canonical)


def test_pinned_spare_keeps_its_bytes(tmp_path):
    _require_exclusive_spares(tmp_path)
    _repo, canonical, _modules = _two_generations(tmp_path)
    spare = sgspare.spare_path(canonical)
    pin = canonical.parent / "nf03195_partition_pin.sqlite3"
    os.link(spare, pin)
    pin_bytes = pin.read_bytes()
    live_bytes = canonical.read_bytes()
    receipt: dict = {}
    with sg._staged_generation(canonical, copy_existing=True, receipt=receipt) as staging:
        assert receipt["source"] == "copy", receipt
        assert receipt["fallback_reason"]
        assert staging.read_bytes() == live_bytes
        _mutate(staging)
    assert pin.read_bytes() == pin_bytes
    assert pin.stat().st_nlink == 1
    assert not spare.exists()
    assert canonical.read_bytes() == live_bytes
    assert not _staging_leftovers(canonical)


# --- open_exclusive platform contract ---------------------------------------


@pytest.mark.parametrize("mode", ["rb", "r+b"])
def test_open_exclusive_refuses_a_file_another_descriptor_holds(tmp_path, mode):
    _require_exclusive_open(tmp_path)
    target = tmp_path / "held.bin"
    target.write_bytes(b"before")
    with target.open(mode):
        with pytest.raises(OSError):
            platform_io.open_exclusive(target)
    descriptor = platform_io.open_exclusive(target)
    try:
        assert os.write(descriptor, b"AFTER!") == 6
    finally:
        os.close(descriptor)
    assert target.read_bytes() == b"AFTER!"


def test_open_exclusive_never_creates_a_missing_file(tmp_path):
    _require_exclusive_open(tmp_path)
    missing = tmp_path / "missing.bin"
    with pytest.raises(FileNotFoundError):
        platform_io.open_exclusive(missing)
    assert not missing.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="share mode 0 is the Windows contract")
def test_windows_exclusive_descriptor_keeps_every_later_open_out(tmp_path):
    target = tmp_path / "exclusive.bin"
    target.write_bytes(b"x")
    descriptor = platform_io.open_exclusive(target)
    try:
        with pytest.raises(PermissionError):
            target.open("rb")
    finally:
        os.close(descriptor)
    assert target.read_bytes() == b"x"


@pytest.mark.skipif(not IS_LINUX, reason="write leases and O_NOFOLLOW are the Linux contract")
def test_linux_exclusive_open_refuses_a_writer_and_a_symlink(tmp_path):
    _require_exclusive_open(tmp_path)
    target = tmp_path / "leased.bin"
    target.write_bytes(b"x")
    writer = os.open(target, os.O_WRONLY)
    try:
        with pytest.raises(OSError) as refused:
            platform_io.open_exclusive(target)
        assert refused.value.errno in {errno.EAGAIN, errno.EBUSY}
    finally:
        os.close(writer)
    link = tmp_path / "leased.link"
    link.symlink_to(target)
    with pytest.raises(OSError) as followed:
        platform_io.open_exclusive(link)
    assert followed.value.errno == errno.ELOOP


def test_open_exclusive_is_unsupported_off_windows_and_linux(tmp_path, monkeypatch):
    target = tmp_path / "plain.bin"
    target.write_bytes(b"x")
    monkeypatch.setattr(platform_io, "is_windows", lambda: False)
    monkeypatch.setattr(platform_io, "is_linux", lambda: False)
    with pytest.raises(OSError) as refused:
        platform_io.open_exclusive(target)
    assert refused.value.errno == errno.ENOTSUP
    assert target.read_bytes() == b"x"


# --- (d) every unusable spare is a named full copy --------------------------


def test_keep_retired_names_why_no_spare_was_kept(tmp_path, monkeypatch, caplog):
    canonical = tmp_path / "graph.sqlite3"
    canonical.write_bytes(b"live")
    spare = sgspare.spare_path(canonical)
    spare.write_bytes(b"older generation")
    caplog.set_level(logging.WARNING, logger=sgspare.__name__)

    def unsupported(source: Path, destination: Path) -> None:
        raise NotImplementedError("no hard links")

    monkeypatch.setattr(sgspare, "_link", unsupported)
    assert sgspare.keep_retired(canonical) == "spare_link_unsupported"
    assert not spare.exists()

    def cross_device(source: Path, destination: Path) -> None:
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(sgspare, "_link", cross_device)
    assert sgspare.keep_retired(canonical) == "spare_link_failed:OSError:EXDEV"
    assert canonical.read_bytes() == b"live"
    # The next candidate's receipt can only say "no_spare", so the cause is logged.
    logged = [r.getMessage() for r in caplog.records if r.name == sgspare.__name__]
    assert logged == [
        "source graph generation spare not kept: spare_link_unsupported",
        "source graph generation spare not kept: spare_link_failed:OSError:EXDEV",
    ]


def test_keep_retired_replaces_the_old_spare_with_a_second_name_of_live(tmp_path):
    _require_hard_links(tmp_path)
    canonical = tmp_path / "graph.sqlite3"
    canonical.write_bytes(b"live")
    spare = sgspare.spare_path(canonical)
    spare.write_bytes(b"older generation")

    assert sgspare.keep_retired(canonical) == ""

    assert os.path.samestat(spare.stat(), canonical.stat())
    assert sgspare.discard_spare(canonical) == ""
    assert not spare.exists()
    assert canonical.read_bytes() == b"live"


def test_without_hard_links_every_build_is_a_named_full_copy(tmp_path, monkeypatch):
    def no_hard_links(source: Path, destination: Path) -> None:
        raise OSError(errno.EPERM, "hard links unsupported on this filesystem")

    monkeypatch.setattr(sgspare, "_link", no_hard_links)
    repo = _new_repo(tmp_path)
    modules = _write_modules(repo, 8)
    sg.build_index(repo, incremental=False)
    canonical = sg.resolve_db_path(repo)
    for module, marker in ((modules[0], "second_marker"), (modules[1], "third_marker")):
        _add_function(module, marker)
        report = sg.build_index(repo, incremental=True)
        assert report.staging["source"] == "copy", report.staging
        assert report.staging["fallback_reason"] == "no_spare"
        assert report.staging["bytes_written"] == report.staging["bytes_total"] > 0
        assert not sgspare.spare_path(canonical).exists()
        assert not _staging_leftovers(canonical)
    assert sg.focus(repo, "third_marker", budget=8)["matches"]


def test_unsupported_exclusive_open_falls_back_to_a_named_full_copy(tmp_path, monkeypatch):
    _require_hard_links(tmp_path)
    repo, canonical, modules = _two_generations(tmp_path)
    assert sgspare.spare_path(canonical).is_file()

    def unsupported(path: Path) -> int:
        raise OSError(errno.ENOTSUP, "open_exclusive_unsupported_platform", str(path))

    monkeypatch.setattr(platform_io, "open_exclusive", unsupported)
    _add_function(modules[1], "third_marker")
    report = sg.build_index(repo, incremental=True)

    assert report.staging["source"] == "copy", report.staging
    assert report.staging["fallback_reason"].startswith("spare_open_exclusive_failed:OSError:")
    assert sg.focus(repo, "third_marker", budget=8)["matches"]
    assert not _staging_leftovers(canonical)


def test_error_mid_patch_falls_back_to_a_named_full_copy(tmp_path, monkeypatch):
    _require_exclusive_spares(tmp_path)
    repo, canonical, modules = _two_generations(tmp_path)
    torn: list[int] = []

    def torn_write(spare, block) -> None:
        torn.append(len(block))
        spare.write(memoryview(block)[: len(block) // 2])
        raise OSError(errno.EIO, "injected torn block write")

    monkeypatch.setattr(sgspare, "_write_block", torn_write)
    _add_function(modules[1], "after_torn_patch_marker")
    report = sg.build_index(repo, incremental=True)

    assert torn, "the spare differed from live, so the patch must have started"
    assert report.staging["source"] == "copy", report.staging
    assert report.staging["fallback_reason"] == "spare_patch_failed:OSError:EIO"
    assert sg.focus(repo, "second_generation_marker", budget=8)["matches"]
    assert sg.focus(repo, "after_torn_patch_marker", budget=8)["matches"]
    assert not _staging_leftovers(canonical)


# --- (e) the compact, empty and crash-cleanup paths behave as before ---------


def test_bloated_live_stages_compact_and_drops_the_spare(tmp_path):
    _require_hard_links(tmp_path)
    _repo, canonical, _modules = _two_generations(tmp_path, modules=3)
    spare = sgspare.spare_path(canonical)
    assert spare.is_file()
    conn = sqlite3.connect(str(canonical))
    try:
        conn.execute("CREATE TABLE junk(b BLOB)")
        conn.executemany(
            "INSERT INTO junk VALUES(randomblob(4096))", [() for _ in range(2000)]
        )
        conn.commit()
        conn.execute("DROP TABLE junk")
        conn.commit()
    finally:
        conn.close()
    assert sg._generation_freelist_ratio(canonical) >= THRESHOLD

    receipt: dict = {}
    with sg._staged_generation(canonical, copy_existing=True, receipt=receipt) as staging:
        assert receipt["source"] == "compact", receipt
        assert receipt["fallback_reason"] == ""
        assert receipt["bytes_total"] == receipt["bytes_written"] == staging.stat().st_size
        assert sg._generation_freelist_ratio(staging) < THRESHOLD
        assert not spare.exists()
    assert not _staging_leftovers(canonical)


def test_failed_compact_copy_falls_back_to_a_named_full_copy(tmp_path, monkeypatch):
    _require_hard_links(tmp_path)
    _repo, canonical, _modules = _two_generations(tmp_path, modules=3)
    spare = sgspare.spare_path(canonical)
    assert spare.is_file()
    live_bytes = canonical.read_bytes()
    vacuumed: list[Path] = []

    def torn_vacuum(source: Path, staging: Path) -> bool:
        vacuumed.append(staging)
        staging.write_bytes(b"torn VACUUM INTO output")
        return False

    # Every generation counts as bloated, and VACUUM INTO fails after writing.
    monkeypatch.setattr(sg, "SOURCE_GRAPH_STAGED_COMPACT_FREELIST_RATIO", 0.0)
    monkeypatch.setattr(sg, "_vacuum_generation_into", torn_vacuum)
    receipt: dict = {}
    with sg._staged_generation(canonical, copy_existing=True, receipt=receipt) as staging:
        assert vacuumed and staging != vacuumed[0]
        assert receipt["source"] == "copy", receipt
        assert receipt["fallback_reason"] == "compact_failed|no_spare"
        assert receipt["bytes_total"] == receipt["bytes_written"] == len(live_bytes)
        assert staging.read_bytes() == live_bytes
        assert not vacuumed[0].exists()
        assert not spare.exists()
    assert canonical.read_bytes() == live_bytes
    assert not _staging_leftovers(canonical)


def test_full_build_stages_empty_and_carries_the_receipt(tmp_path):
    repo = _new_repo(tmp_path)
    _write_modules(repo, 3)
    first = sg.build_index(repo, incremental=False)
    second = sg.build_index(repo, incremental=False)
    canonical = sg.resolve_db_path(repo)

    for report in (first, second):
        assert set(report.staging) == RECEIPT_KEYS
        assert report.staging["source"] == "empty", report.staging
        assert report.staging["bytes_total"] == report.staging["bytes_written"] == 0
        assert report.staging["fallback_reason"] == ""
        assert report.to_json()["staging"] == report.staging
    assert _stored_staging(canonical) == second.staging
    assert not _staging_leftovers(canonical)


def test_abandoned_candidate_is_removed_and_crash_cleanup_keeps_the_spare(tmp_path):
    _require_exclusive_spares(tmp_path)
    _repo, canonical, _modules = _two_generations(tmp_path)
    with pytest.raises(RuntimeError, match="candidate abandoned"):
        with sg._staged_generation(canonical, copy_existing=True) as staging:
            assert staging.is_file()
            raise RuntimeError("candidate abandoned")
    assert not _staging_leftovers(canonical)

    spare = sgspare.spare_path(canonical)
    spare.write_bytes(b"retired")
    abandoned = canonical.with_name(f"{sg._staging_prefix(canonical)}{'0' * 32}")
    abandoned.write_bytes(b"crashed candidate")

    sg._cleanup_abandoned_staging(canonical)

    assert not abandoned.exists()
    assert spare.read_bytes() == b"retired"
    assert not spare.name.startswith(sg._staging_prefix(canonical))
