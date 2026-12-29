"""Policy for provider-free validation-only replays (NF-2026-02253/02254).

One owner for two decisions the reject handler and the recovery transaction
share:

* ``replay_key`` / ``same_failure``: an infrastructure reject with
  ``failure_category=validation_environment`` earns at most ONE automatic
  replay per (task, predecessor request, failure signature).  A replay keeps
  the exact candidate bytes, so the candidate's changed-path digest identifies
  the same predecessor even after a replay request has been pinned in its
  place.  The failure signature is a digest of the terminal failure with its
  volatile identifiers (request ids, digests, long numbers) folded, so the same
  sandbox launch error measured twice yields the same signature.
* ``replay_feedback``: the recovery feedback a validation-only replay records
  when the manager typed none and the card carries no residual reviewer
  feedback.  A replay reruns the declared validation on unchanged bytes, so
  the retained predecessor itself is the actionable instruction.

Only the standard library is imported: ``task_store`` reads this module.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Mapping

KEY_SCHEMA_ID = "aiworkhub.automatic_validation_replay_key.v1"
# Categories whose automatic replay is capped per failure signature.  base_drift
# is not: each drift is a new canonical HEAD, never the same failure.
CAPPED_CATEGORIES: frozenset[str] = frozenset({"validation_environment"})
REPEATED_REFUSAL = "infra_reject_replay_environment_failure_repeated"
SKIP_REASON = "environment_failure_repeated"
# NF-2026-01139: the reject of a validation-only replay replays again for
# base_drift, never onto the HEAD the rejected replay already ran on.
# NF-2026-02929: and for a ``CAPPED_CATEGORIES`` category, bounded by the
# once-per-(candidate, failure signature) cap the recovery enforces.
DRIFT_CATEGORY = "base_drift"
ONE_SHOT_REFUSAL = "rejected_request_was_validation_only_replay"
# NF-2026-02491: a ``validation_only`` reject of a request that was itself a
# validation-only replay (and that no base_drift/validation_environment cause
# lets replay again) is refused before the reject lands.  NF-2026-02929: the
# next step names a call that accepts a validation_failed request -- a reject
# with ``failure_category=validation_environment`` (one capped replay) -- since
# ``aiworkhub_agent_retry_finalization`` refuses validation_failed.
REPLAY_REPEATED_ERROR = "validation_only_replay_repeated"
REPLAY_REPEATED_NEXT_ACTION = "aiworkhub_task_reject_review"
REPLAY_REPEATED_NEXT_ARGUMENTS: Mapping[str, Any] = {
    "failure_category": "validation_environment",
    "validation_only": False,
}
SAME_BASE_REFUSAL = "base_drift_replay_same_base"
# Bounds: the history scan, the failing rows read, and each folded text.
MAX_HISTORY_EVENTS = 256
_MAX_ROWS = 32
_MAX_TEXT_CHARS = 500
_VOLATILE = re.compile(r"[0-9A-Fa-f]{8,}")
_SPACE = re.compile(r"\s+")


def _fold(value: Any) -> str:
    """Bounded text with volatile identifiers and whitespace runs folded."""
    if value is None:
        return ""
    text = _VOLATILE.sub("#", str(value)[: _MAX_TEXT_CHARS * 4])
    return _SPACE.sub(" ", text).strip()[:_MAX_TEXT_CHARS]


def _digest(material: Any) -> str:
    encoded = json.dumps(material, ensure_ascii=True, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def failure_signature(terminal: Mapping[str, Any] | None) -> str:
    """Digest of one terminal failure, stable across identical reruns.

    An absent or unreadable terminal folds to one constant signature, so an
    unknown failure never earns a second replay of the same candidate.
    """
    terminal = terminal if isinstance(terminal, Mapping) else {}
    evidence = terminal.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    rows = evidence.get("validation")
    failing: list[list[Any]] = []
    for row in rows[:_MAX_ROWS] if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        if row.get("timed_out") or row.get("returncode") not in (0, None):
            failing.append(
                [
                    _fold(row.get("declared_command") or row.get("command")),
                    _fold(row.get("returncode")),
                    bool(row.get("timed_out")),
                    _fold(row.get("failure_class")),
                ]
            )
    return _digest(
        {
            "substatus": _fold(terminal.get("substatus")),
            "error": _fold(evidence.get("error") or terminal.get("error")),
            "failing": failing,
        }
    )


def candidate_digest(changed_path_hashes: Any) -> str:
    """Digest of a candidate's changed-path hashes; empty when there are none."""
    if not isinstance(changed_path_hashes, Mapping) or not changed_path_hashes:
        return ""
    return _digest({str(path): str(sha) for path, sha in changed_path_hashes.items()})


def replay_key(
    task_id: str,
    predecessor: Mapping[str, Any] | None,
    terminal: Mapping[str, Any] | None,
    failure_category: str,
) -> dict[str, Any]:
    """The identity one automatic replay is recorded under.

    ``base_oid`` (NF-2026-01040) is the canonical base commit the failing
    validation ran on; empty when the terminal evidence carries none.
    """
    predecessor = predecessor if isinstance(predecessor, Mapping) else {}
    return {
        "schema_id": KEY_SCHEMA_ID,
        "task_id": str(task_id),
        "failure_category": str(failure_category),
        "predecessor_request_id": str(predecessor.get("request_id") or "").strip(),
        "candidate_sha256": candidate_digest(predecessor.get("changed_path_hashes")),
        "failure_signature": failure_signature(terminal),
        "base_oid": base_oid(terminal),
    }


def base_oid(terminal: Mapping[str, Any] | None) -> str:
    """``terminal['evidence']['workspace']['base_oid']`` as a plain string; empty when absent."""
    terminal = terminal if isinstance(terminal, Mapping) else {}
    evidence = terminal.get("evidence")
    workspace = evidence.get("workspace") if isinstance(evidence, Mapping) else None
    value = workspace.get("base_oid") if isinstance(workspace, Mapping) else None
    if value is None or isinstance(value, (Mapping, list, tuple, set)):
        return ""
    return str(value).strip()[:_MAX_TEXT_CHARS]


def same_failure(prior: Any, key: Mapping[str, Any]) -> bool:
    """True when ``prior`` recorded a replay of this candidate for this failure.

    A different non-empty canonical base on both sides is a new failure (the
    base moved, NF-2026-01040).  When either side lacks a base -- including a
    key recorded before ``base_oid`` existed -- the comparison is unchanged,
    so an unknown base never earns an extra replay.
    """
    if not isinstance(prior, Mapping) or prior.get("schema_id") != KEY_SCHEMA_ID:
        return False
    if any(
        prior.get(field) != key.get(field)
        for field in ("task_id", "failure_category", "failure_signature")
    ):
        return False
    prior_base = str(prior.get("base_oid") or "").strip()
    key_base = str(key.get("base_oid") or "").strip()
    if prior_base and key_base and prior_base != key_base:
        return False
    return any(
        bool(key.get(field)) and prior.get(field) == key.get(field)
        for field in ("predecessor_request_id", "candidate_sha256")
    )


def base_drift_replay_refusal(rejection: Mapping[str, Any] | None) -> str | None:
    """Why the reject of a validation-only replay may not replay again, or None.

    The one owner of the replay-of-replay decision: the reject handler and the
    recovery transaction both ask it.

    NF-2026-02929: a ``CAPPED_CATEGORIES`` reject (validation_environment)
    answers None, so the replay starts; the recovery's once-per-(candidate,
    failure signature) cap then refuses the same failure measured again
    (``REPEATED_REFUSAL``, reported as ``SKIP_REASON:<category>``).

    NF-2026-01139: base_drift replays again only onto a new canonical HEAD.
    The reject's git proof pins both sides:
    ``base_drift_proof['base_oid']`` is the base the rejected replay's own
    terminal recorded (the same workspace field ``base_oid`` reads) and
    ``head_oid`` is the canonical HEAD it was proven against.  Equal means this
    candidate already ran on this HEAD (``SAME_BASE_REFUSAL``); either side
    unknown, or any other category (absent or unknown included), keeps the
    one-shot refusal.
    """
    rejection = rejection if isinstance(rejection, Mapping) else {}
    category = rejection.get("failure_category")
    if isinstance(category, str) and category in CAPPED_CATEGORIES:
        return None
    if category != DRIFT_CATEGORY:
        return ONE_SHOT_REFUSAL
    proof = rejection.get("base_drift_proof")
    proof = proof if isinstance(proof, Mapping) else {}
    # The proof's base is the run's workspace base: read it with ``base_oid``.
    ran_on = base_oid({"evidence": {"workspace": {"base_oid": proof.get("base_oid")}}})
    head = base_oid({"evidence": {"workspace": {"base_oid": proof.get("head_oid")}}})
    if not head or not ran_on:
        return ONE_SHOT_REFUSAL
    if ran_on == head:
        return SAME_BASE_REFUSAL
    return None


def repeated_replay_refusal(
    card: Mapping[str, Any],
    terminal_disposition: str,
    rejected_request_id: str,
    review_request_id: str,
    validation_only: bool,
    refusal_reply: Callable[[str], dict[str, Any]],
) -> dict[str, Any] | None:
    """The refusal for a ``validation_only`` reject of a request that was a replay, or None.

    NF-2026-02491: decided before the reject's first write, so the card stays in
    review.  A cause that may replay on its own terms (base_drift /
    validation_environment) gets None here and is decided after the reject by
    ``base_drift_replay_refusal`` and the recovery's per-signature cap.  The
    owner of "this reject judged a replay" (``mark_rejected_replay``) answers
    on a throwaway card, so the predicate is never restated here.

    NF-2026-02929: the refusal's ``next_action`` is a reject with
    ``failure_category=validation_environment`` (``next_action_arguments``),
    a call that accepts a validation_failed request and earns one capped
    replay; a failure that is not environmental needs a relaunch instead.
    """
    from . import accept_failure_cause  # local: keeps this policy import-light

    if not validation_only or terminal_disposition in (
        accept_failure_cause.INFRA_REJECT_REPLAY_CATEGORIES
    ):
        return None
    probe: dict[str, Any] = {
        "rejection_disposition": {},
        "validation_only_replay_authorization": card.get("validation_only_replay_authorization"),
    }
    accept_failure_cause.mark_rejected_replay(
        probe, terminal_disposition, rejected_request_id, review_request_id, validation_only=True
    )
    if probe["rejection_disposition"].get("rejected_validation_only_replay") is not True:
        return None
    return {
        **refusal_reply(REPLAY_REPEATED_ERROR),
        "error": REPLAY_REPEATED_ERROR,
        "next_action": REPLAY_REPEATED_NEXT_ACTION,
        "next_action_arguments": dict(REPLAY_REPEATED_NEXT_ARGUMENTS),
    }


def replay_feedback(predecessor_request_id: str) -> str:
    """Recovery feedback for a validation-only replay that was given none."""
    return (
        "Validation-only replay of the retained predecessor "
        f"{str(predecessor_request_id).strip()}: rerun the card's declared "
        "validation on its unchanged candidate."
    )


# NF-2026-03260: a validation-only return names no code change, so the terminal
# evidence's ``candidate_code`` verdict is not the cause it judged.  Its own
# ``failure_category_source`` value keeps it apart from every other source.
VALIDATION_ONLY_REPLAY_SOURCE = "validation_only_replay"
VALIDATION_ONLY_REPLAY_DEFAULT_CATEGORY = "validation_environment"


def validation_only_replay_pin(
    category: str,
    source: str,
    *,
    applies: bool,
    base_red: Callable[[], bool],
) -> tuple[str, str]:
    """``(category, source)`` a reject pins, reclassifying a validation-only replay.

    ``applies`` is true only for a ``validation_only`` reject to ``pending`` that
    names no category and has no failed-accept category: an explicit or accept
    category keeps its own value and source.  Only ``candidate_code`` is
    replaced (``provider_runtime`` and the rest stay).  ``base_red`` reads the
    base triage evidence already recorded for the rejected request and runs
    nothing; it answers True only when that evidence proves the failure red on
    its base, and is asked only when a replacement is due.  Any other answer
    (including an unreadable one) yields ``validation_environment``.
    """
    if not applies or category != "candidate_code":
        return category, source
    try:
        red = base_red() is True
    except Exception:  # noqa: BLE001 -- unreadable evidence is not base-red
        red = False
    return (
        DRIFT_CATEGORY if red else VALIDATION_ONLY_REPLAY_DEFAULT_CATEGORY,
        VALIDATION_ONLY_REPLAY_SOURCE,
    )


# NF-2026-02986: a blocking quality-gate check that fails in a test file the
# candidate did not touch is a red base or a flake, never the worker's code:
# the card earns one validation-only replay under this category (capped per
# failure signature like any other ``CAPPED_CATEGORIES`` reject).
BASE_RED_OR_FLAKE = "base_red_or_flake"
GATE_FLAKE_CATEGORY = "validation_environment"
GATE_FLAKE_CANONICAL_CHANGED = "canonical_changed_since_base"
GATE_FLAKE_ISOLATED_PASSED = "isolated_rerun_passed"
# Refusals: each keeps today's auto-return (fail closed).
GATE_FLAKE_NO_FILE = "gate_failing_file_unnamed"
GATE_FLAKE_CHANGED_PATHS_UNKNOWN = "candidate_changed_paths_unknown"
GATE_FLAKE_FILE_CHANGED_BY_CANDIDATE = "gate_failing_file_changed_by_candidate"
GATE_FLAKE_UNPROVEN = "neither_canonical_change_nor_isolated_pass"


def gate_flake_verdict(
    failing_file: str,
    changed_paths: Any,
    canonical_changed: bool | None,
    isolated_passed: bool | None,
) -> tuple[bool, str]:
    """(replay, reason) for one gate failure in ``failing_file``.

    Replay only when the file is named, the candidate's changed paths are
    known and exclude it, and canonical HEAD changed it since the candidate's
    base OR one isolated rerun of just that file passed on the candidate tree.
    ``None`` (unknown) is never a yes: unknown keeps the auto-return.
    """
    path = str(failing_file or "").strip()
    if not path:
        return False, GATE_FLAKE_NO_FILE
    if not isinstance(changed_paths, (set, frozenset, list, tuple)) or not changed_paths:
        return False, GATE_FLAKE_CHANGED_PATHS_UNKNOWN
    if path in {str(item).strip().replace("\\", "/") for item in changed_paths}:
        return False, GATE_FLAKE_FILE_CHANGED_BY_CANDIDATE
    if canonical_changed is True:
        return True, GATE_FLAKE_CANONICAL_CHANGED
    if isolated_passed is True:
        return True, GATE_FLAKE_ISOLATED_PASSED
    return False, GATE_FLAKE_UNPROVEN


def gate_timeout_verdict(blockers: Any, rows: Any) -> bool:
    """NF-2026-03025: True only when every blocking gate check ran out of time.

    A check that only timed out says nothing about the candidate's code, so a
    gate-only failure made solely of such checks takes the validation-only
    replay. ``rows`` maps check id to its ``quality_gate.checks`` row. Anything
    unreadable is never a timeout: no blockers, a blocker without a mapping
    row, or a ``timed_out`` that is not the boolean ``True`` keeps today's
    behaviour, and so does one real red check among the timed-out ones.
    """
    if not isinstance(blockers, (list, tuple)) or not blockers or not isinstance(rows, Mapping):
        return False
    for check_id in blockers:
        row = rows.get(str(check_id))
        if not isinstance(row, Mapping) or row.get("timed_out") is not True:
            return False
    return True


# NF-2026-02808: a pytest-xdist worker that hangs at session start (the stdlib
# ``platform`` WMI query inside the Windows AppContainer lane) dumps its stacks
# through faulthandler and exits before any test node is collected.  That says
# nothing about the candidate's tests: it is environmental.
ENVIRONMENT_FAILURE_CLASS = "validation_environment"
_FAULTHANDLER_DUMP = ("most recent call first", "timeout (")
# The xdist worker function that queries platform() at session start.  A test
# hanging later also has xdist/execnet frames, so only this proves startup.
_XDIST_STARTUP_FRAME = "in getinfodict"
_TEST_NODE_EVIDENCE = re.compile(
    r"\.py::|\b[1-9]\d* (?:passed|failed|error|errors|skipped|xfailed|xpassed)\b"
    r"|collected [1-9]\d* item|^(?:failed|error) ",
    re.MULTILINE,
)


def xdist_startup_hang(diagnostic: Any) -> bool:
    """True when ``diagnostic`` is a faulthandler dump inside xdist worker startup.

    All three must hold: a faulthandler stack dump, the xdist worker's
    session-start frame, and no sign that any test node was collected, passed or
    failed.  Anything else (including an unreadable diagnostic) is False, so an
    unknown failure stays a test failure.
    """
    if not isinstance(diagnostic, str) or not diagnostic:
        return False
    text = diagnostic[-65536:].lower()
    if not any(marker in text for marker in _FAULTHANDLER_DUMP):
        return False
    if "most recent call first" not in text:
        return False
    if _XDIST_STARTUP_FRAME not in text:
        return False
    return _TEST_NODE_EVIDENCE.search(text) is None


def replay_evidence_for_path(
    authorization: dict[str, Any] | None,
    relative: str,
    raw_sha256: str | None,
    *,
    task_id: str,
    actor: str,
    predecessor_request_id: str,
    claim_epoch: int | None,
) -> dict[str, Any] | None:
    """Return evidence only for an exact, single-episode replay authorization."""
    if not isinstance(authorization, dict):
        return None
    if authorization.get("one_episode_binding") is not True:
        return None
    if not task_id or str(authorization.get("task_id") or "") != task_id:
        return None
    if not actor or str(authorization.get("actor") or "") != actor:
        return None
    if not predecessor_request_id or str(
        authorization.get("predecessor_request_id") or ""
    ) != predecessor_request_id:
        return None
    if claim_epoch is None:
        return None
    try:
        authorized_epoch = int(authorization.get("next_claim_epoch"))
    except (TypeError, ValueError):
        return None
    if authorized_epoch != int(claim_epoch):
        return None
    pinned_hashes = authorization.get("changed_path_hashes")
    if not isinstance(pinned_hashes, dict):
        return None
    pinned_hash = pinned_hashes.get(relative)
    if not pinned_hash or not raw_sha256 or pinned_hash != raw_sha256:
        return None
    return {
        "schema_id": "aiworkhub.validation_only_replay_evidence.v1",
        "path": relative,
        "sha256": raw_sha256,
        "task_id": task_id,
        "actor": actor,
        "predecessor_request_id": predecessor_request_id,
        "claim_epoch": int(claim_epoch),
        "authorized_at": authorization.get("authorized_at"),
    }
