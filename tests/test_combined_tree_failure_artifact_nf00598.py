"""NF-2026-00598: a combined-tree refusal keeps the evidence that names the cause.

The old refusal was ``json.dumps({blockers, failed_checks})[:4000]`` over whole
check rows: the slice cut mid-JSON and dropped the lines that named the
violation, and the full output survived nowhere but in memory. These tests pin
the replacement: the complete output is an attempt artifact whose digest the
row records, and the refusal is a bounded digest that always parses.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from aiworkhub import declared_invariants as di
from aiworkhub import quality_evidence as qe
from aiworkhub import worker_workspace


def _patch_checks(monkeypatch: pytest.MonkeyPatch, checks: list[qe.EvidenceCheck]) -> None:
    monkeypatch.setattr(qe, "run_builtin_static_checks", lambda *a, **k: [])
    monkeypatch.setattr(qe, "run_declared_checks", lambda *a, **k: list(checks))


def _fixed_checks() -> tuple[list[qe.EvidenceCheck], str]:
    big_stdout = "\n".join(f"line {i:05d} " + "x" * 60 for i in range(400))
    full = f"stdout:\n{big_stdout}\nFAILED tests/test_a.py::test_b - boom\nstderr:\nstderr-tail-marker"
    checks = [
        qe.EvidenceCheck(
            check_id="unit tests/one", kind="test", status=qe.STATUS_FAILED,
            command=("python", "-m", "pytest"), summary=full,
        ),
        qe.EvidenceCheck(
            check_id="lint", kind="lint", status=qe.STATUS_NOT_AVAILABLE,
            command=("ruff",), summary="stdout:\n\nstderr:\nruff: not found",
            error="ruff: not found",
        ),
        qe.EvidenceCheck(
            check_id="fine", kind="test", status=qe.STATUS_PASSED,
            command=("true",), summary="stdout:\nok",
        ),
    ]
    return checks, full


def test_without_artifact_dir_failed_rows_still_name_their_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks, _ = _fixed_checks()
    _patch_checks(monkeypatch, checks)
    rows = qe.run_completion_quality_gate(tmp_path)["checks"]
    assert rows[0].pop("violation_lines") == ["FAILED tests/test_a.py::test_b - boom"]
    assert rows[1].pop("violation_lines") == []
    assert rows == [check.to_dict() for check in checks]


def test_failed_rows_carry_a_complete_output_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks, full = _fixed_checks()
    _patch_checks(monkeypatch, checks)
    out = tmp_path / "artifacts"
    gate = qe.run_completion_quality_gate(tmp_path, failure_artifact_dir=out)
    assert gate["passed"] is False
    rows = {row["check_id"]: row for row in gate["checks"]}

    # A passed row is untouched.
    assert rows["fine"] == checks[2].to_dict()
    for check in checks[:2]:
        row = rows[check.check_id]
        base = check.to_dict()
        assert {k: v for k, v in row.items()
                if k not in ("failure_artifact", "violation_lines")} == base
        artifact = row["failure_artifact"]
        path = Path(artifact["path"])
        digest = hashlib.sha256(check.check_id.encode("utf-8")).hexdigest()[:12]
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in check.check_id)
        assert path == out / f"{safe}-{digest}.json"
        data = path.read_bytes()
        assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
        assert artifact["bytes"] == len(data)
        payload = json.loads(data.decode("utf-8"))
        assert payload == {
            "check_id": check.check_id,
            "status": check.status,
            "command": list(check.command),
            "summary": check.summary,
            "error": check.error,
        }
        assert len(row["violation_lines"]) <= qe.MAX_FAILURE_VIOLATION_LINES
        assert all(len(line) <= qe.MAX_FAILURE_VIOLATION_LINE_CHARS
                   for line in row["violation_lines"])

    # The complete output -- past MAX_SUMMARY_CHARS -- lives in the artifact,
    # while the row's own summary stays bounded.
    failed_payload = json.loads(Path(rows["unit tests/one"]["failure_artifact"]["path"])
                                .read_text(encoding="utf-8"))
    assert len(full) > qe.MAX_SUMMARY_CHARS
    assert failed_payload["summary"] == full
    assert "stderr-tail-marker" in failed_payload["summary"]
    assert "line 00200 " in failed_payload["summary"]
    assert len(rows["unit tests/one"]["summary"]) <= qe.MAX_SUMMARY_CHARS


def test_artifact_write_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks, _ = _fixed_checks()
    _patch_checks(monkeypatch, checks)
    plain = qe.run_completion_quality_gate(tmp_path)

    def refuse(path: Path, payload: dict) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(worker_workspace, "write_json_0600", refuse)
    gate = qe.run_completion_quality_gate(tmp_path, failure_artifact_dir=tmp_path / "a")
    assert gate["passed"] is False
    assert gate["blocking_checks"] == plain["blocking_checks"]
    rows = {row["check_id"]: row for row in gate["checks"]}
    for check in checks[:2]:
        assert rows[check.check_id]["status"] == check.status
        assert rows[check.check_id]["failure_artifact"] == {
            "error": "artifact_write_failed:OSError"
        }
    refusal = json.loads(qe.bounded_failure_refusal(gate, limit=1900))
    named = {row["check_id"]: row for row in refusal["failed_checks"]}
    assert "unit tests/one" in named
    assert named["unit tests/one"]["status"] == "failed"
    assert named["unit tests/one"]["artifact_error"] == "artifact_write_failed:OSError"


def _wide_gate() -> dict:
    blockers = [f"check-{i:02d}" for i in range(10)]
    rows = [
        {
            "check_id": check_id,
            "status": "failed",
            "summary": "s" * 4000,
            "failure_artifact": {
                "path": f"/process/attempt-artifacts/req/combined-tree/{check_id}.json",
                "sha256": "0" * 64,
                "bytes": 5000,
            },
            "violation_lines": [f"{check_id} line {n} " + "v" * 5000 for n in range(4)],
        }
        for check_id in blockers
    ]
    return {"passed": False, "blocking_checks": blockers, "checks": rows}


@pytest.mark.parametrize("limit", [256, 1024, 1900, 4000])
def test_refusal_is_bounded_parseable_ascii_and_counts_what_it_dropped(limit: int) -> None:
    gate = _wide_gate()
    text = qe.bounded_failure_refusal(gate, limit=limit)
    assert len(text) <= limit
    assert text.isascii()
    refusal = json.loads(text)
    assert set(refusal) == {
        "blockers", "failed_checks", "failed_checks_omitted", "blockers_omitted",
    }
    # Every drop is counted: nothing disappears silently.
    assert len(refusal["failed_checks"]) + refusal["failed_checks_omitted"] == 10
    assert len(refusal["blockers"]) + refusal["blockers_omitted"] == 10
    kept_ids = [row["check_id"] for row in refusal["failed_checks"]]
    assert kept_ids == gate["blocking_checks"][: len(kept_ids)]
    source = {row["check_id"]: row["violation_lines"] for row in gate["checks"]}
    for row in refusal["failed_checks"]:
        assert row["status"] == "failed"
        assert row["sha256"] == "0" * 64
        assert row["artifact"].endswith(f"{row['check_id']}.json")
        # Lines are dropped whole, never sliced.
        assert all(line in source[row["check_id"]] for line in row["violation_lines"])
        assert len(row["violation_lines"]) + row["violation_lines_omitted"] == 4
    if limit == 4000:
        # Lines go before checks: every check still fits once its lines are gone.
        assert len(refusal["failed_checks"]) == 10
        assert refusal["blockers_omitted"] == 0
    if limit == 256:
        assert refusal["failed_checks_omitted"] >= 9


def test_refusal_drops_lines_from_the_last_check_first() -> None:
    gate = _wide_gate()
    for row in gate["checks"]:
        row["violation_lines"] = [f"{row['check_id']} short {n}" for n in range(4)]
    whole = qe.bounded_failure_refusal(gate, limit=1_000_000)
    assert json.loads(whole)["failed_checks"][-1]["violation_lines_omitted"] == 0
    # One character short of the whole digest: exactly the last check's last
    # line goes, and every earlier check keeps all of its lines.
    refusal = json.loads(qe.bounded_failure_refusal(gate, limit=len(whole) - 1))
    assert len(refusal["failed_checks"]) == 10
    for kept, source in zip(refusal["failed_checks"][:-1], gate["checks"]):
        assert kept["violation_lines"] == source["violation_lines"]
        assert kept["violation_lines_omitted"] == 0
    last = refusal["failed_checks"][-1]
    assert last["violation_lines"] == gate["checks"][-1]["violation_lines"][:3]
    assert last["violation_lines_omitted"] == 1


def test_refusal_refuses_a_limit_nothing_fits() -> None:
    with pytest.raises(ValueError, match="failure_refusal_limit_too_small"):
        qe.bounded_failure_refusal(_wide_gate(), limit=10)


def test_copied_helper_members_survive_the_gate_and_refusal(tmp_path: Path) -> None:
    from test_declared_invariants import _HELPER, _repo_with_manifest

    repo = _repo_with_manifest(tmp_path)
    package = repo / "src" / "aiworkhub"
    (package / "one.py").write_text(_HELPER, encoding="utf-8")
    (package / "two.py").write_text(_HELPER, encoding="utf-8")

    report = di.check(package, repo_root=repo)
    copied = [v for v in report["violations"]
              if v["invariant"] == "copied_helpers_have_one_definition"]
    qualnames = {d.path: d.qualname for d in di.collect_definitions(package)}
    expected = {
        f"src/aiworkhub/one.py:{qualnames['src/aiworkhub/one.py']}",
        f"src/aiworkhub/two.py:{qualnames['src/aiworkhub/two.py']}",
    }
    assert {v["path"] for v in copied} == {"src/aiworkhub/one.py", "src/aiworkhub/two.py"}
    for violation in copied:
        assert expected <= set(violation["members"])
    # A violation without grouped definitions keeps today's exact shape.
    assert "members" not in di.Violation("x", "p", "d").to_dict()
    # Precondition for the gate digest below: these rows are among the first 5.
    assert all(report["violations"].index(v) < qe.MAX_FAILURE_VIOLATION_LINES for v in copied)

    gate_root = tmp_path / "gate"
    gate_root.mkdir()
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    (gate_root / "value.txt").write_text("v", encoding="utf-8")
    config = gate_root / ".aiworkhub" / "quality.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"checks": [{
        "id": "declared-invariants", "kind": "test",
        "command": [sys.executable, "-c",
                    "import sys; sys.stdout.write(open(sys.argv[1], encoding='utf-8').read()); "
                    "raise SystemExit(1)", str(report_path)],
    }]}), encoding="utf-8")
    gate = qe.run_completion_quality_gate(
        gate_root, changed_paths=["value.txt"],
        failure_artifact_dir=tmp_path / "artifacts",
    )
    assert gate["passed"] is False
    assert "declared-invariants" in gate["blocking_checks"]
    row = next(r for r in gate["checks"] if r["check_id"] == "declared-invariants")
    artifact = Path(row["failure_artifact"]["path"])
    assert row["failure_artifact"]["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()

    refusal = json.loads(qe.bounded_failure_refusal(gate, limit=1900))
    named = next(r for r in refusal["failed_checks"] if r["check_id"] == "declared-invariants")
    for path in ("src/aiworkhub/one.py", "src/aiworkhub/two.py"):
        line = next(
            line for line in named["violation_lines"]
            if line.startswith(f"copied_helpers_have_one_definition {path} ")
        )
        for member in expected:
            assert member in line
