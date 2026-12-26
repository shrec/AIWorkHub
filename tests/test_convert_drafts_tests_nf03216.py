"""NF-2026-03216: a NeedFix preview/convert drafts the related tests by default.

Without ``apply_contract_advice`` the tests Source Graph ``testmap`` relates to the
plan's production files at a score of at least 32 (strongest first, at most ten) are
appended to ``allowed_writes``; a plan with no validation rows also gets one regression
row. ``none`` turns drafting off, the two explicit modes keep their floor of 100, the
seam test of an own-limit module is always drafted, and the testmap runs once.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import card_contract_advice as cca
from aiworkhub import core, server

SRC = "src/aiworkhub/thing.py"
ALREADY = "tests/test_thing_already.py"
EXISTING_COMMAND = "python -m pytest -q tests/test_thing_repro.py"
PREFIX = cca.APPLIED_VALIDATION_PREFIX
NF = "NF-2026-03216"


def _digest(plan: Any) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode("utf-8")).hexdigest()


class _NeedFixError(Exception):
    pass


class _ConflictError(_NeedFixError):
    pass


class _Store:
    """Signs exactly the plan it is given, refuses unknown keys, commits what the digest binds."""

    NeedFixError = _NeedFixError
    NeedFixConflictError = _ConflictError

    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.committed: list[dict[str, Any]] = []
        self.refuse: Callable[[dict[str, Any]], str] | None = None
        self.auto_promote = False

    def preview_convert(
        self, repo_root: object, needfix_id: str, task_plan: Any = None
    ) -> dict[str, Any]:
        self.calls.append(json.loads(json.dumps(task_plan)))
        if isinstance(task_plan, dict) and cca.APPLY_CONTRACT_ADVICE_KEY in task_plan:
            raise ValueError("task_plan_unknown_fields:apply_contract_advice")
        signed = dict(task_plan or {})
        reason = ""
        if self.auto_promote:
            reason = "needfix_not_accepted"
        elif self.refuse is not None:
            reason = self.refuse(signed)
        preview: dict[str, Any] = {
            "needfix_id": needfix_id,
            "already_converted": False,
            "claimable": True,
            "convertible": not reason,
            "current_status": "captured" if self.auto_promote else "accepted",
            "task_plan": signed,
            "plan_digest": _digest(signed),
        }
        if reason:
            preview["refusal_reason"] = reason
        if self.auto_promote:
            preview["auto_promote"] = True
        return preview

    def normalize_task_plan(self, snapshot: Any, plan: Any) -> dict[str, Any]:
        return dict(plan)

    def plan_digest(self, card: Any) -> str:
        return _digest(card)

    def convert_needfix(
        self, root: object, needfix_id: str, create: Any, task_card_builder: Any = None
    ) -> dict[str, Any]:
        card = task_card_builder({})
        self.committed.append(card)
        return {"needfix_id": needfix_id, "task_card": card}


class _Env:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.suggested: list[dict[str, Any]] = []
        self.testmap_status = "ok"
        self.advice_calls = 0

    def suggest(self, *pairs: tuple[str, int]) -> None:
        self.suggested = [
            {"test": test, "score": score, "production_path": SRC} for test, score in pairs
        ]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Env]:
    state = _Env(_Store())

    def advice(root: object, plan: Any) -> dict[str, Any]:
        state.advice_calls += 1
        allowed = list(plan.get("allowed_writes") or [])
        missing = [e["test"] for e in state.suggested if e["test"] not in allowed]
        testmap: dict[str, Any] = {"status": state.testmap_status, "reason": "not_indexed"}
        if state.testmap_status == "ok":
            testmap = {
                "status": "ok",
                "score_floor": cca.RELATED_TEST_SCORE_FLOOR,
                "suggested_validation_tests": list(state.suggested),
                "allowed_writes_missing_tests": missing,
            }
        return {
            "advisory": True,
            "testmap": testmap,
            "ratchet": {"status": "not_applicable", "reason": "stub"},
            "findings": [
                {"code": "testmap_test_not_writable", "path": test, "detail": "x"}
                for test in missing
            ],
        }

    core.previewed_plan_cache_invalidate()
    monkeypatch.setattr(core, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(core, "_needfix_store_module", lambda: state.store)
    monkeypatch.setattr(cca, "contract_advice", advice)
    monkeypatch.setattr(
        server.needfix_store,
        "_conversion_refusal_reason",
        lambda needfix_id, status: "needfix_not_accepted" if state.store.auto_promote else "",
    )

    def promote(root: object, needfix_id: str, plan: Any) -> None:
        state.store.auto_promote = False

    monkeypatch.setattr(server.needfix_store, "promote_for_scoped_convert", promote)
    yield state
    core.previewed_plan_cache_invalidate()


def _plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "runner": "opencode_go_gemini-4-argon-contributor",
        "topic": "needfix-convert",
        "work_kind": "bugfix",
        "allowed_writes": [SRC],
        "required_outputs": [SRC],
        "validation": [EXISTING_COMMAND],
        "validation_roles": ["reproduction"],
    }
    plan.update(overrides)
    return plan


def _bare_plan(**overrides: Any) -> dict[str, Any]:
    plan = _plan(work_kind="generic", **overrides)
    del plan["validation"], plan["validation_roles"]
    return plan


def test_default_drafts_strongest_first_up_to_ten_and_signs_the_merged_plan(env: _Env) -> None:
    ranked = [(f"tests/test_t{index:02d}.py", 50 + index) for index in range(12)]
    env.suggest(*ranked, ("tests/test_low.py", 31), (ALREADY, 90))
    plan = _plan(allowed_writes=[SRC, ALREADY])

    preview = core.needfix_preview_convert(NF, task_plan=plan)

    strongest = [test for test, _score in sorted(ranked, key=lambda r: -r[1])]
    # ALREADY (90) ranks first among the ten but is already writable, so it is not added.
    drafted = strongest[:9]
    signed = preview["task_plan"]
    assert signed["allowed_writes"] == [SRC, ALREADY, *drafted]
    assert "tests/test_low.py" not in signed["allowed_writes"]
    assert signed["validation"] == [EXISTING_COMMAND]
    assert signed["validation_roles"] == ["reproduction"]
    assert preview["plan_digest"] == _digest(signed)
    assert preview["contract_advice_applied"] == {
        "score_floor": 32,
        "added_allowed_writes": drafted,
        "added_validation": [],
        "drafted": True,
    }
    assert env.store.calls[-1] == signed and len(env.store.calls) == 2


def test_floor_is_32(env: _Env) -> None:
    env.suggest(("tests/test_a31.py", 31), ("tests/test_b32.py", 32))

    preview = core.needfix_preview_convert(NF, task_plan=_plan())

    assert preview["task_plan"]["allowed_writes"] == [SRC, "tests/test_b32.py"]


def test_plan_without_validation_gets_one_regression_row(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 80), ("tests/test_b.py", 40), (ALREADY, 60))

    preview = core.needfix_preview_convert(
        NF, task_plan=_bare_plan(allowed_writes=[SRC, ALREADY])
    )

    signed = preview["task_plan"]
    command = f"{PREFIX} tests/test_a.py {ALREADY} tests/test_b.py"
    assert signed["allowed_writes"] == [SRC, ALREADY, "tests/test_a.py", "tests/test_b.py"]
    assert signed["validation"] == [command]
    assert signed["validation_roles"] == ["regression"]
    assert preview["contract_advice_applied"]["added_validation"] == [command]
    assert preview["plan_digest"] == _digest(signed)


def test_none_gives_exactly_the_undrafted_plan(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 80))
    plan = _bare_plan()

    preview = core.needfix_preview_convert(
        NF, task_plan={**plan, "apply_contract_advice": "none"}
    )

    assert env.store.calls == [plan]
    assert preview["task_plan"] == plan
    assert preview["plan_digest"] == _digest(plan)
    assert "contract_advice_applied" not in preview
    assert env.advice_calls == 1 and preview["contract_advice"]["advisory"] is True


def test_unknown_value_is_refused_and_none_is_listed(env: _Env) -> None:
    preview = core.needfix_preview_convert(
        NF, task_plan=_plan(apply_contract_advice="everything")
    )

    assert preview["refusal_reason"] == "apply_contract_advice_unknown_mode"
    assert preview["allowed_apply_contract_advice"] == list(cca.APPLY_CONTRACT_ADVICE_MODES)
    assert "none" in preview["allowed_apply_contract_advice"]
    assert env.store.calls == []


def test_explicit_modes_keep_the_floor_of_100(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 100), ("tests/test_b.py", 99))

    preview = core.needfix_preview_convert(
        NF, task_plan=_plan(apply_contract_advice="allowed_writes")
    )

    assert preview["task_plan"]["allowed_writes"] == [SRC, "tests/test_a.py"]
    assert preview["contract_advice_applied"] == {
        "score_floor": 100,
        "added_allowed_writes": ["tests/test_a.py"],
        "added_validation": [],
        "drafted": False,
    }


def test_contract_advice_runs_once_and_no_longer_lists_a_drafted_test_missing(
    env: _Env,
) -> None:
    env.suggest(("tests/test_a.py", 80), ("tests/test_low.py", 10))

    preview = core.needfix_preview_convert(NF, task_plan=_plan())

    assert env.advice_calls == 1
    testmap = preview["contract_advice"]["testmap"]
    assert testmap["allowed_writes_missing_tests"] == ["tests/test_low.py"]
    assert [row["path"] for row in preview["contract_advice"]["findings"]] == [
        "tests/test_low.py"
    ]


def test_typed_plan_without_suggestions_keeps_plan_and_digest(env: _Env) -> None:
    plan = _bare_plan()

    preview = core.needfix_preview_convert(NF, task_plan=plan)

    assert preview["task_plan"] == plan
    assert preview["plan_digest"] == _digest(plan)
    assert env.store.calls == [plan]
    assert preview["contract_advice_applied"]["added_allowed_writes"] == []


def test_seam_test_is_drafted_below_the_floor_and_without_an_index(
    env: _Env, tmp_path: Path
) -> None:
    seam = "tests/test_core_needfix_extraction_seams.py"
    (tmp_path / "tests").mkdir()
    (tmp_path / seam).write_text("CORE_NEEDFIX_MAX_LINES = 12600\n", encoding="utf-8")
    env.testmap_status = "unavailable"
    plan = _bare_plan(allowed_writes=["src/aiworkhub/core_needfix.py", "src/aiworkhub/core.py"])

    preview = core.needfix_preview_convert(NF, task_plan=plan)

    # core.py's seam test is not on disk in this tmp repository: only what exists is drafted.
    assert preview["task_plan"]["allowed_writes"] == [*plan["allowed_writes"], seam]
    applied = preview["contract_advice_applied"]
    assert applied["added_allowed_writes"] == [seam]
    assert applied["reason"] == "testmap_unavailable:not_indexed"
    assert preview["task_plan"]["validation"] == [f"{PREFIX} {seam}"]


def test_unavailable_index_keeps_the_typed_plan_and_names_the_reason(tmp_path: Path) -> None:
    store = _Store()
    plan = _plan()

    preview = cca.preview_convert_applying_advice(tmp_path, store, NF, plan)

    assert preview["task_plan"] == plan
    assert preview["plan_digest"] == _digest(plan)
    assert store.calls == [plan]
    applied = preview["contract_advice_applied"]
    assert applied["added_allowed_writes"] == [] and applied["drafted"] is True
    assert applied["reason"].startswith("testmap_")


def test_a_refused_drafted_plan_falls_back_to_the_typed_preview(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 80))

    def refuse(signed: dict[str, Any]) -> str:
        return "task_card_path_conflict" if len(signed["allowed_writes"]) > 1 else ""

    env.store.refuse = refuse
    plan = _plan()

    preview = core.needfix_preview_convert(NF, task_plan=plan)

    applied = preview["contract_advice_applied"]
    assert preview["convertible"] is True and preview["task_plan"] == plan
    assert applied["added_allowed_writes"] == []
    assert applied["reason"] == "draft_refused:task_card_path_conflict"


def test_own_limit_table_names_the_five_modules_with_real_constants() -> None:
    root = Path(__file__).resolve().parents[1]
    expected = {
        "src/aiworkhub/process_launcher.py",
        "src/aiworkhub/worker_workspace.py",
        "src/aiworkhub/core.py",
        "src/aiworkhub/source_graph.py",
        "src/aiworkhub/core_needfix.py",
    }
    assert set(cca.MODULE_OWN_LIMITS) == expected
    for test, name in cca.MODULE_OWN_LIMITS.values():
        limit, reason = cca._literal_limit(root, test, name, "module_limit")
        assert limit and limit > 0, (test, name, reason)


def test_ratchet_headroom_warning_uses_the_module_own_limit(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "src/aiworkhub").mkdir(parents=True)
    (tmp_path / cca.RATCHET_TEST_PATH).write_text(
        f"{cca.RATCHET_CEILING_NAME} = 5000\n", encoding="utf-8"
    )
    test, name = cca.MODULE_OWN_LIMITS["src/aiworkhub/core_needfix.py"]
    (tmp_path / test).write_text(f"{name} = 100\n", encoding="utf-8")
    (tmp_path / "src/aiworkhub/core_needfix.py").write_text("x = 1\n" * 90, encoding="utf-8")

    part = cca._ratchet_part(tmp_path, ["src/aiworkhub/core_needfix.py"])

    assert part["ratchet_headroom_warnings"] == [
        {"path": "src/aiworkhub/core_needfix.py", "lines": 90, "ceiling": 100, "headroom": 10}
    ]


def test_one_call_convert_commits_the_drafted_plan(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 80))
    plan = _plan()

    reply = server._needfix_one_call_convert(NF, plan, [], {}, include_plan=False)

    assert reply["committed"] is True
    card = env.store.committed[-1]
    assert card["allowed_writes"] == [SRC, "tests/test_a.py"]
    assert reply["plan_digest"] == _digest(card) != _digest(plan)


def test_one_call_convert_commits_after_the_auto_promotion_preview(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 80))
    env.store.auto_promote = True

    reply = server._needfix_one_call_convert(NF, _plan(), [], {}, include_plan=False)

    assert reply["committed"] is True and reply["auto_promoted"] is True
    assert env.store.committed[-1]["allowed_writes"] == [SRC, "tests/test_a.py"]


def test_digest_alone_commits_the_drafted_plan(env: _Env) -> None:
    env.suggest(("tests/test_a.py", 80))
    preview = core.needfix_preview_convert(NF, task_plan=_plan())

    core.needfix_convert(NF, plan_digest=preview["plan_digest"])

    assert env.store.committed[-1] == preview["task_plan"]
