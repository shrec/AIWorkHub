"""Reviewer eval phase 2: rerun reviewers on historic cases to test ONE change.

``python -m aiworkhub.reviewer_eval_replay --mode plan|baseline|tune|compare|seeded [...]``

``--mode seeded --model M`` runs the lenses over the synthetic fixtures of
``reviewer_seeded_defects`` through the same runner, cache and cost gate and
reports caught / missed / false alarms per lens for that model.

Phase 1 (``reviewer_eval``) scores what reviewers said back then. This module
reruns reviewer lenses on the same historic cases -- phase 1's scored bug cases
and their paired healthy controls -- with exactly one lens instruction or one
development-rule text changed, and says whether that change should be kept.

* Replay: each case's packet is rebuilt from its accepted receipt with
  ``quality_reviewer.build_review_packet`` / ``build_lens_packet`` and its prompt
  with ``build_review_prompt`` (``lens_instruction`` carries a changed text).
  The reviewer runner is injected and receives that packet-supplied review; no
  runner configured means the run is refused, never silently skipped.
* Scoring: the phase-1 matcher (``reviewer_eval.classify``) against the
  defective lines phase 1 derived; a control is noisy when any blocking finding
  is raised on it.
* Cost: ``--sample N`` picks cases in case-id sha256 order; ``--max-cost`` is
  checked against the lowest per-review spend in the task cost ledger and a run
  whose lowest estimate exceeds it is refused before anything is launched.
* Runs persist under the git-ignored runtime root. An interrupted or stopped
  run stays ``partial``, is never compared, and ``--continue`` reruns only its
  unfinished cases. Finished case results are cached by a digest of case + lens
  texts + rule texts + matcher version (+ replicate), so unchanged work is reused.
* Comparison: two runs with nothing changed (replicates) give the chance
  margin; from HOLDOUT_MIN_BUG_CASES bug cases on, a case-id-hash third is the
  test split and is reported as totals only.
* Judge: optional and injected; consulted only for wrong_location cases and
  missed cases with a finding on a defective file; verdicts cached by digest.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from aiworkhub import quality_reviewer, reviewer_eval, reviewer_seeded_defects, task_store
from aiworkhub.sdlc_attribution import _digest
from aiworkhub.system_reviewer_identity import QUALITY_REVIEW_TOPIC
from .platform_io import atomic_replace

SCHEMA_ID = "reviewer_eval_replay.report.v1"
PLAN_SCHEMA_ID = "reviewer_eval_replay.plan.v1"
COMPARE_SCHEMA_ID = "reviewer_eval_replay.compare.v1"
RUN_SCHEMA_ID = "reviewer_eval_replay.run.v1"
# Bump whenever packet building, scoring or the cached-result shape changes:
# it is part of every case and verdict key, so an old generation is never read.
REPLAY_RULE_VERSION = "reviewer_eval_replay.v1"
JUDGE_RULE_VERSION = "reviewer_eval_replay.judge.v1"
REPLAY_WORKER_PROVIDER = "reviewer_eval_replay"
HOLDOUT_MIN_BUG_CASES = 20
HOLDOUT_DIVISOR = 3  # the test split is floor(bug_cases / 3)
_HOLDOUT_SALT = "holdout:"
MAX_RUNS = 256
MAX_USAGE_EVENTS = 50_000
MAX_FINDINGS_PER_REVIEW = 500
MAX_TEXT_CHARS = 64 * 1024
MAX_TEXTS_FILE_BYTES = 1024 * 1024
MAX_ERROR_CHARS = 500
RUN_COMPLETE = "complete"
RUN_PARTIAL = "partial"
VERDICT_KEEP = "keep"
VERDICT_NOT_YET = "not_yet"
VERDICT_TAKE_BACK = "take_back"
JUDGE_VERDICTS: tuple[str, ...] = ("caught", "not_caught")
CONTROL_OUTCOMES: tuple[str, ...] = ("noisy", "quiet")
CASE_KINDS: tuple[str, ...] = ("bug", "control")
TEXT_SECTIONS: tuple[str, ...] = ("lens_instructions", "development_rules")
_CHANGE_KIND = {"lens_instructions": "lens_instruction", "development_rules": "development_rule"}
# --runner / --judge may only name a callable inside the installed package.
RUNNER_MODULE_PREFIX = "aiworkhub."
MODES: tuple[str, ...] = ("plan", "baseline", "tune", "compare", "seeded")
SEEDED_SCHEMA_ID = "reviewer_eval_replay.seeded.v1"
MAX_MODEL_CHARS = 200
_NONE = "none"
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RUNS_SUBDIR = ("reviewer_eval", "replay_runs")
_RESULTS_SUBDIR = ("reviewer_eval", "replay_cases")
_VERDICTS_SUBDIR = ("reviewer_eval", "replay_judge")

Runner = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class ReplayError(reviewer_eval.ReviewerEvalError):
    """A refused replay; ``reason`` is the stable cause, ``detail`` the limit or input."""

    def __init__(self, reason: str, detail: str = "") -> None:
        # The detail lands in the persisted run state and in recipe replies:
        # bound it there; the reason alone is the contract.
        self.reason, self.detail = reason, str(detail)[:1000]
        super().__init__(f"{reason}:{self.detail}" if self.detail else reason)


# ---------------------------------------------------------------------------
# Workspace: run state and the two digest caches
# ---------------------------------------------------------------------------


def _is_case_result(result: Mapping[str, Any]) -> bool:
    return (
        result.get("kind") in CASE_KINDS
        and result.get("outcome") in reviewer_eval.SCORED_OUTCOMES + CONTROL_OUTCOMES
        and isinstance(result.get("by_lens"), Mapping)
        and isinstance(result.get("findings"), Mapping)
    )


def _is_verdict(result: Mapping[str, Any]) -> bool:
    return result.get("verdict") in JUDGE_VERDICTS


@dataclass(frozen=True)
class Workspace:
    """Where run state lives and the case-result / judge-verdict caches."""

    runs: Path
    results: Any  # reviewer_eval._CaseCache
    verdicts: Any  # reviewer_eval._CaseCache

    @classmethod
    def at(cls, directory: Path) -> "Workspace":
        """A workspace rooted at an explicit, caller-owned directory."""
        paths = [directory / "runs", directory / "cases", directory / "judge"]
        for path in paths:
            path.mkdir(parents=True, exist_ok=True)
        return cls(
            paths[0],
            reviewer_eval._CaseCache(paths[1], None, accepts=_is_case_result),
            reviewer_eval._CaseCache(paths[2], None, accepts=_is_verdict),
        )


def open_workspace(target: Any) -> Workspace:
    """The repository's workspace under its git-ignored runtime root (fail closed)."""
    runs = reviewer_eval._open_cache(target, True, subdir=_RUNS_SUBDIR)
    results = reviewer_eval._open_cache(target, True, subdir=_RESULTS_SUBDIR, accepts=_is_case_result)
    verdicts = reviewer_eval._open_cache(target, True, subdir=_VERDICTS_SUBDIR, accepts=_is_verdict)
    for cache in (runs, results, verdicts):
        if cache.directory is None:
            # Resumable runs need persisted state; never run without it.
            raise ReplayError("run_state_unavailable", str(cache.disabled_reason))
    return Workspace(runs.directory, results, verdicts)


def _check_run_id(run_id: Any) -> str:
    text = str(run_id or "")
    if not _RUN_ID_RE.fullmatch(text):
        raise ReplayError("run_id_invalid", text[:80])
    return text


def _run_path(workspace: Workspace, run_id: str) -> Path:
    return workspace.runs / f"{run_id}.json"


def load_run(workspace: Workspace, run_id: str) -> dict[str, Any]:
    path = _run_path(workspace, _check_run_id(run_id))
    if not path.is_file():
        raise ReplayError("run_not_found", run_id)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReplayError("run_state_unreadable", f"{run_id}:{type(exc).__name__}") from exc
    if not isinstance(state, dict) or state.get("schema_id") != RUN_SCHEMA_ID or state.get("run_id") != run_id:
        raise ReplayError("run_state_unreadable", f"{run_id}:schema")
    return state


def _save_run(workspace: Workspace, state: Mapping[str, Any]) -> None:
    final = _run_path(workspace, str(state["run_id"]))
    partial = final.with_name(final.name + ".partial")
    try:
        partial.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        atomic_replace(partial, final)
    except OSError as exc:
        raise ReplayError("run_state_unwritable", f"{state['run_id']}:{type(exc).__name__}") from exc


# ---------------------------------------------------------------------------
# Texts under test: lens instructions and development-rule texts
# ---------------------------------------------------------------------------


def merge_texts(base: Mapping[str, Any], overrides: Mapping[str, Any] | None) -> dict[str, dict[str, str]]:
    """``base`` with ``overrides`` applied, validated; unknown sections/lenses are refused."""
    merged: dict[str, dict[str, str]] = {section: {} for section in TEXT_SECTIONS}
    for layer in (base, overrides or {}):
        if not isinstance(layer, Mapping):
            raise ReplayError("texts_invalid", "not_a_mapping")
        for section, values in layer.items():
            if section not in TEXT_SECTIONS:
                raise ReplayError("texts_invalid", f"unknown_section:{str(section)[:80]}")
            if not isinstance(values, Mapping):
                raise ReplayError("texts_invalid", f"{section}:not_a_mapping")
            for key, text in values.items():
                if not isinstance(key, str) or not key or not isinstance(text, str):
                    raise ReplayError("texts_invalid", f"{section}:entry_not_text")
                if section == "lens_instructions" and key not in quality_reviewer.REVIEWER_LENSES:
                    raise ReplayError("texts_invalid", f"unknown_lens:{key[:80]}")
                if len(text) > MAX_TEXT_CHARS:
                    raise ReplayError("texts_invalid", f"{section}:{key[:80]}:over_{MAX_TEXT_CHARS}_chars")
                merged[section][key] = text
    return {section: dict(sorted(merged[section].items())) for section in TEXT_SECTIONS}


def default_texts() -> dict[str, dict[str, str]]:
    """Today's lens instructions, read from their one owner; no rule texts."""
    return merge_texts(
        {
            "lens_instructions": {
                lens: quality_reviewer.default_lens_instruction(lens)
                for lens in sorted(quality_reviewer.REVIEWER_LENSES)
            }
        },
        None,
    )


def text_changes(base: Mapping[str, Any], candidate: Mapping[str, Any]) -> list[dict[str, str]]:
    changes: list[dict[str, str]] = []
    for section in TEXT_SECTIONS:
        old = base.get(section) or {}
        new = candidate.get(section) or {}
        for key in sorted(set(old) | set(new)):
            if old.get(key) != new.get(key):
                changes.append({"kind": _CHANGE_KIND[section], "key": key})
    return changes


def single_change(
    base: Mapping[str, Any], candidate: Mapping[str, Any], lenses: Sequence[str] | None = None
) -> dict[str, str]:
    """The one changed text of a tuning run; anything but exactly one is refused.

    A changed lens instruction the run does not review is refused too: every
    case key would equal the baseline's, so the run would replay cached
    reviews and score an experiment that never ran.
    """
    changes = text_changes(base, candidate)
    if len(changes) != 1:
        named = ",".join(f"{c['kind']}:{c['key']}" for c in changes[:5])
        raise ReplayError(
            "tuning_change_count",
            f"{len(changes)} texts changed ({named or '-'}); exactly 1 lens instruction or rule text allowed",
        )
    change = changes[0]
    if lenses is not None and change["kind"] == "lens_instruction" and change["key"] not in lenses:
        raise ReplayError(
            "tuning_change_not_reviewed",
            f"lens_instruction:{change['key']} not in lenses={','.join(lenses)}",
        )
    return change


def _read_texts_file(path: str) -> dict[str, Any]:
    file_path = Path(path)
    try:
        with file_path.open("rb") as stream:
            data = stream.read(MAX_TEXTS_FILE_BYTES + 1)
    except OSError as exc:
        raise ReplayError("texts_unreadable", f"{path}:{type(exc).__name__}") from exc
    if len(data) > MAX_TEXTS_FILE_BYTES:
        raise ReplayError("texts_unreadable", f"{path}:over_{MAX_TEXTS_FILE_BYTES}_bytes")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReplayError("texts_unreadable", f"{path}:not_json") from exc
    if not isinstance(parsed, dict):
        raise ReplayError("texts_invalid", "not_a_mapping")
    return parsed


# ---------------------------------------------------------------------------
# Cases: corpus, sampling, held-out split
# ---------------------------------------------------------------------------


def _check_case(case: Any) -> None:
    if not isinstance(case, Mapping):
        raise ReplayError("case_invalid", "not_a_mapping")
    case_id = case.get("case_id")
    if not isinstance(case_id, str) or not case_id:
        raise ReplayError("case_invalid", "case_id")
    if case.get("kind") not in CASE_KINDS:
        raise ReplayError("case_invalid", f"{case_id}:kind")
    receipt = case.get("receipt")
    if not isinstance(receipt, Mapping) or not isinstance(receipt.get("changed_path_hashes"), Mapping):
        raise ReplayError("case_invalid", f"{case_id}:receipt")
    if case["kind"] == "bug" and not isinstance(case.get("defect_ranges"), Mapping):
        raise ReplayError("case_invalid", f"{case_id}:defect_ranges")


def _hash_order(case_id: str, salt: str = "") -> str:
    return hashlib.sha256(f"{salt}{case_id}".encode("utf-8")).hexdigest()


def sample_cases(cases: Sequence[Mapping[str, Any]], sample: int) -> list[Mapping[str, Any]]:
    """The first ``sample`` cases in case-id sha256 order (all when 0), sorted by id."""
    if isinstance(sample, bool) or not isinstance(sample, int) or sample < 0:
        raise ReplayError("sample_invalid", str(sample))
    seen: set[str] = set()
    for case in cases:
        _check_case(case)
        if case["case_id"] in seen:
            raise ReplayError("case_invalid", f"{case['case_id']}:duplicate")
        seen.add(case["case_id"])
    ordered = sorted(cases, key=lambda case: (_hash_order(case["case_id"]), case["case_id"]))
    chosen = ordered if sample == 0 else ordered[:sample]
    return sorted(chosen, key=lambda case: case["case_id"])


def holdout_ids(cases: Sequence[Mapping[str, Any]]) -> list[str]:
    """The test split: floor(bugs / 3) bug cases in salted case-id hash order, from 20 bugs on."""
    bugs = sorted(case["case_id"] for case in cases if case["kind"] == "bug")
    if len(bugs) < HOLDOUT_MIN_BUG_CASES:
        return []
    ordered = sorted(bugs, key=lambda case_id: (_hash_order(case_id, _HOLDOUT_SALT), case_id))
    return sorted(ordered[: len(bugs) // HOLDOUT_DIVISOR])


def load_corpus(repo: str | Path, *, max_workers: int | None = None) -> dict[str, Any]:
    """Phase 1's scored bug cases and paired controls, each with its accepted receipt."""
    target = reviewer_eval._resolve_target(repo)
    report = reviewer_eval.evaluate(target.root, max_workers=max_workers)
    accepted, truncated = reviewer_eval._read_accepted(target)
    receipts: dict[tuple[str, str], Mapping[str, Any]] = {}
    for entry in accepted:  # newest accept event first
        identity = entry["identity"]
        receipts.setdefault(
            (str(identity["task_id"]), str(identity["request_id"])), identity["accepted_outcome_receipt"]
        )
    cases: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []

    def add(case_id: str, kind: str, task_id: str, request_id: str, ranges: Any) -> None:
        receipt = receipts.get((task_id, request_id))
        if receipt is None:
            excluded.append({"case_id": case_id, "reason": "accepted_receipt_unavailable"})
            return
        case = {"case_id": case_id, "kind": kind, "task_id": task_id, "request_id": request_id, "receipt": receipt}
        if kind == "bug":
            case["defect_ranges"] = ranges
        cases.append(case)

    for row in report["cases"]:
        if row["outcome"] in reviewer_eval.SCORED_OUTCOMES:
            add(str(row["needfix_id"]), "bug", str(row["task_id"]), str(row["request_id"]), row["defect_ranges"])
    for control in report["controls"]:
        add(f"control:{control['task_id']}", "control", str(control["task_id"]), str(control["request_id"]), None)
    return {"cases": cases, "excluded": excluded, "accept_events_truncated": truncated}


# ---------------------------------------------------------------------------
# Packets, scoring, judge
# ---------------------------------------------------------------------------


def _case_identity(case: Mapping[str, Any]) -> dict[str, Any]:
    receipt = case["receipt"]
    return {
        "case_id": case["case_id"],
        "kind": case["kind"],
        "task_id": str(case.get("task_id") or ""),
        "request_id": str(case.get("request_id") or ""),
        "receipt_id": str(receipt.get("receipt_id") or "") or _digest(dict(receipt)),
        "defect_ranges": case.get("defect_ranges"),
    }


def _cases_digest(cases: Sequence[Mapping[str, Any]]) -> str:
    """Which version of the cases a run reviewed; an edited fixture keeps its id."""
    return _digest([_case_identity(case) for case in cases])


def case_result_key(
    case: Mapping[str, Any],
    lenses: Sequence[str],
    texts: Mapping[str, Any],
    replicate: int,
    model: str | None = None,
) -> str:
    return _digest(
        {
            "case": _case_identity(case),
            "lenses": sorted(lenses),
            "lens_instructions": {lens: texts["lens_instructions"].get(lens) for lens in sorted(lenses)},
            "development_rules": dict(texts["development_rules"]),
            "replicate": replicate,
            "matching_rule_version": reviewer_eval.MATCHING_RULE_VERSION,
            "replay_rule_version": REPLAY_RULE_VERSION,
            # Another model's reviews are never reused; unnamed keys are unchanged.
            **({} if model is None else {"model": model}),
        }
    )


def build_case_packet(case: Mapping[str, Any], *, texts: Mapping[str, Any]) -> dict[str, Any]:
    """The full reviewer packet for the case's accepted receipt (base..head)."""
    receipt = case["receipt"]
    epoch = receipt.get("claim_epoch")
    rules = texts["development_rules"]
    return quality_reviewer.build_review_packet(
        request_id=str(case["request_id"]),
        task_id=str(case["task_id"]),
        claim_epoch=epoch if isinstance(epoch, int) and not isinstance(epoch, bool) and epoch >= 1 else 1,
        worker_provider=REPLAY_WORKER_PROVIDER,
        changed_path_hashes=receipt["changed_path_hashes"],
        development_rules=(
            {"state": "replay", "rules": [{"id": key, "text": rules[key]} for key in sorted(rules)]}
            if rules
            else None
        ),
        # Seeded fixtures carry their diff; historic cases have none (key absent).
        source_evidence=case.get("source_evidence"),
    )


def _reply(reply: Any) -> tuple[list[dict[str, Any]], float]:
    if not isinstance(reply, Mapping):
        raise ReplayError("runner_reply_invalid", "not_a_mapping")
    findings = reply.get("findings")
    if not isinstance(findings, (list, tuple)) or not all(isinstance(item, Mapping) for item in findings):
        raise ReplayError("runner_reply_invalid", "findings")
    if len(findings) > MAX_FINDINGS_PER_REVIEW:
        raise ReplayError("runner_reply_invalid", f"over_{MAX_FINDINGS_PER_REVIEW}_findings")
    cost = reply.get("cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
        # Unknown spend is never free: the case stays unfinished.
        raise ReplayError("runner_reply_invalid", "cost_usd")
    copied = [dict(item) for item in findings]
    try:
        json.dumps(copied, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ReplayError("runner_reply_invalid", "findings_not_json") from exc
    return copied, float(cost)


def _noise(findings: Sequence[Mapping[str, Any]]) -> str:
    return "noisy" if any(reviewer_eval._is_blocking(finding) for finding in findings) else "quiet"


def score_case(case: Mapping[str, Any], findings_by_lens: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """Phase-1 matcher outcome for a bug case, noisy/quiet for a control."""
    lenses = sorted(findings_by_lens)
    every = [finding for lens in lenses for finding in findings_by_lens[lens]]
    if case["kind"] == "bug":
        ranges = case["defect_ranges"]
        outcome = reviewer_eval.classify(every, ranges)
        by_lens = {lens: reviewer_eval.classify(findings_by_lens[lens], ranges) for lens in lenses}
    else:
        outcome = _noise(every)
        by_lens = {lens: _noise(findings_by_lens[lens]) for lens in lenses}
    return {
        "kind": case["kind"],
        "outcome": outcome,
        "reason": None,
        "by_lens": by_lens,
        "findings": {lens: [dict(f) for f in findings_by_lens[lens]] for lens in lenses},
    }


def judge_eligible(case: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """wrong_location, or missed with any finding on a defective file."""
    if case["kind"] != "bug":
        return False
    if result.get("outcome") == "wrong_location":
        return True
    if result.get("outcome") != "missed":
        return False
    defective = set(case["defect_ranges"])
    for findings in (result.get("findings") or {}).values():
        for finding in findings:
            location = reviewer_eval._finding_location(finding)
            if location is not None and location[0] in defective:
                return True
    return False


def judge_key(case: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    return _digest(
        {
            "case": _case_identity(case),
            "findings": result.get("findings") or {},
            "matcher_outcome": result.get("outcome"),
            "matching_rule_version": reviewer_eval.MATCHING_RULE_VERSION,
            "judge_rule_version": JUDGE_RULE_VERSION,
        }
    )


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}:{exc}"[:MAX_ERROR_CHARS]


def _replay_case(
    job: tuple[Mapping[str, Any], str, dict[str, Any] | None],
    *,
    lenses: Sequence[str],
    texts: Mapping[str, Any],
    replicate: int,
    runner: Runner,
    judge: Runner | None,
    verdicts: Any,
    model: str | None = None,
) -> dict[str, Any]:
    """One case: cached result or one runner call per lens, then the judge. Never writes."""
    case, key, cached = job
    record: dict[str, Any] = {
        "case_id": case["case_id"], "key": key, "status": "hit", "result": cached, "store": False,
        "cost_usd": 0.0, "error": None, "judge_verdict": None, "judge_key": None, "judge_store": None,
        "judge_status": None,
    }
    if cached is None:
        record["status"] = "miss"
        findings_by_lens: dict[str, list[dict[str, Any]]] = {}
        try:
            packet = build_case_packet(case, texts=texts)
            requests = []
            for lens in lenses:
                lens_packet = quality_reviewer.build_lens_packet(packet, lens=lens)
                prompt = quality_reviewer.build_review_prompt(
                    lens_packet, lens=lens, lens_instruction=texts["lens_instructions"][lens]
                )
                requests.append((lens, lens_packet, prompt))
        except quality_reviewer.ReviewerEvidenceError as exc:
            # Deterministic refusal of the historic input: excluded, never cached.
            record["status"] = "excluded"
            record["result"] = {"kind": case["kind"], "outcome": None, "reason": f"packet_refused:{exc}", "by_lens": {}}
            return record
        try:
            for lens, lens_packet, prompt in requests:
                findings, spent = _reply(
                    runner(
                        {
                            "case_id": case["case_id"], "kind": case["kind"], "lens": lens,
                            "replicate": replicate, "task_id": case["task_id"],
                            "request_id": case["request_id"],
                            "base_oid": str(case["receipt"].get("base_oid") or ""),
                            "packet": lens_packet, "prompt": prompt,
                            **({} if model is None else {"model": model}),
                        }
                    )
                )
                record["cost_usd"] += spent
                findings_by_lens[lens] = findings
        except Exception as exc:  # the runner failed: this case stays unfinished
            record["status"] = "failed"
            record["error"] = _error_text(exc)
            return record
        record["result"] = score_case(case, findings_by_lens)
        record["store"] = True
    result = record["result"]
    if judge is not None and judge_eligible(case, result):
        jkey = judge_key(case, result)
        record["judge_key"] = jkey
        stored = verdicts.load(jkey)
        if stored is not None:
            record["judge_status"] = "hit"
            record["judge_verdict"] = stored["verdict"]
        else:
            record["judge_status"] = "call"
            try:
                reply = judge(
                    {
                        "case_id": case["case_id"], "defect_ranges": case["defect_ranges"],
                        "matcher_outcome": result["outcome"], "findings": result["findings"],
                    }
                )
                verdict = reply.get("verdict") if isinstance(reply, Mapping) else None
                if verdict not in JUDGE_VERDICTS:
                    raise ReplayError("judge_reply_invalid", str(verdict)[:80])
            except Exception as exc:
                record["status"] = "failed"
                record["error"] = f"judge:{_error_text(exc)}"
                return record
            record["judge_verdict"] = verdict
            record["judge_store"] = {"verdict": verdict}
    return record


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def ledger_unit_costs(root: Path) -> list[float]:
    """Per-review spend (USD) of past reviewer tasks, from the task cost ledger."""
    try:
        conn = task_store._connect(Path(task_store.canonical_db_path(root)), readonly=True)
    except (sqlite3.Error, task_store.TaskStoreError, OSError, ValueError) as exc:
        raise ReplayError("cost_ledger_unreadable", str(exc)[:MAX_ERROR_CHARS]) from exc
    try:
        rows = conn.execute(
            "SELECT e.task_id, e.payload_json, COALESCE(t.topic, '') FROM task_events e "
            "LEFT JOIN tasks t ON t.task_id = e.task_id WHERE e.event = 'usage_record' "
            "ORDER BY e.event_id DESC LIMIT ?",
            (MAX_USAGE_EVENTS,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ReplayError("cost_ledger_unreadable", str(exc)[:MAX_ERROR_CHARS]) from exc
    finally:
        conn.close()
    per_task: dict[str, float] = {}
    for row in rows:
        try:
            payload = json.loads(row[1] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, Mapping) or str(payload.get("topic") or row[2]) != QUALITY_REVIEW_TOPIC:
            continue
        cost = payload.get("cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            continue
        per_task[str(row[0])] = per_task.get(str(row[0]), 0.0) + float(cost)
    return sorted(value for value in per_task.values() if value > 0)


def cost_gate(pending_reviews: int, unit_costs: Sequence[float], max_cost: float | None) -> dict[str, Any]:
    """The lowest estimate for the pending reviews; refuses when it exceeds ``max_cost``."""
    costs = sorted(float(cost) for cost in unit_costs if cost > 0)
    unit = costs[0] if costs else None
    lowest = round(unit * pending_reviews, 6) if unit is not None else (0.0 if pending_reviews == 0 else None)
    gate = {
        "pending_reviews": pending_reviews,
        "unit_cost_usd": unit,
        "lowest_estimate_usd": lowest,
        "max_cost_usd": max_cost,
        "ledger_reviews": len(costs),
    }
    if max_cost is not None and pending_reviews > 0:
        if unit is None:
            raise ReplayError(
                "cost_estimate_unavailable", "no reviewer spend in the task cost ledger to bound --max-cost"
            )
        if lowest is not None and lowest > max_cost:
            raise ReplayError(
                "cost_limit_below_lowest_estimate",
                f"lowest={lowest:.6f} max_cost={max_cost:.6f} reviews={pending_reviews}",
            )
    return gate


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def _check_lenses(lenses: Sequence[str] | None) -> tuple[str, ...]:
    chosen = tuple(sorted(set(lenses))) if lenses else tuple(sorted(quality_reviewer.REVIEWER_LENSES))
    unknown = [lens for lens in chosen if lens not in quality_reviewer.REVIEWER_LENSES]
    if unknown:
        raise ReplayError("lens_invalid", ",".join(unknown)[:200])
    return chosen


def _jobs(
    selected: Sequence[Mapping[str, Any]],
    finished: set[str],
    workspace: Workspace,
    texts: Mapping[str, Any],
    lenses: Sequence[str],
    replicate: int,
    model: str | None = None,
) -> list[tuple[Mapping[str, Any], str, dict[str, Any] | None]]:
    jobs = []
    for case in selected:
        if case["case_id"] in finished:
            continue
        key = case_result_key(case, lenses, texts, replicate, model)
        jobs.append((case, key, workspace.results.load(key)))
    return jobs


def _pending_reviews(jobs: Sequence[tuple[Any, str, Any]], lenses: Sequence[str]) -> int:
    return sum(len(lenses) for _case, _key, cached in jobs if cached is None)


def plan_replay(
    cases: Sequence[Mapping[str, Any]],
    *,
    workspace: Workspace,
    texts: Mapping[str, Any] | None = None,
    lenses: Sequence[str] | None = None,
    replicate: int = 0,
    sample: int = 0,
    max_cost: float | None = None,
    unit_costs: Sequence[float] = (),
) -> dict[str, Any]:
    """What a run would do and cost; launches nothing and writes nothing."""
    chosen_lenses = _check_lenses(lenses)
    chosen_texts = merge_texts(texts if texts is not None else default_texts(), None)
    selected = sample_cases(cases, sample)
    jobs = _jobs(selected, set(), workspace, chosen_texts, chosen_lenses, replicate)
    pending = _pending_reviews(jobs, chosen_lenses)
    refusal = None
    try:
        gate: dict[str, Any] | None = cost_gate(pending, unit_costs, max_cost)
    except ReplayError as exc:
        gate, refusal = None, {"reason": exc.reason, "detail": exc.detail}
    return {
        "schema_id": PLAN_SCHEMA_ID,
        "selected": [case["case_id"] for case in selected],
        "bug_cases": sum(1 for case in selected if case["kind"] == "bug"),
        "control_cases": sum(1 for case in selected if case["kind"] == "control"),
        "held_out": len(holdout_ids(selected)),
        "lenses": list(chosen_lenses),
        "cached_cases": sum(1 for _case, _key, cached in jobs if cached is not None),
        "cost_gate": gate,
        "refusal": refusal,
    }


def run_replay(
    cases: Sequence[Mapping[str, Any]],
    *,
    workspace: Workspace,
    run_id: str,
    runner: Runner | None,
    texts: Mapping[str, Any] | None = None,
    lenses: Sequence[str] | None = None,
    replicate: int = 0,
    sample: int = 0,
    max_cost: float | None = None,
    unit_costs: Sequence[float] = (),
    judge: Runner | None = None,
    resume: bool = False,
    against: str | None = None,
    max_workers: int | None = None,
    model: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Run (or ``resume``) one replay and return its summary; refusals raise ReplayError."""
    run_id = _check_run_id(run_id)
    if resume:
        state = load_run(workspace, run_id)
        if state["status"] == RUN_COMPLETE:
            raise ReplayError("run_already_complete", run_id)
        if model is not None and model != state.get("model"):
            raise ReplayError("model_mismatch", f"run={state.get('model')} requested={model}")
        model = state.get("model")
        by_id = {case["case_id"]: case for case in cases}
        missing = [case_id for case_id in state["case_ids"] if case_id not in by_id]
        if missing:
            raise ReplayError("corpus_changed", f"{len(missing)} selected cases gone, first={missing[0]}")
        selected = [by_id[case_id] for case_id in state["case_ids"]]
        for case in selected:
            _check_case(case)
        # A run stored before the digest existed has none and resumes as before.
        if state.get("cases_digest") not in (None, _cases_digest(selected)):
            raise ReplayError("corpus_changed", f"run={run_id} reviewed other versions of its cases")
        chosen_texts, chosen_lenses = state["texts"], tuple(state["lenses"])
    else:
        if isinstance(replicate, bool) or not isinstance(replicate, int) or replicate < 0:
            raise ReplayError("replicate_invalid", str(replicate))
        if _run_path(workspace, run_id).exists():
            raise ReplayError("run_exists", run_id)
        existing = sum(1 for _path in workspace.runs.glob("*.json"))
        if existing >= MAX_RUNS:
            raise ReplayError("run_store_full", f"{existing}>={MAX_RUNS} runs")
        chosen_lenses = _check_lenses(lenses)
        chosen_texts = merge_texts(texts if texts is not None else default_texts(), None)
        change = None
        if against is not None:
            change = single_change(load_run(workspace, against)["texts"], chosen_texts, chosen_lenses)
        selected = sample_cases(cases, sample)
        state = {
            "schema_id": RUN_SCHEMA_ID,
            "run_id": run_id,
            "mode": mode or ("tune" if against is not None else "baseline"),
            "against": against,
            "change": change,
            "replicate": replicate,
            "sample": sample,
            "lenses": list(chosen_lenses),
            "texts": chosen_texts,
            "texts_digest": _digest(chosen_texts),
            "case_ids": [case["case_id"] for case in selected],
            "cases_digest": _cases_digest(selected),
            "holdout_ids": holdout_ids(selected),
            "results": {},
            "spend_usd": 0.0,
            "status": RUN_PARTIAL,
            "reason": "not_started",
        }
        if model is not None:
            state["model"] = model
    if runner is None:
        raise ReplayError("reviewer_runner_unconfigured", "pass a reviewer runner (--runner module:callable)")
    jobs = _jobs(
        selected, set(state["results"]), workspace, chosen_texts, chosen_lenses, int(state["replicate"]), model
    )
    gate = cost_gate(_pending_reviews(jobs, chosen_lenses), unit_costs, max_cost)  # before any launch
    workers = reviewer_eval.default_worker_count() if max_workers is None else max(1, int(max_workers))
    invocation = {"workers": workers, "hits": 0, "misses": 0, "excluded": 0, "failed": 0,
                  "judge_hits": 0, "judge_calls": 0, "spend_usd": 0.0, "cost_gate": gate}

    def work(job: tuple[Mapping[str, Any], str, dict[str, Any] | None]) -> dict[str, Any]:
        return _replay_case(
            job, lenses=chosen_lenses, texts=chosen_texts, replicate=int(state["replicate"]),
            runner=runner, judge=judge, verdicts=workspace.verdicts, model=model,
        )

    def absorb(record: dict[str, Any]) -> str | None:
        spent = record["cost_usd"]
        invocation["spend_usd"] = round(invocation["spend_usd"] + spent, 6)
        state["spend_usd"] = round(float(state["spend_usd"]) + spent, 6)
        if record["store"]:
            workspace.results.store(record["key"], record["result"])
        if record["judge_store"] is not None:
            workspace.verdicts.store(record["judge_key"], record["judge_store"])
        if record["judge_status"] == "hit":
            invocation["judge_hits"] += 1
        elif record["judge_status"] == "call":
            invocation["judge_calls"] += 1
        invocation[{"hit": "hits", "miss": "misses", "excluded": "excluded", "failed": "failed"}[record["status"]]] += 1
        if record["status"] == "failed":
            return f"case_failed:{record['case_id']}:{record['error']}"
        result = record["result"]
        state["results"][record["case_id"]] = {
            "kind": result["kind"], "outcome": result["outcome"], "reason": result.get("reason"),
            "by_lens": dict(result.get("by_lens") or {}), "judge_verdict": record["judge_verdict"],
        }
        return None

    stop: str | None = None
    state["status"], state["reason"] = RUN_PARTIAL, "running"  # a killed process stays partial
    _save_run(workspace, state)
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(jobs), workers):
                chunk = jobs[start : start + workers]
                upcoming = _pending_reviews(chunk, chosen_lenses)
                if max_cost is not None and upcoming and gate["unit_cost_usd"] is not None:
                    if round(invocation["spend_usd"] + gate["unit_cost_usd"] * upcoming, 6) > max_cost:
                        stop = f"cost_limit_reached:spent={invocation['spend_usd']:.6f} max_cost={max_cost:.6f}"
                        break
                if workers > 1 and len(chunk) > 1:
                    futures = [pool.submit(work, job) for job in chunk]
                    try:
                        records = [future.result() for future in futures]
                    except BaseException:
                        # The pool waits for the chunk anyway: absorb every review
                        # that finished (it was paid for) before the error propagates.
                        wait(futures)
                        for future in futures:
                            if not future.cancelled() and future.exception() is None:
                                absorb(future.result())
                        raise
                else:
                    records = [work(job) for job in chunk]
                for record in records:  # submission order; writes only from this thread
                    failure = absorb(record)
                    stop = stop or failure
                _save_run(workspace, state)
                if stop:
                    break
    except BaseException as exc:
        state["status"], state["reason"] = RUN_PARTIAL, f"interrupted:{type(exc).__name__}"
        _save_run(workspace, state)
        raise
    finished = all(case_id in state["results"] for case_id in state["case_ids"])
    if stop is None and finished:
        state["status"], state["reason"] = RUN_COMPLETE, None
    else:
        state["status"], state["reason"] = RUN_PARTIAL, stop or "unfinished_cases"
    _save_run(workspace, state)
    workspace.results.evict()
    workspace.verdicts.evict()
    return {**summarize(state), "invocation": invocation}


# ---------------------------------------------------------------------------
# Seeded mode: the tracked synthetic fixtures through the same replay
# ---------------------------------------------------------------------------


def seeded_scorecard(state: Mapping[str, Any]) -> dict[str, Any]:
    """Caught / missed / false alarms per lens of one seeded run.

    Every fixture counts (they are tracked files, so there is no held-out
    split). Counts are always reported; rates are None unless the run is
    complete and no fixture was excluded, so partial evidence never reads 100%.
    """
    rows = [(case_id, state["results"][case_id]) for case_id in state["case_ids"] if case_id in state["results"]]
    excluded = [{"case_id": case_id, "reason": row["reason"]} for case_id, row in rows if row["outcome"] is None]
    complete = state["status"] == RUN_COMPLETE and not excluded
    lenses: dict[str, Any] = {}
    for lens in state["lenses"]:
        scored = [(case_id, row["kind"], row["by_lens"][lens]) for case_id, row in rows if lens in row["by_lens"]]
        bugs = [(case_id, outcome) for case_id, kind, outcome in scored if kind == "bug"]
        controls = [(case_id, outcome) for case_id, kind, outcome in scored if kind == "control"]
        missed = [(case_id, outcome) for case_id, outcome in bugs if outcome != "caught"]
        alarms = [case_id for case_id, outcome in controls if outcome == "noisy"]
        caught = len(bugs) - len(missed)
        lenses[lens] = {
            "caught": caught,
            "missed": len(missed),
            "false_alarms": len(alarms),
            "catch_rate": reviewer_eval._rate(caught, len(bugs)) if complete else None,
            "false_alarm_rate": reviewer_eval._rate(len(alarms), len(controls)) if complete else None,
            "missed_cases": [
                {
                    "case_id": case_id,
                    "defect_class": reviewer_seeded_defects.DEFECT_CLASS_BY_ID.get(case_id),
                    "outcome": outcome,
                }
                for case_id, outcome in missed
            ],
            "false_alarm_cases": alarms,
        }
    return {
        "schema_id": SEEDED_SCHEMA_ID,
        "run_id": state["run_id"],
        "model": state.get("model"),
        "status": state["status"],
        "reason": state["reason"],
        "complete": complete,
        "replicate": state["replicate"],
        "texts_digest": state["texts_digest"],
        "selected": len(state["case_ids"]),
        "finished": len(rows),
        "excluded": excluded,
        "spend_usd": state["spend_usd"],
        "lenses": lenses,
    }


def run_seeded(
    *,
    workspace: Workspace,
    run_id: str,
    runner: Runner | None,
    model: str | None,
    texts: Mapping[str, Any] | None = None,
    lenses: Sequence[str] | None = None,
    replicate: int = 0,
    sample: int = 0,
    max_cost: float | None = None,
    unit_costs: Sequence[float] = (),
    resume: bool = False,
    max_workers: int | None = None,
) -> dict[str, Any]:
    """Run the seeded-defect fixtures and return the per-lens scorecard of ``model``."""
    label = str(model or "").strip()
    if not label:
        raise ReplayError("model_missing", "--model (the reviewer model the runner launches)")
    if len(label) > MAX_MODEL_CHARS:
        raise ReplayError("model_invalid", f"over_{MAX_MODEL_CHARS}_chars")
    summary = run_replay(
        reviewer_seeded_defects.seeded_cases(), workspace=workspace, run_id=run_id, runner=runner,
        texts=texts, lenses=lenses, replicate=replicate, sample=sample, max_cost=max_cost,
        unit_costs=unit_costs, resume=resume, max_workers=max_workers, model=label, mode="seeded",
    )
    return {**seeded_scorecard(load_run(workspace, run_id)), "invocation": summary["invocation"]}


# ---------------------------------------------------------------------------
# Summary, chance margin, verdict
# ---------------------------------------------------------------------------


def summarize(state: Mapping[str, Any]) -> dict[str, Any]:
    """Recall/noise on the train split; the held-out test split as totals only."""
    holdout = set(state.get("holdout_ids") or [])
    rows = [
        {"case_id": case_id, **state["results"][case_id]}
        for case_id in state["case_ids"]
        if case_id in state["results"]
    ]
    scored = [r for r in rows if r["kind"] == "bug" and r["outcome"] in reviewer_eval.SCORED_OUTCOMES]
    train = [r for r in scored if r["case_id"] not in holdout]
    test = [r for r in scored if r["case_id"] in holdout]
    controls = [r for r in rows if r["kind"] == "control" and r["outcome"] in CONTROL_OUTCOMES]
    caught = sum(1 for r in train if r["outcome"] == "caught")
    judged = [r for r in train if r.get("judge_verdict") is not None]
    judged_caught = sum(1 for r in judged if r["judge_verdict"] == "caught")
    return {
        "schema_id": SCHEMA_ID,
        "run_id": state["run_id"],
        "mode": state["mode"],
        "status": state["status"],
        "reason": state["reason"],
        "against": state.get("against"),
        "change": state.get("change"),
        "replicate": state["replicate"],
        **({"model": state["model"]} if state.get("model") else {}),
        "lenses": list(state["lenses"]),
        "texts_digest": state["texts_digest"],
        "sample": state["sample"],
        "selected": len(state["case_ids"]),
        "finished": len(rows),
        "spend_usd": state["spend_usd"],
        "matching_rule_version": reviewer_eval.MATCHING_RULE_VERSION,
        "replay_rule_version": REPLAY_RULE_VERSION,
        "recall": {
            "overall": reviewer_eval._rate(caught, len(train)),
            "by_lens": reviewer_eval._split_rates(train, "by_lens", lambda value: value == "caught"),
        },
        "noise": {
            "overall": reviewer_eval._rate(sum(1 for r in controls if r["outcome"] == "noisy"), len(controls)),
            "by_lens": reviewer_eval._split_rates(controls, "by_lens", lambda value: value == "noisy"),
        },
        "test_split": {
            "minimum_bug_cases": HOLDOUT_MIN_BUG_CASES,
            "held_out": len(holdout),
            "scored": len(test),
            "caught": sum(1 for r in test if r["outcome"] == "caught"),
        },
        "judge": {
            "judged": len(judged),
            "judged_caught": judged_caught,
            "recall_with_judge": reviewer_eval._rate(caught + judged_caught, len(train)),
        },
        "cases": [r for r in rows if r["case_id"] not in holdout and r["outcome"] is not None],
        "excluded": [{"case_id": r["case_id"], "reason": r["reason"]} for r in rows if r["outcome"] is None],
    }


def _metrics(summary: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "recall": summary["recall"]["overall"]["rate"],
        "noise": summary["noise"]["overall"]["rate"],
        "test_caught": summary["test_split"]["caught"] if summary["test_split"]["held_out"] else None,
    }


def chance_margin(first: Mapping[str, Any], second: Mapping[str, Any]) -> dict[str, Any]:
    """Run-to-run spread of two summaries with nothing changed."""
    a, b = _metrics(first), _metrics(second)
    return {
        name: None if a[name] is None or b[name] is None else round(abs(a[name] - b[name]), 6)
        for name in ("recall", "noise", "test_caught")
    }


def _delta(base: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
    a, c = _metrics(base), _metrics(candidate)
    return {
        name: None if a[name] is None or c[name] is None else round(c[name] - a[name], 6)
        for name in ("recall", "noise", "test_caught")
    }


def decide(delta: Mapping[str, Any], margin: Mapping[str, Any]) -> tuple[str, str]:
    """(verdict, rule): loss -> take back; test drop -> not yet; within chance -> not yet; else keep.

    "Loss" and "drop" mean beyond the chance margin: a move inside the
    run-to-run spread of two unchanged runs is not evidence either way.
    """
    noise_known = delta.get("noise") is not None and margin.get("noise") is not None
    if delta["recall"] < -margin["recall"] or (noise_known and delta["noise"] > margin["noise"]):
        return VERDICT_TAKE_BACK, "loss"
    if delta.get("test_caught") is not None and margin.get("test_caught") is not None:
        if delta["test_caught"] < -margin["test_caught"]:
            return VERDICT_NOT_YET, "test_total_drop"
    if delta["recall"] > margin["recall"] or (noise_known and -delta["noise"] > margin["noise"]):
        return VERDICT_KEEP, "gain_beyond_chance"
    return VERDICT_NOT_YET, "within_chance"


def compare_runs(workspace: Workspace, *, baseline: str, replicate: str, candidate: str) -> dict[str, Any]:
    """Verdict on ``candidate`` against ``baseline``, with ``replicate`` giving the chance margin."""
    ids = {"baseline": _check_run_id(baseline), "replicate": _check_run_id(replicate),
           "candidate": _check_run_id(candidate)}
    if len(set(ids.values())) != 3:
        raise ReplayError("runs_not_distinct", ",".join(ids.values()))
    states: dict[str, dict[str, Any]] = {}
    for role, run_id in ids.items():  # a partial run is refused as soon as it is read
        state = load_run(workspace, run_id)
        if state["status"] != RUN_COMPLETE:
            raise ReplayError(
                "run_not_comparable", f"{role}={run_id} status={state['status']} reason={state['reason']}"
            )
        states[role] = state
    base, rep, cand = states["baseline"], states["replicate"], states["candidate"]
    if len({state.get("model") for state in states.values()}) != 1:
        # A text change measured across two models would be confounded.
        raise ReplayError("model_mismatch", ",".join(f"{role}={state.get('model')}" for role, state in states.items()))
    if text_changes(base["texts"], rep["texts"]):
        raise ReplayError("replicate_changed_texts", ids["replicate"])
    if rep["replicate"] == base["replicate"]:
        raise ReplayError("replicate_not_independent", f"both replicate={base['replicate']}")
    change = single_change(base["texts"], cand["texts"], cand["lenses"])
    for role in ("replicate", "candidate"):
        if states[role]["case_ids"] != base["case_ids"] or states[role]["lenses"] != base["lenses"]:
            raise ReplayError("case_set_mismatch", f"{role}={ids[role]}")
    if len({state.get("cases_digest") for state in states.values()}) != 1:
        raise ReplayError("case_set_mismatch", "the runs reviewed different versions of their cases")
    summaries = {role: summarize(state) for role, state in states.items()}
    if summaries["baseline"]["recall"]["overall"]["rate"] is None:
        raise ReplayError("comparison_unscorable", "no scored bug case outside the test split")
    margin = chance_margin(summaries["baseline"], summaries["replicate"])
    delta = _delta(summaries["baseline"], summaries["candidate"])
    verdict, rule = decide(delta, margin)
    return {
        "schema_id": COMPARE_SCHEMA_ID,
        "runs": ids,
        "change": change,
        "margin": margin,
        "delta": delta,
        "verdict": verdict,
        "rule": rule,
        "totals": {
            role: {
                "recall": summary["recall"]["overall"],
                "noise": summary["noise"]["overall"],
                "test_split": summary["test_split"],
            }
            for role, summary in summaries.items()
        },
    }


# ---------------------------------------------------------------------------
# CLI (the operator recipe runs this)
# ---------------------------------------------------------------------------


def _optional(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    return None if not text or text.lower() == _NONE else text


def _import_callable(spec: str | None, role: str) -> Runner | None:
    """A runner/judge named as ``module:callable`` inside the installed package only.

    A recipe parameter must never become a way to import arbitrary code, so a
    module outside RUNNER_MODULE_PREFIX is refused by name, before any import.
    """
    if spec is None:
        return None
    module_name, _, attribute = spec.partition(":")
    if not module_name or not attribute:
        raise ReplayError(f"{role}_unresolvable", f"{spec[:200]} (expected module:callable)")
    if not module_name.startswith(RUNNER_MODULE_PREFIX):
        raise ReplayError(f"{role}_outside_package", f"{spec[:200]} (allowed: {RUNNER_MODULE_PREFIX}*)")
    try:
        found = getattr(importlib.import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        raise ReplayError(f"{role}_unresolvable", f"{spec[:200]}:{type(exc).__name__}") from exc
    if not callable(found):
        raise ReplayError(f"{role}_unresolvable", f"{spec[:200]}:not_callable")
    return found


def _parse_cost(value: Any) -> float | None:
    text = _optional(value)
    if text is None:
        return None
    try:
        cost = float(text)
    except ValueError as exc:
        raise ReplayError("max_cost_invalid", text[:80]) from exc
    if not math.isfinite(cost) or cost < 0:
        raise ReplayError("max_cost_invalid", text[:80])
    return cost


def _parse_lenses(value: Any) -> tuple[str, ...] | None:
    text = _optional(value)
    if text is None or text.lower() == "all":
        return None
    return tuple(part.strip() for part in text.split(",") if part.strip())


def _required(value: Any, name: str) -> str:
    text = _optional(value)
    if text is None:
        raise ReplayError("argument_missing", name)
    return text


def _cli(args: argparse.Namespace) -> dict[str, Any]:
    target = reviewer_eval._resolve_target(args.repo)
    workspace = open_workspace(target)
    workers = None if args.workers <= 0 else args.workers
    if args.mode == "compare":
        return compare_runs(
            workspace,
            baseline=_required(args.against, "--against"),
            replicate=_required(args.replicate_run, "--replicate-run"),
            candidate=_required(args.run_id, "--run-id"),
        )
    overrides = _read_texts_file(args.texts) if _optional(args.texts) else None
    against = _optional(args.against)
    if args.mode == "seeded":
        # The tracked fixtures, never the repository's history: no corpus load.
        for flag, value in (("--against", against), ("--judge", _optional(args.judge))):
            if value is not None:
                raise ReplayError("argument_unexpected", f"{flag} with --mode seeded")
        return run_seeded(
            workspace=workspace, run_id=_required(args.run_id, "--run-id"),
            runner=_import_callable(_optional(args.runner), "runner"), model=_optional(args.model),
            texts=merge_texts(default_texts(), overrides), lenses=_parse_lenses(args.lenses),
            replicate=args.replicate, sample=args.sample, max_cost=_parse_cost(args.max_cost),
            unit_costs=ledger_unit_costs(target.root), resume=args.resume == "yes", max_workers=workers,
        )
    if _optional(args.model) is not None:
        raise ReplayError("argument_unexpected", f"--model with --mode {args.mode}")
    if args.mode == "tune":
        if against is None:
            raise ReplayError("argument_missing", "--against (the baseline run a tuning run changes)")
        texts = merge_texts(load_run(workspace, against)["texts"], overrides)
    else:
        if against is not None:
            raise ReplayError("argument_unexpected", f"--against with --mode {args.mode}")
        texts = merge_texts(default_texts(), overrides)
    max_cost = _parse_cost(args.max_cost)
    corpus = load_corpus(target.root, max_workers=workers)
    unit_costs = ledger_unit_costs(target.root)
    if args.mode == "plan":
        report = plan_replay(
            corpus["cases"], workspace=workspace, texts=texts, lenses=_parse_lenses(args.lenses),
            replicate=args.replicate, sample=args.sample, max_cost=max_cost, unit_costs=unit_costs,
        )
    else:
        report = run_replay(
            corpus["cases"], workspace=workspace, run_id=_required(args.run_id, "--run-id"),
            runner=_import_callable(_optional(args.runner), "runner"), texts=texts,
            lenses=_parse_lenses(args.lenses), replicate=args.replicate, sample=args.sample,
            max_cost=max_cost, unit_costs=unit_costs,
            judge=_import_callable(_optional(args.judge), "judge"),
            resume=args.resume == "yes", against=against, max_workers=workers,
        )
    return {**report, "corpus_excluded": corpus["excluded"]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.reviewer_eval_replay",
        description="Replay reviewer lenses on historic cases to test one instruction or rule change.",
    )
    parser.add_argument("--repo", default=".", help="repository root (default: the working directory)")
    parser.add_argument("--mode", choices=MODES, default="plan")
    parser.add_argument("--run-id", default=_NONE, help="run to start/continue; the candidate in compare")
    parser.add_argument("--against", default=_NONE, help="baseline run (tune, compare)")
    parser.add_argument("--replicate-run", default=_NONE, help="unchanged replicate of the baseline (compare)")
    parser.add_argument("--replicate", type=int, default=0, help="replicate index of a baseline run")
    parser.add_argument("--sample", type=int, default=0, help="N cases in case-id sha256 order (0 = all)")
    parser.add_argument("--max-cost", default=_NONE, help="USD limit for this invocation ('none' = no limit)")
    parser.add_argument("--lenses", default="all", help="comma-separated lenses or 'all'")
    parser.add_argument("--texts", default=_NONE, help="JSON {lens_instructions, development_rules} overrides")
    parser.add_argument("--runner", default=_NONE, help="reviewer runner as module:callable")
    parser.add_argument("--model", default=_NONE, help="reviewer model the runner launches (seeded)")
    parser.add_argument("--judge", default=_NONE, help="optional judge as module:callable")
    parser.add_argument("--resume", choices=("no", "yes"), default="no")
    parser.add_argument("--continue", dest="resume", action="store_const", const="yes",
                        help="continue a partial run with its unfinished cases only")
    parser.add_argument("--workers", type=int, default=0, help="threads (0 = from cpu count)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = _cli(args)
    except reviewer_eval.ReviewerEvalError as exc:
        if isinstance(exc, ReplayError):
            reason, detail = exc.reason, exc.detail
        else:
            reason, _sep, detail = str(exc).partition(":")
        print(json.dumps({"ok": False, "schema_id": SCHEMA_ID, "reason": reason, "detail": detail}, sort_keys=True))
        return 2
    print(json.dumps({"ok": True, **report}, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
