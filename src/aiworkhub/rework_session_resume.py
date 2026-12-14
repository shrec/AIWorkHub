"""Rework session resume, slice 1 (NF-2026-02519).

A claude_cli rework can resume the predecessor worker's own provider session
with a findings-only prompt instead of paying for a full fresh run.  This
module is pure: it reads only the mappings it is handed, writes nothing, and
never touches the claude CLI's config dir (``CLAUDE_CONFIG_DIR`` is never set
for a worker -- credentials live there; the transcript stays the CLI's own
file in its own store).

Fail closed: any doubt -- a malformed or non-uuid session id, a different task,
an adapter or model change, a different launch cwd, a non-rework launch, or an
exception while deciding -- yields a ``fallback_reason`` and the caller runs
today's fresh full launch.  A fallback is never a launch failure.

The claude CLI keys stored sessions by the launch cwd's project directory, and
every isolated rework runs in a NEW worktree (and a request-scoped home), so a
cwd change is a fallback (``cwd_changed``) in this slice; making resume land
across worktrees is a later slice and never copies transcripts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from os import PathLike
from pathlib import Path
from typing import Any

SCHEMA_ID = "aiworkhub.rework_session_resume.v1"
RESUME_ADAPTER_ID = "claude_cli"
REWORK_PREDECESSOR_SCHEMA_ID = "aiworkhub.rework_predecessor.v1"

SESSION_ID_CHARS = 36
_SESSION_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

FALLBACK_SESSION_MISSING = "session_missing"
FALLBACK_ADAPTER_CHANGED = "adapter_changed"
FALLBACK_MODEL_CHANGED = "model_changed"
FALLBACK_CWD_CHANGED = "cwd_changed"
FALLBACK_NOT_REWORK = "not_rework"
FALLBACK_READ_ONLY = "read_only"
# NF-2026-02671: the provider transcript for the session id is gone.
FALLBACK_TRANSCRIPT_MISSING = "transcript_missing"
FALLBACK_REASONS: tuple[str, ...] = (
    FALLBACK_SESSION_MISSING,
    FALLBACK_ADAPTER_CHANGED,
    FALLBACK_MODEL_CHANGED,
    FALLBACK_CWD_CHANGED,
    FALLBACK_NOT_REWORK,
    FALLBACK_READ_ONLY,
    FALLBACK_TRANSCRIPT_MISSING,
)
# What ``claude --resume <id>`` prints when the transcript is absent.  Defined
# once here for the resumed-run backstop (see NF-2026-02671).
NO_CONVERSATION_SIGNATURE = "No conversation found"

MAX_PREDECESSOR_EVENTS = 256
MAX_INSTRUCTION_CHARS = 8 * 1024
MAX_FINDINGS = 64
MAX_FINDING_CHARS = 2 * 1024
MAX_SCOPE_ITEMS = 128
MAX_SCOPE_ITEM_CHARS = 512
MAX_AMENDMENT_ENTRIES = 8
MAX_AMENDMENT_CHARS = 4 * 1024

DO_NOT_REEXPLORE_LINE = (
    "Do not re-explore the repository: your earlier exploration of this task "
    "is already in this session. Fix only these findings."
)


def valid_session_id(value: Any) -> str | None:
    """Return ``value`` when it is exactly one uuid-shaped session id, else None."""

    if not isinstance(value, str) or len(value) != SESSION_ID_CHARS:
        return None
    if _SESSION_ID_RE.fullmatch(value) is None:
        return None
    return value


def is_rework_card(card: Mapping[str, Any] | None) -> bool:
    """One predicate for "this launch is a rework of a rejected attempt"."""

    return bool(
        isinstance(card, Mapping)
        and (card.get("rework_predecessor") or card.get("review_feedback"))
    )


def predecessor_request_id(card: Mapping[str, Any] | None) -> str:
    """The exact predecessor request id a rework card is pinned to, or ``""``."""

    if not isinstance(card, Mapping):
        return ""
    link = card.get("rework_predecessor")
    if isinstance(link, Mapping) and link.get("schema_id") == REWORK_PREDECESSOR_SCHEMA_ID:
        value = str(link.get("request_id") or "").strip()
        if value:
            return value
    feedback = card.get("review_feedback")
    if isinstance(feedback, Mapping):
        return str(feedback.get("predecessor_request_id") or "").strip()
    return ""


def _event_session_id(event: Mapping[str, Any]) -> str | None:
    usage = event.get("usage")
    if not isinstance(usage, Mapping):
        return None
    init_summary = usage.get("init_summary")
    if not isinstance(init_summary, Mapping):
        return None
    return valid_session_id(init_summary.get("session_id"))


def predecessor_session_record(
    metadata: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project a predecessor request's durable records onto the decision inputs.

    ``metadata`` is the predecessor's request metadata (``task_id``,
    ``adapter_id``, ``model``, ``worker_cwd``); when it is absent each field is
    taken from the newest ledger event that carries it.  ``events`` are the
    predecessor's ledger events, whose terminal ``usage.init_summary.session_id``
    carries the provider session id.  The newest valid id wins; anything
    unreadable is simply absent and the decision falls back.
    """

    bounded = [
        event
        for event in list(events or [])[-MAX_PREDECESSOR_EVENTS:]
        if isinstance(event, Mapping)
    ]
    session_id: str | None = None
    for event in reversed(bounded):
        session_id = _event_session_id(event)
        if session_id is not None:
            break
    source: Mapping[str, Any] = metadata if isinstance(metadata, Mapping) else {}

    def _field(key: str) -> str:
        if isinstance(metadata, Mapping):
            return str(source.get(key) or "")
        for event in reversed(bounded):
            value = event.get(key)
            if isinstance(value, str) and value:
                return value
        return ""

    return {
        "task_id": _field("task_id"),
        "adapter_id": _field("adapter_id"),
        "model": _field("model"),
        "cwd": _field("worker_cwd"),
        "session_id": session_id,
    }


def _decide(
    card: Mapping[str, Any] | None,
    predecessor: Mapping[str, Any] | None,
    adapter_id: str,
    model: str | None,
    cwd: str,
    transcript_exists: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    if not is_rework_card(card) or not predecessor_request_id(card):
        return {"fallback_reason": FALLBACK_NOT_REWORK}
    assert isinstance(card, Mapping)
    if card.get("read_only"):
        # A read-only worker cannot take --resume (resume_session_id_requires_write_worker).
        return {"fallback_reason": FALLBACK_READ_ONLY}
    record = predecessor if isinstance(predecessor, Mapping) else {}
    session_id = valid_session_id(record.get("session_id"))
    task_id = str(card.get("task_id") or "")
    if (
        session_id is None
        or not task_id
        or str(record.get("task_id") or "") != task_id
    ):
        # Never resume a session that belongs to a different task.
        return {"fallback_reason": FALLBACK_SESSION_MISSING}
    if adapter_id != RESUME_ADAPTER_ID or str(record.get("adapter_id") or "") != adapter_id:
        return {"fallback_reason": FALLBACK_ADAPTER_CHANGED}
    if not model or str(record.get("model") or "") != str(model):
        return {"fallback_reason": FALLBACK_MODEL_CHANGED}
    if not cwd or str(record.get("cwd") or "") != str(cwd):
        return {"fallback_reason": FALLBACK_CWD_CHANGED}
    if transcript_exists is not None:
        # NF-2026-02671: the provider no longer has the session (pruned, other
        # host, other config dir) -> ``--resume`` would exit "No conversation
        # found".  A probe that raises or answers anything but True is missing.
        try:
            present = transcript_exists(session_id) is True
        except Exception:  # noqa: BLE001 -- unknown location fails safe to fresh
            present = False
        if not present:
            return {"fallback_reason": FALLBACK_TRANSCRIPT_MISSING}
    return {"resume_session_id": session_id}


def resume_decision(
    card: Mapping[str, Any] | None,
    predecessor_metadata: Mapping[str, Any] | None,
    adapter_id: str,
    model: str | None,
    cwd: str,
    transcript_exists: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """Return ``{"resume_session_id": id}`` or ``{"fallback_reason": reason}``.

    ``predecessor_metadata`` is the projection from
    :func:`predecessor_session_record`.  Reasons are checked in the order
    not_rework, read_only, session_missing (absent/malformed id or another
    task), adapter_changed, model_changed, cwd_changed, transcript_missing.
    ``transcript_exists`` is optional; when given, only an exact ``True`` for
    the session id keeps the resume (see :func:`claude_transcript_probe`).
    Any exception falls back with ``session_missing``: deciding never fails a
    launch.
    """

    try:
        return _decide(card, predecessor_metadata, adapter_id, model, cwd, transcript_exists)
    except Exception:  # noqa: BLE001 -- fail closed to today's fresh run
        return {"fallback_reason": FALLBACK_SESSION_MISSING}


def claude_config_dir(
    home: str | PathLike[str] | None,
    provider_env: Mapping[str, str] | None = None,
) -> Path | None:
    """The Claude config dir a launch will use, or None when it is unknown.

    ``CLAUDE_CONFIG_DIR`` wins only when the provider env really carries it;
    otherwise the CLI keeps its transcripts under ``<home>/.claude``.
    """

    configured = (provider_env or {}).get("CLAUDE_CONFIG_DIR")
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip())
    if home is None or not str(home).strip():
        return None
    return Path(home) / ".claude"


def claude_transcript_probe(
    config_dir: str | PathLike[str] | None,
    cwd: str,
) -> Callable[[str], bool]:
    """Build the probe for ``resume_decision(transcript_exists=...)``.

    The CLI stores a session at ``<config_dir>/projects/<cwd with every
    non-alphanumeric character replaced by "-">/<session_id>.jsonl``.  Only that
    exact file counts; an unknown config dir or cwd, or any OS error, is
    "missing" so the launch runs fresh.
    """

    def _exists(session_id: str) -> bool:
        if config_dir is None or not str(config_dir).strip() or not cwd:
            return False
        valid = valid_session_id(session_id)
        if valid is None:
            return False
        project = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        try:
            return (Path(config_dir) / "projects" / project / f"{valid}.jsonl").is_file()
        except OSError:
            return False

    return _exists


# A resumed provider that cannot find its session exits at once with one short
# error line; a run that did real work writes far more.  Output larger than
# this is never read as a missing-transcript exit.
MAX_MISSING_TRANSCRIPT_OUTPUT_BYTES = 16 * 1024


def fresh_prompt_path(process_dir: str | PathLike[str], request_id: str) -> Path:
    """Where a resumed launch keeps the FULL worker prompt for a fresh relaunch.

    The resumed run's own stdin is the findings-only prompt, which is wrong for
    a session with no history; the full prompt is parked here (0600) beside the
    other relaunch inputs and removed with them.
    """

    return Path(process_dir) / f"{request_id}.fresh-prompt"


def output_signals_missing_transcript(*paths: str | PathLike[str]) -> bool:
    """True when a resumed run's own logs carry the "No conversation found" exit.

    Every log must be readable and small (:data:`MAX_MISSING_TRANSCRIPT_OUTPUT_BYTES`):
    an unreadable or large log means the run may have done work, so the answer
    is False and the caller keeps today's ``worker_failed`` verdict.
    """

    found = False
    for path in paths:
        try:
            with Path(path).open("rb") as handle:
                data = handle.read(MAX_MISSING_TRANSCRIPT_OUTPUT_BYTES + 1)
        except OSError:
            return False
        if len(data) > MAX_MISSING_TRANSCRIPT_OUTPUT_BYTES:
            return False
        if NO_CONVERSATION_SIGNATURE in data.decode("utf-8", errors="replace"):
            found = True
    return found


def strip_resume_args(argv: Any, session_id: str) -> list[str] | None:
    """``argv`` without its one ``--resume <session_id>`` pair, else None.

    The pair must occur exactly once and adjacent (a sandbox wrapper may have
    moved it, so position is not used); anything else refuses the fresh
    relaunch rather than guessing.
    """

    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        return None
    hits = [
        index
        for index in range(len(argv) - 1)
        if argv[index] == "--resume" and argv[index + 1] == session_id
    ]
    if len(hits) != 1 or argv.count("--resume") != 1:
        return None
    return argv[: hits[0]] + argv[hits[0] + 2 :]


def fresh_fallback_record(session_id: str) -> dict[str, Any]:
    """The request-metadata entry written when a resumed run is relaunched fresh."""

    return {
        "schema_id": SCHEMA_ID,
        "resumed": False,
        "resume_fallback_reason": FALLBACK_TRANSCRIPT_MISSING,
        "relaunched_after_resume_session_id": session_id,
    }


def _bounded(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _amendment_lines(card: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    for key in sorted(str(name) for name in card):
        if not key.endswith("_amendments"):
            continue
        history = card.get(key)
        if not isinstance(history, list) or not history:
            continue
        latest = history[-MAX_AMENDMENT_ENTRIES:]
        lines.append(f"- {key}: " + _bounded(_compact(latest), MAX_AMENDMENT_CHARS))
    return lines


def _scope_line(card: Mapping[str, Any], key: str) -> str | None:
    value = card.get(key)
    if not isinstance(value, list):
        return None
    items = [_bounded(str(item), MAX_SCOPE_ITEM_CHARS) for item in value[:MAX_SCOPE_ITEMS]]
    return f"- {key}: " + _compact(items)


def render_findings_only_prompt(
    card: Mapping[str, Any],
    *,
    task_id: str,
    request_id: str = "",
) -> str:
    """The prompt a resumed session receives instead of the full worker prompt.

    It carries the reject findings with their exact ranges (the review
    feedback's instruction and residual identities, bounded), the current
    contract scope plus any contract amendment history, the do-not-re-explore
    line, and the task/request identity lines the worker contract needs.
    """

    feedback = card.get("review_feedback")
    feedback = feedback if isinstance(feedback, Mapping) else {}
    instruction = str(feedback.get("instruction") or "").strip()
    residuals = feedback.get("residual_identities")
    findings = list(residuals) if isinstance(residuals, list) else []
    lines = [
        "REWORK (resumed session): the review rejected your previous attempt at this task.",
        f"task_id: {task_id}",
    ]
    if request_id:
        lines.append(f"request_id: {request_id}")
    predecessor = predecessor_request_id(card)
    if predecessor:
        lines.append(f"predecessor_request_id: {predecessor}")
    lines.append("")
    lines.append("Reject findings (exact ranges as reviewed):")
    if instruction:
        lines.append(_bounded(instruction, MAX_INSTRUCTION_CHARS))
    for finding in findings[:MAX_FINDINGS]:
        text = finding if isinstance(finding, str) else _compact(finding)
        lines.append("- " + _bounded(text, MAX_FINDING_CHARS))
    if len(findings) > MAX_FINDINGS:
        lines.append(f"- ... {len(findings) - MAX_FINDINGS} more findings omitted")
    if not instruction and not findings:
        lines.append("- (no structured findings were recorded; re-check the review reason)")
    lines.append("")
    lines.append("Current contract scope (authoritative; it may have been amended):")
    for key in ("allowed_writes", "required_outputs", "validation"):
        scope = _scope_line(card, key)
        if scope is not None:
            lines.append(scope)
    amendments = _amendment_lines(card)
    if amendments:
        lines.append("Contract amendments since your attempt (latest entries):")
        lines.extend(amendments)
    lines.append("")
    lines.append(DO_NOT_REEXPLORE_LINE)
    lines.append(
        "Edit only allowed_writes, rerun the declared validation, call the exit "
        "preflight, and finish with the same short final message as before."
    )
    return "\n".join(lines) + "\n"


def plan_rework_launch(
    card: Mapping[str, Any] | None,
    *,
    task_id: str,
    request_id: str,
    adapter_id: str,
    model: str | None,
    cwd: str,
    predecessor_metadata: Mapping[str, Any] | None = None,
    predecessor_events: Sequence[Mapping[str, Any]] | None = None,
    load_predecessor_events: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
    transcript_exists: Callable[[str], bool] | None = None,
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Return ``(findings_prompt | None, resume_session_id | None, record)``.

    ``record`` is the request-metadata entry: on resume it names the session
    and the predecessor; otherwise it carries ``resume_fallback_reason``.
    ``load_predecessor_events`` (the launcher's ledger reader) is called only
    for a rework card with a pinned predecessor and only inside the fail-closed
    guard.  ``transcript_exists`` (NF-2026-02671) is the launcher's probe for
    the provider transcript of a session id; see :func:`resume_decision`.
    Never raises.
    """

    record: dict[str, Any] = {"schema_id": SCHEMA_ID}
    try:
        if predecessor_events is None and load_predecessor_events is not None:
            pinned = predecessor_request_id(card) if is_rework_card(card) else ""
            predecessor_events = load_predecessor_events(pinned) if pinned else []
        projected = predecessor_session_record(predecessor_metadata, predecessor_events)
        # The launched task id is authoritative; a card naming another task
        # leaves the decision card without one, so it falls back.
        decision_card = card
        if isinstance(card, Mapping):
            card_task_id = str(card.get("task_id") or task_id)
            decision_card = {**card, "task_id": task_id if card_task_id == task_id else ""}
        decision = resume_decision(
            decision_card, projected, adapter_id, model, cwd,
            transcript_exists=transcript_exists,
        )
        session_id = decision.get("resume_session_id")
        if session_id and isinstance(card, Mapping):
            prompt = render_findings_only_prompt(card, task_id=task_id, request_id=request_id)
            record.update({
                "resumed": True,
                "resume_session_id": session_id,
                "predecessor_request_id": predecessor_request_id(card),
            })
            return prompt, session_id, record
        reason = decision.get("fallback_reason") or FALLBACK_SESSION_MISSING
    except Exception:  # noqa: BLE001 -- fail closed to today's fresh run
        reason = FALLBACK_SESSION_MISSING
    record.update({"resumed": False, "resume_fallback_reason": reason})
    return None, None, record
