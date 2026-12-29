"""Provider-neutral manager callback mailbox (NF-2026-00240, NF-2026-00805).

One owner for everything a direct-chat manager needs to run the callback
loop without assembling it by hand:

* :func:`resolve_mailbox_route` -- the verified mailbox route of THIS process
  (a Claude Code session, else a verified OpenCode session).  The provider
  always comes from the verified route, never from a parameter or an
  environment toggle.
* :func:`manager_callback_wait` / :func:`manager_callback_ack` -- the
  provider-neutral MCP tools.  Both run the single implementation in
  ``manager_callback_wait.route_callback_wait``/``route_callback_ack``, which
  the Claude-named aliases run too, so lease/ack two-phase semantics and
  idempotence are identical on every route.
* :func:`opencode_manager_identity` -- the fail-closed OpenCode manager
  identity, bound to the exact repository and OpenCode session.
* :func:`mailbox_block` -- the ``mailbox`` block ``manager_bootstrap``
  returns: delivery mode, the exact watcher argv, the wait/ack tool names and
  the ``owner_escalations`` of ``review_wait_escalation``.
* :func:`subscription_health` -- ``subscribed`` only while a live watcher
  lease (the ``manager_callback_watch`` heartbeat naming this route's
  provider) exists for the route, ``passive_mailbox`` otherwise.  Both carry
  ``wake_path``; on a Claude route with waiting work and no lease they also
  carry ``blockers: ["wake_path_missing"]`` (NF-2026-02905).

OpenCode route descriptor (the OpenCode side of the contract): the process
that owns an OpenCode session -- the OpenCode CLI/TUI, through its AIWorkHub
plugin -- writes ``.aiworkhub/runtime/manager_routes/opencode/<pid>.json``::

    {"provider": "opencode", "pid": <pid>, "session_id": "ses_...",
     "repo_id": "repo_<32 hex>", "repo_root": "<absolute repository root>",
     "start_ticks": <the owner pid's process start ticks>}

:func:`write_opencode_route_descriptor` writes one atomically.  The route is
verified only when exactly one well-formed descriptor names this repository
(``repo_id`` AND resolved ``repo_root``), its ``pid`` is the file name, that
pid is a same-user ancestor of this MCP server whose CURRENT start ticks
equal the recorded ``start_ticks`` (so a stale descriptor whose pid was
reused never verifies), and no Claude Code ancestry is present.  A
descriptor without ``start_ticks``, or whose owner's ticks are unreadable,
is refused.  A descriptor alone (any same-user process can write one) is an
unverified claim and is refused; so is a bare environment variable.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import callback_store
from . import review_wait_escalation
from . import tool_guard_hook
# The single cross-platform pid-identity primitive (pid reuse fencing).
from .platform_io import atomic_replace
from .runtime_temp import process_start_ticks

SCHEMA_ID = "aiworkhub.manager_mailbox.v1"
OPENCODE_PROVIDER = callback_store.OPENCODE_PROVIDER
CLAUDE_PROVIDER = "claude"
# The routes that receive callbacks through this mailbox (wait/ack + watcher).
MAILBOX_PROVIDERS: tuple[str, ...] = (CLAUDE_PROVIDER, OPENCODE_PROVIDER)
SUBSCRIBED_DELIVERY = "subscribed"
WATCHER_LEASE_ABSENT = "watcher_lease_absent"
# The blocker health names while callbacks or cards wait and nothing can wake the manager.
WAKE_PATH_MISSING = "wake_path_missing"
WATCH_TIMEOUT_SECONDS = 86400

OPENCODE_ROUTE_DIR_PARTS = (".aiworkhub", "runtime", "manager_routes", "opencode")
OPENCODE_DESCRIPTOR_MAX_BYTES = 4096
OPENCODE_DESCRIPTOR_SCAN_LIMIT = 64
OPENCODE_ANCESTOR_MAX_DEPTH = 12
# OpenCode session ids are ``ses_`` plus an ASCII alphanumeric tail.
_OPENCODE_SESSION_RE = re.compile(r"^ses_[A-Za-z0-9]{8,128}$")
_REPO_ID_RE = re.compile(r"^repo_[a-f0-9]{32}$")
_NO_ROUTE_REASON = "verified_claude_manager_required"
NEUTRAL_NO_ROUTE_REASON = "verified_mailbox_manager_required"


def _passive_delivery() -> str:
    from . import callback_bridge  # lazy: the owner of the delivery vocabulary

    return str(callback_bridge.PASSIVE_MAILBOX_DELIVERY)


# --- OpenCode identity -------------------------------------------------------


@dataclass(frozen=True)
class OpenCodeRouteProbe:
    """The verified OpenCode identity, else ``None`` and the refusing step."""

    identity: dict[str, str] | None
    reason: str


def opencode_route_dir(root: str | Path) -> Path:
    return Path(root).joinpath(*OPENCODE_ROUTE_DIR_PARTS)


def opencode_route_descriptor(
    root: str | Path, *, pid: int, session_id: str, repo_id: str,
) -> dict[str, Any]:
    """The descriptor an OpenCode session owner publishes; refuses bad input."""

    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        raise ValueError("opencode_route_pid_invalid")
    if not _OPENCODE_SESSION_RE.fullmatch(str(session_id or "")):
        raise ValueError("opencode_session_id_invalid")
    if not _REPO_ID_RE.fullmatch(str(repo_id or "")):
        raise ValueError("opencode_repo_id_invalid")
    start_ticks = process_start_ticks(pid)
    if start_ticks is None:  # an unknown owner identity is never published
        raise ValueError("opencode_route_owner_start_ticks_unavailable")
    return {
        "provider": OPENCODE_PROVIDER,
        "pid": pid,
        "session_id": session_id,
        "repo_id": repo_id,
        "repo_root": Path(root).resolve().as_posix(),
        "start_ticks": int(start_ticks),
    }


def write_opencode_route_descriptor(
    root: str | Path, *, pid: int, session_id: str, repo_id: str,
) -> Path:
    """Atomically publish this repository's OpenCode route descriptor for ``pid``."""

    record = opencode_route_descriptor(root, pid=pid, session_id=session_id, repo_id=repo_id)
    directory = opencode_route_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{pid}.json"
    scratch = directory / f"{pid}.json.{os.getpid()}.tmp"
    try:
        scratch.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        atomic_replace(scratch, target)
    finally:
        try:
            scratch.unlink()
        except OSError:
            pass
    return target


def _read_descriptor(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(OPENCODE_DESCRIPTOR_MAX_BYTES + 1)
    except OSError:
        return None, "opencode_route_descriptor_unreadable"
    if len(raw) > OPENCODE_DESCRIPTOR_MAX_BYTES:
        return None, "opencode_route_descriptor_oversized"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "opencode_route_descriptor_malformed"
    if not isinstance(data, dict) or data.get("provider") != OPENCODE_PROVIDER:
        return None, "opencode_route_descriptor_malformed"
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or path.stem != str(pid):
        return None, "opencode_route_pid_invalid"
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not _OPENCODE_SESSION_RE.fullmatch(session_id):
        return None, "opencode_session_id_invalid"
    if not isinstance(data.get("repo_id"), str) or not isinstance(data.get("repo_root"), str):
        return None, "opencode_route_descriptor_malformed"
    ticks = data.get("start_ticks")
    if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks < 0:
        return None, "opencode_route_start_ticks_missing"  # no owner identity: refused
    return data, ""


def probe_opencode_route() -> OpenCodeRouteProbe:
    """Verify this MCP server as the manager of one exact OpenCode session.

    Cheap when OpenCode is not in use: a missing descriptor directory refuses
    before any storage or process inspection.  Every other failure refuses
    with the step that refused; nothing is ever guessed.
    """

    from . import core  # lazy: core imports this module
    from . import manager_route_probe  # lazy: cycle-safe

    def refuse(reason: str) -> OpenCodeRouteProbe:
        return OpenCodeRouteProbe(None, reason)

    try:
        root = Path(core.repo_root())
        directory = opencode_route_dir(root)
        if not directory.is_dir():
            return refuse("opencode_route_descriptor_absent")
        entries = sorted(directory.glob("*.json"))
    except Exception as exc:  # noqa: BLE001 -- an unresolvable repository is no identity
        return refuse(f"repository_unavailable:{type(exc).__name__}")
    if not entries:
        return refuse("opencode_route_descriptor_absent")
    if len(entries) > OPENCODE_DESCRIPTOR_SCAN_LIMIT:
        return refuse("opencode_route_descriptor_limit_exceeded")
    try:
        readiness = core.task_store.storage_readiness(root, integrity_check=False)
    except Exception as exc:  # noqa: BLE001 -- an unreadable store is no identity
        return refuse(f"storage_readiness_unavailable:{type(exc).__name__}")
    repo_id = str(getattr(readiness, "repo_id", "") or "")
    if not getattr(readiness, "ready", False) or not repo_id:
        return refuse("storage_not_ready")
    resolved_root = root.resolve()
    matches: list[dict[str, Any]] = []
    reason = "opencode_route_descriptor_absent"
    for entry in entries:
        data, defect = _read_descriptor(entry)
        if data is None:
            reason = defect
            continue
        if data["repo_id"] != repo_id:
            reason = "opencode_route_repo_id_mismatch"
            continue
        try:
            same_root = Path(data["repo_root"]).resolve() == resolved_root
        except (OSError, RuntimeError, ValueError):
            same_root = False
        if not same_root:
            reason = "opencode_route_repo_root_mismatch"
            continue
        if not core._pid_in_same_uid_ancestor_chain(data["pid"], max_depth=OPENCODE_ANCESTOR_MAX_DEPTH):
            reason = "opencode_route_owner_not_ancestor"
            continue
        # A bare pid is no identity (pids are recycled): the live owner must be
        # the very process that published the descriptor.  Unreadable -> refused.
        live_ticks = process_start_ticks(data["pid"])
        if live_ticks is None:
            reason = "opencode_route_owner_start_ticks_unavailable"
            continue
        if int(live_ticks) != data["start_ticks"]:
            reason = "opencode_route_owner_start_ticks_mismatch"
            continue
        matches.append(data)
    if not matches:
        return refuse(reason)
    if len(matches) > 1:
        return refuse("opencode_route_ambiguous")
    if manager_route_probe.claude_ancestry_present():
        return refuse("claude_ancestry_present")
    match = matches[0]
    session_id = str(match["session_id"])
    return OpenCodeRouteProbe(
        {
            "provider": OPENCODE_PROVIDER,
            "session_id": session_id,
            "thread_id": session_id,
            "window_id": f"opencode_{match['pid']}",
            "route_state": "ready",
            "callback_supported": "true",
        },
        "",
    )


def opencode_manager_identity() -> dict[str, str] | None:
    """The verified OpenCode manager identity, else ``None`` (fail closed)."""

    return probe_opencode_route().identity


# --- route resolution ----------------------------------------------------------


@dataclass(frozen=True)
class MailboxRoute:
    provider: str
    identity: Mapping[str, str]

    @property
    def origin(self) -> str:
        return str(self.identity.get("session_id") or "")


def mailbox_route_from(route: Mapping[str, Any] | None) -> MailboxRoute | None:
    """The mailbox route a verified ``manager_route`` names, else ``None``."""

    if not isinstance(route, Mapping):
        return None
    provider = str(route.get("provider") or "").strip().lower()
    session_id = str(route.get("session_id") or "").strip()
    if provider not in MAILBOX_PROVIDERS or not session_id:
        return None
    identity = {str(key): str(value) for key, value in route.items() if isinstance(value, str)}
    identity.update(provider=provider, session_id=session_id)
    return MailboxRoute(provider, identity)


def resolve_mailbox_route() -> MailboxRoute | None:
    """This process's verified mailbox route: Claude first, then OpenCode.

    A verified Codex route outranks any OpenCode descriptor (the same order as
    ``core._live_manager_identity``), so a descriptor can never turn a
    Codex-hosted server into an OpenCode mailbox consumer.
    """

    from . import core  # lazy: core imports this module

    claude = core._claude_manager_identity()
    if claude is not None:
        return mailbox_route_from({**claude, "provider": CLAUDE_PROVIDER})
    # The OpenCode probe first: usually no descriptor, one directory read.  The
    # Codex probe can run ``PRAGMA quick_check`` on the whole task store, and
    # every manager reply comes through here.
    opencode = opencode_manager_identity()
    if opencode is None or core._codex_manager_identity() is not None:
        return None
    return mailbox_route_from(opencode)


def _route_refusal() -> dict[str, Any]:
    """Who owns this caller's wakes when it holds no mailbox route."""

    from . import core  # lazy: core imports this module

    refusal = dict(core._claude_lane_refusal())
    if refusal.get("reason") == _NO_ROUTE_REASON:
        refusal["reason"] = NEUTRAL_NO_ROUTE_REASON
        refusal["opencode_route_probe"] = probe_opencode_route().reason
    return refusal


# --- the provider-neutral tools ------------------------------------------------


def manager_callback_wait(
    timeout_seconds: int = 240,
    ack_batch_id: str = "",
    ack_lease_id: str = "",
    watch_request_ids: Sequence[str] | None = None,
    include_other_origin: bool = False,
) -> dict[str, Any]:
    """Wait for one callback batch of this process's verified mailbox route.

    Identical to ``claude_callback_wait`` on a Claude route (same batch, lease
    and ack results); on a verified OpenCode route the lane is ``opencode``.
    Pass the previous ``callback_ready`` reply's ``batch_id``/``lease_id`` as
    ``ack_batch_id``/``ack_lease_id`` so the loop is one repeated call.
    """

    from . import callback_watch  # lazy: cycle-safe
    from . import manager_callback_wait as waiting  # lazy: core re-exports it

    route = resolve_mailbox_route()
    if route is None:
        refusal = _route_refusal()
        if watch_request_ids and refusal["reason"] in callback_watch.WATCHABLE_LANE_OWNERS:
            return callback_watch.read_only_watch(refusal, watch_request_ids, timeout_seconds)
        return {"ok": False, **refusal}
    return waiting.route_callback_wait(
        route.identity, route.provider, timeout_seconds, ack_batch_id, ack_lease_id,
        watch_request_ids, include_other_origin, tools=waiting.MANAGER_CALLBACK_TOOLS,
    )


def manager_callback_ack(batch_id: str, lease_id: str) -> dict[str, Any]:
    """Acknowledge one batch on this process's verified mailbox route."""

    from . import manager_callback_wait as waiting  # lazy: core re-exports it

    route = resolve_mailbox_route()
    if route is None:
        return {"ok": False, **_route_refusal()}
    return waiting.route_callback_ack(route.identity, route.provider, batch_id, lease_id)


# --- watcher lease, health and the bootstrap block -----------------------------


def _heartbeat_provider(path: Path) -> str | None:
    """The ``provider`` a heartbeat names, else ``None`` (unreadable or none)."""

    try:
        raw = b""
        for attempt in range(tool_guard_hook._HEARTBEAT_OPEN_ATTEMPTS):
            try:
                with open(path, "rb") as handle:
                    raw = handle.read(tool_guard_hook._HEARTBEAT_MAX_BYTES + 1)
                break
            except PermissionError:
                # Windows: an open racing the watcher's os.replace is a transient
                # sharing violation. Retry only this error, bounded exactly as
                # tool_guard_hook._heartbeat_live does; a spent bound falls through.
                if attempt + 1 >= tool_guard_hook._HEARTBEAT_OPEN_ATTEMPTS:
                    raise
                time.sleep(tool_guard_hook._HEARTBEAT_OPEN_RETRY_SECONDS)
        if len(raw) > tool_guard_hook._HEARTBEAT_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    provider = data.get("provider") if isinstance(data, dict) else None
    return provider if isinstance(provider, str) and provider else None


def watcher_lease_live(root: str | Path, provider: str, origin_thread_id: str) -> bool:
    """A live ``manager_callback_watch`` holds the lease for this exact route.

    The lease is the watcher heartbeat (``tool_guard_hook`` owns its path and
    liveness rule; the Stop guard's provider-less read is unchanged) that also
    names exactly this route's provider.  Fails closed: no path, an unreadable,
    stale or foreign-provider heartbeat, one without a provider (an older
    watcher) or a dead pid is no lease.  The root is resolved exactly as the
    watcher resolves its ``--repo``."""

    if not provider:
        return False
    try:
        resolved = Path(root).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    path = tool_guard_hook.manager_watch_heartbeat_path(resolved, origin_thread_id)
    if path is None or _heartbeat_provider(path) != provider:
        return False
    return tool_guard_hook._heartbeat_live(path, datetime.now(timezone.utc))


def _subscription(root: str | Path, route: MailboxRoute | None) -> dict[str, str]:
    if route is None or not route.origin:
        return {"delivery_mode": _passive_delivery(), "reason": "mailbox_route_unverified"}
    try:
        live = watcher_lease_live(root, route.provider, route.origin)
    except Exception as exc:  # noqa: BLE001 -- an unreadable lease is no lease
        return {"delivery_mode": _passive_delivery(), "reason": f"watcher_lease_unreadable:{type(exc).__name__}"}
    if live:
        return {"delivery_mode": SUBSCRIBED_DELIVERY, "reason": ""}
    return {"delivery_mode": _passive_delivery(), "reason": WATCHER_LEASE_ABSENT}


def _oldest_instant(stamps: Sequence[str]) -> str:
    """The earliest of ``stamps`` as ISO-8601, else '' (none, or one is unreadable)."""

    parsed = [callback_store.parse_utc_timestamp(stamp) for stamp in stamps]
    known = [stamp for stamp in parsed if stamp is not None]
    return min(known).isoformat() if known and len(known) == len(parsed) else ""


def _wake_path(root: str | Path, route: MailboxRoute | None, state: Mapping[str, str]) -> dict[str, Any]:
    """``wake_path``, plus ``blockers`` when nothing can wake a Claude manager.

    ``state`` is the route's :func:`_subscription`.  ``missing`` means callbacks
    or cards of this route wait while no watcher lease exists; only a Claude
    route makes that a blocker (NF-2026-02905).  An unreadable lease is no lease,
    as in :func:`_subscription`, and its ``reason`` is named; an unreadable store
    is ``unknown``, never ``idle``.  Read-only; never raises.
    """

    if state["delivery_mode"] == SUBSCRIBED_DELIVERY:
        return {"wake_path": {"state": "live"}}
    if route is None:
        return {"wake_path": {"state": "unknown", "reason": state["reason"]}}
    try:
        from . import core  # lazy: core imports this module

        conn = core._canonical_connect(readonly=True, repo=root)
        try:
            backlog = callback_store.manager_inbox_backlog(
                conn, provider=route.provider, origin_thread_id=route.origin,
            )
            waiting = review_wait_escalation.read_waiting_cards(conn)
        finally:
            conn.close()
        callbacks = int(backlog["backlog_count"])
        cards = [
            card for card in waiting
            if card.origin_thread_id == route.origin and card.provider in ("", route.provider)
        ]
        if not callbacks and not cards:
            return {"wake_path": {"state": "idle"}}
        stamps = [card.waiting_since for card in cards]
        if callbacks:
            stamps.append(str(backlog["oldest_pending_at"]))
        missing: dict[str, Any] = {
            "wake_path": {
                "state": "missing",
                "waiting_callbacks": callbacks,
                "waiting_cards": len(cards),
                "oldest_waiting_at": _oldest_instant(stamps),
            }
        }
    except Exception as exc:  # noqa: BLE001 -- health must never raise
        return {"wake_path": {"state": "unknown", "reason": type(exc).__name__}}
    if state["reason"] != WATCHER_LEASE_ABSENT:
        missing["wake_path"]["reason"] = state["reason"]
    if route.provider == CLAUDE_PROVIDER:
        missing["blockers"] = [WAKE_PATH_MISSING]
    return missing


def _owner_escalations(root: str | Path) -> dict[str, Any]:
    """``owner_escalations`` (NF-2026-02905) for health and the mailbox block.

    Never raises: an unreadable store is an empty list plus a named
    ``owner_escalations_error``, never a silent all-clear.
    """

    try:
        return review_wait_escalation.check_escalations(root)
    except Exception as exc:  # noqa: BLE001 -- health and the block must stay available
        return {"owner_escalations": [], "owner_escalations_error": f"unavailable:{type(exc).__name__}"}


def subscription_health(root: str | Path, identity: Mapping[str, Any] | None) -> dict[str, Any]:
    """Health keys for the live wake subscription (NF-2026-00805).

    ``identity`` is the route health already verified (Claude); without one
    the OpenCode route is resolved.  Never raises; never green by default.
    ``dispatcher_health`` merges these keys over its own, so this never returns
    ``ok`` or ``problems``: a missing wake path is named in ``blockers``.
    The owner escalations ride along (NF-2026-02910), so the dashboard reads
    them from the health it already fetches.
    """

    try:
        route = mailbox_route_from(
            {**identity, "provider": CLAUDE_PROVIDER} if identity else opencode_manager_identity()
        )
    except Exception:  # noqa: BLE001 -- health must never raise
        route = None
    state = _subscription(root, route)
    return {
        "mailbox_subscription": state["delivery_mode"],
        "mailbox_subscription_reason": state["reason"],
        "mailbox_route": {"provider": route.provider, "origin_thread_id": route.origin} if route else {},
        **_wake_path(root, route, state),
        **_owner_escalations(root),
    }


def watch_argv(root: str | Path, provider: str, origin_thread_id: str) -> tuple[list[str], dict[str, str]]:
    """``(argv, env)`` that start the watcher for this exact route, unchanged."""

    prefix, env = tool_guard_hook.watcher_launcher(root)
    argv = [
        *prefix,
        "--repo", Path(root).as_posix(),
        "--provider", provider,
        "--origin-thread-id", origin_thread_id,
        "--timeout", str(WATCH_TIMEOUT_SECONDS),
    ]
    return argv, dict(env)


def wake_armed(root: str | Path, provider: str) -> bool:
    """True when the harness itself wakes this route's session on a callback."""

    return provider == CLAUDE_PROVIDER and tool_guard_hook.watch_wake_armed(root)


def mailbox_loop_text(root: str | Path, provider: str, wait_tool: str) -> str:
    """The ``mailbox.loop`` instruction for one route.

    A Claude route whose repository installs the asyncRewake ``--watch-wake``
    Stop hook (:func:`tool_guard_hook.watch_wake_armed`) has its wake armed by
    the harness, so the manager must not start ``watch_argv`` by hand.  Every
    other route keeps the manual watcher loop.
    """

    if wake_armed(root, provider):
        return (
            "the Stop hook arms the wake for this repository: do not start watch_argv; end the turn, "
            f"and when woken call {wait_tool} with the previous reply's batch_id/lease_id as "
            "ack_batch_id/ack_lease_id"
        )
    return (
        "start watch_argv (with watch_env) in the background once; when it exits a callback "
        f"is pending: call {wait_tool} with the previous reply's batch_id/lease_id as "
        "ack_batch_id/ack_lease_id, then start the watcher again"
    )


def mailbox_block(manager_route: Mapping[str, Any] | None, root: str | Path) -> dict[str, Any]:
    """The ``mailbox`` block of ``manager_bootstrap`` for the verified route."""

    from . import manager_callback_wait as waiting  # lazy: core re-exports it

    wait_tool, ack_tool = waiting.MANAGER_CALLBACK_TOOLS
    route = mailbox_route_from(manager_route)
    if route is None:
        provider = str(manager_route.get("provider") or "") if isinstance(manager_route, Mapping) else ""
        return {
            "schema_id": SCHEMA_ID,
            "available": False,
            "provider": provider,
            "reason": f"not_a_mailbox_route:{provider}" if provider else "manager_route_unverified",
            "wait_tool": wait_tool,
            "ack_tool": ack_tool,
        }
    argv, env = watch_argv(root, route.provider, route.origin)
    state = _subscription(root, route)
    block: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "available": True,
        "provider": route.provider,
        "origin_thread_id": route.origin,
        "delivery_mode": state["delivery_mode"],
        "delivery_mode_reason": state["reason"],
        "watch_argv": argv,
        "watch_env": env,
        # Importable through the stable entry, which finds the package itself
        # (argv is [python, entry, module]), or through ``-m`` with a PYTHONPATH.
        "watch_importable": argv[1] != "-m" or "PYTHONPATH" in env,
        "wait_tool": wait_tool,
        "ack_tool": ack_tool,
        "loop": mailbox_loop_text(root, route.provider, wait_tool),
    }
    if route.provider == CLAUDE_PROVIDER:
        block["alias_tools"] = list(waiting.CLAUDE_CALLBACK_TOOLS)
    block.update(_wake_path(root, route, state))
    block.update(_owner_escalations(root))
    return block


# --- the manager-reply wake notice (NF-2026-02993) ------------------------------

# A manager without a running watcher never reads dispatcher health, so its own
# tool replies carry the missing wake path.  One store read per route per window.
MAILBOX_NOTICE_TTL_S = 30.0
# LRU bound on cached routes (``MAX_*_ENTRIES``: the declared-invariants bound name).
MAX_MAILBOX_NOTICE_CACHE_ENTRIES = 32
_notice_clock = time.monotonic
_NOTICE_CACHE: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any] | None]] = OrderedDict()
_NOTICE_LOCK = threading.Lock()
NOTICE_CACHE_STATS = {"hits": 0, "misses": 0}
# NF-2026-03273: what was last sent per route, ``(sent_at, (waiting_callbacks,
# waiting_cards))``; same lock, clock and LRU bound as the cache above.  A notice
# repeats on a changed count, or while a callback waits every this many seconds.
MAILBOX_NOTICE_RESEND_S = 300.0
_NOTICE_SENT: OrderedDict[tuple[str, str, str], tuple[float, tuple[int, int]]] = OrderedDict()


def _notice_key(root: str | Path, route: MailboxRoute) -> tuple[str, str, str]:
    """The per-route key of both notice maps: ``(repository, provider, origin)``."""

    return (Path(root).resolve().as_posix(), route.provider, route.origin)


def clear_mailbox_notice_cache() -> None:
    """Drop every cached and every sent notice and reset the hit/miss counters."""

    with _NOTICE_LOCK:
        _NOTICE_CACHE.clear()
        _NOTICE_SENT.clear()
        NOTICE_CACHE_STATS.update(hits=0, misses=0)


def _notice_from_store(root: str | Path, route: MailboxRoute, state: Mapping[str, str]) -> tuple[bool, dict[str, Any] | None]:
    """``(cacheable, notice)`` from the one wake-path computation; ``unknown`` is never cached."""

    wake = _wake_path(root, route, state)["wake_path"]
    if wake.get("state") != "missing":
        return wake.get("state") != "unknown", None
    from . import manager_callback_wait as waiting  # lazy: core re-exports it

    wait_tool = waiting.MANAGER_CALLBACK_TOOLS[0]  # the wait_tool mailbox_block reports
    return True, {
        "waiting_callbacks": int(wake["waiting_callbacks"]),
        "waiting_cards": int(wake["waiting_cards"]),
        "oldest_waiting_at": str(wake["oldest_waiting_at"]),
        "next": f"call {wait_tool}" if wake_armed(root, route.provider)
        else f"aiworkhub_manager_bootstrap returns mailbox.watch_argv; or call {wait_tool}",
    }


def mailbox_notice(root: str | Path, route: MailboxRoute | Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``{waiting_callbacks, waiting_cards, oldest_waiting_at, next}`` while the
    route's wake path is ``missing``, else ``None``.

    ``next`` is one short line naming the wait tool; the watcher argv is not
    repeated on every reply, ``manager_bootstrap`` returns it as ``mailbox.watch_argv``.
    A live watcher lease, an idle backlog or an unverified route is ``None``.
    The lease (a heartbeat file) is read on every call; the store-derived result
    is cached per ``(root, provider, origin)`` for :data:`MAILBOX_NOTICE_TTL_S`
    (bounded LRU, counted in :data:`NOTICE_CACHE_STATS`).  An unreadable store
    is rechecked, never cached.  Never raises: any failure is ``None``.
    """

    try:
        mailbox = route if isinstance(route, MailboxRoute) else mailbox_route_from(route)
        if mailbox is None or not mailbox.origin:
            return None
        state = _subscription(root, mailbox)
        if state["delivery_mode"] == SUBSCRIBED_DELIVERY:
            return None
        key = _notice_key(root, mailbox)
        now = _notice_clock()
        with _NOTICE_LOCK:
            cached = _NOTICE_CACHE.get(key)
            if cached is not None and now - cached[0] < MAILBOX_NOTICE_TTL_S:
                NOTICE_CACHE_STATS["hits"] += 1
                _NOTICE_CACHE.move_to_end(key)
                notice = cached[1]
                return None if notice is None else dict(notice)
            NOTICE_CACHE_STATS["misses"] += 1
        cacheable, notice = _notice_from_store(root, mailbox, state)
        if cacheable:
            with _NOTICE_LOCK:
                _NOTICE_CACHE[key] = (now, notice)
                _NOTICE_CACHE.move_to_end(key)
                while len(_NOTICE_CACHE) > MAX_MAILBOX_NOTICE_CACHE_ENTRIES:
                    _NOTICE_CACHE.popitem(last=False)
        return None if notice is None else dict(notice)
    except Exception:  # noqa: BLE001 -- a notice never fails the reply it rides on
        return None


def mailbox_notice_once(root: str | Path, route: MailboxRoute | Mapping[str, Any] | None) -> dict[str, Any] | None:
    """:func:`mailbox_notice`, but only when it is news for this route (NF-2026-03273).

    Sent when the route has none on record, when ``waiting_callbacks`` or
    ``waiting_cards`` differs from the last one sent, or when a callback waits
    and :data:`MAILBOX_NOTICE_RESEND_S` have passed since it was sent
    (``oldest_waiting_at`` alone is not a change).  A healthy wake path
    (``mailbox_notice`` is ``None``) forgets the route, so the next missing
    path is announced at once.  The decision and its record are one step under
    the cache lock, so two parallel tool calls never both send.  Never raises.
    """

    try:
        mailbox = route if isinstance(route, MailboxRoute) else mailbox_route_from(route)
        if mailbox is None or not mailbox.origin:
            return None
        key = _notice_key(root, mailbox)
        notice = mailbox_notice(root, mailbox)  # takes the lock itself: call it outside ours
        with _NOTICE_LOCK:
            if notice is None:
                _NOTICE_SENT.pop(key, None)
                return None
            now = _notice_clock()
            counts = (int(notice["waiting_callbacks"]), int(notice["waiting_cards"]))
            last = _NOTICE_SENT.get(key)
            if last is not None and last[1] == counts and not (counts[0] > 0 and now - last[0] >= MAILBOX_NOTICE_RESEND_S):
                return None
            _NOTICE_SENT[key] = (now, counts)
            _NOTICE_SENT.move_to_end(key)
            while len(_NOTICE_SENT) > MAX_MAILBOX_NOTICE_CACHE_ENTRIES:
                _NOTICE_SENT.popitem(last=False)
        return notice
    except Exception:  # noqa: BLE001 -- a notice never fails the reply it rides on
        return None
