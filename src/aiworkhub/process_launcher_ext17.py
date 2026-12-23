"""Serialized-dependent launcher seams (NF-2026-03049, NF-2026-03038).

NF-2026-03049 root cause: ``dependency_autolaunch.reconcile_after_accept`` had
exactly one caller, ``core.mark_done``.  A review-first card -- the kind a
serialized card waits on -- is accepted through ``ProcessManager.accept_review``
(``aiworkhub_agent_accept_review``, its detached accept job and a
``manager_correction`` accept alike), which finishes the card in
``task_engine.accept_review`` and never reached that hook, while ``mark_done``
refuses such a card with ``agent_accept_review_required``.  So a
``serialized_behind`` dependent stayed pending until a manager launched it by
hand.  ``start_dependents_after_accept`` runs ``core.start_dependents_after_accept``
(the same Source Graph refresh and reconcile ``mark_done`` runs) once that
accept has landed.  Known gap: a ``hand_promotion`` accept enters
``process_launcher_accept_review.accept_review_hand_promotion`` directly from
the tool and does not pass this delegation.

NF-2026-03038: ``parallel_overlap_refusal`` drops the ``depends_on`` edges a
prior serialization refusal added before the launch dependency gate runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import core, dependency_autolaunch


def start_dependents_after_accept(repo: Path, task_id: str, result: Any) -> Any:
    """Launch ``task_id``'s now-ready dependents once its accept reply is ok.

    ``source_graph_refresh`` and ``dependency_autolaunch`` land on the reply
    exactly as ``core.mark_done`` reports them.  The accept is already
    committed, so a failure is reported there and never fails the accept.
    """
    if not isinstance(result, dict) or result.get("ok") is not True:
        return result
    try:
        result.update(core.start_dependents_after_accept(repo, task_id))
    except Exception as exc:  # noqa: BLE001 -- a landed accept is never failed by a dependent
        result["dependency_autolaunch"] = {
            "ok": False,
            "error": f"dependency_autolaunch_raised:{type(exc).__name__}:{exc}"[:240],
        }
    return result


def parallel_overlap_refusal(repo: Path, task_id: str) -> str | None:
    """Drop the serialization-added edges for a ``parallel_overlap`` launch.

    ``None`` lets the launch go on (the authored ``depends_on`` still faces the
    dependency gate); a storage failure refuses under the classified
    ``serialization_unrecorded`` reason rather than launching on a card whose
    edges are in an unknown state.
    """
    outcome = dependency_autolaunch.override_launch_serialization(repo, task_id)
    if outcome.get("ok"):
        return None
    return f"serialization_unrecorded:{outcome.get('reason') or 'override_failed'}"
