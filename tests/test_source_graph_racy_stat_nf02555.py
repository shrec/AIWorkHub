"""NF-2026-02555: stat-keyed Source Graph content caches obey git's racy-stat rule.

A (mtime_ns, size) key is not enough inside the filesystem's mtime granularity: a
same-size rewrite that reproduces the old mtime serves stale text and can yield a
complete false zero. An entry recorded while the file mtime was still within the
window of the record time is re-read; a settled entry stays a cheap cache hit.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest  # noqa: E402

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub import source_graph_literal_index as sgli  # noqa: E402
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402

_HOUR_NS = 3600 * 1_000_000_000


@pytest.fixture(autouse=True)
def _fresh_cache():
    sg._bodygrep_cache_clear()
    yield
    sg._bodygrep_cache_clear()


def _set_mtime(path: Path, mtime_ns: int) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _rewrite_same_size(path: Path, text: str, mtime_ns: int) -> None:
    """Same-size, different content, with the original mtime_ns restored."""

    before = path.stat().st_size
    path.write_bytes(text.encode("utf-8"))
    assert path.stat().st_size == before
    _set_mtime(path, mtime_ns)


def test_stat_is_racy_rule() -> None:
    now = time.time_ns()
    window = sgli.RACY_STAT_WINDOW_NS
    assert sgli.stat_is_racy(now, now)
    assert sgli.stat_is_racy(now - window + 1, now)
    assert not sgli.stat_is_racy(now - window, now)
    assert not sgli.stat_is_racy(now - _HOUR_NS, now)
    # A future mtime (clock skew) can never be settled.
    assert sgli.stat_is_racy(now + _HOUR_NS, now)


def test_racy_content_cache_entry_is_not_trusted_on_stat_alone(tmp_path: Path) -> None:
    target = tmp_path / "racy.txt"
    target.write_bytes(b"alpha-old-text\n")
    recorded_mtime = target.stat().st_mtime_ns

    raw, from_cache = sg._bodygrep_file_bytes(target, target.stat())
    assert raw == b"alpha-old-text\n" and not from_cache

    _rewrite_same_size(target, "alpha-new-text\n", recorded_mtime)
    assert target.stat().st_mtime_ns == recorded_mtime  # the very same stat key
    assert not sg._bodygrep_cache_has(target, target.stat())

    raw, from_cache = sg._bodygrep_file_bytes(target, target.stat())
    assert raw == b"alpha-new-text\n"
    assert not from_cache


def test_settled_content_cache_entry_stays_a_cheap_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "settled.txt"
    target.write_bytes(b"beta-old-text\n")
    settled = time.time_ns() - _HOUR_NS
    _set_mtime(target, settled)

    raw, from_cache = sg._bodygrep_file_bytes(target, target.stat())
    assert raw == b"beta-old-text\n" and not from_cache
    assert sg._bodygrep_cache_has(target, target.stat())

    # A settled hit costs no read at all.
    def no_read(self: Path) -> bytes:
        raise AssertionError("a settled cache hit must not re-read the file")

    monkeypatch.setattr(Path, "read_bytes", no_read)
    raw, from_cache = sg._bodygrep_file_bytes(target, target.stat())
    assert raw == b"beta-old-text\n" and from_cache


def _indexed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="racy")
    (repo / "src").mkdir()
    (repo / "src" / "old.py").write_bytes(b"OLD = 'oldsettledword'\n")
    (repo / "src" / "racy.py").write_bytes(b"VALUE = 'alphaoldword'\n")
    sg.build_index(repo, incremental=False)
    return repo


def test_racy_literal_index_row_cannot_yield_a_false_zero(tmp_path: Path) -> None:
    repo = _indexed_repo(tmp_path)
    racy = repo / "src" / "racy.py"
    old = repo / "src" / "old.py"
    _set_mtime(old, time.time_ns() - _HOUR_NS)

    # Record the racy row now: its mtime is within the window of the record time.
    racy_mtime = time.time_ns()
    _set_mtime(racy, racy_mtime)
    sg.refresh_bodygrep_literal_index(repo)
    index_db = sg.bodygrep_literal_index_path(repo)

    # The settled row still proves absence; the racy row proves nothing.
    probe = sgli.probe(index_db, "alphanewword")
    assert probe.status == sgli.STATUS_USED
    assert "src/old.py" in probe.absent
    assert "src/racy.py" not in probe.absent

    # Same size, different content, original mtime_ns restored.
    _rewrite_same_size(racy, "VALUE = 'alphanewword'\n", racy_mtime)
    assert racy.stat().st_mtime_ns == racy_mtime

    sg._bodygrep_cache_clear()
    found = sg.bodygrep_query(repo, "alphanewword")
    assert [row["file_path"] for row in found["matches"]] == ["src/racy.py"]
    assert found["result_state"] == "complete"

    # The old text is gone, and a refresh re-reads the racy row by content.
    gone = sg.bodygrep_query(repo, "alphaoldword")
    assert gone["matches"] == []
    report = sg.refresh_bodygrep_literal_index(repo)
    assert report.reindexed == ("src/racy.py",)
    assert "src/old.py" not in report.reindexed


def test_racy_row_with_unchanged_content_is_settled_without_reindex(tmp_path: Path) -> None:
    repo = _indexed_repo(tmp_path)
    racy = repo / "src" / "racy.py"
    _set_mtime(racy, time.time_ns())
    first = sg.refresh_bodygrep_literal_index(repo)
    assert first.reindexed == () or first.reindexed == ("src/racy.py",)

    # Same bytes, same stat, still racy: re-read, found equal, nothing re-indexed
    # and nothing reported as restamped.
    second = sg.refresh_bodygrep_literal_index(repo)
    assert second.reindexed == ()
    assert second.restamped == ()
