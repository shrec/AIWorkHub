"""Provider-neutral core of the AIWorkHub-owned manager agent loop.

RM-2026-00001, phase 1. Any model can act as a repository's manager through a
:class:`ManagerBackend`, so this module owns only what does not depend on the
provider: the persisted session record with its bounded event log, the bounded
rehydration brief a session starts from, and the orchestrator that keeps one
active session per repository and runs one turn at a time. Server wiring, the
MCP tool inventory, callback consumption and the dashboard panel are later
cards; nothing here launches a CLI or calls a model.

A conversation belongs to the repository, not to a provider: ``ensure`` attaches
to it, persisting a passive record with no backend or model when none exists,
while ``start`` still pins a route to a session. A pinned record left by an
older loop stays readable and is retired through its handoff, never reinterpreted.

Concurrency is refused, never queued: a second ``start`` while another session
holds the repository lock, and any operation while a turn is running, raise a
named :class:`ManagerLoopError`. The caller owns the retry, so a turn is never
silently parked behind another one. The one exception is ``ensure``, whose
concurrent callers wait for the one that persists the conversation and share it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol, runtime_checkable

from . import manager_chat_budget as chat_budget
from . import platform_io, repository_state
from .callback_store import _MANAGER_CHAT_EVENT_TAIL_BYTES
from .manager_loop_wake import classify_failure


# v1 records pin a route to the session and carry no successor link; they stay readable
# and are rewritten as v2 whenever their session is next saved.
SCHEMA_ID = "aiworkhub.manager_loop.v2"
LEGACY_SCHEMA_ID = "aiworkhub.manager_loop.v1"
STATE_DIRNAME = "manager_loop"
SESSION_STATUSES = frozenset({"active", "closed"})
EVENT_TYPES = frozenset({
    "assistant_text", "reasoning", "tool_call", "tool_result", "command", "file_change",
    "turn_end", "error", "provider_compacted",
})
# NF-2026-03172: the owner events a backend yields when the CLI replays a line injected mid-turn.
INJECTED_EVENT_TYPES = frozenset({"user_message", "callback"})
# NF-2026-03188: the loop's own request to end a running turn at a context limit; recorded as
# its own event, never as ``user_message``, and never part of what the turn was asked.
ROTATION_REQUEST_EVENT = "rotation_request"
ROTATION_REQUEST_PROMPT = (
    "Context limit reached ({basis}). Finish the step you are on, start nothing new and end "
    "this turn now: the session rotates and a successor continues the work from your handoff."
)
ECHOED_EVENT_TYPES = INJECTED_EVENT_TYPES | {ROTATION_REQUEST_EVENT}
OPEN_CARD_STATUSES = ("pending", "processing", "review", "blocked")
DEFAULT_BRIEF_BYTES = 12 * 1024
MIN_BRIEF_BYTES = 256
DEFAULT_CONTEXT_WINDOW_BYTES = 512 * 1024
DEFAULT_ROTATE_FRACTION = 0.75
# A fill fraction alone lets a 1M-token route re-bill 750k tokens every turn, so tokens cap it too.
DEFAULT_ROTATE_AT_TOKENS = 100_000
ROTATE_AT_TOKENS_ENV = "AIWORKHUB_MANAGER_ROTATE_AT_TOKENS"
MAX_EVENT_PAYLOAD_BYTES = 4 * 1024
# Payload fields bounded on their own, so a long one is cut without losing the rest.
FIELD_BOUNDS = {"output_tail": 8 * 1024, "output": 16 * 1024, "diff": 64 * 1024, "text": 64 * 1024}
# NF-2026-01233: a logged line, newline included, fits the seat-hold reader's tail
# whole however its fields escape, and the log is compacted by bytes as well as by count.
MAX_EVENT_LINE_BYTES = _MANAGER_CHAT_EVENT_TAIL_BYTES - 1
MAX_LOG_BYTES = 4 * 1024 * 1024
_TAIL_READ_BYTES = 256 * 1024
MAX_TURN_EVENTS = 1000
MAX_LOG_EVENTS = 500
MAX_HANDOFF_BYTES = 8 * 1024
MAX_TURN_EVENT_BYTES = 8 * 1024
PARTIAL_FIELD_BYTES = 64 * 1024
_PARTIAL_FIELDS = ("text", "reasoning", "command_output")
_SETTLES = {"assistant_text": "text", "reasoning": "reasoning", "command": "command_output"}
MAX_BRIEF_CARDS = 25
KEEP_CLOSED_SESSIONS = 20
SESSION_TOPIC = "management"
CONTEXT_QUERY = "manager_loop"
TURN_EVENT_TYPE = "manager_loop_turn"
# NF-2026-02532: the turn was not indexed because the manager tools resolve another repository.
MANAGER_AUTHORITY_SKIPPED_ERROR = "manager_authority_mismatch_skipped"
# The panel's per-send id that the user_message and queue_dropped events echo back.
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
TURN_TERMINAL_TYPES = frozenset({"turn_end", "error", "turn_stopped"})
TURN_STOPPED_ERROR = "turn_stopped"
# NF-2026-02318: a provider turn with no reply, no tool event and no usage is this error.
EMPTY_TURN_ERROR = "empty_provider_turn"
_TOOL_EVENT_TYPES = frozenset({"tool_call", "tool_result", "command", "file_change"})
# Usage fields that are not token counts: a turn with only these did no measurable work.
_USAGE_CONTEXT_FIELDS = frozenset({"context_window", "context_fill", "cost_usd"})
NO_HANDOFF = "(none: this is the first session)"
# BriefBuilder.for_compaction: what a hook process without a manager identity states instead.
COMPACTION_STATE_NOTE = (
    "not loaded by the compaction hook: call aiworkhub_manager_session_current_state"
)
COMPACTION_CONTEXT_NOTE = (
    "not loaded by the compaction hook: call aiworkhub_manager_context_graph_search"
    " when prior-conversation facts are needed"
)
HANDOFF_PROMPT = (
    "Session rotation ({reason}). Write the handoff your successor session starts from, "
    "in exactly five sections, in this order. "
    "'decisions:' one line per decision still in force, formatted "
    "`D-<n>: <decision> — why: <clause> [ev:<id>]`, optionally ending `(supersedes D-<m>)` "
    "when it replaces an earlier decision; carry earlier decisions forward under their number. "
    "'open:' what is still in flight. "
    "'next:' the first actions to take. "
    "'done:' only what this session finished. "
    "'archive:' one line per closed topic, formatted "
    "`<topic> — <outcome> [ev:<first>..<last>]`, so the successor can fetch its events "
    "instead of carrying them. Reply with the handoff only."
)
ROTATION_NOTE_LIMIT = 500


def normalize_rotation_note(value: object) -> str:
    """Whitespace-normalize an owner keep/drop note and clip it to ``ROTATION_NOTE_LIMIT``."""

    return " ".join(str(value or "").split())[:ROTATION_NOTE_LIMIT]


def rotation_keep_drop_clause(keep: str, drop: str) -> str:
    """The sentence appended to the handoff prompt when keep or drop is non-empty."""

    return (
        f" Keep verbatim under decisions/open: {keep}."
        f" Move to archive (refs only): {drop}."
    )
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
_FILE_SUFFIXES = {"sessions": ".json", "events": ".jsonl", "handoffs": ".md"}
_CLIP_MARK = "\n[truncated]"

Source = Callable[[], object]
Writer = Callable[..., Mapping[str, Any]]


class ManagerLoopError(RuntimeError):
    """A named refusal of the manager loop; the message is the reason code."""


class ManagerLoopBusy(ManagerLoopError):
    """A turn is running, so the new operation is refused rather than queued."""


@dataclasses.dataclass(frozen=True)
class ManagerSession:
    """One repository manager conversation.

    A legacy session is pinned to the ``backend_id`` and ``model`` it started on; a
    passive one leaves both empty, because its route belongs to each turn.
    ``previous_session_id`` names the closed session whose handoff a session continues.
    ``updated_at`` is when the owner last picked it (continue, restore, a route); that
    pick renews the manager seat lease like a turn does. ``context_baseline_tokens`` is
    the first measured turn's context on the provider conversation now bound to it.
    ``provider_compact_tokens`` is the newest observed ``provider_compacted.pre_tokens``:
    the point where the provider compacts on its own, carried into a successor.
    ``provider_compact_window`` is the ``context_window`` that compacting turn reported; the
    bound applies only to turns reporting that same window.
    """

    session_id: str
    repo_id: str
    backend_id: str
    model: str
    status: str
    created_at: str
    closed_at: str | None = None
    turn_count: int = 0
    context_estimate_bytes: int = 0
    handoff_ref: str | None = None
    previous_session_id: str | None = None
    title: str = ""
    updated_at: str = ""
    context_baseline_tokens: int | None = None
    provider_compact_tokens: int | None = None
    provider_compact_window: int | None = None
    cost_usd: float = 0.0
    unpriced_turns: int = 0
    last_turn_usd: float | None = None

    @property
    def passive(self) -> bool:
        """True while no backend or model is pinned to the conversation."""
        return not self.backend_id and not self.model

    def to_json(self) -> dict[str, Any]:
        return {"schema_id": SCHEMA_ID, **dataclasses.asdict(self)}

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> ManagerSession:
        fields = dataclasses.fields(cls)
        missing = [
            field.name for field in fields
            if field.default is dataclasses.MISSING and field.name not in payload
        ]
        if missing or payload.get("schema_id") not in (SCHEMA_ID, LEGACY_SCHEMA_ID):
            raise ManagerLoopError(f"session_record_invalid:{','.join(missing) or 'schema_id'}")
        if payload.get("status") not in SESSION_STATUSES:
            raise ManagerLoopError("session_record_invalid:status")
        known = {field.name: payload[field.name] for field in fields if field.name in payload}
        return cls(**known)


@runtime_checkable
class ManagerBackend(Protocol):
    """What a provider adapter implements; the loop never sees provider detail.

    ``send`` yields JSON dicts ``{"type": ..., "payload": {...}}`` whose type is
    one of :data:`EVENT_TYPES`, and an ``assistant_text`` payload carries its
    text under ``text``. A backend may report a failure either by raising or by
    yielding an ``error`` event, and the loop records both the same way.
    """

    def start(self, brief: str) -> str:
        """Open a provider session rehydrated from ``brief``; return its reference."""
        ...

    def send(self, message: str) -> Iterable[Mapping[str, Any]]:
        """Run one turn for ``message`` and yield its events."""
        ...

    def close(self) -> None:
        """Release the provider session."""
        ...


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_session_id() -> str:
    return f"mls-{uuid.uuid4().hex}"


def _failure(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:240]


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def _utf8(text: str) -> bytes:
    """``text`` as UTF-8; a lone surrogate becomes ``?`` instead of raising (NF-2026-03397)."""
    return text.encode("utf-8", "replace")


def _one_line(text: str) -> str:
    """``text`` with every line break collapsed to a space."""
    return " ".join(text.splitlines())


def keep_tail(text: str, limit: int) -> str:
    """The last ``limit`` UTF-8 bytes of ``text``."""
    data = _utf8(text)
    return text if len(data) <= limit else data[-limit:].decode("utf-8", "ignore")


def _clip(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` UTF-8 bytes, marking whatever was cut."""
    data = _utf8(text)
    if len(data) <= limit:
        return text
    keep = limit - len(_CLIP_MARK)
    return data[:keep].decode("utf-8", "ignore") + _CLIP_MARK if keep > 0 else ""


def _content_tag(text: str) -> str:
    """The first 12 hex of ``text``'s sha256: an idempotency-key suffix naming the content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _bounded_field(value: object, limit: int) -> tuple[object, int]:
    """``value`` within ``limit`` UTF-8 bytes, and its original size when it was cut.

    A non-string is serialized first, so a list, dict or None is bounded by its
    JSON text; a value that already fits is kept as it was, with size 0.
    """
    data = _utf8(value if isinstance(value, str) else _json(value))
    text = data.decode("utf-8")  # a lone surrogate is stored as ``?``, so the log stays valid UTF-8
    size = len(data)
    if size <= limit:
        return (text if isinstance(value, str) else json.loads(text)), 0
    return _clip(text, limit), size


def _bounded_payload(payload: Mapping[str, Any], shrink: int = 0) -> dict[str, Any]:
    """``payload`` as plain JSON with each :data:`FIELD_BOUNDS` field cut on its own.

    A cut bounded field leaves every other field intact and marks the payload
    ``truncated`` with the original bytes of what was cut. The remaining fields
    still collapse to a marked preview once they outgrow the payload bound.
    ``shrink`` halves every field bound that many times.
    """
    rest = {key: value for key, value in payload.items() if key not in FIELD_BOUNDS}
    data = _utf8(_json(rest))
    text = data.decode("utf-8")
    size = len(data)
    if size <= MAX_EVENT_PAYLOAD_BYTES:
        bounded: dict[str, Any] = dict(json.loads(text))
        cut = 0
    else:
        bounded = {"preview": _clip(text, MAX_EVENT_PAYLOAD_BYTES // 2)}
        cut = size
    for key, limit in FIELD_BOUNDS.items():
        if key in payload:
            bounded[key], original = _bounded_field(payload[key], limit >> shrink)
            cut += original
    if cut:
        bounded.update(truncated=True, original_bytes=cut)
    return bounded


def _parsed(lines: Iterable[str]) -> list[dict[str, Any]]:
    """The event records among ``lines``; a torn or malformed line is skipped."""
    records: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and type(item.get("seq")) is int:
            records.append(item)
    return records


def _tail_windows(path: Path) -> Iterator[tuple[list[str], bool]]:
    """The whole lines of ``path``'s tail, in windows that double until the file is read whole.

    NF-2026-01233: each window is ``(lines, whole_file)``, starting at :data:`_TAIL_READ_BYTES`;
    a window that begins mid-file drops its first, partial line. Nothing when ``path`` is no file.
    """
    if not path.is_file():
        return
    window = _TAIL_READ_BYTES
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        while True:
            start = max(0, size - window)
            handle.seek(start)
            data = handle.read()
            if start:
                data = data[data.find(b"\n") + 1:] if b"\n" in data else b""
            yield data.decode("utf-8", "ignore").splitlines(), not start
            window *= 2


def _tail_records(path: Path, enough: Callable[[list[dict[str, Any]]], bool]) -> list[dict[str, Any]]:
    """The newest records of the log at ``path``, read from its end.

    The window grows until ``enough`` holds for the records inside it or the file is read whole.
    """
    with contextlib.closing(_tail_windows(path)) as windows:
        for lines, whole in windows:
            records = _parsed(lines)
            if whole or enough(records):
                return records
    return []


def _last_seq(path: Path) -> int:
    """The ``seq`` of the newest whole record of the log at ``path``; 0 when none.

    Walks the tail from its end and stops at the first valid line, so a torn last line falls
    back to the line before it and one append parses a line, not the whole tail.
    """
    with contextlib.closing(_tail_windows(path)) as windows:
        for lines, whole in windows:
            for line in reversed(lines):
                found = _parsed([line])
                if found:
                    return int(found[0]["seq"])
            if whole:
                break
    return 0


def _ends_with_newline(path: Path) -> bool:
    """Whether the next line appended to ``path`` starts on its own line."""
    if not path.is_file():
        return True
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            return True
        handle.seek(-1, os.SEEK_END)
        return handle.read(1) == b"\n"


def _inbound_payload(text: str, *, task_id: str = "", images: int = 0, client_id: str = "") -> dict[str, Any]:
    """The payload of one ``user_message`` / ``callback`` event: its text and what came with it."""
    payload: dict[str, Any] = {"text": text}
    if task_id:
        payload["task_id"] = task_id
    if images:
        payload["images"] = images
    if client_id:
        payload["client_id"] = client_id
    return payload


def callback_message(callback: Mapping[str, Any]) -> tuple[str, str]:
    """A task callback as ``(task_id, "callback: <task_id> -> <state>")``; both parts are required."""
    task_id = str(callback.get("task_id") or "").strip()
    state = str(callback.get("state") or callback.get("transition") or "").strip()
    if not task_id or not state:
        raise ValueError("a callback needs a task_id and a state")
    return task_id, f"callback: {task_id} -> {state}"


def _normalize(raw: object) -> tuple[str, dict[str, Any]]:
    """One backend event as ``(type, payload)``; anything malformed becomes an error."""
    if not isinstance(raw, Mapping):
        return "error", {"source": "backend", "error": f"event_not_a_mapping:{type(raw).__name__}"}
    kind = str(raw.get("type") or "")
    if kind not in EVENT_TYPES:
        return "error", {"source": "backend", "error": f"unknown_event_type:{kind[:64]}"}
    payload = raw["payload"] if "payload" in raw else {k: v for k, v in raw.items() if k != "type"}
    return kind, dict(payload) if isinstance(payload, Mapping) else {"value": payload}


def _last_turn_usage(events: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    ends = [event for event in events if event.get("type") == "turn_end"]
    payload = ends[-1].get("payload") if ends else None
    usage = payload.get("usage") if isinstance(payload, Mapping) else None
    return usage if isinstance(usage, Mapping) else None


def _measured_fill(events: Iterable[Mapping[str, Any]]) -> float | None:
    """The last ``turn_end``'s provider-reported ``usage.context_fill``; ``None`` when unreported or invalid."""
    usage = _last_turn_usage(events)
    fill = usage.get("context_fill") if usage is not None else None
    if isinstance(fill, bool) or not isinstance(fill, (int, float)) or not 0 <= fill < float("inf"):
        return None
    return float(fill)


def _measured_window(events: Iterable[Mapping[str, Any]]) -> int | None:
    """The last ``turn_end``'s provider-reported ``usage.context_window``; ``None`` unless a positive int."""
    usage = _last_turn_usage(events)
    window = usage.get("context_window") if usage is not None else None
    return _valid_bound(window)


def _measured_tokens(events: Iterable[Mapping[str, Any]]) -> int | None:
    """The last call's context tokens (``context_fill`` x ``context_window``); ``None`` unless both are valid."""
    events = list(events)
    fill = _measured_fill(events)
    window = _measured_window(events)
    if fill is None or window is None:
        return None
    try:
        return round(fill * window)
    except OverflowError:
        return None


def _valid_bound(value: Any) -> int | None:
    """``value`` when it is a positive int (never a bool); otherwise ``None``."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _stored_baseline(session: ManagerSession) -> int | None:
    """The session's recorded baseline reading (its first context reading); ``None`` before one."""
    value = session.context_baseline_tokens
    return None if isinstance(value, bool) or not isinstance(value, int) else value


def _carried_bound(session: ManagerSession) -> tuple[int | None, int | None]:
    """The session's carried compaction point and the window it was observed under."""
    bound = _valid_bound(session.provider_compact_tokens)
    return bound, _valid_bound(session.provider_compact_window) if bound is not None else None


def _compaction_observation(events: Iterable[Mapping[str, Any]]) -> tuple[int, int | None] | None:
    """NF-2026-02420: the newest ``provider_compacted`` event's valid ``pre_tokens`` and the window.

    The window is the ``context_window`` its own turn's ``turn_end`` reported (``None`` when
    unreported), the identity of the provider the compaction point belongs to.
    """
    events = list(events)
    newest: tuple[int, Any] | None = None
    for event in events:
        payload = event.get("payload") if event.get("type") == "provider_compacted" else None
        found = _valid_bound(payload.get("pre_tokens")) if isinstance(payload, Mapping) else None
        if found is not None:
            newest = (found, event.get("turn"))
    if newest is None:
        return None
    bound, turn = newest
    return bound, _measured_window(event for event in events if event.get("turn") == turn)


def _empty_turn(events: Iterable[Mapping[str, Any]], reply: str) -> bool:
    """Whether a turn produced nothing: no reply, no tool event and zero or absent usage.

    Only token counts are evidence of work; ``context_window`` and ``context_fill``
    describe the conversation, not this turn.
    """
    events = list(events)
    if reply.strip() or any(event.get("type") in _TOOL_EVENT_TYPES for event in events):
        return False
    usage = _last_turn_usage(events) or {}
    return not any(
        not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0
        for key, value in usage.items()
        if key not in _USAGE_CONTEXT_FIELDS
    )


def _rotate_at_tokens_from_env() -> int:
    """``AIWORKHUB_MANAGER_ROTATE_AT_TOKENS`` as a non-negative int; the default when unset or invalid."""
    try:
        value = int(os.environ.get(ROTATE_AT_TOKENS_ENV, ""))
    except ValueError:
        return DEFAULT_ROTATE_AT_TOKENS
    return value if value >= 0 else DEFAULT_ROTATE_AT_TOKENS


def _not_ok(source: str, result: Mapping[str, Any]) -> dict[str, str]:
    return {"source": source, "error": str(result.get("error") or "not_ok")[:240]}


def _publish(path: Path, text: str | Callable[[], str]) -> None:
    """Stage ``text`` beside ``path``, then swap it in through the atomic writer.

    A callable is evaluated at the moment of staging, so what it reads of ``path`` is as
    current as the swap allows.
    """
    body = text() if callable(text) else text
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        staging.write_text(body, encoding="utf-8", newline="\n")
        platform_io.atomic_replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


# NF-2026-03397: one lock file per event log serializes seq read, line write and compaction
# across processes. It is not the turn lock (``active.lock``), which a running turn holds for
# minutes. The wait is bounded: past it the event is appended without the lock, so a stuck
# holder never costs an event or the turn.
EVENT_LOCK_WAIT_SECONDS = 3.0
_EVENT_LOCK_POLL_SECONDS = 0.01
# Lock files this thread is inside of: a nested append from the same thread must not wait on itself.
_event_locks_held = threading.local()


def _lock_within(path: Path, wait: float) -> int | None:
    """The descriptor holding the exclusive lock on ``path``, or None when ``wait`` ran out."""
    try:
        fd = platform_io.open_lock_file(path)
    except OSError:
        return None
    deadline = time.monotonic() + wait
    while True:
        try:
            platform_io.lock_fd(fd, blocking=False)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(_EVENT_LOCK_POLL_SECONDS)


@contextlib.contextmanager
def _event_lock(path: Path, wait: float) -> Iterator[None]:
    """Hold the lock file ``path`` for the block, waiting at most ``wait`` seconds for it."""
    held: set[str] = _event_locks_held.__dict__.setdefault("paths", set())
    key = str(path)
    if key in held:
        yield
        return
    fd = _lock_within(path, wait)
    held.add(key)
    try:
        yield
    finally:
        held.discard(key)
        if fd is not None:
            try:
                platform_io.unlock_fd(fd)
            finally:
                os.close(fd)


class SessionStore:
    """Session records, handoffs and bounded event logs for one repository.

    Everything lives under the repository's existing runtime state directory
    (``.aiworkhub/runtime/manager_loop``): ``sessions/<id>.json``,
    ``events/<id>.jsonl``, ``handoffs/<id>.md``, the ``active.lock`` an
    orchestrator holds for the life of a pinned session (and only while it
    persists a passive one), and the ``ensure.lock`` that queues concurrent
    ``ensure`` calls. Records, handoffs and selections are replaced whole
    through :func:`platform_io.atomic_replace`. An event log only grows by
    appending one line per event; every ``max_events``-th ``seq``, and any
    append that would take it past ``max_bytes``, compacts it to its newest
    ``max_events`` lines within half of ``max_bytes`` through the same atomic
    writer, and readers take only the tail they need. A torn
    last line left by a crash mid-append is skipped by every read and closed
    by the next append. ``seq`` keeps counting, so a first ``seq`` above 1
    says how much was dropped. Closed sessions beyond ``keep_closed`` are
    pruned oldest first.
    """

    def __init__(
        self,
        root: Path,
        repo_id: str,
        *,
        max_events: int = MAX_LOG_EVENTS,
        keep_closed: int = KEEP_CLOSED_SESSIONS,
        max_bytes: int = MAX_LOG_BYTES,
        event_lock_wait: float = EVENT_LOCK_WAIT_SECONDS,
    ) -> None:
        if max_events < 1 or keep_closed < 1:
            raise ValueError("max_events and keep_closed must be at least 1")
        self.root = Path(root)
        self.repo_id = repo_id
        self.max_events = max_events
        self.max_bytes = max_bytes
        self.keep_closed = keep_closed
        self.event_lock_wait = event_lock_wait

    @classmethod
    def for_repository(
        cls, state: repository_state.RepositoryState, **options: Any
    ) -> SessionStore:
        """The store inside ``state``'s runtime directory, bound to its repository id."""
        return cls(state.runtime_path / STATE_DIRNAME, state.manifest.repo_id, **options)

    @property
    def lock_path(self) -> Path:
        return self.root / "active.lock"

    @property
    def ensure_lock_path(self) -> Path:
        return self.root / "ensure.lock"

    @property
    def selection_path(self) -> Path:
        return self.root / "selected.json"

    def read_selection(self) -> str | None:
        """The session the panel chose to continue, or None when unset or unreadable."""
        path = self.selection_path
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        session_id = str(payload.get("session_id") or "")
        if not _SESSION_ID_RE.fullmatch(session_id):
            return None
        return session_id

    def write_selection(self, session_id: str) -> None:
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ManagerLoopError("session_id_invalid")
        _publish(
            self.selection_path,
            json.dumps({"session_id": session_id}, sort_keys=True) + "\n",
        )

    def clear_selection(self) -> None:
        self.selection_path.unlink(missing_ok=True)

    def _path(self, kind: str, session_id: str) -> Path:
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ManagerLoopError("session_id_invalid")
        return self.root / kind / f"{session_id}{_FILE_SUFFIXES[kind]}"

    def save(self, session: ManagerSession) -> None:
        record = json.dumps(session.to_json(), indent=2, sort_keys=True)
        _publish(self._path("sessions", session.session_id), record + "\n")

    def sessions(self) -> list[ManagerSession]:
        """Every session record, oldest first; a foreign or renamed one fails closed."""
        return self._sessions(skip_unreadable=False)

    def readable_sessions(self) -> list[ManagerSession]:
        """Every readable session record, oldest first: a torn one is skipped, a foreign one raises."""
        return self._sessions(skip_unreadable=True)

    def _sessions(self, *, skip_unreadable: bool) -> list[ManagerSession]:
        directory = self.root / "sessions"
        found: list[ManagerSession] = []
        for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
            try:
                session = ManagerSession.from_json(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                if skip_unreadable:
                    continue
                raise
            if session.repo_id != self.repo_id or path.name != f"{session.session_id}.json":
                raise ManagerLoopError(f"session_record_mismatch:{path.name}")
            found.append(session)
        return sorted(found, key=lambda item: (item.created_at, item.session_id))

    def latest_closed(self) -> ManagerSession | None:
        closed = [item for item in self.sessions() if item.status == "closed"]
        return max(closed, key=lambda item: (item.closed_at or "", item.session_id), default=None)

    def latest_compaction_pre_tokens(self, window: int | None) -> int | None:
        """The newest valid ``provider_compacted`` ``pre_tokens`` observed under ``window``, or ``None``.

        NF-2026-02420: a bound belongs to the ``context_window`` its compacting turn reported, so
        one observed under another window (another provider) never answers; an unknown window
        matches nothing. Sessions are read newest first and each log only to its bounded tail; a
        session record that already carries a (bound, window) pair answers without reading its log.
        """
        window = _valid_bound(window)
        if window is None:
            return None
        for session in reversed(self.sessions()):
            bound = _valid_bound(session.provider_compact_tokens)
            if bound is not None:
                observed: tuple[int, int | None] | None = (
                    bound, _valid_bound(session.provider_compact_window)
                )
            else:
                observed = _compaction_observation(self.events(session.session_id))
            if observed is not None and observed[1] == window:
                return observed[0]
        return None

    def save_handoff(self, session_id: str, text: str) -> None:
        _publish(self._path("handoffs", session_id), text)

    def read_handoff(self, session_id: str) -> str:
        path = self._path("handoffs", session_id)
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def events(self, session_id: str, after_seq: int | None = None) -> list[dict[str, Any]]:
        """The newest ``max_events`` records past ``after_seq``; a torn or malformed line is skipped.

        NF-2026-01233: read from the log's tail, only as far back as needed.
        """
        path = self._path("events", session_id)
        past = (lambda item: True) if after_seq is None else (lambda item: item["seq"] > after_seq)
        records = _tail_records(
            path, lambda found: len(found) >= self.max_events or not all(map(past, found))
        )
        return [item for item in records[-self.max_events:] if past(item)]

    def seq_range(self, session_id: str) -> tuple[int, int]:
        """The first and last ``seq`` still in the whole log; ``(0, 0)`` when it holds none."""
        path = self._path("events", session_id)
        last = _last_seq(path)
        if not last:
            return 0, 0
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                found = _parsed([line])
                if found:
                    return int(found[0]["seq"]), last
        return 0, 0

    def has_session(self, session_id: str) -> bool:
        """Whether a record or an event log exists for ``session_id``."""
        return (
            self._path("sessions", session_id).is_file()
            or self._path("events", session_id).is_file()
        )

    def append_event(self, session_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """Append ``event`` with the next ``seq`` and a bounded payload; return it.

        One line is appended, below :data:`MAX_EVENT_LINE_BYTES`: a line that
        escapes past it has every field bound halved until it fits. Only when
        ``seq`` reaches a multiple of ``max_events`` or the file would outgrow
        ``max_bytes`` is the log compacted to its newest ``max_events`` records
        within half of ``max_bytes`` and replaced whole through :func:`_publish`.
        The seq read, the write and the compaction run under the log's own lock file,
        waited for at most ``event_lock_wait`` seconds; past that the event is still appended.
        """
        path = self._path("events", session_id)
        with _event_lock(path.with_suffix(".lock"), self.event_lock_wait):
            return self._append_locked(path, event)

    def _append_locked(self, path: Path, event: Mapping[str, Any]) -> dict[str, Any]:
        torn = not _ends_with_newline(path)
        seq = _last_seq(path) + 1
        payload = event.get("payload") or {}
        # NF-2026-01233: one shrink per bit of the largest bound reaches empty fields.
        for shrink in range(max(FIELD_BOUNDS.values()).bit_length() + 1):
            record = {**event, "seq": seq, "payload": _bounded_payload(payload, shrink)}
            line = json.dumps(record, sort_keys=True)
            if len(line) <= MAX_EVENT_LINE_BYTES:
                break
        else:
            raise ValueError("manager_event_envelope_over_line_cap")
        size = path.stat().st_size if path.is_file() else 0
        if seq % self.max_events == 0 or size + len(line) + 1 > self.max_bytes:
            _publish(path, lambda: self._compacted(path, line))
            return record
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(("\n" if torn else "") + line + "\n")
        return record

    def _compacted(self, path: Path, line: str) -> str:
        """The log text after compaction: the newest records that fit, then ``line``."""
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        prior = [json.dumps(item, sort_keys=True) for item in _parsed(lines)]
        kept, room = [line], self.max_bytes // 2 - len(line) - 1
        for item in reversed(prior[max(0, len(prior) - (self.max_events - 1)):]):
            room -= len(item) + 1
            if room < 0:
                break
            kept.append(item)
        return "\n".join(reversed(kept)) + "\n"

    def prune(self) -> list[str]:
        """Delete the oldest closed sessions beyond ``keep_closed``; return their ids."""
        closed = sorted(
            (item for item in self.sessions() if item.status == "closed"),
            key=lambda item: (item.closed_at or "", item.session_id),
        )
        doomed = [item.session_id for item in closed[: -self.keep_closed]]
        for session_id in doomed:
            self.delete_session(session_id)
        return doomed

    def delete_session(self, session_id: str) -> None:
        """Remove one conversation's record, events and handoff."""
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ManagerLoopError("session_id_invalid")
        for kind in ("events", "handoffs", "sessions"):
            self._path(kind, session_id).unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            self._path("events", session_id).with_suffix(".lock").unlink(missing_ok=True)
        if self.read_selection() == session_id:
            self.clear_selection()


# The production brief sources and writers below import on first use. The loop
# core must stay importable -- and testable against fakes -- without the manager
# tool stack, which resolves a verified manager identity at call time.


def _open_cards(repo: Path) -> str:
    from . import review_orchestrator, task_store

    lines: list[str] = []
    for status in OPEN_CARD_STATUSES:
        # NF-2026-02896: read past the reviewers of closed subjects, so dropping
        # them never pushes a live card off the brief.
        rows = sorted(
            task_store.list_tasks(
                repo, status=status,
                limit=MAX_BRIEF_CARDS + review_orchestrator.ORPHAN_REVIEWER_ARCHIVE_LIMIT,
            ),
            key=lambda row: (str(row.get("updated_at") or ""), str(row.get("task_id") or "")),
            reverse=True,
        )
        live = (row for row in rows if not review_orchestrator.is_orphan_reviewer_row(repo, row))
        lines += [
            f"- [{status}] {row.get('task_id')} ({row.get('topic') or '?'}, {row.get('runner') or '?'})"
            for row in islice(live, MAX_BRIEF_CARDS)
        ]
    return "\n".join(lines) or "(no open cards)"


def _manager_authority(repo: Path | str | None) -> Path:
    """The manager tools' authority repository, refused unless it is the loop's own ``repo``.

    NF-2026-02318: the manager tools resolve the process's manager repository, never a
    session's, so a loop over another root (a test's ``tmp_path``) wrote its turns into
    the canonical Context Graph. Raises a named :class:`ManagerLoopError` instead.
    """
    from . import manager_ai_tools

    if repo is None:
        raise ManagerLoopError("manager_repo_unbound")
    context, manager = manager_ai_tools._manager_context()
    if context is None:
        raise ManagerLoopError(str(manager.get("error") or "verified_manager_identity_required"))
    authority = Path(context.authority_repo)
    if os.path.normcase(str(authority.resolve())) != os.path.normcase(str(Path(repo).resolve())):
        raise ManagerLoopError("manager_authority_mismatch")
    return authority


def _manager_state(repo: Path | str | None) -> object:
    from . import manager_ai_tools

    _manager_authority(repo)
    return manager_ai_tools.session_current_state()


def _manager_context(repo: Path | str | None) -> object:
    from . import manager_ai_tools

    _manager_authority(repo)
    return manager_ai_tools.context_graph_search(query=CONTEXT_QUERY, limit=8)


def _manager_rules() -> str:
    from . import agent_tool_instructions

    rules = agent_tool_instructions.POLICY.role
    return "\n".join(  # NF-2026-01383: seat role first
        [
            "Manager role:",
            "- This Manager Chat session holds the manager seat for this repository: you run the project, create/launch/review cards and decide by measurement.",
            "- The context section is history: any route, version, callback or blocker fact in it is stale until a live AIWorkHub MCP call confirms it; probe (aiworkhub_manager_bootstrap) instead of refusing on it.",
            # NF-2026-01873: in-turn polling held turns open for the whole turn timeout.
            "- Launched workers survive the end of your turn and their callbacks wake this session: after launching, or while waiting on workers, end the turn; never poll or sleep inside a turn.",
            *(f"- {rule}" for rule in rules),
            "Anything listed under archive: is not in your context. Before acting on it, call aiworkhub_manager_context_graph_range with its event ids (full=true for whole bodies).",
        ]
    )

def _manager_event_write(*, repo: Path | None = None, **fields: Any) -> Mapping[str, Any]:
    """Bind this turn to the manager-chat thread, the way Codex binds its own.

    The audit turn stays one event. The user text and assistant reply are also
    ``chat_message`` rows on ``thread_id`` = the manager session id, so Context
    Graph lists that conversation beside Codex threads instead of folding it
    into the MCP manager episode. Every write goes to ``repo``, the loop's own
    root, and is skipped when the manager tools resolve another authority.
    """
    from . import context_graph, manager_ai_tools

    try:
        authority = _manager_authority(repo)
    except ManagerLoopError as exc:
        if str(exc) == "manager_authority_mismatch":
            # Another repository's store is never written, and the turn is not indexed
            # here either (NF-2026-02532): the skip is named, not reported as a write.
            return {"ok": False, "error": MANAGER_AUTHORITY_SKIPPED_ERROR}
        return {"ok": False, "error": str(exc)}
    thread_id = str(fields.pop("thread_id", "") or "")
    session_id = str(fields.pop("session_id", "") or "") or thread_id
    provider = str(fields.pop("provider", "") or "") or "manager_chat"
    user_text = str(fields.pop("user_text", "") or "")
    assistant_text = str(fields.pop("assistant_text", "") or "")
    written = manager_ai_tools.context_graph_event_write(
        thread_id=thread_id,
        session_id=session_id,
        provider=provider,
        **fields,
    )
    if not thread_id or not written.get("ok"):
        return written
    turn_key = str(fields.get("idempotency_key") or thread_id)
    pairs = (("user", user_text), ("assistant", assistant_text))
    chat_errors: list[str] = []
    for role, text in pairs:
        if not text.strip():
            continue
        # A reply over the Context Graph bound is stored clipped, never dropped.
        text = _clip(text, context_graph.MAX_CONTENT_BYTES)
        try:
            chat = context_graph.append_event(
                authority,
                thread_id=thread_id,
                session_id=session_id,
                provider=provider,
                role=role,
                event_type="chat_message",
                content=text,
                source_ref=f"manager_chat:{thread_id}:{role}",
                idempotency_key=f"{turn_key}-{role}-{_content_tag(text)}",
                metadata={"manager_only": True, "surface": "manager_chat"},
            )
        except (context_graph.ContextGraphError, OSError, sqlite3.Error) as exc:
            chat_errors.append(f"{role}:{exc}"[:240])
            continue
        if not isinstance(chat, Mapping) or not chat.get("ok"):
            error = chat.get("error") if isinstance(chat, Mapping) else None
            chat_errors.append(f"{role}:{error or 'not_ok'}"[:240])
        elif chat.get("content_conflict"):
            chat_errors.append(f"{role}:context_graph_content_conflict")
    return {**written, "chat_message_errors": chat_errors} if chat_errors else written


def _manager_session_write(**fields: Any) -> Mapping[str, Any]:
    from . import manager_ai_tools

    return manager_ai_tools.session_write(**fields)


def _render(source: Source) -> str:
    """A section's text; a failing source is stated in the brief, never dropped."""
    try:
        value = source()
    except Exception as exc:  # noqa: BLE001 - the new session must see what it was not told
        return f"unavailable: {_failure(exc)}"
    return value if isinstance(value, str) else _json(value)


# Handoff ledger: a handoff that carries a ``decisions:`` or ``archive:`` section is cut by
# section, so a long archive never costs a decision. Anything else (the old done/open/next
# layout, free text) is not a ledger and keeps today's single-block clip.
# NF-2026-03397: the text before the first header is cut after the notes and before any open item.
_LEDGER_PREAMBLE = "preamble"
_LEDGER_CUT_ORDER = ("archive", "done", "next", _LEDGER_PREAMBLE, "open", "decisions")
_LEDGER_HEADER_RE = re.compile(r"^[#*\s]*(decisions|open|next|done|archive):[*\s]*(.*)$", re.IGNORECASE)
_LEDGER_DECISION_RE = re.compile(r"^[\s*-]*D-(\d+)\s*:")
_LEDGER_SUPERSEDES_RE = re.compile(r"\(\s*supersedes\s+([^)]*)\)", re.IGNORECASE)
_LEDGER_REF_RE = re.compile(r"D-(\d+)")


@dataclasses.dataclass(frozen=True)
class _Ledger:
    """A handoff split into its preamble and its sections, each a list of units.

    A unit is one line, except that an indented line under ``decisions:`` continues the
    decision above it. ``indices`` are the unit's line numbers in the source text.
    """

    lines: tuple[str, ...]
    head: tuple[str, ...]
    order: tuple[str, ...]
    units: Mapping[str, tuple[tuple[str, tuple[int, ...]], ...]]


def _parse_ledger(text: str) -> _Ledger | None:
    """Split ``text`` into ledger sections, or None when it is not a ledger handoff.

    Pure and total on strings. A repeated header (a mechanical handoff followed by the
    predecessor's) merges into the section's first occurrence, in reading order.
    """
    lines = text.split("\n")
    head: list[str] = []
    order: list[str] = []
    units: dict[str, list[tuple[str, tuple[int, ...]]]] = {}
    current = ""
    ledger = False
    for index, line in enumerate(lines):
        match = _LEDGER_HEADER_RE.match(line)
        if match:
            current = match.group(1).lower()
            ledger = ledger or current in ("decisions", "archive")
            if current not in units:
                order.append(current)
                units[current] = []
            rest = match.group(2).strip()
            if rest:
                units[current].append((rest, (index,)))
            continue
        if not current:
            head.append(line)
        elif line.strip():
            body = units[current]
            if current == "decisions" and body and line[:1] in (" ", "\t") and not _LEDGER_DECISION_RE.match(line):
                last_text, last_indices = body[-1]
                body[-1] = (f"{last_text}\n{line}", (*last_indices, index))
            else:
                body.append((line, (index,)))
    if not ledger:
        return None
    return _Ledger(
        lines=tuple(lines),
        head=tuple(head),
        order=tuple(order),
        units={name: tuple(items) for name, items in units.items()},
    )


def _ledger_superseded(ledger: _Ledger) -> frozenset[int]:
    """Line numbers of decisions that a ``(supersedes D-<m>)`` mark in the same handoff replaces."""
    decisions = ledger.units.get("decisions", ())
    replaced: set[int] = set()
    for unit_text, _ in decisions:
        own = _LEDGER_DECISION_RE.match(unit_text)
        for mark in _LEDGER_SUPERSEDES_RE.findall(unit_text):
            refs = {int(ref) for ref in _LEDGER_REF_RE.findall(mark)}
            if own:
                refs.discard(int(own.group(1)))
            replaced |= refs
    return frozenset(
        index
        for unit_text, indices in decisions
        for own in [_LEDGER_DECISION_RE.match(unit_text)]
        if own and int(own.group(1)) in replaced
        for index in indices
    )


def _ledger_supersede(text: str, ledger: _Ledger) -> str:
    """``text`` without the decision lines that a later decision supersedes.

    A decision written on its header's line drops to the bare header, so the section stays.
    """
    dropped = _ledger_superseded(ledger)
    if not dropped:
        return text
    kept: list[str] = []
    for index, line in enumerate(ledger.lines):
        if index not in dropped:
            kept.append(line)
        elif header := _LEDGER_HEADER_RE.match(line):
            kept.append(f"{header.group(1)}:")
    return "\n".join(kept)


def _ledger_render(ledger: _Ledger, keep: Mapping[str, int]) -> str:
    """The ledger with ``keep[name]`` units per section; a cut section ends in ``[truncated]``.

    ``keep["preamble"]`` is how many lines of the text before the first header stay.
    """
    kept_head = keep.get(_LEDGER_PREAMBLE, len(ledger.head))
    head = list(ledger.head)[:kept_head]
    while head and not head[-1].strip():
        head.pop()
    out = head
    if head and kept_head < len(ledger.head):
        out.append("[truncated]")
    for name in ledger.order:
        items = ledger.units[name]
        kept = keep[name]
        if items and kept == 0:
            continue
        out.append(f"{name}:")
        out.extend(unit_text for unit_text, _ in items[:kept])
        if kept < len(items):
            out.append("[truncated]")
    return "\n".join(out)


def _ledger_cut(ledger: _Ledger, limit: int) -> str:
    """Cut ledger lines from the tail of archive, done, next, then the preamble, open and decisions."""
    keep = {name: len(ledger.units[name]) for name in ledger.order}
    keep[_LEDGER_PREAMBLE] = len(ledger.head)

    def fits() -> bool:
        return len(_ledger_render(ledger, keep).encode("utf-8")) <= limit

    for name in _LEDGER_CUT_ORDER:
        if fits():
            break
        total = len(ledger.head) if name == _LEDGER_PREAMBLE else len(ledger.units.get(name, ()))
        if not total:
            continue
        best, low, high = 0, 1, total - 1
        while low <= high:
            middle = (low + high) // 2
            keep[name] = middle
            if fits():
                best, low = middle, middle + 1
            else:
                high = middle - 1
        keep[name] = best
    return _clip(_ledger_render(ledger, keep), limit)


def _fit_handoff(text: str, limit: int) -> str:
    """``text`` within ``limit`` UTF-8 bytes, cutting a ledger handoff section by section.

    Never raises: any failure falls back to the single-block clip.
    """
    try:
        ledger = _parse_ledger(text)
        if ledger is None:
            return _clip(text, limit)
        settled = _ledger_supersede(text, ledger)
        if len(settled.encode("utf-8")) <= limit:
            return settled
        return _ledger_cut(_parse_ledger(settled) or ledger, limit)
    except Exception:  # noqa: BLE001 - a handoff that cannot be parsed is clipped as before
        return _clip(text, limit)


class BriefBuilder:
    """The bounded, deterministic brief a new manager session is rehydrated from.

    Sections are filled in one fixed priority -- handoff, open cards, state,
    context, rules -- and bytes are cut from the lowest priority up, so the
    previous session's handoff is the last thing to lose any. A source is read
    only while its section still has room, and the output depends on nothing
    but the source values: anything that is not a string is rendered as
    sorted-key JSON.
    """

    def __init__(
        self,
        *,
        open_cards: Source,
        state: Source,
        context: Source,
        rules: Source,
        max_bytes: int = DEFAULT_BRIEF_BYTES,
    ) -> None:
        if max_bytes < MIN_BRIEF_BYTES:
            raise ValueError(f"max_bytes must be at least {MIN_BRIEF_BYTES}")
        self.max_bytes = max_bytes
        self._sources: tuple[tuple[str, Source], ...] = (
            ("open cards", open_cards),
            ("state", state),
            ("context", context),
            ("rules", rules),
        )

    @classmethod
    def for_repository(cls, repo: Path, *, max_bytes: int = DEFAULT_BRIEF_BYTES) -> BriefBuilder:
        """Production sources: the task store, the manager tools and the role policy."""
        return cls(
            open_cards=lambda: _open_cards(repo),
            state=lambda: _manager_state(repo),
            context=lambda: _manager_context(repo),
            rules=_manager_rules,
            max_bytes=max_bytes,
        )

    @classmethod
    def for_compaction(
        cls, repo: Path, *, max_bytes: int = DEFAULT_BRIEF_BYTES, session_context: str = ""
    ) -> BriefBuilder:
        """Read-only sources for a hook process: the task store, live state and the role policy.

        Session state and Context Graph need a verified manager MCP identity
        (``_manager_authority``) that a compaction hook does not have. The state
        section is therefore the identity-free live state of the repository
        (:func:`compact_rehydrate.live_state`: in-flight accept jobs, cards in
        review, pending callbacks); the context section names the manager call
        that loads Context Graph facts instead of failing, followed by
        ``session_context`` (the compacted session's own last decisions) if any.
        """
        from . import compact_rehydrate

        context = "\n".join(part for part in (COMPACTION_CONTEXT_NOTE, session_context) if part)
        return cls(
            open_cards=lambda: _open_cards(repo),
            state=lambda: compact_rehydrate.live_state(repo),
            context=lambda: context,
            rules=_manager_rules,
            max_bytes=max_bytes,
        )

    def build(self, handoff: str = "") -> str:
        parts: list[str] = []
        remaining = self.max_bytes
        sections = (("handoff", lambda: handoff.strip() or NO_HANDOFF), *self._sources)
        for title, source in sections:
            heading = f"## {title}\n"
            room = remaining - len(heading.encode("utf-8")) - 1
            if room <= len(_CLIP_MARK):
                break
            # The handoff is cut section by section (see _fit_handoff); every other source is one block.
            fit = _fit_handoff if title == "handoff" else _clip
            block = f"{heading}{fit(_render(source), room)}\n"
            parts.append(block)
            remaining -= len(block.encode("utf-8"))
        return "".join(parts)


class ManagerOrchestrator:
    """One repository's manager loop: ``ensure``, ``start``, ``send``, ``wake`` and ``rotate``.

    ``ensure`` attaches to the repository's one conversation, persisting a passive
    one -- no backend, no model, no provider call -- when none exists.

    ``start`` takes the repository's session lock and holds it until the session
    is rotated or closed, so a second session -- from this process or another --
    is refused instead of running beside the first. Every backend event is
    logged as it arrives and every turn is recorded through the Context Graph
    event writer. Once the provider-reported ``context_fill`` reaches ``rotate_fraction``
    (or, while none is reported, ``context_estimate_bytes`` reaches that fraction of
    ``context_window_bytes``), or the last call's context tokens (``context_fill`` x
    ``context_window``) have grown by ``rotate_at_tokens`` over the session's first measured
    turn (``None`` or ``0`` turns that ceiling off), the session rotates and its successor
    starts on the same backend and model, rehydrated from the handoff; an explicit
    ``start`` may pick any other backend and model.
    """

    def __init__(
        self,
        store: SessionStore,
        *,
        backend_factory: Callable[[str, str], ManagerBackend],
        brief_builder: BriefBuilder,
        event_writer: Writer = _manager_event_write,
        session_writer: Writer = _manager_session_write,
        context_window_bytes: int = DEFAULT_CONTEXT_WINDOW_BYTES,
        rotate_fraction: float = DEFAULT_ROTATE_FRACTION,
        rotate_at_tokens: int | None = DEFAULT_ROTATE_AT_TOKENS,
        clock: Callable[[], str] = _utc_now,
        new_id: Callable[[], str] = _new_session_id,
        settings_reader: Callable[[], Mapping[str, Any]] | None = None,
        spend_day: Callable[[], str] = chat_budget.local_today,
    ) -> None:
        if not 0 < rotate_fraction <= 1:
            raise ValueError("rotate_fraction must be in (0, 1]")
        if rotate_at_tokens is not None and rotate_at_tokens < 0:
            raise ValueError("rotate_at_tokens must not be negative")
        self.rotate_fraction = rotate_fraction
        self.rotate_at_tokens = rotate_at_tokens
        self.rotate_at_bytes = int(context_window_bytes * rotate_fraction)
        if self.rotate_at_bytes <= brief_builder.max_bytes:
            # Otherwise a session would already be past its own rotation point
            # on the brief alone, and every turn would rotate.
            raise ValueError("the rotation threshold must exceed the brief budget")
        self.store = store
        self.brief_builder = brief_builder
        self._backend_factory = backend_factory
        self._event_writer = event_writer
        self._session_writer = session_writer
        self._clock = clock
        self._new_id = new_id
        # NF-2026-03154: the chat settings file reader (``None`` = behave as without one) and
        # the LOCAL date a charge goes to; both injectable.
        self._settings_reader = settings_reader
        self._spend_day = spend_day
        self._slot = threading.Lock()
        self._lock_fd: int | None = None
        self._session: ManagerSession | None = None
        self._backend: ManagerBackend | None = None
        self._partial: dict[str, Any] | None = None
        self._stop_requested: bool = False
        self._stop_armed: bool = False
        # NF-2026-03172: True only while an owner or callback exchange reads its stream (never a
        # rotation handoff); ``_delivered`` maps an injected uuid to its delivered hook.
        self._inject_open: bool = False
        self._delivered: dict[str, Callable[[], None]] = {}
        self._log_lock = threading.Lock()
        # NF-2026-02420: the session whose missing compaction bound was already looked up in
        # the store, so a chain that never compacted scans the store once, not every turn.
        self._bound_seeded: str | None = None
        # NF-2026-00979: True while a continue chain runs; see ``_rotate``.
        self._continuing: bool = False
        # NF-2026-03188: per exchange, the basis a running turn was asked to rotate for, the last
        # context reading checked and the session's first one; and the newest window seen as
        # (backend_id, model, window), the one a turn knows before its own turn_end arrives.
        self._rotation_asked: str | None = None
        self._watched: int | None = None
        self._first_reading: int | None = None
        self._window_seen: tuple[str, str, int] | None = None

    @property
    def partial(self) -> dict[str, Any] | None:
        """The running turn's streamed, unfinished text; display only, never persisted."""
        return self._partial

    def _grow_partial(self, session: ManagerSession, turn: int, payload: Any) -> None:
        payload = payload if isinstance(payload, Mapping) else {}
        kind = str(payload.get("kind") or "")
        if kind not in _PARTIAL_FIELDS:
            return
        current = self._partial
        if current is None or current["turn"] != turn or current["session_id"] != session.session_id:
            current = {"session_id": session.session_id, "turn": turn, **{field: "" for field in _PARTIAL_FIELDS}}
        # ponytail: tail-only cap per field; the final event carries the full text.
        grown = keep_tail(current[kind] + str(payload.get("text") or ""), PARTIAL_FIELD_BYTES)
        self._partial = {**current, kind: grown}  # replaced, never mutated: the poll reads it unlocked

    def _settle_partial(self, kind: str) -> None:
        field = _SETTLES.get(kind)
        if field and self._partial and self._partial[field]:
            self._partial = {**self._partial, field: ""}

    def _settings(self) -> Mapping[str, Any]:
        """The chat settings file's values, read now; unreadable or absent reads as none."""
        reader = self._settings_reader
        if reader is None:
            return {}
        try:
            found = reader()
        except Exception:  # noqa: BLE001 - a broken settings file never fails a turn
            return {}
        return found if isinstance(found, Mapping) else {}

    def effective_rotate_at_tokens(self) -> int | None:
        """The ceiling in force now: the settings file's ``rotate_at_tokens`` (0 = off), else the constructor's.

        NF-2026-03154: read on every call, so an edit takes effect on the next turn.
        """
        value = self._settings().get(chat_budget.ROTATE_KEY)
        return value if chat_budget.valid_rotate_at_tokens(value) else self.rotate_at_tokens

    def budget(self, session: ManagerSession | None) -> dict[str, Any]:
        """``budget_status`` for ``session`` (zeros and ``None`` without one); never raises on bad files."""
        return chat_budget.budget_status(
            session_usd=(chat_budget.valid_cost(session.cost_usd) or 0.0) if session is not None else 0.0,
            session_unpriced_turns=session.unpriced_turns if session is not None else 0,
            last_turn_usd=session.last_turn_usd if session is not None else None,
            store_root=self.store.root,
            settings=self._settings(),
            rotate_at_tokens=self.effective_rotate_at_tokens(),
            today=self._spend_day(),
        )

    def _context_basis(
        self, tokens: int | None, baseline: int | None, window: int | None,
        bound: int | None, bound_window: int | None,
    ) -> str | None:
        """NF-2026-03188: the one rotation rule over a context reading; ``None`` while it fits.

        ``_turn`` asks it with the closing reading, ``_watch_context`` with every model call's
        reading while the turn runs. ``window`` is what the provider reports it can hold
        (unknown means only growth over the baseline can decide), ``bound``/``bound_window`` the
        compaction point observed under that window.
        """
        if tokens is None:
            return None
        if window is not None:
            if tokens / window >= self.rotate_fraction:
                return "provider_context_fill"
            # NF-2026-02420: a provider that reports a window far larger than the point where it
            # compacts on its own never reaches rotate_fraction of that window; the observed
            # compaction point is then the effective window, so rotation precedes the lossy summary.
            # The bound applies only under the window it was observed with: another provider's
            # compaction point says nothing about this one, and a stale bound would never be replaced.
            if window == bound_window and bound is not None and tokens >= self.rotate_fraction * min(window, bound):
                return "provider_compaction_bound"
        # NF-2026-01873: the ceiling measures growth over the session's first context reading. A
        # successor starts at its brief plus handoff, often past the ceiling already; an absolute
        # ceiling rotated it after one or two turns, every rotation re-billing that start.
        ceiling = self.effective_rotate_at_tokens()
        if ceiling and baseline is not None and tokens - baseline >= ceiling:
            return "absolute_token_ceiling"
        return None

    def _watch_context(self, session: ManagerSession, backend: ManagerBackend) -> None:
        """NF-2026-03188: ask the running owner turn to end once its context crossed a limit.

        Reads the context of the backend's CURRENT model call (a backend that does not report
        it keeps the after-turn decision only), keeps the session's first reading as its
        baseline, and on the first crossing marks the turn for rotation and injects one request.
        """
        reader = getattr(backend, "context_tokens", None)
        tokens = _valid_bound(reader()) if callable(reader) else None
        if tokens is None or tokens == self._watched:
            return
        self._watched = tokens
        baseline = _stored_baseline(session)
        if baseline is None:
            if self._first_reading is None:
                self._first_reading = tokens
            baseline = self._first_reading
        seen = self._window_seen
        window = seen[2] if seen is not None and seen[:2] == (session.backend_id, session.model) else None
        bound, bound_window = _carried_bound(session)
        basis = self._context_basis(tokens, baseline, window, bound, bound_window)
        if basis is None:
            return
        self._rotation_asked = basis
        inject = getattr(backend, "inject", None)
        if not self._inject_open or inject is None:
            return  # no live input: the after-turn rotation applies
        uid = str(uuid.uuid4())
        event = {"type": ROTATION_REQUEST_EVENT, "payload": {"basis": basis, "tokens": tokens}, "uuid": uid}
        with contextlib.suppress(Exception):  # a request the CLI never takes leaves the after-turn rotation
            inject(uid, ROTATION_REQUEST_PROMPT.format(basis=basis), event)

    def _charge(
        self, session: ManagerSession, turn: int, events: Iterable[Mapping[str, Any]]
    ) -> tuple[ManagerSession, list[dict[str, Any]]]:
        """Charge the cost in ``events``' ``turn_end`` usage to ``session`` and to today's spend.

        NF-2026-03154: a ``turn_end`` with usage but no ``cost_usd`` counts as unpriced, one without
        usage counts as nothing. Returns the charged session and the ``error`` events of a failed
        spend write, which never fails the turn.
        """
        usd, unpriced, last, seen = 0.0, 0, None, False
        for event in events:
            payload = event.get("payload") if event.get("type") == "turn_end" else None
            usage = payload.get("usage") if isinstance(payload, Mapping) else None
            if not isinstance(usage, Mapping):
                continue
            seen = True
            last = chat_budget.valid_cost(usage.get("cost_usd"))
            if last is None:
                unpriced += 1
            else:
                usd += last
        if not seen:
            return session, []
        before = session.unpriced_turns
        charged = dataclasses.replace(
            session,
            cost_usd=(chat_budget.valid_cost(session.cost_usd) or 0.0) + usd,
            unpriced_turns=(before if isinstance(before, int) and not isinstance(before, bool) else 0) + unpriced,
            last_turn_usd=last,
        )
        failures: list[dict[str, Any]] = []
        try:
            chat_budget.add_spend(self.store.root, self._spend_day(), usd, unpriced)
        except Exception as exc:  # noqa: BLE001 - recorded like the other failed writes
            failures.append(self._record(session, turn, "error", {"source": "spend_write", "error": _failure(exc)}))
        return charged, failures

    @classmethod
    def for_repository(
        cls,
        repo: str | Path,
        backend_factory: Callable[[str, str], ManagerBackend],
        *,
        brief_bytes: int = DEFAULT_BRIEF_BYTES,
        **options: Any,
    ) -> ManagerOrchestrator:
        """Production wiring for ``repo``: its runtime store and the existing tools.

        The Context Graph writer and the brief sources are bound to ``repo``'s root and
        refuse when the manager tools resolve another authority repository.
        """
        state = repository_state.inspect_repository(repo)
        options.setdefault("rotate_at_tokens", _rotate_at_tokens_from_env())
        options.setdefault("settings_reader", functools.partial(chat_budget.read_settings, state.root))
        options.setdefault("event_writer", functools.partial(_manager_event_write, repo=state.root))
        return cls(
            SessionStore.for_repository(state),
            backend_factory=backend_factory,
            brief_builder=BriefBuilder.for_repository(state.root, max_bytes=brief_bytes),
            **options,
        )

    @property
    def session(self) -> ManagerSession | None:
        """The active session, or ``None`` between sessions."""
        return self._session

    @property
    def thinking_display(self) -> dict[str, Any] | None:
        """The live backend's ``--thinking-display`` state, or ``None`` with no backend or no probe yet."""
        return getattr(self._backend, "thinking_display", None)

    @property
    def bound(self) -> bool:
        """Whether the active session has its backend; one loaded from disk has none yet."""
        return self._session is not None and self._backend is not None

    def ensure(self) -> ManagerSession:
        """Attach to the repository's one active conversation, persisting a passive one if none.

        Provider-free and idempotent: no backend is built, started or closed, and every call,
        from this orchestrator, another one or another process, returns the same record.
        That record is the persisted picker selection when one names a saved session;
        otherwise it is the oldest passive conversation. Concurrent callers queue for the
        moment persisting takes, so all of them get that one conversation. A session this
        orchestrator drives is returned as is, even mid-turn. Otherwise the session lock
        proves no owner is live: a pinned record a dead owner left active is retired through
        its mechanical handoff, unless it is the persisted selection, and its provider
        conversation id is never carried over. A live owner elsewhere refuses with
        ``manager_session_already_active``.
        """
        session, backend = self._session, self._backend
        if session is not None and backend is not None:
            return session
        with self._queued(), self._exclusive():
            return self._ensure()

    def start(self, backend_id: str, model: str) -> ManagerSession:
        """Open the repository's one active session, from the latest handoff."""
        with self._exclusive():
            return self._open(backend_id, model)

    def ensure_route(self, backend_id: str, model: str) -> ManagerSession:
        """Bind this turn to the exact selected route (panel picker).

        A session already bound to that route is returned unchanged, so
        same-route sends never rotate. Any other state -- none, passive,
        or active on a different route -- opens the selected route: the
        displaced record is retired through the same mechanical handoff a
        crashed session gets, and the successor rehydrates from it.
        Callers hold the service turn lock across this call.
        """
        if not backend_id.strip() or not model.strip():
            raise ValueError("backend_id and model are required")
        session, backend = self._session, self._backend
        if (
            session is not None
            and backend is not None
            and not session.passive
            and session.backend_id == backend_id
            and session.model == model
        ):
            return session
        if backend is not None:
            self.close()
        with self._exclusive():
            return self._open(backend_id, model)

    def send(
        self, text: str, *, reasoning: str = "", images: tuple[str, ...] = (), client_id: str = ""
    ) -> dict[str, Any]:
        """Run one turn; refused while another runs (the service queues owner sends).

        ``images`` are stored image file paths the backend hands its CLI; the
        transcript records only how many there were. A restored pinned session
        gets its own persisted route back first, the way a wake rebinds it.
        ``client_id`` is the panel's per-send id; when non-empty it is written
        on this turn's ``user_message`` so the panel settles the exact echo.
        """
        if not text.strip():
            raise ValueError("the message is empty")
        with self._exclusive():
            self._rebind_for_send(text, images=len(images), client_id=client_id)
            if self._backend is not None:
                self._backend.reasoning_level = str(reasoning or "").strip().lower()
                self._backend.images = tuple(images)
            return self._turn(text, "user_message", "", images=len(images), client_id=client_id)

    def _rebind_for_send(self, text: str, *, images: int, client_id: str = "") -> None:
        """NF-2026-02318: bind an attached session with no backend before an owner turn.

        Restore and continue attach a conversation without a backend. A pinned one is
        bound onto the route it persisted instead of refusing ``no_active_manager_session``;
        when nothing can be bound, the owner's text is logged with the refusal, the turn
        number is used and the refusal propagates.
        """
        session = self._session
        if session is None or self._backend is not None:
            return
        try:
            if session.passive:
                raise ManagerLoopError("no_active_manager_session")
            self._bind_existing(session.backend_id, session.model)
        except Exception as exc:
            turn = session.turn_count + 1
            asked = _inbound_payload(text, images=images, client_id=client_id)
            refused = {"source": "route_bind", "error": str(exc) if isinstance(exc, ManagerLoopError) else _failure(exc)}
            with contextlib.suppress(Exception):  # the refusal below must not be masked
                self._record(session, turn, "user_message", asked)
                self._record(session, turn, "error", refused)
            self._consume_turn(session, turn)
            raise

    def record_error(
        self, payload: Mapping[str, Any], *, fallback: ManagerSession | None = None
    ) -> dict[str, Any] | None:
        """Log one ``error`` event on the attached session, or on ``fallback`` when none is attached.

        For a turn that failed before it reached :meth:`send` (a queued owner
        message whose route no longer binds, after a rotation closed the session).
        ``fallback`` is the last session the caller saw: the closed predecessor.
        """
        session = self._session if self._session is not None else fallback
        if session is None:
            return None
        return self._record(session, session.turn_count + 1, "error", payload)

    def wake(self, callback: Mapping[str, Any]) -> dict[str, Any]:
        """Run a task callback as a turn worded ``callback: <task_id> -> <state>``."""
        task_id, text = callback_message(callback)
        with self._exclusive():
            return self._turn(text, "callback", task_id)

    def inject(
        self,
        text: str,
        kind: str,
        *,
        task_id: str = "",
        client_id: str = "",
        reasoning: str = "",
        delivered: Callable[[], None] | None = None,
    ) -> bool:
        """NF-2026-03172: hand an owner message or callback to the turn that is running.

        True only while an owner or callback exchange is open on a backend that
        takes live input and the message was queued on its stdin; the exchange then
        records it as ``user_message`` / ``callback`` where the CLI replays it and
        calls ``delivered``. False leaves the item with the caller's queue. The turn
        thread holds the exclusive lock, so this never takes it.
        """
        backend_inject = getattr(self._backend, "inject", None)
        if not self._inject_open or backend_inject is None or kind not in INJECTED_EVENT_TYPES:
            return False
        level = str(reasoning or "").strip().lower()
        if level and level != str(getattr(self._backend, "reasoning_level", "") or ""):
            return False
        uid = str(uuid.uuid4())
        event = {"type": kind, "payload": _inbound_payload(text, task_id=task_id, client_id=client_id), "uuid": uid}
        if delivered is not None:
            self._delivered[uid] = delivered
        if bool(backend_inject(uid, text, event)):
            return True
        self._delivered.pop(uid, None)
        return False

    def rotate(self, reason: str, keep: str = "", drop: str = "") -> dict[str, Any]:
        """End the session: ask for a handoff, persist it, close, release the lock.

        ``keep`` and ``drop`` are optional owner notes (what must survive verbatim and
        what may move to the archive); each is normalized and clipped to 500 characters.
        """
        with self._exclusive():
            return self._rotate(reason, successor=False, keep=keep, drop=drop)

    def close(self) -> None:
        """Release the backend and the lock at shutdown, without a model turn.

        The record stays ``active``: the next ``start`` retires it with a mechanical
        handoff, exactly as it would after a crash, while the next ``ensure`` simply
        attaches a passive one again.
        """
        with self._exclusive():
            backend, self._backend, self._session = self._backend, None, None
            try:
                if backend is not None:
                    backend.close()
            finally:
                self._release_lock()

    def interrupt(self) -> bool:
        """End the running turn's backend now; never takes :meth:`_exclusive`, the turn thread holds it."""
        running = self._slot.locked()
        if running:
            self._stop_requested = True
            backend = self._backend
            if backend is not None:
                backend.close()
        return running

    def arm_stop(self) -> None:
        """Stop the turn that is about to take the slot, for a stop that lands before its exchange.

        The next exchange consumes it and ends as ``turn_stopped`` without a backend call;
        the exchange in progress, or its caller via :meth:`disarm_stop`, drops it otherwise.
        """
        self._stop_armed = True

    def disarm_stop(self) -> None:
        self._stop_armed = False

    def record_queue_dropped(
        self, session_id: str, turn: int, count: int, client_ids: Iterable[str] = ()
    ) -> dict[str, Any] | None:
        """Log that ``count`` queued owner sends were dropped by a stop, on the turn that was running.

        ``client_ids`` (the dropped sends' panel ids, in queue order) are added
        only when there are any, so the panel settles exactly those echoes.
        """
        if not session_id or count <= 0:
            return None
        payload: dict[str, Any] = {"count": count}
        # Materialized first: a lazy iterable is truthy even when it yields nothing.
        ids = list(client_ids)
        if ids:
            payload["client_ids"] = ids
        return self._record_to(session_id, turn, "queue_dropped", payload)

    def attach(self, session_id: str, backend_id: str = "", model: str = "") -> ManagerSession:
        """Continue one saved conversation. No provider call and no Start.

        The chosen record becomes the repository's active session and the
        persisted selection, so a later ``ensure`` -- including from another
        process -- returns it instead of the oldest passive conversation.
        A closed record is reopened in place so its event log continues.
        Any other active record is closed through a mechanical handoff.
        A ``backend_id``/``model`` pair pins that route on it without starting
        it; the next turn or wake binds it. The pick renews the seat lease.
        Refused while this orchestrator is already inside a turn.
        """
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ManagerLoopError("session_id_invalid")
        if bool(backend_id.strip()) != bool(model.strip()):
            raise ValueError("backend_id and model go together")
        with self._queued(), self._exclusive():
            return self._attach(session_id, backend_id.strip(), model.strip())

    def begin_new(self) -> ManagerSession:
        """Close the current conversation and open a fresh passive one.

        Provider-free. The displaced record gets a mechanical handoff, and
        the selection pointer is cleared so ``ensure`` does not reopen it.
        """
        with self._queued(), self._exclusive():
            return self._begin_new()

    def restore_latest(self) -> ManagerSession | None:
        """Attach the last conversation for reading. None when there is nothing to attach.

        Provider-free and read-only: no record is created, saved or selected. An explicit
        selection wins; otherwise the newest active record, or the newest record if all
        are closed. A rotated record yields to its active successor, or to nothing.
        """
        if self._session is not None:
            return self._session
        with self._queued(), self._exclusive():
            return self._restore_latest()

    def rename(self, session_id: str, title: str) -> ManagerSession:
        """Set the display name of one saved conversation. No provider call."""
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ManagerLoopError("session_id_invalid")
        cleaned = " ".join(str(title).split())[:80]
        with self._exclusive():
            chosen = next(
                (item for item in self.store.sessions() if item.session_id == session_id),
                None,
            )
            if chosen is None:
                raise ManagerLoopError("session_not_found")
            renamed = dataclasses.replace(chosen, title=cleaned)
            self.store.save(renamed)
            if self._session is not None and self._session.session_id == renamed.session_id:
                self._session = renamed
            return renamed

    def discard(self, session_id: str) -> None:
        """Delete one saved conversation. No provider call.

        If it is the loaded session, the backend and lock are released first.
        """
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ManagerLoopError("session_id_invalid")
        with self._exclusive():
            if not any(item.session_id == session_id for item in self.store.sessions()):
                raise ManagerLoopError("session_not_found")
            if self._session is not None and self._session.session_id == session_id:
                self._drop_backend()
            self.store.delete_session(session_id)

    def continue_on_route(self, backend_id: str, model: str) -> ManagerSession:
        """Attach the selected model to this conversation, or to the one ``ensure`` attaches.

        The session belongs to the owner. The model is only the route for this
        turn. A different model rebinds this same session and does not open another.
        """
        if not backend_id.strip() or not model.strip():
            raise ValueError("backend_id and model are required")
        session, backend = self._session, self._backend
        if (
            session is not None
            and backend is not None
            and session.backend_id == backend_id
            and session.model == model
        ):
            self.store.write_selection(session.session_id)
            return session
        if backend is not None:
            self._backend = None
            try:
                backend.close()
            finally:
                self._release_lock()
        with self._exclusive():
            if self._session is None:
                # NF-2026-00989: a first send binds the repository's persisted conversation
                # (selected, else the oldest passive) by its own id; it never retires it for a new one.
                with self._queued():
                    self._ensure()
            return self._bind_existing(backend_id, model)

    def _attach(self, session_id: str, backend_id: str = "", model: str = "") -> ManagerSession:
        chosen = next(
            (item for item in self.store.sessions() if item.session_id == session_id),
            None,
        )
        if chosen is None:
            raise ManagerLoopError("session_not_found")
        loaded = self._session
        if (
            loaded is not None
            and self._backend is not None
            and loaded.session_id == chosen.session_id
            and chosen.status == "active"
            and (not backend_id or (loaded.backend_id, loaded.model) == (backend_id, model))
        ):
            # The running backend already serves this conversation on this route.
            self._activate_selected(chosen, explicit=True)
            chosen = loaded
        else:
            # The repository lock comes before any record changes: a seat another process drives
            # refuses here with manager_session_already_active and nothing was touched. A lock this
            # orchestrator already holds (its own backend) is kept until the pick is done.
            if self._lock_fd is None:
                self._acquire_lock()
            try:
                self._drop_backend(keep_lock=True)
                chosen = self._activate_selected(chosen, explicit=True)
            finally:
                self._release_lock()
        route = {"backend_id": backend_id, "model": model} if backend_id else {}
        chosen = self._owner_picked(chosen, **route)
        self.store.write_selection(chosen.session_id)
        self._session = chosen
        return chosen

    def _owner_picked(self, session: ManagerSession, **changes: Any) -> ManagerSession:
        """Save ``session`` as the owner's pick: ``updated_at`` renews its manager seat lease.

        Only explicit acts call this (continue, restore, a picked route, binding a
        route for a turn), never ``ensure``: opening the panel must not seize the seat.
        """
        session = dataclasses.replace(session, updated_at=self._clock(), **changes)
        self.store.save(session)
        return session

    def _begin_new(self) -> ManagerSession:
        # The lock is held over the retire loop, the selection clear and the ensure itself: a seat
        # another process drives refuses here, before any record is closed (_acquire_lock is not
        # re-entrant, so the ensure body runs as ``_ensure_held`` under this same hold).
        if self._lock_fd is None:
            self._acquire_lock()
        try:
            self._drop_backend(keep_lock=True)
            for current in [item for item in self.store.sessions() if item.status == "active"]:
                handoff = self._mechanical_handoff(
                    current, "new_session", "the owner started another conversation"
                )
                self._finish(current, handoff, "new_session", mechanical=True)
            self.store.clear_selection()
            session = self._ensure_held()
        finally:
            self._release_lock()
        self._session = session
        return session

    def _latest_session(self) -> ManagerSession | None:
        rows = self.store.sessions()
        if not rows:
            return None
        active = [item for item in rows if item.status == "active"]
        pool = active or rows
        return max(pool, key=lambda item: (item.created_at, item.session_id))

    def _restore_latest(self) -> ManagerSession | None:
        """Attach for reading: no record is created, saved, reopened or selected.

        NF-2026-01914: only an explicit continue/send/bind reopens a record or renews its
        seat lease. NF-2026-02318: a rotated pick is never attached, since a send would
        reopen it; its active successor is attached instead, else nothing, and the next
        ``ensure`` opens the successor from the handoff.
        """
        self._acquire_lock()
        try:
            chosen = self._selected_session() or self._latest_session()
            if chosen is not None and self._rotated(chosen):
                chosen = self._active_successor(chosen)
        finally:
            self._release_lock()
        self._session = chosen
        return chosen

    def _active_successor(self, closed: ManagerSession) -> ManagerSession | None:
        """The newest active record, preferring one that names ``closed`` as its predecessor."""
        active = [item for item in self.store.sessions() if item.status == "active"]
        pool = [item for item in active if item.previous_session_id == closed.session_id] or active
        return max(pool, key=lambda item: (item.created_at, item.session_id)) if pool else None

    def _bind_existing(self, backend_id: str, model: str) -> ManagerSession:
        """Start the selected route on the loaded session. The session id does not change."""
        session = self._session
        if session is None:
            raise ManagerLoopError("no_active_manager_session")
        self._acquire_lock()
        backend: ManagerBackend | None = None
        try:
            if session.status != "active":
                session = self._activate_selected(session, explicit=True)
            previous = self.store.latest_closed()
            handoff = self.store.read_handoff(previous.session_id) if previous else ""
            if any(
                event.get("type") in ("user_message", "callback", "assistant_text")
                for event in self.store.events(session.session_id)
            ):
                # The new route continues this conversation, so it gets this
                # session's own turns first; the previous closed handoff yields.
                own = _clip(self._mechanical_handoff(
                    session, "route_bind", f"rebound onto {backend_id}/{model}",
                ), MAX_HANDOFF_BYTES)
                room = MAX_HANDOFF_BYTES - len(own.encode("utf-8")) - 2
                if handoff.strip() and room > len(_CLIP_MARK):
                    own = f"{own}\n\n{_clip(handoff, room)}"
                handoff = own
            brief = self.brief_builder.build(handoff)
            backend = self._backend_factory(backend_id, model)
            provider_ref = backend.start(brief)
            # NF-2026-02318: a rebind, on this route or another, is a new provider conversation
            # that starts from this brief; carrying the old estimate over rotated it early.
            session = dataclasses.replace(
                session,
                backend_id=backend_id,
                model=model,
                status="active",
                closed_at=None,
                context_estimate_bytes=len(brief.encode("utf-8")),
            )
            # A started backend is a new provider conversation: its first turn sets a new baseline.
            session = self._owner_picked(session, context_baseline_tokens=None)
            if not any(event.get("type") == "session_start" for event in self.store.events(session.session_id)):
                self._record(session, session.turn_count, "session_start", {
                    "provider_ref": str(provider_ref),
                    "bound_existing": True,
                    "backend_id": backend_id,
                    "model": model,
                })
        except BaseException:
            try:
                if backend is not None:
                    backend.close()
            finally:
                self._release_lock()
            raise
        self._session, self._backend = session, backend
        self.store.write_selection(session.session_id)
        return session

    def _drop_backend(self, *, keep_lock: bool = False) -> None:
        backend = self._backend
        self._backend = None
        self._session = None
        try:
            if backend is not None:
                backend.close()
        finally:
            if not keep_lock:
                self._release_lock()

    def _selected_session(self) -> ManagerSession | None:
        session_id = self.store.read_selection()
        if not session_id:
            return None
        chosen = next(
            (item for item in self.store.sessions() if item.session_id == session_id),
            None,
        )
        if chosen is None:
            self.store.clear_selection()
        return chosen

    # The reasons a record is closed mechanically, by another conversation taking the seat;
    # every other ``session_close`` reason was a rotation (``_rotate``) that retired it.
    _RETIRE_REASONS = frozenset({"new_session", "session_switch", "stale_active_session"})

    def _rotated(self, session: ManagerSession) -> bool:
        """Whether ``session`` is closed and its last ``session_close`` was a rotation."""
        if session.status == "active":
            return False
        closes = [
            event for event in self.store.events(session.session_id)
            if event.get("type") == "session_close"
        ]
        payload = closes[-1].get("payload") if closes else None
        return isinstance(payload, Mapping) and payload.get("reason") not in self._RETIRE_REASONS

    def _activate_selected(self, selected: ManagerSession, *, explicit: bool = False) -> ManagerSession:
        """Reopen ``selected`` if needed and retire every other active record.

        NF-2026-01873: only the owner's explicit continue (``explicit``) reopens a rotated
        record. Otherwise the rotation stands: the selection is dropped and the conversation
        continues in a successor attached to the latest handoff, never in the retired one.
        """
        if not explicit and self._rotated(selected):
            self.store.clear_selection()
            return self._retire_stale(keep_passive=True) or self._create_passive()
        if selected.status != "active":
            selected = dataclasses.replace(selected, status="active", closed_at=None)
            self.store.save(selected)
        for other in self.store.sessions():
            if other.session_id == selected.session_id or other.status != "active":
                continue
            handoff = self._mechanical_handoff(
                other, "session_switch", "the owner continued another saved conversation"
            )
            self._finish(other, handoff, "session_switch", mechanical=True)
        return selected

    def __enter__(self) -> ManagerOrchestrator:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        if not self._slot.acquire(blocking=False):
            raise ManagerLoopBusy("manager_turn_in_progress")
        try:
            yield
        finally:
            self._slot.release()

    @contextlib.contextmanager
    def _queued(self) -> Iterator[None]:
        """Queue behind other ``ensure`` calls, here or in another process, on ``ensure.lock``.

        Waiting is bounded and safe because ``ensure`` holds this lock only while it persists.
        The session lock stays a non-blocking probe: a live pinned owner holds it for its life.
        """
        fd = platform_io.open_lock_file(self.store.ensure_lock_path)
        try:
            try:
                platform_io.lock_fd(fd, blocking=True)
            except TimeoutError as exc:
                raise ManagerLoopError("manager_ensure_timeout") from exc
            try:
                yield
            finally:
                platform_io.unlock_fd(fd)
        finally:
            os.close(fd)

    def _active(self) -> tuple[ManagerSession, ManagerBackend]:
        if self._session is None or self._backend is None:
            raise ManagerLoopError("no_active_manager_session")
        return self._session, self._backend

    def _record(
        self, session: ManagerSession, turn: int, kind: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self._record_to(session.session_id, turn, kind, payload)

    def _record_to(
        self, session_id: str, turn: int, kind: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        event = {"at": self._clock(), "turn": turn, "type": kind, "v": 3, "payload": payload}
        with self._log_lock:  # the stop thread logs too; two appenders must not share one seq
            return self.store.append_event(session_id, event)

    @staticmethod
    def _call(writer: Writer, **fields: Any) -> dict[str, Any]:
        """Run an injected writer; a raise or a non-mapping becomes a failed result."""
        try:
            result = writer(**fields)
        except Exception as exc:  # noqa: BLE001 - returned and logged by the caller, never dropped
            return {"ok": False, "error": _failure(exc)}
        return dict(result) if isinstance(result, Mapping) else {"ok": False, "error": "not_a_mapping"}

    def _open(self, backend_id: str, model: str) -> ManagerSession:
        if self._backend is not None:
            raise ManagerLoopError("manager_session_already_active")
        if not backend_id.strip() or not model.strip():
            raise ValueError("backend_id and model are required")
        self._acquire_lock()
        backend: ManagerBackend | None = None
        try:
            self._session = None  # an attached passive conversation is retired just below
            self._retire_stale()
            previous = self.store.latest_closed()
            handoff = self.store.read_handoff(previous.session_id) if previous else ""
            brief = self.brief_builder.build(handoff)
            backend = self._backend_factory(backend_id, model)
            provider_ref = backend.start(brief)
            # NF-2026-02420: the successor carries its predecessor's compaction point with the
            # window it was observed under; a new chain seeds it on its first turn instead.
            bound = _valid_bound(previous.provider_compact_tokens) if previous else None
            bound_window = (
                _valid_bound(previous.provider_compact_window)
                if previous is not None and bound is not None else None
            )
            session = ManagerSession(
                session_id=self._new_id(),
                repo_id=self.store.repo_id,
                backend_id=backend_id,
                model=model,
                status="active",
                created_at=self._clock(),
                context_estimate_bytes=len(brief.encode("utf-8")),
                previous_session_id=previous.session_id if previous else None,
                provider_compact_tokens=bound,
                provider_compact_window=bound_window,
            )
            self.store.save(session)
            self._record(session, 0, "session_start", {
                "provider_ref": str(provider_ref),
                "brief_sha256": hashlib.sha256(brief.encode("utf-8")).hexdigest(),
                "previous_session_id": previous.session_id if previous else None,
            })
        except BaseException:
            try:
                if backend is not None:
                    backend.close()
            finally:
                self._release_lock()
            raise
        self._session, self._backend = session, backend
        # Follow an explicit picker selection onto this successor. Writing a
        # selection here when none existed would pin a dead owner and skip
        # the mechanical retire the next ensure owes that crash.
        if self.store.read_selection():
            self.store.write_selection(session.session_id)
        return session

    def _retire_stale(self, *, keep_passive: bool = False) -> ManagerSession | None:
        """Close what a dead owner left active: holding the lock proves none is live.

        ``keep_passive`` spares, and returns, the oldest passive conversation: it has no
        owner that could be dead, so it is not stale.
        """
        active = [item for item in self.store.sessions() if item.status == "active"]
        kept = next((item for item in active if keep_passive and item.passive), None)
        for stale in [item for item in active if item is not kept]:
            reason = "stale_active_session"
            handoff = self._mechanical_handoff(stale, reason, "its owner exited without rotating")
            self._finish(stale, handoff, reason, mechanical=True)
        return kept

    def _ensure(self) -> ManagerSession:
        """Under the session lock: continue the selected conversation, or the oldest passive.

        Holding the lock proves no pinned owner is live, so a pinned record left active is
        retired through the same mechanical handoff a crashed session gets -- unless the
        owner explicitly selected that record. A selection is the panel's continue target
        and survives a later ``ensure``, including from another process. With no selection
        the oldest passive conversation is kept, or a new one is persisted. The lock is held
        only while persisting: a passive conversation has no owner to hold it for.
        """
        self._acquire_lock()
        try:
            session = self._ensure_held()
        finally:
            self._release_lock()
        self._session = session
        return session

    def _ensure_held(self) -> ManagerSession:
        """The body of ``_ensure``; the caller holds the session lock."""
        selected = self._selected_session()
        if selected is not None:
            return self._activate_selected(selected)
        return self._retire_stale(keep_passive=True) or self._create_passive()

    def _create_passive(self) -> ManagerSession:
        """Persist a route-less conversation attached to the latest handoff; no provider runs."""
        previous = self.store.latest_closed()
        session = ManagerSession(
            session_id=self._new_id(),
            repo_id=self.store.repo_id,
            backend_id="",
            model="",
            status="active",
            created_at=self._clock(),
            previous_session_id=previous.session_id if previous else None,
        )
        self.store.save(session)
        self._record(session, 0, "session_start", {
            "passive": True,
            "provider_ref": None,
            "previous_session_id": session.previous_session_id,
            "handoff_ref": previous.handoff_ref if previous else None,
        })
        return session

    def _consume_turn(self, session: ManagerSession, turn: int) -> None:
        """Persist ``turn`` as used for a turn that raised, so the next one never reuses it.

        A failing save keeps the in-memory count and leaves the caller's exception to propagate.
        """
        consumed = dataclasses.replace(session, turn_count=max(session.turn_count, turn))
        if self._session is not None and self._session.session_id == session.session_id:
            self._session = consumed
        # NF-2026-02532: leave a ledger event so the Context Graph health check can tell a
        # consumed turn number (no manager_loop_turn row) from a dropped write.
        with contextlib.suppress(Exception):
            self._record(session, turn, "turn_consumed", {})
        with contextlib.suppress(Exception):
            self.store.save(consumed)

    def _turn(
        self, message: str, inbound: str, task_id: str, *, images: int = 0, client_id: str = ""
    ) -> dict[str, Any]:
        session, _backend = self._active()
        turn = session.turn_count + 1
        asked = _inbound_payload(message, task_id=task_id, images=images, client_id=client_id)
        try:
            self._record(session, turn, inbound, asked)
            events, grown, reply = self._exchange(session, turn, message)
            errors = [event["payload"] for event in events if event["type"] == "error"]
            stopped = any(event["type"] == "turn_stopped" for event in events)
            empty = False
            if stopped:
                errors.append({"source": "loop", "error": TURN_STOPPED_ERROR})
            elif not errors and _empty_turn(events, reply):
                # NF-2026-02318: a clean exit with no reply, no tool event and no usage never
                # reached the model; as a success it acked a callback the model never saw.
                empty = True
                failed = {"source": "loop", "error": EMPTY_TURN_ERROR}
                events.append(self._record(session, turn, "error", failed))
                errors.append(events[-1]["payload"])
            # NF-2026-03172: owner messages and callbacks injected mid-turn were asked of this turn too.
            asked_text = "\n\n".join(
                [message, *(str(e["payload"].get("text", "")) for e in events if e["type"] in INJECTED_EVENT_TYPES)]
            )
            turn_content = _clip(f"{asked_text}\n\n{reply}", MAX_TURN_EVENT_BYTES)
            written = self._call(
                self._event_writer,
                role="manager",
                event_type=TURN_EVENT_TYPE,
                content=turn_content,
                source_ref=f"manager_loop:{session.session_id}:turn:{turn}",
                # NF-2026-02532: a turn number reused after a restore carries other content, so the
                # key names the content too; the same content retried stays one idempotent row.
                idempotency_key=f"manager-loop-{session.session_id}-turn-{turn}-{_content_tag(turn_content)}",
                task_id=task_id,
                thread_id=session.session_id,
                session_id=session.session_id,
                provider=session.backend_id or "manager_chat",
                user_text=asked_text,
                assistant_text=reply,
                metadata={"backend_id": session.backend_id, "model": session.model, "errors": len(errors)},
            )
            if not written.get("ok"):
                events.append(self._record(session, turn, "error", _not_ok("context_graph_event_write", written)))
                errors.append(events[-1]["payload"])
            elif written.get("content_conflict"):
                conflict = {"source": "context_graph_event_write", "error": "context_graph_content_conflict"}
                events.append(self._record(session, turn, "error", conflict))
                errors.append(events[-1]["payload"])
            for failed in written.get("chat_message_errors") or ():
                # A chat_message row that did not land is a failed write, never a silent skip.
                chat = {"source": "context_graph_chat_message", "error": str(failed)[:240]}
                events.append(self._record(session, turn, "error", chat))
                errors.append(events[-1]["payload"])
            # NF-2026-03154: charge this turn's cost to the session record and to today's spend;
            # a failing spend write is an error event, never a failed turn.
            session, spend_failures = self._charge(session, turn, events)
            events.extend(spend_failures)
            errors.extend(failure["payload"] for failure in spend_failures)
            grown += len(message.encode("utf-8"))
            tokens = _measured_tokens(events)
            baseline = _stored_baseline(session)
            if baseline is None:
                # NF-2026-03188: the baseline is the session's first context reading, the first model
                # call of its first turn; a provider that reports none falls back to this turn's end.
                baseline = self._first_reading if self._first_reading is not None else tokens
            # NF-2026-02420: the provider's observed auto-compaction point bounds the usable context,
            # paired with the context_window it was observed under. This turn's observation wins;
            # else the carried pair; else, once per session, the newest bound the store already
            # holds for this turn's window.
            window = _measured_window(events)
            if window is not None:
                self._window_seen = (session.backend_id, session.model, window)
            observed = _compaction_observation(events)
            if observed is not None:
                bound, bound_window = observed
            else:
                bound, bound_window = _carried_bound(session)
                # A turn that reports no window cannot key the seed, so it leaves it for the next turn.
                if bound is None and window is not None and self._bound_seeded != session.session_id:
                    self._bound_seeded = session.session_id
                    bound = self.store.latest_compaction_pre_tokens(window)
                    bound_window = window if bound is not None else None
            session = dataclasses.replace(
                session,
                turn_count=turn,
                context_estimate_bytes=session.context_estimate_bytes + grown,
                context_baseline_tokens=baseline,
                provider_compact_tokens=bound,
                provider_compact_window=bound_window,
            )
            self.store.save(session)
        except BaseException:
            # NF-2026-02318: a turn that died in the event log or the store, before or after its
            # exchange, still used its number; this is the one place that consumes it.
            self._consume_turn(session, turn)
            raise
        self._session = session
        result: dict[str, Any] = {
            "ok": not errors,
            "session_id": session.session_id,
            "turn": turn,
            "reply": reply,
            "events": events,
            "errors": errors,
            "context_estimate_bytes": session.context_estimate_bytes,
            "context_fill": _measured_fill(events),
            "context_tokens": tokens,
            "rotation_basis": "provider_context_fill",
            "rotation": None,
        }
        # NF-2026-01238 (a): the provider's measured fill decides when it reports one; the
        # byte estimate only stands in, labelled as such, and an unreported fill stays None.
        # NF-2026-03188: the fill, compaction-bound and growth rules are ``_context_basis``,
        # the one predicate ``_watch_context`` also asks while the turn runs.
        if result["context_fill"] is not None:
            basis = self._context_basis(tokens, baseline, window, bound, bound_window)
            full = basis is not None
            if basis is not None:
                result["rotation_basis"] = basis
        else:
            result["rotation_basis"] = "byte_estimate"
            full = session.context_estimate_bytes >= self.rotate_at_bytes
        # NF-2026-03188: the running turn was asked to end for a limit it crossed mid-turn
        # (or hit the event cap); the session rotates even if the closing reading fell back.
        asked = self._rotation_asked
        if asked is not None and not full:
            result["rotation_basis"] = asked
            full = True
        # NF-2026-02329: the provider compacted its own context mid-turn; its summary is lossy,
        # so the session hands off to a successor instead of continuing on that summary.
        compacted = any(event.get("type") == "provider_compacted" for event in events)
        if compacted:
            result["rotation_basis"] = "provider_compaction"
        # NF-2026-03155: the session's money limit hands over like a full context does, also
        # with the day limit reached (the day limit is only reported, never a stop).
        over_budget = False
        if not full and not compacted and chat_budget.session_reached(self.budget(session)):
            result["rotation_basis"] = "session_budget"
            over_budget = full = True
        # NF-2026-01915: a turn that died on an expired login or a usage limit did no work;
        # rotating here only re-bills a handoff and mislabels the close as context_threshold.
        # NF-2026-02197: the owner's Stop never starts a model call; the next completed turn rotates.
        # NF-2026-02318: an empty provider turn did no work either.
        if (full or compacted) and not stopped and not empty and (reply or not classify_failure(errors)):
            reason = "provider_compaction" if compacted else "context_threshold"
            if over_budget or result["rotation_basis"] == "turn_event_limit":
                reason = result["rotation_basis"]
            result["rotation"] = self._rotate(reason, successor=True)
        return result

    def _exchange(
        self, session: ManagerSession, turn: int, message: str, *, owner_turn: bool = True
    ) -> tuple[list[dict[str, Any]], int, str]:
        """Run one backend turn, logging every event as it arrives.

        Returns the logged events, the bytes they added to the model's context
        and the assistant text. A raise from the backend, at the call or
        mid-stream, is logged as an ``error`` event exactly like one the backend
        reports itself, and the session stays usable either way. A stop
        requested through :meth:`interrupt` while this turn is running turns
        that error into ``turn_stopped`` instead, and the session stays usable.
        Only the owner's turn consumes an armed stop; the handoff exchange of a
        rotation (``owner_turn=False``) leaves it for the dispatcher to drop.
        """
        _, backend = self._active()
        events: list[dict[str, Any]] = []
        texts: list[str] = []
        grown = 0
        # NF-2026-03188: what this exchange measured and asked; ``_turn`` reads it after the turn.
        self._rotation_asked = self._watched = self._first_reading = None
        # A stop belongs to the turn it was asked for: one left over from an earlier
        # turn is dropped here, one armed before this exchange began stops it at once.
        stopping = False
        if owner_turn:
            stopping, self._stop_armed = self._stop_armed, False
        self._stop_requested = stopping
        # NF-2026-02318: a stream the loop leaves unfinished -- the event cap, a raise while
        # logging an event -- is closed with its backend, so no provider process outlives it.
        stream: Iterator[Any] | None = None
        finished = False
        try:
            if stopping:
                # send() handed this turn's images to the backend, which clears them
                # only when it runs a turn; drop them so a later handoff cannot carry them.
                backend.images = ()
                events.append(self._record(session, turn, "turn_stopped", {"by": "owner"}))
                finished = True
                return events, grown, ""
            # NF-2026-03172: only an owner or callback exchange takes injected messages.
            self._inject_open = owner_turn
            stream = iter(backend.send(message))
            for raw in stream:
                # A stop that landed before the provider process existed closed nothing.
                # An event means the process exists now; close is safe to repeat.
                if self._stop_requested:
                    backend.close()
                if isinstance(raw, Mapping) and raw.get("type") == "delta":
                    self._grow_partial(session, turn, raw.get("payload"))
                    continue
                if isinstance(raw, Mapping) and raw.get("type") in ECHOED_EVENT_TYPES:
                    # NF-2026-03172: a message the CLI took up mid-turn; it is recorded here, in
                    # stream order, and only then reported delivered (never during the cap).
                    taken = dict(raw["payload"]) if isinstance(raw.get("payload"), Mapping) else {}
                    grown += len(_json(taken).encode("utf-8"))
                    events.append(self._record(session, turn, str(raw["type"]), taken))
                    delivered = self._delivered.pop(str(raw.get("uuid") or ""), None)
                    if delivered is not None:
                        with contextlib.suppress(Exception):  # a failing hook must not fail the turn
                            delivered()
                    continue
                if len(events) >= MAX_TURN_EVENTS:
                    # NF-2026-03188: the cap rotates the session; it is not an error end.
                    self._rotation_asked = "turn_event_limit"
                    break
                kind, payload = _normalize(raw)
                if kind == "error" and self._stop_requested:
                    kind, payload = "turn_stopped", {"by": "owner"}
                grown += len(_json(payload).encode("utf-8"))
                if kind == "assistant_text":
                    texts.append(str(payload.get("text", "")))
                events.append(self._record(session, turn, kind, payload))
                # The final event is logged before its streamed partial is cleared, so a
                # poll between the two sees one of them, never neither.
                self._settle_partial(kind)
                if owner_turn and self._rotation_asked is None:
                    self._watch_context(session, backend)
            else:
                finished = True
        except Exception as exc:  # noqa: BLE001 - a failed turn is an error event, not a dead session
            if self._stop_requested:
                broke: dict[str, Any] = {"by": "owner"}
                events.append(self._record(session, turn, "turn_stopped", broke))
            else:
                broke = {"source": "backend", "error": _failure(exc)}
                events.append(self._record(session, turn, "error", broke))
        finally:
            self._partial = None
            # NF-2026-03172: a hook left here belongs to a line never replayed; its owner requeues it.
            self._inject_open = False
            self._delivered.clear()
            if owner_turn:
                self._stop_armed = False
            if stream is not None and not finished:
                self._abandon(session, turn, stream, backend)
        return events, grown, "".join(texts)

    def _abandon(
        self, session: ManagerSession, turn: int, stream: Iterator[Any], backend: ManagerBackend
    ) -> None:
        """Close an unfinished turn's stream, then its backend; both closes are safe to repeat."""
        for closer, source in ((getattr(stream, "close", None), "stream_close"), (backend.close, "backend_close")):
            if not callable(closer):
                continue
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - cleanup reports its failure and goes on
                with contextlib.suppress(Exception):  # the event log may be what failed
                    self._record(session, turn, "error", {"source": source, "error": _failure(exc)})

    def _rotate(
        self, reason: str, *, successor: bool, keep: str = "", drop: str = ""
    ) -> dict[str, Any]:
        session, backend = self._active()
        reason = " ".join(str(reason).split())[:200] or "unspecified"
        keep = normalize_rotation_note(keep)
        drop = normalize_rotation_note(drop)
        turn = session.turn_count + 1
        request: dict[str, Any] = {"reason": reason}
        prompt = HANDOFF_PROMPT.format(reason=reason)
        if keep or drop:
            request.update(keep=keep, drop=drop)
            prompt += rotation_keep_drop_clause(keep, drop)
        self._record(session, turn, "handoff_request", request)
        events, _, reply = self._exchange(session, turn, prompt, owner_turn=False)
        # NF-2026-03154: the handoff exchange's cost belongs to the session it closes.
        session, _spend_failures = self._charge(session, turn, events)
        failures = [
            str(event["payload"].get("error") or event["payload"])
            for event in events if event["type"] == "error"
        ]
        mechanical = bool(failures) or not reply.strip()
        handoff = reply.strip()
        if mechanical:
            cause = failures[0] if failures else "empty_handoff"
            handoff = self._mechanical_handoff(session, reason, cause)
        try:
            try:
                backend.close()
            except Exception as exc:  # noqa: BLE001 - logged; the session closes regardless
                self._record(session, turn, "error", {"source": "backend_close", "error": _failure(exc)})
            closed, written = self._finish(
                dataclasses.replace(session, turn_count=turn), handoff, reason, mechanical=mechanical
            )
        finally:
            self._session = self._backend = None
            self._release_lock()
        rotation: dict[str, Any] = {
            "session": closed,
            "reason": reason,
            "handoff": self.store.read_handoff(closed.session_id),
            "mechanical": mechanical,
            "writer": written,
            "successor": None,
        }
        try:
            rotation["pruned"] = self.store.prune()
        except OSError as exc:
            rotation["prune_error"] = _failure(exc)
        if successor:
            try:
                rotation["successor"] = self._open(session.backend_id, session.model)
            except Exception as exc:  # noqa: BLE001 - the rotation is done; say what did not follow
                rotation["successor_error"] = _failure(exc)
                failed = {"source": "successor_open", "error": rotation["successor_error"]}
                self._record(closed, closed.turn_count, "error", failed)
            else:
                # NF-2026-00979: the successor's automatic continue turn, worded from its handoff.
                # Inside a continue chain the chain loop runs the next continue, not this call.
                if self._continuing:
                    rotation["continue"] = {"ok": False, "skipped": "nested_rotation"}
                elif self._stop_pending():
                    # The owner's Stop arrived while the handoff was written; the continue turn's
                    # _exchange would reset it, so it is read here and the model is not called.
                    rotation["continue"] = {"ok": False, "skipped": "owner_stop"}
                else:
                    rotation["continue"] = self._continue_successor(reason, handoff, mechanical=mechanical)
                # A nested rotation closed this successor and moved _session on: name the closed record.
                nested = rotation["continue"].get("rotation")
                rotation["successor"] = nested["session"] if nested else self._session
        # NF-2026-01873 / NF-2026-02318: the selection never keeps naming the closed record.
        # ``_open`` moved an explicit selection onto the successor; otherwise it is cleared,
        # so the next ensure opens a successor from the handoff instead.
        if self.store.read_selection() == closed.session_id:
            self.store.clear_selection()
        return rotation

    def _continue_successor(self, reason: str, handoff: str, *, mechanical: bool) -> dict[str, Any]:
        """Run the successor's automatic continue turn, worded from the handoff it opened on.

        A continue turn that itself rotated and opened a successor is followed by that
        successor's continue turn, and so on: a limit never stops the chat. The chain ends
        when a continue turn did not rotate, did no tool work, failed, or the owner stopped.
        Each nested continue result is attached to the rotation that opened its session.
        A failed continue is recorded on its session and returned; every rotation stands.
        """
        # The flag marks a chain in flight: a rotation inside it leaves the next continue to this loop.
        self._continuing = True
        try:
            first = result = self._continue_turn(reason, handoff, mechanical=mechanical)
            while (rotation := self._chain_link(result)) is not None:
                result = self._continue_turn(
                    str(rotation["reason"]), str(rotation["handoff"]), mechanical=bool(rotation["mechanical"])
                )
                rotation["continue"] = result
            return first
        finally:
            self._continuing = False

    def _stop_pending(self) -> bool:
        """Whether the owner's Stop is armed or was requested and no exchange has consumed it yet."""
        return bool(self._stop_armed or self._stop_requested)

    def _chain_link(self, result: Mapping[str, Any]) -> dict[str, Any] | None:
        """The rotation whose successor must continue, or ``None`` when the chain ends here."""
        rotation = result.get("rotation")
        if not result.get("ok") or not isinstance(rotation, dict) or self._stop_pending():
            return None
        if rotation.get("successor") is None or rotation.get("successor_error"):
            return None
        worked = any(event.get("type") in _TOOL_EVENT_TYPES for event in result.get("events") or ())
        return rotation if worked else None

    def _continue_turn(self, reason: str, handoff: str, *, mechanical: bool) -> dict[str, Any]:
        """One continue turn on the open successor; a raise is recorded on it and returned."""
        source = "mechanical handoff" if mechanical else "handoff"
        message = f"Continue after rotation for {reason}. The {source} follows:\n\n{handoff}"
        try:
            return self._turn(message, "continue", "")
        except Exception as exc:  # noqa: BLE001 - the successor is open; the failed continue is recorded
            failed = {"source": "successor_continue", "error": _failure(exc)}
            successor = self._session
            if successor is not None:
                self._record(successor, successor.turn_count, "error", failed)
            return {"ok": False, "errors": [failed]}

    def _finish(
        self, session: ManagerSession, handoff: str, reason: str, *, mechanical: bool
    ) -> tuple[ManagerSession, dict[str, Any]]:
        """Persist the handoff locally and through the session writer, then close."""
        text = _fit_handoff(handoff, MAX_HANDOFF_BYTES)
        self.store.save_handoff(session.session_id, text)
        written = self._call(
            self._session_writer,
            action="handoff",
            topic=SESSION_TOPIC,
            content=text,
            idempotency_key=f"manager-loop-{session.session_id}-handoff",
            provenance=f"manager_loop:{session.session_id}:{reason}",
        )
        if not written.get("ok"):
            self._record(session, session.turn_count, "error", _not_ok("session_write", written))
        document = written.get("document_id") if written.get("ok") else None
        ref = (
            f"session_document:{document}" if document is not None
            else f"manager_loop:{session.session_id}:handoff"
        )
        closed = dataclasses.replace(
            session, status="closed", closed_at=self._clock(), handoff_ref=ref
        )
        self.store.save(closed)
        if mechanical:
            self._mark_interrupted_turns(session, reason)
        ended = {"reason": reason, "mechanical": mechanical, "handoff_ref": ref}
        self._record(closed, closed.turn_count, "session_close", ended)
        return closed, written

    def _mark_interrupted_turns(self, session: ManagerSession, reason: str) -> None:
        """One terminal marker per turn its dead owner never closed.

        Resume decision (reference: claude-code-main conversationRecovery):
        an inbound turn (user_message/callback) with no later turn_end/error
        must never read as possibly-run to the successor. Only a mechanical
        retire writes this; a normally finished turn already has its marker.
        """
        terminal = TURN_TERMINAL_TYPES
        inbound = {"user_message", "callback"}
        orphaned: list[int] = []
        for event in self.store.events(session.session_id):
            turn = event["turn"]
            if event["type"] in inbound:
                if turn not in orphaned:
                    orphaned.append(turn)
            elif event["type"] in terminal:
                orphaned = [t for t in orphaned if t != turn]
        for turn in orphaned:
            self._record(
                session,
                turn,
                "error",
                {"source": "manager_turn_interrupted", "error": f"manager_turn_interrupted:{reason}"},
            )

    def _mechanical_handoff(self, session: ManagerSession, reason: str, cause: str) -> str:
        """The handoff written from the event log alone, when no model can write it."""
        events = self.store.events(session.session_id)
        handled = [
            str(event["payload"].get("text", ""))
            for event in events if event["type"] in ("user_message", "callback")
        ]
        replies = [
            str(event["payload"].get("text", ""))
            for event in events if event["type"] == "assistant_text"
        ]
        route = "no route" if session.passive else f"{session.backend_id}/{session.model}"
        return "\n".join([
            f"Mechanical handoff for {session.session_id} ({route}), "
            f"rotated for {reason} after {session.turn_count} turns: {cause}",
            "done:",
            # NF-2026-03397: quoted owner text stays on its line, so a pasted `decisions:` is no header.
            *([f"- handled: {_clip(_one_line(text), 300)}" for text in handled[-5:]] or ["- no turns ran"]),
            "open:",
            f"- last reply: {_clip(_one_line(replies[-1]), 600)}" if replies else "- no reply was recorded",
            "next:",
            "- Rebuild the picture from the open cards and state below before acting.",
        ])

    def _acquire_lock(self) -> None:
        fd = platform_io.open_lock_file(self.store.lock_path)
        try:
            platform_io.lock_fd(fd, blocking=False)
        except OSError as exc:
            os.close(fd)
            raise ManagerLoopError("manager_session_already_active") from exc
        self._lock_fd = fd

    def _release_lock(self) -> None:
        fd, self._lock_fd = self._lock_fd, None
        if fd is None:
            return
        try:
            platform_io.unlock_fd(fd)
        finally:
            os.close(fd)
