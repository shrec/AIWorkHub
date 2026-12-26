"""Keep the generation a publication retires as the next candidate's base.

NF-2026-03195.  Publishing a Source Graph generation renames a private staging
file over the canonical database.  :func:`keep_retired` first gives the
generation being retired a second name, so its bytes survive the rename as a
spare.  :func:`adopt_spare` then turns that spare into the next staging file
by writing only the 64 KiB blocks that differ from live.  The result is
byte-identical to a full copy of live, so no builder, LSP pass or single-file
writer changes.

A spare is rewritten only once nobody else can see its bytes.  It must have
exactly one name (a partition pin or a failed publication would share its
inode), it must not be live itself, and :func:`platform_io.open_exclusive`
must prove that no other descriptor is open.  Every refusal or error removes
the staging name and returns a named reason.  Peak disk use stays one live
generation plus one candidate: the spare becomes the candidate's storage, and
:func:`discard_spare` drops it on every path that does not consume it.

:func:`staged_candidate` is where every candidate is made.  It creates the
private staging name, fills it from the caller's compact copy, the spare or a
full copy, in that order, reports which in a receipt, and removes each name it
created unless a publication renamed the candidate away or was denied.
"""

from __future__ import annotations

import contextlib
import errno
import io
import logging
import os
import secrets
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

from . import platform_io

SPARE_BLOCK_BYTES = 64 * 1024
_LOG = logging.getLogger(__name__)


def spare_path(canonical: Path) -> Path:
    """The spare beside ``canonical``; never a ``.building-`` staging name."""

    return canonical.with_name(f".{canonical.name}.previous")


def _reason(step: str, exc: BaseException) -> str:
    """Name a failure by its step, exception type and errno symbol."""

    code = getattr(exc, "errno", None)
    symbol = errno.errorcode.get(code, str(code)) if isinstance(code, int) else "none"
    return f"{step}:{type(exc).__name__}:{symbol}"


def _link(source: Path, destination: Path) -> None:
    """The one hard-link seam, so a test can model a filesystem without links."""

    os.link(source, destination)


def discard_spare(canonical: Path) -> str:
    """Remove a spare no candidate will consume; return "" or the named failure."""

    try:
        spare_path(canonical).unlink(missing_ok=True)
    except OSError as exc:
        return _reason("spare_discard_failed", exc)
    return ""


def keep_retired(canonical: Path) -> str:
    """Give ``canonical`` a second name right before a publication retires it.

    Returns "" or the named reason there is no spare, which is also logged:
    the next candidate's receipt can only say ``no_spare``.  It never raises
    and never fails a publication: without a spare, the next candidate is
    simply a full copy.
    """

    reason = discard_spare(canonical)
    if not reason:
        try:
            _link(canonical, spare_path(canonical))
        except NotImplementedError:
            reason = "spare_link_unsupported"
        except OSError as exc:
            reason = _reason("spare_link_failed", exc)
    if reason:
        _LOG.warning("source graph generation spare not kept: %s", reason)
    return reason


def adopt_spare(canonical: Path, staging: Path) -> dict[str, Any]:
    """Turn the spare into ``staging`` holding live's exact bytes, or refuse.

    ``staging`` is the caller's closed, empty candidate name.  The spare is
    renamed over it, opened exclusively and proven to be a single-named
    regular file that is not live itself.  All of that happens before the
    first write; only then is the file patched toward live.  On any refusal
    or error the descriptor is closed, the staging name removed and ``ok`` is
    false, so the caller makes the full copy.
    """

    result: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "bytes_total": 0,
        "bytes_written": 0,
    }
    descriptor = -1
    step = "spare_rename_failed"
    try:
        os.replace(spare_path(canonical), staging)
        step = "spare_open_exclusive_failed"
        descriptor = platform_io.open_exclusive(staging)
        step = "spare_stat_failed"
        info = os.fstat(descriptor)
        if not platform_io.is_plain_regular_file(info):
            result["reason"] = "spare_not_regular"
        elif os.path.samestat(info, os.stat(canonical)):
            result["reason"] = "spare_is_live_generation"
        elif info.st_nlink != 1:
            result["reason"] = f"spare_has_other_links:{info.st_nlink}"
        else:
            step = "spare_patch_failed"
            total, written = _patch_toward_live(canonical, descriptor)
            result.update(ok=True, bytes_total=total, bytes_written=written)
    except FileNotFoundError as exc:
        missing = step == "spare_rename_failed"
        result["reason"] = "no_spare" if missing else _reason(step, exc)
    except Exception as exc:  # any failure is a named full-copy fallback
        result["reason"] = _reason(step, exc)
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError as exc:
                result.update(ok=False, reason=_reason("spare_close_failed", exc))
        if not result["ok"]:
            try:
                staging.unlink(missing_ok=True)
            except OSError as exc:
                result["reason"] += f"|{_reason('staging_unlink_failed', exc)}"
    return result


def _patch_toward_live(canonical: Path, descriptor: int) -> tuple[int, int]:
    """Make the open spare byte-identical to ``canonical``; return (total, written).

    Both files are read in step into two buffers allocated once.  A block is
    written back only where it differs, and the spare is cut to live's exact
    length at the end.  The spare is read exactly as many bytes as live gave,
    so both offsets stay equal through a short read or a shorter spare.
    """

    live_block = bytearray(SPARE_BLOCK_BYTES)
    spare_block = bytearray(SPARE_BLOCK_BYTES)
    live_view = memoryview(live_block)
    spare_view = memoryview(spare_block)
    total = written = 0
    with open(canonical, "rb", buffering=0) as live, io.FileIO(
        descriptor, "r+", closefd=False
    ) as spare:
        while got := live.readinto(live_block):
            if got == SPARE_BLOCK_BYTES:
                same = spare.readinto(spare_block) == got and spare_block == live_block
            else:  # the tail, or a rare short read: compare views, no copies
                same = (
                    spare.readinto(spare_view[:got]) == got
                    and spare_view[:got] == live_view[:got]
                )
            if not same:
                spare.seek(total)
                _write_block(
                    spare, live_block if got == SPARE_BLOCK_BYTES else live_view[:got]
                )
                written += got
            total += got
        spare.truncate(total)
    return total, written


def _write_block(spare: io.FileIO, block: bytearray | memoryview) -> None:
    """Write one whole block; a short write, rare on a regular file, resumes."""

    done = spare.write(block)
    while done < len(block):
        sent = spare.write(memoryview(block)[done:])
        if not sent:
            raise OSError(errno.EIO, "spare_block_short_write")
        done += sent


def _private_opener(path: str, flags: int) -> int:
    """``open`` opener: owner-only, and never through a planted symbolic link."""

    return os.open(path, flags | platform_io.nofollow_open_flag(), 0o600)


def _new_candidate(canonical: Path, prefix: str, names: list[Path]) -> tuple[Path, BinaryIO]:
    """Create a fresh private candidate with O_EXCL, record its name, return it open."""

    staging = canonical.with_name(f"{prefix}{secrets.token_hex(16)}")
    candidate = open(staging, "xb", opener=_private_opener)
    names.append(staging)
    return staging, candidate


def _filled(source: str, total: int, written: int, reasons: list[str]) -> dict[str, Any]:
    """One candidate's receipt; :func:`staged_candidate` measures ``seconds``."""

    return {
        "source": source,
        "seconds": 0.0,
        "bytes_total": total,
        "bytes_written": written,
        "fallback_reason": "|".join(reason for reason in reasons if reason),
    }


@contextlib.contextmanager
def staged_candidate(
    canonical: Path,
    prefix: str,
    *,
    copy_existing: bool,
    compact: Callable[[Path, Path], bool] | None = None,
    receipt: dict[str, Any] | None = None,
) -> Iterator[Path]:
    """Yield a private ``prefix`` candidate beside ``canonical``; remove it after.

    Without ``copy_existing`` the candidate is empty.  Otherwise live's bytes
    come, in order, from ``compact`` (the caller's choice for a bloated
    generation), from the spare with only the differing blocks written, or
    from a full copy.  ``receipt`` is filled before the yield with the source,
    its cost and the named reasons the spare was not used.  Every name made
    here is removed on exit: a published candidate is already gone, and one
    whose publication was denied becomes the spare.
    """

    started = time.monotonic()
    names: list[Path] = []
    try:
        staging, filled = _fill_candidate(canonical, prefix, names, copy_existing, compact)
        filled["seconds"] = round(time.monotonic() - started, 6)
        if receipt is not None:
            receipt.clear()
            receipt.update(filled)
        yield staging
    finally:
        # A denied publication (Windows refuses while a reader holds live)
        # leaves the spare naming live itself, which costs the next candidate a
        # full copy.  The unpublished candidate is the better spare: adoption
        # rewrites every block that differs from live.
        with contextlib.suppress(OSError):
            if names and os.path.samefile(spare_path(canonical), canonical):
                os.replace(names[-1], spare_path(canonical))
        for name in names:
            with contextlib.suppress(OSError):
                name.unlink(missing_ok=True)


def _fill_candidate(
    canonical: Path,
    prefix: str,
    names: list[Path],
    copy_existing: bool,
    compact: Callable[[Path, Path], bool] | None,
) -> tuple[Path, dict[str, Any]]:
    """Create the candidate and fill it; return it with its receipt."""

    staging, candidate = _new_candidate(canonical, prefix, names)
    # Closed at once: Windows cannot rename the spare over an open name.
    candidate.close()
    reasons: list[str] = []
    if not copy_existing or compact is not None:
        # A spare no path will consume goes before any byte is written, so
        # peak disk use stays one live generation plus one candidate.
        reasons.append(discard_spare(canonical))
    if not copy_existing:
        return staging, _filled("empty", 0, 0, reasons)
    if compact is not None:
        if compact(canonical, staging):
            size = staging.stat().st_size
            return staging, _filled("compact", size, size, reasons)
        reasons.append("compact_failed")
    adopted = adopt_spare(canonical, staging)
    if adopted["ok"]:
        total, written = adopted["bytes_total"], adopted["bytes_written"]
        return staging, _filled("spare", total, written, reasons)
    # adopt_spare removed its name; a fresh one cannot collide with a name
    # Windows still holds delete-pending.
    reasons += [adopted["reason"], discard_spare(canonical)]
    with open(canonical, "rb") as live:
        staging, candidate = _new_candidate(canonical, prefix, names)
        with candidate:
            shutil.copyfileobj(live, candidate)
            size = candidate.tell()
    return staging, _filled("copy", size, size, reasons)
