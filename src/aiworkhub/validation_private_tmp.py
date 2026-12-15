"""NF-2026-02672: one private temp dir per validation run, and the /tmp hint.

Every Linux validation lane exports ``TMPDIR``/``TMP``/``TEMP`` at a private
per-run directory inside the repository's own ``.aiworkhub`` state (the exec
scratch, the batch short TMPDIR, the request worker temp or the request HOME),
never at the host ``/tmp``. Landlock grants only those roots, so a tool that
falls back to ``/tmp`` because the exported dir is missing or ungranted hits
EACCES. A command that hard-codes ``/tmp`` still fails; its failed row gets
the ``validation_tmp_unwritable`` hint instead.

Standard library only: the Landlock child loads ``worker_workspace.py`` as a
plain script with no sibling on ``sys.path``; it imports this module through
the ``aiworkhub`` package that ``_load_runtime_temp`` installs.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

# Mirrors ``runtime_adapters.WORKER_TEMP_ENV_VARS`` (identity asserted by test);
# not imported from there so the bare Landlock child can load this module.
TMP_ENV_KEYS: tuple[str, ...] = ("TMPDIR", "TMP", "TEMP")
# Host-wide temp roots: never exported and never granted (equality only).
HOST_TEMP_ROOTS: frozenset[str] = frozenset({"/tmp", "/var/tmp", "/usr/tmp"})
# A fresh 0700 ``<home>/.tmp-XXXXXXXX`` per run when a Landlock lane has no
# other granted temp root: HOME is already granted and request-scoped, and the
# exec'd child cannot clean up, so the dir lives until the HOME is disposed.
HOME_PRIVATE_TMP_PREFIX = ".tmp-"
WORKER_TEMP_TMP_SUBDIR = "tmp"  # == runtime_temp.TMP_SUBDIR (asserted by test)

VALIDATION_TMP_UNWRITABLE_HINT = "validation_tmp_unwritable"
VALIDATION_TMP_UNWRITABLE_MESSAGE = (
    "The command was denied a write beneath /tmp. Validation sandboxes grant "
    "only a private per-run temp dir exported as TMPDIR/TMP/TEMP; use "
    "tempfile / os.tmpdir() / $TMPDIR (or pytest tmp_path) instead of a "
    "literal /tmp path."
)
_DENIAL = re.compile(
    r"permission denied|operation not permitted|read-only file system"
    r"|\bEACCES\b|\bEPERM\b|\bEROFS\b",
    re.IGNORECASE,
)
# ``/tmp`` as a path head only: ``/home/u/tmp/x`` or ``./tmp`` never match.
_TMP_PATH = re.compile(r"(?<![\w./~-])/tmp(?=/|['\"\s,:;)\]]|$)")
_MAX_SCANNED_CHARS = 8_192


class PrivateTmpRefused(ValueError):
    """A temp-dir value the private-tmp contract refuses, with its cause."""


def is_host_temp_root(value: str | os.PathLike[str]) -> bool:
    """Whether ``value`` IS a host-wide temp root (never merely beneath one)."""
    text = os.fspath(value)
    if not text:
        return False
    return os.path.normpath(text).replace("\\", "/") in HOST_TEMP_ROOTS


def tmp_env(directory: str | os.PathLike[str]) -> dict[str, str]:
    """The ``TMPDIR``/``TMP``/``TEMP`` mapping for one private directory."""
    value = os.fspath(directory)
    if not value:
        raise PrivateTmpRefused("validation_private_tmp_empty")
    if is_host_temp_root(value):
        raise PrivateTmpRefused(f"validation_private_tmp_host_temp_refused:{value}")
    return {key: value for key in TMP_ENV_KEYS}


def _usable_beneath(value: str, roots: Iterable[Path]) -> bool:
    if not value or is_host_temp_root(value):
        return False
    try:
        resolved = Path(value).resolve()
    except (OSError, RuntimeError):
        return False
    if not resolved.is_dir():
        return False  # tempfile/os.tmpdir() would silently fall back to /tmp
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
        except (ValueError, OSError, RuntimeError):
            continue
        return True
    return False


def landlock_private_tmp(
    env: Mapping[str, str],
    *,
    home: Path,
    exec_scratch: Path | None = None,
    worker_temp: Path | None = None,
    short_tmp: Path | None = None,
) -> Path | None:
    """The granted dir a Landlock child must export, or None to keep ``env``.

    None only when every ``TMP_ENV_KEYS`` value is an existing directory
    beneath a root this child's ruleset grants. Otherwise the most specific
    granted temp root wins: the batch short TMPDIR, the exec scratch, the
    request worker temp (its ``tmp`` subdir when present), else a fresh 0700
    ``<home>/.tmp-XXXXXXXX`` created here for this run (HOME is granted).
    No branch ever names a host temp root, so nothing new is granted.
    """
    granted = [root for root in (short_tmp, exec_scratch, worker_temp, home) if root]
    if all(_usable_beneath(env.get(key, ""), granted) for key in TMP_ENV_KEYS):
        return None
    if short_tmp is not None:
        return short_tmp
    if exec_scratch is not None:
        return exec_scratch
    if worker_temp is not None:
        subdir = worker_temp / WORKER_TEMP_TMP_SUBDIR
        return subdir if subdir.is_dir() and not subdir.is_symlink() else worker_temp
    return Path(tempfile.mkdtemp(prefix=HOME_PRIVATE_TMP_PREFIX, dir=home))


def ensure_private_dir(path: Path) -> Path:
    """Create (or reuse) ``path`` as a 0700 real directory; refuse a symlink."""
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileExistsError:
        pass
    if path.is_symlink() or not path.is_dir():
        raise PrivateTmpRefused(f"validation_private_tmp_not_directory:{path}")
    return path


def export_landlock_private_tmp(
    environ: Any,
    *,
    home: Path,
    exec_scratch: Path | None = None,
    worker_temp: Path | None = None,
    short_tmp: Path | None = None,
    error: Callable[[str], Exception] | None = None,
) -> Path | None:
    """Export ``TMPDIR``/``TMP``/``TEMP`` into ``environ`` for a Landlock child.

    Returns the exported private dir, or None when ``environ`` already names a
    usable granted dir. ``OSError`` and ``ValueError`` (``PrivateTmpRefused``)
    propagate unchanged, or are re-raised as
    ``error("landlock_private_tmp_unusable:<cause>")`` when ``error`` is given
    (the Landlock child passes its ``WorkspaceError``; this module cannot
    import it).
    """
    try:
        private_tmp = landlock_private_tmp(
            environ, home=home, exec_scratch=exec_scratch,
            worker_temp=worker_temp, short_tmp=short_tmp,
        )
        if private_tmp is None:
            return None
        exported = ensure_private_dir(private_tmp)
        environ.update(tmp_env(exported))
    except (OSError, ValueError) as exc:
        if error is None:
            raise
        raise error(f"landlock_private_tmp_unusable:{exc}") from exc
    return exported


def tmp_unwritable_detected(*streams: str) -> bool:
    """Whether one output line pairs an EACCES/EPERM/EROFS denial with a /tmp path."""
    for stream in streams:
        for line in str(stream or "")[-_MAX_SCANNED_CHARS:].splitlines():
            if _DENIAL.search(line) and _TMP_PATH.search(line):
                return True
    return False


def annotate_failure_receipt(
    receipt: dict[str, Any], record: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach ``validation_tmp_unwritable`` to a failed row's receipt in place.

    Scans stdout and stderr separately (pytest prints tracebacks to stdout).
    The hint sits outside the receipt identity, so ``receipt_sha256`` is
    unchanged, and the key is absent when nothing matched.
    """
    if tmp_unwritable_detected(
        str(record.get("stderr_tail") or ""), str(record.get("stdout_tail") or "")
    ):
        receipt["failure_hints"] = [
            {
                "id": VALIDATION_TMP_UNWRITABLE_HINT,
                "message": VALIDATION_TMP_UNWRITABLE_MESSAGE,
            }
        ]
    return receipt
