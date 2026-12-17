"""Infrastructure-blocked finalization: a matchable signature and its retry (NF-2026-02496).

A card that ends ``finalize_failed`` because the *infrastructure* failed -- a
``WinError 5``/permission refusal on runtime temp, a finalization neighbour run
that could not execute at all, a worker MCP connect timeout -- used to carry
nothing that said "blocked by NF-X", so the manager tracked those retries by
hand.  This module owns the three facts that close the loop:

* :func:`classify` -- whether one terminal outcome is such an operational
  block, and its ``signature_class`` plus a path/pid/hex-free ``signature``.
  Only ``finalize_failed`` qualifies (the operational retry rule
  ``core.retry_terminal_task`` applies; a test asserts the identity), only a
  message matching a named class qualifies, and a failure class the terminal
  classifier recorded as ``defect`` or ``credential`` never does.  A code or
  validation verdict therefore never gets ``infra_blocked``; provider 429/quota
  is NF-2026-02499's ``quota_wait`` and is refused here explicitly.
* :func:`record` -- the ``infra_blocked`` object written on the card:
  ``{signature_class, signature, measured_at, runtime_generation, request_id}``.
* :func:`retry_now_section` -- which blocked cards a resolved NeedFix naming
  their class (``fixes_signature``) now unblocks, given that the serving runtime
  contains every fix commit the NeedFix names, with the exact
  ``aiworkhub_agent_retry_finalization`` call.  Everything else is listed under
  ``awaiting_fix`` with the named reason it is not retryable yet.

Fail closed throughout: an unknown class is refused, a NeedFix naming no fix
commit is not "contained", an installed generation contains a fix only when
every ``src/aiworkhub`` file the fix changed is served with canonical HEAD's
bytes, and a dev checkout only when the fix is an ancestor of the commit the
process recorded at start.
"""

from __future__ import annotations

import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import runtime_generation

SCHEMA_ID = "aiworkhub.infra_blocked.v1"
SECTION_SCHEMA_ID = "aiworkhub.infra_blocked_retry.v1"
FINALIZE_FAILED = "finalize_failed"
RETRY_TOOL = "aiworkhub_agent_retry_finalization"

SIGNATURE_RUNTIME_TEMP_PERMISSION = "runtime_temp_permission"
SIGNATURE_NEIGHBOUR_TESTS_UNRUNNABLE = "neighbour_tests_unrunnable"
SIGNATURE_WORKER_MCP_CONNECT_TIMEOUT = "worker_mcp_connect_timeout"
SIGNATURE_CLASSES: frozenset[str] = frozenset(
    {
        SIGNATURE_RUNTIME_TEMP_PERMISSION,
        SIGNATURE_NEIGHBOUR_TESTS_UNRUNNABLE,
        SIGNATURE_WORKER_MCP_CONNECT_TIMEOUT,
    }
)
# Terminal-classifier verdicts that are never infrastructure: a finding about
# the work itself, or a lane that needs its owner (quota/credential).
_REFUSED_FAILURE_CLASSES = frozenset({"defect", "credential"})

MAX_ERROR_CHARS = 4000
MAX_SIGNATURE_CHARS = 240
MAX_LISTED = 50

_QUOTA_WORDS = r"quota|rate[ _-]?limit|too many requests|usage[ _-]limit"
_QUOTA_WORDS_RE = re.compile(rf"(?i){_QUOTA_WORDS}")
_QUOTA_RE = re.compile(rf"(?i)\b429\b|{_QUOTA_WORDS}")
_PERMISSION_RE = re.compile(
    r"(?i)\[?WinError\s*5\]?|PermissionError|access is denied|\[Errno\s*13\]|permission denied"
)
# A standalone temp token (``\Temp\``, ``/tmp/``, ``runtime_temp``, ``tmp_path``),
# never the letters inside "attempt" or "template".
_TEMP_RE = re.compile(r"(?i)(?<![a-z])te?mp(?![a-z])")
_MCP_CONNECT_TIMEOUT_RE = re.compile(
    r"(?i)\bmcp\b.{0,160}?connect\w*.{0,160}?(?:time[ _-]?out|timed[ _-]?out|deadline)"
)

_CODE_RE = re.compile(r"(?i)\b(WinError|Errno)\s*(\d+)")
_UUID_RE = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)
# A drive path may hold spaces and parentheses (``C:\Program Files (x86)\``):
# it runs until a quote, a newline, a character no Windows path holds, or a
# ``:<digit>`` line suffix -- never merely until whitespace.
_WINDOWS_PATH_RE = re.compile(r"(?<![\w])[A-Za-z]:[\\/](?:(?!:\d)[^'\"\r\n<>|])*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s'\"<>|,;)]+")
_POSIX_PATH_RE = re.compile(r"(?<![\w:<>.])/[^\s'\"<>|,;)]+")
_HEX_RE = re.compile(r"(?i)\b[0-9a-f]{8,}\b")
_NUMBER_RE = re.compile(r"(?<!#)\b\d+\b")
_SPACE_RE = re.compile(r"\s+")


def _neighbour_prefixes() -> tuple[str, tuple[str, ...]]:
    """(unrunnable prefix, test-verdict prefixes) from their owner.

    Lazy: ``task_store`` imports this module, and the owner of the prefixes
    sits above it in the import graph.
    """

    from .accept_neighbour_tests import (
        FINALIZATION_FAILURE_PREFIX,
        FINALIZATION_UNRUNNABLE_PREFIX,
        NEIGHBOUR_FAILURE_PREFIX,
    )

    return FINALIZATION_UNRUNNABLE_PREFIX, (
        FINALIZATION_FAILURE_PREFIX,
        NEIGHBOUR_FAILURE_PREFIX,
    )


def _strip_paths(value: str) -> str:
    value = _UNC_PATH_RE.sub("<path>", value)
    value = _WINDOWS_PATH_RE.sub("<path>", value)
    return _POSIX_PATH_RE.sub("<path>", value)


def normalize_signature(text: str) -> str:
    """``text`` with paths, uuids, secrets, long hex runs and numbers replaced.

    ``WinError``/``Errno`` codes survive: they are what tells one refusal
    from another.  Two messages that differ only in a temp path, a pid or a
    request id normalize to the same signature.  Token-shaped secrets
    (``Bearer ...``, long mixed-class tokens) are redacted by the repository's
    validation-diagnostic redactor before anything is surfaced: the signature
    rides task_health and callback-wait replies.
    """

    # Lazy: worker_workspace sits far above this module in the import graph.
    from .worker_workspace import _redact_validation_secrets

    value = str(text or "")[:MAX_ERROR_CHARS].replace("#", " ")
    value = _CODE_RE.sub(lambda m: f"{m.group(1)}#{m.group(2)}", value)
    # Paths first: a redaction marker inside a path would cut the path short.
    # So would the <id> marker, so uuids are replaced after paths as well.
    value = _strip_paths(value)
    value = _UUID_RE.sub("<id>", value)
    value = _redact_validation_secrets(value)
    value = _HEX_RE.sub("<hex>", value)
    value = _NUMBER_RE.sub("<n>", value)
    value = value.replace("#", " ")
    value = _SPACE_RE.sub(" ", value).strip()
    return value[:MAX_SIGNATURE_CHARS]


def signature_class_of(error: str) -> str:
    """The named operational class ``error`` belongs to, else ``""``.

    A neighbour TEST VERDICT is never infrastructure, whatever its text
    mentions, and neither is provider quota (NF-2026-02499's ``quota_wait``).
    """

    text = str(error or "")[:MAX_ERROR_CHARS]
    if not text.strip():
        return ""
    unrunnable_prefix, verdict_prefixes = _neighbour_prefixes()
    # Same containment rule as the unrunnable check below, and checked FIRST:
    # a test verdict wrapped by a caller's prefix is still a verdict.
    if any(prefix in text for prefix in verdict_prefixes):
        return ""
    # A 429 inside a path is a path; the quota WORDS refuse wherever they stand,
    # so a path that runs to the end of the line can never hide them.
    if _QUOTA_RE.search(_strip_paths(text)) or _QUOTA_WORDS_RE.search(text):
        return ""
    if unrunnable_prefix in text:
        return SIGNATURE_NEIGHBOUR_TESTS_UNRUNNABLE
    if _PERMISSION_RE.search(text) and _TEMP_RE.search(text):
        return SIGNATURE_RUNTIME_TEMP_PERMISSION
    if _MCP_CONNECT_TIMEOUT_RE.search(text):
        return SIGNATURE_WORKER_MCP_CONNECT_TIMEOUT
    return ""


def classify(
    terminal_substatus: str, error: str, *, failure_class: str = ""
) -> dict[str, str] | None:
    """``{signature_class, signature}`` for an infrastructure block, else ``None``."""

    if str(terminal_substatus or "").strip() != FINALIZE_FAILED:
        return None
    if str(failure_class or "").strip() in _REFUSED_FAILURE_CLASSES:
        return None
    signature_class = signature_class_of(error)
    if not signature_class:
        return None
    return {
        "signature_class": signature_class,
        "signature": f"{signature_class}:{normalize_signature(error)}"[:MAX_SIGNATURE_CHARS],
    }


def record(
    terminal_substatus: str,
    evidence: Mapping[str, Any] | None,
    *,
    request_id: str = "",
    now: str = "",
    generation: str | None = None,
) -> dict[str, Any] | None:
    """The card's ``infra_blocked`` object for one terminal outcome, else ``None``."""

    payload = evidence if isinstance(evidence, Mapping) else {}
    error = str(payload.get("error") or payload.get("reason") or "")
    classified = classify(
        terminal_substatus, error, failure_class=str(payload.get("failure_class") or "")
    )
    if classified is None:
        return None
    if generation is None:
        generation = runtime_generation.own_generation() or ""
    return {
        "schema_id": SCHEMA_ID,
        **classified,
        "measured_at": now or datetime.now(timezone.utc).isoformat(),
        "runtime_generation": generation,
        "request_id": str(request_id or "")[:120],
    }


def validate_fixes_signature(value: str) -> str:
    """A NeedFix ``fixes_signature``: one named class, or ``""`` to clear it."""

    text = str(value or "").strip()
    if text and text not in SIGNATURE_CLASSES:
        raise ValueError(
            f"fixes_signature_unknown:{text[:60]}; valid: {sorted(SIGNATURE_CLASSES)}"
        )
    return text


ContainsCommit = Callable[[str], "tuple[bool, str]"]

# Repository paths an installed generation serves, as
# ``<generation>/runtime/aiworkhub/<relative>``; every other path a fix touches
# need only be an ancestor of canonical HEAD.
SERVING_SOURCE_PREFIX = "src/aiworkhub/"
MAX_FIX_PATHS = 512
_MAX_MEMO = 256
_GIT_TIMEOUT_SECONDS = 30
# Startup budget: the server records its HEAD inside the client's connect window.
_GIT_STARTUP_TIMEOUT_SECONDS = 5
_FULL_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_UNSET: Any = object()


def _git(
    root: Path, args: list[str], *, stdin: bytes | None = None, timeout: float = _GIT_TIMEOUT_SECONDS
) -> "subprocess.CompletedProcess[bytes] | None":
    """One bounded argv git call in ``root``; ``None`` on any launch error or timeout."""

    options: dict[str, Any] = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            cwd=str(root),
            capture_output=True,
            timeout=timeout,
            check=False,
            **options,
        )
    except Exception:  # noqa: BLE001 -- no answer is no proof
        return None


def read_checkout_head(checkout: str | Path, *, timeout: float = _GIT_TIMEOUT_SECONDS) -> str | None:
    """The full HEAD commit sha of the git checkout at ``checkout``; ``None`` on any doubt."""

    result = _git(
        Path(checkout), ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], timeout=timeout
    )
    if result is None or result.returncode != 0:
        return None
    text = result.stdout.decode("ascii", "replace").strip().lower()
    return text if _FULL_SHA_RE.match(text) else None


def _module_checkout() -> Path:
    """The checkout this module's source sits in (``<checkout>/src/aiworkhub/``)."""

    return Path(__file__).resolve().parents[2]


def _capture_serving_head() -> str | None:
    if runtime_generation.own_generation(__file__) is not None:
        return None
    return read_checkout_head(_module_checkout(), timeout=_GIT_STARTUP_TIMEOUT_SECONDS)


# The commit a dev-checkout process serves: its code was imported at start, so a
# commit landing later is in HEAD but not in this process.  Never captured at
# import (importing this module launches no process -- read-only tools import
# it); ``server.main`` captures it once at server start through
# :func:`capture_serving_head`.  ``None`` (not captured, installed generation,
# not a checkout, any git error) means unknown, which never contains a fix.
SERVING_CHECKOUT_HEAD: str | None = None
_SERVING_HEAD_CAPTURE_ATTEMPTED = False


def capture_serving_head() -> str | None:
    """Record :data:`SERVING_CHECKOUT_HEAD` once (first call only) and return it."""

    global SERVING_CHECKOUT_HEAD, _SERVING_HEAD_CAPTURE_ATTEMPTED
    if SERVING_CHECKOUT_HEAD is None and not _SERVING_HEAD_CAPTURE_ATTEMPTED:
        _SERVING_HEAD_CAPTURE_ATTEMPTED = True
        SERVING_CHECKOUT_HEAD = _capture_serving_head()
    return SERVING_CHECKOUT_HEAD


def _memoized(decide: ContainsCommit) -> ContainsCommit:
    """``decide`` answered once per sha for the predicate's lifetime (bounded)."""

    memo: dict[str, tuple[bool, str]] = {}

    def _contains(sha: str) -> tuple[bool, str]:
        key = str(sha or "").strip().lower()
        if key not in memo:
            if len(memo) >= _MAX_MEMO:
                memo.clear()
            memo[key] = decide(key)
        return memo[key]

    return _contains


def _fix_paths(repo_root: Path, fix: str) -> list[str] | None:
    """Every path the fix commit changed (root and merge commits included)."""

    result = _git(
        repo_root,
        ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-m", "-z", f"{fix}^{{commit}}"],
    )
    if result is None or result.returncode != 0:
        return None
    try:
        names = [raw.decode("utf-8") for raw in result.stdout.split(b"\0") if raw]
    except UnicodeDecodeError:
        return None
    return list(dict.fromkeys(names))


def _head_blobs(repo_root: Path, paths: list[str]) -> dict[str, bytes | None] | str:
    """``{path: blob bytes at HEAD, None when HEAD holds no such path}``; a reason on doubt.

    ONE ``git cat-file --batch`` for the whole path set.
    """

    request = "".join(f"HEAD:{path}\n" for path in paths).encode("utf-8")
    result = _git(repo_root, ["cat-file", "--batch"], stdin=request)
    if result is None or result.returncode != 0:
        return "head_blobs_unreadable"
    out = result.stdout
    offset = 0
    blobs: dict[str, bytes | None] = {}
    for path in paths:
        end = out.find(b"\n", offset)
        if end < 0:
            return "head_blobs_unreadable"
        line = out[offset:end]
        offset = end + 1
        header = line.split(b" ")
        if len(header) == 3 and header[1] == b"blob" and header[2].isdigit():
            stop = offset + int(header[2])
            if len(out) < stop + 1:
                return "head_blobs_unreadable"
            blobs[path] = out[offset:stop]
            offset = stop + 1
        elif line.endswith(b" missing"):
            blobs[path] = None
        else:
            # A tree, a submodule commit, or output this parser does not know.
            return f"head_object_not_blob:{path}"
    return blobs


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _installed_contains(repo_root: Path, serving_dir: Path) -> ContainsCommit:
    """Containment for an installed generation, decided by content.

    The fix commit must be an ancestor of canonical HEAD, and every file it
    changed under ``src/aiworkhub/`` must be served by this generation with the
    bytes HEAD holds (CRLF normalized).  A path the fix deleted, or HEAD no
    longer holds, has no blob to match and so is never contained.
    """

    from . import needfix_store

    def _decide(sha: str) -> tuple[bool, str]:
        if not needfix_store.commit_reachable_from_head(repo_root, sha):
            return False, "fix_commit_not_in_head"
        paths = _fix_paths(repo_root, sha)
        if paths is None:
            return False, "fix_commit_paths_unreadable"
        served = [path for path in paths if path.startswith(SERVING_SOURCE_PREFIX)]
        if len(served) > MAX_FIX_PATHS:
            return False, f"fix_commit_paths_exceed:{MAX_FIX_PATHS}"
        if not served:
            return True, ""
        blobs = _head_blobs(repo_root, served)
        if isinstance(blobs, str):
            return False, blobs
        for path in served:
            expected = blobs.get(path)
            if expected is None:
                return False, f"head_blob_missing:{path}"
            target = serving_dir.joinpath(*path[len(SERVING_SOURCE_PREFIX):].split("/"))
            try:
                actual = target.read_bytes()
            except FileNotFoundError:
                return False, f"serving_file_missing:{path}"
            except OSError:
                return False, f"serving_file_unreadable:{path}"
            if _lf(actual) != _lf(expected):
                return False, f"serving_file_differs:{path}"
        return True, ""

    return _memoized(_decide)


def _checkout_contains(checkout: Path, serving_head: object) -> ContainsCommit:
    """Containment for a dev checkout: an ancestor of the commit this process serves."""

    from . import needfix_store

    def _decide(sha: str) -> tuple[bool, str]:
        if not isinstance(serving_head, str) or not _FULL_SHA_RE.match(serving_head):
            return False, "serving_checkout_head_unknown"
        if needfix_store.commit_reachable_from_head(checkout, sha, tip=serving_head):
            return True, ""
        return False, "fix_commit_not_in_serving_checkout"

    return _memoized(_decide)


def serving_runtime_contains(
    repo_root: str | Path,
    *,
    own_path: str | Path | None = None,
    serving_head: object = _UNSET,
    checkout: str | Path | None = None,
) -> tuple[str, ContainsCommit]:
    """(serving generation, predicate) deciding whether the serving code has a commit.

    An installed generation (``own_path`` defaults to this module) contains a
    fix when the fix is in ``repo_root``'s HEAD and every ``src/aiworkhub``
    file it changed is served with HEAD's bytes.  A dev checkout contains a fix
    when it is an ancestor of the commit recorded at start
    (:data:`SERVING_CHECKOUT_HEAD`) in the checkout this module runs from --
    never of the managed repository's HEAD now.
    """

    root = runtime_generation._generation_root(own_path if own_path is not None else __file__)
    if root is not None:
        generation, storage_runtime = root
        serving_dir = storage_runtime / "generations" / generation / "runtime" / "aiworkhub"
        return generation, _installed_contains(Path(repo_root), serving_dir)
    head = SERVING_CHECKOUT_HEAD if serving_head is _UNSET else serving_head
    checkout_root = Path(checkout) if checkout is not None else _module_checkout()
    return "", _checkout_contains(checkout_root, head)


def retry_call(task_id: str, request_id: str) -> dict[str, Any]:
    """The exact retry call for one infra-blocked card."""

    return {
        "tool": RETRY_TOOL,
        "arguments": {"request_id": request_id, "task_id": task_id},
        "call": f'{RETRY_TOOL}(request_id="{request_id}", task_id="{task_id}")',
    }


def _blocked_entry(card: Mapping[str, Any]) -> dict[str, str] | None:
    """The current infra-blocked episode of one card, else ``None``."""

    if str(card.get("status") or "") != "blocked":
        return None
    substatus = str(card.get("terminal_substatus") or card.get("worker_status") or "")
    if substatus != FINALIZE_FAILED:
        return None
    blocked = card.get("infra_blocked")
    if not isinstance(blocked, Mapping):
        return None
    request_id = str(blocked.get("request_id") or "")
    signature_class = str(blocked.get("signature_class") or "")
    # Only the CURRENT episode: a retried card keeps its old record until a
    # new terminal outcome replaces it, and that record must not resurface.
    if not request_id or request_id != str(card.get("launch_request_id") or ""):
        return None
    if signature_class not in SIGNATURE_CLASSES:
        return None
    return {
        "task_id": str(card.get("task_id") or ""),
        "request_id": request_id,
        "signature_class": signature_class,
        "signature": str(blocked.get("signature") or ""),
        "measured_at": str(blocked.get("measured_at") or ""),
        "runtime_generation": str(blocked.get("runtime_generation") or ""),
    }


def retry_now_section(
    cards: Iterable[Mapping[str, Any]],
    needfixes: Iterable[Mapping[str, Any]],
    *,
    contains_commit: ContainsCommit,
    serving_generation: str = "",
) -> dict[str, Any]:
    """``retry_now`` / ``awaiting_fix`` for infra-blocked cards.

    ``needfixes`` are NeedFix rows (``id``, ``status``, ``fixes_signature``,
    ``evidence_refs``); only ``resolved`` rows count.  A card is listed under
    ``retry_now`` when one such row names its class and ``contains_commit``
    accepts every fix commit that row names; a row naming no commit is never
    contained.
    """

    from . import needfix_store

    fixes: dict[str, list[Mapping[str, Any]]] = {}
    for row in needfixes:
        if str(row.get("status") or "") != "resolved":
            continue
        named = str(row.get("fixes_signature") or "")
        if named in SIGNATURE_CLASSES:
            fixes.setdefault(named, []).append(row)
    verdicts: dict[str, tuple[bool, str, list[str]]] = {}

    def _verdict(row: Mapping[str, Any]) -> tuple[bool, str, list[str]]:
        needfix_id = str(row.get("id") or "")
        if needfix_id not in verdicts:
            shas = needfix_store.fix_commit_shas(row.get("evidence_refs") or [])
            if not shas:
                verdicts[needfix_id] = (False, "fix_commit_unnamed", shas)
            else:
                reason = ""
                for sha in shas:
                    ok, why = contains_commit(sha)
                    if not ok:
                        reason = f"{why or 'fix_commit_not_contained'}:{sha[:12]}"
                        break
                verdicts[needfix_id] = (not reason, reason, shas)
        return verdicts[needfix_id]

    retry_now: list[dict[str, Any]] = []
    awaiting: list[dict[str, Any]] = []
    truncated = False
    for card in cards:
        entry = _blocked_entry(card)
        if entry is None:
            continue
        if len(retry_now) + len(awaiting) >= MAX_LISTED:
            truncated = True
            break
        reason = "no_resolved_needfix_names_signature"
        listed = False
        for row in fixes.get(entry["signature_class"], []):
            ok, why, shas = _verdict(row)
            if ok:
                retry_now.append(
                    {
                        **entry,
                        "needfix_id": str(row.get("id") or ""),
                        "fix_commits": shas,
                        "serving_generation": serving_generation,
                        **retry_call(entry["task_id"], entry["request_id"]),
                    }
                )
                listed = True
                break
            reason = f"{why}:{row.get('id') or ''}"
        if not listed:
            awaiting.append({**entry, "reason": reason})
    return {
        "schema_id": SECTION_SCHEMA_ID,
        "serving_generation": serving_generation,
        "retry_now": retry_now,
        "awaiting_fix": awaiting,
        "truncated": truncated,
    }


def retry_now_for(
    repo_root: str | Path,
    *,
    contains_commit: ContainsCommit | None = None,
    serving_generation: str | None = None,
) -> dict[str, Any]:
    """Infra-blocked cards of ``repo_root`` a live, resolved NeedFix now unblocks.

    Reads the bounded ``finalize_failed`` cards carrying ``infra_blocked`` and
    the resolved NeedFix rows naming a ``fixes_signature``; the NeedFix store
    is not even opened while no card is blocked.  ``contains_commit`` defaults
    to the serving runtime's own answer (:func:`serving_runtime_contains`).
    """

    from . import needfix_store, task_store

    cards = task_store.list_infra_blocked_cards(repo_root)
    if not cards:
        # Nothing blocked: no NeedFix read and no runtime probe (no process).
        return retry_now_section(
            [], [], contains_commit=lambda _sha: (False, ""), serving_generation=""
        )
    fixes = needfix_store.list_fix_signature_rows(repo_root)
    if contains_commit is None:
        measured_generation, contains_commit = serving_runtime_contains(repo_root)
        if serving_generation is None:
            serving_generation = measured_generation
    return retry_now_section(
        cards,
        fixes,
        contains_commit=contains_commit,
        serving_generation=serving_generation or "",
    )
