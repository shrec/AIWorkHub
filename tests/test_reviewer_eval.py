import hashlib
import json
import re
import sqlite3
import subprocess
from pathlib import Path

import pytest

from aiworkhub import needfix_store, repository_state, reviewer_eval, task_store

OLD = "2020-01-01T00:00:00+00:00"
BASE = "def helper():\n    return 1\n\n\ndef other():\n    return 2\n"
BUGGY = BASE.replace("return 1", "return 1  # BUG")
NAMES = ("one", "two", "three", "four", "five")


def _git(repo, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _write(repo, path, content):
    full = repo / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content, encoding="utf-8", newline="")


def _commit(repo, path, content, message):
    _write(repo, path, content)
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _blob(repo, commit, path):
    result = subprocess.run(
        ["git", "show", f"{commit}:{path}"], cwd=str(repo), capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    return hashlib.sha256(result.stdout).hexdigest()


def _receipt(task_id, request_id, base_oid, hashes):
    payload = {
        "schema_id": needfix_store.ACCEPTED_OUTCOME_RECEIPT_SCHEMA_ID,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": 1,
        "base_oid": base_oid,
        "promoted_paths": sorted(hashes),
        "changed_path_hashes": dict(hashes),
        "attempt_artifact_manifest_id": hashlib.sha256(f"m:{task_id}:{request_id}".encode()).hexdigest(),
    }
    payload["repository_revision"] = "sha256:" + hashlib.sha256(
        json.dumps(
            {"base_oid": base_oid, "changed_path_hashes": dict(hashes)},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()
    ).hexdigest()
    payload["receipt_id"] = "sha256:" + hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return payload


def _finding(path, line, severity):
    return {
        "id": f"{path}:{line}:{severity}",
        "severity": severity,
        "disposition": "defect",
        "actionable": True,
        "category": "general",
        "summary": "finding",
        "evidence": f"{path}:{line}",
        "evidence_reference": {"kind": "source", "path": path, "line_start": line, "line_end": line},
    }


def _add_review(repo, reviewer_task_id, *, target_task_id, target_request_id, lens, provider, findings):
    card = {
        "terminal_review": {
            "evidence": {
                "quality_review": {
                    "target_task_id": target_task_id,
                    "target_request_id": target_request_id,
                    "lens": lens,
                    "packet_sha256": hashlib.sha256(reviewer_task_id.encode()).hexdigest(),
                },
                "quality_review_receipt": {
                    "target": {"task_id": target_task_id, "request_id": target_request_id},
                    "reviewer": {"request_id": f"rr-{reviewer_task_id}", "task_id": reviewer_task_id},
                    "report": {
                        "provider": provider, "findings": findings,
                        "read_only": True, "can_mutate_repo": False,
                    },
                },
            }
        }
    }
    conn = sqlite3.connect(str(task_store.canonical_db_path(repo)))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, topic, status, card_json, created_at, updated_at) "
            "VALUES (?, 'quality_review', 'accepted', ?, ?, ?)",
            (reviewer_task_id, json.dumps(card), OLD, OLD),
        )
        conn.commit()
    finally:
        conn.close()


def _strip(report):
    return {key: value for key, value in report.items() if key not in ("cache", "workers")}


@pytest.fixture
def history(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, ".gitignore", ".aiworkhub/runtime/\n")
    root_paths = [".gitignore"]
    for name in NAMES:
        _write(repo, f"src/{name}.py", BASE)
        root_paths.append(f"src/{name}.py")
    for name in ("ctrl1", "ctrl2"):
        _write(repo, f"src/{name}.py", "x = 0\n")
        root_paths.append(f"src/{name}.py")
    _git(repo, "add", "--", *root_paths)
    _git(repo, "commit", "-q", "-m", "root")

    cards = {}  # task_id -> (request_id, commit, hashes)
    commit = _commit(repo, "src/ctrl1.py", "x = 0\ny = 1\nz = 2\n", "ctrl1")
    cards["CTRL-1"] = ("req-ctrl-1", commit, {"src/ctrl1.py": _blob(repo, commit, "src/ctrl1.py")})
    commit = _commit(repo, "src/ctrl2.py", "x = 0\nw = 3\n", "ctrl2")
    cards["CTRL-2"] = ("req-ctrl-2", commit, {"src/ctrl2.py": _blob(repo, commit, "src/ctrl2.py")})
    for name in NAMES:
        path = f"src/{name}.py"
        commit = _commit(repo, path, BUGGY, f"cause {name}")
        cards[f"CAUSE-{name}"] = (f"req-cause-{name}", commit, {path: _blob(repo, commit, path)})
    for name in ("one", "two", "three"):
        path = f"src/{name}.py"
        commit = _commit(repo, path, BASE, f"fix {name}")
        cards[f"FIX-{name}"] = (f"req-fix-{name}", commit, {path: _blob(repo, commit, path)})
    head = _git(repo, "rev-parse", "HEAD").strip()
    for name in ("four", "five"):  # never landed: the fix commit cannot be resolved
        cards[f"FIX-{name}"] = (f"req-fix-{name}", head, {"src/ghost.py": "f" * 64})

    # Initialise the stores only after the history exists.
    repo_id = task_store.initialize_repository(repo)["repo_id"]
    repository_state.inspect_repository(repo).runtime_path.mkdir(parents=True, exist_ok=True)

    receipts = {
        task_id: _receipt(task_id, request_id, base, hashes)
        for task_id, (request_id, base, hashes) in cards.items()
    }
    conn = sqlite3.connect(str(task_store.canonical_db_path(repo)))
    try:
        conn.executemany(
            "INSERT INTO task_events(task_id, event, payload_json, created_at) VALUES (?, ?, ?, ?)",
            [
                (
                    task_id, "accept_review",
                    json.dumps({"request_id": cards[task_id][0], "accepted_outcome_receipt": receipt}),
                    OLD,
                )
                for task_id, receipt in receipts.items()
            ],
        )
        conn.commit()
    finally:
        conn.close()

    def review(target, lens, provider, findings, suffix=""):
        _add_review(
            repo, f"QR-{target}-{lens}{suffix}", target_task_id=target,
            target_request_id=cards[target][0], lens=lens, provider=provider, findings=findings,
        )

    review("CAUSE-one", "correctness", "prov-a", [_finding("src/one.py", 2, "high")])
    review("CAUSE-one", "security", "prov-b", [])
    review("CAUSE-two", "correctness", "prov-a", [])
    review("CAUSE-three", "correctness", "prov-a", [_finding("src/three.py", 6, "low")])
    review("CAUSE-four", "correctness", "prov-a", [_finding("src/four.py", 2, "high")])
    # CAUSE-five has no reviewer receipt at all.
    review("CTRL-1", "correctness", "prov-a", [_finding("src/ctrl1.py", 2, "high")])
    review("CTRL-2", "correctness", "prov-a", [])

    nf_ids = {}
    db_path = repo.joinpath(*needfix_store.NEEDFIX_DB_REL)
    for name in NAMES:
        created = needfix_store.add_needfix(repo, title=f"bug {name}", description=f"reviewer eval case {name}")
        nf_ids[name] = created["id"]
        cause = f"CAUSE-{name}"
        identity = {
            "schema_id": needfix_store.CAUSED_BY_SCHEMA_ID,
            "repository_id": repo_id,
            "task_id": cause,
            "request_id": cards[cause][0],
            "accepted_outcome_receipt": receipts[cause],
        }
        nf_conn = sqlite3.connect(str(db_path))
        try:
            nf_conn.execute(
                "UPDATE needfix SET status = ?, converted_task_id = ?, caused_by_json = ? WHERE id = ?",
                ("task_created", f"FIX-{name}", json.dumps(identity), created["id"]),
            )
            nf_conn.commit()
        finally:
            nf_conn.close()
    return {"repo": repo, "repo_id": repo_id, "nf": nf_ids, "cards": cards, "review": review}


def _rows(report):
    return {row["needfix_id"]: row for row in report["cases"]}


def test_outcomes_recall_noise_and_pairing(history):
    report = reviewer_eval.evaluate(history["repo"], max_workers=1, use_cache=False)
    nf = history["nf"]
    rows = _rows(report)

    assert rows[nf["one"]]["outcome"] == "caught"
    assert rows[nf["one"]]["by_lens"] == {"correctness": "caught", "security": "missed"}
    assert rows[nf["one"]]["by_provider"] == {"prov-a": "caught", "prov-b": "missed"}
    assert rows[nf["one"]]["defect_ranges"] == {"src/one.py": [[2, 2]]}
    assert rows[nf["one"]]["head"] == history["cards"]["CAUSE-one"][1][:12]
    assert rows[nf["one"]]["base"] == history["cards"]["CAUSE-one"][1][:12]
    assert rows[nf["one"]]["fix"] == history["cards"]["FIX-one"][1][:12]
    assert rows[nf["two"]]["outcome"] == "missed"
    assert rows[nf["three"]]["outcome"] == "raised_as_nit"
    assert (rows[nf["four"]]["outcome"], rows[nf["four"]]["reason"]) == ("unknown", "fix_commit_not_found")
    assert rows[nf["five"]]["outcome"] == "no_review"

    assert report["excluded"]["count"] == 2
    assert {row["needfix_id"] for row in report["excluded"]["cases"]} == {nf["four"], nf["five"]}
    recall = report["recall"]
    assert (recall["overall"]["numerator"], recall["overall"]["denominator"]) == (1, 3)
    assert recall["overall"]["wilson95"] is not None
    assert (recall["by_lens"]["correctness"]["numerator"], recall["by_lens"]["correctness"]["denominator"]) == (1, 3)
    assert (recall["by_lens"]["security"]["numerator"], recall["by_lens"]["security"]["denominator"]) == (0, 1)
    assert (recall["by_provider"]["prov-b"]["numerator"], recall["by_provider"]["prov-b"]["denominator"]) == (0, 1)

    # Three scored cases, two healthy controls: nearest size + area, task-id tie-break.
    scored = sorted(nf[name] for name in ("one", "two", "three"))
    assert report["unpaired"] == [scored[2]]
    paired = {control["paired_needfix_id"]: control for control in report["controls"]}
    assert paired[scored[0]]["task_id"] == "CTRL-1"
    assert paired[scored[1]]["task_id"] == "CTRL-2"
    assert paired[scored[0]]["noisy"] is True
    assert paired[scored[1]]["noisy"] is False
    noise = report["noise"]["overall"]
    assert (noise["numerator"], noise["denominator"]) == (1, 2)
    assert report["repository_id"] == history["repo_id"]


def test_parallel_results_equal_sequential(history):
    sequential = reviewer_eval.evaluate(history["repo"], max_workers=1, use_cache=False)
    parallel = reviewer_eval.evaluate(history["repo"], max_workers=4, use_cache=False)
    assert parallel["workers"] == 4
    assert _strip(parallel) == _strip(sequential)


def test_unchanged_case_is_reused_and_changed_input_rederives_only_that_case(history, monkeypatch):
    repo = history["repo"]
    first = reviewer_eval.evaluate(repo, max_workers=1)
    cache = first["cache"]
    assert cache["enabled"], cache["disabled_reason"]
    assert (cache["hits"], cache["misses"], cache["writes"]) == (0, 3, 3)

    calls = []
    real = reviewer_eval._derive_case

    def spy(root, repository_id, case):
        calls.append(case["needfix_id"])
        return real(root, repository_id, case)

    monkeypatch.setattr(reviewer_eval, "_derive_case", spy)
    second = reviewer_eval.evaluate(repo, max_workers=2)
    assert calls == []
    assert (second["cache"]["hits"], second["cache"]["misses"]) == (3, 0)
    assert _strip(second) == _strip(first)

    history["review"]("CAUSE-two", "code_quality", "prov-c", [], suffix="-late")
    third = reviewer_eval.evaluate(repo, max_workers=2)
    assert calls == [history["nf"]["two"]]
    assert (third["cache"]["hits"], third["cache"]["misses"]) == (2, 1)
    assert _rows(third)[history["nf"]["two"]]["by_lens"] == {"code_quality": "missed", "correctness": "missed"}


def test_cli_json_emits_the_same_data_and_text_renders(history, capsys):
    assert reviewer_eval.main(["--repo", str(history["repo"]), "--json", "--no-cache", "--workers", "1"]) == 0
    emitted = json.loads(capsys.readouterr().out)
    direct = reviewer_eval.evaluate(history["repo"], max_workers=1, use_cache=False)
    assert _strip(emitted) == json.loads(json.dumps(_strip(direct)))

    assert reviewer_eval.main(["--repo", str(history["repo"]), "--no-cache", "--workers", "1"]) == 0
    text = capsys.readouterr().out
    assert "recall: 1/3" in text
    assert "noise: 1/2" in text


def test_unresolvable_repository_is_refused_with_a_named_cause(tmp_path, capsys):
    with pytest.raises(reviewer_eval.ReviewerEvalError):
        reviewer_eval.evaluate(tmp_path / "nowhere", use_cache=False)
    assert reviewer_eval.main(["--repo", str(tmp_path / "nowhere")]) == 2
    assert "reviewer_eval refused:" in capsys.readouterr().err


def test_classify_line_window_and_precedence():
    ranges = {"src/a.py": [[10, 12]]}
    assert reviewer_eval.LINE_WINDOW == 5
    assert reviewer_eval.classify([_finding("src/a.py", 17, "critical")], ranges) == "caught"
    assert reviewer_eval.classify([_finding("src/a.py", 18, "critical")], ranges) == "wrong_location"
    assert reviewer_eval.classify([_finding("src/a.py", 5, "medium")], ranges) == "raised_as_nit"
    assert reviewer_eval.classify([_finding("src/b.py", 10, "low")], ranges) == "missed"
    assert reviewer_eval.classify(
        [_finding("src/b.py", 10, "high"), _finding("src/a.py", 11, "low")], ranges
    ) == "raised_as_nit"


def test_wilson_interval():
    assert reviewer_eval.wilson_interval(0, 0) is None
    low, high = reviewer_eval.wilson_interval(1, 2)
    assert low == pytest.approx(0.094531, abs=1e-5)
    assert high == pytest.approx(0.905469, abs=1e-5)


def test_module_is_repository_agnostic():
    source = Path(reviewer_eval.__file__).read_text(encoding="utf-8")
    assert ".aiworkhub" not in source
    assert "AIWorkHub" not in source
    assert not re.search(r"repo_[0-9a-f]{32}", source)
