"""NF-2026-02510: the entity-density alarm must not fire for file_evidence languages.

A file_evidence language (json, yaml, documentation, ...) yields one entity per
file, so entities/kloc falls whenever one large file is added -- a function of
file size, not parser health. Symbol-level languages keep the alarm.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import source_graph as sg

_REASON = "language_entity_density_dropped_over_20_percent"


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE files (file_path TEXT PRIMARY KEY, language TEXT)")
    conn.execute(
        "CREATE TABLE entities (id INTEGER PRIMARY KEY, file_path TEXT, "
        "qualname TEXT, line_end INTEGER)"
    )
    conn.execute(
        "CREATE TABLE edges (id INTEGER PRIMARY KEY, file_path TEXT, kind TEXT, "
        "dst_qualname TEXT, dst_name TEXT, extractor TEXT)"
    )
    return conn


def _scorecard(
    tmp_path: Path, language: str, path: str, previous_density: float
) -> dict[str, Any]:
    """Score an index whose one ``language`` file is 5000 lines with 1 entity.

    That is 0.2 entities/kloc, far below ``previous_density``.
    """

    conn = _connection()
    try:
        conn.execute("INSERT INTO files VALUES (?, ?)", (path, language))
        conn.execute(
            "INSERT INTO entities (file_path, qualname, line_end) VALUES (?, ?, ?)",
            (path, f"{path}::root", 5000),
        )
        conn.commit()
        previous = {
            "by_language": {language: {"entities_per_kloc": previous_density}}
        }
        return sg._index_quality_scorecard(
            conn,
            tmp_path / "graph.db",
            finished_at="2026-01-01T00:00:00Z",
            previous=previous,
        )
    finally:
        conn.close()


def test_premise_registry_capabilities() -> None:
    assert sg.LANGUAGE_CAPABILITIES["json"] == "file_evidence"
    assert sg.LANGUAGE_CAPABILITIES["python"] not in {
        "file_evidence",
        "file_evidence_only",
    }


def test_large_file_in_file_evidence_language_is_not_degraded(tmp_path: Path) -> None:
    card = _scorecard(tmp_path, "json", "config/rows.json", previous_density=100.0)
    assert _REASON not in card["degraded_reasons"]
    assert card["degraded_reasons"] == []
    assert card["degraded"] is False
    assert card["generation_delta"]["density_regressions"] == []


def test_same_density_drop_in_symbol_language_still_degraded(tmp_path: Path) -> None:
    card = _scorecard(tmp_path, "python", "src/mod.py", previous_density=100.0)
    assert card["degraded_reasons"] == [_REASON]
    regressions = card["generation_delta"]["density_regressions"]
    assert [item["language"] for item in regressions] == ["python"]


def test_language_unknown_to_registry_stays_checked(tmp_path: Path) -> None:
    assert "klingon" not in sg.LANGUAGE_CAPABILITIES
    card = _scorecard(tmp_path, "klingon", "src/x.kl", previous_density=100.0)
    assert card["degraded_reasons"] == [_REASON]


@pytest.mark.parametrize("capability", ["file_evidence", "file_evidence_only"])
def test_skip_follows_registry_capability_not_a_hardcoded_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capability: str
) -> None:
    monkeypatch.setitem(sg.LANGUAGE_CAPABILITIES, "python", capability)
    card = _scorecard(tmp_path, "python", "src/mod.py", previous_density=100.0)
    assert card["degraded_reasons"] == []
