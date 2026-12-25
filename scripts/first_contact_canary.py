#!/usr/bin/env python3
"""First-contact canary: how AIWorkHub enters a repository it has never seen.

Token-free and network-free. Clones a local source into a clean room under
``.aiworkhub/runtime/first_contact/<run id>/repo`` of this checkout, calls the
existing product functions step by step and writes one JSON artifact
(schema ``aiworkhub.first_contact.v1``). See docs/FIRST_CONTACT_CANARY.md.

``--launch-card CARD.json`` opts in to one real card (spends provider tokens):
the room's own stdio MCP server creates and launches it, and the product's
auto-accept lane decides it; the canary only observes and never accepts. The
artifact stores the card it sent as ``outcome.card``.

``--replay ARTIFACT.json`` measures the artifact's corpus id and revision again
(token-free steps only) and stores ``replay`` in the new artifact: the baseline's
run id and revision, each regression, each improvement and both elapsed times of
every step. ``--with-card`` also runs the stored card. Times are never judged.

Exit codes: 0 no step failed and no regression (unknown allowed), 1 a step
failed, a replay regressed or the room could not be removed, 2 bad arguments or
a refused source or replay.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit, urlunsplit

# Importing the product must not write __pycache__ into this checkout.
sys.dont_write_bytecode = True

AIWORKHUB_ROOT = Path(__file__).resolve().parents[1]
_SRC = AIWORKHUB_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
# The stdlib stdio client (mcp_stdio_smoke) sits beside this script.
_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import mcp_stdio_smoke  # noqa: E402
from aiworkhub import quality_evidence, repository_state, source_graph  # noqa: E402
from aiworkhub import task_templates, toolchain_registry  # noqa: E402

SCHEMA_ID = "aiworkhub.first_contact.v1"
ROOM_RELATIVE = PurePosixPath(".aiworkhub/runtime/first_contact")
STATES = ("pass", "fail", "unknown")
EXIT_OK, EXIT_STEP_FAILED, EXIT_REFUSED = 0, 1, 2
CARD_TEMPLATE = "implementation_with_tests"
CARD_FALLBACK_TEMPLATE = "read_only_analysis"
MAX_LISTED = 50
WINDOWS_TEMP_PATH_LIMIT = 260  # a longer TMP/TEMP hangs CreateProcess (NF-2026-03086)
# A drive-letter path, or a POSIX path under a host/user root, left after labelling.
_RESIDUAL_ABSOLUTE = re.compile(
    r"\b[A-Za-z]:[\\/][^\s\"'<>|]*"
    r"|(?<![\w:/.>])/(?:home|Users|root|tmp|var|private|mnt|opt|srv)/[^\s\"'<>|]*"
)

StepResult = tuple[str, str, dict[str, Any]]


class Refused(Exception):
    """A source or argument refused by name (exit 2)."""

    def __init__(self, name: str, detail: str = "") -> None:
        super().__init__(f"{name}:{detail}" if detail else name)
        self.name = name


def room_base() -> Path:
    """Parent of every run directory; the only place a run writes besides --out."""
    return AIWORKHUB_ROOT / Path(*ROOM_RELATIVE.parts)


def _git(args: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    """One argv git call: no network transport, no prompt, no optional lock writes."""
    argv = ["git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always"]
    if sys.platform == "win32":
        argv += ["-c", "core.longpaths=true"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        [*argv, *args],
        cwd=None if cwd is None else str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _rel(path: str | Path, room: Path) -> str:
    try:
        return Path(path).resolve().relative_to(room.resolve()).as_posix()
    except ValueError:
        return Path(path).name


def _public_remote_url(source: Path) -> str | None:
    """The source's origin URL only when it is a network URL, without credentials."""
    raw = _git(["config", "--get", "remote.origin.url"], cwd=source, check=False).stdout.strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme in {"http", "https", "ssh", "git"} and parts.hostname:
            host = parts.hostname + (f":{parts.port}" if parts.port else "")
            return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return None
    scp = re.fullmatch(r"[^@/\\]+@([^:/\\]+):(.+)", raw)
    return f"{scp.group(1)}:{scp.group(2)}" if scp else None


def _plan(args: argparse.Namespace, replay: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate the source and arguments before anything is written."""
    text = str(args.source)
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]+://", text) or re.match(r"^[^/\\]+@[^/\\]+:", text):
        raise Refused("source_not_local_path")
    source = Path(text).expanduser()
    if not source.is_dir():
        raise Refused("source_not_a_directory")
    source = source.resolve()
    if not (source / ".git").exists():
        raise Refused("source_not_a_git_clone")
    if (source / repository_state.HUB_DIRNAME).exists():
        raise Refused("source_carries_aiworkhub")
    revision = args.revision
    if revision is not None and (not revision or revision.startswith("-") or any(c.isspace() for c in revision)):
        raise Refused("revision_invalid")
    corpus_id = args.corpus_id
    if corpus_id is not None:
        from aiworkhub import external_qualification

        entries = {e["corpus_id"]: e for e in external_qualification.fixed_corpus_manifest()["entries"]}
        entry = entries.get(corpus_id)
        if entry is None:
            raise Refused("unknown_corpus_id", corpus_id)
        if revision is not None and revision != entry["repository_revision"]:
            raise Refused("revision_conflicts_with_corpus_pin", corpus_id)
        revision, url = entry["repository_revision"], entry["repository_url"]
    else:
        url = _public_remote_url(source)
    plan: dict[str, Any] = {"source": source, "revision": revision, "corpus_id": corpus_id, "repository_url": url}
    launch = _launch_plan(args, replay)
    if launch is not None:
        plan["launch"] = launch
    return plan


def _launch_plan(args: argparse.Namespace, replay: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The opt-in --launch-card options; a half-given set is refused by name.

    A replay with --with-card launches the card its artifact stored, with the artifact's
    runner, adapter, model and deadline unless the matching option is given.
    """
    card: Any = getattr(args, "launch_card", None)
    options = {
        "runner": getattr(args, "runner", None),
        "adapter_id": getattr(args, "adapter_id", None),
        "model": getattr(args, "model", None),
        "deadline_seconds": getattr(args, "deadline_seconds", None),
    }
    if replay is not None and getattr(args, "with_card", False):
        stored = replay.get("outcome")
        stored = stored if isinstance(stored, dict) else {}
        options = {name: stored.get(name) if value is None else value for name, value in options.items()}
        card = _replay_card(replay)
    if card is None:
        given = sorted(name for name, value in options.items() if value is not None)
        if given:
            raise Refused("launch_options_without_launch_card", ",".join(given))
        return None
    for name in ("runner", "adapter_id"):
        if not options[name] or not isinstance(options[name], str):
            raise Refused(f"launch_card_requires_{name}")
    deadline = options["deadline_seconds"]
    deadline = DEFAULT_DEADLINE_SECONDS if deadline is None else deadline
    if isinstance(deadline, bool) or not isinstance(deadline, int) or deadline <= 0:
        raise Refused("deadline_seconds_invalid", str(deadline))
    return {**options, "card": card if isinstance(card, dict) else Path(card).expanduser(), "deadline_seconds": deadline}


# --------------------------------------------------------------------------
# Steps: each returns (state, reason, facts); a raise is recorded as fail.
# --------------------------------------------------------------------------


def _clean_room(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    room.parent.mkdir(parents=True, exist_ok=True)
    clone = ["clone", "--no-hardlinks", "--no-checkout", "--quiet"]
    if sys.platform == "win32":
        clone += ["--config", "core.longpaths=true"]
    _git([*clone, "--", str(ctx["source"]), str(room)])
    revision = ctx["revision"]
    if revision is None:
        revision = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=room).stdout.strip()
    elif _git(["cat-file", "-e", f"{revision}^{{commit}}"], cwd=room, check=False).returncode != 0:
        if ctx["corpus_id"]:
            raise Refused("source_lacks_corpus_revision", ctx["corpus_id"])
        raise Refused("source_lacks_revision", revision)
    # On a branch, not detached: the accept lane refuses to commit on a detached HEAD.
    _git(["checkout", "--quiet", "-B", "first-contact", revision], cwd=room)
    exact = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=room).stdout.strip()
    if (room / repository_state.HUB_DIRNAME).exists():
        raise Refused("revision_carries_aiworkhub", exact)
    ctx["repository_revision"] = exact
    facts: dict[str, Any] = {"room": "repo", "revision": exact, "submodules": "none_declared"}
    if (room / ".gitmodules").exists():
        facts["submodules"] = "declared_absent_not_fetched"
    return "pass", "", facts


def _bootstrap(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    env = {key: value for key, value in os.environ.items() if not key.startswith("AIWORKHUB_")}
    state = repository_state.bootstrap_repository(room, env=env, repo_name=room.name)
    if state.root.resolve() != room.resolve():
        return "fail", "bootstrap_bound_a_different_root", {}
    return "pass", "", {
        "manifest": _rel(state.manifest_path, room),
        "durable_dirs": sorted(_rel(path, room) for path in state.durable_paths.values()),
        "runtime_dir": _rel(state.runtime_path, room),
    }


def _index(ctx: dict[str, Any], key: str) -> StepResult:
    room: Path = ctx["room"]
    report = source_graph.build_index(room)
    ctx[key] = report
    db = Path(report.db_path)
    facts: dict[str, Any] = {
        "incremental": report.incremental,
        "files_seen": report.files_seen,
        "files_changed": report.files_changed,
        "files_unchanged": report.files_unchanged,
        "files_removed": report.files_removed,
        "files_skipped": report.files_skipped,
        "entities_written": report.entities_written,
        "edges_written": report.edges_written,
        "error_count": len(report.errors),
        "errors": list(report.errors[:5]),
        "extraction_seconds": round(report.extraction_seconds, 4),
        "phase_seconds": {name: round(value, 4) for name, value in sorted(report.phase_seconds.items())},
        "index_db": _rel(db, room),
        "index_db_bytes": db.stat().st_size if db.is_file() else None,
        "source_bytes": None,
        "source_bytes_reason": "BuildReport carries no source byte count",
    }
    if key == "index_cold":
        with contextlib.suppress(Exception):
            facts["lsp_configured_languages"] = list(source_graph._lsp_configured_languages())
    if report.errors:
        return "unknown", f"index_reported_errors:{len(report.errors)}", facts
    if report.files_seen == 0:
        return "unknown", "no_indexable_files", facts
    if key == "index_warm" and report.files_changed:
        return "unknown", f"warm_rebuild_changed_files:{report.files_changed}", facts
    return "pass", "", facts


def _index_cold(ctx: dict[str, Any]) -> StepResult:
    return _index(ctx, "index_cold")


def _index_warm(ctx: dict[str, Any]) -> StepResult:
    return _index(ctx, "index_warm")


def _indexed_paths(ctx: dict[str, Any]) -> list[str]:
    if "indexed_paths" not in ctx:
        db = Path(ctx["index_cold"].db_path)
        with contextlib.closing(source_graph.connect(db, read_only=True)) as conn:
            rows = conn.execute("SELECT file_path FROM files").fetchall()
        ctx["indexed_paths"] = sorted(str(row[0]).replace("\\", "/") for row in rows)
    return ctx["indexed_paths"]


def _exclusions(ctx: dict[str, Any]) -> StepResult:
    paths = _indexed_paths(ctx)
    policy = source_graph.load_ignore_policy(ctx["room"])
    skipped = frozenset(policy.exclude_dirs) | {repository_state.HUB_DIRNAME, ".git"}
    offenders = [path for path in paths if skipped.intersection(PurePosixPath(path).parts[:-1])]
    facts = {
        "indexed_files": len(paths),
        "checked_directory_names": len(skipped),
        "offender_count": len(offenders),
        "offenders": offenders[:MAX_LISTED],
    }
    if offenders:
        return "fail", f"indexed_paths_under_excluded_directories:{len(offenders)}", facts
    if not paths:
        return "unknown", "index_empty", facts
    return "pass", "", facts


def _toolchain(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    languages = quality_evidence.detect_languages(room)
    declared = quality_evidence.detect_declared_tools(room)
    installed = quality_evidence.detect_installed_tools(sorted(t for t, present in declared.items() if present))
    missing = sorted(tool for tool, present in installed.items() if not present)
    registry = toolchain_registry.registry_status(room)
    detected = sorted(lang for lang, present in languages.items() if present)
    facts = {
        "languages": detected,
        "declared_tools": sorted(t for t, present in declared.items() if present),
        "installed_tools": sorted(t for t, present in installed.items() if present),
        "declared_not_installed": missing,
        "toolchain_registry": registry,
    }
    if registry.get("state") == "invalid":
        return "unknown", f"toolchain_registry_invalid:{registry.get('reason', '')}", facts
    if missing:
        return "unknown", f"declared_tools_not_installed:{','.join(missing)}", facts
    if not detected:
        return "unknown", "no_language_manifest_detected", facts
    return "pass", "", facts


def _validation(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    status = quality_evidence.repo_config_status(room)
    checks = quality_evidence.load_repo_config(room).get("checks") or []
    commands = [check.get("command") for check in checks if isinstance(check, dict)]
    facts = {"derivation": "quality_evidence.load_repo_config", "status": status, "commands": commands}
    if not commands:
        return "unknown", f"product_derived_no_validation:{status.get('reason') or 'quality_checks_empty'}", facts
    return "pass", "", facts


def _card(ctx: dict[str, Any]) -> StepResult:
    paths = _indexed_paths(ctx)
    if not paths:
        return "unknown", "no_indexed_paths_for_card", {}
    production, tests = task_templates._partition_write_set(paths)
    if production and tests:
        suffix = PurePosixPath(tests[0]).suffix
        chosen = next((p for p in production if PurePosixPath(p).suffix == suffix), production[0])
        template, inputs = CARD_TEMPLATE, {
            "production_paths": [chosen],
            "test_paths": [tests[0]],
            "mandatory_changed_outputs": [chosen, tests[0]],
        }
    else:
        template, inputs = CARD_FALLBACK_TEMPLATE, {"production_paths": [(production or tests)[0]]}
    facts: dict[str, Any] = {"template": template, "inputs": inputs, "stored": False, "launched": False}
    try:
        card = task_templates.expand_template(template, repo_root=ctx.get("room"), **inputs)
        facts["validation"] = list(card["validation"])
        classification = task_templates.classify_task_card(
            allowed_writes=card["allowed_writes"],
            required_outputs=card["required_outputs"],
            validation=card["validation"],
            validation_roles=card["validation_roles"],
            work_kind=card["work_kind"],
            read_only=card["read_only"],
            read_first=card["read_first"],
            minimality_contract=card.get("minimality_contract"),
        )
    except task_templates.TaskTemplateError as exc:
        return "fail", f"card_refused:{exc}", facts
    facts["classified_as"] = classification.get("template_name")
    facts["classification_reason"] = classification.get("classification_reason")
    return "pass", "", facts


# --------------------------------------------------------------------------
# Opt-in outcome stage (--launch-card): one real card to the product's own
# decision. Spends provider tokens; never runs without the flag.
# --------------------------------------------------------------------------

OUTCOME_TOPIC = "first_contact_outcome"
DEFAULT_DEADLINE_SECONDS = 5400
POLL_SECONDS = 15.0
# A card left in review with a failure substatus this long, with no relaunch, is failed;
# a finished card whose lane recorded no accept this long is judged without that event.
FAILED_SETTLE_SECONDS = 120.0
# The server's own response deadline: the measurement deadline plus room to cancel.
CANCEL_MARGIN_SECONDS = 300.0
CARD_MAX_BYTES = 64 * 1024
CARD_REQUIRED_KEYS = ("title", "objective", "acceptance", "allowed_writes", "required_outputs", "validation")
CARD_OPTIONAL_KEYS = ("validation_roles", "work_kind", "read_first")
CARD_CANARY_KEYS = ("task_id", "runner", "topic")
_CARD_LIST_KEYS = ("acceptance", "allowed_writes", "required_outputs", "validation", "read_first")
# Every MCP tool the stage may call. accept_review, finding dispositions and gate
# changes are absent on purpose: the measurement is what the product decides alone.
OUTCOME_TOOLS = (
    "aiworkhub_task_create",
    "aiworkhub_agent_launch_task",
    "aiworkhub_agent_task_status",
    "aiworkhub_agent_cancel_task",
    "aiworkhub_task_cost_ledger",
)
# Inherited variables that could bind the room's server to the calling manager's
# session or repository; dropped from the server environment.
DROPPED_ENV_PREFIXES = ("AIWORKHUB_",)
MANAGER_ROUTE_ENV_VARS = (
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "MCP_SESSION_ID",
    "VSCODE_PID",
    "VSCODE_IPC_HOOK_CLI",
    "VSCODE_GIT_IPC_HANDLE",
)
IN_FLIGHT_STATUSES = ("pending", "processing")
CLOSED_FAILED_STATUSES = ("blocked", "archived")
CANDIDATE_SUBSTATUS = "review_ready"
CANCEL_REASON = "owner_cancelled:first_contact_measurement_deadline"
DEADLINE_REASON = "measurement_deadline_reached"
_SHA = re.compile(r"[0-9a-f]{7,64}")


class _CardRefused(Exception):
    """CARD.json refused by name; the outcome_card step fails with it."""

    def __init__(self, name: str, detail: str = "") -> None:
        super().__init__(f"{name}:{detail}" if detail else name)


def _load_card(path: Path) -> dict[str, Any]:
    """CARD.json -> aiworkhub_task_create fields; any other shape is refused by name."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise _CardRefused("card_unreadable", type(exc).__name__) from None
    if size > CARD_MAX_BYTES:
        raise _CardRefused("card_too_large", f"{size}>{CARD_MAX_BYTES}")
    try:
        card = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _CardRefused("card_not_json", type(exc).__name__) from None
    return _validate_card(card)


def _validate_card(card: Any) -> dict[str, Any]:
    """The one shape check of a card, whether it was read from a file or stored in an artifact."""
    if not isinstance(card, dict):
        raise _CardRefused("card_not_object")
    reserved = sorted(set(card) & set(CARD_CANARY_KEYS))
    if reserved:
        raise _CardRefused("card_key_set_by_canary", ",".join(reserved))
    unknown = sorted(set(card) - set(CARD_REQUIRED_KEYS) - set(CARD_OPTIONAL_KEYS))
    if unknown:
        raise _CardRefused("card_unknown_keys", ",".join(unknown))
    missing = [key for key in CARD_REQUIRED_KEYS if key not in card]
    if missing:
        raise _CardRefused("card_missing_keys", ",".join(missing))
    for key in ("title", "objective"):
        if not isinstance(card[key], str) or not card[key].strip():
            raise _CardRefused("card_field_invalid", key)
    for key in _CARD_LIST_KEYS:
        if key in card and not (isinstance(card[key], list) and all(isinstance(v, str) for v in card[key])):
            raise _CardRefused("card_field_invalid", key)
    if "work_kind" in card and not isinstance(card["work_kind"], str):
        raise _CardRefused("card_field_invalid", "work_kind")
    if "validation_roles" in card and not isinstance(card["validation_roles"], (dict, list)):
        raise _CardRefused("card_field_invalid", "validation_roles")
    return dict(card)


def server_command() -> list[str]:
    """This checkout's stdio MCP server; the environment carries the room binding."""
    return [sys.executable, "-m", "aiworkhub.server"]


def server_env(room: Path) -> dict[str, str]:
    """Inherited environment minus every AIWorkHub and manager-route variable, bound to ``room``."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(DROPPED_ENV_PREFIXES) and key.upper() not in MANAGER_ROUTE_ENV_VARS
    }
    env.update(
        {
            "AIWORKHUB_MCP_STDIO_BACKEND": "stdlib",
            "AIWORKHUB_REPO": str(room),
            "AIWORKHUB_REPO_ROOT": str(room),
            "AIWORKHUB_ALLOW_WRITES": "1",
            "AIWORKHUB_ALLOW_LAUNCH": "1",
            "PYTHONPATH": str(_SRC),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def _open_manager_seat(room: Path) -> dict[str, str]:
    """Open the product's own Manager Chat seat inside ``room``; returns its server environment.

    ``aiworkhub_task_create`` needs a verified manager. Every other route is the
    calling manager's own session, which must never reach the room. The record and
    the 0600 token live under the room's ``.aiworkhub/runtime`` and go with it. No
    provider turn is started for the seat.
    """
    from aiworkhub import manager_loop, manager_loop_backends

    backend = "claude_cli"
    now = datetime.now(timezone.utc).isoformat()
    state = repository_state.inspect_repository(room, env={})
    store = manager_loop.SessionStore.for_repository(state)
    session = manager_loop.ManagerSession(
        session_id=f"mls-{secrets.token_hex(16)}",
        repo_id=state.manifest.repo_id,
        backend_id=backend,
        model="first-contact-canary",
        status="active",
        created_at=now,
        updated_at=now,
    )
    store.save(session)
    store.write_selection(session.session_id)
    return manager_loop_backends.provision_manager_seat_env(
        room, backend, python_executable=sys.executable, package_import_root=_SRC
    )


class _McpServer(mcp_stdio_smoke.ServerProcess):
    """The room's stdio server: newline JSON-RPC with any integer id; reaping is inherited."""

    def __init__(self, command: list[str], env: dict[str, str], cwd: Path, timeout: float) -> None:
        super().__init__(command, timeout)
        self._env, self._cwd = env, cwd
        self._next_id = 0
        self._awaited: set[int] = set()
        self.calls: list[str] = []

    def __enter__(self) -> _McpServer:
        self._deadline = time.monotonic() + self.timeout
        extra: dict[str, Any] = {} if os.name == "nt" else {"start_new_session": True}
        try:
            self.proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env,
                cwd=str(self._cwd),
                **extra,
            )
        except (OSError, ValueError) as error:
            raise mcp_stdio_smoke.SmokeFailure("spawn_failed", type(error).__name__) from None
        try:
            for target, stream in ((self._pump_stdout, self.proc.stdout), (self._pump_stderr, self.proc.stderr)):
                thread = threading.Thread(target=target, args=(stream,), daemon=True)
                thread.start()
                self._pumps.append((thread, stream))
        except BaseException:
            self._reap()
            raise
        return self

    def _pump_stdout(self, stream: Any) -> None:
        try:
            while True:
                line = stream.readline(mcp_stdio_smoke.MAX_LINE_BYTES + 1)
                if not line:
                    return
                if len(line) > mcp_stdio_smoke.MAX_LINE_BYTES and not line.endswith(b"\n"):
                    self._oversize = True
                    return
                message = mcp_stdio_smoke._decode_message(line)
                request_id = None if message is None or "method" in message else message.get("id")
                with self._cond:
                    if type(request_id) is int and request_id in self._awaited:
                        self._responses[request_id] = message
                        self._cond.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._cond:
                self._stdout_closed = True
                self._cond.notify_all()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        with self._cond:
            self._awaited.add(request_id)
        try:
            self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}, method)
            message = self.await_response(request_id, method)
        finally:
            with self._cond:
                self._awaited.discard(request_id)
                self._responses.pop(request_id, None)
        return mcp_stdio_smoke._result_of(message, method)

    def initialize(self) -> None:
        self.request("initialize", dict(mcp_stdio_smoke.INITIALIZE["params"]))
        self.send(mcp_stdio_smoke.INITIALIZED, "notifications/initialized")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in OUTCOME_TOOLS:
            raise ValueError(f"tool_not_allowed:{name}")
        self.calls.append(name)
        return _tool_payload(self.request("tools/call", {"name": name, "arguments": arguments}))


def _tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for block in result.get("content") or []:
        text = block.get("text") if isinstance(block, dict) else None
        with contextlib.suppress(ValueError, RecursionError):
            value = json.loads(text) if isinstance(text, str) else None
            if isinstance(value, dict):
                return value
    return {"ok": False, "error": "tool_returned_no_json_object"}


def _reply_reason(reply: dict[str, Any]) -> str:
    named = (reply.get(key) for key in ("reason", "error", "code", "blocked_reason", "stderr"))
    return str(next(filter(None, named), "no_reason_named"))[:200]


def _new_outcome(launch: dict[str, Any], run_id: str) -> dict[str, Any]:
    return {
        "launch": launch,
        "card": None,
        "task_id": f"first_contact_{run_id}",
        "request_ids": [],
        "attempts": {},
        "live_request": None,
        "reviewers": None,
        "decision": None,
        "decline_reasons": [],
        "accepted_commit": None,
        "changed_paths": [],
        "elapsed": {"create_launch": 0.0, "worker": None, "review": None, "accept": None},
        "cost_usd": None,
        "cost_reason": "ledger_not_read",
        "tokens": None,
        "tokens_reason": "ledger_not_read",
        "cancelled": [],
        "server": None,
    }


def _status_view(reply: dict[str, Any]) -> dict[str, Any]:
    """The lifecycle facts of one aiworkhub_agent_task_status brief reply."""
    card = reply.get("task_card") if isinstance(reply.get("task_card"), dict) else {}
    latest = reply.get("latest_event") if isinstance(reply.get("latest_event"), dict) else {}
    first = reply.get("first_failure") if isinstance(reply.get("first_failure"), dict) else {}
    request_id = (
        reply.get("successor_request_id")
        or reply.get("request_id")
        or card.get("current_request_id")
        or card.get("last_request_id")
        or ""
    )
    lenses = reply.get("required_reviewer_lenses")
    return {
        "ok": reply.get("ok") is True,
        "request_id": str(request_id),
        "status": str(card.get("status") or reply.get("status") or ""),
        "substatus": str(card.get("substatus") or reply.get("substatus") or latest.get("substatus") or ""),
        "state": str(reply.get("state") or latest.get("state") or ""),
        "error": str(first.get("error") or reply.get("error") or ""),
        "failure_kind": first.get("failure_kind"),
        "reviewers": len(lenses) if isinstance(lenses, (list, dict)) else None,
    }


def _settle_attempt(record: dict[str, Any], view: dict[str, Any]) -> None:
    """One terminal attempt, classified by the product's own taxonomy (no second one)."""
    from aiworkhub import terminal_failure_classification

    state = view["substatus"] or view["status"] or record.get("last") or "superseded"
    record["state"] = state
    record["reason"] = view["error"]
    record["failure_kind"] = view["failure_kind"]
    if state == CANDIDATE_SUBSTATUS or view["status"] == "finished":
        record["failure_class"], record["cause"] = None, None
        return
    disposition = terminal_failure_classification.failure_disposition_from_substatus(
        terminal_substatus=state, reason=view["error"] or None
    )
    record["failure_class"] = disposition.get("failure_class")
    record["cause"] = disposition.get("cause")


def _prior_view(ctx: dict[str, Any], prior: dict[str, Any]) -> dict[str, Any]:
    """An older attempt's own terminal state, read from its request; ``superseded`` when unusable.

    A poll can miss a short terminal state when the product relaunches the card
    between two polls, so the older request is asked directly once.
    """
    view = {"status": "", "substatus": "superseded", "error": "", "failure_kind": None}
    last = str(prior.get("last") or "")
    if last and last != "running":
        view["substatus"] = last
    with contextlib.suppress(mcp_stdio_smoke.SmokeFailure):
        reply = ctx["outcome_server"].call_tool(
            "aiworkhub_agent_task_status", {"request_id": prior["request_id"], "detail": "brief"}
        )
        latest = reply.get("latest_event") if isinstance(reply.get("latest_event"), dict) else {}
        first = reply.get("first_failure") if isinstance(reply.get("first_failure"), dict) else {}
        # The card fields describe the newer request now; the request's own event does not.
        state = str(latest.get("substatus") or latest.get("state") or "")
        if reply.get("ok") is True and state and state != "running":
            view.update(substatus=state, error=str(first.get("error") or ""), failure_kind=first.get("failure_kind"))
    return view


def _observe(ctx: dict[str, Any], view: dict[str, Any]) -> None:
    """Follow the latest request of the card; a newer one ends every older attempt."""
    out = ctx["outcome"]
    if view["reviewers"] is not None:
        out["reviewers"] = view["reviewers"]
    request_id = view["request_id"]
    if not view["ok"] or not request_id:
        return
    attempts: dict[str, dict[str, Any]] = out["attempts"]
    if request_id not in attempts:
        for prior in attempts.values():
            if prior["state"] == "running":
                _settle_attempt(prior, _prior_view(ctx, prior))
        attempts[request_id] = {"request_id": request_id, "state": "running", "last": ""}
        out["request_ids"].append(request_id)
    record = attempts[request_id]
    record["last"] = view["substatus"] or view["state"]
    if view["status"] in IN_FLIGHT_STATUSES:
        out["live_request"] = request_id
    elif view["status"]:
        out["live_request"] = None
        if record["state"] == "running" or record["state"] != (view["substatus"] or view["status"]):
            _settle_attempt(record, view)


def _poll(ctx: dict[str, Any]) -> dict[str, Any]:
    reply = ctx["outcome_server"].call_tool(
        "aiworkhub_agent_task_status", {"task_id": ctx["outcome"]["task_id"], "detail": "brief"}
    )
    view = _status_view(reply)
    _observe(ctx, view)
    return view


def _cancel_live(ctx: dict[str, Any]) -> None:
    """Cancel the running worker through the product before the server closes."""
    out, server = ctx.get("outcome"), ctx.get("outcome_server")
    request_id = out.get("live_request") if out else None
    if not request_id or server is None:
        return
    out["live_request"] = None
    entry: dict[str, Any] = {"request_id": request_id}
    try:
        reply = server.call_tool("aiworkhub_agent_cancel_task", {"request_id": request_id, "reason": CANCEL_REASON})
        entry["ok"] = reply.get("ok") is True
        if not entry["ok"]:
            entry["reason"] = _reply_reason(reply)
    except mcp_stdio_smoke.SmokeFailure as exc:
        entry.update(ok=False, reason=f"mcp_server:{exc.reason}")
    out["cancelled"].append(entry)


def _close_outcome(ctx: dict[str, Any]) -> None:
    """Cancel (if live), then close the server and confirm it exited; a no-op without the stage."""
    stack: contextlib.ExitStack | None = ctx.pop("outcome_stack", None)
    if stack is None:
        return
    server: _McpServer | None = ctx.get("outcome_server")
    error = ""
    try:
        stack.close()
    except Exception as exc:  # recorded, never swallowed
        error = f"{type(exc).__name__}: {exc}"
    proc = server.proc if server is not None else None
    exited = proc is None or proc.poll() is not None
    tree_gone, tree_reason = _probe_tree_gone(proc, exited)
    ctx["outcome"]["server"] = {
        "calls": list(server.calls) if server is not None else [],
        "exit_code": None if proc is None else proc.returncode,
        "server_exited": exited,
        "tree_gone": tree_gone,
        "tree_reason": tree_reason,
        "close_error": error,
    }


def _probe_tree_gone(proc: subprocess.Popen[bytes] | None, exited: bool) -> tuple[bool | None, str]:
    """Whether the server's whole process tree is gone, only where it can be probed.

    On POSIX the server leads its own session, so its process group answers. A
    Windows tree is not probed here: ``null`` with a reason, never a guessed true
    (its tree was still killed by the inherited reap if the server did not exit).
    """
    if proc is None:
        return True, "server_never_started"
    if not exited:
        return False, "server_still_running"
    if os.name == "nt":
        return None, "tree_unprobed_on_windows"
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        return True, ""
    except OSError as exc:
        return None, f"tree_probe_failed:{type(exc).__name__}"
    return False, "process_group_still_alive"


def _remaining(ctx: dict[str, Any]) -> float:
    return ctx["outcome_deadline"] - time.monotonic()


def _outcome_facts(ctx: dict[str, Any]) -> dict[str, Any]:
    out = ctx["outcome"]
    return {"task_id": out["task_id"], "request_ids": list(out["request_ids"]), "attempts": len(out["attempts"])}


def _outcome_card(ctx: dict[str, Any]) -> StepResult:
    out = ctx["outcome"]
    launch = out["launch"]
    started = time.monotonic()
    ctx["outcome_deadline"] = started + launch["deadline_seconds"]
    try:
        # A replay hands over the card its artifact stored; a card file is read as before.
        source = launch["card"]
        card = _validate_card(source) if isinstance(source, dict) else _load_card(source)
    except _CardRefused as exc:
        return "fail", str(exc), {"stored": False}
    out["card"] = card  # the card file's own fields: _validate_card refused task_id, runner and topic
    from aiworkhub import auto_accept_lane, task_store

    room: Path = ctx["room"]
    config = room.joinpath(*auto_accept_lane.CONFIG_REL)
    if room.resolve() not in config.resolve().parents:
        return "fail", "auto_accept_config_outside_room", {}
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"enabled": True}) + "\n", encoding="utf-8")
    facts: dict[str, Any] = {
        "task_id": out["task_id"],
        "card_keys": sorted(card),
        "auto_accept_config": _rel(config, room),
        "stored": False,
    }
    try:
        # Indexing needs only the manifest; the task queue exists after the product's own init.
        initialized = task_store.initialize_repository(room)
    except (task_store.InitializationRefusedError, repository_state.RepositoryStateError) as exc:
        return "fail", f"initialize_refused:{exc}", facts
    if initialized["ok"] is not True:
        return "fail", "initialize_refused:storage_not_ready", facts
    server = _McpServer(
        server_command(),
        {**server_env(room), **_open_manager_seat(room)},
        room,
        launch["deadline_seconds"] + CANCEL_MARGIN_SECONDS,
    )
    stack = contextlib.ExitStack()
    ctx["outcome_stack"] = stack
    try:
        stack.enter_context(server)
        ctx["outcome_server"] = server
        stack.callback(_cancel_live, ctx)  # LIFO: runs before the server closes
        server.initialize()
        reply = server.call_tool(
            "aiworkhub_task_create",
            {**card, "task_id": out["task_id"], "runner": launch["runner"], "topic": OUTCOME_TOPIC},
        )
    except mcp_stdio_smoke.SmokeFailure as exc:
        return "fail", f"mcp_server:{exc.reason}", facts
    out["elapsed"]["create_launch"] += time.monotonic() - started
    if reply.get("ok") is not True:
        return "fail", f"task_create_refused:{_reply_reason(reply)}", facts
    facts["stored"] = True
    return "pass", "", facts


def _settled_launch(ctx: dict[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
    """Follow a launch that outlived the tool's reply bound until the launch itself answers.

    ``dispatching`` is neither a success nor a refusal: closing the room on it
    kills the launch still being prepared and reports the product's work as refused.
    """
    from aiworkhub import launch_request_reservation as reservation

    request_id = str(reply.get("request_id") or "")
    state = str(reply.get("state") or "")
    if state != reservation.DISPATCH_RESERVATION_STATE or not request_id:
        return reply
    out, server = ctx["outcome"], ctx["outcome_server"]
    out["live_request"] = request_id
    status = {"request_id": request_id, "detail": "brief"}
    while state == reservation.DISPATCH_RESERVATION_STATE and _remaining(ctx) > 0:
        time.sleep(max(0.0, min(POLL_SECONDS, _remaining(ctx))))
        state = _status_view(server.call_tool("aiworkhub_agent_task_status", status))["state"] or state
    if state not in reservation._MIRRORED_REFUSAL_STATES:
        return {"ok": True, "request_id": request_id}
    out["live_request"] = None
    # The brief reply names no refusal reason; the reserved id's own row does.
    full = server.call_tool("aiworkhub_agent_task_status", {**status, "detail": "full"})
    latest = full.get("latest_event") if isinstance(full.get("latest_event"), dict) else {}
    return {"ok": False, "reason": latest.get("blocked_reason") or state}


def _outcome_worker(ctx: dict[str, Any]) -> StepResult:
    out = ctx["outcome"]
    launch = out["launch"]
    server: _McpServer = ctx["outcome_server"]
    arguments = {
        "task_id": out["task_id"],
        "runner": launch["runner"],
        "topic": OUTCOME_TOPIC,
        "adapter_id": launch["adapter_id"],
    }
    if launch["model"]:
        arguments["model"] = launch["model"]
    started = time.monotonic()
    try:
        reply = _settled_launch(ctx, server.call_tool("aiworkhub_agent_launch_task", arguments))
        out["elapsed"]["create_launch"] += time.monotonic() - started
        if reply.get("ok") is not True:
            return "fail", f"launch_refused:{_reply_reason(reply)}", _outcome_facts(ctx)
        out["live_request"] = str(reply.get("request_id") or "") or None
        worker_started = time.monotonic()
        while True:
            view = _poll(ctx)
            if view["ok"] and view["status"] and view["status"] not in IN_FLIGHT_STATUSES:
                break
            if _remaining(ctx) <= 0:
                out["elapsed"]["worker"] = time.monotonic() - worker_started
                _cancel_live(ctx)
                out["decision"] = "deadline"
                return "unknown", DEADLINE_REASON, _outcome_facts(ctx)
            time.sleep(max(0.0, min(POLL_SECONDS, _remaining(ctx))))
    except mcp_stdio_smoke.SmokeFailure as exc:
        return "fail", f"mcp_server:{exc.reason}", _outcome_facts(ctx)
    out["elapsed"]["worker"] = time.monotonic() - worker_started
    facts = {**_outcome_facts(ctx), "status": view["status"], "substatus": view["substatus"]}
    if view["status"] == "finished" or view["substatus"] == CANDIDATE_SUBSTATUS:
        return "pass", "", facts
    # Not yet a decision: the product may still rework the card by itself.
    return "unknown", f"worker_terminal:{view['substatus'] or view['status']}", facts


def events_db(room: Path) -> Path | None:
    """The room's canonical task database, or None when the product reports it not ready."""
    from aiworkhub import task_store

    readiness = task_store.storage_readiness(room, integrity_check=False)
    return Path(readiness.canonical_db) if readiness.ready and readiness.canonical_db else None


def _lane_events(ctx: dict[str, Any], request_id: str) -> dict[str, dict[str, Any]]:
    """The auto-accept lane's own task events for ``request_id``, read-only."""
    from aiworkhub import auto_accept_lane

    names = (auto_accept_lane.EVENT_AUTO_ACCEPTED, auto_accept_lane.EVENT_DECLINED)
    found: dict[str, dict[str, Any]] = {}
    try:
        db = events_db(ctx["room"])
        if db is None or not db.is_file():
            ctx["outcome"]["events_reason"] = "task_database_not_ready"
            return found
        uri = f"{db.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            rows = conn.execute(
                "SELECT event, payload_json FROM task_events WHERE task_id=? AND event IN (?, ?) ORDER BY rowid",
                (ctx["outcome"]["task_id"], *names),
            ).fetchall()
    except (OSError, sqlite3.Error, ValueError) as exc:
        # Unreadable is not "no decision": keep waiting, and name why nothing was read.
        ctx["outcome"]["events_reason"] = f"task_events_unreadable:{type(exc).__name__}"
        return found
    for event, payload_json in rows:
        with contextlib.suppress(ValueError, TypeError):
            payload = json.loads(payload_json or "{}")
            if isinstance(payload, dict) and str(payload.get("request_id") or "") in ("", request_id):
                found["accepted" if event == names[0] else "declined"] = payload
    ctx["outcome"].pop("events_reason", None)
    return found


def _accepted(ctx: dict[str, Any], event: dict[str, Any] | None, started: float) -> StepResult:
    out = ctx["outcome"]
    room: Path = ctx["room"]
    sha = str((event or {}).get("commit_sha") or "")
    if not sha:
        proc = _git(["log", "-n", "1", "--format=%H", "-F", f"--grep={out['task_id']}"], cwd=room, check=False)
        sha = proc.stdout.strip()
    exists = bool(_SHA.fullmatch(sha))
    exists = exists and _git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=room, check=False).returncode == 0
    out["decision"] = "accepted"
    out["accepted_commit"] = sha or None
    if exists:
        names = _git(["diff-tree", "--no-commit-id", "--name-only", "-r", sha], cwd=room, check=False).stdout
        out["changed_paths"] = sorted(line for line in names.splitlines() if line)[:MAX_LISTED]
    out["elapsed"]["accept"] = time.monotonic() - started
    facts = {**_outcome_facts(ctx), "accepted_commit": out["accepted_commit"], "changed_paths": out["changed_paths"]}
    if not exists:
        return "fail", "accepted_commit_absent_in_room", facts
    return "pass", "", facts


def _decide(ctx: dict[str, Any]) -> StepResult:
    out = ctx["outcome"]
    started = time.monotonic()
    failed_since: float | None = None
    finished_since: float | None = None
    while True:
        view = _poll(ctx)
        events = _lane_events(ctx, view["request_id"])
        if view["ok"] and (view["status"] == "finished" or "accepted" in events):
            # The lane stores the card finished first, then commits and records its event;
            # closing the room in between would kill the commit and report it absent.
            finished_since = time.monotonic() if finished_since is None else finished_since
            settled = time.monotonic() - finished_since >= FAILED_SETTLE_SECONDS or _remaining(ctx) <= 0
            if "accepted" in events or settled:
                out["elapsed"]["review"] = finished_since - started
                return _accepted(ctx, events.get("accepted"), finished_since)
        if "declined" in events:
            out["elapsed"]["review"] = time.monotonic() - started
            reasons = [str(r) for r in events["declined"].get("reasons") or []][:MAX_LISTED]
            out["decision"], out["decline_reasons"] = "declined", reasons
            reason = ",".join(reasons) or "no_reason_recorded"
            return "unknown", f"auto_accept_declined:{reason}", {**_outcome_facts(ctx), "decline_reasons": reasons}
        if view["status"] in CLOSED_FAILED_STATUSES:
            out["decision"] = view["status"]
            return "fail", f"card_{view['status']}:{view['substatus']}", _outcome_facts(ctx)
        if view["status"] == "review" and view["substatus"] != CANDIDATE_SUBSTATUS:
            failed_since = time.monotonic() if failed_since is None else failed_since
            if time.monotonic() - failed_since >= FAILED_SETTLE_SECONDS:
                out["decision"] = "failed"
                return "fail", f"card_failed:{view['substatus']}", _outcome_facts(ctx)
        else:
            failed_since = None
        if _remaining(ctx) <= 0:
            out["elapsed"]["review"] = time.monotonic() - started
            _cancel_live(ctx)
            out["decision"] = "deadline"
            return "unknown", DEADLINE_REASON, _outcome_facts(ctx)
        time.sleep(max(0.0, min(POLL_SECONDS, _remaining(ctx))))


def _read_ledger(ctx: dict[str, Any]) -> None:
    """Cost and tokens from the product's own ledger; null plus a reason, never a guessed 0."""
    out = ctx["outcome"]
    try:
        reply = ctx["outcome_server"].call_tool("aiworkhub_task_cost_ledger", {"include_tasks": True})
    except mcp_stdio_smoke.SmokeFailure as exc:
        out["cost_reason"] = out["tokens_reason"] = f"mcp_server:{exc.reason}"
        return
    rows = reply.get("tasks") if isinstance(reply.get("tasks"), list) else []
    row = next((r for r in rows if isinstance(r, dict) and r.get("task_id") == out["task_id"]), None)
    if row is None:
        reason = "ledger_has_no_row_for_task" if reply.get("ok") is not False else f"ledger_refused:{_reply_reason(reply)}"
        out["cost_reason"] = out["tokens_reason"] = reason
        return
    for key, field, kinds in (("cost_usd", "cost_usd", (int, float)), ("tokens", "total_tokens", (int,))):
        value = row.get(field)
        if isinstance(value, kinds) and not isinstance(value, bool):
            out[key], out[f"{key.split('_')[0]}_reason"] = value, ""
        else:
            out[f"{key.split('_')[0]}_reason"] = f"ledger_row_{field}:{str(value)[:40]}"


def _outcome_decision(ctx: dict[str, Any]) -> StepResult:
    if ctx["outcome"]["decision"] == "deadline":
        # The worker phase already reached the deadline and cancelled; nothing is owed here.
        result: StepResult = ("unknown", DEADLINE_REASON, _outcome_facts(ctx))
    else:
        try:
            result = _decide(ctx)
        except mcp_stdio_smoke.SmokeFailure as exc:
            return "fail", f"mcp_server:{exc.reason}", _outcome_facts(ctx)
    _read_ledger(ctx)
    return result


def _outcome_artifact(out: dict[str, Any]) -> dict[str, Any]:
    launch = out["launch"]
    attempts = [
        {key: record.get(key) for key in ("request_id", "state", "failure_kind", "failure_class", "cause", "reason")}
        for record in out["attempts"].values()
    ]
    return {
        "card": out["card"],
        "runner": launch["runner"],
        "adapter_id": launch["adapter_id"],
        "model": launch["model"],
        "deadline_seconds": launch["deadline_seconds"],
        "task_id": out["task_id"],
        "request_ids": list(out["request_ids"]),
        "attempts": attempts,
        "reviewers": out["reviewers"],
        "reviewers_reason": "" if out["reviewers"] is not None else "status_reply_named_no_reviewer_lenses",
        "decision": out["decision"],
        "decline_reasons": list(out["decline_reasons"]),
        "accepted_commit": out["accepted_commit"],
        "changed_paths": list(out["changed_paths"]),
        "elapsed_seconds": {
            name: None if value is None else round(value, 4) for name, value in out["elapsed"].items()
        },
        "cost_usd": out["cost_usd"],
        "cost_reason": out["cost_reason"],
        "tokens": out["tokens"],
        "tokens_reason": out["tokens_reason"],
        "events_reason": out.get("events_reason", ""),
        "cancelled": list(out["cancelled"]),
        "server": out["server"],
    }


# (name, function name resolved at run time, prerequisite steps)
STEPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("clean_room", "_clean_room", ()),
    ("bootstrap", "_bootstrap", ("clean_room",)),
    ("index_cold", "_index_cold", ("bootstrap",)),
    ("index_warm", "_index_warm", ("index_cold",)),
    ("exclusions", "_exclusions", ("index_cold",)),
    ("toolchain", "_toolchain", ("clean_room",)),
    ("validation", "_validation", ("clean_room",)),
    ("card", "_card", ("index_cold",)),
)
# Only with --launch-card, after ``card``.
OUTCOME_STEPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("outcome_card", "_outcome_card", ("bootstrap",)),
    ("outcome_worker", "_outcome_worker", ("outcome_card",)),
    ("outcome_decision", "_outcome_decision", ("outcome_worker",)),
)


def _row(name: str, state: str, reason: str, elapsed: float, facts: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "state": state, "reason": reason, "elapsed_seconds": round(elapsed, 4), "facts": facts}


def run_steps(
    ctx: dict[str, Any], table: tuple[tuple[str, str, tuple[str, ...]], ...] = STEPS
) -> list[dict[str, Any]]:
    """Run every step; a failed or skipped prerequisite skips its dependents as unknown."""
    rows: list[dict[str, Any]] = []
    blocked: dict[str, str] = {}
    for name, function_name, prerequisites in table:
        dependency = next((dep for dep in prerequisites if dep in blocked), None)
        if dependency is not None:
            rows.append(_row(name, "unknown", f"skipped:{dependency}_{blocked[dependency]}", 0.0, {}))
            blocked[name] = "skipped"
            continue
        started = time.perf_counter()
        try:
            state, reason, facts = globals()[function_name](ctx)
        except Refused:
            raise
        except KeyboardInterrupt:
            if "outcome" not in ctx:
                raise
            # Ctrl-C during the outcome stage: recorded; main cancels, closes and removes the room.
            rows.append(_row(name, "fail", "interrupted", time.perf_counter() - started, {}))
            break
        except Exception as exc:  # recorded, never swallowed: the step is fail
            state, reason, facts = "fail", f"{type(exc).__name__}: {exc}", {}
        if state not in STATES:
            state, reason = "unknown", f"invalid_step_state:{state}"
        rows.append(_row(name, state, reason, time.perf_counter() - started, facts))
        if state == "fail":
            blocked[name] = "failed"
    return rows


# --------------------------------------------------------------------------
# Room lifetime, scrubbing, artifact.
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _scoped_temp(directory: Path) -> Iterator[None]:
    """Point every temp-file consumer of this run at the run directory.

    NF-2026-03086: on Windows CreateProcess never returns while TEMP is longer
    than MAX_PATH, so such a directory is refused before anything uses it.
    """
    length = len(str(directory))
    if sys.platform == "win32" and length > WINDOWS_TEMP_PATH_LIMIT:
        raise Refused("temp_path_too_long", f"{length} characters > limit {WINDOWS_TEMP_PATH_LIMIT}")
    directory.mkdir(parents=True, exist_ok=True)
    names = ("TMPDIR", "TEMP", "TMP")
    saved = {name: os.environ.get(name) for name in names}
    saved_tempdir = tempfile.tempdir
    try:
        for name in names:
            os.environ[name] = str(directory)
        tempfile.tempdir = str(directory)
        yield
    finally:
        tempfile.tempdir = saved_tempdir
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def remove_tree(path: Path) -> str:
    """Delete ``path``; read-only entries (git objects on Windows) are made writable and retried.

    A server that was just closed can hold a file for a moment on Windows (WinError 32), so a
    failed pass is repeated a few times before it counts as a cleanup error.
    """

    def _retry(function: Callable[[str], Any], target: str, _error: Any) -> None:
        os.chmod(target, stat.S_IWRITE)
        function(target)

    error = ""
    for delay in (0.0, 0.5, 1.0, 2.0, 4.0):
        time.sleep(delay)
        if not path.exists():
            return ""
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_retry)
            else:
                shutil.rmtree(path, onerror=_retry)
            return ""
        except OSError as exc:
            error = f"{type(exc).__name__}: {exc}"
    return error


def _scrubber(paths: list[tuple[Any, str]], user: str) -> Callable[[str], str]:
    variants: dict[str, str] = {}
    for raw, label in paths:
        if raw is None:
            continue
        for text in {str(raw), str(Path(raw).resolve()) if str(raw) else ""}:
            if len(text) > 3:
                for form in (text, text.replace("\\", "/"), text.replace("/", "\\")):
                    variants.setdefault(form, label)
    # NF-2026-03182: a shared account (GitHub "runner", container "root") names nobody, and
    # redacting it would rewrite ordinary words such as the "runner" option.
    if len(user) >= 2 and user not in {"runner", "root"}:
        variants.setdefault(user, "<user>")
    flags = re.IGNORECASE if os.name == "nt" else 0
    compiled = [
        (re.compile(re.escape(form), flags), label)
        for form, label in sorted(variants.items(), key=lambda item: len(item[0]), reverse=True)
    ]

    def scrub(value: str) -> str:
        for pattern, label in compiled:
            value = pattern.sub(label, value)
        # Any absolute path no label covered (e.g. another root named in an error).
        return _RESIDUAL_ABSOLUTE.sub("<abs>", value)

    return scrub


def _scrub_tree(value: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(str(key)): _scrub_tree(item, scrub) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_tree(item, scrub) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub(str(value))


def _aiworkhub_revision() -> str | None:
    with contextlib.suppress(OSError):
        proc = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=AIWORKHUB_ROOT, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return None


# --------------------------------------------------------------------------
# Replay (--replay): measure a stored artifact's revision again and compare.
# --------------------------------------------------------------------------

# A step state ranks pass > unknown > fail; a replay never lowers it.
STATE_RANK = {"fail": 0, "unknown": 1, "pass": 2}
# index_cold facts the new run is held to; entities_written may drop by this much (percent).
INDEX_FACTS = ("files_seen", "entities_written", "error_count")
ENTITIES_TOLERANCE_PERCENT = 1
REPLAY_MAX_BYTES = 8 * 1024 * 1024


def load_replay(path: str | Path) -> dict[str, Any]:
    """A stored first-contact artifact, or the refusal that names why it cannot be replayed.

    Parses only: the corpus pin and the source are checked later by ``_plan``. A baseline's
    own ``exit_code`` and ``room.cleanup_error`` are not a reason to refuse it.
    """
    target = Path(path).expanduser()
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise Refused("replay_unreadable", type(exc).__name__) from None
    if size > REPLAY_MAX_BYTES:
        raise Refused("replay_unreadable", f"too_large:{size}>{REPLAY_MAX_BYTES}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise Refused("replay_unreadable", type(exc).__name__) from None
    if not isinstance(data, dict) or data.get("schema_id") != SCHEMA_ID:
        raise Refused("replay_not_a_first_contact_artifact")
    steps = data.get("steps")
    rows_valid = isinstance(steps, list) and bool(steps)
    rows_valid = rows_valid and all(
        isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row.get("state") in STATES
        and isinstance(row.get("facts"), dict)
        for row in steps
    )
    if not rows_valid:
        raise Refused("replay_not_a_first_contact_artifact", "steps")
    corpus_id = data.get("corpus_id")
    if corpus_id is not None and not isinstance(corpus_id, str):
        raise Refused("replay_not_a_first_contact_artifact", "corpus_id")
    revision = data.get("repository_revision")
    if not isinstance(revision, str) or not revision.strip():
        raise Refused("replay_lacks_revision")
    return data


def _replay_card(baseline: dict[str, Any]) -> dict[str, Any]:
    """The card a replay with ``--with-card`` sends: ``outcome.card``, shape-checked as a card file is."""
    outcome = baseline.get("outcome")
    card = outcome.get("card") if isinstance(outcome, dict) else None
    if not isinstance(card, dict):
        raise Refused("replay_lacks_card")
    try:
        return _validate_card(card)
    except _CardRefused as exc:
        raise Refused("replay_lacks_card", str(exc)) from None


def _prepare_replay(args: argparse.Namespace) -> dict[str, Any] | None:
    """Every --replay and --with-card refusal; nothing is written and no source is read yet.

    A replay takes the corpus id and revision from the artifact, so it sets them on ``args``
    for ``_plan``, which then checks them against the fixed corpus pin as for any other run.
    """
    if args.replay is None:
        if args.with_card:
            raise Refused("with_card_requires_replay")
        return None
    given = (("--corpus-id", args.corpus_id), ("--revision", args.revision), ("--launch-card", args.launch_card))
    conflicts = [flag for flag, value in given if value is not None]
    if conflicts:
        raise Refused("replay_conflicts_with", ",".join(conflicts))
    baseline = load_replay(args.replay)
    if args.with_card:
        _replay_card(baseline)
    args.corpus_id, args.revision = baseline.get("corpus_id"), baseline["repository_revision"]
    return baseline


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _index_cold_changes(before: dict[str, Any], after: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(regressions, improvements) of the index_cold facts; a fact the baseline holds and the new run lacks regresses."""
    regressions: list[str] = []
    improvements: list[str] = []
    for key in INDEX_FACTS:
        old, new = before.get(key), after.get(key)
        if not _is_count(old):
            continue
        if not _is_count(new):
            regressions.append(f"index_cold: {key} {old} -> missing")
            continue
        if key == "files_seen":
            worse, better = new < old, new > old
        elif key == "entities_written":
            # Integer math: lower by more than ENTITIES_TOLERANCE_PERCENT of the baseline.
            worse = (old - new) * 100 > old * ENTITIES_TOLERANCE_PERCENT
            better = (new - old) * 100 > old * ENTITIES_TOLERANCE_PERCENT
        else:
            worse, better = new > old, new < old
        if worse:
            regressions.append(f"index_cold: {key} {old} -> {new}")
        elif better:
            improvements.append(f"index_cold: {key} {old} -> {new}")
    return regressions, improvements


def compare_replay(baseline: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What a replay found against its baseline; pure, only the steps the new run ran.

    Regressions: a step whose state ranks lower, and for ``index_cold`` fewer ``files_seen``,
    ``entities_written`` lower by more than 1 percent, or a higher ``error_count``. Times are
    reported and never judged, because hosts and their load differ.
    """
    prior_rows = {row["name"]: row for row in baseline["steps"]}
    regressions: list[str] = []
    improvements: list[str] = []
    elapsed: dict[str, dict[str, Any]] = {}
    for row in new["steps"]:
        name = row["name"]
        prior = prior_rows.get(name)
        if prior is None:
            continue
        elapsed[name] = {"baseline": prior.get("elapsed_seconds"), "new": row.get("elapsed_seconds")}
        before, after = STATE_RANK[prior["state"]], STATE_RANK[row["state"]]
        if after != before:
            line = f"{name}: state {prior['state']} -> {row['state']}"
            (regressions if after < before else improvements).append(line)
        if name == "index_cold" and after >= before:
            worse, better = _index_cold_changes(prior["facts"], row.get("facts") or {})
            regressions.extend(worse)
            improvements.extend(better)
    return {
        "baseline_run_id": baseline.get("run_id"),
        "baseline_aiworkhub_revision": baseline.get("aiworkhub_revision"),
        "regressions": regressions,
        "improvements": improvements,
        "elapsed_seconds": elapsed,
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="first_contact_canary", description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="local git clone to enter (never written to)")
    parser.add_argument("--corpus-id", help="pin the revision from the fixed external corpus manifest")
    parser.add_argument("--revision", help="commit to check out (default: the source HEAD)")
    parser.add_argument("--out", help="artifact path (default: .aiworkhub/runtime/first_contact/<run id>.json)")
    parser.add_argument("--keep", action="store_true", help="keep the clean room after the run")
    parser.add_argument(
        "--launch-card",
        help="opt in: create and launch this aiworkhub_task_create card in the room (spends provider tokens)",
    )
    parser.add_argument("--runner", help="worker runner for --launch-card")
    parser.add_argument("--adapter-id", help="worker adapter for --launch-card")
    parser.add_argument("--model", help="optional model override for --launch-card")
    parser.add_argument(
        "--deadline-seconds",
        type=int,
        help=f"wall-clock stop of the measurement for --launch-card (default {DEFAULT_DEADLINE_SECONDS})",
    )
    parser.add_argument(
        "--replay",
        metavar="ARTIFACT.json",
        help="re-measure the corpus_id and repository_revision of a stored artifact and compare",
    )
    parser.add_argument(
        "--with-card",
        action="store_true",
        help="with --replay: also run the artifact's stored card (spends provider tokens)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
    except SystemExit as exc:  # argparse: bad arguments are exit 2, --help is 0
        return exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    user = ""
    with contextlib.suppress(Exception):
        user = getpass.getuser()
    base_scrub = _scrubber(
        [(AIWORKHUB_ROOT, "<aiworkhub>"), (Path.home(), "<home>"), (args.source, "<source>")], user
    )
    try:
        replay = _prepare_replay(args)  # every replay refusal comes before any source check
        plan = _plan(args, replay)
    except Refused as exc:
        print(f"refused: {base_scrub(str(exc))}", file=sys.stderr)
        return EXIT_REFUSED

    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
    run_dir = room_base() / run_id
    room = run_dir / "repo"
    out = Path(args.out) if args.out else room_base() / f"{run_id}.json"
    scrub = _scrubber(
        [
            (room, "<room>"),
            (run_dir, "<run>"),
            (room_base(), "<first_contact>"),
            (plan["source"], "<source>"),
            (args.source, "<source>"),
            (out.parent, "<out>"),
            (AIWORKHUB_ROOT, "<aiworkhub>"),
            (tempfile.gettempdir(), "<tmp>"),
            (Path.home(), "<home>"),
        ],
        user,
    )
    ctx: dict[str, Any] = {**plan, "room": room}
    table = STEPS
    if plan.get("launch"):
        table = STEPS + OUTCOME_STEPS
        ctx["outcome"] = _new_outcome(plan["launch"], run_id)
    steps: list[dict[str, Any]] = []
    refused: Refused | None = None
    try:
        with _scoped_temp(run_dir / "tmp"):
            try:
                steps = run_steps(ctx, table)
            except Refused as exc:
                refused = exc
            finally:
                # Cancel a live worker, then close the server, before the room goes.
                _close_outcome(ctx)
    except Refused as exc:  # NF-2026-03086: _scoped_temp refuses before its enter
        refused = exc
    finally:
        cleanup_error = "" if args.keep else remove_tree(run_dir)
    if refused is not None:
        print(f"refused: {scrub(str(refused))}", file=sys.stderr)
        return EXIT_REFUSED

    failed = [row["name"] for row in steps if row["state"] == "fail"]
    exit_code = EXIT_STEP_FAILED if failed or cleanup_error else EXIT_OK
    artifact = {
        "schema_id": SCHEMA_ID,
        "run_id": run_id,
        "os": {"system": platform.system(), "release": platform.release(), "machine": platform.machine()},
        "python_version": platform.python_version(),
        "aiworkhub_revision": _aiworkhub_revision(),
        "repository_url": plan["repository_url"],
        "repository_revision": ctx.get("repository_revision"),
        "corpus_id": plan["corpus_id"],
        "provider_tokens": 0,
        "network_used": False,
        "room": {
            "path": f"{ROOM_RELATIVE.as_posix()}/{run_id}/repo",
            "kept": bool(args.keep),
            "removed": not args.keep and not cleanup_error,
            "cleanup_error": cleanup_error,
        },
        "steps": steps,
        "summary": {state: sum(1 for row in steps if row["state"] == state) for state in STATES},
        "exit_code": exit_code,
    }
    if "outcome" in ctx:
        outcome = _outcome_artifact(ctx["outcome"])
        artifact["outcome"] = outcome
        artifact["provider_tokens"] = outcome["tokens"]
        artifact["network_used"] = True
    regressions: list[str] = []
    if replay is not None:
        artifact["replay"] = compare_replay(replay, artifact)
        regressions = artifact["replay"]["regressions"]
        if regressions:
            exit_code = EXIT_STEP_FAILED
            artifact["exit_code"] = exit_code
    text = json.dumps(_scrub_tree(artifact, scrub), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    for row in steps:
        reason = f" ({scrub(row['reason'])})" if row["reason"] else ""
        print(f"{row['name']}: {row['state']}{reason}")
    for line in regressions:
        print(f"regression: {scrub(line)}")
    if cleanup_error:
        print(f"room cleanup failed: {scrub(cleanup_error)}")
    print(f"artifact: {scrub(str(out))}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
