"""NF-2026-02523: host validation never rewrites a sealed candidate path.

A host command (here a census) that rewrites a sealed required output used to
be "generated": the stage joined the rewritten bytes into the SEALED candidate
and resealed only ``changed_path_hashes``, so the retried accept refused
``required_output_hash_mismatch`` / ``required_output_size_mismatch``. The
generated-file join now refuses every sealed path
(``sealed_candidate_path_rewritten``), new in-scope generated files still
join, and a sealed path whose candidate bytes moved fails the stage closed
(``sealed_candidate_mutated:<path>``).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import evidence_instruments
from aiworkhub import host_validation_stage as hvs
from aiworkhub import task_store

REQUEST = "req_nf02523_sealed_output"
TASK = "TASK_NF02523"
SEALED = "eval/census.json"
NEW = "eval/union.json"
ALLOWED = (SEALED, NEW)
SEALED_BYTES = b'{\n"paths": [\n"a"\n]\n}\n'
REWRITTEN = b'{\n"paths": [\n"a",\n"union2_combined/tree"\n]\n}\n'
CORRECTED = b'{\n"paths": [\n"b"\n]\n}\n'
NEW_BYTES = b'{"generated": true}\n'
COMMAND = ["python", "-m", "pytest", "-q", "tests/test_census.py"]
CARD = {"task_id": TASK, "host_commands": [COMMAND]}
FIX = (
    f"--- a/{SEALED}\n"
    f"+++ b/{SEALED}\n"
    "@@ -1,5 +1,5 @@\n"
    " {\n"
    ' "paths": [\n'
    '-"a"\n'
    '+"b"\n'
    " ]\n"
    " }\n"
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _poll(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(predicate())


class _Tree:
    """A fresh stage tree per build; its delta is measured against canonical."""

    canonical = {"tests/test_census.py": b"def test_c(): pass\n"}

    def __init__(self, root: Path, overlay: dict[str, bytes]) -> None:
        self.root = root
        shutil.rmtree(root, ignore_errors=True)
        for relative, data in {**self.canonical, **overlay}.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def changed(self) -> list[str]:
        now = {
            path.relative_to(self.root).as_posix(): _sha(path.read_bytes())
            for path in self.root.rglob("*")
            if path.is_file()
        }
        base = {relative: _sha(data) for relative, data in self.canonical.items()}
        return sorted(r for r in set(now) | set(base) if now.get(r) != base.get(r))

    def handle(self) -> hvs.TreeHandle:
        return hvs.TreeHandle(path=self.root, record={}, changed=self.changed, cleanup=lambda: None)


class _Fixture:
    """A sealed candidate (one required output), its DB seal and a census runner."""

    def __init__(self, root: Path, *, writes: dict[str, bytes], candidate_writes=None) -> None:
        self.root = root
        self.candidate = root / "candidate"
        (self.candidate / "eval").mkdir(parents=True)
        (self.candidate / SEALED).write_bytes(SEALED_BYTES)
        self.db = root / "runtime" / "task_queue.sqlite"
        self.db.parent.mkdir(parents=True)
        self.evidence = {
            "request_identity": {"request_id": REQUEST, "task_id": TASK},
            "changed_path_hashes": {SEALED: _sha(SEALED_BYTES)},
            "changed_paths": [SEALED],
        }
        card = {
            "task_id": TASK,
            "allowed_writes": list(ALLOWED),
            "terminal_review": {"substatus": "review_ready", "evidence": self.evidence},
        }
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(task_store.SCHEMA)
            conn.execute(
                "INSERT INTO tasks (task_id, card_json, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (TASK, json.dumps(card), "t0", "t0"),
            )
            conn.commit()
        finally:
            conn.close()
        self.writes = writes
        self.candidate_writes = candidate_writes or {}
        self.seen: list[bytes] = []
        self.builds = 0

    def ops(self) -> hvs.TreeOps:
        def build_candidate() -> hvs.TreeHandle:
            self.builds += 1
            sealed = {SEALED: (self.candidate / SEALED).read_bytes()}
            return _Tree(self.root / f"tree{self.builds}", sealed).handle()

        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(
            build_candidate=build_candidate, build_base=build_base, candidate_paths=(SEALED,)
        )

    def runner(self, argv, cwd):
        self.seen.append((Path(cwd) / SEALED).read_bytes())
        for relative, data in self.writes.items():
            (Path(cwd) / relative).write_bytes(data)
        for relative, data in self.candidate_writes.items():
            (self.candidate / relative).write_bytes(data)
        return {
            "argv": list(argv),
            "returncode": 0,
            "timed_out": False,
            "stdout_tail": "1 passed in 0.01s\n",
            "stderr_tail": "",
        }

    def run(self, **kwargs) -> dict:
        spec = hvs.parse_host_spec(CARD)
        assert spec is not None
        return hvs.run_host_stage(
            repo_root=self.root,
            request_id=REQUEST,
            task_id=TASK,
            spec=spec,
            tree_ops=self.ops(),
            base_oid="b" * 40,
            candidate_root=self.candidate,
            allowed_writes=ALLOWED,
            db_path=self.db,
            runner=self.runner,
            python="python",
            cpu_capacity=4,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
            **kwargs,
        )

    def sealed_evidence(self) -> dict:
        conn = sqlite3.connect(self.db)
        try:
            raw = conn.execute("SELECT card_json FROM tasks").fetchone()[0]
        finally:
            conn.close()
        return json.loads(raw)["terminal_review"]["evidence"]

    def events(self) -> list[tuple[str, dict]]:
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute("SELECT event, payload_json FROM task_events").fetchall()
        finally:
            conn.close()
        return [(event, json.loads(payload)) for event, payload in rows]

    def audit(self) -> dict:
        evidence = self.sealed_evidence()
        required = [{"path": SEALED, "sha256": _sha(SEALED_BYTES), "bytes": len(SEALED_BYTES)}]
        return evidence_instruments.review_evidence_audit(
            self.root,
            self.candidate,
            changed_paths=evidence["changed_paths"],
            stored_hashes=evidence["changed_path_hashes"],
            required_outputs=required,
        )


def _mismatch(audit: dict) -> list[str]:
    return [
        b
        for b in audit["blockers"]
        if b.startswith(("required_output_hash_mismatch", "required_output_size_mismatch"))
    ]


# ------------------------------------------------------------- reproduction


def test_reproduction_an_unsealed_join_breaks_the_required_output_audit(tmp_path):
    """The pre-fix path: a sealed output treated as generated is joined and resealed."""
    fx = _Fixture(tmp_path, writes={})
    tree = _Tree(tmp_path / "tree", {SEALED: REWRITTEN})
    # Without the sealed set (the old partition) the rewritten output is "joinable".
    joinable, _outside, refused = hvs.partition_generated({SEALED: _sha(REWRITTEN)}, ALLOWED)
    assert joinable == {SEALED: _sha(REWRITTEN)} and refused == {}
    hvs.join_and_reseal(
        fx.candidate,
        tree.root,
        joinable,
        reseal=lambda changes, event, absent=(): hvs.reseal_generated(
            fx.db, TASK, REQUEST, changes, event=event, absent=absent
        ),
    )
    # changed_path_hashes followed the rewrite, the required-output record did not.
    assert fx.sealed_evidence()["changed_path_hashes"][SEALED] == _sha(REWRITTEN)
    audit = fx.audit()
    assert audit["status"] == "fail"
    assert _mismatch(audit) == [
        f"required_output_hash_mismatch:{SEALED}",
        f"required_output_size_mismatch:{SEALED}",
    ]


# -------------------------------------------------------------- the partition


def test_partition_refuses_a_sealed_path_and_still_joins_a_new_file():
    joinable, outside, refused = hvs.partition_generated(
        {SEALED: "a" * 64, NEW: "b" * 64, "build/x.bin": "c" * 64},
        ALLOWED,
        sealed=[SEALED],
    )
    assert joinable == {NEW: "b" * 64}
    assert outside == ["build/x.bin"]
    assert refused == {SEALED: hvs.SEALED_REWRITE_REFUSAL}
    # A sealed deletion is refused under the same name, never joined.
    _j, _o, refused = hvs.partition_generated({SEALED: None}, ALLOWED, sealed=[SEALED])
    assert refused == {SEALED: hvs.SEALED_REWRITE_REFUSAL}


# --------------------------------------------------------- the fixed stage


def test_a_census_rewriting_a_sealed_output_is_refused_and_the_seal_holds(tmp_path):
    fx = _Fixture(tmp_path, writes={SEALED: REWRITTEN, NEW: NEW_BYTES})
    result = fx.run()

    assert result["state"] == "passed", result
    generated = result["generated"]
    assert generated["refused"] == {SEALED: hvs.SEALED_REWRITE_REFUSAL}
    assert SEALED not in generated["joined"]
    # A genuinely new in-scope file still joins and reseals exactly as before.
    assert generated["joined"] == {NEW: _sha(NEW_BYTES)}
    assert (fx.candidate / NEW).read_bytes() == NEW_BYTES
    events = fx.events()
    assert [event for event, _ in events] == [hvs.GENERATED_JOINED_EVENT]
    assert events[0][1]["joined"] == {NEW: _sha(NEW_BYTES)}  # the sealed path never resealed
    # Every sealed path's candidate bytes equal the sealed changed_path_hashes.
    evidence = fx.sealed_evidence()
    assert evidence["changed_path_hashes"][SEALED] == _sha(SEALED_BYTES)
    for relative, digest in evidence["changed_path_hashes"].items():
        assert _sha((fx.candidate / relative).read_bytes()) == digest
    audit = fx.audit()
    assert audit["status"] == "pass", audit
    assert _mismatch(audit) == []


def test_the_retried_accept_passes_the_evidence_audit(tmp_path, monkeypatch):
    fx = _Fixture(tmp_path, writes={SEALED: REWRITTEN})
    real = hvs.run_host_stage

    def stage(**kwargs):
        kwargs.update(
            tree_ops=fx.ops(),
            runner=fx.runner,
            python="python",
            db_path=fx.db,
            cpu_capacity=4,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )
        return real(**kwargs)

    monkeypatch.setattr(hvs, "run_host_stage", stage)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda *_a, **_kw: fx.ops())
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: fx.db)
    workspace = SimpleNamespace(
        base_oid="b" * 40, path=fx.candidate, allowed_writes=ALLOWED, repo=tmp_path, home=tmp_path
    )
    evidence = fx.sealed_evidence()

    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, evidence) == hvs.PENDING_REFUSAL
    directory = hvs.stage_dir(tmp_path, REQUEST)
    assert _poll(
        lambda: (directory / hvs.RESULT_FILE).exists()
        and not (directory / hvs.RUNNING_FILE).exists()
    )
    # The second accept proceeds, and the audit (unchanged: still the gate) passes.
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, evidence) == ""
    result = hvs.read_result(tmp_path, REQUEST)
    assert result["generated"]["refused"] == {SEALED: hvs.SEALED_REWRITE_REFUSAL}
    assert (fx.candidate / SEALED).read_bytes() == SEALED_BYTES
    audit = fx.audit()
    assert audit["status"] == "pass", audit
    assert _mismatch(audit) == []


@pytest.mark.parametrize("corrected", [False, True])
def test_promoted_bytes_are_the_corrected_bytes_only_with_a_correction(tmp_path, corrected):
    fx = _Fixture(tmp_path, writes={SEALED: REWRITTEN})
    kwargs = (
        {"correction_patch": FIX, "correction_digest": hvs.manager_correction_digest(FIX)}
        if corrected
        else {}
    )
    result = fx.run(**kwargs)

    assert result["state"] == "passed", result
    # The correction is applied to the tree BEFORE the snapshot (NF-2026-01159):
    # the host command ran on the corrected bytes, never on a joined rewrite.
    assert fx.seen == [CORRECTED if corrected else SEALED_BYTES]
    assert result["generated"]["refused"] == {SEALED: hvs.SEALED_REWRITE_REFUSAL}
    assert result["generated"]["joined"] == {}
    assert fx.events() == []
    # The sealed candidate keeps its sealed bytes; promotion applies the
    # correction to them, so the promoted bytes are the corrected ones.
    assert (fx.candidate / SEALED).read_bytes() == SEALED_BYTES
    promoted = tmp_path / "promoted"
    shutil.copytree(fx.candidate, promoted)
    if corrected:
        assert result["manager_correction"]["paths"] == [SEALED]
        hvs.apply_correction_to_tree(promoted, FIX)
    assert (promoted / SEALED).read_bytes() == (CORRECTED if corrected else SEALED_BYTES)


def test_a_mutated_sealed_candidate_fails_closed_without_resealing(tmp_path):
    fx = _Fixture(
        tmp_path, writes={NEW: NEW_BYTES}, candidate_writes={SEALED: REWRITTEN}
    )
    result = fx.run()

    assert result["state"] == "failed", result
    assert result["detail"] == f"{hvs.SEALED_MUTATED_DETAIL}:{SEALED}"
    assert result["sealed_candidate_mutated"] == SEALED
    # Nothing was joined or resealed: the seal still names the sealed bytes.
    assert result["generated"]["joined"] == {}
    assert result["generated"]["not_joined"] == [NEW]
    assert not (fx.candidate / NEW).exists()
    assert fx.events() == []
    assert fx.sealed_evidence()["changed_path_hashes"] == {SEALED: _sha(SEALED_BYTES)}
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_failed"
