"""NF-2026-02908: a worker the repository model policy blocks says so, and can be enabled."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import model_settings, task_store, workforce_catalog  # noqa: E402

_MODEL = "gpt-5.5-nf02908"
_WORKER_ID = "gpt-nf02908"
_LEAF = f"models.openai.codex_cli.{_MODEL}"
_ACTOR = {"role": "manager", "provider": "codex", "actor_id": "session-nf02908-manager"}
_WORKER = {
    "worker_id": _WORKER_ID,
    "adapter_id": "codex_cli",
    "model": _MODEL,
    "provider": "openai",
    "enabled": True,
    "supports": ["code"],
    "tools": ["filesystem"],
    "max_context_tokens": 200_000,
    "max_risk": "high",
}
_PREFLIGHT = {
    "providers": [
        {
            "adapter_id": "codex_cli",
            "launchable": True,
            "access_observed": True,
            "observed_models": [_MODEL],
        }
    ]
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    return root


def _upsert(root: Path, **extra: object) -> dict:
    return workforce_catalog.upsert_worker(root, {**_WORKER, **extra}, actor=_ACTOR)


def _row(root: Path) -> dict:
    catalog = workforce_catalog.build_catalog(
        root, preflight=_PREFLIGHT, cards=[], process_rows=[], usage_rows=[]
    )
    return next(row for row in catalog["workers"] if row["worker_id"] == _WORKER_ID)


def _disable_leaf(root: Path) -> None:
    model_settings.update(
        root,
        provider="openai",
        adapter="codex_cli",
        model=_MODEL,
        enabled=False,
        expected_revision=model_settings.load(root)["revision"],
    )


def test_policy_disabled_upsert_and_catalog_row_name_the_blocker(repo: Path) -> None:
    _disable_leaf(repo)
    result = _upsert(repo)
    row = _row(repo)

    owner, transport = model_settings.policy_identity_for_adapter("codex_cli")
    identity = {"provider": owner, "adapter": transport, "model": _MODEL}
    assert result["ok"] is True
    for report in (result, row):
        assert report["launchable"] is False
        assert report["blocked_by"] == "repository_model_policy"
        assert report["policy_identity"] == identity
        assert report["blocked_policy_keys"] == [_LEAF]
    assert workforce_catalog.route_eligibility(row) in {
        "workforce_route_disabled",
        "workforce_route_unavailable",
    }


def test_policy_enabled_field_restores_and_removes_the_route(repo: Path) -> None:
    _disable_leaf(repo)
    _upsert(repo)
    runner = workforce_catalog.execution_runner(_WORKER_ID, "codex_cli")

    enabled = _upsert(repo, policy_enabled=True)
    assert (enabled["launchable"], enabled["blocked_by"]) == (True, "")
    row = _row(repo)
    assert (row["launchable"], row["blocked_by"]) == (True, "")
    assert workforce_catalog.route_eligibility(row) == ""
    route = workforce_catalog.resolve_launch_route(repo, runner, "codex_cli", _MODEL)
    assert route["resolved_worker_id"] == _WORKER_ID

    disabled = _upsert(repo, policy_enabled=False)
    assert disabled["blocked_by"] == "repository_model_policy"
    assert workforce_catalog.route_eligibility(_row(repo)) != ""

    events = [
        json.loads(line)
        for line in (repo / workforce_catalog.AUDIT_RELATIVE_PATH)
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    toggles = [event for event in events if event["action"].startswith("policy_")]
    assert [event["action"] for event in toggles] == ["policy_enabled", "policy_disabled"]
    for event in toggles:
        assert event["actor_id_suffix"] == _ACTOR["actor_id"][-12:]
        assert event["policy_identity"]["model"] == _MODEL
    assert "policy_enabled" not in workforce_catalog.catalog_path(repo).read_text(encoding="utf-8")


def test_provider_switch_stays_off_and_keeps_being_reported(repo: Path) -> None:
    model_settings.update(repo, provider="openai", enabled=False, expected_revision=0)

    result = _upsert(repo, policy_enabled=True)

    assert result["launchable"] is False
    assert result["blocked_by"] == "repository_model_policy"
    assert result["blocked_policy_keys"] == ["providers.openai"]
    assert model_settings.load(repo)["providers"]["openai"] is False


def test_disabled_worker_is_not_reported_launchable(repo: Path) -> None:
    result = _upsert(repo, enabled=False)

    assert result["launchable"] is False
    assert result["blocked_by"] == "worker_disabled_in_workforce_catalog"


def test_blocked_reply_names_the_fallback_the_catalog_row_uses(repo: Path) -> None:
    _disable_leaf(repo)
    reply = _upsert(repo)
    assert (reply["launchable"], reply["adapter_id"]) == (False, "codex_cli")
    assert reply["policy_open_fallbacks"] == ["vscode_lm"]

    editor = {"adapter_id": "vscode_lm", "launchable": True, "observed_models": [_MODEL]}
    catalog = workforce_catalog.build_catalog(
        repo,
        preflight={"providers": [*_PREFLIGHT["providers"], editor]},
        cards=[],
        process_rows=[],
        usage_rows=[],
    )
    row = next(item for item in catalog["workers"] if item["worker_id"] == _WORKER_ID)
    assert row["launchable"] is True
    assert row["effective_adapter_id"] in reply["policy_open_fallbacks"]


def test_enable_opens_the_vendor_gate_of_an_editor_route(repo: Path) -> None:
    model_settings.update(
        repo,
        provider="openai",
        adapter="vscode_lm",
        model=_MODEL,
        enabled=False,
        expected_revision=0,
    )
    blocked = _upsert(repo, adapter_id="vscode_lm")
    assert blocked["blocked_policy_keys"] == [f"models.openai.vscode_lm.{_MODEL}"]

    enabled = _upsert(repo, adapter_id="vscode_lm", policy_enabled=True)
    assert (enabled["launchable"], enabled["blocked_policy_keys"]) == (True, [])


def test_catalog_row_sent_back_does_not_write_the_policy(repo: Path) -> None:
    _upsert(repo)
    model_settings.update(repo, provider="openai", enabled=False, expected_revision=0)
    row = _row(repo)
    assert row["policy_enabled"] is False

    workforce_catalog.upsert_worker(repo, row, actor=_ACTOR)

    assert model_settings.load(repo)["revision"] == 1


def test_failed_catalog_write_leaves_the_policy_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workforce_catalog.ensure_catalog(repo)

    def refuse(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(workforce_catalog, "_atomic_write", refuse)
    with pytest.raises(OSError, match="disk full"):
        _upsert(repo, policy_enabled=False)

    assert model_settings.load(repo)["revision"] == 0


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"provider": "nobody"}, "worker_policy_provider_unknown"),
        ({"adapter_id": "nobody_cli"}, "worker_adapter_unsupported"),
        ({"policy_enabled": "yes"}, "worker_policy_enabled_must_be_bool"),
        ({"policy_enabled": None}, "worker_policy_enabled_must_be_bool"),
    ],
)
def test_refused_toggle_writes_nothing(repo: Path, change: dict, reason: str) -> None:
    with pytest.raises(workforce_catalog.WorkforceCatalogError, match=reason):
        _upsert(repo, **{"policy_enabled": True, **change})

    assert model_settings.load(repo)["revision"] == 0
    workers = workforce_catalog.load_catalog(repo)["workers"]
    assert _WORKER_ID not in {row["worker_id"] for row in workers}


def test_unreadable_policy_blocks_the_report_and_refuses_the_toggle(repo: Path) -> None:
    path = model_settings.settings_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")

    result = _upsert(repo)
    assert result["launchable"] is False
    assert result["blocked_by"] == "repository_model_policy"
    assert result["policy_error"].startswith("model_settings_invalid_json")

    with pytest.raises(
        workforce_catalog.WorkforceCatalogError, match="repository_model_policy_update_failed"
    ):
        _upsert(repo, policy_enabled=True)
    assert path.read_text(encoding="utf-8") == "{"
