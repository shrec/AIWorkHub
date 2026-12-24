"""NF-2026-03062: the concurrency signal follows the changed code, not only the path.

A production path naming thread/queue/process_launcher/... floored the card at
``high`` even when no changed line came near a concurrency primitive. The path
marker stays the default; coordinator-measured diff evidence, bound to the
sha256 of the decided bytes, may clear it -- identically at review_ready, in
the accept preview and at accept -- and nothing else changes.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

from aiworkhub import process_launcher
from aiworkhub import process_launcher_accept_review as accept_review
from aiworkhub import quality_evidence as qe
from aiworkhub.process_launcher_acceptance import changed_path_hashes

PATH = "src/widgets/process_launcher_demo.py"

PLAIN_BEFORE = (
    '"""Demo module."""\n\n\ndef total(values):\n    result = 0\n'
    "    for value in values:\n        result += value\n    return result\n"
)
PLAIN_AFTER = (
    '"""Demo module."""\n\n\ndef total(values):\n    result = 0.0\n'
    "    for value in values:\n        result += value * 1.0\n    return result\n"
)
LOCK_BEFORE = (
    "class Counter:\n    def bump(self):\n        with self._lock:\n"
    "            self.n += 1\n            return self.n\n"
)
LOCK_AFTER = LOCK_BEFORE.replace("self.n += 1", "self.n += 2")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _trees(tmp_path: Path, before: Any, after: Any) -> tuple[Path, Path]:
    repo, candidate = tmp_path / "repo", tmp_path / "candidate"
    for root, content in ((repo, before), (candidate, after)):
        root.mkdir(parents=True, exist_ok=True)
        if content is None:
            continue
        target = root / PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    config = repo / ".aiworkhub" / "quality.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"checks": []}), encoding="utf-8")
    return repo, candidate


def _three_tiers(tmp_path: Path, card: dict[str, Any], before: Any, after: Any) -> dict[str, Any]:
    """review_ready's gate, then the preview's and the accept's derivation of it."""
    repo, candidate = _trees(tmp_path, before, after)
    gate = qe.run_review_ready_quality_gate(
        candidate, card=card, changed_paths=[PATH], canonical_repo=repo
    )
    observation = gate["review_risk_profile"]
    sealed_hashes = changed_path_hashes(SimpleNamespace(path=candidate), [PATH])  # type: ignore[arg-type]
    sealed = {
        **card,
        "terminal_review": {
            "evidence": {
                "changed_paths": [PATH],
                "changed_path_hashes": sealed_hashes,
                "quality_gate": {"review_risk_profile": observation},
            }
        },
    }
    preview, preview_signals = accept_review.derive_effective_risk_profile(
        repo, sealed, [PATH], requested_risk_tier=None, decided_path_hashes=sealed_hashes
    )
    accept, accept_signals = accept_review.derive_effective_risk_profile(
        repo,
        sealed,
        [PATH],
        requested_risk_tier=None,
        destructive_checks=[],
        decided_path_hashes=accept_review.decided_candidate_path_hashes(
            SimpleNamespace(path=candidate), [PATH]
        ),
    )
    return {
        "repo": repo,
        "candidate": candidate,
        "sealed": sealed,
        "observation": observation,
        "preview": preview,
        "preview_signals": preview_signals,
        "accept": accept,
        "accept_signals": accept_signals,
    }


def _assert_three_tiers_equal(run: dict[str, Any]) -> None:
    observation, preview, accept = run["observation"], run["preview"], run["accept"]
    assert observation["error"] == ""
    assert observation["effective_tier"] == preview["effective_tier"] == accept["effective_tier"]
    assert (
        observation["required_reviewer_lenses"]
        == list(preview["required_reviewer_lenses"])
        == list(accept["required_reviewer_lenses"])
    )
    assert observation["signals"] == run["preview_signals"] == run["accept_signals"]


def _clean_evidence(*paths: str) -> dict[str, Any]:
    return {
        "schema_id": qe.CONCURRENCY_EVIDENCE_SCHEMA_ID,
        "paths": {
            path: {"sha256": "a" * 64, "touches_primitive": False, "error": ""} for path in paths
        },
    }


# ---- the clearing case, three tiers equal ----------------------------------


def test_no_primitive_change_clears_concurrency_at_all_three_tiers(
    tmp_path: Path, production_cards  # noqa: F811
) -> None:
    card = production_cards.card(allowed_writes=[PATH])
    # Create-time tier is DERIVED (origin "derived"), so it is no floor.
    assert qe.declared_risk_tier_floor(card) == ""
    run = _three_tiers(tmp_path, card, PLAIN_BEFORE, PLAIN_AFTER)

    record = run["observation"]["concurrency_evidence"]["paths"][PATH]
    assert record == {
        "sha256": _sha(PLAIN_AFTER.encode("utf-8")),
        "touches_primitive": False,
        "error": "",
    }
    assert "concurrency" not in run["observation"]["signals"]
    _assert_three_tiers_equal(run)
    assert run["observation"]["effective_tier"] != qe.RISK_HIGH

    # Without evidence (every create-time / diff-less caller) it is today's high.
    today, today_signals = accept_review.derive_effective_risk_profile(
        run["repo"], card, [PATH], requested_risk_tier=None
    )
    assert "concurrency" in today_signals
    assert today["effective_tier"] == qe.RISK_HIGH
    assert "concurrency" in qe.derive_risk_signals(card, [PATH])


# ---- the signal stays when the change touches a primitive ------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (PLAIN_BEFORE, PLAIN_AFTER + "\nimport subprocess\n"),
        ("import asyncio\n\n" + PLAIN_BEFORE, PLAIN_BEFORE),
        (LOCK_BEFORE, LOCK_AFTER),
    ],
    ids=["added_line", "removed_line", "hunk_context_only"],
)
def test_primitive_in_added_removed_or_context_keeps_the_signal(
    tmp_path: Path, production_cards, before: str, after: str  # noqa: F811
) -> None:
    assert qe.concurrency_diff_touches_primitive(before, after) is True
    run = _three_tiers(tmp_path, production_cards.card(allowed_writes=[PATH]), before, after)
    record = run["observation"]["concurrency_evidence"]["paths"][PATH]
    assert record["touches_primitive"] is True
    assert record["error"] == ""
    assert "concurrency" in run["observation"]["signals"]
    _assert_three_tiers_equal(run)
    assert run["observation"]["effective_tier"] == qe.RISK_HIGH


def test_context_reaches_ten_lines_and_no_further() -> None:
    filler = "".join(f"value_{index} = {index}\n" for index in range(30))
    near_before = "with self._lock:\n" + filler[:60] + "x = 1\n"
    far_before = "with self._lock:\n" + filler + "x = 1\n"
    assert near_before.count("\n") <= qe.CONCURRENCY_DIFF_CONTEXT_LINES + 1
    assert qe.concurrency_diff_touches_primitive(near_before, near_before.replace("x = 1", "x = 2"))
    assert not qe.concurrency_diff_touches_primitive(
        far_before, far_before.replace("x = 1", "x = 2")
    )
    assert not qe.concurrency_diff_touches_primitive(far_before, far_before)


@pytest.mark.parametrize(
    "line",
    [
        "with lock:",
        "self._lock.acquire()",
        "worker = threading.Thread(target=run)",
        "    await reply",
        "pool = ThreadPoolExecutor(max_workers=2)",
        "proc = subprocess.Popen(argv)",
        "std::mutex guard;",
        "std::atomic<int> hits;",
        "volatile int flag;",
        "os.replace(tmp, final)",
        "os.kill(pid, 9)",
        "signal.signal(signal.SIGTERM, stop)",
        "ready = Condition()",
        "done = Event()",
        "PRAGMA busy_timeout = 5000",
        "conn.execute('BEGIN IMMEDIATE')",
        "fd = os.open(p, os.O_CREAT | os.O_EXCL)",
        "msvcrt.locking(fd, mode, 1)",
        "ch := make(chan int)",
        "synchronized (this) {",
        "Interlocked.Increment(ref n);",
        "final iso = Isolate.spawn(entry, port);",
        "with FileLock(path):",
        "pool = ThreadPool(4)",
        "PriorityQueue<int> q;",
        "var lockFile = open(p);",
        "client = AsyncClient()",
        "QMutexLocker guard(&m_mutex);",
        "QtConcurrent::run(job);",
        "std::jthread worker{run};",
        "flag.store(1, std::memory_order_release);",
    ],
)
def test_primitive_vocabulary_matches(line: str) -> None:
    assert qe.concurrency_diff_touches_primitive("", line + "\n") is True


@pytest.mark.parametrize(
    "line",
    ["block = clock()", "prevent(x)", "isolated = True", "asynchronous_note = 1",
     "the condition holds", "blocking_checks = []", "class CodeBlock: ...", "Asynchronous note"],
)
def test_ordinary_words_are_not_primitives(line: str) -> None:
    assert qe.concurrency_diff_touches_primitive("", line + "\n") is False


# ---- fail closed to the path marker ----------------------------------------


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        (PLAIN_BEFORE, None, "path_absent_or_link"),  # deleted
        (None, PLAIN_AFTER, "path_absent_or_link"),  # new / renamed-to
        (PLAIN_BEFORE, b"\x00\x01binary", "binary"),
        (PLAIN_BEFORE, b"\xff\xfe not utf-8", "unreadable_encoding"),
    ],
    ids=["deleted", "new_from_rename", "binary", "unreadable"],
)
def test_unmeasurable_change_keeps_the_marker(
    tmp_path: Path, before: Any, after: Any, reason: str, production_cards  # noqa: F811
) -> None:
    plain = production_cards.card()
    repo, candidate = _trees(tmp_path, before, after)
    evidence = qe.measure_concurrency_evidence(repo, candidate, changed_paths=[PATH])
    record = evidence["paths"][PATH]
    assert record["touches_primitive"] is None
    assert record["error"].startswith(reason)
    assert "concurrency" in qe.derive_risk_signals(
        plain, [PATH], concurrency_evidence=evidence
    )


@pytest.mark.parametrize("cap", ["CONCURRENCY_EVIDENCE_MAX_BYTES", "CONCURRENCY_EVIDENCE_MAX_LINES"])
def test_truncated_diff_keeps_the_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str, production_cards  # noqa: F811
) -> None:
    plain = production_cards.card()
    monkeypatch.setattr(qe, cap, 3)
    repo, candidate = _trees(tmp_path, PLAIN_BEFORE, PLAIN_AFTER)
    evidence = qe.measure_concurrency_evidence(repo, candidate, changed_paths=[PATH])
    assert evidence["paths"][PATH]["error"].startswith("diff_truncated")
    assert "concurrency" in qe.derive_risk_signals(
        plain, [PATH], concurrency_evidence=evidence
    )


def test_path_leaving_the_root_is_never_measured(
    tmp_path: Path, production_cards  # noqa: F811
) -> None:
    plain = production_cards.card()
    repo, candidate = _trees(tmp_path, PLAIN_BEFORE, PLAIN_AFTER)
    for root in (repo, candidate):
        (root.parent / "thread_outside.py").write_text("x = 1\n", encoding="utf-8")
    outside = "../thread_outside.py"
    with pytest.raises(qe.ConcurrencyEvidenceError, match="path_outside_root"):
        qe._concurrency_side_text(repo, outside)
    assert "concurrency" in qe.derive_risk_signals(plain, [f"src/{outside}"])


def test_helper_error_keeps_the_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, production_cards  # noqa: F811
) -> None:
    plain = production_cards.card()

    def _boom(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(qe, "concurrency_diff_touches_primitive", _boom)
    repo, candidate = _trees(tmp_path, PLAIN_BEFORE, PLAIN_AFTER)
    evidence = qe.measure_concurrency_evidence(repo, candidate, changed_paths=[PATH])
    assert evidence["paths"][PATH]["error"] == "helper_error:RuntimeError"
    assert "concurrency" in qe.derive_risk_signals(
        plain, [PATH], concurrency_evidence=evidence
    )


def test_missing_mismatched_or_corrected_evidence_keeps_the_marker(
    tmp_path: Path, production_cards  # noqa: F811
) -> None:
    run = _three_tiers(
        tmp_path, production_cards.card(allowed_writes=[PATH]), PLAIN_BEFORE, PLAIN_AFTER
    )
    repo, sealed = run["repo"], run["sealed"]
    good = sealed["terminal_review"]["evidence"]["changed_path_hashes"]
    assert "concurrency" not in run["accept_signals"]

    def signals_for(card: dict[str, Any], decided: Any) -> list[str]:
        _profile, signals = accept_review.derive_effective_risk_profile(
            repo, card, [PATH], requested_risk_tier=None, destructive_checks=[],
            decided_path_hashes=decided,
        )
        return signals

    # No evidence persisted (e.g. a card finalized before this change).
    bare = json.loads(json.dumps(sealed))
    bare["terminal_review"]["evidence"]["quality_gate"]["review_risk_profile"].pop(
        "concurrency_evidence"
    )
    assert "concurrency" in signals_for(bare, good)
    # A profile that recorded an error is not evidence.
    errored = json.loads(json.dumps(sealed))
    errored["terminal_review"]["evidence"]["quality_gate"]["review_risk_profile"]["error"] = "x"
    assert "concurrency" in signals_for(errored, good)
    # The bound hash differs from the bytes being decided, or is absent.
    assert "concurrency" in signals_for(sealed, {PATH: "0" * 64})
    assert "concurrency" in signals_for(sealed, {})
    assert "concurrency" in signals_for(sealed, {PATH: None})
    # No decided bytes at all: hand-promotion verifier, manager correction.
    assert "concurrency" in signals_for(sealed, None)
    # Bytes rewritten after review_ready (what a manager correction does).
    (run["candidate"] / PATH).write_bytes(b"result = 42\n")
    corrected = accept_review.decided_candidate_path_hashes(
        SimpleNamespace(path=run["candidate"]), [PATH]
    )
    assert "concurrency" in signals_for(sealed, corrected)


@pytest.mark.parametrize("correction", [None, {"patch": "--- a\n+++ b\n"}])
def test_accept_preview_binds_sealed_hashes_unless_a_correction_is_previewed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, correction: Any
) -> None:
    hashes = {PATH: "b" * 64}
    card = {
        "task_id": "needfix-NF-2026-03062",
        "terminal_review": {"evidence": {"changed_paths": [PATH], "changed_path_hashes": hashes}},
    }
    seen: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def _spy(repo: Any, spied_card: Any, changed: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        raise _Stop("stop")

    monkeypatch.setattr(accept_review, "derive_effective_risk_profile", _spy)
    monkeypatch.setattr(accept_review, "accept_in_flight", lambda *a, **k: None)
    monkeypatch.setattr(process_launcher, "_parse_card", lambda raw, task_id: card)

    class _Manager:
        repo = tmp_path

        def _show_task(self, task_id: str) -> dict[str, Any]:
            return card

    overrides = {} if correction is None else {"manager_correction": correction}
    answer = accept_review.accept_preview(_Manager(), "task-1", "req-1", **overrides)
    assert answer["error"].startswith("risk_profile_unavailable:_Stop")
    assert seen["decided_path_hashes"] == (hashes if correction is None else None)


def test_accept_review_binds_live_bytes_and_never_a_correction() -> None:
    source = inspect.getsource(accept_review.accept_review)
    assert "decided_candidate_path_hashes(workspace, changed)" in source
    assert "if manager_correction" in source


# ---- floors and every other signal are untouched ---------------------------


def test_declared_high_is_never_lowered(tmp_path: Path, production_cards) -> None:  # noqa: F811
    card = production_cards.card(allowed_writes=[PATH], risk_tier="high")
    assert qe.declared_risk_tier_floor(card) == qe.RISK_HIGH
    run = _three_tiers(tmp_path, card, PLAIN_BEFORE, PLAIN_AFTER)
    assert "concurrency" not in run["observation"]["signals"]
    _assert_three_tiers_equal(run)
    assert run["observation"]["effective_tier"] == qe.RISK_HIGH


def test_declared_lower_tier_is_stored_with_the_create_time_path_marker(
    tmp_path: Path, production_cards  # noqa: F811
) -> None:
    # Hand-off fact: create_task folds the path signals into a DECLARED tier,
    # so a declared medium on a marker path is stored (and floored) as high;
    # the evidence lowers only a DERIVED tier.
    card = production_cards.card(allowed_writes=[PATH], risk_tier="medium")
    assert qe.declared_risk_tier_floor(card) == qe.RISK_HIGH
    run = _three_tiers(tmp_path, card, PLAIN_BEFORE, PLAIN_AFTER)
    assert "concurrency" not in run["observation"]["signals"]
    _assert_three_tiers_equal(run)
    assert run["observation"]["effective_tier"] == qe.RISK_HIGH


def test_evidence_changes_no_other_signal(production_cards) -> None:  # noqa: F811
    plain = production_cards.card()
    paths = [
        PATH,
        "src/x/authority_check.py",
        "src/x/schema_migration.py",
        "src/api/handlers.py",
        "src/x/secret_store.py",
        "pyproject.toml",
    ]
    destructive = [{"status": qe.STATUS_FAILED}]
    without = qe.derive_risk_signals(plain, paths, destructive_checks=destructive)
    cleared = qe.derive_risk_signals(
        plain, paths, destructive_checks=destructive,
        concurrency_evidence=_clean_evidence(PATH),
    )
    assert "concurrency" in without
    assert set(without) - {"concurrency"} == set(cleared)
    assert {
        "authority_boundary", "schema_migration", "public_api",
        "security_sensitive", "release", "destructive_change",
    } <= set(cleared)


def test_every_marked_path_needs_clean_evidence(production_cards) -> None:  # noqa: F811
    plain = production_cards.card()
    other = "src/widgets/queue_runner.py"
    assert "concurrency" in qe.derive_risk_signals(
        plain, [PATH, other], concurrency_evidence=_clean_evidence(PATH)
    )
    assert "concurrency" not in qe.derive_risk_signals(
        plain, [PATH, other], concurrency_evidence=_clean_evidence(PATH, other)
    )
    foreign = {**_clean_evidence(PATH), "schema_id": "other"}
    assert "concurrency" in qe.derive_risk_signals(
        plain, [PATH], concurrency_evidence=foreign
    )
    assert qe.CONCURRENCY_PATH_MARKERS == (
        "thread", "concurr", "callback", "queue", "process_launcher", "worker_workspace",
    )
