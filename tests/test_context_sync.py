"""Two-machine KB + AI Memory sync through the git-merged shared journal."""

from __future__ import annotations

import itertools
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from aiworkhub import context_sync, context_writes, core, manager_ai_tools, storage_registry, task_store


KINDS = context_sync.KINDS


def _repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _actor() -> dict[str, str]:
    return {
        "role": "manager", "actor_id": "thread-1", "task_id": "",
        "provider": "codex", "session_id": "thread-1",
    }


def _memory(repo: Path, key: str, value: str = "", *, n: str, action: str = "remember", scope: str = "project") -> dict:
    result = context_writes.memory_write(
        repo, actor=_actor(), action=action, key=key, value=value, tags="sync", scope=scope,
        idempotency_key=f"memory:sync:{n}", provenance="context sync test",
    )
    assert result["ok"], result
    return result


def _kb(repo: Path, key: str, body: str = "", *, n: str, action: str = "upsert", replacement_key: str = "") -> dict:
    result = context_writes.kb_write(
        repo, actor=_actor(), action=action, key=key, title=f"title {key}" if body else "",
        body=body, category="sync", tags="sync", source_refs="test", replacement_key=replacement_key,
        idempotency_key=f"kb:sync:{n}", provenance="context sync test",
    )
    assert result["ok"], result
    return result


def _lines(repo: Path, kind: str) -> list[str]:
    path = context_sync.journal_path(repo, kind)
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


def _write_journal(repo: Path, kind: str, lines: list[str]) -> None:
    path = context_sync.journal_path(repo, kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("".join(line + "\n" for line in lines).encode("utf-8"))


def _union_merge(ours: list[str], theirs: list[str]) -> list[str]:
    """What git's merge=union leaves behind: our lines, then their lines we lack."""
    seen = set(ours)
    return list(ours) + [line for line in theirs if line not in seen]


def _pull_both_ways_and_import(a: Path, b: Path) -> None:
    for kind in KINDS:
        ours, theirs = _lines(a, kind), _lines(b, kind)
        _write_journal(a, kind, _union_merge(ours, theirs))
        _write_journal(b, kind, _union_merge(theirs, ours))
    for repo in (a, b):
        for kind in KINDS:
            receipt = context_sync.import_journal(repo, kind)
            assert receipt["ok"], receipt
            assert receipt["malformed"] == 0, receipt


def _active_rows(repo: Path, kind: str) -> list[tuple]:
    db = storage_registry.resolve_database_path(storage_registry.load_storage_registry(repo), kind)
    con = sqlite3.connect(db)
    try:
        if kind == "memory":
            sql = (
                "SELECT m.key,m.value,m.tags,m.scope FROM memories m LEFT JOIN context_entity_state s "
                "ON s.entity_type='memory' AND s.entity_id=m.id WHERE COALESCE(s.status,'active')='active' "
                "ORDER BY m.key"
            )
        else:
            sql = (
                "SELECT e.key,e.title,e.body,e.category,e.tags,e.source_refs FROM entries e "
                "LEFT JOIN context_entity_state s ON s.entity_type='kb' AND s.entity_id=e.id "
                "WHERE COALESCE(s.status,'active')='active' ORDER BY e.key"
            )
        return [tuple(row) for row in con.execute(sql)]
    finally:
        con.close()


def _fts_keys(repo: Path, kind: str, term: str) -> set[str]:
    db = storage_registry.resolve_database_path(storage_registry.load_storage_registry(repo), kind)
    table = "memories_fts" if kind == "memory" else "entries_fts"
    con = sqlite3.connect(db)
    try:
        return {str(row[0]) for row in con.execute(f"SELECT key FROM {table} WHERE {table} MATCH ?", (term,))}
    finally:
        con.close()


def test_two_machines_union_merged_journals_converge_on_identical_rows(tmp_path: Path) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "decision.alpha", "alphavalue from A", n="a1")
    _kb(a, "kb.alpha", "alphabody from A", n="a2")
    _memory(b, "decision.beta", "betavalue from B", n="b1")
    _kb(b, "kb.beta", "betabody from B", n="b2")

    _pull_both_ways_and_import(a, b)

    for kind in KINDS:
        assert context_sync.snapshot(a, kind) == context_sync.snapshot(b, kind)
        assert _active_rows(a, kind) == _active_rows(b, kind)
    assert set(context_sync.snapshot(a, "memory")) == {"decision.alpha", "decision.beta"}
    assert set(context_sync.snapshot(a, "kb")) == {"kb.alpha", "kb.beta"}
    # Imported rows are first-class rows: their FTS mirror is maintained too.
    assert _fts_keys(b, "memory", "alphavalue") == {"decision.alpha"}
    assert _fts_keys(a, "kb", "betabody") == {"kb.beta"}

    # Re-importing is idempotent.
    for repo in (a, b):
        for kind in KINDS:
            again = context_sync.import_journal(repo, kind, full=True)
            assert again["ok"] and again["applied"] == 0, again


def test_same_key_on_both_machines_converges_to_one_winner_and_deletes_propagate(tmp_path: Path) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "shared.key", "value from A", n="a1")
    _memory(b, "shared.key", "value from B", n="b1")
    _kb(a, "shared.kb", "body from A", n="a2")
    _kb(b, "shared.kb", "body from B", n="b2")
    expected = {
        kind: max(
            (json.loads(line) for line in _lines(a, kind) + _lines(b, kind)),
            key=lambda payload: (payload["updated_at"], payload["sha256"]),
        )["fields"]
        for kind in KINDS
    }

    _pull_both_ways_and_import(a, b)

    assert context_sync.snapshot(a, "memory")["shared.key"]["fields"] == expected["memory"]
    assert context_sync.snapshot(a, "kb")["shared.kb"]["fields"] == expected["kb"]
    for kind in KINDS:
        assert context_sync.snapshot(a, kind) == context_sync.snapshot(b, kind)

    archived = _memory(a, "shared.key", n="a3", action="archive")
    assert archived["journal"]["ok"] and archived["journal"]["appended"] == 1
    _kb(b, "shared.kb", n="b3", action="archive")
    _pull_both_ways_and_import(a, b)

    for kind in KINDS:
        assert context_sync.snapshot(a, kind) == context_sync.snapshot(b, kind) == {}
        assert _active_rows(a, kind) == _active_rows(b, kind) == []


def test_tie_on_updated_at_breaks_by_sha256_in_any_line_and_import_order(tmp_path: Path) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    stamp = "2026-11-29T12:00:00+00:00"
    versions = [
        context_sync.make_version(
            "kb", "tie.key",
            {"title": "T", "body": body, "category": "", "tags": "", "source_refs": ""},
            stamp, False,
        )
        for body in ("one", "two", "three")
    ]
    winner = max(versions, key=lambda version: version.sha256)
    for order in itertools.permutations(versions):
        assert context_sync.select_winners(order)["tie.key"] == winner
    lines = [context_sync.encode_line(v, origin=f"{i:016x}") for i, v in enumerate(versions)]
    _write_journal(a, "kb", lines)
    _write_journal(b, "kb", list(reversed(lines)))
    for repo in (b, a):
        assert context_sync.import_journal(repo, "kb")["applied"] == 1
    assert context_sync.snapshot(a, "kb") == context_sync.snapshot(b, "kb")
    assert context_sync.snapshot(a, "kb")["tie.key"]["fields"]["body"] == winner.fields["body"]


def test_kb_supersede_replaces_the_old_key_on_the_other_machine(tmp_path: Path) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _kb(a, "routing.v1", "first", n="a1")
    _pull_both_ways_and_import(a, b)
    superseded = _kb(a, "routing.v1", "second", n="a2", action="supersede", replacement_key="routing.v2")
    assert superseded["journal"]["appended"] == 2
    _pull_both_ways_and_import(a, b)
    assert set(context_sync.snapshot(b, "kb")) == {"routing.v2"}
    assert context_sync.snapshot(a, "kb") == context_sync.snapshot(b, "kb")


def test_non_project_memories_never_reach_the_journal(tmp_path: Path) -> None:
    a = _repo(tmp_path, "machine-a")
    private = _memory(a, "private.note", "secretvalue", n="p1", scope="user")
    _memory(a, "project.note", "shared value", n="p2")
    assert private["journal"] == {
        "ok": True, "journal": context_sync.journal_rel("memory"), "appended": 0, "not_journaled": 1,
    }
    assert context_sync.main(["export", "--full", "--repo", str(a)]) == 0
    text = context_sync.journal_path(a, "memory").read_text(encoding="utf-8")
    assert "project.note" in text
    assert "private.note" not in text and "secretvalue" not in text
    assert all(json.loads(line)["fields"]["scope"] == "project" for line in text.splitlines())

    # A non-project line that arrives anyway is ignored, never imported.
    injected = context_sync.make_version(
        "memory", "injected.private", {"value": "x", "tags": "", "scope": "user"},
        "2026-01-01T00:00:00+00:00", False,
    )
    with context_sync.journal_path(a, "memory").open("ab") as handle:
        handle.write((context_sync.encode_line(injected, origin="0" * 16) + "\n").encode("utf-8"))
    receipt = context_sync.import_journal(a, "memory")
    assert receipt["ok"] and receipt["out_of_scope"] == 1 and receipt["applied"] == 0
    assert all(row[0] != "injected.private" for row in _active_rows(a, "memory"))


def test_unchanged_journal_reads_no_bytes_and_malformed_lines_are_skipped(tmp_path: Path, monkeypatch) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "kept.key", "kept", n="u1")
    _pull_both_ways_and_import(a, b)
    before = context_sync.snapshot(b, "memory")
    assert set(before) == {"kept.key"}

    def _no_read(path: Path) -> bytes:
        raise AssertionError(f"journal bytes read: {path}")

    monkeypatch.setattr(context_sync, "_read_journal", _no_read)
    unchanged = context_sync.import_journal(b, "memory")
    assert unchanged["ok"] and unchanged["status"] == "unchanged"
    assert unchanged["bytes_read"] == 0 and unchanged["applied"] == 0
    monkeypatch.undo()

    # Same bytes behind a different stat: digest-gated, read but not applied.
    state_path = context_sync._state_path(b, "memory")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["mtime_ns"] -= 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    gated = context_sync.import_journal(b, "memory")
    assert gated["ok"] and gated["status"] == "digest_unchanged" and gated["bytes_read"] > 0
    assert gated["applied"] == 0

    forged = json.loads(_lines(b, "memory")[0])
    forged.update(deleted=True, fields={"status": "archived"}, updated_at="2026-01-01T00:00:00+00:00")
    with context_sync.journal_path(b, "memory").open("ab") as handle:
        handle.write(b"{not json\n" + json.dumps(forged).encode("utf-8") + b"\n[1,2]\n")
    receipt = context_sync.import_journal(b, "memory")
    assert receipt["ok"] and receipt["malformed"] == 3 and receipt["applied"] == 0
    assert {s["reason"] for s in receipt["malformed_samples"]} == {
        "invalid_json", "sha256_mismatch", "invalid_line_shape",
    }
    assert context_sync.snapshot(b, "memory") == before


def test_non_writer_updated_at_is_malformed_and_never_beats_a_real_edit(tmp_path: Path) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "stamp.key", "real older edit", n="t1")
    real_lines = _lines(a, "memory")
    assert len(real_lines) == 1
    forged = [
        context_sync.encode_line(
            context_sync.make_version(
                "memory", "stamp.key", {"value": f"forged {stamp}", "tags": "", "scope": "project"},
                stamp, False,
            ),
            origin=f"{i:016x}",
        )
        for i, stamp in enumerate(("9999", "zzz", "2030-01-01T00:00:00+05:00", "2999-01-01T00:00:00+00:00"))
    ]
    for repo in (a, b):
        _write_journal(repo, "memory", real_lines + forged)
        receipt = context_sync.import_journal(repo, "memory", full=True)
        assert receipt["ok"] and receipt["malformed"] == 4, receipt
        assert {s["reason"] for s in receipt["malformed_samples"]} == {"invalid_updated_at"}
        assert context_sync.snapshot(repo, "memory")["stamp.key"]["fields"]["value"] == "real older edit"
    assert context_sync.snapshot(a, "memory") == context_sync.snapshot(b, "memory")


def test_legacy_empty_updated_at_line_imports_and_never_beats_a_dated_one(tmp_path: Path) -> None:
    # local_version exports a row with no context_entity_state as updated_at "".
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    fields = {"value": "legacy", "tags": "", "scope": "project"}
    legacy = context_sync.encode_line(
        context_sync.make_version("memory", "legacy.key", fields, "", False), origin="0" * 16,
    )
    _write_journal(b, "memory", [legacy])
    receipt = context_sync.import_journal(b, "memory", full=True)
    assert receipt["ok"] and receipt["malformed"] == 0 and receipt["applied"] == 1, receipt
    assert context_sync.snapshot(b, "memory")["legacy.key"]["fields"]["value"] == "legacy"
    _memory(a, "legacy.key", "dated", n="lg1")
    _write_journal(a, "memory", [legacy] + _lines(a, "memory"))
    receipt = context_sync.import_journal(a, "memory", full=True)
    assert receipt["ok"] and receipt["malformed"] == 0, receipt
    assert context_sync.snapshot(a, "memory")["legacy.key"]["fields"]["value"] == "dated"


def test_unknown_or_missing_state_falls_back_to_full_import(tmp_path: Path) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "full.key", "value", n="s1")
    _pull_both_ways_and_import(a, b)
    state_path = context_sync._state_path(b, "memory")
    state_path.write_text("not a state", encoding="utf-8")
    receipt = context_sync.import_journal(b, "memory")
    assert receipt["ok"] and receipt["status"] == "imported" and receipt["full"] is True
    assert receipt["bytes_read"] > 0 and receipt["applied"] == 0 and receipt["unchanged"] == 1
    state_path.unlink()
    assert context_sync.import_journal(b, "memory")["full"] is True


def test_local_newer_unjournaled_edit_is_not_overwritten(tmp_path: Path, monkeypatch) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "edited.key", "old", n="l1")
    _pull_both_ways_and_import(a, b)
    monkeypatch.setattr(context_sync, "_append_lines", lambda path, lines: (_ for _ in ()).throw(OSError("offline")))
    _memory(b, "edited.key", "newer local", n="l2", action="update")
    monkeypatch.undo()
    receipt = context_sync.import_journal(b, "memory", full=True)
    assert receipt["ok"] and receipt["local_newer"] == 1 and receipt["applied"] == 0
    assert context_sync.snapshot(b, "memory")["edited.key"]["fields"]["value"] == "newer local"


def test_journal_append_failure_keeps_the_canonical_write_and_reports_it(tmp_path: Path, monkeypatch, capsys) -> None:
    a = _repo(tmp_path, "machine-a")

    def _boom(path: Path, lines: list[str]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(context_sync, "_append_lines", _boom)
    memory = _memory(a, "fail.key", "still written", n="f1")
    kb = _kb(a, "fail.kb", "still written", n="f2")
    for receipt in (memory, kb):
        assert receipt["status"] == "active"
        assert receipt["journal"]["ok"] is False
        assert receipt["journal"]["error"] == "journal_append_failed"
        assert "disk full" in receipt["journal"]["detail"]
    assert "fail.key" in context_sync.snapshot(a, "memory")
    assert "fail.kb" in context_sync.snapshot(a, "kb")
    assert not context_sync.journal_path(a, "memory").exists()
    monkeypatch.undo()

    # ``export --full`` later seeds what the failed appends missed, exactly once.
    assert context_sync.main(["export", "--full", "--repo", str(a)]) == 0
    capsys.readouterr()
    assert any(json.loads(line)["key"] == "fail.key" for line in _lines(a, "memory"))
    assert any(json.loads(line)["key"] == "fail.kb" for line in _lines(a, "kb"))
    assert context_sync.export_full(a, "memory")["appended"] == 0
    assert context_sync.export_full(a, "kb")["appended"] == 0


def test_cli_status_import_and_export(tmp_path: Path, capsys) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "cli.key", "value", n="c1")
    _write_journal(b, "memory", _lines(a, "memory"))

    assert context_sync.main(["status", "--repo", str(b), "--kind", "memory"]) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["pending"] is True
    assert context_sync.main(["import", "--repo", str(b)]) == 0
    results = {r["kind"]: r for r in json.loads(capsys.readouterr().out)["results"]}
    assert results["memory"]["applied"] == 1 and results["kb"]["status"] == "journal_absent"
    assert context_sync.main(["status", "--repo", str(b), "--kind", "memory"]) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["pending"] is False
    assert context_sync.main(["export", "--repo", str(b)]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "export_requires_full"


def _manager_route(root: Path) -> dict:
    session_id = "019f5097-6dbe-7172-870a-945afc5f3bfa"
    return {
        "ok": True, "role": "manager", "provider": "codex", "repo": str(root),
        "manager_route": {"provider": "codex", "session_id": session_id, "thread_id": session_id},
    }


def test_manager_reads_import_the_journal_first(tmp_path: Path, monkeypatch) -> None:
    a, b = _repo(tmp_path, "machine-a"), _repo(tmp_path, "machine-b")
    _memory(a, "manager.key", "from A", n="m1")
    _kb(a, "manager.kb", "from A", n="m2")
    for kind in KINDS:
        _write_journal(b, kind, _lines(a, kind))
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _manager_route(b))

    monkeypatch.setattr(core, "writes_allowed", lambda: False)
    deferred = manager_ai_tools.kb_get(key="manager.kb")
    assert deferred["context_sync"]["error"] == "write_gate_closed_import_deferred"
    assert context_sync.snapshot(b, "kb") == {}

    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    memory = manager_ai_tools.ai_memory_get(key="manager.key")
    assert memory["context_sync"]["applied"] == 1
    assert json.loads(memory["content"])["memory"]["value"] == "from A"
    kb = manager_ai_tools.kb_get(key="manager.kb")
    assert kb["context_sync"]["applied"] == 1
    assert set(context_sync.snapshot(b, "kb")) == {"manager.kb"}
    # Up to date now: nothing further is attached to the read.
    assert "context_sync" not in manager_ai_tools.ai_memory_search(query="from")


def test_gitattributes_union_merges_the_shared_journal() -> None:
    text = (Path(__file__).resolve().parents[1] / ".gitattributes").read_text(encoding="utf-8")
    rule = next(line for line in text.splitlines() if line.startswith(".aiworkhub/shared/context/*.jsonl"))
    assert "merge=union" in rule.split()


def test_gitignore_tracks_the_shared_journal() -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable")
    root = Path(__file__).resolve().parents[1]
    probe = subprocess.run(
        [git, "rev-parse", "--is-inside-work-tree"], cwd=root, capture_output=True, check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"git cannot operate on the repository here: {probe.stderr!r}")
    result = subprocess.run(
        [git, "check-ignore", "-q", ".aiworkhub/shared/context/memory.jsonl"],
        cwd=root, capture_output=True, check=False,
    )
    assert result.returncode == 1, result.stderr
