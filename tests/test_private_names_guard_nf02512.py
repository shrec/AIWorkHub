"""NF-2026-02512: hosted projects are never named in a tracked context store.

Every name here is synthetic. The guard reads a git-ignored local deny list; with none
it does nothing, with one it refuses a write before the row lands and names only the
table and column, the release preflight fails on a hit and skips without a list, and
the scrub replaces names with aliases idempotently, rebuilding FTS instead of editing it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    context_writes,
    needfix_store,
    private_names,
    roadmap_store,
    storage_registry,
    task_store,
)

ROOT = Path(__file__).resolve().parents[1]
NAME = "Zorblax"
OTHER = "Quillfen Labs"
ALIAS = "partner project"
NEEDFIX_REL = ".aiworkhub/tasking/needfix.sqlite"
ROADMAP_REL = ".aiworkhub/tasking/roadmap.sqlite"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    private_names.clear_cache()
    yield
    private_names.clear_cache()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _actor() -> dict[str, str]:
    return {
        "role": "manager",
        "actor_id": "thread-1",
        "task_id": "",
        "provider": "codex",
        "session_id": "thread-1",
    }


def _write_list(repo: Path, payload: Any) -> Path:
    path = private_names.list_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(text, encoding="utf-8")
    return path


def _synthetic_list(repo: Path) -> Path:
    return _write_list(
        repo, {"names": [{"name": NAME}, {"name": OTHER, "alias": ALIAS}]}
    )


def _store_rel(repo: Path, component: str) -> str:
    db = storage_registry.resolve_database_path(
        storage_registry.load_storage_registry(repo), component
    )
    return Path(db).resolve().relative_to(repo.resolve()).as_posix()


def _count(repo: Path, relative: str, table: str) -> int:
    with contextlib.closing(sqlite3.connect(repo / relative)) as con:
        return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _no_echo(*texts: object) -> None:
    for text in texts:
        lowered = str(text).lower()
        assert NAME.lower() not in lowered
        assert OTHER.lower() not in lowered


def _memory(repo: Path, action: str, key: str, value: str, n: int) -> dict[str, Any]:
    return context_writes.memory_write(
        repo, actor=_actor(), action=action, key=key, value=value,
        idempotency_key=f"memory:nf02512:{n:04d}", provenance="nf02512 fixture",
    )


def _kb(repo: Path, key: str, body: str, n: int) -> dict[str, Any]:
    return context_writes.kb_write(
        repo, actor=_actor(), action="upsert", key=key, title="Fixture", body=body,
        category="architecture", tags="fixture", source_refs="",
        idempotency_key=f"kb:nf02512:{n:04d}", provenance="nf02512 fixture",
    )


# -- the list --------------------------------------------------------------------------


def test_the_list_path_is_git_ignored_so_the_guard_never_publishes_its_own_names() -> None:
    relative = private_names.LIST_RELATIVE
    assert relative == ".aiworkhub/local/private_names.json"
    lines = [line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert ".aiworkhub/*" in lines
    assert not any(line.startswith("!.aiworkhub/local") for line in lines)
    done = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", relative],
        cwd=str(ROOT), stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
    )
    if done.returncode == 128:
        pytest.skip(f"git cannot operate on the repository here: {done.stderr[:200]!r}")
    assert done.returncode == 0, "the private-name list must be git-ignored"


def test_no_list_makes_every_guard_a_no_op_and_creates_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    created = needfix_store.capture_proposal(
        repo, title=f"{NAME} intake", description=f"seen in {NAME}"
    )
    _memory(repo, "remember", "fixture.memory", f"{NAME} note", 1)
    _kb(repo, "fixture.kb", f"{NAME} body", 2)
    item = roadmap_store.add_item(repo, title=f"{NAME} wave", outcome="ship")
    roadmap_store.transition_item(repo, item["id"], "approved", reason=f"{NAME} ok")
    assert created["id"] and item["id"]
    assert private_names.load(repo) is None
    assert private_names.refusal(repo, "needfix", {"description": NAME}) is None
    assert not private_names.list_path(repo).exists()
    assert private_names.scrub(repo, stores=[NEEDFIX_REL])["state"] == "no_list"


def test_an_empty_list_is_a_no_op(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write_list(repo, {"names": []})
    assert private_names.load(repo) is None
    _write_list(repo, "")
    private_names.clear_cache()
    assert private_names.load(repo) is None
    assert private_names.refusal(repo, "needfix", {"description": NAME}) is None


@pytest.mark.parametrize(
    "payload",
    [
        '{"names": [Zorblax]}',
        {"names": [{"name": NAME, "alias": 5}]},
        {"names": [{"name": NAME, "alias": 'say "hi"'}]},
        {"names": [{"name": NAME, "alias": NAME.lower()}]},
        {"names": NAME},
        [NAME],
        {"names": [{"name": NAME, "secret": NAME}]},
    ],
)
def test_a_malformed_list_fails_closed_without_echoing_it(tmp_path: Path, payload: Any) -> None:
    repo = _repo(tmp_path)
    _write_list(repo, payload)
    with pytest.raises(private_names.PrivateNamesError) as caught:
        private_names.load(repo)
    assert str(caught.value).startswith("private_names_invalid:")
    _no_echo(caught.value)
    # Every writer fails closed on it, before anything is written.
    with pytest.raises(needfix_store.NeedFixValidationError) as refused:
        needfix_store.capture_proposal(repo, title="plain", description="plain")
    assert str(refused.value).startswith("private_names_invalid:")
    _no_echo(refused.value)
    assert not (repo / NEEDFIX_REL).exists() or _count(repo, NEEDFIX_REL, "needfix") == 0


def test_matching_is_case_insensitive_on_word_boundaries_and_reaches_nested_values(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _synthetic_list(repo)
    expect = "private_name_in_tracked_store:t.c"
    assert private_names.refusal(repo, "t", {"c": "the ZORBLAX build"}) == expect
    assert private_names.refusal(repo, "t", {"c": "zorblax-tool"}) == expect
    assert private_names.refusal(repo, "t", {"c": "quillfen labs ran it"}) == expect
    assert private_names.refusal(repo, "t", {"c": {"k": ["x", {NAME: 1}]}}) == expect
    assert private_names.refusal(repo, "t", {"c": "zorblaxian"}) is None
    assert private_names.refusal(repo, "t", {"c": "prezorblax"}) is None
    assert private_names.refusal(repo, "t", {"c": "Quillfen"}) is None


def test_the_list_is_cached_by_mtime_and_size(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _synthetic_list(repo)
    first = private_names.load(repo)
    second = private_names.load(repo)
    assert first is second
    info = private_names.cache_info()
    assert info["hits"] == 1 and info["misses"] == 1 and info["entries"] <= info["limit"]


# -- the write guard -------------------------------------------------------------------


def test_needfix_add_update_and_events_refuse_before_writing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    repo = _repo(tmp_path)
    created = needfix_store.capture_proposal(repo, title="plain intake", description="plain")
    _synthetic_list(repo)
    rows = _count(repo, NEEDFIX_REL, "needfix")
    events = _count(repo, NEEDFIX_REL, "needfix_events")
    messages: list[str] = []

    for kwargs, column in (
        ({"title": "plain", "description": f"found in {NAME}"}, "description"),
        ({"title": "plain", "description": "plain", "scope": OTHER.upper()}, "scope"),
        ({"title": "plain", "description": "plain", "evidence": {"seen": NAME}}, "evidence_json"),
        ({"title": "plain", "description": "plain", "evidence_refs": [f"{NAME}/x"]}, "evidence_refs_json"),
    ):
        with pytest.raises(needfix_store.NeedFixValidationError) as refused:
            needfix_store.capture_proposal(repo, **kwargs)
        assert str(refused.value) == f"private_name_in_tracked_store:needfix.{column}"
        messages.append(str(refused.value))

    with pytest.raises(needfix_store.NeedFixValidationError) as refused:
        needfix_store.update_needfix(repo, created["id"], description=f"now {NAME}")
    assert str(refused.value) == "private_name_in_tracked_store:needfix.description"
    messages.append(str(refused.value))

    with contextlib.closing(needfix_store._connect(repo)) as conn:
        with pytest.raises(needfix_store.NeedFixValidationError) as refused:
            needfix_store._record_event(conn, created["id"], "noted", {"why": NAME})
        conn.rollback()
    assert str(refused.value) == "private_name_in_tracked_store:needfix_events.detail_json"
    messages.append(str(refused.value))

    assert _count(repo, NEEDFIX_REL, "needfix") == rows
    assert _count(repo, NEEDFIX_REL, "needfix_events") == events
    stored = needfix_store.get_needfix(repo, created["id"])
    assert stored["description"] == "plain"
    # An update that names no listed name still lands.
    assert needfix_store.update_needfix(repo, created["id"], description="still plain")
    _no_echo(*messages, caplog.text, *capsys.readouterr())


def test_memory_and_kb_refuse_before_writing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    repo = _repo(tmp_path)
    _memory(repo, "remember", "fixture.memory", "plain", 1)
    _kb(repo, "fixture.kb", "plain", 2)
    _synthetic_list(repo)
    memory_rel, kb_rel = _store_rel(repo, "memory"), _store_rel(repo, "kb")
    memories, entries = _count(repo, memory_rel, "memories"), _count(repo, kb_rel, "entries")
    messages: list[str] = []

    for call, expect in (
        (lambda: _memory(repo, "remember", "fixture.other", f"{NAME} note", 3), "memories.value"),
        (lambda: _memory(repo, "update", "fixture.memory", f"{NAME} note", 4), "memories.value"),
        (lambda: _kb(repo, "fixture.other", f"about {OTHER}", 5), "entries.body"),
        (lambda: _kb(repo, "fixture.kb", f"about {NAME}", 6), "entries.body"),
    ):
        with pytest.raises(context_writes.ContextWriteError) as refused:
            call()
        assert str(refused.value) == f"private_name_in_tracked_store:{expect}"
        messages.append(str(refused.value))

    assert _count(repo, memory_rel, "memories") == memories
    assert _count(repo, kb_rel, "entries") == entries
    _no_echo(*messages, caplog.text, *capsys.readouterr())


def test_roadmap_add_transition_and_events_refuse_before_writing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    repo = _repo(tmp_path)
    item = roadmap_store.add_item(repo, title="plain wave", outcome="ship")
    _synthetic_list(repo)
    items = _count(repo, ROADMAP_REL, "roadmap_items")
    events = _count(repo, ROADMAP_REL, "roadmap_events")
    messages: list[str] = []

    with pytest.raises(roadmap_store.RoadmapValidationError) as refused:
        roadmap_store.add_item(repo, title=f"{NAME} wave", outcome="ship")
    assert str(refused.value) == "private_name_in_tracked_store:roadmap_items.title"
    messages.append(str(refused.value))
    with pytest.raises(roadmap_store.RoadmapValidationError) as refused:
        roadmap_store.add_item(repo, title="plain", outcome="ship", acceptance=[f"{NAME} ok"])
    assert str(refused.value) == "private_name_in_tracked_store:roadmap_items.acceptance_json"
    messages.append(str(refused.value))
    with pytest.raises(roadmap_store.RoadmapValidationError) as refused:
        roadmap_store.transition_item(repo, item["id"], "approved", reason=f"for {NAME}")
    assert str(refused.value) == "private_name_in_tracked_store:roadmap_events.detail_json"
    messages.append(str(refused.value))
    with contextlib.closing(roadmap_store._connect(repo)) as conn:
        with pytest.raises(roadmap_store.RoadmapValidationError) as refused:
            roadmap_store._event(conn, item["id"], "noted", {"why": NAME})
        conn.rollback()
    assert str(refused.value) == "private_name_in_tracked_store:roadmap_events.detail_json"
    messages.append(str(refused.value))

    assert _count(repo, ROADMAP_REL, "roadmap_items") == items
    assert _count(repo, ROADMAP_REL, "roadmap_events") == events
    assert roadmap_store.get_item(repo, item["id"])["status"] == "proposed"
    _no_echo(*messages, caplog.text, *capsys.readouterr())


# -- the scan, the release preflight and the scrub --------------------------------------


def _seed_named_rows(repo: Path) -> dict[str, str]:
    """Rows naming the synthetic names, written before the list exists (legacy rows)."""

    created = needfix_store.capture_proposal(
        repo, title="intake", description=f"seen in {NAME} and {OTHER}",
        evidence={"note": f"{NAME} build"},
    )
    _memory(repo, "remember", "fixture.memory", f"{NAME} memory", 1)
    _kb(repo, "fixture.kb", f"the {NAME} body", 2)
    roadmap_store.add_item(repo, title=f"{NAME} wave", outcome="ship")
    return {
        "needfix_id": created["id"],
        "needfix": NEEDFIX_REL,
        "roadmap": ROADMAP_REL,
        "memory": _store_rel(repo, "memory"),
        "kb": _store_rel(repo, "kb"),
    }


def _stores(seeded: dict[str, str]) -> list[str]:
    return sorted({seeded["needfix"], seeded["roadmap"], seeded["memory"], seeded["kb"]})


def _fts_hits(repo: Path, relative: str, table: str, term: str) -> int:
    with contextlib.closing(sqlite3.connect(repo / relative)) as con:
        return int(
            con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {table} MATCH ?", (f'"{term}"',)
            ).fetchone()[0]
        )


def test_scan_names_store_table_column_and_rows_never_the_name(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    seeded = _seed_named_rows(repo)
    deny = _synthetic_list(repo) and private_names.load(repo)
    assert deny is not None
    hits = private_names.scan(repo, _stores(seeded), deny)
    failure = private_names.scan_failure(hits)
    assert f"private_name_in_tracked_store:{NEEDFIX_REL}:needfix.description:rows=1" in failure
    assert f"private_name_in_tracked_store:{seeded['kb']}:entries.body:rows=1" in failure
    assert f"{ROADMAP_REL}:roadmap_items.title:rows=1" in failure
    _no_echo(failure, json.dumps(hits))


def _release_cut() -> Any:
    if not (ROOT / "scripts" / "release_metadata.py").is_file():
        pytest.skip(
            "validation_unsupported_in_sandbox: scripts/release_metadata.py is outside "
            "this sparse checkout, so scripts/release_cut.py cannot be imported"
        )
    spec = importlib.util.spec_from_file_location(
        "aiworkhub_release_cut", ROOT / "scripts" / "release_cut.py"
    )
    assert spec is not None and spec.loader is not None
    if spec.name in sys.modules:
        return sys.modules[spec.name]
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


RELEASE_TAG = "v0.1.0"
# A fixture commit never depends on the user's identity, signing, hooks or line endings.
GIT_FIXTURE_CONFIG: tuple[str, ...] = (
    "-c", "user.name=nf fixture",
    "-c", "user.email=fixture@example.invalid",
    "-c", "commit.gpgsign=false",
    "-c", "tag.gpgsign=false",
    "-c", "core.hooksPath=.nf-fixture-no-hooks",
    "-c", "core.autocrlf=false",
    "-c", "init.defaultBranch=main",
)


def git_fixture(repo: Path, *args: str) -> str:
    """Run one git command in a fixture repository; fails the test naming git's stderr."""

    done = subprocess.run(
        ["git", "-C", str(repo), *GIT_FIXTURE_CONFIG, *args],
        cwd=str(repo), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60, check=False,
    )
    if done.returncode == 128 and "working directory: Permission denied" in done.stderr:
        pytest.skip(
            "validation_unsupported_in_sandbox: git cannot read its working directory "
            f"here: {done.stderr[:200]!r}"
        )
    assert done.returncode == 0, f"git {args[0]} failed: {done.stderr[:400]}"
    return done.stdout


def _step(
    release_cut: Any,
    repo: Path,
    stores: list[str],
    since: str | None = RELEASE_TAG,
    key_shapes_allowed: bool = False,
) -> Any:
    listing = "".join(f"{path}\0" for path in stores)
    calls: list[tuple[str, ...]] = []

    def git(*args: str, **_kwargs: Any) -> Any:
        calls.append(args)
        return release_cut.Completed(0, listing)

    fake = SimpleNamespace(
        root=repo,
        _git=git,
        _last_release_tag=lambda: since,
        options=SimpleNamespace(key_shapes_allowed=key_shapes_allowed),
    )
    return lambda: release_cut.ReleaseCut._step_private_names(fake), calls


def test_release_step_fails_on_a_hit_and_is_skipped_without_a_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_cut = _release_cut()
    assert release_cut.PREFLIGHT_STEPS[-2:] == ("store_snapshot", "private_names")
    repo = _repo(tmp_path)
    seeded = _seed_named_rows(repo)

    # The store scan is under test: the diff scan (NF-2026-02823) answers clean, without git.
    def clean_diff(_root: Any, since: str, _deny: Any) -> dict[str, Any]:
        return {
            "schema_id": private_names.SCHEMA_ID, "since": since, "base": "a" * 40,
            "commits": 0, "added_lines": 0, "hits": [],
        }

    monkeypatch.setattr(private_names, "scan_diff", clean_diff)

    run, calls = _step(release_cut, repo, [*_stores(seeded), "README.md"])
    with pytest.raises(release_cut.StepSkipped):
        run()
    # No list: no store is listed. Only the key-shape scan (NF-2026-03158) asks git, and
    # --key-shapes-allowed takes that away too.
    assert [args[0] for args in calls] == ["log"]
    allowed_run, allowed_calls = _step(
        release_cut, repo, [*_stores(seeded), "README.md"], key_shapes_allowed=True
    )
    with pytest.raises(release_cut.StepSkipped):
        allowed_run()
    assert allowed_calls == []

    _synthetic_list(repo)
    with pytest.raises(release_cut.StepFailed) as failed:
        run()
    text = str(failed.value)
    assert text.startswith("private_name_in_tracked_store:")
    assert f"{NEEDFIX_REL}:needfix.description:rows=1" in text
    _no_echo(text)

    private_names.scrub(repo, stores=_stores(seeded))
    assert "name none of the 2 listed names" in run()

    _write_list(repo, {"names": [{"name": NAME, "alias": 7}]})
    with pytest.raises(release_cut.StepFailed) as failed:
        run()
    assert str(failed.value).startswith("private_names_invalid:")
    _no_echo(failed.value)


def test_scrub_replaces_names_rebuilds_fts_reports_counts_and_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    seeded = _seed_named_rows(repo)
    stores = _stores(seeded)
    assert _fts_hits(repo, seeded["kb"], "entries_fts", NAME) == 1
    _synthetic_list(repo)
    deny = private_names.load(repo)
    assert deny is not None

    dry = private_names.scrub(repo, dry_run=True, stores=stores)
    assert dry["state"] == "dry_run" and dry["total"] > 0
    assert private_names.scan(repo, stores, deny)  # a dry run changes nothing

    first = private_names.scrub(repo, stores=stores)
    assert first["state"] == "scrubbed"
    changes = first["changes"]
    assert changes[f"{NEEDFIX_REL}:needfix.description"] == 1
    assert changes[f"{NEEDFIX_REL}:needfix.evidence_json"] == 1
    assert changes[f"{seeded['kb']}:entries.body"] == 1
    assert changes[f"{seeded['memory']}:memories.value"] == 1
    assert changes[f"{ROADMAP_REL}:roadmap_items.title"] == 1
    assert all(isinstance(count, int) for count in changes.values())
    assert f"{seeded['kb']}:entries_fts" in first["fts_rebuilt"]
    _no_echo(json.dumps(dry), json.dumps(first))

    assert private_names.scan(repo, stores, deny) == []
    assert _fts_hits(repo, seeded["kb"], "entries_fts", NAME) == 0
    assert _fts_hits(repo, seeded["kb"], "entries_fts", "hosted") == 1
    stored = needfix_store.get_needfix(repo, seeded["needfix_id"])
    assert stored["description"] == f"seen in hosted project and {ALIAS}"
    assert stored["evidence"] == {"note": "hosted project build"}

    second = private_names.scrub(repo, stores=stores)
    assert second["total"] == 0 and second["changes"] == {} and second["fts_rebuilt"] == []
    _no_echo(json.dumps(second), *capsys.readouterr())


def test_the_command_line_reports_without_a_list_and_never_prints_a_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    assert private_names.main(["scan", "--repo", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "no_list"
    assert private_names.main(["scrub", "--dry-run", "--repo", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "no_list"
    _write_list(repo, {"names": [{"name": NAME, "alias": NAME}]})
    assert private_names.main(["scrub", "--repo", str(repo)]) == 2
    out = capsys.readouterr().out
    assert json.loads(out)["error"].startswith("private_names_invalid:")
    _no_echo(out)


# -- review regressions -----------------------------------------------------------------


def test_update_judges_only_the_columns_it_changes(tmp_path: Path) -> None:
    """A legacy row still naming a listed name in an unchanged *_json column updates."""

    repo = _repo(tmp_path)
    created = needfix_store.capture_proposal(
        repo, title="plain intake", description="plain", tags=[NAME],
        evidence={"seen": NAME},
    )
    _synthetic_list(repo)
    needfix_store.update_needfix(
        repo, created["id"], description="still plain", tags_add=[NAME], evidence_patch={}
    )
    assert needfix_store.get_needfix(repo, created["id"])["description"] == "still plain"
    with pytest.raises(needfix_store.NeedFixValidationError) as refused:
        needfix_store.update_needfix(repo, created["id"], tags_add=[OTHER])
    assert str(refused.value) == "private_name_in_tracked_store:needfix.tags_json"
    _no_echo(refused.value)


@pytest.mark.parametrize(
    ("kwargs", "column"),
    [
        ({"description": [f"seen in {NAME}"]}, "description"),
        ({"scope": {"where": OTHER}}, "scope"),
        ({"title": ("plain", {"k": NAME.upper()})}, "title"),
        ({"tags": [NAME]}, "tags_json"),
        ({"tags_add": [f"for-{NAME.lower()}"]}, "tags_json"),
        ({"scope_files": [f"src/{NAME}.py"]}, "scope_files_json"),
        ({"evidence": {"seen": NAME}}, "evidence_json"),
        ({"evidence_patch": {"k": [OTHER]}}, "evidence_json"),
        ({"evidence_patch": {NAME: 1}}, "evidence_json"),
        ({"evidence_refs_add": [f"{NAME}/x"]}, "evidence_refs_json"),
    ],
)
def test_update_judges_every_changed_column_including_json_and_non_string_values(
    tmp_path: Path, kwargs: dict[str, Any], column: str
) -> None:
    """A list or dict, whether bound for a *_json column or sent where text is stored,
    is judged on its own strings and on its serialized JSON text before the write."""

    repo = _repo(tmp_path)
    created = needfix_store.capture_proposal(repo, title="plain intake", description="plain")
    _synthetic_list(repo)
    rows = _count(repo, NEEDFIX_REL, "needfix")
    events = _count(repo, NEEDFIX_REL, "needfix_events")
    with pytest.raises(needfix_store.NeedFixValidationError) as refused:
        needfix_store.update_needfix(repo, created["id"], **kwargs)
    assert str(refused.value) == f"private_name_in_tracked_store:needfix.{column}"
    _no_echo(refused.value)
    assert _count(repo, NEEDFIX_REL, "needfix") == rows
    assert _count(repo, NEEDFIX_REL, "needfix_events") == events
    stored = needfix_store.get_needfix(repo, created["id"])
    assert stored["description"] == "plain" and stored["title"] == "plain intake"


def _fixture_store(
    repo: Path, stem: str, schema: str, rows: list[tuple[str, tuple[Any, ...]]]
) -> str:
    relative = f".aiworkhub/fixture/{stem}.sqlite"
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as con:
        con.executescript(schema)
        for sql, params in rows:
            con.execute(sql, params)
        con.commit()
    return relative


def test_a_constraint_refused_replacement_is_named_as_such_and_rolled_back(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    relative = _fixture_store(
        repo,
        "unique",
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT UNIQUE);",
        [
            ("INSERT INTO notes(body) VALUES (?)", (NAME,)),
            ("INSERT INTO notes(body) VALUES (?)", (private_names.DEFAULT_ALIAS,)),
        ],
    )
    _synthetic_list(repo)
    with pytest.raises(private_names.PrivateNamesError) as caught:
        private_names.scrub(repo, stores=[relative])
    text = str(caught.value)
    assert text == f"tracked_store_constraint_violated:{relative}:notes.body:IntegrityError"
    assert not text.startswith(private_names.STORE_UNREADABLE_PREFIX)
    _no_echo(text)
    with contextlib.closing(sqlite3.connect(repo / relative)) as con:
        bodies = sorted(str(row[0]) for row in con.execute("SELECT body FROM notes"))
    assert bodies == sorted([NAME, private_names.DEFAULT_ALIAS])  # rolled back


def test_a_constraint_refusal_still_vacuums_the_tables_committed_before_it(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    marked = f"alpha {NAME} marker-one"
    # 'aaa' sorts and is created first, so it commits before 'notes' is refused.
    relative = _fixture_store(
        repo,
        "partial",
        "CREATE TABLE aaa(id INTEGER PRIMARY KEY, body TEXT);"
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT UNIQUE);",
        [
            ("INSERT INTO aaa(body) VALUES (?)", (marked,)),
            ("INSERT INTO aaa(body) VALUES (?)", ("filler row",)),
            ("INSERT INTO notes(body) VALUES (?)", (NAME,)),
            ("INSERT INTO notes(body) VALUES (?)", (private_names.DEFAULT_ALIAS,)),
        ],
    )
    _synthetic_list(repo)
    with pytest.raises(private_names.PrivateNamesError, match="notes.body:IntegrityError"):
        private_names.scrub(repo, stores=[relative])
    with contextlib.closing(sqlite3.connect(repo / relative)) as con:
        assert [row[0] for row in con.execute("SELECT body FROM aaa ORDER BY id")] == [
            f"alpha {private_names.DEFAULT_ALIAS} marker-one",
            "filler row",
        ]
    # The longer replacement leaves the old cell as a freeblock under the filler row;
    # only a VACUUM removes the replaced text from the file.
    raw = b"".join(
        candidate.read_bytes()
        for candidate in (repo / relative).parent.iterdir()
        if candidate.name.startswith((repo / relative).name)
    )
    assert marked.encode() not in raw


def test_a_rerun_rebuilds_an_external_content_index_a_partial_run_left_stale(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    named, clean = f"the {NAME} notes", f"the {private_names.DEFAULT_ALIAS} notes"
    # No word-bounded hit for the scrub ('_' is a word character), yet the FTS tokenizer
    # still indexes the name: an accurate index entry that must not force a rebuild.
    tooling = f"{NAME.lower()}_tool notes"
    relative = _fixture_store(
        repo,
        "external",
        "CREATE TABLE docs(id INTEGER PRIMARY KEY, body TEXT);"
        "CREATE VIRTUAL TABLE docs_fts USING fts5(body, content='docs', content_rowid='id');",
        [
            ("INSERT INTO docs(id, body) VALUES (1, ?)", (named,)),
            ("INSERT INTO docs_fts(rowid, body) VALUES (1, ?)", (named,)),
            ("INSERT INTO docs(id, body) VALUES (2, ?)", (tooling,)),
            ("INSERT INTO docs_fts(rowid, body) VALUES (2, ?)", (tooling,)),
        ],
    )
    # An earlier run committed the base-table rewrite and stopped before the rebuild.
    with contextlib.closing(sqlite3.connect(repo / relative)) as con:
        con.execute("UPDATE docs SET body = ? WHERE id = 1", (clean,))
        con.commit()
    assert _fts_hits(repo, relative, "docs_fts", NAME) == 2
    _synthetic_list(repo)
    deny = private_names.load(repo)
    assert deny is not None
    assert private_names.scan(repo, [relative], deny) == []  # the base table reads clean

    dry = private_names.scrub(repo, dry_run=True, stores=[relative])
    assert dry["fts_rebuilt"] == [f"{relative}:docs_fts"]
    first = private_names.scrub(repo, stores=[relative])
    assert first["changes"] == {} and first["fts_rebuilt"] == [f"{relative}:docs_fts"]
    assert _fts_hits(repo, relative, "docs_fts", NAME) == 1  # only the accurate row 2
    assert _fts_hits(repo, relative, "docs_fts", "hosted") == 1
    second = private_names.scrub(repo, stores=[relative])
    assert second["total"] == 0 and second["fts_rebuilt"] == []
    third = private_names.scrub(repo, dry_run=True, stores=[relative])
    assert third["fts_rebuilt"] == []
    _no_echo(json.dumps(dry), json.dumps(first), json.dumps(second), json.dumps(third))


@pytest.mark.parametrize("kind", ["absolute", "parent", "symlink"])
def test_a_store_path_outside_the_repository_is_refused(tmp_path: Path, kind: str) -> None:
    repo = _repo(tmp_path)
    outside = tmp_path / "outside.sqlite"
    with contextlib.closing(sqlite3.connect(outside)) as con:
        con.execute("CREATE TABLE notes(body TEXT)")
        con.execute("INSERT INTO notes(body) VALUES (?)", (f"{NAME} outside",))
        con.commit()
    before = outside.read_bytes()
    if kind == "absolute":
        relative = str(outside.resolve())
    elif kind == "parent":
        relative = ".aiworkhub/../../outside.sqlite"
    else:
        link = repo / ".aiworkhub" / "linked.sqlite"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(
                f"validation_unsupported_in_sandbox: symlink creation denied ({type(exc).__name__})"
            )
        relative = ".aiworkhub/linked.sqlite"
    _synthetic_list(repo)
    deny = private_names.load(repo)
    assert deny is not None
    for call in (
        lambda: private_names.scrub(repo, stores=[relative]),
        lambda: private_names.scrub(repo, dry_run=True, stores=[relative]),
        lambda: private_names.scan(repo, [relative], deny),
    ):
        with pytest.raises(private_names.PrivateNamesError) as caught:
            call()
        assert str(caught.value).startswith(f"{private_names.STORE_PATH_REFUSED_PREFIX}:")
        _no_echo(caught.value)
    assert outside.read_bytes() == before
