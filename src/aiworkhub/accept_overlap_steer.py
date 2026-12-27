"""NF-2026-02998: tell running workers that an accept landed inside their lane.

One helper shared by the manager accept path and the auto-accept lane. After a
promotion, every running worker request whose card ``allowed_writes`` intersect
the promoted paths gets ONE steering message through the existing worker
steering channel (``worker_steering.steer``), naming the shared paths and the
accept commit sha. The correction row is the durable per-request record of the
event (it lives under that card's request id and the review packet folds it).

Best effort by contract: nothing here raises, and a failed steer is reported in
the returned receipt, never turned into a failed or rolled-back accept.
"""

from __future__ import annotations

import posixpath
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import worker_steering

SCHEMA_ID = "aiworkhub.accept_overlap_steer.v1"
MAX_PROCESS_ROWS = 1000
MAX_LISTED_PATHS = 12
MAX_PATH_CHARS = 200
MAX_RECEIPT_ENTRIES = 50
MAX_CAUSE_CHARS = 200
RUNNING_READ_RETRY_PAUSE_SECONDS = 0.05


def _norm(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    return posixpath.normpath(text).rstrip("/") if text else ""


def shared_paths(allowed_writes: Any, promoted_paths: Any) -> list[str]:
    """Promoted paths covered by ``allowed_writes`` (exact file or directory prefix)."""

    if not isinstance(allowed_writes, (list, tuple)) or not isinstance(
        promoted_paths, (list, tuple)
    ):
        return []
    allowed = {_norm(item) for item in allowed_writes if _norm(item)}
    promoted = sorted({_norm(item) for item in promoted_paths if _norm(item)})
    return [
        path
        for path in promoted
        if any(path == root or path.startswith(root + "/") for root in allowed)
    ]


def build_message(
    shared: Sequence[str], *, accepted_task_id: str, commit_sha: str
) -> str:
    listed = [path[:MAX_PATH_CHARS] for path in shared[:MAX_LISTED_PATHS]]
    more = len(shared) - len(listed)
    names = ", ".join(listed) + (f" (+{more} more)" if more > 0 else "")
    sha = commit_sha or "uncommitted"
    message = (
        f"Canonical changed under you: accept of task {accepted_task_id} (commit {sha}) "
        f"promoted {len(shared)} path(s) inside your allowed_writes: {names}. "
        "Finish on your own base: accept merges the newer content with your change "
        "and re-runs validation. Do not look for the new bytes and do not report "
        "this as a blocker; just keep your edits to those files small."
    )
    # A path or task id is data in a worker's steering channel: no control characters.
    return "".join(ch if ch.isprintable() else "?" for ch in message)


def _running_rows() -> list[Mapping[str, Any]]:
    from . import process_launcher

    listed = process_launcher.default_manager().list_processes(MAX_PROCESS_ROWS)
    rows = listed.get("processes") if isinstance(listed, Mapping) else None
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, Mapping)
        and str(row.get("state") or "") in worker_steering.LIVE_REQUEST_STATES
    ]


def _default_card_loader(repo: Path) -> Callable[[str], Mapping[str, Any] | None]:
    def _load(task_id: str) -> Mapping[str, Any] | None:
        from . import task_store

        return task_store.get_task(repo, task_id)

    return _load


def _default_steer(repo: Path, manager: Mapping[str, Any]) -> Callable[[str, str], dict[str, Any]]:
    def _steer(request_id: str, message: str) -> dict[str, Any]:
        from . import process_launcher

        return worker_steering.steer(
            repo,
            request_id,
            message,
            manager=manager,
            status_fn=lambda rid: process_launcher.default_manager().status(rid),
        )

    return _steer


def steer_overlapping_workers(
    repo: str | Path,
    *,
    accepted_task_id: str,
    accept_request_id: str,
    promoted_paths: Any,
    commit_sha: str,
    manager: Mapping[str, Any] | None,
    running_rows: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
    load_card: Callable[[str], Mapping[str, Any] | None] | None = None,
    steer: Callable[[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Steer every running overlapping worker once; never raises."""

    receipt: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "state": "none",
        "commit_sha": str(commit_sha or ""),
        "notified": [],
        "failed": [],
    }
    try:
        root = Path(repo)
        if not isinstance(promoted_paths, (list, tuple)) or not promoted_paths:
            return receipt
        rows = _read_running_rows(running_rows if running_rows is not None else _running_rows)
        read_card = load_card if load_card is not None else _default_card_loader(root)

        do_steer = steer if steer is not None else _default_steer(root, manager or {})
        seen: set[str] = set()
        for row in rows:
            task_id = str(row.get("task_id") or "")
            request_id = str(row.get("request_id") or "")
            if (
                not task_id
                or not request_id
                or task_id == accepted_task_id
                or request_id == accept_request_id
                or request_id in seen
            ):
                continue
            seen.add(request_id)
            try:
                card = read_card(task_id)
                shared = shared_paths(
                    (card or {}).get("allowed_writes") if isinstance(card, Mapping) else None,
                    promoted_paths,
                )
                if not shared:
                    continue
                result = do_steer(
                    request_id,
                    build_message(
                        shared, accepted_task_id=accepted_task_id, commit_sha=commit_sha
                    ),
                )
            except Exception as exc:  # noqa: BLE001 -- best effort; the accept landed
                _bounded_append(
                    receipt["failed"],
                    {"task_id": task_id, "request_id": request_id,
                     "error": f"steer_failed:{type(exc).__name__}"},
                )
                continue
            entry = {
                "task_id": task_id,
                "request_id": request_id,
                "shared_paths": shared[:MAX_LISTED_PATHS],
                "shared_path_count": len(shared),
            }
            reply = result if isinstance(result, Mapping) else {}
            if reply.get("ok") is True:
                entry.update({"seq": reply.get("seq"), "store": reply.get("store")})
                _bounded_append(receipt["notified"], entry)
            else:
                entry["error"] = str(reply.get("error") or "steer_refused")[:120]
                _bounded_append(receipt["failed"], entry)
    except Exception as exc:  # noqa: BLE001 -- best effort; the accept landed
        receipt["error"] = f"overlap_steer_failed:{_failure_text(exc)}"
    if receipt["failed"] or receipt.get("error"):
        receipt["state"] = "partial" if receipt["notified"] else "failed"
    elif receipt["notified"]:
        receipt["state"] = "notified"
    return receipt


def _bounded_append(items: list[Any], entry: Any) -> None:
    if len(items) < MAX_RECEIPT_ENTRIES:
        items.append(entry)


def _failure_text(exc: BaseException) -> str:
    """Exception type name, then its message (whitespace collapsed, bounded)."""

    cause = " ".join(str(exc).split())[:MAX_CAUSE_CHARS]
    return f"{type(exc).__name__}:{cause}" if cause else type(exc).__name__


def _read_running_rows(read: Callable[[], Sequence[Mapping[str, Any]]]) -> Sequence[Mapping[str, Any]]:
    """One retry: the process-list read can hit a lock that is over in milliseconds."""

    try:
        return read()
    except Exception:  # noqa: BLE001 -- retried once; a second failure propagates
        time.sleep(RUNNING_READ_RETRY_PAUSE_SECONDS)
        return read()


def steer_after_accept(
    repo: str | Path,
    receipt: Mapping[str, Any],
    *,
    task_id: str,
    request_id: str,
    manager: Mapping[str, Any] | None = None,
    **hooks: Any,
) -> dict[str, Any]:
    """The accept paths' one entry point: reads paths and sha from the accept receipt.

    ``manager`` is the steering identity; ``None`` resolves the verified manager
    route and, when there is none, records ``manager_unverified`` and steers nobody.
    """

    try:
        identity = manager
        if identity is None:
            from . import manager_ai_tools

            context, found = manager_ai_tools._manager_context()
            identity = found if context is not None else None
        commit = receipt.get("commit")
        sha = str(commit.get("sha") or "") if isinstance(commit, Mapping) else ""
        if identity is None:
            return {
                "schema_id": SCHEMA_ID,
                "state": "failed",
                "error": worker_steering.REFUSAL_MANAGER_UNVERIFIED,
                "notified": [],
                "failed": [],
            }
        return steer_overlapping_workers(
            repo,
            accepted_task_id=task_id,
            accept_request_id=request_id,
            promoted_paths=receipt.get("promoted_paths"),
            commit_sha=sha,
            manager=identity,
            **hooks,
        )
    except Exception as exc:  # noqa: BLE001 -- best effort; the accept landed
        return {
            "schema_id": SCHEMA_ID,
            "state": "failed",
            "error": f"overlap_steer_failed:{_failure_text(exc)}",
            "notified": [],
            "failed": [],
        }
