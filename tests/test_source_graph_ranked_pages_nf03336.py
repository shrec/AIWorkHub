"""NF-2026-03336: ranked Source Graph modes answer a folder, keep their numbers, and never skip rows between pages.

Reproduced on this repository on 2026-12-29: a folder query with no target returned an empty
ranking, the complexity rows lost their metrics under the byte cap, and paging a cut page skipped
rows because the coverage and the cursor were computed before the cut.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository

RANKED_ROW_FIELDS = {
    "file_path", "kind", "name", "qualname", "line_start", "line_end", "line_span",
    "incoming_calls", "outgoing_calls", "loop_count", "branch_count", "priority_score",
    "risk_reasons",
}
PKG_FUNCTIONS = 45
FIT_CAP_BYTES = 1200


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _branchy(name: str, branches: int) -> str:
    body = "".join(f"    if x == {i}:\n        x += {i}\n" for i in range(branches))
    return f"def {name}(x):\n{body}    return x\n\n"


@pytest.fixture(scope="module")
def pkg_repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("rankedpages") / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="rankedpages")
    _write(
        root / "pkg" / "mod.py",
        "".join(_branchy(f"fn_{i:02d}", i % 7) for i in range(PKG_FUNCTIONS)),
    )
    _write(root / "pkg" / "sub" / "deep.py", _branchy("other_fn", 3))
    _write(root / "outside.py", _branchy("outside_fn", 9))
    sg.build_index(root, incremental=False)
    return root


def test_folder_query_ranks_like_its_target(pkg_repo):
    by_query = sg.analytics_query(pkg_repo, "hotspots", "pkg/sub", 20)
    by_target = sg.analytics_query(pkg_repo, "hotspots", "pkg/sub", 20, target="pkg/sub")
    assert by_target["ranked_symbols"], "an explicit target scope must rank rows"
    assert by_query["ranked_symbols"] == by_target["ranked_symbols"]
    assert by_query["coverage"]["returned"] == len(by_query["ranked_symbols"])


def test_symbol_name_query_is_not_promoted_to_a_target(pkg_repo):
    reply = sg.analytics_query(pkg_repo, "hotspots", "fn_03", 20)
    assert reply["target"] is None


def test_ranked_rows_keep_their_numbers_under_a_byte_cap(pkg_repo):
    reply = sg.analytics_query(pkg_repo, "complexity", "*", 20, target="pkg")
    fitted = sg._fit_payload_bytes(reply, FIT_CAP_BYTES)
    assert "row_metrics" not in fitted.get("fit_dropped", [])
    assert fitted["ranked_symbols"]
    for row in fitted["ranked_symbols"]:
        assert set(row) == RANKED_ROW_FIELDS


def test_reply_budget_is_the_callers_budget(pkg_repo):
    reply = sg.analytics_query(pkg_repo, "hotspots", "*", 40, target="pkg")
    assert reply["budget"] == 40


def test_paging_under_a_byte_cap_yields_every_row_once_in_order(pkg_repo):
    full = sg.analytics_query(pkg_repo, "hotspots", "*", 200, target="pkg")
    expected = [row["qualname"] for row in full["ranked_symbols"]]
    assert len(expected) > 20

    walked: list[str] = []
    cursor = None
    for _ in range(500):
        reply = sg.analytics_query(
            pkg_repo, "hotspots", "*", 10, target="pkg", cursor=cursor,
        )
        fitted = sg._fit_payload_bytes(reply, FIT_CAP_BYTES)
        assert fitted["coverage"]["returned"] == len(fitted["ranked_symbols"])
        for row in fitted["ranked_symbols"]:
            assert set(row) == RANKED_ROW_FIELDS
        walked.extend(row["qualname"] for row in fitted["ranked_symbols"])
        cursor = fitted.get("next_cursor")
        if cursor is None:
            break
    else:
        pytest.fail("paging did not reach the end of the ranking")
    assert walked == expected
