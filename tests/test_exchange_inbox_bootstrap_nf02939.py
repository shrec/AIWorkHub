"""NF-2026-02939: the Exchange inbox reaches the manager at bootstrap.

``exchange_client.inbox_summary`` lists the unhandled inbox problems, ``confirm_fix``
records a confirmed id in ``handled.json`` only after the server took it, and
``aiworkhub_manager_bootstrap`` carries ``exchange_inbox`` only when a summary exists.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import exchange_client, server

TOKEN = "t" * 32


def _exchange_dir(root: Path) -> Path:
    path = root.joinpath(*exchange_client.EXCHANGE_PARTS)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _configure(root: Path, url: str = "http://127.0.0.1:9") -> None:
    config = {"url": url, "label": "hub", "token": TOKEN, "hub_id": "hub0123456789abcd"}
    (_exchange_dir(root) / exchange_client.CONFIG_NAME).write_text(json.dumps(config), "utf-8")


def _inbox_file(root: Path, problem_id: str, title: str | None = "a title", hit: bool = False) -> Path:
    directory = _exchange_dir(root) / exchange_client.INBOX_NAME
    directory.mkdir(exist_ok=True)
    row: dict[str, Any] = {
        "schema_id": exchange_client.INBOX_SCHEMA_ID,
        "problem_id": problem_id,
        "private_name_hit": hit,
        "problem": {"id": problem_id} if title is None else {"id": problem_id, "title": title},
    }
    path = directory / f"{problem_id.casefold()}.json"
    path.write_text(json.dumps(row), "utf-8")
    return path


def _handled(root: Path) -> dict[str, Any]:
    return json.loads((_exchange_dir(root) / exchange_client.HANDLED_NAME).read_text("utf-8"))


# -- inbox_summary ------------------------------------------------------------------------


def test_summary_is_none_without_client_json(tmp_path: Path) -> None:
    _inbox_file(tmp_path, "P1")
    assert exchange_client.inbox_summary(tmp_path) is None


def test_summary_is_none_with_an_empty_url(tmp_path: Path) -> None:
    _configure(tmp_path, url="")
    _inbox_file(tmp_path, "P1")
    assert exchange_client.inbox_summary(tmp_path) is None


def test_summary_is_none_without_an_inbox(tmp_path: Path) -> None:
    _configure(tmp_path)
    assert exchange_client.inbox_summary(tmp_path) is None


def test_summary_is_none_when_every_id_is_handled(tmp_path: Path) -> None:
    _configure(tmp_path)
    _inbox_file(tmp_path, "Abc")
    _inbox_file(tmp_path, "def")
    ledger = {"abc": {"verdict": "confirmed_fixed"}, "DEF": {"verdict": "still_present"}}
    (_exchange_dir(tmp_path) / exchange_client.HANDLED_NAME).write_text(json.dumps(ledger), "utf-8")
    assert exchange_client.inbox_summary(tmp_path) is None


def test_summary_counts_unhandled_and_lists_newest_limit(tmp_path: Path) -> None:
    _configure(tmp_path)
    for index, problem_id in enumerate(["P1", "P2", "P3", "P4"]):
        _inbox_file(tmp_path, problem_id, title=None if problem_id == "P4" else f"title {problem_id}",
                    hit=problem_id == "P3")
        time.sleep(0.05)
    (_exchange_dir(tmp_path) / exchange_client.HANDLED_NAME).write_text(
        json.dumps({"p1": {"verdict": "confirmed_fixed"}}), "utf-8"
    )

    summary = exchange_client.inbox_summary(tmp_path, limit=2)

    assert summary is not None
    assert summary["count"] == 3
    assert summary["skipped"] == 0
    assert summary["items"] == [
        {"problem_id": "P4", "title": None, "status": None, "fixed_in_version": None,
         "private_name_hit": False},
        {"problem_id": "P3", "title": "title P3", "status": None, "fixed_in_version": None,
         "private_name_hit": True},
    ]
    assert summary["sync"] is None
    call = summary["confirm_call"]
    assert call["tool"] == exchange_client.CONFIRM_TOOL == "aiworkhub_manager_exchange_confirm"
    assert hasattr(server, call["tool"])


def test_summary_reports_the_last_sync(tmp_path: Path) -> None:
    _configure(tmp_path)
    _inbox_file(tmp_path, "P1")
    status = {"ok": True, "at": "2026-12-21T00:00:00Z", "error": None, "pulled": 1, "new": 1, "x": 1}
    (_exchange_dir(tmp_path) / exchange_client.SYNC_STATUS_NAME).write_text(json.dumps(status), "utf-8")
    summary = exchange_client.inbox_summary(tmp_path)
    assert summary is not None
    assert summary["sync"] == {
        "ok": True, "at": "2026-12-21T00:00:00Z", "error": None, "pulled": 1, "new": 1,
    }


def test_summary_skips_and_counts_corrupt_and_oversized_files(tmp_path: Path, monkeypatch) -> None:
    _configure(tmp_path)
    good = _inbox_file(tmp_path, "good")
    _inbox_file(tmp_path, "badjson").write_text("{not json", "utf-8")
    _inbox_file(tmp_path, "notobj").write_text("[1]", "utf-8")
    _inbox_file(tmp_path, "binary").write_bytes(b"\xff\xfe\x00")
    _inbox_file(tmp_path, "mismatch").write_text(
        json.dumps({"problem_id": "other", "problem": {}}), "utf-8"
    )
    _inbox_file(tmp_path, "big").write_text(json.dumps({"pad": "x" * 4096}), "utf-8")
    monkeypatch.setattr(exchange_client, "MAX_INBOX_FILE_BYTES", good.stat().st_size + 64)

    summary = exchange_client.inbox_summary(tmp_path, limit=10)

    assert summary is not None
    assert summary["count"] == 6
    assert summary["skipped"] == 5
    assert [item["problem_id"] for item in summary["items"]] == ["good"]


def test_summary_ignores_foreign_names_and_a_corrupt_ledger(tmp_path: Path) -> None:
    _configure(tmp_path)
    _inbox_file(tmp_path, "P1")
    directory = _exchange_dir(tmp_path) / exchange_client.INBOX_NAME
    (directory / "notes.txt").write_text("x", "utf-8")
    (directory / ".P2.json.1.tmp").write_text("x", "utf-8")
    (directory / "bad name.json").write_text("{}", "utf-8")
    (_exchange_dir(tmp_path) / exchange_client.HANDLED_NAME).write_text("{broken", "utf-8")
    summary = exchange_client.inbox_summary(tmp_path)
    assert summary is not None and summary["count"] == 1


# -- confirm_fix and the handled ledger ----------------------------------------------------


def _answer(monkeypatch, reply: dict[str, Any]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake(_config, method, path, payload=None):
        calls.append((method, path))
        return reply

    monkeypatch.setattr(exchange_client, "_request", fake)
    return calls


def test_confirm_success_records_the_casefolded_id(tmp_path: Path, monkeypatch) -> None:
    _configure(tmp_path)
    _inbox_file(tmp_path, "AbC")
    _answer(monkeypatch, {"ok": True, "body": {}})

    reply = exchange_client.confirm_fix(tmp_path, " AbC ", "confirmed_fixed")

    assert reply["ok"] is True and reply["problem_id"] == "AbC"
    entry = _handled(tmp_path)["abc"]
    assert entry["verdict"] == "confirmed_fixed"
    assert entry["version"] == exchange_client.__version__
    assert isinstance(entry["at"], str) and entry["at"]
    assert exchange_client.inbox_summary(tmp_path) is None


def test_confirm_keeps_earlier_ledger_entries(tmp_path: Path, monkeypatch) -> None:
    _configure(tmp_path)
    _answer(monkeypatch, {"ok": True, "body": {}})
    assert exchange_client.confirm_fix(tmp_path, "one", "confirmed_fixed")["ok"]
    assert exchange_client.confirm_fix(tmp_path, "Two", "not_observed")["ok"]
    assert sorted(_handled(tmp_path)) == ["one", "two"]


def test_refused_confirms_record_nothing(tmp_path: Path, monkeypatch) -> None:
    _configure(tmp_path)
    calls = _answer(monkeypatch, {"ok": False, "error": "exchange_http_error"})

    assert exchange_client.confirm_fix(tmp_path, "P1", "bogus")["error"] == "exchange_verdict_invalid"
    assert exchange_client.confirm_fix(tmp_path, "../x", "confirmed_fixed")["error"] == (
        "exchange_problem_id_invalid"
    )
    assert calls == []
    assert exchange_client.confirm_fix(tmp_path, "P1", "confirmed_fixed")["error"] == (
        "exchange_http_error"
    )
    assert not (_exchange_dir(tmp_path) / exchange_client.HANDLED_NAME).exists()


def test_a_ledger_write_failure_still_returns_the_confirm_reply(tmp_path: Path, monkeypatch) -> None:
    _configure(tmp_path)
    _answer(monkeypatch, {"ok": True, "body": {}})

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(exchange_client, "_write_atomic", broken)

    reply = exchange_client.confirm_fix(tmp_path, "P1", "confirmed_fixed")

    assert reply == {
        "ok": True,
        "problem_id": "P1",
        "verdict": "confirmed_fixed",
        "version": exchange_client.__version__,
    }
    assert not (_exchange_dir(tmp_path) / exchange_client.HANDLED_NAME).exists()


def test_eviction_tolerates_non_object_ledger_values(tmp_path: Path, monkeypatch) -> None:
    _configure(tmp_path)
    _answer(monkeypatch, {"ok": True, "body": {}})
    monkeypatch.setattr(exchange_client, "MAX_HANDLED_ENTRIES", 2)
    ledger = {"junk": "x", "old": {"at": "2000-01-01T00:00:00Z"}}
    (_exchange_dir(tmp_path) / exchange_client.HANDLED_NAME).write_text(json.dumps(ledger), "utf-8")

    assert exchange_client.confirm_fix(tmp_path, "P1", "confirmed_fixed")["ok"] is True
    assert sorted(_handled(tmp_path)) == ["old", "p1"]


# -- bootstrap -----------------------------------------------------------------------------


def _bootstrap_reply(
    delivered: bool, route_repo: Path | None = None, verified: bool = True
) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "ok": True,
        "schema_id": "aiworkhub.manager_bootstrap.v2",
        "role": "manager",
        "contract_delivered": delivered,
        "task_hygiene": {"ran": True, "last": {"tasks": []}},
        "task_health": {"pending": 0, "rows": []},
    }
    if verified:
        reply["manager_route"] = {"thread_id": "thread-nf02961"}
    if route_repo is not None:
        reply["repo"] = str(route_repo)
    return reply


@pytest.fixture
def _bootstrap(monkeypatch):
    monkeypatch.setattr(server.hub_resource_queue, "bootstrap_quota_summary", lambda _root: None)
    monkeypatch.setattr(server.core, "repo_root", lambda: Path("."))

    def call(
        delivered: bool, route_repo: Path | None = None, verified: bool = True, **kwargs: Any
    ) -> dict[str, Any]:
        reply = _bootstrap_reply(delivered, route_repo, verified)
        monkeypatch.setattr(server.core, "manager_bootstrap", lambda **_kw: dict(reply))
        return server.aiworkhub_manager_bootstrap(**kwargs)

    return call


_SHAPES = ((False, {}), (False, {"include_diagnostics": True}), (True, {}))
_SUMMARY = {"count": 1, "skipped": 0, "items": [], "sync": None, "confirm_call": {}}


@pytest.mark.parametrize(("delivered", "kwargs"), _SHAPES)
def test_bootstrap_carries_exchange_inbox_when_a_summary_exists(
    monkeypatch, _bootstrap, delivered, kwargs
) -> None:
    monkeypatch.setattr(exchange_client, "inbox_summary", lambda *_a, **_k: dict(_SUMMARY))
    assert _bootstrap(delivered, **kwargs)["exchange_inbox"] == _SUMMARY


@pytest.mark.parametrize(("delivered", "kwargs"), _SHAPES)
def test_bootstrap_without_a_summary_has_no_exchange_key(
    monkeypatch, _bootstrap, delivered, kwargs
) -> None:
    monkeypatch.setattr(exchange_client, "inbox_summary", lambda *_a, **_k: None)
    without = _bootstrap(delivered, **kwargs)
    assert "exchange_inbox" not in without

    monkeypatch.setattr(exchange_client, "inbox_summary", lambda *_a, **_k: dict(_SUMMARY))
    with_summary = _bootstrap(delivered, **kwargs)
    with_summary.pop("exchange_inbox")
    assert json.dumps(with_summary, sort_keys=True) == json.dumps(without, sort_keys=True)


@pytest.mark.parametrize(("delivered", "kwargs"), _SHAPES)
def test_an_exception_in_the_summary_never_breaks_bootstrap(
    monkeypatch, _bootstrap, delivered, kwargs
) -> None:
    def boom(*_args, **_kwargs):
        raise RuntimeError("summary exploded")

    monkeypatch.setattr(exchange_client, "inbox_summary", boom)
    reply = _bootstrap(delivered, **kwargs)
    assert reply["ok"] is True and "exchange_inbox" not in reply


def test_bootstrap_reads_the_repository_inbox_end_to_end(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    _configure(tmp_path)
    _inbox_file(tmp_path, "P1", title="boom")
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    reply = _bootstrap(True)
    assert reply["exchange_inbox"]["count"] == 1
    assert reply["exchange_inbox"]["items"][0]["title"] == "boom"


def test_bootstrap_reads_the_verified_route_root_not_the_ambient_one(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    verified = tmp_path / "verified"
    ambient = tmp_path / "ambient"
    for root, title in ((verified, "from-verified"), (ambient, "from-ambient")):
        _configure(root)
        _inbox_file(root, "P1", title=title)
    monkeypatch.setattr(server.core, "repo_root", lambda: ambient)
    seen: list[Path] = []
    real = exchange_client.inbox_summary

    def spy(root: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(Path(root))
        return real(root, *args, **kwargs)

    monkeypatch.setattr(exchange_client, "inbox_summary", spy)

    reply = _bootstrap(True, route_repo=verified)

    assert seen == [verified.resolve()]
    assert reply["exchange_inbox"]["items"][0]["title"] == "from-verified"


def test_bootstrap_without_a_verified_route_never_reads_the_ambient_inbox(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    _configure(tmp_path)
    _inbox_file(tmp_path, "P1", title="ambient")
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)

    reply = _bootstrap(True, verified=False)

    assert reply["ok"] is True and "exchange_inbox" not in reply


# -- first-contact teaching block ("exchange") ---------------------------------------------

_SECRET_URL = "http://exchange-secret-host.invalid:9"
_SECRET_LABEL = "label-zz9-private"
_SECRET_HUB_ID = "hubid-zz9-private"


def _teach_configure(root: Path) -> None:
    config = {"url": _SECRET_URL, "label": _SECRET_LABEL, "token": TOKEN, "hub_id": _SECRET_HUB_ID}
    (_exchange_dir(root) / exchange_client.CONFIG_NAME).write_text(json.dumps(config), "utf-8")


def test_exchange_block_is_taught_once_exchange_is_on(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    from aiworkhub import agent_tool_instructions

    _teach_configure(tmp_path)
    monkeypatch.setattr(agent_tool_instructions, "aiworkhub_source_repo", lambda _root: False)
    block = _bootstrap(True, route_repo=tmp_path)["exchange"]

    assert block == {
        "state": "on",
        "report": server._EXCHANGE_TEACHING_REPORT,
        "confirm": server._EXCHANGE_TEACHING_CONFIRM,
    }
    encoded = json.dumps(block)
    assert len(encoded.encode("utf-8")) <= 700
    for secret in (_SECRET_URL, "exchange-secret-host", TOKEN, _SECRET_HUB_ID, _SECRET_LABEL):
        assert secret not in encoded
    # Both tools are callable-only, so the text names the listed router that reaches them.
    assert "aiworkhub_manager_call tool=aiworkhub_manager_exchange_push" in block["report"]
    assert "aiworkhub_manager_call tool=aiworkhub_manager_exchange_confirm" in block["confirm"]


def test_exchange_block_in_the_source_repository_imports_instead_of_confirming(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    from aiworkhub import agent_tool_instructions

    _teach_configure(tmp_path)
    monkeypatch.setattr(agent_tool_instructions, "aiworkhub_source_repo", lambda _root: True)
    block = _bootstrap(True, route_repo=tmp_path)["exchange"]

    assert block == {
        "state": "on",
        "report": server._EXCHANGE_TEACHING_REPORT,
        "import": server._EXCHANGE_TEACHING_IMPORT,
    }
    assert len(json.dumps(block).encode("utf-8")) <= 700


@pytest.mark.parametrize("kwargs", ({}, {"include_diagnostics": True}))
def test_exchange_block_is_absent_when_the_contract_is_suppressed(
    tmp_path: Path, _bootstrap, kwargs
) -> None:
    _teach_configure(tmp_path)
    reply = _bootstrap(False, route_repo=tmp_path, **kwargs)
    assert "exchange" not in reply


def test_exchange_block_is_absent_without_exchange_and_the_rest_is_unchanged(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    monkeypatch.setattr(exchange_client, "inbox_summary", lambda *_a, **_k: None)
    off = _bootstrap(True, route_repo=tmp_path)
    assert "exchange" not in off

    _teach_configure(tmp_path)
    on = _bootstrap(True, route_repo=tmp_path)
    on.pop("exchange")
    assert json.dumps(on, sort_keys=True) == json.dumps(off, sort_keys=True)


def test_exchange_block_is_absent_for_an_empty_url(tmp_path: Path, _bootstrap) -> None:
    _configure(tmp_path, url="")
    assert "exchange" not in _bootstrap(True, route_repo=tmp_path)


def test_exchange_block_is_absent_without_a_verified_route(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    _teach_configure(tmp_path)
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    assert "exchange" not in _bootstrap(True, verified=False)


def test_exchange_block_is_absent_when_the_seat_is_refused(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    _teach_configure(tmp_path)
    monkeypatch.setattr(
        server, "_manager_write_root", lambda *_a, **_k: (None, {"ok": False, "error": "seat"})
    )
    assert "exchange" not in _bootstrap(True, route_repo=tmp_path)


def test_an_exception_building_the_exchange_block_leaves_bootstrap_intact(
    tmp_path: Path, monkeypatch, _bootstrap
) -> None:
    _teach_configure(tmp_path)
    monkeypatch.setattr(exchange_client, "inbox_summary", lambda *_a, **_k: None)
    baseline = _bootstrap(True, route_repo=tmp_path)
    baseline.pop("exchange")

    def boom(*_args, **_kwargs):
        raise RuntimeError("config exploded")

    monkeypatch.setattr(exchange_client, "load_config", boom)
    reply = _bootstrap(True, route_repo=tmp_path)

    assert reply["ok"] is True and "exchange" not in reply
    assert json.dumps(reply, sort_keys=True) == json.dumps(baseline, sort_keys=True)
