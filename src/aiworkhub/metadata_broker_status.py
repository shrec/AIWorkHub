"""NF-2026-01031: name why the chmod family has no metadata broker on this host.

Landlock cannot confine ``chmod``/``fchmod``/``fchmodat``, so a Landlock
validation child lets that family through only via the seccomp metadata broker,
beneath its request-owned roots.
When this process cannot install a user-notification listener of its own and no
outer AIWorkHub Landlock child declared roots it mediates (NF-2026-00841), the
child keeps the full chmod deny list.  git's ``config.lock`` and the
multiprocessing forkserver listener then get EPERM, whichever roots are
authorised.  A host init that already holds a listener does this: the probe then
reports ``seccomp_load_failed:125`` (EBUSY).  Confinement is unchanged; this
module only gives the cause a name: ``run_validations`` labels each Landlock
validation record with it, and a real-broker test can report why it cannot run.
"""

from __future__ import annotations

import os
from typing import Any


def _probe_failure_reason() -> str | None:
    """The cached seccomp-notify probe's failure reason, or None when it passed."""
    from . import worker_workspace  # lazy: keeps this module free of import cycles

    if worker_workspace._seccomp_notify_runtime_supported():
        return None
    return worker_workspace._SECCOMP_NOTIFY_RUNTIME_REASON or "unknown"


def annotate_landlock_record(record: dict[str, Any], backend: str) -> None:
    """Label a Landlock validation record whose chmod family has no broker.

    Sets ``record["metadata_broker"] = "unavailable:<probe reason>"``; any other
    backend, or a host whose probe passed, leaves the record untouched.
    """
    if backend != "landlock":
        return
    reason = _probe_failure_reason()
    if reason is not None:
        record["metadata_broker"] = f"unavailable:{reason}"


def unbrokered_chmod_reason() -> str | None:
    """Return the probe reason when no metadata broker can mediate chmod, else None."""
    from . import worker_workspace

    if os.environ.get(worker_workspace.METADATA_AUTHORITY_ROOTS_ENV):
        # Beneath an AIWorkHub Landlock child: its boundary may mediate for us.
        return None
    return _probe_failure_reason()
