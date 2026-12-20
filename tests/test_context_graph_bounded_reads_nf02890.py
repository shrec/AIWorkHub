"""NF-2026-02890: every Context Graph read is an excerpt, byte-capped with a cursor, and filterable."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest

from aiworkhub import (
    context_graph,
    core,
    feature_settings,
    manager_ai_tools,
    manager_loop,
    storage_registry,
    task_store,
)

THREAD = "thread-1"
CAP = context_graph.REPLY_MAX_BYTES


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    feature_settings.update(
        root,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(root)["revision"],
    )
    return root


def _append(repo: Path, name: str, content: str, **changes: Any) -> int:
    fields: dict[str, Any] = {
        "thread_id": THREAD,
        "session_id": "session-1",
        "provider": "codex",
        "role": "assistant",
        "event_type": "message",
        "content": content,
        "source_ref": f"test:{name}",
        "idempotency_key": f"nf02890-event-{name}",
        "occurred_at": "2026-07-31T12:00:00+00:00",
    }
    fields.update(changes)
    return context_graph.append_event(repo, **fields)["event_id"]


def _search(repo: Path, **options: Any) -> dict[str, Any]:
    return context_graph.search(repo, "needle", **{"limit": 50, **options})


def _range(repo: Path, **options: Any) -> dict[str, Any]:
    return context_graph.get_range(
        repo, **{"thread_id": THREAD, "around_event_id": 1, "before": 50, "after": 50, **options}
    )


def _related(repo: Path, **options: Any) -> dict[str, Any]:
    return context_graph.related(repo, **{"node_id": "session:session-1", "limit": 50, **options})


READS: dict[str, tuple[Callable[..., dict[str, Any]], str]] = {
    "search": (_search, "results"),
    "range": (_range, "events"),
    "related": (_related, "relations"),
}
every_read = pytest.mark.parametrize(("read", "field"), READS.values(), ids=READS)


def _ids(reply: dict[str, Any], field: str) -> list[int]:
    return [row["event_id"] for row in reply[field]]


# --- excerpt and whole body ---


@every_read
def test_every_row_carries_identity_size_and_excerpt_but_no_body(repo, read, field) -> None:
    content = "é" * 3000 + " needle " + "z" * 3000
    event_id = _append(repo, "long", content)

    (row,) = read(repo)[field]

    assert row["event_id"] == event_id and row["thread_id"] == THREAD
    assert row["content_bytes"] == len(content.encode("utf-8"))
    assert 0 < len(row["excerpt"]) <= context_graph.EXCERPT_CHARS + 2
    assert "content" not in row


@pytest.mark.parametrize(
    ("query", "matched"),
    [
        ("needle", " needle "),
        ("lone needle", " needle "),
        ("cafe", "café"),
        ("src/app/x.py", "src/app/x.py"),
        ("rc/app/x.p", "src/app/x.py"),
    ],
)
def test_a_search_excerpt_is_centred_on_the_match(repo, query: str, matched: str) -> None:
    _append(repo, "long", f"lone needleless start {'a ' * 2000} {matched} {'b ' * 2000} end")

    (row,) = context_graph.search(repo, query)["results"]

    excerpt = row["excerpt"]
    assert excerpt[0] == excerpt[-1] == "…"
    middle = excerpt.index(matched) + len(matched) / 2
    assert abs(middle - len(excerpt) / 2) <= 2


def test_the_whole_body_is_returned_only_on_request(repo) -> None:
    content = "needle " + "word " * 1000 + "end"
    event_id = _append(repo, "long", content)
    _append(repo, "next", "needle next")

    assert _range(repo, full=True)["events"][0]["content"] == content
    assert {row["content"] for row in _search(repo, full=True)["results"]} == {content, "needle next"}
    alone = _range(repo, around_event_id=event_id, before=0, after=0)
    assert [row["content"] for row in alone["events"]] == [content]


def test_a_body_over_the_cap_is_read_whole_in_slices(repo) -> None:
    content = ('"é\n\\' * 13_000)[: 45_000] + "end"
    _append(repo, "huge", content)
    _append(repo, "after", "small neighbour")

    body, ids, cursor = "", [], ""
    while True:
        reply = _range(repo, full=True, cursor=cursor)
        assert context_graph.json_bytes(reply) <= CAP
        for row in reply["events"]:
            ids.append(row["event_id"])
            if row["event_id"] == 1:
                assert row.get("content_offset", 0) == len(body)
                body += row["content"]
                assert row.get("content_complete", True) is (body == content)
        cursor = reply["next_cursor"]
        assert reply["truncated"] is bool(cursor)
        if not cursor:
            break
    assert body == content
    assert len(ids) > 3 and ids[-1] == 2 and set(ids[:-1]) == {1}


# --- the reply cap and its cursor ---


@every_read
def test_the_cap_splits_a_reply_and_the_cursor_loses_and_repeats_nothing(repo, read, field) -> None:
    expected = [_append(repo, f"{n}", f"{'needle ' * (n % 7 + 1)}{'é' * 900}") for n in range(50)]

    found, pages, cursor = [], 0, ""
    while True:
        reply = read(repo, cursor=cursor)
        assert context_graph.json_bytes(reply) <= CAP
        assert reply["count"] == len(reply[field]) > 0
        assert reply["truncated"] is bool(reply["next_cursor"])
        found += _ids(reply, field)
        pages += 1
        cursor = reply["next_cursor"]
        if not cursor:
            break
        # An event recorded between two pages moves the bm25 ranks and joins no open window.
        _append(repo, f"late-{pages}", "needle needle needle")

    assert pages > 1
    assert len(found) == len(set(found))
    if field == "relations":
        assert found == expected[::-1]
    elif field == "events":
        # The first page took its window when only these events existed.
        assert found == expected
    else:
        assert sorted(found) == expected


def test_a_page_may_end_between_two_relations_of_one_event(repo) -> None:
    _append(repo, "one", "needle", task_id="TASK-1")
    uid = _search(repo)["results"][0]["event_uid"]
    whole = _related(repo, node_id=f"event:{uid}")
    assert whole["count"] == 5 and whole["truncated"] is False

    edges, cursor = [], ""
    while True:
        reply = _related(repo, node_id=f"event:{uid}", cursor=cursor, max_bytes=3400)
        assert context_graph.json_bytes(reply) <= 3400 and reply["count"] < 5
        edges += reply["relations"]
        cursor = reply["next_cursor"]
        if not cursor:
            break
    assert edges == whole["relations"]


@every_read
def test_a_cursor_continues_only_its_own_request(repo, read, field) -> None:
    for n in range(50):
        _append(repo, f"{n}", f"needle {'é' * 900}")
    cursor = read(repo)["next_cursor"]

    with pytest.raises(context_graph.ContextGraphError, match="cursor_request_mismatch"):
        read(repo, cursor=cursor, roles=["assistant"])
    for broken in ("%%%", "e30", "x" * 5000):
        with pytest.raises(context_graph.ContextGraphError, match="invalid_cursor"):
            read(repo, cursor=broken)


# --- filters ---


@every_read
@pytest.mark.parametrize(
    "filters",
    [
        {"roles": ["user"]},
        {"event_types": ["decision"]},
        {"exclude_event_types": ["noise", "message"]},
        {"since": "2026-08-01"},
        {"since": "2026-08-01T00:00:00Z"},
        {"roles": ["user"], "event_types": ["decision"], "since": "2026-08-01"},
    ],
)
def test_a_filter_selects_before_the_limit(repo, read, field, filters) -> None:
    _append(repo, "center", "needle")
    wanted = _append(
        repo, "wanted", "needle", role="user", event_type="decision",
        occurred_at="2026-08-01T00:00:00Z",
    )
    for n in range(12):
        # Textually after the bound, but an earlier instant: 2026-07-31T22:00Z.
        _append(
            repo, f"noise-{n}", "needle", event_type="noise",
            occurred_at="2026-08-01T03:00:00+05:00",
        )
    limit = {"before": 1, "after": 1} if field == "events" else {"limit": 1}

    assert _ids(read(repo, **limit, **filters), field) == [wanted]


@pytest.mark.parametrize("name", ["search", "related"])
def test_thread_id_filters_search_and_related(repo, name: str) -> None:
    read, field = READS[name]
    wanted = _append(repo, "a", "needle", thread_id="thread-2")
    _append(repo, "b", "needle")

    assert _ids(read(repo, thread_id="thread-2", limit=1), field) == [wanted]
    with pytest.raises(context_graph.ContextGraphError, match="unknown_thread_id:thread-9"):
        read(repo, thread_id="thread-9")


@every_read
@pytest.mark.parametrize(
    ("filters", "error"),
    [
        ({"roles": ["user", "robot"]}, "unknown_roles:robot"),
        ({"event_types": ["mesage"]}, "unknown_event_types:mesage"),
        ({"exclude_event_types": ["noise"]}, "unknown_exclude_event_types:noise"),
        ({"event_types": ["two words"]}, "unknown_event_types:two words"),
        ({"since": "yesterday"}, "invalid_since:yesterday"),
        ({"roles": "user"}, "invalid_roles"),
    ],
)
def test_an_unknown_filter_value_is_refused_by_name(repo, read, field, filters, error) -> None:
    _append(repo, "a", "needle")

    with pytest.raises(context_graph.ContextGraphError) as refused:
        read(repo, **filters)

    assert str(refused.value) == error


# --- the literal fallback ---


@pytest.mark.parametrize(
    ("query", "content"),
    [
        ("%_", "rate 50%_x"),
        ("rc/aiworkhub/cor", "see src/aiworkhub/core.py"),
        ("F-2026-0000", "card NF-2026-00001 closed"),
        ("((", "call f((1))"),
        (r"emp\lo", r"open C:\temp\log now"),
    ],
)
def test_a_query_fts_cannot_answer_falls_back_to_the_literal_text(repo, query, content) -> None:
    wanted = _append(repo, "wanted", content)
    _append(repo, "decoy", "rate 50 x, see src aiworkhub core, card NF 2026 1, call f 1, pattern d")

    reply = context_graph.search(repo, query)

    assert reply["fallback"] is True
    assert _ids(reply, "results") == [wanted]


def test_an_indexed_match_is_no_fallback_and_a_later_page_repeats_the_first_pages_answer(repo) -> None:
    for n in range(50):
        _append(repo, f"{n}", f"needle 50%_x {'é' * 900}")

    for query, fallback in (("needle", False), ("%_", True)):
        first = context_graph.search(repo, query, limit=50)
        later = context_graph.search(repo, query, limit=50, cursor=first["next_cursor"])
        assert first["truncated"] is True and later["count"] > 0
        assert (first["fallback"], later["fallback"]) == (fallback, fallback)


# --- the schema ---


def test_only_the_first_append_executes_the_schema(repo, monkeypatch) -> None:
    statements: list[str] = []
    connect = context_graph._connect

    def traced(*args: Any, **kwargs: Any) -> Any:
        con, repo_id = connect(*args, **kwargs)
        con.set_trace_callback(statements.append)
        return con, repo_id

    monkeypatch.setattr(context_graph, "_connect", traced)

    def ddl(name: str) -> int:
        statements.clear()
        _append(repo, name, "needle")
        return sum("CREATE " in statement for statement in statements)

    assert ddl("first") > 0
    assert ddl("second") == 0

    # A database given another schema is migrated by its next writer.
    registry = storage_registry.load_storage_registry(repo)
    with closing(sqlite3.connect(storage_registry.resolve_database_path(registry, "transcript"))) as con:
        con.execute("UPDATE context_projection_meta SET value='old' WHERE key='schema_sha256'")
        con.execute("DROP TABLE context_last_search_refs")
        con.commit()
    assert ddl("third") > 0
    assert ddl("fourth") == 0


# --- the manager surface ---


@pytest.fixture
def manager_repo(repo, monkeypatch) -> Path:
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {
        "ok": True, "role": "manager", "provider": "codex", "repo": str(repo),
        "manager_route": {"provider": "codex", "session_id": THREAD, "thread_id": THREAD},
    })
    return repo


def test_the_manager_tools_pass_every_option_and_stay_under_the_cap(manager_repo) -> None:
    for n in range(50):
        _append(manager_repo, f"{n}", f"needle {'é' * 900}", role="user" if n % 2 else "assistant")
    options = {"roles": ["assistant"], "event_types": ["message"], "since": "2026-07-01"}
    reads: tuple[tuple[Callable[..., dict[str, Any]], dict[str, Any], str], ...] = (
        (manager_ai_tools.context_graph_search, {"query": "needle", "limit": 50}, "results"),
        (
            manager_ai_tools.context_graph_range,
            {"thread_id": THREAD, "around_event_id": 1, "after": 50}, "events",
        ),
        (
            manager_ai_tools.context_graph_related,
            {"node_id": "session:session-1", "limit": 50}, "relations",
        ),
    )
    for read, request, field in reads:
        found, cursor = [], ""
        while True:
            reply = read(**request, **options, cursor=cursor)
            assert reply["ok"] is True and reply["manager"]["session_id"] == THREAD
            assert context_graph.json_bytes(reply) <= CAP
            found += _ids(reply, field)
            cursor = reply["next_cursor"]
            if not cursor:
                break
        assert sorted(found) == list(range(1, 51, 2)), field
        assert read(**request, roles=["robot"])["error"] == "unknown_roles:robot"


def test_a_later_search_page_keeps_the_earlier_pages_followable(manager_repo) -> None:
    for n in range(50):
        _append(manager_repo, f"{n}", f"needle {'é' * 900}")
    first = manager_ai_tools.context_graph_search(query="needle", limit=50)
    later = manager_ai_tools.context_graph_search(
        query="needle", limit=50, cursor=first["next_cursor"]
    )

    for page in (first, later):
        manager_ai_tools.context_graph_range(
            thread_id=THREAD, around_event_id=page["results"][0]["event_id"]
        )

    telemetry = context_graph.status(manager_repo)["query_telemetry"]["by_operation"]
    assert telemetry["search"]["followed"] == 2


def test_the_manager_loop_brief_renders_the_search_excerpts(manager_repo) -> None:
    _append(manager_repo, "turn", f"{'a ' * 3000} manager_loop decision kept {'b ' * 3000}")

    (row,) = manager_loop._manager_context(manager_repo)["results"]

    assert "manager_loop decision kept" in row["excerpt"]
    assert "content" not in row


def test_the_memory_review_report_is_cut_by_the_same_budget() -> None:
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("CREATE TABLE memories(id INTEGER PRIMARY KEY,key,value,tags,updated_at)")
        con.executemany(
            "INSERT INTO memories(key,value,tags,updated_at) VALUES(?,?,'','2020-01-01T00:00:00+00:00')",
            [(f"old.{n}", f"w{n} " + "é" * 5000) for n in range(50)],
        )
        report = manager_ai_tools.memory_review_from_connection(con, limit=50)
        short = manager_ai_tools.memory_review_from_connection(con, limit=2)

    assert context_graph.json_bytes(report) <= 16 * 1024
    assert report["truncated"] is True and 2 < len(report["candidates"]) < 50
    assert report["candidates_omitted"] == 50 - len(report["candidates"])
    assert short["candidates"] == report["candidates"][:2] and short["candidates_omitted"] == 48
