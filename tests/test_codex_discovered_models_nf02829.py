"""NF-2026-02829: codex_cli rows come from the authenticated model list."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiworkhub import model_settings, workforce_catalog

SEED = "gpt-5.5"
MODEL_A = "gpt-nf02829-a"
MODEL_B = "gpt-nf02829-b"


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub/config").mkdir(parents=True)
    (root / ".aiworkhub/project.json").write_text("{}\n", encoding="utf-8")
    return root


def _codex(**extra: Any) -> dict[str, Any]:
    return {
        "adapter_id": "codex_cli",
        "launchable": True,
        "access_observed": True,
        "status": "ready",
        **extra,
    }


def _codex_rows(root: Path, readiness: dict[str, Any]) -> dict[str, dict]:
    snapshot = workforce_catalog.build_catalog(
        root, cards=[], process_rows=[], preflight={"providers": [readiness]}
    )
    return {
        row["model"]: row
        for row in snapshot["workers"]
        if row["adapter_id"] == "codex_cli"
    }


def _complete(models: list[str]) -> dict[str, Any]:
    return _codex(model_catalog_complete=True, observed_models=models)


def test_complete_codex_catalog_projects_one_launchable_row_per_listed_model(
    tmp_path: Path,
) -> None:
    rows = _codex_rows(_root(tmp_path), _complete([MODEL_A, MODEL_B]))

    for model in (MODEL_A, MODEL_B):
        assert model in rows
        assert rows[model]["launch_eligible"] is True
        assert rows[model]["available"] is True
        assert rows[model]["discovered_from_codex"] is True
    assert rows[MODEL_A]["worker_id"] != rows[MODEL_B]["worker_id"]


def test_unlisted_seed_is_model_not_listed_not_unverified(tmp_path: Path) -> None:
    root = _root(tmp_path)
    readiness = _complete([MODEL_A, MODEL_B])
    rows = _codex_rows(root, readiness)

    assert rows[SEED]["launch_eligible"] is False
    assert rows[SEED]["readiness_status"] == "model_not_listed"
    assert rows[SEED]["availability_reason"].endswith(":model_not_listed")

    worker = {"adapter_id": "codex_cli", "model": SEED, "provider": "openai"}
    _, unavailable = workforce_catalog._resolve_effective_adapter(
        worker, {"codex_cli": readiness}, model_settings.load(root)
    )
    assert unavailable["status"] == "model_not_listed"
    assert unavailable["reason"] == "codex_model_not_listed"
    assert unavailable["launchable"] is False


def test_incomplete_or_absent_catalog_keeps_today_behaviour(tmp_path: Path) -> None:
    root = _root(tmp_path)
    baseline = _codex_rows(root, _codex())
    variants = (
        _codex(model_catalog_complete=False, observed_models=[MODEL_A]),
        _codex(observed_models=[MODEL_A]),
        _codex(model_catalog_complete=True),
        _codex(model_catalog_complete=True, observed_models="not-a-list"),
    )
    for readiness in variants:
        rows = _codex_rows(root, readiness)
        assert MODEL_A not in rows
        assert set(rows) == set(baseline)
        assert rows[SEED]["launch_eligible"] is False
        assert rows[SEED]["readiness_status"] == "model_access_unverified"
        worker = {"adapter_id": "codex_cli", "model": SEED, "provider": "openai"}
        _, unavailable = workforce_catalog._resolve_effective_adapter(
            worker, {"codex_cli": readiness}, model_settings.load(root)
        )
        assert unavailable["status"] == "model_access_unverified"
        assert unavailable["reason"] == "codex_model_capability_not_observed"


def test_model_already_declared_by_a_codex_row_is_not_duplicated(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    snapshot = workforce_catalog.build_catalog(
        root,
        cards=[],
        process_rows=[],
        preflight={"providers": [_complete([SEED, MODEL_A])]},
    )
    models = [
        row["model"]
        for row in snapshot["workers"]
        if row["adapter_id"] == "codex_cli"
    ]
    assert models.count(SEED) == 1
    assert models.count(MODEL_A) == 1
    seed_row = next(row for row in snapshot["workers"] if row["model"] == SEED)
    assert seed_row["launch_eligible"] is True
    assert not seed_row.get("discovered_from_codex")


def test_listed_model_keeps_its_codex_row_despite_a_shared_id_or_padding() -> None:
    expanded = [
        {"adapter_id": "codex_cli", "model": SEED, "worker_id": "codex-seed"},
        {"adapter_id": "vscode_lm", "model": MODEL_A, "worker_id": MODEL_A},
    ]
    padded = f" {MODEL_B} "
    rows = workforce_catalog._attach_codex_discovered_workers(
        expanded, {"codex_cli": _complete([MODEL_A, padded])}
    )
    codex = {row["model"]: row for row in rows if row["adapter_id"] == "codex_cli"}
    assert codex[MODEL_A]["worker_id"] != MODEL_A
    assert padded in codex  # the launch gate matches the listed string verbatim
    assert len({row["worker_id"] for row in rows}) == len(rows)
