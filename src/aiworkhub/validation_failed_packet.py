"""Compact ``aiworkhub.validation_failed_packet.v1`` for a validation_failed card.

Diagnosing a red card otherwise needs task_show/review_packet (10-40 KB). The
packet keeps only what a manager reads: the failing command, its exit code and
role, the failing node ids, a short output tail and a pointer to the full log.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import core, task_store
from .validation_output_distill import _parse_node_line

SCHEMA_ID = "aiworkhub.validation_failed_packet.v1"
MAX_PACKET_BYTES = 4096
_TAIL_MAX_BYTES = 2048
_TAIL_MIN_BYTES = 256
_NODEIDS_MAX = 10
_NODEIDS_CAPPED = 3
_COMMAND_MAX_BYTES = 512
_NODEID_MAX_BYTES = 256
_DIRTY_PATHS_MAX = 20
_DIRTY_PATH_MAX_BYTES = 256
DIRTY_AT_SEED_HINT = (
    "These canonical files held uncommitted owner edits when the workspace was seeded"
    " and may cause the failure; check them before changing your own code."
)
_LOG_MANIFEST_PARTS = (
    ".aiworkhub", "runtime", "process_logs", "processes", "attempt-artifacts",
)
_NODEID_RE = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)


def canonical_json(packet: dict[str, Any]) -> str:
    return json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _packet_bytes(packet: dict[str, Any]) -> int:
    return len(canonical_json(packet).encode("utf-8"))


def _last_bytes(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[-limit:].decode("utf-8", errors="ignore")


def _first_bytes(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", errors="ignore")


def _terminal_substatus(card: dict[str, Any]) -> str:
    direct = card.get("terminal_substatus")
    if direct:
        return str(direct)
    review = card.get("terminal_review")
    if isinstance(review, dict):
        return str(review.get("substatus") or "")
    return ""


def _add_nodeid(nodeids: list[str], raw: Any) -> None:
    """Append one bounded, deduplicated id; non-strings and empty entries are skipped."""
    if not isinstance(raw, str) or len(nodeids) >= _NODEIDS_MAX:
        return
    nodeid = _first_bytes(raw.strip(), _NODEID_MAX_BYTES)
    if nodeid and nodeid not in nodeids:
        nodeids.append(nodeid)


def _digest_nodeids(row: dict[str, Any]) -> list[str]:
    """Ids from ``pytest_failure_digest`` (full-stream parse): ``failures[*].test``, then ``nodeids``."""
    digest = row.get("pytest_failure_digest")
    if not isinstance(digest, dict):
        return []
    found: list[str] = []
    failures = digest.get("failures")
    for item in failures if isinstance(failures, list) else []:
        if isinstance(item, dict):
            _add_nodeid(found, item.get("test"))
    extra = digest.get("nodeids")
    for item in extra if isinstance(extra, list) else []:
        _add_nodeid(found, item)
    return found


def _failed_tests_nodeids(row: dict[str, Any]) -> list[str]:
    """Ids from host-stage ``failed_tests`` lines: ``FAILED|ERROR <id>[ - message]``."""
    entries = row.get("failed_tests")
    found: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, str):
            continue
        # Not stripped on the right yet: a bare ``FAILED `` must still lose its prefix.
        text = entry.lstrip()
        for prefix in ("FAILED", "ERROR"):
            if text == prefix or text.startswith(prefix + " "):
                text = text[len(prefix):]
                break
        plain = text.partition(" - ")[0].strip()
        parsed = _parse_node_line("FAILED " + text.lstrip()) if plain else None
        if parsed and len(parsed) > len(plain) and parsed.startswith(plain):
            plain = parsed
        _add_nodeid(found, plain)
    return found


def _row_nodeids(row: dict[str, Any], stdout_tail: str, stderr_tail: str) -> list[str]:
    """Digest ids, then ``failed_tests`` ids, then the tail regex; deduplicated and capped."""
    nodeids: list[str] = []
    for source in (_digest_nodeids(row), _failed_tests_nodeids(row)):
        for nodeid in source:
            _add_nodeid(nodeids, nodeid)
    for match in _NODEID_RE.finditer(stdout_tail + "\n" + stderr_tail):
        _add_nodeid(nodeids, match.group(1))
    return nodeids


def _stream_tail(stderr_tail: str, stdout_tail: str) -> str:
    """The one failure-tail bound: stderr, then stdout, the last ``_TAIL_MAX_BYTES``."""
    return _last_bytes("\n".join(part for part in (stderr_tail, stdout_tail) if part), _TAIL_MAX_BYTES)


# NF-2026-03071: a row's ``failure_excerpt`` (the cause lines the host stage
# read from the full output) leads the tail, separated from the plain stream
# tail by this mark, so every later cut can keep the cause and shorten the
# stream tail first.
TAIL_CAUSE_MARK = "\n-- tail --\n"


def _excerpt_head(excerpt: str, budget: int) -> str:
    """The whole leading lines of ``excerpt`` within ``budget`` bytes, else its first bytes."""
    head = _first_bytes(excerpt, budget)
    if head == excerpt or excerpt.startswith(head + "\n") or "\n" not in head:
        return head
    return head.rsplit("\n", 1)[0]


def _compose_tail(excerpt: str, stream: str, limit: int) -> str:
    """``excerpt`` head first, then the mark and the last bytes of ``stream``, in ``limit`` bytes.

    The excerpt keeps its first whole lines: at least three quarters of the
    room, and always its whole first line when that fits; the plain stream
    tail is what shrinks first.
    """
    if not stream:
        return _excerpt_head(excerpt, limit)
    room = max(0, limit - len(TAIL_CAUSE_MARK.encode("utf-8")))
    first_line = len(excerpt.split("\n", 1)[0].encode("utf-8"))
    budget = min(room, max(room - len(stream.encode("utf-8")), room * 3 // 4, first_line))
    head = _excerpt_head(excerpt, budget)
    rest = room - len(head.encode("utf-8"))
    if rest <= 0:
        return head
    return head + TAIL_CAUSE_MARK + _last_bytes(stream, rest)


def cut_tail(tail: str, limit: int) -> str:
    """Bound a packet tail to ``limit`` bytes; a leading failure excerpt survives the cut.

    A tail without :data:`TAIL_CAUSE_MARK` is cut exactly like ``_last_bytes``.
    """
    head, mark, stream = tail.partition(TAIL_CAUSE_MARK)
    if not mark or not head:
        return _last_bytes(tail, limit)
    return _compose_tail(head, stream, limit)


def _excerpt_tail(row: dict[str, Any], tail: str) -> str:
    """``tail`` led by the row's bounded ``failure_excerpt``; ``tail`` itself when it has none."""
    excerpt = row.get("failure_excerpt")
    if not isinstance(excerpt, str) or not excerpt.strip():
        return tail
    return _compose_tail(excerpt.strip(), tail, _TAIL_MAX_BYTES)


def _failing_row(row: dict[str, Any], index: int, roles: list[Any]) -> dict[str, Any]:
    stderr_tail = str(row.get("stderr_tail") or "")
    stdout_tail = str(row.get("stdout_tail") or "")
    nodeids = _row_nodeids(row, stdout_tail, stderr_tail)
    role = row.get("behavioral_role")
    if not role and index < len(roles):
        role = roles[index]
    command = str(row.get("declared_command") or row.get("command") or "")
    duration = row.get("duration_s")
    if duration is None:
        duration = row.get("duration")
    return {
        "command": _first_bytes(command, _COMMAND_MAX_BYTES),
        "role": role or None,
        "exit_code": row.get("returncode"),
        "duration_s": duration,
        "timed_out": bool(row.get("timed_out")),
        "failing_nodeids": nodeids,
        "tail": _excerpt_tail(row, _stream_tail(stderr_tail, stdout_tail)),
    }


# NF-2026-02940: a host validation stage that failed a build step (a host
# command, or a process a stage step ran, e.g. the tree's native build) is a
# failing entry too, so the rework reason carries the compiler output. Read
# from this evidence key when the finalizer copied the stage result there,
# else from the request's own persisted stage result.
HOST_STAGE_EVIDENCE_KEY = "host_validation_stage"
HOST_STAGE_COMMAND_PREFIX = "host_stage:"
HOST_STAGE_SOURCE = "host_stage"
_HOST_STAGE_FAILED_STATES = ("failed", "error")


def _host_stage_result(
    evidence: dict[str, Any], request_id: str, repo_root: str | Path | None
) -> dict[str, Any] | None:
    """The stage result for ``request_id``; ``None`` when absent, unreadable or another request's."""
    result = evidence.get(HOST_STAGE_EVIDENCE_KEY)
    if not isinstance(result, dict) and repo_root is not None and request_id:
        try:
            from . import host_validation_stage

            result = host_validation_stage.read_result(repo_root, request_id)
        except Exception:  # noqa: BLE001 -- an unreadable stage result adds no entry, never a pass
            return None
    if not isinstance(result, dict):
        return None
    owner = result.get("request_id")
    if owner and request_id and str(owner) != request_id:
        return None
    return result


def _argv_text(row: dict[str, Any]) -> str:
    argv = row.get("declared_argv") or row.get("argv")
    if isinstance(argv, list) and argv:
        return " ".join(str(part) for part in argv)
    return str(row.get("argv0") or "")


def _host_entry(row: dict[str, Any], command: str) -> dict[str, Any]:
    stderr_tail = str(row.get("stderr_tail") or "")
    stdout_tail = str(row.get("stdout_tail") or "")
    tail = _stream_tail(stderr_tail, stdout_tail)
    if not tail:
        # A workspace_prepare receipt keeps only the combined ``output_tail``.
        tail = _last_bytes(str(row.get("output_tail") or row.get("error") or ""), _TAIL_MAX_BYTES)
    return {
        "command": _first_bytes(command, _COMMAND_MAX_BYTES),
        "role": None,
        "exit_code": row.get("returncode"),
        "duration_s": row.get("duration_seconds"),
        "timed_out": bool(row.get("timed_out")),
        "failing_nodeids": _row_nodeids(row, stdout_tail or tail, stderr_tail),
        # NF-2026-03071: the row's failure_excerpt (the cause) leads the tail.
        "tail": _excerpt_tail(row, tail),
        # Not a declared validation command: never rerun on the base commit.
        "source": HOST_STAGE_SOURCE,
    }


def _row_red(row: dict[str, Any]) -> bool:
    return bool(row.get("timed_out")) or row.get("returncode") not in (0, None)


def host_stage_failing(result: dict[str, Any] | None, *, include_commands: bool = True) -> list[dict[str, Any]]:
    """Failing entries for a failed host stage: each red host command, then a failed step's process.

    A row the host itself killed for resources (``failure_class``
    ``resource_exhausted``) never judged the candidate and adds nothing; a
    failed step without a process receipt (no non-zero ``returncode``) is a
    stage error, not a build failure, and adds nothing either.
    ``include_commands=False`` lists the failed step only: the host command
    rows were already judged into the validation rows (env-skip lane).
    """
    if not isinstance(result, dict) or str(result.get("state") or "") not in _HOST_STAGE_FAILED_STATES:
        return []
    from .hub_resource_queue import RESOURCE_EXHAUSTED

    entries: list[dict[str, Any]] = []
    rows = result.get("host_commands") if include_commands else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("failure_class") != RESOURCE_EXHAUSTED and _row_red(row):
            entries.append(_host_entry(row, _argv_text(row) or HOST_STAGE_COMMAND_PREFIX + "host_commands"))
    step = result.get("failed_step")
    if isinstance(step, dict) and step.get("returncode") not in (0, None):
        command = HOST_STAGE_COMMAND_PREFIX + str(step.get("step") or "unknown")
        argv = _argv_text(step)
        entries.append(_host_entry(step, f"{command} {argv}" if argv else command))
    return entries


QUALITY_GATE_KIND = "quality_gate"


def quality_gate_failing(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    """One failing entry per blocking quality-gate check whose row says ``failed``.

    Blocker ids and bounded messages come from
    ``validation_auto_rework.quality_gate_blockers`` (the one gate reader); the
    check's own row is looked up by id only for its status and command. The
    command is the check's ``command`` when it has one, else empty.
    """
    from . import validation_auto_rework

    gate = evidence.get("quality_gate")
    checks = gate.get("checks") if isinstance(gate, dict) else None
    rows: dict[str, dict[str, Any]] = {}
    for row in checks if isinstance(checks, list) else []:
        if isinstance(row, dict):
            rows.setdefault(str(row.get("check_id") or ""), row)
    entries: list[dict[str, Any]] = []
    for blocker in validation_auto_rework.quality_gate_blockers(evidence):
        row = rows.get(blocker["check_id"])
        if row is None or str(row.get("status") or "") != "failed":
            continue
        command = row.get("command")
        entries.append(
            {
                "command": _first_bytes(command, _COMMAND_MAX_BYTES) if isinstance(command, str) else "",
                "role": None,
                "exit_code": None,
                "duration_s": None,
                "timed_out": False,
                "failing_nodeids": [],
                "tail": _last_bytes(blocker["message"], _TAIL_MAX_BYTES),
                "check_id": blocker["check_id"],
                "kind": QUALITY_GATE_KIND,
                # Not a declared validation command: never rerun on the base commit.
                "source": QUALITY_GATE_KIND,
            }
        )
    return entries


def _log_ref(request_id: str, repo_root: str | Path | None) -> dict[str, Any]:
    relative = "/".join((*_LOG_MANIFEST_PARTS, request_id, "manifest.json"))
    digest = None
    if repo_root is not None and request_id:
        manifest = Path(repo_root).joinpath(*_LOG_MANIFEST_PARTS, request_id, "manifest.json")
        try:
            if manifest.is_file():
                digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        except OSError:
            digest = None
    return {"path": relative, "sha256": digest}


def _bound(packet: dict[str, Any], tails: list[str]) -> dict[str, Any]:
    """Shrink ``packet`` to MAX_PACKET_BYTES: halve tails, cap node ids, drop tails, drop rows."""

    failing = packet["failing"]
    if _packet_bytes(packet) <= MAX_PACKET_BYTES:
        return packet
    packet["truncated"] = True
    limit = _TAIL_MAX_BYTES
    while limit > _TAIL_MIN_BYTES and _packet_bytes(packet) > MAX_PACKET_BYTES:
        limit = max(_TAIL_MIN_BYTES, limit // 2)
        for entry, tail in zip(failing, tails):
            # NF-2026-03071: a leading failure excerpt is kept; the stream tail shrinks.
            entry["tail"] = cut_tail(tail, limit)
    if _packet_bytes(packet) > MAX_PACKET_BYTES:
        for entry in failing:
            entry["failing_nodeids"] = entry["failing_nodeids"][:_NODEIDS_CAPPED]
    dirty = packet.get("dirty_at_seed")
    if isinstance(dirty, dict):
        # The count and the hint survive; only listed paths are dropped.
        # Dirty paths go before any failing tail is cleared.
        while dirty["paths"] and _packet_bytes(packet) > MAX_PACKET_BYTES:
            dirty["paths"].pop()
            dirty["truncated"] = True
    if _packet_bytes(packet) > MAX_PACKET_BYTES:
        for entry in failing:
            entry["tail"] = ""
    omitted = 0
    while len(failing) > 1 and _packet_bytes(packet) > MAX_PACKET_BYTES:
        failing.pop()
        omitted += 1
        packet["failing_omitted"] = omitted
    return packet


def _dirty_at_seed(evidence: dict[str, Any]) -> dict[str, Any] | None:
    """Bounded ``workspace.dirty_at_seed`` summary, or ``None`` when empty or absent."""
    workspace = evidence.get("workspace")
    raw = workspace.get("dirty_at_seed") if isinstance(workspace, dict) else None
    if not isinstance(raw, list):
        return None
    paths = sorted({item for item in raw if isinstance(item, str) and item})
    if not paths:
        return None
    listed: list[str] = []
    shortened = False
    for path in paths[:_DIRTY_PATHS_MAX]:
        bounded = _first_bytes(path, _DIRTY_PATH_MAX_BYTES)
        shortened = shortened or bounded != path
        # Two long paths sharing a prefix shorten to one entry, listed once.
        if bounded not in listed:
            listed.append(bounded)
    return {
        "paths": listed,
        "count": len(paths),
        "truncated": len(paths) > _DIRTY_PATHS_MAX or shortened,
    }


def _latest_event_payload(repo_root: str | Path, task_id: str, event: str) -> dict[str, Any] | None:
    """The card's newest ``event`` payload, read-only; ``None`` when absent or unreadable."""
    from . import sqlite_readonly

    if not task_id:
        return None
    try:
        db_path = task_store.canonical_db_path(Path(repo_root))
        if not Path(db_path).is_file():
            return None
        conn = sqlite_readonly.connect_readonly(db_path)
        try:
            row = conn.execute(
                "SELECT payload_json FROM task_events WHERE task_id = ? AND event = ?"
                " ORDER BY event_id DESC LIMIT 1",
                (str(task_id), event),
            ).fetchone()
        finally:
            conn.close()
        payload = json.loads(row[0]) if row else None
    except Exception:  # noqa: BLE001 -- an unreadable event is absent, never a state
        return None
    return payload if isinstance(payload, dict) else None


def auto_rework_receipt(repo_root: str | Path, task_id: str, request_id: str) -> dict[str, Any] | None:
    """The latest validation_auto_rework receipt for ``request_id``, read-only.

    ``None`` when the store is absent or unreadable, or the latest receipt
    belongs to another request: the packet then simply carries no state.
    """
    from . import validation_auto_rework

    if not request_id:
        return None
    payload = _latest_event_payload(repo_root, task_id, validation_auto_rework.EVENT)
    if payload is None or str(payload.get("request_id") or "") != request_id:
        return None
    return payload


def last_decline_reason(repo_root: str | Path, task_id: str) -> str | None:
    """Why the card was last not relaunched (any request), or ``None``."""
    from . import validation_auto_rework

    payload = _latest_event_payload(repo_root, task_id, validation_auto_rework.DECLINE_EVENT)
    return str((payload or {}).get("reason") or "") or None


def accepted_card(card: dict[str, Any]) -> bool:
    """True when ``card`` is finished (or archived) WITH ``accept_evidence`` (NF-2026-02800).

    A validation_failed card accepted through a manager correction keeps its
    red ``terminal_review``; it renders as the accepted card, never its packet.
    A finished card without ``accept_evidence`` is not accepted and stays red.
    """
    return task_store.canonical_status(card) in {"finished", "archived"} and isinstance(
        card.get("accept_evidence"), dict
    )


def build_packet(card: dict[str, Any], repo_root: str | Path | None = None) -> dict[str, Any] | None:
    if not isinstance(card, dict) or _terminal_substatus(card) != "validation_failed":
        return None
    if accepted_card(card):
        return None
    review = card.get("terminal_review")
    review = review if isinstance(review, dict) else {}
    evidence = review.get("evidence")
    request_id = str(review.get("request_id") or "")
    receipt = (
        auto_rework_receipt(repo_root, str(card.get("task_id") or ""), request_id)
        if repo_root is not None
        else None
    )
    decline_reason = (
        last_decline_reason(repo_root, str(card.get("task_id") or ""))
        if repo_root is not None
        else None
    )
    return packet_from_evidence(
        task_id=card.get("task_id"),
        request_id=request_id,
        evidence=evidence if isinstance(evidence, dict) else {},
        roles=card.get("validation_roles"),
        repo_root=repo_root,
        auto_rework_receipt=receipt,
        decline_reason=decline_reason,
    )


def packet_from_evidence(
    *,
    task_id: Any,
    request_id: str,
    evidence: dict[str, Any],
    roles: Any,
    repo_root: str | Path | None = None,
    auto_rework_receipt: dict[str, Any] | None = None,
    decline_reason: str | None = None,
) -> dict[str, Any]:
    """The packet from terminal evidence alone (also used before the card is written)."""
    validation = evidence.get("validation")
    rows = [row for row in validation if isinstance(row, dict)] if isinstance(validation, list) else []
    roles = roles if isinstance(roles, list) else []
    failing: list[dict[str, Any]] = []
    tails: list[str] = []
    for index, row in enumerate(rows):
        if _row_red(row):
            entry = _failing_row(row, index, roles)
            failing.append(entry)
            tails.append(entry["tail"])
    red_rows = len(failing)
    # NF-2026-02940: a failed host-stage build step; a host row already
    # appended to the validation rows (env-skip lane) is not listed twice.
    host_result = _host_stage_result(evidence, request_id, repo_root)
    if host_result is not None:
        from .host_validation_stage import ENV_SKIP_RUN_KEY

        judged = any(row.get("lane") == ENV_SKIP_RUN_KEY for row in rows)
        listed = {entry["command"] for entry in failing}
        listed.update(_first_bytes(_argv_text(row), _COMMAND_MAX_BYTES) for row in rows if _row_red(row))
        for entry in host_stage_failing(host_result, include_commands=not judged):
            if entry["command"] not in listed:
                listed.add(entry["command"])
                failing.append(entry)
                tails.append(entry["tail"])
    # NF-2026-02985: a card red only because a blocking quality-gate check
    # failed lists that check; a red row or host step already names the failure.
    if not failing:
        listed = set()
        for entry in quality_gate_failing(evidence):
            if entry["command"] and entry["command"] in listed:
                continue
            listed.add(entry["command"])
            failing.append(entry)
            tails.append(entry["tail"])
    hashes = evidence.get("changed_path_hashes")
    packet: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "task_id": task_id,
        "request_id": request_id or None,
        "candidate_sha256": core._evidence_identity(hashes)[1] if hashes is not None else None,
        "failing": failing,
        "passing_count": len(rows) - red_rows,
        "log_ref": _log_ref(request_id, repo_root),
    }
    # NF-2026-01922: a validation_failed that reaches the manager says how many
    # mechanical auto-returns this card already had.
    auto_rework = evidence.get("validation_auto_rework")
    if isinstance(auto_rework, dict):
        # An unreadable history is unknown (None), never reported as zero.
        prior = auto_rework.get("prior_auto_returns")
        packet["prior_auto_returns"] = prior if isinstance(prior, int) and not isinstance(prior, bool) else None
        packet["auto_rework_decision"] = str(auto_rework.get("cause") or "")[:64] or None
    # NF-2026-01923: why a planned auto-return did not rework the card (for
    # instance ``environment_blocked``: the command fails on the base commit
    # too) and the NeedFix it was filed under.
    if isinstance(auto_rework_receipt, dict) and auto_rework_receipt.get("state"):
        packet["auto_rework_state"] = str(auto_rework_receipt.get("state"))[:64]
        needfix_id = auto_rework_receipt.get("needfix_id")
        packet["needfix_id"] = str(needfix_id)[:64] if needfix_id else None
    # NF-2026-02835: why the card was last not relaunched.
    if decline_reason:
        packet["auto_rework_decline_reason"] = str(decline_reason)[:64]
    # NF-2026-01042: canonical files that held the owner's uncommitted edits
    # when the workspace was seeded may be what fails; say so.
    dirty = _dirty_at_seed(evidence)
    if dirty is not None:
        packet["dirty_at_seed"] = dirty
        packet["dirty_at_seed_hint"] = DIRTY_AT_SEED_HINT
    return _bound(packet, tails)
