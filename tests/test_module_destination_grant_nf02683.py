"""NF-2026-02683: card creation grants a new-module destination for a near-limit module.

A card naming an existing ``src/aiworkhub`` module within
``MODULE_DESTINATION_GRANT_HEADROOM_LINES`` of its limit gets ``<stem>_ext.py``
(or the next free name) in ``allowed_writes`` and ``module_destination_grants``
on the card and in the create receipt; ``needfix_convert`` commits such a card;
the launch seals ``{for_path: granted_path}`` next to the module limits; and
``exit_preflight`` names the granted destination in its action.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
for _path in (_TESTS.parent / "src", _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import card_contract_advice as advice  # noqa: E402
from aiworkhub import core, needfix_store, task_store  # noqa: E402
from aiworkhub import process_launcher_live_call_gate as gate_module  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402

# The owners of the create and launch-seal fixtures; reused, never copied.
create_base = importlib.import_module("test_card_contract_advice_nf01669")
seal_base = importlib.import_module("test_exit_preflight_module_limits_nf02648")
coord_repo = create_base.coord_repo
_isolated = seal_base._isolated

CEILING = 1000
HEADROOM = advice.MODULE_DESTINATION_GRANT_HEADROOM_LINES
KEY = advice.MODULE_DESTINATION_GRANTS_KEY
NEAR = "src/aiworkhub/near.py"
NEAR_EXT = "src/aiworkhub/near_ext.py"
DESTINATIONS_KEY = w.PACKET_MODULE_DESTINATIONS_KEY
LIMITS_KEY = w.PACKET_MODULE_LIMITS_KEY
ALPHA = "src/aiworkhub/alpha.py"
ALPHA_EXT = "src/aiworkhub/alpha_ext.py"


def _seed(root: Path, lines: int, path: str = NEAR) -> None:
    create_base._write_ratchet(root, CEILING)
    create_base._write(root / path, create_base._lines(lines))


def _grant(lines: int, path: str = NEAR, granted: str = NEAR_EXT) -> dict[str, Any]:
    return {
        "for_path": path, "granted_path": granted,
        "lines": lines, "limit": CEILING, "headroom": CEILING - lines,
    }


# --- module_destination_grants -------------------------------------------------------------


def test_the_threshold_is_four_hundred_lines() -> None:
    assert HEADROOM == 400


@pytest.mark.parametrize(
    ("lines", "granted"),
    [(CEILING - HEADROOM, True), (CEILING - HEADROOM + 150, True), (CEILING - HEADROOM - 1, False)],
    ids=["at_threshold", "below_threshold", "above_threshold"],
)
def test_a_grant_at_and_below_the_threshold_and_none_above(
    tmp_path: Path, lines: int, granted: bool
) -> None:
    _seed(tmp_path, lines)

    grants = advice.module_destination_grants(tmp_path, [NEAR, "tests/test_near.py"])

    assert grants == ([_grant(lines)] if granted else [])


def test_an_ext_file_on_disk_takes_the_next_free_name(tmp_path: Path) -> None:
    _seed(tmp_path, 900)
    create_base._write(tmp_path / NEAR_EXT, "x = 1\n")
    create_base._write(tmp_path / "src/aiworkhub/near_ext2.py", "x = 2\n")

    assert advice.module_destination_grants(tmp_path, [NEAR]) == [
        _grant(900, granted="src/aiworkhub/near_ext3.py")
    ]


def test_an_already_granted_name_is_not_granted_twice(tmp_path: Path) -> None:
    nested = "src/aiworkhub/sub/near.py"
    _seed(tmp_path, 900)
    _seed(tmp_path, 950, path=nested)

    grants = advice.module_destination_grants(tmp_path, [nested, NEAR])

    assert [(grant["for_path"], grant["granted_path"]) for grant in grants] == [
        (NEAR, NEAR_EXT), (nested, "src/aiworkhub/near_ext2.py"),
    ]


def test_no_grant_when_the_card_already_names_a_new_module(tmp_path: Path) -> None:
    _seed(tmp_path, 900)

    assert advice.module_destination_grants(tmp_path, [NEAR, "src/aiworkhub/fresh.py"]) == []
    assert advice.module_destination_grants(tmp_path, [NEAR]) == [_grant(900)]


@pytest.mark.parametrize(
    "ratchet",
    [None, b"\xff\xfe\x00", "OTHER = 5\n", "def broken(:\n"],
    ids=["missing", "undecodable", "no_ceiling", "unparseable"],
)
def test_an_unreadable_ceiling_grants_nothing(tmp_path: Path, ratchet: Any) -> None:
    create_base._write(tmp_path / NEAR, create_base._lines(900))
    target = tmp_path / advice.RATCHET_TEST_PATH
    if isinstance(ratchet, bytes):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(ratchet)
    elif ratchet is not None:
        create_base._write(target, ratchet)

    assert advice.module_destination_grants(tmp_path, [NEAR]) == []


def test_an_unreadable_module_or_malformed_input_grants_nothing_and_never_raises(
    tmp_path: Path,
) -> None:
    _seed(tmp_path, 900)
    (tmp_path / "src/aiworkhub/bad.py").write_bytes(b"\xff\xfe\x00")

    assert advice.module_destination_grants(tmp_path, [NEAR, "src/aiworkhub/bad.py"]) == []
    for value in (None, NEAR, 7, [None, 3]):
        assert advice.module_destination_grants(tmp_path, value) == []


def test_the_ratchet_part_of_contract_advice_reports_the_grants(tmp_path: Path) -> None:
    _seed(tmp_path, 900)

    near = advice.contract_advice(tmp_path, {"allowed_writes": [NEAR], "validation": []})
    stored = advice.contract_advice(
        tmp_path, {"allowed_writes": [NEAR, NEAR_EXT], KEY: [_grant(900)], "validation": []}
    )

    assert near["ratchet"][KEY] == [_grant(900)]
    assert stored["ratchet"][KEY] == [_grant(900)]
    _seed(tmp_path, CEILING - HEADROOM - 1)
    roomy = advice.contract_advice(tmp_path, {"allowed_writes": [NEAR], "validation": []})
    assert KEY not in roomy["ratchet"]


def test_a_malformed_grant_row_never_raises(tmp_path: Path) -> None:
    # An unhashable granted_path is skipped, not a TypeError out of the advisory.
    bad = [{"granted_path": ["x"]}, "row"]
    plan = {"allowed_writes": [NEAR], KEY: bad, "validation": []}

    assert advice.contract_advice(tmp_path, plan)["advisory"] is True
    assert advice.declared_allowed_writes({"allowed_writes": [NEAR], KEY: bad}) == [NEAR]


# --- create_task and needfix_convert -------------------------------------------------------


def test_create_task_stores_the_grant_and_an_identical_retry_reconciles(
    coord_repo: Path,
) -> None:
    _seed(coord_repo, 900)

    res = create_base._create(task_id="T_GRANT")

    assert res["ok"] is True, res
    assert res[KEY] == [_grant(900)]
    card = json.loads(res["stdout"])
    assert card["allowed_writes"] == [NEAR, NEAR_EXT]
    assert card[KEY] == [_grant(900)]
    assert res["contract_advice"]["ratchet"][KEY] == [_grant(900)]
    stored = task_store.get_task(coord_repo, "T_GRANT")
    assert stored is not None
    assert stored["allowed_writes"] == [NEAR, NEAR_EXT]
    assert stored[KEY] == [_grant(900)]

    retry = create_base._create(task_id="T_GRANT")

    assert retry["ok"] is True, retry
    assert retry["receipt_state"] == "existing_identical"
    assert retry[KEY] == [_grant(900)]


def test_create_task_grants_nothing_above_the_threshold(coord_repo: Path) -> None:
    _seed(coord_repo, CEILING - HEADROOM - 1)

    res = create_base._create(task_id="T_ROOMY")

    assert res["ok"] is True, res
    assert KEY not in res
    card = json.loads(res["stdout"])
    assert card["allowed_writes"] == [NEAR]
    assert KEY not in card


def test_create_task_never_grants_a_forbidden_path(coord_repo: Path) -> None:
    _seed(coord_repo, 900)

    res = create_base._create(task_id="T_FORBIDDEN", forbidden=[NEAR_EXT])

    assert res["ok"] is True, res
    assert KEY not in res
    # A skipped grant is not advertised as a destination either.
    assert KEY not in res["contract_advice"]["ratchet"]
    assert json.loads(res["stdout"])["allowed_writes"] == [NEAR]


@pytest.fixture
def convert_repo(coord_repo: Path) -> Any:
    needfix_store.initialize_repository(coord_repo)
    core.previewed_plan_cache_invalidate()
    yield coord_repo
    core.previewed_plan_cache_invalidate()


def test_needfix_convert_commits_a_card_that_carries_the_grant(convert_repo: Path) -> None:
    _seed(convert_repo, 900)
    create_base._write(convert_repo / "tests/test_near.py", "def test_near():\n    pass\n")
    rec = needfix_store.add_needfix(
        convert_repo,
        title="NF-2026-02683 module destination grant",
        description="A near-limit module gets a granted destination at conversion.",
        status="accepted",
        kind="bug",
    )
    plan = {
        # The runner create_base's own convertible preview plan routes.
        "runner": create_base._preview_plan()["runner"],
        "topic": "needfix-convert",
        "allowed_writes": [NEAR],
        "required_outputs": [NEAR],
        "validation": ["pytest -q tests/test_near.py"],
    }
    preview = core.needfix_preview_convert(rec["id"], task_plan=plan)
    assert preview["convertible"] is True, {
        key: value for key, value in preview.items() if "refus" in key or "reason" in key
    }

    committed = core.needfix_convert(rec["id"], plan_digest=preview["plan_digest"])

    task_id = committed["converted_task_id"]
    assert needfix_store.get_needfix(convert_repo, rec["id"])["status"] == "task_created"
    stored = task_store.get_task(convert_repo, task_id)
    assert stored is not None
    assert stored["allowed_writes"] == [NEAR, NEAR_EXT]
    assert stored[KEY] == [_grant(900)]


# --- launch seal and exit preflight --------------------------------------------------------


def _park(grants: Any) -> None:
    gate_module._remember_launch_context(
        {"request_id": seal_base.REQUEST_ID, KEY: grants}, SimpleNamespace(metadata={})
    )


def test_the_launch_seals_the_granted_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = seal_base._authority(tmp_path)
    ctx = seal_base._ctx(tmp_path)
    monkeypatch.setattr(gate_module, "_launch_gate_expectation", lambda *a: None)
    _park([
        {"for_path": ALPHA, "granted_path": ALPHA_EXT, "lines": 3, "limit": 100, "headroom": 97},
        {"for_path": "src/aiworkhub/unsealed.py", "granted_path": "src/aiworkhub/unsealed_ext.py"},
        {"for_path": seal_base.LAUNCHER, "granted_path": "src/aiworkhub/not_writable.py"},
        "not a grant",
    ])

    seal_base._seal(ctx, authority, [ALPHA, ALPHA_EXT, seal_base.LAUNCHER])

    packet = seal_base._packet(ctx)
    assert packet[DESTINATIONS_KEY] == {ALPHA: ALPHA_EXT}
    assert packet[LIMITS_KEY] == {
        ALPHA: seal_base.GLOBAL_CEILING, seal_base.LAUNCHER: seal_base.LAUNCHER_LIMIT,
    }


@pytest.mark.parametrize("grants", [None, [], "x"], ids=["none", "empty", "str"])
def test_a_launch_without_grants_seals_no_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grants: Any
) -> None:
    authority = seal_base._authority(tmp_path)
    ctx = seal_base._ctx(tmp_path)
    monkeypatch.setattr(gate_module, "_launch_gate_expectation", lambda *a: None)
    _park(grants)

    seal_base._seal(ctx, authority, [ALPHA, ALPHA_EXT])

    packet = seal_base._packet(ctx)
    assert DESTINATIONS_KEY not in packet
    assert packet[LIMITS_KEY] == {ALPHA: seal_base.GLOBAL_CEILING}


def test_the_exit_preflight_action_names_the_granted_destination(tmp_path: Path) -> None:
    big, other = "src/aiworkhub/big.py", "src/aiworkhub/other.py"
    ctx = seal_base._ctx(
        tmp_path,
        **{LIMITS_KEY: {big: 10, other: 10}, DESTINATIONS_KEY: {big: "src/aiworkhub/big_ext.py"}},
    )
    package = ctx.repo / "src" / "aiworkhub"
    (package / "big.py").write_bytes(seal_base._lines(13))
    (package / "other.py").write_bytes(seal_base._lines(12))

    findings = {f["path"]: f for f in seal_base._size_findings(w.exit_preflight(ctx))}

    assert (
        "move at least 3 lines into src/aiworkhub/big_ext.py (granted for this card)"
        in findings[big]["action"]
    )
    assert "module named in allowed_writes" not in findings[big]["action"]
    assert (
        "move at least 2 lines into a module named in allowed_writes (a new one or one "
        "with headroom) before you stop"
    ) in findings[other]["action"]


@pytest.mark.parametrize(
    "value",
    [["src/aiworkhub/big_ext.py"], "src/aiworkhub/big_ext.py", {"src/aiworkhub/big.py": 5},
     {"src/aiworkhub/big.py": ""}],
    ids=["list", "str", "int_destination", "empty_destination"],
)
def test_a_malformed_destination_keeps_todays_wording(tmp_path: Path, value: Any) -> None:
    ctx = seal_base._ctx(
        tmp_path, **{LIMITS_KEY: {"src/aiworkhub/big.py": 10}, DESTINATIONS_KEY: value}
    )
    (ctx.repo / "src" / "aiworkhub" / "big.py").write_bytes(seal_base._lines(13))

    (finding,) = seal_base._size_findings(w.exit_preflight(ctx))

    assert finding["action"] == (
        "src/aiworkhub/big.py has 13 lines and its limit is 10: move at least 3 lines "
        "into a module named in allowed_writes (a new one or one with headroom) before "
        "you stop; the finalizer's size test fails this attempt otherwise"
    )


def test_a_sealed_grant_reaches_the_worker_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = seal_base._authority(tmp_path)
    ctx = seal_base._ctx(tmp_path)
    monkeypatch.setattr(gate_module, "_launch_gate_expectation", lambda *a: None)
    _park([{"for_path": ALPHA, "granted_path": ALPHA_EXT}])
    seal_base._seal(ctx, authority, [ALPHA, ALPHA_EXT])
    (ctx.repo / ALPHA).write_bytes(seal_base._lines(seal_base.GLOBAL_CEILING + 4))

    (finding,) = seal_base._size_findings(w.exit_preflight(ctx))

    assert f"move at least 4 lines into {ALPHA_EXT} (granted for this card)" in finding["action"]
