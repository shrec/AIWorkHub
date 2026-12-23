"""NF-2026-03078: never grant, never strand a replay the predecessor gate refuses.

``task_store.recover_blocked_rework(validation_only_replay=True)`` used to mint
a validation-only replay grant without asking whether the predecessor could
pass the launch-side worker MCP gate.  A ``worker_failed`` predecessor has no
gate, so every launch refused the grant and the pending card was stranded:
launch could not run it and recovery only accepts a blocked card.

Both ends live here, and neither owns the gate rule:

* :func:`predecessor_gate_refusal` asks the one predicate,
  ``ProcessManager._validation_replay_predecessor_mcp_receipt``, at grant time
  through a read-only owner (the repo, the process dir and the same ledger
  projection) -- never a ``ProcessManager`` whose constructor reconciles.
* :func:`drop_grant_for_predecessor_gate` consumes a grant that predicate
  refused at launch through ``promotion_merge.drop_replay_grant_for_base_conflict``
  (the one audited drop), so the same launch continues as a provider rework
  on the retained predecessor delta.  Inside a provider-free replay launch it
  refuses instead, keeping the grant, exactly as the base-conflict guard does.

The gate itself is unchanged: a replay without a valid gate still never runs.
"""

from __future__ import annotations

import inspect
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Every refusal the predicate raises names the predecessor with this prefix.
PREDECESSOR_GATE_REFUSAL_PREFIX = "validation_only_replay_predecessor_"
GRANT_REFUSAL = "validation_only_replay_predecessor_gate_unusable"
NEXT_ACTION = "recover_without_validation_only_replay"
PROVIDER_FREE_REFUSAL = "replay_predecessor_gate_provider_free_only"
_REASON_CHARS = 200


def is_predecessor_gate_refusal(reason: object) -> bool:
    """True for a launch refusal raised by the predecessor gate predicate."""

    return str(reason).startswith(PREDECESSOR_GATE_REFUSAL_PREFIX)


def predecessor_gate_refusal(
    repo: str | Path,
    card: Mapping[str, Any],
    task_id: str,
    predecessor_request_id: str,
    changed_path_hashes: Mapping[str, Any],
) -> str:
    """``""`` when a replay of this predecessor passes the launch gate, else the refusal.

    The refusal is ``validation_only_replay_predecessor_gate_unusable:<launch
    reason>;next_action=recover_without_validation_only_replay``.  Anything the
    predicate cannot decide is a refusal too: unknown is never a grant.
    """

    from . import process_event_ledger
    from . import process_launcher as pl

    root = Path(repo).resolve()
    log_path = Path(
        os.environ.get(pl.PROCESS_LOG_ENV, str(root / pl.PROCESS_LOG_DEFAULT_REL))
    )

    def request_events(request_id: str) -> list[dict[str, Any]]:
        return process_event_ledger.events_for_requests(log_path, (request_id,)).get(
            request_id, []
        )

    owner = SimpleNamespace(
        repo=root,
        process_dir=Path(
            os.environ.get(pl.PROCESS_DIR_ENV, str(root / pl.PROCESS_DIR_DEFAULT_REL))
        ),
        _request_events=request_events,
    )
    grant = {
        "task_id": task_id,
        "predecessor_request_id": predecessor_request_id,
        "changed_path_hashes": dict(changed_path_hashes),
    }
    try:
        pl.ProcessManager._validation_replay_predecessor_mcp_receipt(
            owner, card, grant, task_id  # type: ignore[arg-type]
        )
    except pl.LaunchRejected as exc:
        reason = str(exc) or "launch_rejected"
    except Exception as exc:  # noqa: BLE001 - an undecidable gate is a refusal
        reason = f"predecessor_gate_check_failed:{type(exc).__name__}"
    else:
        return ""
    return f"{GRANT_REFUSAL}:{reason[:_REASON_CHARS]};next_action={NEXT_ACTION}"


def provider_free_replay_only() -> bool:
    """True inside ``server._provider_free_replay_launch`` (never imports ``server``)."""

    server = sys.modules.get(f"{__package__}.server")
    flag = getattr(server, "_PROVIDER_FREE_REPLAY_ONLY", None)
    return bool(flag is not None and flag.get())


def drop_grant_for_predecessor_gate(
    repo: Path, task_id: str, refusal: str, *, actor: str
) -> tuple[bool, str]:
    """Consume a grant the predecessor gate refused at launch, audited.

    ``(True, "replay_predecessor_gate_unusable:<refusal>")`` once the pending
    card's grant is gone; otherwise ``(False, <named cause>)`` with the grant
    kept, and the caller must not start a provider.
    """

    if provider_free_replay_only():
        return False, f"{PROVIDER_FREE_REFUSAL}:{refusal}"[:300]
    from . import promotion_merge

    # The provider-free guard wraps this name with a fixed signature; it was
    # consulted above, so the audited body is called through its unwrapped form.
    drop = inspect.unwrap(promotion_merge.drop_replay_grant_for_base_conflict)
    return drop(repo, task_id, (), actor=actor, cause=refusal)
