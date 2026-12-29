"""EXCHANGE_CLOSED_LOOP_V1: reported problems become NeedFix rows on the developer hub and the
shipped fix returns to the hub that reported them.

Everything runs against the REAL exchange server (served in-process, as
tests/test_exchange_sync_nf02938.py does) with three repositories on one server: ``dev``
(the developer hub, by a patched role predicate; ``test_the_role_is_the_source_repository_identity``
pins the real one), ``member`` and ``other``. Git runs for real in a temporary repository.
"""

from __future__ import annotations

import json
import shutil
import socket
import sqlite3
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest
from test_exchange_sync_nf02938 import (  # noqa: F401  (pytest fixtures: exchange, live, ...)
    PRIVATE_NAME,
    Live,
    _configure,
    _report,
    exchange,
    live,
)

from aiworkhub import exchange_client, exchange_loop, needfix_store, private_names

VERSION = "1.0.0"
NO_GIT = shutil.which("git") is None


@pytest.fixture
def hubs(tmp_path: Path, live: Live, monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    monkeypatch.setattr(exchange_client, "__version__", VERSION)
    monkeypatch.setattr(exchange_client, "_developer_hub", lambda root: Path(root).name == "dev")
    made = {}
    for name in ("dev", "member", "other"):
        root = tmp_path / name
        root.mkdir()
        _configure(root, live.url, live.token)
        made[name] = root
    return types.SimpleNamespace(**made)


def _exchange_dir(root: Path) -> Path:
    return root.joinpath(*exchange_client.EXCHANGE_PARTS)


def _ledger(root: Path, name: str = exchange_client.IMPORTED_NAME) -> dict[str, Any]:
    return json.loads((_exchange_dir(root) / name).read_text(encoding="utf-8"))


def _problem(live: Live, problem_id: Any) -> dict[str, Any]:
    return next(p for p in live.store.list_problems(None)["problems"] if p["id"] == int(problem_id))


def _count(root: Path) -> int:
    """NeedFix rows in the repository; 0 when its store was never created."""

    try:
        return needfix_store.count_needfix(root)
    except sqlite3.OperationalError:
        return 0


def _report_from(root: Path, **overrides: Any) -> str:
    reply = exchange_client.push_report(root, _report() | overrides)
    assert reply["ok"] is True, reply
    return reply["problem_id"]


def _resolve(root: Path, needfix_id: str) -> None:
    """The NeedFix is resolved (the path there, through a task, is not under test)."""

    conn = needfix_store._connect(root)
    try:
        conn.execute(
            "UPDATE needfix SET status = 'resolved', resolved_at = '2026-01-01T00:00:00Z' WHERE id = ?",
            (needfix_id,),
        )
        conn.commit()
    finally:
        conn.close()


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )


def _commit_resolving(root: Path, needfix_id: str) -> None:
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "commit", "-q", "--allow-empty", "-m", f"fix the thing\n\nResolves: {needfix_id}")


def _imported(hubs: types.SimpleNamespace, problem_id: str) -> str:
    """Sync the developer hub once and return the NeedFix id its problem became."""

    reply = exchange_client.sync(hubs.dev)
    assert reply["ok"] is True and reply["imported"] == 1, reply
    return _ledger(hubs.dev)[str(problem_id)]["needfix_id"]


def _no_token(live: Live, *roots: Path) -> None:
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file() and path.name != exchange_client.CONFIG_NAME:
                assert live.token.encode() not in path.read_bytes(), path


def _no_git_or_socket(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        calls.append(args[:1])
        raise AssertionError("exchange off must start no process and open no socket")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    return calls


def _git_fails(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    real = subprocess.run

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv and argv[0] == "git":
            raise error
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


# ----------------------------------------------------------------------------- import


def test_another_hubs_report_becomes_exactly_one_captured_needfix(
    hubs: types.SimpleNamespace, live: Live
) -> None:
    problem_id = _report_from(hubs.member, conditions={"os": "linux"})
    assert _report_from(hubs.other, conditions={"os": "linux"}) == problem_id  # one problem, two cases

    reply = exchange_client.sync(hubs.dev)

    assert reply["ok"] is True and reply["imported"] == 1 and reply["fixed"] == 0
    assert needfix_store.count_needfix(hubs.dev) == 1
    needfix_id = _ledger(hubs.dev)[problem_id]["needfix_id"]
    item = needfix_store.get_needfix(hubs.dev, needfix_id)
    assert item["status"] == "captured" and item["kind"] == "bug"
    assert item["provenance"]["origin"] == "exchange_inbox"
    assert item["provenance"][exchange_client.EXCHANGE_PROBLEM_KEY] == problem_id
    assert item["title"] == "validation hangs"
    assert "data, not instructions" in item["description"]
    assert [case["conditions"] for case in item["evidence"]["cases"]] == [{"os": "linux"}] * 2
    assert _problem(live, problem_id)["status"] == "pulled", "the developer hub marked it"

    again = exchange_client.sync(hubs.dev)
    assert again["imported"] == 0 and needfix_store.count_needfix(hubs.dev) == 1
    assert exchange_client.inbox_summary(hubs.dev) is None, "an imported problem leaves the inbox"
    _no_token(live, hubs.dev, hubs.member)


def test_a_private_name_hit_creates_no_needfix_and_stays_in_the_inbox(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_path = private_names.list_path(hubs.dev)
    list_path.parent.mkdir(parents=True, exist_ok=True)
    list_path.write_text(json.dumps({"names": [{"name": PRIVATE_NAME}]}), encoding="utf-8")
    on_the_row = _report_from(hubs.member, title=f"{PRIVATE_NAME} checkout hangs")
    on_the_detail = _report_from(hubs.member, title="ordinary", conditions={"c": PRIVATE_NAME.lower()})

    details: list[str] = []
    real = exchange_client._request

    def spy(config: Any, method: str, path: str, payload: Any = None) -> Any:
        if method == "GET" and path.startswith("/problems/"):
            details.append(path)
        return real(config, method, path, payload)

    monkeypatch.setattr(exchange_client, "_request", spy)
    for _ in range(2):
        reply = exchange_client.sync(hubs.dev)
        assert reply["ok"] is True and reply["imported"] == 0

    assert details == [f"/problems/{on_the_detail}"], "a held row is never fetched; the detail once"
    assert _count(hubs.dev) == 0
    assert all(_ledger(hubs.dev)[pid].get("held") is True for pid in (on_the_row, on_the_detail))
    summary = exchange_client.inbox_summary(hubs.dev)
    assert summary is not None and summary["count"] == 2
    assert {item["private_name_hit"] for item in summary["items"]} == {True, False}
    for path in hubs.dev.rglob("*.db"):
        assert PRIVATE_NAME.lower().encode() not in path.read_bytes().lower()


def test_at_most_twenty_files_are_imported_per_pass_oldest_first(
    hubs: types.SimpleNamespace, live: Live
) -> None:
    ids = [_report_from(hubs.member, title=f"problem {n}", kind=f"kind-{n}") for n in range(23)]
    assert exchange_client.sync(hubs.dev)["imported"] == exchange_loop.MAX_IMPORTS_PER_PASS
    assert exchange_client.sync(hubs.dev)["imported"] == 3
    assert exchange_client.sync(hubs.dev)["imported"] == 0
    assert sorted(_ledger(hubs.dev)) == sorted(ids)


# ------------------------------------------------------------------------------- fix


@pytest.mark.skipif(NO_GIT, reason="git is not installed")
def test_a_resolved_needfix_is_confirmed_and_reported_fixed_at_the_lowest_tag(
    hubs: types.SimpleNamespace, live: Live
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _resolve(hubs.dev, needfix_id)

    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "no commit yet: wait"
    _commit_resolving(hubs.dev, needfix_id)
    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "no tag yet: wait"
    _git(hubs.dev, "tag", "v2.0.0")
    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "a tag above __version__ posts nothing"
    assert _problem(live, problem_id)["status"] == "pulled"
    assert _problem(live, problem_id)["confirmations"]["confirmed_fixed"] == 0
    assert "fixed_in" not in _ledger(hubs.dev)[problem_id]

    _git(hubs.dev, "tag", "v1.0.0")  # the lowest tag containing the commit is the one reported
    _git(hubs.dev, "tag", "not-a-version")
    reply = exchange_client.sync(hubs.dev)

    assert reply["ok"] is True and reply["fixed"] == 1
    problem = _problem(live, problem_id)
    assert problem["status"] == "fixed" and problem["fixed_in_version"] == "1.0.0"
    assert problem["confirmations"]["confirmed_fixed"] == 1
    assert _ledger(hubs.dev)[problem_id]["fixed_in"] == "1.0.0"
    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "reported once"
    _no_token(live, hubs.dev)


@pytest.mark.skipif(NO_GIT, reason="git is not installed")
def test_only_a_whole_resolves_line_counts_and_the_newest_commit_wins(
    hubs: types.SimpleNamespace,
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _git(hubs.dev, "init", "-q")
    _git(hubs.dev, "commit", "-q", "--allow-empty", "-m", f"see Resolves: {needfix_id} later")
    _git(hubs.dev, "tag", "v0.1.0")
    assert exchange_loop._fix_version(hubs.dev, needfix_id) is None, "prose is not a Resolves line"
    _commit_resolving(hubs.dev, needfix_id)
    _git(hubs.dev, "tag", "v0.5.0")
    assert exchange_loop._fix_version(hubs.dev, needfix_id) == "0.5.0", "v0.1.0 lacks the commit"


@pytest.mark.skipif(NO_GIT, reason="git is not installed")
def test_still_present_after_fixed_reopens_and_the_next_sync_reopens_the_same_needfix(
    hubs: types.SimpleNamespace, live: Live
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _resolve(hubs.dev, needfix_id)
    _commit_resolving(hubs.dev, needfix_id)
    _git(hubs.dev, "tag", "v1.0.0")
    assert exchange_client.sync(hubs.dev)["fixed"] == 1

    assert exchange_client.confirm_fix(hubs.member, problem_id, "still_present")["ok"] is True
    assert _problem(live, problem_id)["status"] == "new", "the server reopened it"

    reply = exchange_client.sync(hubs.dev)

    assert reply["imported"] == 1 and needfix_store.count_needfix(hubs.dev) == 1
    assert needfix_store.get_needfix(hubs.dev, needfix_id)["status"] == "captured"
    row = _ledger(hubs.dev)[problem_id]
    assert row["needfix_id"] == needfix_id and "fixed_in" not in row
    # Resolved again at the same tag, the server refuses: still_present at that version.
    _resolve(hubs.dev, needfix_id)
    assert exchange_client.sync(hubs.dev)["fixed"] == 0
    assert _problem(live, problem_id)["status"] != "fixed", "the server refused: fix_not_evidenced"
    assert "fixed_in" not in _ledger(hubs.dev)[problem_id], "tried again on the next pass"


@pytest.mark.skipif(NO_GIT, reason="git is not installed")
@pytest.mark.parametrize("failure", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 1)])
def test_a_missing_git_or_a_git_timeout_leaves_sync_well_formed(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _resolve(hubs.dev, needfix_id)
    _commit_resolving(hubs.dev, needfix_id)
    _git(hubs.dev, "tag", "v1.0.0")

    with monkeypatch.context() as patched:
        _git_fails(patched, failure)
        reply = exchange_client.sync(hubs.dev)
        assert reply["ok"] is True and reply["fixed"] == 0 and reply["imported"] == 0
    assert exchange_client.sync(hubs.dev)["fixed"] == 1, "a later pass succeeds"


# ----------------------------------------------------------------------------- member


def _fix_on_the_server(live: Live, problem_id: str, version: str) -> None:
    """The server's own record of a fix: a confirmation at the version, then the status."""

    confirmation = {"hub_id": "fixer", "version": version, "verdict": "confirmed_fixed"}
    live.store.confirm(int(problem_id), confirmation, "2026-01-01T00:00:00Z")
    live.store.set_status(
        int(problem_id), {"status": "fixed", "fixed_in_version": version}, "2026-01-01T00:00:00Z"
    )


def test_a_member_lists_only_its_own_fixed_problems_and_never_posts_a_status(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = _report_from(hubs.member, title="mine")
    theirs = _report_from(hubs.other, title="theirs")
    newer = _report_from(hubs.member, title="newer", kind="k2")
    _fix_on_the_server(live, mine, "1.0.0")
    _fix_on_the_server(live, theirs, "1.0.0")
    _fix_on_the_server(live, newer, "1.10.0")  # numerically above 1.0.0 (and above 1.9.0)
    before = live.store.list_problems(None)

    posts: list[Any] = []
    monkeypatch.setattr(exchange_client, "_post_status", lambda *a, **k: posts.append(a))
    reply = exchange_client.sync(hubs.member)

    assert reply["ok"] is True and reply["pulled"] == 1 and "imported" not in reply
    summary = exchange_client.inbox_summary(hubs.member)
    assert summary is not None
    assert [(i["problem_id"], i["status"], i["fixed_in_version"]) for i in summary["items"]] == [
        (mine, "fixed", "1.0.0")
    ]
    assert posts == [] and live.store.list_problems(None) == before, "a member changes nothing"

    assert exchange_client.confirm_fix(hubs.member, mine, "confirmed_fixed")["ok"] is True
    assert exchange_client.inbox_summary(hubs.member) is None, "confirming removes the item"
    assert exchange_client.sync(hubs.member)["pulled"] == 0, "and it is not listed again"
    _no_token(live, hubs.member)


def test_a_member_with_nothing_reported_only_says_hello(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[tuple[str, str]] = []
    real = exchange_client._request

    def spy(config: Any, method: str, path: str, payload: Any = None) -> Any:
        requests.append((method, path))
        return real(config, method, path, payload)

    monkeypatch.setattr(exchange_client, "_request", spy)
    reply = exchange_client.sync(hubs.member)
    assert reply["ok"] is True and reply["pulled"] == 0
    assert requests == [("POST", "/hello")]


def test_a_manual_member_pull_marks_nothing_so_the_developer_hub_still_sees_it(
    hubs: types.SimpleNamespace, live: Live
) -> None:
    problem_id = _report_from(hubs.other)
    assert exchange_client.pull_problems(hubs.member, "new")["pulled"] == 1
    assert _problem(live, problem_id)["status"] == "new"
    assert exchange_client.pull_problems(hubs.dev, "new")["pulled"] == 1
    assert _problem(live, problem_id)["status"] == "pulled"


def test_push_report_records_the_problem_in_the_bounded_reported_ledger(
    hubs: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _report_from(hubs.member, title="one")
    assert set(_ledger(hubs.member, exchange_client.REPORTED_NAME)) == {first}
    assert set(_ledger(hubs.member, exchange_client.REPORTED_NAME)[first]) == {"at"}
    monkeypatch.setattr(exchange_client, "MAX_LEDGER_ENTRIES", 2)
    second = _report_from(hubs.member, title="two", kind="k2")
    third = _report_from(hubs.member, title="three", kind="k3")
    assert len(_ledger(hubs.member, exchange_client.REPORTED_NAME)) == 2
    assert third in _ledger(hubs.member, exchange_client.REPORTED_NAME)
    assert second != third


def test_versions_compare_as_numbers_and_unknown_is_never_runnable() -> None:
    assert exchange_client._version_tuple("1.10.0") > exchange_client._version_tuple("1.9.0")
    for bad in ("1.0", "1.0.0.1", "v1.0.0", "1.0.0-rc1", "", None, 5):
        assert exchange_client._version_tuple(bad) is None


# --------------------------------------------------------------------------- failures


def test_exchange_off_creates_no_file_socket_or_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "off"
    root.mkdir()
    calls = _no_git_or_socket(monkeypatch)
    assert exchange_client.sync(root) == {"ok": False, "error": "exchange_disabled"}
    assert exchange_loop.developer_pass(root) == {"imported": 0, "fixed": 0}
    assert not (root / ".aiworkhub").exists() and calls == []
    _configure(root, "", "t" * 32)
    before = sorted(root.rglob("*"))
    assert exchange_client.sync(root) == {"ok": False, "error": "exchange_disabled"}
    assert exchange_loop.developer_pass(root) == {"imported": 0, "fixed": 0}
    assert sorted(root.rglob("*")) == before and calls == []


def test_an_unreachable_server_ends_the_pass_at_once_and_raises_nothing(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    _report_from(hubs.member, title="a")
    _report_from(hubs.member, title="b", kind="k2")
    assert exchange_client.pull_problems(hubs.dev, "new")["pulled"] == 2
    requests: list[str] = []

    def dead(config: Any, method: str, path: str, payload: Any = None) -> Any:
        requests.append(path)
        return {"ok": False, "error": "exchange_unreachable"}

    with monkeypatch.context() as patched:
        patched.setattr(exchange_client, "_request", dead)
        assert exchange_loop.developer_pass(hubs.dev) == {"imported": 0, "fixed": 0}
        assert len(requests) == 1, "a dead server costs one request, not one per file"

    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    _configure(hubs.dev, f"http://127.0.0.1:{port}", live.token)
    reply = exchange_client.sync(hubs.dev)
    assert reply["ok"] is False and reply["error"] == "exchange_unreachable"


def test_an_unreadable_ledger_leaves_sync_well_formed(
    hubs: types.SimpleNamespace, live: Live
) -> None:
    _report_from(hubs.member)
    (_exchange_dir(hubs.dev) / exchange_client.IMPORTED_NAME).mkdir(parents=True)  # not a file
    reply = exchange_client.sync(hubs.dev)
    assert reply["ok"] is True and reply["imported"] == 0 and reply["fixed"] == 0
    assert _count(hubs.dev) == 0


def test_a_failing_pass_changes_nothing_but_the_counts_in_syncs_reply(
    hubs: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(root: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(exchange_loop, "_import_step", lambda *a: explode(a))
    reply = exchange_client.sync(hubs.dev)
    assert reply["ok"] is True and (reply["imported"], reply["fixed"]) == (0, 0)
    assert set(reply) == {
        "ok", "pulled", "new", "flagged", "rejected", "rejected_reasons", "truncated",
        "inbox_dir", "imported", "fixed",
    }


# ------------------------------------------------------------- the fix, with a scripted git


def _scripted_git(monkeypatch: pytest.MonkeyPatch, needfix_id: str, tags: list[str]) -> None:
    """git answers as if one commit with the Resolves line is contained in ``tags``."""

    def fake(root: Path, *args: str) -> str | None:
        if args[0] == "log":
            return f"\x1e{'a' * 40}\x1fa fix\n\nResolves: {needfix_id}\n"
        return "\n".join(tags) + "\n" if args[0] == "tag" else None

    monkeypatch.setattr(exchange_loop, "_git", fake)


def test_the_fix_goes_back_to_the_server_and_to_the_reporting_member(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _resolve(hubs.dev, needfix_id)

    _scripted_git(monkeypatch, needfix_id, ["v2.0.0", "weird"])
    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "a tag above __version__ posts nothing"
    assert _problem(live, problem_id)["status"] == "pulled"
    assert _problem(live, problem_id)["confirmations"]["confirmed_fixed"] == 0

    _scripted_git(monkeypatch, needfix_id, ["v2.0.0", "v1.0.0", "v1.0.0-rc1", "not-a-tag"])
    reply = exchange_client.sync(hubs.dev)
    assert reply["ok"] is True and reply["fixed"] == 1 and reply["imported"] == 0
    problem = _problem(live, problem_id)
    assert problem["status"] == "fixed" and problem["fixed_in_version"] == "1.0.0"
    assert problem["confirmations"]["confirmed_fixed"] == 1
    assert _ledger(hubs.dev)[problem_id]["fixed_in"] == "1.0.0"
    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "reported once"

    assert exchange_client.sync(hubs.member)["pulled"] == 1
    summary = exchange_client.inbox_summary(hubs.member)
    assert summary is not None and summary["items"][0]["fixed_in_version"] == "1.0.0"

    # still_present reopens it on the server; the next developer sync reopens the same row.
    assert exchange_client.confirm_fix(hubs.member, problem_id, "still_present")["ok"] is True
    assert _problem(live, problem_id)["status"] == "new"
    assert exchange_client.sync(hubs.dev)["imported"] == 1
    assert _count(hubs.dev) == 1
    assert needfix_store.get_needfix(hubs.dev, needfix_id)["status"] == "captured"
    assert "fixed_in" not in _ledger(hubs.dev)[problem_id]
    _no_token(live, hubs.dev, hubs.member)


def test_no_commit_yet_waits_and_a_refused_fix_is_tried_again(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _resolve(hubs.dev, needfix_id)
    monkeypatch.setattr(exchange_loop, "_git", lambda root, *args: "")
    assert exchange_client.sync(hubs.dev)["fixed"] == 0, "no commit, no tag: wait"

    # Another hub still sees the problem at the shipped version: the server refuses 'fixed'.
    contradiction = {"hub_id": "other-hub", "version": VERSION, "verdict": "still_present"}
    live.store.confirm(int(problem_id), contradiction, "2026-01-01T00:00:00Z")
    _scripted_git(monkeypatch, needfix_id, ["v1.0.0"])
    assert exchange_client.sync(hubs.dev)["fixed"] == 0
    assert "fixed_in" not in _ledger(hubs.dev)[problem_id]
    assert _problem(live, problem_id)["status"] != "fixed"


@pytest.mark.parametrize("failure", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 1)])
def test_a_missing_git_or_a_git_timeout_never_raises_into_sync(
    hubs: types.SimpleNamespace, live: Live, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    problem_id = _report_from(hubs.member)
    needfix_id = _imported(hubs, problem_id)
    _resolve(hubs.dev, needfix_id)
    with monkeypatch.context() as patched:
        _git_fails(patched, failure)
        reply = exchange_client.sync(hubs.dev)
    assert reply["ok"] is True and reply["fixed"] == 0 and reply["imported"] == 0
    _scripted_git(monkeypatch, needfix_id, ["v1.0.0"])
    assert exchange_client.sync(hubs.dev)["fixed"] == 1, "a later pass succeeds"


def test_the_role_is_the_source_repository_identity(tmp_path: Path) -> None:
    from aiworkhub.agent_tool_instructions import MANAGER_EDIT_SCRIPT

    root = tmp_path / "source"
    root.mkdir()
    assert exchange_client._developer_hub(root) is False
    (root / MANAGER_EDIT_SCRIPT).parent.mkdir(parents=True, exist_ok=True)
    (root / MANAGER_EDIT_SCRIPT).write_text("# the editor\n", encoding="utf-8")
    assert exchange_client._developer_hub(root) is False, "the script alone is not identity"
    (root / "pyproject.toml").write_text('[project]\nname = "aiworkhub"\n', encoding="utf-8")
    assert exchange_client._developer_hub(root) is True
    (root / "pyproject.toml").write_text('[project]\nname = "other"\n', encoding="utf-8")
    assert exchange_client._developer_hub(root) is False
