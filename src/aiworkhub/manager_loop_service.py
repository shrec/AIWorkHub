"""Process-wide manager loop registry: one :class:`ManagerOrchestrator` per repository.

``send`` and ``rotate`` run a manager turn on a background thread and return
at once. A ``send`` that arrives while a turn runs waits in the repository's
bounded owner send queue (:data:`SEND_QUEUE_LIMIT`, in memory only: a process
restart drops it) and runs on the same turn thread before the lock is freed, so
a callback wake cannot start between two owner messages. A callback wake that
arrives while a background turn runs is queued too and delivered after that turn
and every queued owner send, never dropped. Every other concurrent
call is refused with ``manager_turn_in_progress``. ``status`` and ``events`` let
a caller poll a running session incrementally. Every :class:`~aiworkhub.manager_loop.ManagerLoopError`
becomes ``{"ok": False, "error": <reason code>}`` here -- nothing raises
across this module's boundary.

Apart from the first ``send`` to a passive conversation, this module resolves no
manager route and reads no repository default: every function takes the
repository root explicitly, so it is directly testable with a fake backend
factory and a ``tmp_path`` repo. That first ``send`` resolves the repository's one
configured, policy-authorized manager route under the turn lock, pins it and
starts the turn, so no explicit ``start`` is needed; with no such route it is
refused as ``no_manager_route_available`` and the conversation stays passive. An
explicit ``start`` stays authoritative and a pinned session is never re-routed.
The ``aiworkhub_manager_loop_*`` MCP tools in ``server.py`` resolve the
caller's repository through the shared manager route gate and pass it in.
"""

from __future__ import annotations

import base64
import binascii
import collections
import contextlib
import dataclasses
import hashlib
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .manager_loop import (
    CLIENT_ID_RE, TURN_EVENT_TYPE, ManagerLoopError, ManagerOrchestrator, ManagerSession, callback_message,
)
from .manager_loop_backends import MANAGER_BACKEND_IDS, _opencode_discovered_models, cli_discovers_model, manager_backend_factory
from . import callback_store, context_graph, feature_settings, manager_loop_wake, model_settings, platform_io, workforce_catalog
from . import manager_chat_budget as chat_budget

_REGISTRY_LOCK = threading.Lock()
_ENTRIES: dict[str, "_Entry"] = {}

WAKE_IDLE_POLL_SECONDS = manager_loop_wake.DEFAULT_IDLE_POLL_SECONDS
WAKE_RETRY_POLL_SECONDS = manager_loop_wake.DEFAULT_RETRY_POLL_SECONDS
default_callback_source = manager_loop_wake.default_callback_source

SEND_QUEUE_LIMIT = 8
SEND_QUEUE_PREVIEW_CHARS = 200

# Owner image attachments: per message, per image, and the stored files kept
# (newest first; above the queue's worst case of (SEND_QUEUE_LIMIT + 1) * 4).
MANAGER_IMAGE_LIMIT = 4
MANAGER_IMAGE_MAX_BYTES = 5 * 1024 * 1024
MANAGER_IMAGE_KEEP = 64
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))

NO_MANAGER_ROUTE_ERROR = "no_manager_route_available"
NO_MANAGER_ROUTE_HINT = (
    "enable a manager-capable route in the repository model policy or workforce catalog, "
    "or start one explicitly"
)


@dataclasses.dataclass(frozen=True)
class _QueuedSend:
    """One owner message waiting for the running turn, with its own route and depth."""

    text: str
    level: str
    route: tuple[str, str] | None
    images: tuple[str, ...] = ()
    client_id: str = ""


@dataclasses.dataclass(frozen=True)
class _QueuedWake:
    """One callback member waiting for the running turn, and the consumer's ``done`` for it."""

    member: Mapping[str, Any]
    done: Callable[[bool, Sequence[Any]], None]


@dataclasses.dataclass
class _Entry:
    """One repository's orchestrator plus the service's own turn-in-flight lock.

    ``turn_lock`` is deliberately separate from the orchestrator's own
    internal exclusion: it is acquired, non-blocking, at dispatch time --
    before a background thread is ever started -- so a concurrent caller is
    refused synchronously instead of racing to discover the refusal from
    inside a thread it can no longer observe.

    ``send_queue`` holds owner messages that arrived while a background turn
    ran (``turn_running``); ``wake_queue`` holds the callback wakes that did,
    delivered after the running turn and every queued owner send. ``queue_lock``
    orders enqueueing against the turn thread's pop-or-release, so a message
    or wake is either queued while the lock is still held or finds the lock free.
    """

    orchestrator: ManagerOrchestrator
    turn_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    queue_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    send_queue: collections.deque["_QueuedSend"] = dataclasses.field(default_factory=collections.deque)
    wake_queue: collections.deque["_QueuedWake"] = dataclasses.field(default_factory=collections.deque)
    turn_running: bool = False
    running_turn: tuple[str, int] | None = None
    thread: threading.Thread | None = None
    last_turn: dict[str, Any] | None = None
    wake: manager_loop_wake.WakeConsumer | None = None
    wake_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    wake_cap_per_hour: int = manager_loop_wake.DEFAULT_CAP_PER_HOUR
    # (count, client ids) a stop dropped while the turn still bound; see _flush_pending_drop.
    pending_drop: tuple[int, list[str]] | None = None
    # NF-2026-03172: items handed to the running Claude turn and not yet replayed, in injection
    # order, under ``queue_lock``; a replay removes one, the turn's end requeues the rest.
    injected: list[Any] = dataclasses.field(default_factory=list)


def _seat_env_provider(repo_key: str) -> Callable[[str, str], Mapping[str, str]]:
    """Seat MCP bindings per backend, provisioned at backend build time.

    Runs inside start/pin (both launching-gated); provisioning writes only
    the seat's own 0600 configs under ``.aiworkhub/runtime/manager-seat``.
    Identity is never minted here -- it inherits from the gated child.
    """

    def provide(backend_id: str, model: str) -> Mapping[str, str]:
        import sys

        from . import manager_loop_backends, worker_ai_tools_mcp

        return manager_loop_backends.provision_manager_seat_env(
            repo_key,
            backend_id,
            python_executable=sys.executable,
            package_import_root=worker_ai_tools_mcp.resolve_host_package_import_root(),
            model=model,
        )

    return provide


def _entry_for(repo: str | Path) -> _Entry:
    key = str(Path(repo).resolve())
    with _REGISTRY_LOCK:
        entry = _ENTRIES.get(key)
        if entry is None:
            orchestrator = ManagerOrchestrator.for_repository(
                repo,
                manager_backend_factory(repo, seat_env_provider=_seat_env_provider(key)),
            )
            entry = _Entry(orchestrator=orchestrator)
            _ENTRIES[key] = entry
        return entry

def _error(exc: ManagerLoopError) -> dict[str, Any]:
    return {"ok": False, "error": str(exc)}


def _entry_or_error(repo: str | Path) -> tuple[_Entry | None, dict[str, Any] | None]:
    try:
        return _entry_for(repo), None
    except ManagerLoopError as exc:
        return None, _error(exc)
    except Exception as exc:  # noqa: BLE001 - building the entry must never cross the MCP boundary
        return None, {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}


def _route_authorized(policy: Mapping[str, Any], worker: Mapping[str, Any]) -> bool:
    provider, adapter, model = worker["provider"], worker["adapter_id"], worker["model"]
    owner, transport = workforce_catalog.policy_route_identity(provider, adapter)
    return model_settings.evaluate_state(
        policy, provider=owner, adapter=transport, model=model
    ) and model_settings.evaluate_state(policy, provider=provider, adapter=adapter, model=model)


def _eligible_manager_routes(
    repo: str | Path,
    *,
    load_catalog: Callable[[str | Path], Mapping[str, Any]] = workforce_catalog.load_catalog,
    load_policy: Callable[[str | Path], Mapping[str, Any]] = model_settings.load,
) -> list[dict[str, Any]]:
    """Every enabled, policy-authorized manager route, catalog order kept.

    CLI-listed OpenCode models are manager seats too, but only when the owner
    picks one. They are not injected here: a live probe must not steal the
    automatic route from a policy-authorized catalog manager.
    """

    policy = load_policy(repo)
    return [
        worker
        for worker in load_catalog(repo)["workers"]
        if worker["manager"]
        and worker["enabled"]
        and worker["adapter_id"] in MANAGER_BACKEND_IDS
        and _route_authorized(policy, worker)
    ]


def resolve_manager_route(
    repo: str | Path,
    *,
    load_catalog: Callable[[str | Path], Mapping[str, Any]] = workforce_catalog.load_catalog,
    load_policy: Callable[[str | Path], Mapping[str, Any]] = model_settings.load,
) -> tuple[str, str] | None:
    """The highest-quality enabled, policy-authorized manager route (catalog order on ties)."""

    eligible = _eligible_manager_routes(repo, load_catalog=load_catalog, load_policy=load_policy)
    if not eligible:
        return None
    best = max(eligible, key=lambda worker: worker["quality_ceiling"])
    return best["adapter_id"], best["model"]


def authorize_selected_route(
    repo: str | Path,
    backend_id: str,
    model: str,
    *,
    load_catalog: Callable[[str | Path], Mapping[str, Any]] = workforce_catalog.load_catalog,
    load_policy: Callable[[str | Path], Mapping[str, Any]] = model_settings.load,
) -> tuple[str, str] | None:
    """The exact picker route when this repository may run it, else None.

    A catalog-declared, policy-authorized route is accepted. A route the
    catalog does not declare is accepted only when the CLI itself lists it
    and repository model policy still enables that identity. A declared
    route that policy disabled is never re-authorized through CLI discovery,
    except an OpenCode model the CLI itself lists: every such identity is a
    manager seat, including when policy disables it.
    """

    if backend_id == "opencode_cli" and model in {
        str(item).strip() for item in _opencode_discovered_models() if str(item or "").strip()
    }:
        return backend_id, model
    for worker in _eligible_manager_routes(repo, load_catalog=load_catalog, load_policy=load_policy):
        if worker["adapter_id"] == backend_id and worker["model"] == model:
            return backend_id, model
    if any(
        worker["adapter_id"] == backend_id and worker["model"] == model
        for worker in load_catalog(repo)["workers"]
    ):
        return None
    if backend_id not in MANAGER_BACKEND_IDS or not cli_discovers_model(repo, backend_id, model):
        return None
    try:
        provider, adapter = model_settings.policy_identity_for_adapter(backend_id)
        allowed = model_settings.evaluate_state(
            load_policy(repo), provider=provider, adapter=adapter, model=model
        )
    except model_settings.ModelSettingsError:
        return None
    if not allowed:
        return None
    return backend_id, model


def _no_manager_route(detail: str = "") -> dict[str, Any]:
    refusal: dict[str, Any] = {
        "ok": False,
        "error": NO_MANAGER_ROUTE_ERROR,
        "hint": NO_MANAGER_ROUTE_HINT,
    }
    if detail:
        refusal["detail"] = detail
    return refusal


def _pin_first_route(
    entry: _Entry, repo: str | Path
) -> tuple[ManagerSession | None, dict[str, Any] | None]:
    """Pin the passive conversation to the resolved route; the caller holds ``turn_lock``."""

    try:
        route = resolve_manager_route(repo)
    except Exception as exc:  # noqa: BLE001 - an unreadable catalog or policy authorizes nothing
        return None, _no_manager_route(f"{type(exc).__name__}: {exc}"[:240])
    if route is None:
        return None, _no_manager_route()
    try:
        session = entry.orchestrator.start(*route)
        _ensure_wake_started(entry, repo)
    except ManagerLoopError as exc:
        return None, _error(exc)
    except Exception as exc:  # noqa: BLE001 - pinning must never cross the MCP boundary
        return None, {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    return session, None


def _turn_delivered(raw: Mapping[str, Any]) -> bool:
    """Whether the turn counts as delivered, so its callback may be acked.

    Only an ``ok`` turn does. An ``ok=False`` turn -- an empty provider reply,
    a failed Context Graph write, the event cap -- never acks its callback:
    the row stays un-acked and the consumer retries it on the existing backoff.
    """

    return bool(raw.get("ok"))


def _bind_turn_session(
    entry: _Entry,
    repo: str | Path,
    *,
    route: tuple[str, str] | None,
    pin_passive_route: bool,
) -> tuple[ManagerSession | None, dict[str, Any] | None]:
    """The session a turn runs on; the caller holds ``turn_lock`` and frees it on a refusal."""

    session = entry.orchestrator.session
    if route is not None:
        # Selected model: no session yet opens the first one. A loaded
        # session stays that session; the model is only rebound onto it.
        try:
            session = entry.orchestrator.continue_on_route(*route)
            _ensure_wake_started(entry, repo)
        except ManagerLoopError as exc:
            return None, _error(exc)
        except Exception as exc:  # noqa: BLE001 - route binding must never cross the MCP boundary
            return None, {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    elif pin_passive_route and session is None:
        try:
            session = entry.orchestrator.ensure()
        except ManagerLoopError as exc:
            return None, _error(exc)
        except Exception as exc:  # noqa: BLE001 - ensure must never cross the MCP boundary
            return None, {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    if route is None and pin_passive_route and session is not None and session.passive:
        session, err = _pin_first_route(entry, repo)
        if err is not None:
            return None, err
    if session is None:
        return None, {"ok": False, "error": "no_active_manager_session"}
    return session, None


def _forget_injected(entry: _Entry, item: Any) -> bool:
    """Drop ``item`` (by identity) from the injected list; whether it was there. Holds ``queue_lock``."""

    for index, held in enumerate(entry.injected):
        if held is item:
            del entry.injected[index]
            return True
    return False


def _inject(
    entry: _Entry, item: _QueuedSend | _QueuedWake, text: str, kind: str, *,
    task_id: str = "", client_id: str = "", reasoning: str = "",
) -> bool:
    """NF-2026-03172: hand ``item`` to the running turn; the caller holds ``queue_lock``.

    The item is registered before the hand-off, so a replay that wins the race finds it;
    that replay's hook runs on the turn thread and waits for ``queue_lock``. A wake's
    ``done(True, [])`` runs there too, once, outside the lock. A refused hand-off leaves
    the item to the caller's queue.
    """

    def replayed() -> None:
        with entry.queue_lock:
            held = _forget_injected(entry, item)
        if held and isinstance(item, _QueuedWake):
            with contextlib.suppress(Exception):  # the consumer's callback must never kill the turn thread
                item.done(True, [])

    entry.injected.append(item)
    try:
        taken = entry.orchestrator.inject(
            text, kind, task_id=task_id, client_id=client_id, reasoning=reasoning, delivered=replayed
        )
    except Exception:  # noqa: BLE001 - an injection that fails is a message that queues instead
        taken = False
    if not taken:
        _forget_injected(entry, item)
    return taken


def _requeue_injected(entry: _Entry) -> None:
    """Put what the finished turn never replayed back at the FRONT of its queue, order kept.

    The caller holds ``queue_lock``; the next ``popleft`` then runs them as ordinary turns.
    """

    left = list(entry.injected)
    entry.injected.clear()
    entry.send_queue.extendleft(reversed([item for item in left if isinstance(item, _QueuedSend)]))
    entry.wake_queue.extendleft(reversed([item for item in left if isinstance(item, _QueuedWake)]))


def _enqueue_send(entry: _Entry, queued: _QueuedSend | None) -> dict[str, Any]:
    """Queue an owner message behind the running turn; the caller holds ``queue_lock``.

    Only a send queues, and only behind a background turn: a synchronous holder
    (start, rename, close...) refuses as before. A turn still binding its session
    counts as running (``status`` already says so): NF-2026-00981 lost the owner's
    message there. A bind that then fails runs the queue instead of stranding it.
    """

    if queued is None or not entry.turn_running:
        return {"ok": False, "error": "manager_turn_in_progress"}
    session = entry.orchestrator.session
    # NF-2026-03172: with nothing queued ahead and nothing the running turn cannot take (images,
    # another route or depth, a binding turn), the message goes into the running Claude turn.
    if (
        entry.running_turn is not None
        and not entry.send_queue
        and not queued.images
        and (queued.route is None or queued.route == _bound_route(session))
        and _inject(entry, queued, queued.text, "user_message", client_id=queued.client_id, reasoning=queued.level)
    ):
        return {"ok": True, "injected": True, "session_id": session.session_id if session is not None else ""}
    if len(entry.send_queue) >= SEND_QUEUE_LIMIT:
        return {"ok": False, "error": "manager_send_queue_full"}
    entry.send_queue.append(queued)
    session = entry.orchestrator.session
    return {
        "ok": True,
        "queued": True,
        "position": len(entry.send_queue),
        "session_id": session.session_id if session is not None else "",
    }


def _enqueue_wake(entry: _Entry, queued: _QueuedWake) -> dict[str, Any]:
    """Queue a callback wake behind the running turn; the caller holds ``queue_lock``.

    The turn thread delivers it after the running turn and every queued owner
    send, under the same lock, and reports its outcome through ``queued.done``,
    so a wake that arrives mid-turn is never dropped. Like a send, it queues only
    behind a background turn that has bound its session; otherwise it is refused
    and stays queued in the consumer, which retries it.
    """

    if not entry.turn_running or entry.running_turn is None:
        return {"ok": False, "error": "manager_turn_in_progress"}
    if not entry.send_queue and not entry.wake_queue:
        text = callback_message(queued.member)[1]
        if _inject(entry, queued, text, "callback", task_id=str(queued.member.get("task_id") or "").strip()):
            session = entry.orchestrator.session
            return {"ok": True, "injected": True, "session_id": session.session_id if session is not None else ""}
    if len(entry.wake_queue) >= SEND_QUEUE_LIMIT:
        return {"ok": False, "error": "manager_wake_queue_full"}
    entry.wake_queue.append(queued)
    session = entry.orchestrator.session
    return {
        "ok": True,
        "queued": True,
        "position": len(entry.wake_queue),
        "session_id": session.session_id if session is not None else "",
    }


def _bound_route(session: ManagerSession | None) -> tuple[str, str] | None:
    """The route a non-passive session runs on, or None."""

    if session is None or session.passive or not session.backend_id or not session.model:
        return None
    return session.backend_id, session.model


def _flush_pending_drop(entry: _Entry, running: tuple[str, int] | None) -> None:
    """Write the ``queue_dropped`` marker a stop deferred while the turn still bound.

    The binding turn may yet land on another session (a first send pins a route and
    opens one), so the marker waits for the turn's own session and turn number. With
    ``running`` None (the turn never got one) it goes on the attached conversation.
    """

    with entry.queue_lock:
        pending, entry.pending_drop = entry.pending_drop, None
    if pending is None:
        return
    if running is None:
        current = entry.orchestrator.session
        running = (current.session_id, current.turn_count + 1) if current is not None else None
    if running is None:
        return
    try:
        entry.orchestrator.record_queue_dropped(running[0], running[1], pending[0], pending[1])
    except Exception:  # noqa: BLE001 - display-only event; its failed write must not fail the turn
        pass


def _set_running_turn(entry: _Entry, running: tuple[str, int]) -> None:
    """Name the turn a stop marks from now on, then write any marker a stop deferred for it."""

    with entry.queue_lock:
        entry.running_turn = running
    _flush_pending_drop(entry, running)


def _queued_send_action(
    entry: _Entry,
    repo: str | Path,
    queued: _QueuedSend,
    follow_route: tuple[str, str] | None = None,
) -> Callable[[ManagerOrchestrator], dict[str, Any]]:
    """A queued message's turn: it binds its own route first, exactly as a direct send does.

    ``follow_route`` is the route of the session the message queued behind. When
    that turn ended the session (a rotation) and the message names no route of its
    own, it follows to the successor on that route -- re-authorized, exactly as a
    wake re-binds its session's route -- instead of falling back to the catalog
    route, which may be none at all (NF-2026-00981: the message was lost).
    """

    def action(orchestrator: ManagerOrchestrator) -> dict[str, Any]:
        route = queued.route
        if route is None and orchestrator.session is None and follow_route is not None:
            route = authorize_selected_route(repo, *follow_route)
            if route is None:
                raise ManagerLoopError(
                    f"manager_backend_unavailable:{follow_route[0]}:{follow_route[1]}"
                )
        session, refused = _bind_turn_session(
            entry, repo, route=route, pin_passive_route=bool(queued.text.strip())
        )
        if refused is not None or session is None:
            raise ManagerLoopError(
                str((refused or {}).get("error") or "manager_send_queue_bind_failed")
            )
        # The bound session may be a successor: a stop from here on marks this turn there.
        _set_running_turn(entry, (session.session_id, session.turn_count + 1))
        return orchestrator.send(
            queued.text, reasoning=queued.level, images=queued.images, client_id=queued.client_id
        )

    return action


def _run_turn(
    entry: _Entry,
    action: Callable[[ManagerOrchestrator], dict[str, Any]],
    *,
    record_last_turn: bool,
    queued_text: str | None,
    queued_client_id: str = "",
    fallback_session: ManagerSession | None = None,
) -> tuple[bool, list[Any]]:
    """Run one turn on the turn thread; return (delivered, the turn's errors); never raises."""

    session = entry.orchestrator.session
    turn = session.turn_count + 1 if session is not None else 0
    if session is not None:
        _set_running_turn(entry, (session.session_id, turn))
    try:
        raw = action(entry.orchestrator)
    except Exception as exc:  # noqa: BLE001 - a dead thread must still record the turn's outcome
        detail = f"{type(exc).__name__}: {exc}"[:240]
        if record_last_turn:
            entry.last_turn = {"turn": turn, "ok": False, "errors": [detail], "reply": ""}
        if queued_text is not None:
            # A queued message never reached the model: the transcript says so, with the owner's
            # words and panel id, on the last known session when a rotation has closed it.
            payload: dict[str, Any] = {"source": "send_queue", "error": detail, "text": queued_text}
            if queued_client_id:
                payload["client_id"] = queued_client_id
            try:
                if fallback_session is None:
                    entry.orchestrator.record_error(payload)
                else:
                    # Logged on the session the queued message waited behind, when a route closed it.
                    entry.orchestrator.record_error(payload, fallback=fallback_session)
            except Exception:  # noqa: BLE001 - a failing event log must not kill the turn thread
                pass
        return False, [detail]
    errors = list(raw.get("errors") or [])
    if record_last_turn:
        entry.last_turn = {
            "turn": raw.get("turn", turn),
            "ok": bool(raw.get("ok")),
            "errors": errors,
            "reply": str(raw.get("reply", ""))[:500],
        }
    return _turn_delivered(raw), errors


def _dispatch_turn(
    repo: str | Path,
    action: Callable[[ManagerOrchestrator], dict[str, Any]],
    *,
    record_last_turn: bool,
    pin_passive_route: bool = False,
    route: tuple[str, str] | None = None,
    on_finished: Callable[[bool, Sequence[Any]], None] | None = None,
    queued: _QueuedSend | None = None,
    queued_wake: _QueuedWake | None = None,
    clear_suspended: bool = False,
) -> dict[str, Any]:
    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    if clear_suspended:
        _clear_suspension(entry)
    with entry.queue_lock:
        if not entry.turn_lock.acquire(blocking=False):
            if queued_wake is not None:
                return _enqueue_wake(entry, queued_wake)
            return _enqueue_send(entry, queued)
        # stop() must see this turn while it binds; it has no turn number until then.
        entry.turn_running = True
        entry.running_turn = None
    session, err = _bind_turn_session(entry, repo, route=route, pin_passive_route=pin_passive_route)
    # A send typed while this turn bound is queued (see _enqueue_send). When the bind
    # is refused, the turn thread still runs: it starts on the first queued message.
    first: _QueuedSend | None = None
    if err is not None:
        with entry.queue_lock:
            # A stop armed for this refused turn must not reach the next one.
            entry.orchestrator.disarm_stop()
            first = entry.send_queue.popleft() if entry.send_queue else None
            if first is None:
                entry.turn_running = False
                entry.turn_lock.release()
        if first is None:
            _flush_pending_drop(entry, None)
            return err

    def run() -> None:
        # The route of the session each queued message waited behind (see _queued_send_action).
        follow_route = _bound_route(entry.orchestrator.session)
        # The last session this run saw: a rotation can close it before a queued message runs.
        known_session = entry.orchestrator.session
        if first is None:
            step, finished, queued_text, queued_id = action, on_finished, None, ""
            # Only the dispatched action may skip the last-turn record (rotate); a
            # queued send or wake after it is an ordinary turn and records its own.
            recording = record_last_turn
        else:
            step = _queued_send_action(entry, repo, first, follow_route)
            finished, queued_text, queued_id, recording = None, first.text, first.client_id, True
        holding = True
        try:
            while True:
                follow_route = _bound_route(entry.orchestrator.session) or follow_route
                known_session = entry.orchestrator.session or known_session
                delivered, errors = _run_turn(
                    entry,
                    step,
                    record_last_turn=recording,
                    queued_text=queued_text,
                    queued_client_id=queued_id,
                    fallback_session=known_session,
                )
                recording = True
                # A queued owner message runs next on this thread under the same
                # lock, then a queued callback wake; only empty queues free the
                # lock, so a wake that arrived mid-turn is delivered, never dropped.
                with entry.queue_lock:
                    # A stop armed for this turn dies with it, never reaching the next one.
                    entry.orchestrator.disarm_stop()
                    # NF-2026-03172: whatever was injected and never replayed (the process died,
                    # the turn errored) runs next, in order, ahead of everything queued since.
                    _requeue_injected(entry)
                    following = entry.send_queue.popleft() if entry.send_queue else None
                    wake_next = (
                        entry.wake_queue.popleft()
                        if following is None and entry.wake_queue
                        else None
                    )
                    if following is None and wake_next is None:
                        entry.turn_running = False
                        entry.turn_lock.release()
                        holding = False
                # Report the started turn's outcome exactly once; with empty
                # queues the lock is already free (a wake consumer may start its
                # next member from the callback). A failing callback must never
                # skip the re-arm below.
                if finished is not None:
                    try:
                        finished(delivered, errors)
                    except Exception:  # noqa: BLE001 - the outcome callback must never kill the turn thread
                        pass
                if following is None and wake_next is None:
                    return
                if following is None:
                    step = _wake_turn_action(repo, wake_next.member)
                    finished, queued_text, queued_id = wake_next.done, None, ""
                    continue
                step = _queued_send_action(entry, repo, following, follow_route)
                finished, queued_text, queued_id = None, following.text, following.client_id
                # This send's resume ran when it queued, before the turn above
                # could park the wake on an auth failure: repeat it as it runs.
                wake = entry.wake
                if wake is not None:
                    wake.resume()
        finally:
            abandoned: list[_QueuedWake] = []
            lost: list[_QueuedSend] = []
            if holding:
                with entry.queue_lock:
                    abandoned = [item for item in entry.injected if isinstance(item, _QueuedWake)]
                    abandoned.extend(entry.wake_queue)
                    lost = [item for item in entry.injected if isinstance(item, _QueuedSend)]
                    entry.injected.clear()
                    entry.wake_queue.clear()
                    entry.turn_running = False
                    entry.turn_lock.release()
            # An owner message injected and never replayed is logged like a queued one that failed.
            for item in lost:
                with contextlib.suppress(Exception):  # a failing event log must not kill the turn thread
                    entry.orchestrator.record_error(
                        {"source": "send_queue", "error": "manager_injected_send_abandoned", "text": item.text},
                        fallback=known_session,
                    )
            # A marker a stop deferred for a turn that never named its session.
            _flush_pending_drop(entry, None)
            # Only an escaped error reaches here still holding the lock: every
            # wake still queued is reported undelivered, so its consumer requeues
            # it on the backoff instead of waiting forever for a done().
            for queued_member in abandoned:
                try:
                    queued_member.done(False, ["manager_wake_queue_abandoned"])
                except Exception:  # noqa: BLE001 - the outcome callback must never kill the turn thread
                    pass
            # Re-read the session now the turn is over. A selected, bound session
            # keeps (or gets) its consumer; the consumer stops when the turn ended
            # the session (rotate). A close() that lands between the release above
            # and this call has already dropped the orchestrator's session, so the
            # re-arm reads none and starts nothing: a closed entry does not get a
            # consumer back from the turn that ended just before it.
            _ensure_wake_started(entry, repo)

    thread = threading.Thread(target=run, daemon=True)
    entry.thread = thread
    if session is None:
        # The refused turn's error is this caller's answer; the queue runs on regardless.
        thread.start()
        return err or {"ok": False, "error": "no_active_manager_session"}
    turn = session.turn_count + 1
    session_id = session.session_id
    _set_running_turn(entry, (session_id, turn))
    thread.start()
    return {"ok": True, "session_id": session_id, "turn": turn, "state": "running"}

def start(
    repo: str | Path,
    backend_id: str,
    model: str,
    *,
    wake_cap_per_hour: int = manager_loop_wake.DEFAULT_CAP_PER_HOUR,
) -> dict[str, Any]:
    """Open the repository's one active session; synchronous, not backgrounded."""

    try:
        cap = max(0, int(wake_cap_per_hour))
    except Exception as exc:  # noqa: BLE001 - a bad cap must not take the turn lock or cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    _clear_suspension(entry)
    if not entry.turn_lock.acquire(blocking=False):
        return {"ok": False, "error": "manager_turn_in_progress"}
    try:
        session = entry.orchestrator.start(backend_id, model)
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - start must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    finally:
        entry.turn_lock.release()
    entry.wake_cap_per_hour = cap
    _ensure_wake_started(entry, repo)
    return {"ok": True, "session": session.to_json()}


def ensure(repo: str | Path) -> dict[str, Any]:
    """Attach to the repository's one passive conversation; synchronous, provider-free.

    A selected session that is bound to a route gets its callback wake consumer
    here, so a callback reaches it without waiting for an owner action.
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    try:
        session = entry.orchestrator.ensure()
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - ensure must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    _ensure_wake_started(entry, repo)
    return {"ok": True, "session": session.to_json(), "running": entry.turn_lock.locked()}


def restore(repo: str | Path) -> dict[str, Any]:
    """Attach the last saved conversation for reading. Does not create one.

    It renews no seat lease. A restored session that is bound to a route gets
    its callback wake consumer (the cards it launched still wake it after a
    restart); a passive one gets none.
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    try:
        session = entry.orchestrator.restore_latest()
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - restore must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    _ensure_wake_started(entry, repo)
    return {
        "ok": True,
        "session": session.to_json() if session is not None else None,
        "running": entry.turn_lock.locked(),
    }


def rename_session(repo: str | Path, session_id: str, title: str) -> dict[str, Any]:
    """Rename one saved conversation. Refused while a turn runs."""

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    if not entry.turn_lock.acquire(blocking=False):
        return {"ok": False, "error": "manager_turn_in_progress"}
    try:
        session = entry.orchestrator.rename(session_id, title)
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - rename must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    finally:
        entry.turn_lock.release()
    return {"ok": True, "session": session.to_json()}


def discard_session(repo: str | Path, session_id: str) -> dict[str, Any]:
    """Delete one saved conversation. Refused while a turn runs."""

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    if not entry.turn_lock.acquire(blocking=False):
        return {"ok": False, "error": "manager_turn_in_progress"}
    try:
        entry.orchestrator.discard(session_id)
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - discard must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    finally:
        entry.turn_lock.release()
    # Discarding the loaded conversation leaves none attached, and a consumer with
    # no seat to serve has nothing to wake.
    _ensure_wake_started(entry, repo)
    session = entry.orchestrator.session
    return {"ok": True, "session": session.to_json() if session is not None else None}


def _image_extension(data: bytes) -> str:
    for magic, extension in _IMAGE_MAGIC:
        if data.startswith(magic):
            return extension
    return "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else ""


def _store_images(
    folder: Path, images: Sequence[Mapping[str, Any]]
) -> tuple[tuple[str, ...], dict[str, Any] | None]:
    """Validate the owner's attached images and store each once, named by its content.

    Each item is ``{"name": ..., "data": <base64>}``; only the stored files'
    absolute paths travel on, so no image byte reaches the event log or a prompt.
    Every item is checked (count, size, encoding, magic bytes) before any is stored.
    """

    if not isinstance(images, (list, tuple)) or len(images) > MANAGER_IMAGE_LIMIT:
        return (), {"ok": False, "error": "manager_image_limit", "limit": MANAGER_IMAGE_LIMIT}
    decoded: list[tuple[bytes, str]] = []
    for index, image in enumerate(images):
        data = image.get("data") if isinstance(image, Mapping) else None
        if not isinstance(data, str):
            return (), {"ok": False, "error": f"manager_image_invalid:{index}:encoding"}
        # The cap's base64 length, checked first so an oversized string is never decoded.
        if len(data) > (MANAGER_IMAGE_MAX_BYTES + 2) // 3 * 4:
            return (), {"ok": False, "error": f"manager_image_invalid:{index}:size"}
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return (), {"ok": False, "error": f"manager_image_invalid:{index}:encoding"}
        if len(raw) > MANAGER_IMAGE_MAX_BYTES:
            return (), {"ok": False, "error": f"manager_image_invalid:{index}:size"}
        extension = _image_extension(raw)
        if not extension:
            return (), {"ok": False, "error": f"manager_image_invalid:{index}:type"}
        decoded.append((raw, extension))
    paths: list[str] = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for raw, extension in decoded:
            path = folder / f"{hashlib.sha256(raw).hexdigest()}.{extension}"
            if path.exists():
                os.utime(path)  # a re-sent image is fresh again for the keep bound below
            else:
                staging = folder / f".{path.name}.{uuid.uuid4().hex}.tmp"
                try:
                    staging.write_bytes(raw)
                    platform_io.atomic_replace(staging, path)
                finally:
                    staging.unlink(missing_ok=True)
            paths.append(str(path.resolve()))
        stored = [path for path in folder.iterdir() if not path.name.startswith(".")]
        stored.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        for stale in stored[MANAGER_IMAGE_KEEP:]:
            stale.unlink(missing_ok=True)
    except OSError as exc:
        return (), {"ok": False, "error": f"manager_image_store_failed:{type(exc).__name__}"}
    return tuple(paths), None


def send(
    repo: str | Path,
    text: str,
    backend_id: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    images: Sequence[Mapping[str, Any]] | None = None,
    *,
    client_id: str | None = None,
) -> dict[str, Any]:
    """Run one manager turn on a background thread.

    While a background turn runs (an owner turn or a callback wake), the
    message is queued instead: ``{"ok": True, "queued": True, "position": n,
    "session_id": ...}``. The queue is per repository, FIFO, in memory only
    and bounded by :data:`SEND_QUEUE_LIMIT` (``manager_send_queue_full``
    beyond it); the running turn's thread drains it before freeing the lock,
    so the owner goes ahead of the next callback. A queued message keeps its
    own route and depth and binds them when its turn starts; a failure there
    is logged as that turn's ``error`` event. With an explicit picker route
    the turn binds to it (same route is a no-op, any other state re-opens the
    selection with a mechanical handoff); without one, the first send to a
    passive conversation pins the one route :func:`resolve_manager_route`
    names. A named-but-unrunnable route is refused at once, before anything
    is queued or spawned. ``reasoning`` is the owner's depth choice for this
    turn; blank keeps the provider default. ``images`` (at most
    :data:`MANAGER_IMAGE_LIMIT` png/jpeg/gif/webp, base64, each within
    :data:`MANAGER_IMAGE_MAX_BYTES`) are validated and stored under the
    session store's ``attachments`` before anything is queued; the turn gets
    their paths and a backend that cannot read images reports it as the turn's
    error. Images need text with them (``manager_image_needs_text``).
    ``client_id`` is the panel's per-send id: kept only when it matches
    ``[A-Za-z0-9_-]{1,64}`` (otherwise dropped, the send still runs), it is
    written on that send's own ``user_message`` and, if a stop drops the send
    from the queue, on the ``queue_dropped`` event.
    """

    if not text.strip():
        # Refused before anything is queued or spawned: a blank message never reaches a turn.
        error = "manager_image_needs_text" if images else "manager_message_empty"
        entry, err = _entry_or_error(repo)
        if err is None:
            # The refusal is the last turn's outcome, so status shows what became of this send.
            session = entry.orchestrator.session
            entry.last_turn = {
                "turn": session.turn_count + 1 if session is not None else 0,
                "ok": False,
                "errors": [error],
                "reply": "",
            }
        return {"ok": False, "error": error}
    route: tuple[str, str] | None = None
    if backend_id is not None or model is not None:
        if not (backend_id or "").strip() or not (model or "").strip():
            return {"ok": False, "error": "manager_route_selection_incomplete"}
        route = authorize_selected_route(repo, backend_id.strip(), model.strip())
        if route is None:
            return {
                "ok": False,
                "error": f"manager_backend_unavailable:{backend_id.strip()}:{model.strip()}",
            }
    level = str(reasoning or "").strip().lower()
    paths: tuple[str, ...] = ()
    if images:
        if not text.strip():
            return {"ok": False, "error": "manager_image_needs_text"}
        entry, err = _entry_or_error(repo)
        if err is not None:
            return err
        paths, err = _store_images(entry.orchestrator.store.root / "attachments", images)
        if err is not None:
            return err
    # A client id outside the panel's id alphabet is dropped; the send still runs.
    sent_id = client_id if isinstance(client_id, str) and CLIENT_ID_RE.fullmatch(client_id) else ""
    return _dispatch_turn(
        repo,
        lambda orchestrator: orchestrator.send(
            text, reasoning=level, images=paths, client_id=sent_id
        ),
        record_last_turn=True,
        pin_passive_route=bool(text.strip()),
        route=route,
        queued=_QueuedSend(text=text, level=level, route=route, images=paths, client_id=sent_id),
        clear_suspended=True,
    )


def rotate(repo: str | Path, reason: str, keep: str = "", drop: str = "") -> dict[str, Any]:
    """End the session with a handoff, on a background thread.

    Refused with ``manager_turn_in_progress``, not queued, while a turn runs.
    A handoff needs the session's live backend: with no session it is refused
    as ``no_active_manager_session``, and a session with no backend bound (a
    passive or just-restored one) as ``manager_session_not_bound``.
    ``keep``/``drop`` are optional owner notes the orchestrator normalizes and
    clips to 500 characters each.
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    if entry.orchestrator.session is None:
        return {"ok": False, "error": "no_active_manager_session"}
    if not entry.orchestrator.bound:
        return {"ok": False, "error": "manager_session_not_bound"}
    if keep or drop:
        return _dispatch_turn(
            repo,
            lambda orchestrator: orchestrator.rotate(reason, keep=keep, drop=drop),
            record_last_turn=False,
        )
    return _dispatch_turn(
        repo, lambda orchestrator: orchestrator.rotate(reason), record_last_turn=False
    )


def _read_sessions(store: Any) -> tuple[list[Any], ManagerLoopError | None]:
    """The saved sessions, read once for one status call.

    A torn record is skipped by the store's tolerant scan and the rest are listed. A foreign
    or renamed record fails closed: no rows, and the error is returned for the caller to name.
    """
    try:
        try:
            return store.sessions(), None
        except (OSError, ValueError):
            return store.readable_sessions(), None
    except ManagerLoopError as exc:
        return [], exc


_SavedSessionsReader = Callable[[], tuple[list[Any], ManagerLoopError | None]]


def _saved_sessions_reader(store: Any) -> _SavedSessionsReader:
    """One read of the saved sessions per status call, made only when a caller needs them.

    Memoised so every reader within one status call shares a single ``sessions()`` read.
    read. A read that raises is not memoised, so the next caller reads again and sees it.
    """
    memo: list[tuple[list[Any], ManagerLoopError | None]] = []

    def read() -> tuple[list[Any], ManagerLoopError | None]:
        if not memo:
            memo.append(_read_sessions(store))
        return memo[0]

    return read


def _session_catalog(read: _SavedSessionsReader) -> list[dict[str, Any]]:
    """Newest saved conversations first, bounded, for the panel picker."""

    catalog: list[dict[str, Any]] = []
    rows = read()[0]
    for session in reversed(rows):
        catalog.append({
            "session_id": session.session_id,
            "title": session.title,
            "status": session.status,
            "backend_id": session.backend_id,
            "model": session.model,
            "created_at": session.created_at,
            "turn_count": session.turn_count,
            "passive": session.passive,
        })
        if len(catalog) >= 24:
            break
    return catalog


CONTEXT_GRAPH_HEALTH_SESSIONS = 50
# Ledger events that consume a turn number without producing a manager_loop_turn row.
NON_TURN_EVENT_TYPES = frozenset({"handoff_request", "turn_consumed"})


# NF-2026-02937: the events-derived turn count of a lagging-candidate session, keyed by
# everything that can change it -- repository, session, turn counter and the event log's
# (first, last) seq -- so a repeat status() with no session change reads no event log.
# Only that count is memoized; the indexed-row GROUP BY and the lagging verdict run every call.
TRANSCRIPT_TURNS_MEMO_MAX_ENTRIES = 256
_TRANSCRIPT_TURNS_MEMO: "collections.OrderedDict[tuple[str, str, int, int, int], int]" = (
    collections.OrderedDict()
)
_TRANSCRIPT_TURNS_MEMO_LOCK = threading.Lock()
_TRANSCRIPT_TURNS_MEMO_STATS = {"hits": 0, "misses": 0}


def transcript_turns_memo_stats() -> dict[str, int]:
    """Hit/miss counters and current size of the transcript-turn memo."""
    with _TRANSCRIPT_TURNS_MEMO_LOCK:
        return {**_TRANSCRIPT_TURNS_MEMO_STATS, "entries": len(_TRANSCRIPT_TURNS_MEMO)}


def _transcript_turns(repo: str | Path, store: Any, item: Any, indexed: int) -> int:
    """Turns of ``item`` that should carry a manager_loop_turn row.

    A rotation's handoff request, or a turn that raised or was refused, takes a turn number but
    leaves no row; each such turn number is subtracted once, whatever events it left. Events are
    read only when the indexed rows do not already cover the counter, and then only when the
    session's turn counter or event log changed since the last read (bounded LRU memo).
    """
    if indexed >= item.turn_count:
        return item.turn_count
    first_seq, last_seq = store.seq_range(item.session_id)
    key = (str(repo), str(item.session_id), int(item.turn_count), int(first_seq), int(last_seq))
    with _TRANSCRIPT_TURNS_MEMO_LOCK:
        cached = _TRANSCRIPT_TURNS_MEMO.get(key)
        if cached is not None:
            _TRANSCRIPT_TURNS_MEMO.move_to_end(key)
            _TRANSCRIPT_TURNS_MEMO_STATS["hits"] += 1
            return cached
        _TRANSCRIPT_TURNS_MEMO_STATS["misses"] += 1
    unrowed = {
        event.get("turn")
        for event in store.events(item.session_id)
        if event.get("type") in NON_TURN_EVENT_TYPES
    }
    turns = max(0, item.turn_count - len(unrowed))
    with _TRANSCRIPT_TURNS_MEMO_LOCK:
        _TRANSCRIPT_TURNS_MEMO[key] = turns
        _TRANSCRIPT_TURNS_MEMO.move_to_end(key)
        while len(_TRANSCRIPT_TURNS_MEMO) > TRANSCRIPT_TURNS_MEMO_MAX_ENTRIES:
            _TRANSCRIPT_TURNS_MEMO.popitem(last=False)
    return turns


def _context_graph_health(
    repo: str | Path,
    store: Any,
    read: _SavedSessionsReader | None = None,
) -> dict[str, Any]:
    """Per newest-50 session, the transcript's turns against the Context Graph's indexed turn rows.

    NF-2026-02532: a thread whose ``manager_loop_turn`` rows lag its turn counter lost writes
    silently. One read-only ``GROUP BY`` answers for every checked session; any failure is
    reported as ``{"ok": False, "error": ...}`` and never fails the doctor report.
    """
    try:
        if not feature_settings.enabled(repo, "context_graph"):
            return {"enabled": False}
        rows, unreadable = read() if read is not None else _read_sessions(store)
        if unreadable is not None:
            raise unreadable
        sessions = rows[-CONTEXT_GRAPH_HEALTH_SESSIONS:]
        counts = context_graph.thread_event_counts(
            repo, [item.session_id for item in sessions], event_type=TURN_EVENT_TYPE
        )
        # A session whose indexed rows already cover its counter cannot be lagging: it reads no events.
        transcript = {
            item.session_id: _transcript_turns(repo, store, item, counts.get(item.session_id, 0))
            for item in sessions
        }
        lagging = [
            {
                "thread_id": item.session_id,
                "transcript_turns": transcript[item.session_id],
                "indexed_turns": counts.get(item.session_id, 0),
            }
            for item in reversed(sessions)
            if counts.get(item.session_id, 0) < transcript[item.session_id]
        ]
    except Exception as exc:  # noqa: BLE001 - named in the result; a health probe never fails status
        return {"ok": False, "error": f"context_graph_health_failed:{type(exc).__name__}:{exc}"[:240]}
    return {
        "enabled": True,
        "ok": True,
        "checked": len(sessions),
        "lagging_count": len(lagging),
        "lagging": lagging,
    }


def context_graph_health(repo: str | Path) -> dict[str, Any]:
    """NF-2026-03392: the Context Graph health of ``repo``, read by ``doctor.diagnose`` only.

    ``status`` never reads it: the panel polls status and must not open the transcript
    database. The saved-session store comes from the repository root alone, never from a loop
    entry, so a doctor report starts no manager orchestrator. Never raises.
    """
    from . import repository_state  # lazy: only the doctor report calls this
    from .manager_loop import SessionStore

    try:
        state = repository_state.inspect_repository(repo)
        store = SessionStore.for_repository(state)
    except Exception as exc:  # noqa: BLE001 -- a health probe never fails the doctor report
        return {"ok": False, "error": f"context_graph_health_failed:{type(exc).__name__}"[:240]}
    return _context_graph_health(state.root, store)


def _budget_status(orchestrator: Any, session: Any) -> dict[str, Any]:
    """NF-2026-03154: the chat budget of the selected session; unreadable files never fail status."""
    try:
        return orchestrator.budget(session)
    except Exception:  # noqa: BLE001 - a budget probe never fails status
        return chat_budget.budget_status()


def status(repo: str | Path) -> dict[str, Any]:
    """The active session, whether a turn is running, the owner's queued sends and the last turn's outcome."""

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    session = entry.orchestrator.session
    with entry.queue_lock:
        pending = list(entry.send_queue)
    # One read: the turn thread can replace it between the two fields below.
    last_turn = entry.last_turn
    read = _saved_sessions_reader(entry.orchestrator.store)
    return {
        "ok": True,
        "session": session.to_json() if session is not None else None,
        "sessions": _session_catalog(read),
        "running": entry.turn_lock.locked(),
        "send_queue": [
            {
                "text": item.text[:SEND_QUEUE_PREVIEW_CHARS],
                "backend_id": item.route[0] if item.route else "",
                "model": item.route[1] if item.route else "",
                "images": len(item.images),
            }
            for item in pending
        ],
        "last_turn": last_turn,
        "provider_failure": _provider_failure(last_turn),
        "thinking_display": entry.orchestrator.thinking_display,
        "wake": _wake_status(entry),
        "budget": _budget_status(entry.orchestrator, session),
    }


def continue_session(
    repo: str | Path, session_id: str, backend_id: str = "", model: str = ""
) -> dict[str, Any]:
    """Attach the panel to one saved conversation. Refused while a turn runs.

    A picked ``backend_id``/``model`` is authorized like a send's route and pinned
    on the conversation without starting it, so the pick alone makes it the seat.
    """

    route: tuple[str, str] = ("", "")
    if backend_id.strip() or model.strip():
        if not backend_id.strip() or not model.strip():
            return {"ok": False, "error": "manager_route_selection_incomplete"}
        authorized = authorize_selected_route(repo, backend_id.strip(), model.strip())
        if authorized is None:
            return {
                "ok": False,
                "error": f"manager_backend_unavailable:{backend_id.strip()}:{model.strip()}",
            }
        route = authorized
    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    _clear_suspension(entry)
    if not entry.turn_lock.acquire(blocking=False):
        return {"ok": False, "error": "manager_turn_in_progress"}
    try:
        session = entry.orchestrator.attach(session_id, *route)
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - continue must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    finally:
        entry.turn_lock.release()
    # The owner's pick renews the seat lease, so a bound conversation starts the
    # consumer even after idling; a passive one has no route and stops a running one.
    _ensure_wake_started(entry, repo)
    return {"ok": True, "session": session.to_json()}


def begin_new(repo: str | Path) -> dict[str, Any]:
    """Close the current conversation and open a fresh passive one."""

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    if not entry.turn_lock.acquire(blocking=False):
        return {"ok": False, "error": "manager_turn_in_progress"}
    try:
        session = entry.orchestrator.begin_new()
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - a new session must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    finally:
        entry.turn_lock.release()
    # The fresh conversation is passive, so it does not hold the seat: the consumer
    # that woke the one just closed stops here instead of claiming for a session
    # with no route.
    _ensure_wake_started(entry, repo)
    return {"ok": True, "session": session.to_json()}


def events(
    repo: str | Path, session_id: str, after_seq: int = 0, limit: int = 200
) -> dict[str, Any]:
    """Events for ``session_id`` with ``seq`` greater than ``after_seq``, bounded to ``limit``.

    Lets a caller poll a running session incrementally. ``first_seq`` and
    ``last_seq`` bound the whole log (0 when it holds none). A reset is
    ``after_seq < first_seq - 1``: records the cursor wanted are gone. ``gap``
    says the page starts after records that were not returned (a reset, or a
    cursor so far behind that the store's tail read skipped records past it).
    ``has_more`` says events past the returned page remain; ``session_not_found``
    marks an id no record or log exists for.
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    floor = int(after_seq)
    bound = max(0, int(limit))
    store = entry.orchestrator.store
    # The partial is read before the log: the writer logs the final assistant event and
    # then clears the partial, so this order sees the event, the partial, or both.
    partial = entry.orchestrator.partial
    mine = partial if partial and partial.get("session_id") == session_id else None
    try:
        # NF-2026-01233: the store reads only the tail past ``floor``, not the whole log.
        filtered = store.events(session_id, after_seq=floor)[:bound]
        first_seq, last_seq = store.seq_range(session_id)
        found = bool(last_seq) or store.has_session(session_id)
    except ManagerLoopError as exc:
        return _error(exc)
    except OSError as exc:
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    reached = int(filtered[-1]["seq"]) if filtered else floor
    return {
        "ok": True,
        "events": filtered,
        "partial": mine,
        "first_seq": first_seq,
        "last_seq": last_seq,
        "has_more": last_seq > reached,
        "gap": bool(filtered) and int(filtered[0]["seq"]) > max(floor, first_seq - 1) + 1,
        "session_not_found": not found,
    }


def close(repo: str | Path) -> dict[str, Any]:
    """Release the backend and the lock at shutdown; synchronous, not backgrounded.

    The orchestrator drops its session first and the wake consumer is retired after,
    under ``wake_lock``, the lock ``_ensure_wake_started`` judges the session under. A
    re-arm in flight, the one at the end of a turn, either finishes first and is retired
    here or runs after and reads no session: nothing outlives a successful close.
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    if not entry.turn_lock.acquire(blocking=False):
        return {"ok": False, "error": "manager_turn_in_progress"}
    try:
        try:
            entry.orchestrator.close()
        except ManagerLoopError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001 - close must never cross the MCP boundary
            return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
        finally:
            entry.turn_lock.release()
    finally:
        # Retired even if the backend's close failed: the session is already dropped.
        _stop_wake(entry)
    return {"ok": True}


def stop(repo: str | Path) -> dict[str, Any]:
    """End a running turn's backend now, without waiting for it; a no-op while idle.

    Stop pauses the current turn only. The queued owner sends waiting behind it
    are dropped and counted (``dropped_queued``) and logged as one
    ``queue_dropped`` event on the turn that was running. A stop that lands while
    that turn still binds its session defers the event until the turn names its
    session (a first send may open a new one), so the marker shows where the panel
    looks. The wake consumer stays:
    a queued callback wake is still delivered after the stopped turn, and a
    stopped wake turn fails undelivered, so its callback stays un-acked and is
    retried on the consumer's backoff. ``stopped`` is true when the turn held
    the orchestrator's slot and its backend was ended. A stop that lands before
    the turn has taken the slot is armed instead (``armed``, ``stopped`` false):
    that turn ends as ``turn_stopped`` when its exchange begins, which is the
    outcome to read from the event log.
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return err
    with entry.queue_lock:
        if not entry.turn_running:
            return {"ok": True, "stopped": False, "armed": False, "dropped_queued": 0}
        # NF-2026-03172: an owner message injected into the stopped turn and never replayed is
        # dropped with the queued ones (it goes first: it was sent first); an injected wake stays.
        lost = [item for item in entry.injected if isinstance(item, _QueuedSend)]
        entry.injected[:] = [item for item in entry.injected if not isinstance(item, _QueuedSend)]
        dropped = len(lost) + len(entry.send_queue)
        dropped_client_ids = [item.client_id for item in (*lost, *entry.send_queue) if item.client_id]
        entry.send_queue.clear()
        entry.orchestrator.arm_stop()
        running = entry.running_turn
        if running is None and dropped:
            # Still binding: _flush_pending_drop writes it on the turn's own session.
            count, ids = entry.pending_drop or (0, [])
            entry.pending_drop = (count + dropped, ids + dropped_client_ids)
    try:
        if running is not None:
            try:
                entry.orchestrator.record_queue_dropped(running[0], running[1], dropped, dropped_client_ids)
            except Exception:  # noqa: BLE001 - display-only event; its failed write must not fail a completed stop
                pass
        interrupted = entry.orchestrator.interrupt()
    except ManagerLoopError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - stop must never cross the MCP boundary
        return {"ok": False, "error": f"manager_loop_unavailable:{type(exc).__name__}"}
    return {"ok": True, "stopped": interrupted, "armed": not interrupted, "dropped_queued": dropped}


def wait_for_idle(repo: str | Path, timeout: float | None = None) -> bool:
    """Test/ops hook: join the repository's in-flight background turn, if any.

    Returns True once no turn is running (immediately if none ever started).
    """

    entry, err = _entry_or_error(repo)
    if err is not None:
        return True
    thread = entry.thread
    if thread is None:
        return True
    thread.join(timeout)
    return not thread.is_alive()


def _wake_on_own_route(
    repo: str | Path, orchestrator: ManagerOrchestrator, member: Mapping[str, Any]
) -> dict[str, Any]:
    """Run one callback's turn; a session loaded from disk gets its backend back first.

    Restore and continue attach a conversation without a backend, and a wake has
    no owner present to pick one. So it binds only the route the session itself
    persisted, and only while this repository still authorizes that route. A
    refusal raises: the turn fails undelivered, its callback stays un-acked and
    the consumer backs off. A session that already has its backend is not asked.
    """

    session = orchestrator.session
    if session is not None and not session.passive and not orchestrator.bound:
        route = authorize_selected_route(repo, session.backend_id, session.model)
        if route is None:
            raise ManagerLoopError(
                f"manager_backend_unavailable:{session.backend_id}:{session.model}"
            )
        orchestrator.continue_on_route(*route)
    return orchestrator.wake(member)


def _wake_turn_action(
    repo: str | Path, member: Mapping[str, Any]
) -> Callable[[ManagerOrchestrator], dict[str, Any]]:
    """One callback member's turn, bound to its own member (see :func:`_wake_on_own_route`)."""

    def action(orchestrator: ManagerOrchestrator) -> dict[str, Any]:
        return _wake_on_own_route(repo, orchestrator, member)

    return action


def _wake_dispatch(
    repo: str | Path, member: Mapping[str, Any], done: Callable[[bool, Sequence[Any]], None]
) -> bool:
    """Start one callback's turn through the SAME non-blocking lock ``send`` uses.

    Returns whether the turn STARTED or was queued behind the running background
    turn (delivered after it and every queued owner send); ``done(delivered,
    errors)`` follows once that turn finishes. False means neither happened
    and no ``done`` follows: the consumer keeps the member and retries it.
    """

    result = _dispatch_turn(
        repo,
        _wake_turn_action(repo, member),
        record_last_turn=True,
        on_finished=done,
        queued_wake=_QueuedWake(member=member, done=done),
    )
    return bool(result.get("ok"))


def _session_holds_seat(entry: _Entry, session: ManagerSession | None) -> bool:
    """Whether ``session`` holds the manager seat right now; no session holds none.

    The rule is ``callback_store.manager_chat_record_holds_seat``, the one the
    callback origin and the bootstrap seat share, judged on the session's own
    record and on its event log under the store.
    """

    return session is not None and callback_store.manager_chat_record_holds_seat(
        session.to_json(), state_dir=entry.orchestrator.store.root
    )


def _session_is_bound(session: ManagerSession | None) -> bool:
    """Whether ``session`` is active and pinned to a route (``callback_store.manager_chat_record_bound``)."""

    return session is not None and callback_store.manager_chat_record_bound(session.to_json())


def _ensure_wake_started(entry: _Entry, repo: str | Path) -> None:
    """Run this repository's one wake consumer exactly while its selected session is bound.

    A second call is a no-op. The selected session gets a consumer when it is
    active and pinned to a route (``callback_store.manager_chat_record_bound``);
    a passive conversation has no route to wake, and a closed entry has no
    session. The same rule stops a consumer that is already running once the
    attached session is gone or passive.

    A bound session idle past the seat lease keeps its consumer, but the
    consumer then claims only the callbacks of the cards stamped with that
    session (``default_callback_source``'s ``holds_seat``): only the seat
    holder rebinds other pending Manager Chat rows onto itself.

    The session is read and judged inside ``wake_lock``, the lock that installs
    and retires the consumer. A swap that lands before the read is seen by it;
    one that lands after is followed by its own call, which waits for the lock
    and reads the new session. Either way the last call decides, so a consumer
    never outlives the session that failed the rule. A re-arm that lands after
    ``close`` reads no session and starts nothing.

    The claim origin is read at claim time, so a session switch claims for
    whichever conversation is selected, and it is empty (nothing is claimed)
    once the attached session is no longer bound.
    """

    with entry.wake_lock:
        if not _session_is_bound(entry.orchestrator.session):
            retired = _detach_wake(entry)
        else:
            retired = None
            if entry.wake is None:
                def active_session_id() -> str:
                    session = entry.orchestrator.session
                    return session.session_id if _session_is_bound(session) else ""

                def holds_seat() -> bool:
                    return _session_holds_seat(entry, entry.orchestrator.session)

                claim, ack = default_callback_source(
                    session_id=active_session_id, holds_seat=holds_seat
                )
                entry.wake = manager_loop_wake.WakeConsumer(
                    claim=claim,
                    ack=ack,
                    dispatch=lambda member, done: _wake_dispatch(repo, member, done),
                    cap_per_hour=entry.wake_cap_per_hour,
                    idle_poll_seconds=WAKE_IDLE_POLL_SECONDS,
                    retry_poll_seconds=WAKE_RETRY_POLL_SECONDS,
                )
            entry.wake.start()
    if retired is not None:
        retired.stop()


def _detach_wake(entry: _Entry) -> manager_loop_wake.WakeConsumer | None:
    """Forget this repository's wake consumer and return it; the caller holds ``wake_lock``.

    Stopping joins the consumer's thread, so the caller does that after releasing the lock.
    """

    wake, entry.wake = entry.wake, None
    return wake


def _stop_wake(entry: _Entry) -> None:
    """Stop and forget this repository's wake consumer, if any."""

    with entry.wake_lock:
        wake = _detach_wake(entry)
    if wake is not None:
        wake.stop()


def _clear_suspension(entry: _Entry) -> None:
    """The owner is acting again: lift a stop's suspension and un-park an auth-failed wake."""

    wake = entry.wake
    if wake is not None:
        wake.resume()


def _provider_failure(last_turn: dict[str, Any] | None) -> str | None:
    """Why the last turn failed, when the provider is the cause; None otherwise."""

    if last_turn is None or last_turn.get("ok") is not False:
        return None
    return manager_loop_wake.classify_failure(last_turn.get("errors") or ())


def _wake_status(entry: _Entry) -> dict[str, Any]:
    with entry.wake_lock:
        wake = entry.wake
    if wake is None:
        return {
            "running": False,
            "queued": 0,
            "turns_this_hour": 0,
            "cap": entry.wake_cap_per_hour,
            "in_flight": 0,
            "failed_turns": 0,
            "parked_reason": None,
            "retry_in_seconds": 0.0,
        }
    return wake.status()
