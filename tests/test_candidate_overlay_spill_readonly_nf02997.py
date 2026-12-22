"""NF-2026-02997: a candidate-overlay Source Graph reply never spills into
the sealed candidate worktree; the spill lands in the canonical repository
and round-trips through ``output_spill_store.retrieve_text`` there."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from aiworkhub import output_spill_store
from aiworkhub import worker_ai_tools_mcp as worker_tools


def _dumps(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class _StubEngine:
    @staticmethod
    def _fit_payload_bytes(payload, cap):
        items = list(payload.get("items", []))
        dropped = list(payload.get("fit_dropped") or [])
        while items:
            candidate = {**payload, "items": items, "fit_dropped": dropped}
            if len(_dumps(candidate).encode("utf-8")) <= cap:
                return candidate
            dropped = [*dropped, f"item_{len(items) - 1}"]
            items = items[:-1]
        return {**payload, "items": [], "fit_dropped": dropped}


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "<dir>"
        )
        for path in sorted(root.rglob("*"))
    }


@pytest.fixture(autouse=True)
def _no_worker_spill_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without a second root, a passing retrieval proves the canonical write.
    monkeypatch.delenv(output_spill_store._WORKER_SPILL_ROOT_ENV, raising=False)


def test_candidate_overlay_fit_spills_into_canonical_repo_only(tmp_path: Path) -> None:
    canonical = tmp_path / "canonical"
    candidate = tmp_path / "candidate"
    canonical.mkdir()
    (candidate / "src").mkdir(parents=True)
    (candidate / "src" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (candidate / "README.md").write_text("candidate\n", encoding="utf-8")
    before = _tree_digest(candidate)

    binding = worker_tools.AuthorityBinding(
        db_path=tmp_path / "overlay.db",
        authority_source="candidate_overlay",
        authority_state="manager_review_readonly",
        authority_repo=candidate,
        target_request_id="req-candidate",
        target_task_id="task-candidate",
    )
    payload = {"mode": "focus", "query": "q", "items": ["z" * 40 for _ in range(500)]}
    original_text = _dumps(payload)
    meta = {"ok": True, "tool": "source_graph_query", "mode": "focus",
            "authority_repo": str(candidate)}

    spill_repo = worker_tools._source_graph_spill_repo(binding, canonical)
    _fitted, dropped_now = worker_tools._fit_response_payload(
        _StubEngine, payload, meta, 8 * 1024, repo=spill_repo,
    )

    assert dropped_now, "the payload must be large enough to trigger the fit"
    assert _tree_digest(candidate) == before
    assert not (candidate / ".aiworkhub").exists()
    locator = meta["spill_locator"]
    digest = locator[len(output_spill_store._LOCATOR_PREFIX):]
    assert (output_spill_store._spill_root(canonical) / f"{digest}.txt").is_file()
    assert output_spill_store.retrieve_text(locator, repo=canonical) == original_text
    # Reply metadata still names the candidate as the read authority.
    assert meta["authority_repo"] == str(candidate)


@pytest.mark.parametrize("source", ["canonical", "rework_overlay", "legacy"])
def test_non_candidate_bindings_keep_their_query_repo_as_spill_repo(
    tmp_path: Path, source: str,
) -> None:
    canonical = tmp_path / "canonical"
    other = tmp_path / "other"
    bound = worker_tools.AuthorityBinding(
        db_path=tmp_path / "db", authority_source=source,
        authority_state="active", authority_repo=other,
    )
    unbound = worker_tools.AuthorityBinding(
        db_path=tmp_path / "db", authority_source=source, authority_state="active",
    )

    assert worker_tools._source_graph_spill_repo(bound, canonical) == other
    assert worker_tools._source_graph_spill_repo(unbound, canonical) == canonical
