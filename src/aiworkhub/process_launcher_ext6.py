"""Quality-review finalization request-state seam (NF-2026-02735).

The quality-review branch of ``process_launcher`` finalization writes the
reviewer card's ``-> review/review_ready`` transition and then decides the
request state from the transition result. That decision lives here, as one
owner, so it can be driven against a real task store without a full launcher.

``task_store._mark_terminal_review_transaction`` reports a repeat write of the
same request's terminal review (a second finalizer pass) as idempotent
success, so a repeat lands on ``review_ready`` here instead of stranding the
request in ``review_pending`` and re-arming the reconciler retry loop.
"""

from __future__ import annotations

from typing import Any, Mapping


def quality_review_request_state(release_result: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(terminal_state, failure)`` for one quality-review transition.

    Fail-closed: only an explicit ``ok`` result is ``review_ready`` (with an
    empty failure); any other result is ``review_pending`` with a bounded,
    named ``review_transition_failed:`` reason.
    """

    if isinstance(release_result, Mapping) and release_result.get("ok") is True:
        return "review_ready", ""
    result = release_result if isinstance(release_result, Mapping) else {}
    detail = str(result.get("stderr") or result.get("stdout") or "")[:300]
    return "review_pending", "review_transition_failed:" + detail
