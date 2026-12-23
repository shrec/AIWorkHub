"""NF-2026-00998: aiworkhub_task_amend_pending can replace a card's deny_read.

deny_read limits used to be checked only at launch and amend could not change
deny_read, so a card whose deny_read the launch refused was blocked forever.
amend_pending now takes ``deny_read`` (a REPLACEMENT list, ``[]`` clears it,
omitted keeps it), validated by task_create's own ``validate_read_surface``.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import manager_card_amend, task_store  # noqa: E402
from test_manager_card_amend_nf02241 import (  # noqa: E402,F401  (fixture reuse)
    _events,
    _insert_card,
    _stored,
    manager_repo,
)


def test_amend_replaces_deny_read_and_records_it(manager_repo: Path) -> None:
    _insert_card(manager_repo, "DENY_1", deny_read=["docs/*.md"])

    result = manager_card_amend.amend_pending("DENY_1", deny_read=["secrets/**", " docs/x.md "])

    assert result["ok"] is True, result
    assert result["state"] == "amended"
    assert result["fields"] == ["deny_read"]
    assert result["deny_read_before"] == ["docs/*.md"]
    # The validated (stripped, deduplicated) globs are what lands.
    assert result["deny_read_after"] == ["secrets/**", "docs/x.md"]
    card = _stored(manager_repo, "DENY_1")
    assert card["deny_read"] == ["secrets/**", "docs/x.md"]
    entry = card["history"][-1]
    assert entry["event"] == task_store.CARD_AMENDED_PENDING_EVENT
    assert entry["fields"] == ["deny_read"]
    assert entry["deny_read_before"] == ["docs/*.md"]
    assert entry["deny_read_after"] == ["secrets/**", "docs/x.md"]
    event, payload = _events(manager_repo, "DENY_1")[-1]
    assert event == task_store.CARD_AMENDED_PENDING_EVENT
    assert payload["deny_read_after"] == ["secrets/**", "docs/x.md"]
    assert result["card_content_sha256"] == task_store.card_content_identity(card)


def test_amend_empty_list_clears_deny_read(manager_repo: Path) -> None:
    _insert_card(manager_repo, "DENY_2", deny_read=["docs/*.md"])

    result = manager_card_amend.amend_pending("DENY_2", deny_read=[])

    assert result["ok"] is True, result
    assert result["fields"] == ["deny_read"]
    assert result["deny_read_before"] == ["docs/*.md"]
    assert result["deny_read_after"] == []
    assert "deny_read" not in _stored(manager_repo, "DENY_2")


def test_invalid_glob_refused_with_validator_code_and_card_unchanged(
    manager_repo: Path,
) -> None:
    _insert_card(manager_repo, "DENY_3", deny_read=["docs/*.md"])
    before = _stored(manager_repo, "DENY_3")
    events_before = _events(manager_repo, "DENY_3")

    result = manager_card_amend.amend_pending("DENY_3", deny_read=["[z-a]"])

    assert result["ok"] is False
    assert result["error"] == "deny_read_glob_invalid:[z-a]"
    assert _stored(manager_repo, "DENY_3") == before
    assert _events(manager_repo, "DENY_3") == events_before


def test_malformed_deny_read_refused_with_invalid_code(manager_repo: Path) -> None:
    _insert_card(manager_repo, "DENY_4")
    before = _stored(manager_repo, "DENY_4")

    result = manager_card_amend.amend_pending("DENY_4", deny_read=["../outside"])

    assert result["ok"] is False
    assert result["error"].startswith("deny_read_invalid:bad_component"), result
    assert _stored(manager_repo, "DENY_4") == before


def test_omitted_deny_read_is_kept(manager_repo: Path) -> None:
    _insert_card(manager_repo, "DENY_5", deny_read=["docs/*.md"])

    result = manager_card_amend.amend_pending("DENY_5", allowed_writes=["tests/test_widget.py"])

    assert result["ok"] is True, result
    assert result["fields"] == ["allowed_writes"]
    assert "deny_read_before" not in result
    assert _stored(manager_repo, "DENY_5")["deny_read"] == ["docs/*.md"]


def test_launched_card_refuses_deny_read_amend(manager_repo: Path) -> None:
    _insert_card(
        manager_repo, "DENY_6", deny_read=["docs/*.md"],
        status="processing", worker_status="claimed", claimed_by="worker",
    )
    before = _stored(manager_repo, "DENY_6")

    result = manager_card_amend.amend_pending("DENY_6", deny_read=[])

    assert result["ok"] is False
    assert result["error"].startswith("task_amend_pending_refused:"), result
    assert _stored(manager_repo, "DENY_6") == before


def test_server_tool_exposes_deny_read() -> None:
    from aiworkhub import server

    tool = getattr(server.aiworkhub_task_amend_pending, "fn", server.aiworkhub_task_amend_pending)
    parameter = inspect.signature(tool).parameters["deny_read"]
    assert parameter.default is None
    assert "deny_read:" in (inspect.getdoc(tool) or "")
