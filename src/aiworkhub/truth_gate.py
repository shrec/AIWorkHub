"""Truth gate: the hub's own reported state checked against the canonical task store.

Several hub surfaces report state that can contradict the canonical store (the
workforce catalog's per-worker observation count, the in-flight accept jobs the
brief lists, blocked reviewer cards), and nothing compared them. :func:`run`
evaluates a fixed list of invariants and returns
``{checked_at, digest, drifts: [{invariant, count, sample_ids}], errors, ...}``.

Each drifting invariant files one NeedFix titled ``truth_gate:<invariant>``
with a fixed description and scope, so a repeat deduplicates onto the same row;
an invariant evaluated clean resolves it through
``needfix_store.resolve_cleared_signal``, as the janitor does. An invariant
that cannot be evaluated is listed under ``errors`` and neither files nor
resolves: unknown is never clean.

The gate never mutates cards, accept jobs or workforce rows: it reads them
through read-only connections and writes only NeedFix rows and its own cache
file under ``.aiworkhub/runtime/truth_gate/``.

Incremental: the result is cached keyed by a digest of every input it read (the
store's max rowid, max updated_at and row count, the pending accept-job listing
with each job's liveness and age class, and each workforce row's worker id,
adapter and observed count). An unchanged digest reuses the
cached result. A digest that cannot be computed, or a missing, oversized or
corrupt cache file, means a full run; a run with an errored invariant is never
cached, so an error is re-checked next time.

:func:`schedule` is the bootstrap hook: it reports the last cached summary and
runs the gate on a worker thread the caller never
waits for.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import compact_rehydrate, needfix_store, task_store
from .platform_io import atomic_replace
from .sqlite_readonly import connect_readonly
from .tool_guard_hook import TASK_QUEUE_DB_PARTS

SCHEMA_ID = "aiworkhub.truth_gate.v1"
CACHE_DIR = Path(".aiworkhub") / "runtime" / "truth_gate"
CACHE_FILE = "last.json"
MAX_CACHE_BYTES = 256 * 1024
STALE_ACCEPT_JOB_SECONDS = 60 * 60
MAX_SAMPLE_IDS = 10
MAX_SCAN_ROWS = 50_000
SQL_IN_CHUNK = 500
MAX_REASON_CHARS = 200
NEEDFIX_SCOPE = "truth_gate"
NEEDFIX_TITLE_PREFIX = "truth_gate:"

WORKFORCE_ATTRIBUTION = "workforce_attribution"
STALE_ACCEPT_JOBS = "stale_accept_jobs"
ORPHAN_REVIEWER_CARDS = "orphan_reviewer_cards"
# Fixed per invariant: the NeedFix dedupe key is (title, description, scope),
# so counts and sample ids travel in the evidence, never in the description.
INVARIANTS: dict[str, str] = {
    WORKFORCE_ATTRIBUTION: (
        "The workforce catalog reports observed=0 for workers whose runner has "
        "accepted (finished) cards in the canonical task store."
    ),
    STALE_ACCEPT_JOBS: (
        "Accept jobs are listed in flight with no live runner and were started "
        "more than an hour ago."
    ),
    ORPHAN_REVIEWER_CARDS: (
        "Blocked quality_review cards whose subject card is already terminal "
        "will never be needed again."
    ),
}
# Canonical statuses (task_store.canonical_status) after which a card never runs again.
TERMINAL_STATUSES = ("finished", "archived", "superseded")

# Canonical status as SQL, owned by task_store (the CASE list_tasks filters on).
_STATUS_SQL = task_store._CANONICAL_STATUS_CASE_SQL
_TOPIC_SQL = (
    "COALESCE(NULLIF(topic, ''), "
    "CASE WHEN json_valid(card_json) THEN json_extract(card_json, '$.topic') END, '')"
)
# The reviewer's subject, at either card path task_store's active derivation reads.
_SUBJECT_SQL = (
    "CASE WHEN json_valid(card_json) THEN COALESCE("
    "NULLIF(json_extract(card_json, '$.quality_review.target_task_id'), ''), "
    "NULLIF(json_extract(card_json, "
    "'$.terminal_review.evidence.quality_review.target_task_id'), '')) END"
)


class TruthGateInputError(RuntimeError):
    """An input the gate needs is missing, unreadable or larger than its bound."""


def _reason(exc: BaseException) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return text[:MAX_REASON_CHARS]


def _db_path(root: Path) -> Path:
    return root.joinpath(*TASK_QUEUE_DB_PARTS)


def _connect(root: Path) -> Any:
    path = _db_path(root)
    if not path.is_file():
        raise TruthGateInputError("task_database_missing")
    con = connect_readonly(path, timeout=5)
    con.execute("PRAGMA query_only=ON")
    return con


# --- digest inputs ---------------------------------------------------------


def _store_marker(root: Path) -> list[Any]:
    """The store's max rowid, max updated_at and row count: any write moves one."""

    with closing(_connect(root)) as con:
        row = con.execute("SELECT MAX(rowid), MAX(updated_at), COUNT(*) FROM tasks").fetchone()
    return [row[0], row[1], row[2]]


def _job_age_seconds(record: object, now: datetime) -> float | None:
    """Seconds since the job's ``started_at``; ``None`` when it is absent or unparseable."""

    raw = record.get("started_at") if isinstance(record, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        started = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return (now - started).total_seconds()


def _accept_job_rows(root: Path, now: datetime) -> list[list[Any]]:
    """``[job_id, live, stale]`` per pending accept job, via the brief's own walk.

    Stale means no live runner and older than ``STALE_ACCEPT_JOB_SECONDS``; a
    job with no live runner whose age is unknown (unreadable record, missing or
    unparseable ``started_at``) is stale too: unknown is never fresh.
    """

    rows: list[list[Any]] = []
    for directory, record, live in compact_rehydrate.pending_accept_jobs(root):
        job_id = directory.name
        if isinstance(record, dict):
            job_id = str(record.get("accept_job_id") or directory.name)
        if live:
            stale = False
        else:
            age = _job_age_seconds(record, now)
            stale = age is None or age > STALE_ACCEPT_JOB_SECONDS
        rows.append([job_id, bool(live), bool(stale)])
    return rows


def _workforce_key(workers: Iterable[Mapping[str, Any]]) -> list[list[Any]]:
    """The workforce fields the attribution invariant reads, in a stable order.

    Only ``(worker_id, adapter_id, observed)`` is keyed: catalog rows also carry
    time-derived fields that would make every digest unique and the cache useless.
    """

    key = [
        [str(row.get("worker_id") or ""), str(row.get("adapter_id") or ""), _observed_count(row)]
        for row in workers
        if isinstance(row, Mapping)
    ]
    return sorted(key, key=lambda item: json.dumps(item, sort_keys=True, default=str))


def _digest(
    store_marker: list[Any], job_rows: list[list[Any]], workers: Iterable[Mapping[str, Any]]
) -> str:
    payload = {
        "schema_id": SCHEMA_ID,
        "store": store_marker,
        "accept_jobs": job_rows,
        "workforce": _workforce_key(workers),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# --- invariants --------------------------------------------------------------


def _chunks(values: Iterable[str]) -> Iterable[list[str]]:
    ordered = sorted(set(values))
    for start in range(0, len(ordered), SQL_IN_CHUNK):
        yield ordered[start : start + SQL_IN_CHUNK]


def _bounded(rows: list[Any], what: str) -> list[Any]:
    if len(rows) >= MAX_SCAN_ROWS:
        raise TruthGateInputError(f"{what}_scan_limit_reached:{MAX_SCAN_ROWS}")
    return rows


def _workforce_rows(root: Path) -> list[Mapping[str, Any]]:
    """The worker rows the manager's workforce catalog tool publishes."""

    from . import workforce_catalog  # local import: heavy, and only a full run needs it

    workers = workforce_catalog.build_routing_catalog(root).get("workers")
    if not isinstance(workers, list):
        raise TruthGateInputError("workforce_catalog_workers_missing")
    return workers


def _inputs(root: Path, now: datetime) -> dict[str, Any]:
    """Every input an invariant reads, each read once, and the digest that keys them all.

    An unreadable input keeps ``None`` with its named reason and leaves the
    digest empty, so the run fails closed to a full, uncached evaluation.
    """

    inputs: dict[str, Any] = {
        "job_rows": None,
        "job_error": "",
        "workers": None,
        "workers_error": "",
        "digest": "",
    }
    try:
        inputs["job_rows"] = _accept_job_rows(root, now)
    except Exception as exc:  # noqa: BLE001 - unknown input: full run, invariant errored
        inputs["job_error"] = _reason(exc)
    try:
        inputs["workers"] = _workforce_rows(root)
    except Exception as exc:  # noqa: BLE001 - unknown input: full run, invariant errored
        inputs["workers_error"] = _reason(exc)
    if inputs["job_rows"] is not None and inputs["workers"] is not None:
        try:
            inputs["digest"] = _digest(_store_marker(root), inputs["job_rows"], inputs["workers"])
        except Exception:  # noqa: BLE001 - an unknown digest fails closed to a full run
            inputs["digest"] = ""
    return inputs


def _observed_count(row: Mapping[str, Any]) -> int:
    """The row's attributed outcome count; a row that carries none reports zero."""

    outcomes = row.get("outcomes")
    value = (
        outcomes.get("sample_count")
        if isinstance(outcomes, Mapping) and "sample_count" in outcomes
        else row.get("sample_count", 0)
    )
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _workforce_attribution(con: Any, rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Worker ids reported observed=0 whose runner has finished cards in the store."""

    from . import workforce_catalog  # the owner of the worker -> runner identity

    by_runner: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or _observed_count(row) != 0:
            continue
        worker_id = str(row.get("worker_id") or "").strip()
        if not worker_id:
            continue
        runner = workforce_catalog.execution_runner(worker_id, str(row.get("adapter_id") or ""))
        by_runner.setdefault(runner, []).append(worker_id)
    accepted: set[str] = set()
    for chunk in _chunks(by_runner):
        marks = ",".join("?" * len(chunk))
        accepted.update(
            str(found[0])
            for found in con.execute(
                f"SELECT DISTINCT runner FROM tasks WHERE runner IN ({marks}) "
                f"AND ({_STATUS_SQL}) = 'finished'",
                chunk,
            )
        )
    return sorted(worker for runner in accepted for worker in by_runner[runner])


def _orphan_reviewer_cards(con: Any) -> list[str]:
    """Blocked quality_review card ids whose subject card is terminal.

    A blocked reviewer naming no subject at all is counted too: nothing can
    ever need it, and dropping it silently would undercount the drift.
    """

    reviewers = _bounded(
        con.execute(
            f"SELECT task_id, {_SUBJECT_SQL} FROM tasks "
            f"WHERE {_TOPIC_SQL} = 'quality_review' AND ({_STATUS_SQL}) = 'blocked' LIMIT ?",
            (MAX_SCAN_ROWS,),
        ).fetchall(),
        "quality_review",
    )
    subject_of = {str(task_id): str(subject or "").strip() for task_id, subject in reviewers}
    terminal: set[str] = {""}  # no subject: never needed again
    for chunk in _chunks(subject for subject in subject_of.values() if subject):
        marks = ",".join("?" * len(chunk))
        terminal.update(
            str(found[0])
            for found in con.execute(
                f"SELECT task_id, ({_STATUS_SQL}) AS canonical FROM tasks "
                f"WHERE task_id IN ({marks})",
                chunk,
            )
            if str(found[1]) in TERMINAL_STATUSES
        )
    return sorted(task_id for task_id, subject in subject_of.items() if subject in terminal)


def _evaluate(
    root: Path,
    job_rows: list[list[Any]] | None,
    job_error: str,
    workers: list[Mapping[str, Any]] | None,
    workers_error: str,
) -> tuple[dict[str, list[str]], list[dict[str, str]]]:
    """Every invariant's offending ids, or its named error: never both, never neither.

    ``job_rows`` and ``workers`` are the rows the digest was computed from
    (``None`` with the named reason when unreadable), so evaluation and cache
    key always see the same inputs.
    """

    findings: dict[str, list[str]] = {}
    errors: list[dict[str, str]] = []
    if job_rows is None:
        errors.append({"invariant": STALE_ACCEPT_JOBS, "reason": job_error})
    else:
        findings[STALE_ACCEPT_JOBS] = sorted(str(row[0]) for row in job_rows if row[2])
    store_invariants: list[tuple[str, Any]] = [(ORPHAN_REVIEWER_CARDS, _orphan_reviewer_cards)]
    if workers is None:  # an unreadable catalog is named, never clean
        errors.append({"invariant": WORKFORCE_ATTRIBUTION, "reason": workers_error})
    else:
        store_invariants.append(
            (WORKFORCE_ATTRIBUTION, lambda con: _workforce_attribution(con, workers))
        )
    try:
        with closing(_connect(root)) as con:
            for invariant, evaluate in store_invariants:
                try:
                    findings[invariant] = evaluate(con)
                except Exception as exc:  # noqa: BLE001 - each invariant fails on its own
                    errors.append({"invariant": invariant, "reason": _reason(exc)})
    except Exception as exc:  # noqa: BLE001 - an unreadable store blocks its invariants
        named = {error["invariant"] for error in errors}
        errors.extend(
            {"invariant": invariant, "reason": _reason(exc)}
            for invariant, _evaluate_one in store_invariants
            if invariant not in findings and invariant not in named
        )
    return findings, errors


def _file_or_resolve(
    root: Path, findings: dict[str, list[str]], digest: str
) -> tuple[list[dict[str, Any]], dict[str, str], list[str], list[dict[str, str]]]:
    drifts: list[dict[str, Any]] = []
    filed: dict[str, str] = {}
    resolved: list[str] = []
    errors: list[dict[str, str]] = []
    for invariant, description in INVARIANTS.items():  # fixed order
        ids = findings.get(invariant)
        if ids is None:
            continue  # not evaluated: neither filed nor resolved
        title = NEEDFIX_TITLE_PREFIX + invariant
        try:
            if ids:
                sample = ids[:MAX_SAMPLE_IDS]
                drifts.append({"invariant": invariant, "count": len(ids), "sample_ids": sample})
                row = needfix_store.add_needfix(
                    root,
                    title=title,
                    description=description,
                    scope=NEEDFIX_SCOPE,
                    evidence={"count": len(ids), "sample_ids": sample, "digest": digest[:16]},
                )
                filed[invariant] = str(row.get("id") or "")
            else:
                resolved.extend(
                    needfix_store.resolve_cleared_signal(
                        root,
                        title=title,
                        description=description,
                        scope=NEEDFIX_SCOPE,
                        evidence={"count": 0, "digest": digest[:16]},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - a NeedFix write that failed is named
            errors.append({"invariant": invariant, "reason": "needfix_failed:" + _reason(exc)})
    return drifts, filed, resolved, errors


# --- cache -----------------------------------------------------------------


def _cache_path(root: Path) -> Path:
    return root / CACHE_DIR / CACHE_FILE


def _read_cache(root: Path) -> dict[str, Any] | None:
    """The last cached run, or ``None`` when it is absent, oversized or unusable."""

    path = _cache_path(root)
    try:
        if path.stat().st_size > MAX_CACHE_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema_id") != SCHEMA_ID
        or not isinstance(data.get("digest"), str)
        or not isinstance(data.get("result"), dict)
        or not isinstance(data["result"].get("drifts"), list)
    ):
        return None
    return data


def _write_cache(root: Path, payload: dict[str, Any]) -> None:
    """Replace the single cache file atomically (temp file in the same directory)."""

    path = _cache_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{CACHE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        atomic_replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _stats(cache: dict[str, Any] | None) -> dict[str, int]:
    raw = cache.get("stats") if cache else None
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, int] = {}
    for key in ("hits", "full_runs"):
        try:
            out[key] = max(0, int(raw.get(key, 0)))
        except (TypeError, ValueError):
            out[key] = 0
    return out


# --- entry points ------------------------------------------------------------


def run(repo: str | Path) -> dict[str, Any]:
    """Evaluate every invariant for ``repo``, or reuse the result its digest keys.

    Returns ``{schema_id, checked_at, digest, drifts, errors, needfix_ids,
    resolved_needfix_ids, cache}`` with ``cache`` ``hit`` or ``miss``.
    """

    root = Path(repo).resolve()
    now = datetime.now(timezone.utc)
    inputs = _inputs(root, now)
    digest = inputs["digest"]
    cache = _read_cache(root)
    stats = _stats(cache)
    if digest and cache is not None and cache["digest"] == digest:
        stats["hits"] += 1
        result = dict(cache["result"])
        try:
            _write_cache(root, {**cache, "stats": stats})
        except OSError as exc:
            result["cache_write_error"] = _reason(exc)
        result["cache"] = "hit"
        result["cache_stats"] = stats
        return result
    findings, errors = _evaluate(
        root, inputs["job_rows"], inputs["job_error"], inputs["workers"], inputs["workers_error"]
    )
    drifts, filed, resolved, filing_errors = _file_or_resolve(root, findings, digest)
    result = {
        "schema_id": SCHEMA_ID,
        "checked_at": now.isoformat(),
        "digest": digest,
        "drifts": drifts,
        "errors": errors + filing_errors,
        "needfix_ids": filed,
        "resolved_needfix_ids": resolved,
    }
    stats["full_runs"] += 1
    reply: dict[str, Any] = {**result, "cache": "miss", "cache_stats": stats}
    if digest and not result["errors"]:
        try:
            _write_cache(
                root, {"schema_id": SCHEMA_ID, "digest": digest, "result": result, "stats": stats}
            )
        except OSError as exc:
            reply["cache_write_error"] = _reason(exc)
    return reply


_GATE_LOCK = threading.Lock()
_GATE_WORKERS: dict[str, threading.Thread] = {}
_LAST_ERRORS: dict[str, str] = {}
# A per-process bound on concurrent gate runs, derived from the host's cores.
_GATE_WORKER_LIMIT = max(1, (os.cpu_count() or 1) // 4)


def _summary(cache: dict[str, Any] | None) -> dict[str, Any]:
    """The last cached result in brief; ``drifts`` is ``None`` when none is cached."""

    if cache is None:
        return {"drifts": None, "checked_at": ""}
    result = cache["result"]
    return {
        "drifts": len(result["drifts"]),
        "invariants": sorted(str(row.get("invariant")) for row in result["drifts"] if isinstance(row, dict)),
        "checked_at": str(result.get("checked_at") or ""),
        "digest": cache["digest"][:16],
    }


def _run_in_background(root: Path) -> None:
    key = str(root)
    try:
        errors = run(root).get("errors") or []
        reason = "; ".join(f"{row['invariant']}: {row['reason']}" for row in errors)[:MAX_REASON_CHARS]
    except Exception as exc:  # noqa: BLE001 - recorded and reported by the next schedule
        reason = _reason(exc)
    if reason:
        _LAST_ERRORS[key] = reason
    else:
        _LAST_ERRORS.pop(key, None)


def schedule(root: str | Path) -> dict[str, Any]:
    """Bootstrap hook: the last cached summary, plus a gate run on a worker thread.

    ``state`` is ``skipped_read_only`` (write gate closed), ``running`` (a
    worker is already on it), ``deferred`` (the per-process worker bound is
    reached) or ``scheduled``. Only the cache read runs on the caller's thread:
    the digest needs the workforce catalog, so the worker computes it and
    :func:`run` reuses the cached result when it is unchanged. ``last_error``
    names what the previous background run could not evaluate.
    """

    from . import core  # local import: core imports this module lazily

    target = Path(root).resolve()
    key = str(target)
    reply = _summary(_read_cache(target))
    if key in _LAST_ERRORS:
        reply["last_error"] = _LAST_ERRORS[key]
    if not core.writes_allowed():
        return {"state": "skipped_read_only", **reply}
    with _GATE_LOCK:
        running = _GATE_WORKERS.get(key)
        if running is not None and running.is_alive():
            return {"state": "running", **reply}
        for stale in [name for name, worker in _GATE_WORKERS.items() if not worker.is_alive()]:
            del _GATE_WORKERS[stale]
        if len(_GATE_WORKERS) >= _GATE_WORKER_LIMIT:
            return {"state": "deferred", "reason": f"truth_gate_worker_limit:{_GATE_WORKER_LIMIT}", **reply}
        worker = threading.Thread(
            target=_run_in_background, args=(target,), name="aiworkhub-truth-gate", daemon=True
        )
        _GATE_WORKERS[key] = worker
        worker.start()
    return {"state": "scheduled", **reply}


__all__ = ["INVARIANTS", "run", "schedule"]
