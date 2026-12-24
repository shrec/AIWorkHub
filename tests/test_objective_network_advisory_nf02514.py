"""NF-2026-02514: create-time ``objective_requires_network`` advisory.

Workers have no network access and no arbitrary shell. An objective or
acceptance item that needs a download is flagged as an advisory on task_create
and needfix_convert/preview (never a refusal), and the manager contract banner
states the worker capability envelope.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    card_contract_advice,
    core,
    needfix_store,
    server,
    task_create_warnings,
    task_store,
)

CODE = "objective_requires_network"
ENVELOPE = (
    "Workers have no network access and no arbitrary shell; "
    "vendor third-party files into the repo before launch."
)
HEADER_OBJECTIVE = "obtain the vendored header from https://example.com/a/b.h and wire it in"


@pytest.mark.parametrize(
    "text",
    [
        "see https://example.com/x for details",
        "http://host/y",
        "Download the archive",
        "FETCH the dataset",
        "run curl -sS the page",
        "use wget to grab it",
        "obtain the header from upstream",
        "then pip install requests",
        "then NPM  install left-pad",
    ],
)
def test_detector_flags_network_prose(text: str) -> None:
    rows = task_create_warnings.objective_network_advisories(text, [])
    assert len(rows) == 1 and rows[0]["code"] == CODE
    assert rows[0]["evidence"] and rows[0]["evidence"] in text


def test_detector_scans_acceptance_and_accepts_one_string() -> None:
    assert task_create_warnings.objective_network_advisories("fix it", ["ok", "fetch x"])
    assert task_create_warnings.objective_network_advisories("fix it", "pip install x")


@pytest.mark.parametrize(
    "text",
    [
        "edit src/aiworkhub/core.py",
        "read docs/fetch_policy.md first",
        "update src/aiworkhub/fetch.py",
        "the downloader and prefetcher stay unchanged",
        "ordinary prose about a worker",
    ],
)
def test_detector_has_no_false_positive_on_paths(text: str) -> None:
    assert task_create_warnings.objective_network_advisories(text, [text]) == []
    assert task_create_warnings.objective_network_advisory_fields(text, [text]) == {}


def test_evidence_is_capped_and_first_match_wins() -> None:
    long_url = "https://example.com/" + "a" * 400
    rows = task_create_warnings.objective_network_advisories(f"get {long_url}", [])
    assert len(rows[0]["evidence"]) == 120
    both = task_create_warnings.objective_network_advisories("fetch a", ["pip install b"])
    assert both[0]["evidence"] == "fetch"


def test_detector_ignores_non_string_inputs() -> None:
    assert task_create_warnings.objective_network_advisories(None, None) == []
    assert task_create_warnings.objective_network_advisories(7, [1, None]) == []


_CLAUDE_IDENTITY = {
    "provider": "claude",
    "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
    "window_id": "claude_vscode_4242",
}


@pytest.fixture
def coord(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    (root / "src" / "aiworkhub").mkdir(parents=True)
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    tok = tmp_path / "coordinator.token"
    tok.write_text("coord-token\n", encoding="utf-8")
    os.chmod(tok, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(tok))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(_CLAUDE_IDENTITY))
    return root


def _create(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(
        task_id="T_NET_A",
        title="network card",
        runner="claude_coding",
        topic="coding",
        objective="fix the bug",
        acceptance=["it works"],
        allowed_writes=["src/aiworkhub/foo.py"],
        required_outputs=["src/aiworkhub/foo.py"],
        validation=["pytest -q tests/test_foo.py"],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
    )
    kwargs.update(overrides)
    return core.create_task(**kwargs)


def test_task_create_carries_advisory_and_still_creates_the_card(coord) -> None:
    reply = _create(objective=HEADER_OBJECTIVE)
    assert reply["ok"] is True and reply["created"] is True, reply
    assert [row["code"] for row in reply["advisories"]] == [CODE]
    assert len(reply["advisories"][0]["evidence"]) <= 120


def test_task_create_flags_acceptance_item(coord) -> None:
    reply = _create(task_id="T_NET_B", acceptance=["header fetched via curl"])
    assert reply["created"] is True
    assert reply["advisories"][0]["code"] == CODE


def test_task_create_url_only_in_read_first_or_evidence_is_clean(coord) -> None:
    # create refuses a read_first path absent from the repository (NF-2026-02999).
    (coord / "docs").mkdir()
    (coord / "docs" / "fetch_policy.md").write_text("fetch policy\n", encoding="utf-8")
    reply = _create(
        task_id="T_NET_C",
        read_first=["docs/fetch_policy.md"],
        evidence="see https://example.com/report and download it manually",
    )
    assert reply["created"] is True, reply
    assert "advisories" not in reply


def test_clean_task_create_has_no_advisories_key(coord) -> None:
    reply = _create(task_id="T_NET_D", objective="edit src/aiworkhub/core.py")
    assert reply["created"] is True
    assert "advisories" not in reply


NEEDFIX_ID = "NF-2026-02514"
SCOPE = "src/aiworkhub/example_nf02514.py"
ROW: dict[str, Any] = {
    "id": NEEDFIX_ID,
    "title": "Convert a row",
    "description": "An explicit plan scope promotes a captured row.",
    "scope_files": [],
    "evidence": [],
    "provenance": {"origin": "manager_add", "verified": False},
    "reopen_generation": 0,
    "kind": "improvement",
    "status": "captured",
}


class _Store:
    NeedFixError = needfix_store.NeedFixError
    NeedFixConflictError = needfix_store.NeedFixConflictError
    NeedFixValidationError = needfix_store.NeedFixValidationError
    normalize_task_plan = staticmethod(needfix_store.normalize_task_plan)
    plan_digest = staticmethod(needfix_store.plan_digest)

    def __init__(self, convertible: bool = True) -> None:
        self.convertible = convertible

    def preview_convert(self, repo_root: Any, needfix_id: str, task_plan: Any = None) -> dict[str, Any]:
        card = needfix_store.normalize_task_plan(ROW, task_plan)
        reply: dict[str, Any] = {
            "needfix_id": needfix_id,
            "already_converted": False,
            "claimable": True,
            "convertible": self.convertible,
            "auto_promote": True,
            "task_plan": needfix_store._signed_task_plan(card),
            "plan_digest": needfix_store.plan_digest(card),
            "task_id": card["task_id"],
        }
        if not self.convertible:
            reply["refusal_reason"] = "refused_for_test"
        return reply

    def convert_needfix(
        self, repo_root: Any, needfix_id: str, create_task_fn: Any, *, task_card_builder: Any
    ) -> dict[str, Any]:
        card = task_card_builder(dict(ROW))
        return {"ok": True, "needfix_id": needfix_id, "converted_task_id": card["task_id"]}


@pytest.fixture
def needfix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def _install(convertible: bool = True) -> None:
        monkeypatch.setattr(core, "_needfix_store_module", lambda: _Store(convertible))

    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(card_contract_advice, "contract_advice", lambda *_a, **_k: {})
    monkeypatch.setattr(
        needfix_store,
        "promote_for_scoped_convert",
        lambda *_a, **_k: {"status": "accepted", "auto_promoted": True},
    )
    return _install


def _plan(objective: str) -> dict[str, Any]:
    return {
        "runner": "claude_sonnet-5",
        "topic": "needfix_conversion",
        "objective": objective,
        "acceptance": ["it works"],
        "allowed_writes": [SCOPE],
        "required_outputs": [SCOPE],
    }


def test_needfix_preview_and_one_call_commit_carry_the_same_advisories(needfix) -> None:
    needfix()
    preview = server.needfix_preview_convert(NEEDFIX_ID, task_plan=_plan(HEADER_OBJECTIVE))
    committed = server.needfix_convert(NEEDFIX_ID, task_plan=_plan(HEADER_OBJECTIVE))
    assert committed["committed"] is True
    assert preview["advisories"] == committed["advisories"]
    assert preview["advisories"][0]["code"] == CODE


def test_needfix_refusal_reply_carries_advisories(needfix) -> None:
    needfix(convertible=False)
    reply = server.needfix_convert(NEEDFIX_ID, task_plan=_plan(HEADER_OBJECTIVE))
    assert reply["committed"] is False
    assert reply["advisories"][0]["code"] == CODE


def test_clean_needfix_plan_has_no_advisories_key(needfix) -> None:
    needfix()
    assert "advisories" not in server.needfix_preview_convert(
        NEEDFIX_ID, task_plan=_plan("edit src/aiworkhub/core.py")
    )
    assert "advisories" not in server.needfix_convert(
        NEEDFIX_ID, task_plan=_plan("edit src/aiworkhub/core.py")
    )


def test_needfix_objective_defaulted_from_the_row_is_scanned(needfix, monkeypatch) -> None:
    # A plan without objective takes the NeedFix row's description: the advisory
    # scans the normalized plan the preview signs, not only the caller's fields.
    monkeypatch.setitem(ROW, "description", HEADER_OBJECTIVE)
    needfix()
    plan = _plan("unused")
    del plan["objective"]
    preview = server.needfix_preview_convert(NEEDFIX_ID, task_plan=plan)
    committed = server.needfix_convert(NEEDFIX_ID, task_plan=plan)
    assert committed["committed"] is True
    assert preview["advisories"][0]["code"] == CODE
    assert committed["advisories"] == preview["advisories"]


def test_banner_states_worker_capability_envelope() -> None:
    assert ENVELOPE in core.MCP_MANAGER_CONTRACT_BANNER
    assert server.mcp.instructions == core.MCP_MANAGER_CONTRACT_BANNER
    assert core.MANAGER_CONTRACT["operating_contract"]["banner"] == core.MCP_MANAGER_CONTRACT_BANNER
    assert "aiworkhub_" not in ENVELOPE
