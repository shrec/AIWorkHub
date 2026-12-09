"""NF-2026-01159: a manager correction re-runs a failed host validation stage.

The persisted host-stage result is keyed on the manager correction it ran with
(``patch_sha256``, ``""`` for none) as well as the implementation and the
canonical base. A failed stage plus a correction is therefore not final: the
stage re-runs on a candidate tree with the patch applied. Without a correction
a failed stage still refuses ``host_validation_stage_failed`` and never re-runs.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import host_validation_stage as hvs

REQUEST = "req_nf01159_0123456789"
TASK = "TASK_NF01159"
NEW_TEST = "tests/test_new.py"
RED = b"def test_n():\n    assert 0\n"
GREEN = b"def test_n():\n    assert 1\n"
CARD = {"task_id": TASK, "host_commands": [["python", "-m", "pytest", "-q", NEW_TEST]]}
EVIDENCE = {"changed_path_hashes": {NEW_TEST: "0" * 64}}
FIX = (
    f"--- a/{NEW_TEST}\n"
    f"+++ b/{NEW_TEST}\n"
    "@@ -1,2 +1,2 @@\n"
    " def test_n():\n"
    "-    assert 0\n"
    "+    assert 1\n"
)
# Context that is not in the candidate: the patch cannot apply.
STALE = (
    f"--- a/{NEW_TEST}\n"
    f"+++ b/{NEW_TEST}\n"
    "@@ -1,2 +1,2 @@\n"
    " def test_other():\n"
    "-    assert 0\n"
    "+    assert 1\n"
)
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _poll(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(predicate())


def _superseded(directory: Path) -> list[Path]:
    return sorted(directory.glob("result.superseded.*.json"))


def _workspace(root: Path) -> SimpleNamespace:
    candidate = root / "candidate"
    (candidate / "tests").mkdir(parents=True, exist_ok=True)
    (candidate / NEW_TEST).write_bytes(RED)
    return SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=(NEW_TEST,),
        repo=root,
        home=root / "home",
    )


class _Stage:
    """The real stage on a fake full tree, rebuilt RED from the sealed candidate each run."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tree = root / "cand_tree"
        self.calls: list[dict] = []
        self.runs: list[bytes] = []
        self.db = root / "runtime" / "hub.sqlite"

    def build_candidate(self) -> hvs.TreeHandle:
        (self.tree / "tests").mkdir(parents=True, exist_ok=True)
        (self.tree / NEW_TEST).write_bytes(RED)
        return hvs.TreeHandle(path=self.tree, record={}, changed=lambda: [], cleanup=lambda: None)

    def ops(self) -> hvs.TreeOps:
        def build_base():
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(build_candidate=self.build_candidate, build_base=build_base)

    def runner(self, argv, cwd):
        data = (Path(cwd) / NEW_TEST).read_bytes()
        self.runs.append(data)
        green = data == GREEN
        return {
            "argv": list(argv),
            "returncode": 0 if green else 1,
            "timed_out": False,
            "stdout_tail": (
                "1 passed in 0.01s\n"
                if green
                else f"FAILED {NEW_TEST}::test_n - assert 0\n1 failed in 0.01s\n"
            ),
            "stderr_tail": "",
        }

    def __call__(self, **kwargs):
        self.calls.append(dict(kwargs))
        kwargs.update(
            tree_ops=self.ops(),
            runner=self.runner,
            python="python",
            db_path=self.db,
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )
        return _REAL_RUN_HOST_STAGE(**kwargs)


@pytest.fixture
def stage(tmp_path, monkeypatch):
    fake = _Stage(tmp_path)
    monkeypatch.setattr(hvs, "run_host_stage", fake)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda *_a, **_kw: fake.ops())
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: fake.db)
    yield fake
    marker = hvs.stage_dir(tmp_path, REQUEST) / hvs.RUNNING_FILE
    assert _poll(lambda: not marker.exists())


def _settle(root: Path) -> dict:
    directory = hvs.stage_dir(root, REQUEST)
    marker = directory / hvs.RUNNING_FILE
    assert _poll(lambda: (directory / hvs.RESULT_FILE).exists() and not marker.exists())
    result = hvs.read_result(root, REQUEST)
    assert result is not None
    return result


def _failed_stage_without_correction(root: Path, workspace) -> dict:
    assert hvs.accept_step(root, CARD, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    result = _settle(root)
    assert result["state"] == "failed", result
    assert result[hvs.CORRECTION_DIGEST_FIELD] == ""
    return result


# ------------------------------------------------ the measured NF-2026-01152 case


def test_failed_stage_plus_fixing_correction_reruns_passes_and_then_accepts(tmp_path, stage):
    workspace = _workspace(tmp_path)
    _failed_stage_without_correction(tmp_path, workspace)
    directory = hvs.stage_dir(tmp_path, REQUEST)
    failed_raw = (directory / hvs.RESULT_FILE).read_bytes()
    # The stale failure is final without a correction: refused, never re-run.
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == (
        "host_validation_stage_failed"
    )
    assert len(stage.calls) == 1

    digest = hvs.manager_correction_digest(FIX)
    corrected = {"correction_patch": FIX, "correction_digest": digest}
    refusal = hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE, **corrected)
    assert refusal == hvs.PENDING_REFUSAL  # never host_validation_stage_failed
    fresh = _settle(tmp_path)
    assert len(stage.calls) == 2
    assert stage.calls[1]["correction_patch"] == FIX
    assert stage.calls[1]["correction_digest"] == digest
    assert fresh["state"] == "passed", fresh
    assert fresh[hvs.CORRECTION_DIGEST_FIELD] == digest
    assert fresh["manager_correction"] == {"patch_sha256": digest, "paths": [NEW_TEST]}
    assert stage.runs[-1] == GREEN  # the host command ran on the corrected bytes
    # The corrected file is the candidate, not a generated file joined back.
    assert fresh["generated"]["joined"] == {}
    assert (workspace.path / NEW_TEST).read_bytes() == RED
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == failed_raw  # the old failure preserved, never deleted

    # A later accept with the same correction reads that result: acceptance proceeds.
    for _ in range(2):
        assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE, **corrected) == ""
    assert len(stage.calls) == 2 and _superseded(directory) == [kept]


def test_same_failed_stage_without_a_correction_still_refuses_and_never_reruns(tmp_path, stage):
    workspace = _workspace(tmp_path)
    _failed_stage_without_correction(tmp_path, workspace)
    directory = hvs.stage_dir(tmp_path, REQUEST)
    raw = (directory / hvs.RESULT_FILE).read_bytes()
    for _ in range(2):
        assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == (
            "host_validation_stage_failed"
        )
    assert len(stage.calls) == 1
    assert (directory / hvs.RESULT_FILE).read_bytes() == raw and _superseded(directory) == []


def test_a_pre_field_failed_result_is_still_final_without_a_correction(tmp_path, stage):
    """A result written before NF-2026-01159 (no correction field) behaves exactly as before."""
    workspace = _workspace(tmp_path)
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "request_id": REQUEST,
        "state": "failed",
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: hvs.card_canonical_base_digest(tmp_path, CARD),
    }
    raw = json.dumps(payload).encode("utf-8")
    (directory / hvs.RESULT_FILE).write_bytes(raw)
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == (
        "host_validation_stage_failed"
    )
    assert stage.calls == [] and (directory / hvs.RESULT_FILE).read_bytes() == raw
    # The same pre-field failure plus a correction is not final: it re-runs.
    corrected = {"correction_patch": FIX, "correction_digest": hvs.manager_correction_digest(FIX)}
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE, **corrected) == (
        hvs.PENDING_REFUSAL
    )
    assert _settle(tmp_path)["state"] == "passed"
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == raw


# ------------------------------------------------------- fails closed, never passes


def test_a_correction_that_does_not_apply_fails_the_stage_closed(tmp_path, stage):
    workspace = _workspace(tmp_path)
    _failed_stage_without_correction(tmp_path, workspace)
    digest = hvs.manager_correction_digest(STALE)
    corrected = {"correction_patch": STALE, "correction_digest": digest}
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE, **corrected) == (
        hvs.PENDING_REFUSAL
    )
    result = _settle(tmp_path)
    assert result["state"] == "failed", result
    assert result["detail"].startswith("host_stage_correction_not_applicable:patch_context_mismatch")
    assert result[hvs.CORRECTION_DIGEST_FIELD] == digest
    assert len(stage.runs) == 1  # no host command ran on an uncorrectable tree
    # Final for that correction: refused, never re-run in a loop.
    for _ in range(2):
        assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE, **corrected) == (
            "host_validation_stage_failed"
        )
    assert len(stage.calls) == 2 and len(stage.runs) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"correction_patch": FIX, "correction_digest": "0" * 64}, id="wrong-digest"),
        pytest.param({"correction_patch": FIX}, id="patch-without-digest"),
        pytest.param({"correction_digest": "0" * 64}, id="digest-without-patch"),
    ],
)
def test_a_correction_digest_that_is_not_the_patch_refuses_by_name(tmp_path, stage, kwargs):
    workspace = _workspace(tmp_path)
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE, **kwargs) == (
        hvs.CORRECTION_MISMATCH_REFUSAL
    )
    assert stage.calls == []


def test_a_card_without_a_host_stage_ignores_the_correction(tmp_path):
    card = {"task_id": TASK}
    assert hvs.accept_step(
        tmp_path, card, REQUEST, TASK, None, {}, correction_patch=FIX, correction_digest="x"
    ) == ""


# ------------------------------------------------------------------- finality key


def _stamped(**extra) -> dict:
    return {
        "state": "failed",
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: "b" * 64,
        **extra,
    }


_FIELD = hvs.CORRECTION_DIGEST_FIELD


@pytest.mark.parametrize(
    ("extra", "correction", "final"),
    [
        pytest.param({}, "", True, id="pre-field-no-correction"),
        pytest.param({_FIELD: ""}, "", True, id="empty-no-correction"),
        pytest.param({}, "c" * 64, False, id="pre-field-with-correction"),
        pytest.param({_FIELD: "c" * 64}, "c" * 64, True, id="same-correction"),
        pytest.param({_FIELD: "c" * 64}, "d" * 64, False, id="other-correction"),
        pytest.param({_FIELD: "c" * 64}, "", False, id="correction-then-none"),
        pytest.param({_FIELD: None}, "", False, id="null-stamp"),
        pytest.param({_FIELD: 7}, "", False, id="non-string-stamp"),
    ],
)
def test_result_finality_is_keyed_on_the_correction_digest(extra, correction, final):
    assert hvs._result_is_final(_stamped(**extra), "b" * 64, correction) is final


def test_the_correction_digest_is_the_validated_patch_sha256():
    assert hvs.manager_correction_digest(FIX) == hashlib.sha256(FIX.encode("utf-8")).hexdigest()


def test_apply_correction_to_tree_refuses_what_it_cannot_apply(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    outside = "--- a/../escape.py\n+++ b/../escape.py\n@@ -1 +1 @@\n-x\n+y\n"
    with pytest.raises(hvs.HostStageCorrectionError):
        hvs.apply_correction_to_tree(tree, outside)
    with pytest.raises(hvs.HostStageCorrectionError, match="patch_target_missing"):
        hvs.apply_correction_to_tree(tree, FIX)
    assert not (tmp_path / "escape.py").exists() and list(tree.iterdir()) == []


def test_correction_anchors_on_the_sealed_candidate_and_merges_tree_drift(tmp_path):
    # NF-2026-02578: the stage tree merged canonical lines ABOVE the hunk; the
    # patch is in the sealed-candidate frame accept validated it in.
    drift = b"# canonical drift\n# two\n"
    candidate, tree = tmp_path / "candidate", tmp_path / "tree"
    for root, head in ((candidate, b""), (tree, drift)):
        (root / "tests").mkdir(parents=True)
        (root / NEW_TEST).write_bytes(head + RED)
    with pytest.raises(hvs.HostStageCorrectionError, match="patch_context_mismatch"):
        hvs.apply_correction_to_tree(tree, FIX)
    # The merge half runs native ``git merge-file`` through its one owner; probe
    # that owner (never a stub) and route the rest to the host when it cannot
    # run here (AppContainer lane: git dies, ``_merge_file`` returns None).
    from aiworkhub import promotion_merge

    probe = tmp_path / "merge_probe"
    probe.mkdir()
    (probe / "ours").write_bytes(b"x\n")
    (probe / "theirs").write_bytes(b"x\n")
    code, _ = promotion_merge._merge_file(probe, probe / "ours", b"x\n", probe / "theirs")
    if code is None:
        pytest.skip("native git merge-file requires host: it cannot run in this sandbox lane")
    assert hvs.apply_correction_to_tree(tree, FIX, candidate) == [NEW_TEST]
    assert (tree / NEW_TEST).read_bytes() == drift + GREEN
    assert (candidate / NEW_TEST).read_bytes() == RED
    (tree / NEW_TEST).write_bytes(b"def test_n():\n    assert 2\n")
    with pytest.raises(hvs.HostStageCorrectionError, match="patch_merge_conflict"):
        hvs.apply_correction_to_tree(tree, FIX, candidate)
    assert (tree / NEW_TEST).read_bytes() == b"def test_n():\n    assert 2\n"
