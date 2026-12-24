"""NF-2026-03147: manager-seat sessions are priced per model.

A session that used several models is the sum of its parts, model ids match
the rate table exactly (an unlisted minor version is UNKNOWN), 1-hour cache
writes are priced at the 1-hour rate, and Haiku 5.5 prices each call at the
tier of its own prompt size.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import claude_code_usage, cost_ledger


def _price(row: dict[str, Any]) -> float | str:
    section = {"status": "measured", "sessions": [row], "totals": {}}
    return cost_ledger._price_claude_code_sessions(section)["sessions"][0]["usd"]


def _entry(**tokens: int) -> dict[str, int]:
    base = {"input": 0, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 0}
    base.update(tokens)
    return base


def _row(by_model: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "session_id": "s",
        "models": sorted(by_model),
        "by_model": by_model,
        "last_at": "2026-12-01T00:00:00Z",
    }


def test_two_priced_models_sum_their_parts() -> None:
    sonnet = _entry(input=1_000_000, output=100_000, cache_write_1h=10_000)
    opus = _entry(input=500_000, cache_read=2_000_000, cache_write_5m=100_000)
    both = _price(_row({"claude-sonnet-5-5": sonnet, "claude-opus-5-5": opus}))
    only_sonnet = _price(_row({"claude-sonnet-5-5": sonnet}))
    only_opus = _price(_row({"claude-opus-5-5": opus}))

    assert isinstance(both, float)
    assert both == pytest.approx(only_sonnet + only_opus, abs=1e-6)
    # 2 + 1 + 0.04 = 3.04 ; 2 + 0.4 + 0.5 = 2.9
    assert only_sonnet == pytest.approx(3.04)
    assert only_opus == pytest.approx(2.9)


def test_session_is_unknown_only_when_a_used_model_has_no_price() -> None:
    priced = _entry(input=1000)
    unpriced = _entry(input=1000)
    assert _price(_row({"claude-sonnet-5-5": priced, "claude-opus-5-7": unpriced})) == "UNKNOWN"
    # A model without tokens does not make the session UNKNOWN.
    assert isinstance(_price(_row({"claude-sonnet-5-5": priced, "claude-opus-5-7": _entry()})), float)


def test_rates_name_every_model_used() -> None:
    row = _row({"claude-sonnet-5-5": _entry(input=1), "claude-opus-5-5": _entry(input=1)})
    section = {"status": "measured", "sessions": [row], "totals": {}}
    priced = cost_ledger._price_claude_code_sessions(section)["sessions"][0]
    assert set(priced["rates_usd_per_mtok"]) == {"claude-sonnet-5-5", "claude-opus-5-5"}


def test_opus_5_6_price_and_unlisted_minor_version() -> None:
    rates = cost_ledger._claude_code_model_rates("claude-opus-5-6")
    assert rates is not None
    assert (rates["input"], rates["cache_write_1h"], rates["cache_read"], rates["output"]) == (
        4.0,
        8.0,
        0.2,
        20.0,
    )
    assert cost_ledger._claude_code_model_rates("claude-opus-5-6-20261201") == rates
    assert cost_ledger._claude_code_model_rates("claude-opus-5") != rates
    for unlisted in ("claude-opus-5-7", "claude-haiku-5", "claude-sonnet-5-7[1m]"):
        assert cost_ledger._claude_code_model_rates(unlisted) is None, unlisted
        assert _price(_row({unlisted: _entry(input=1)})) == "UNKNOWN"


def test_by_model_absent_keeps_the_single_model_path() -> None:
    row = {
        "session_id": "old",
        "models": ["claude-sonnet-5"],
        "input_tokens": 1_000_000,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 1_000_000,
        "last_at": "2026-12-01T00:00:00Z",
    }
    assert _price(row) == pytest.approx(2.0 + 2.5)
    assert _price({**row, "models": ["claude-sonnet-5", "claude-opus-5"]}) == "UNKNOWN"


def _line(message_id: str, model: str, **usage: Any) -> str:
    return json.dumps(
        {
            "timestamp": "2026-12-01T00:00:00Z",
            "message": {"id": message_id, "model": model, "usage": usage},
        }
    )


def _collect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lines: list[str]) -> tuple[Path, dict]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    config_dir = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    project_dir = config_dir / "projects" / claude_code_usage._slugify(repo_root)
    project_dir.mkdir(parents=True)
    (project_dir / "session-1.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    claude_code_usage._FILE_CACHE.clear()
    claude_code_usage._COLLECT_MEMO.clear()
    return repo_root, claude_code_usage.collect_claude_code_usage(repo_root)


def test_one_hour_cache_writes_are_priced_at_the_one_hour_rate(monkeypatch, tmp_path) -> None:
    _root, result = _collect(
        monkeypatch,
        tmp_path,
        [
            _line(
                "m1",
                "claude-sonnet-5-5",
                input_tokens=10,
                cache_creation_input_tokens=1000,
                cache_creation={"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 600},
            ),
            _line("m2", "claude-sonnet-5-5", cache_creation_input_tokens=100),
            _line(
                "m3",
                "claude-sonnet-5-5",
                cache_creation_input_tokens=50,
                cache_creation={"ephemeral_1h_input_tokens": "many"},
            ),
            _line(
                "m4",
                "claude-sonnet-5-5",
                cache_creation_input_tokens=20,
                cache_creation={"ephemeral_1h_input_tokens": 999},
            ),
        ],
    )
    row = result["sessions"][0]
    assert row["by_model"] == {
        "claude-sonnet-5-5": _entry(input=10, cache_write_5m=400 + 100 + 50, cache_write_1h=620)
    }
    # Existing row keys keep their meaning.
    assert row["cache_creation_input_tokens"] == 1000 + 100 + 50 + 20
    assert row["input_tokens"] == 10
    assert row["models"] == ["claude-sonnet-5-5"]
    assert _price(row) == pytest.approx((10 * 2.0 + 550 * 2.5 + 620 * 4.0) / 1_000_000)


def test_haiku_5_5_prices_each_call_at_its_own_prompt_tier(monkeypatch, tmp_path) -> None:
    _root, result = _collect(
        monkeypatch,
        tmp_path,
        [
            _line(
                "long", "claude-haiku-5-5", input_tokens=50_000, cache_read_input_tokens=100_000,
                output_tokens=1000,
            ),
            _line("short", "claude-haiku-5-5", input_tokens=1000, output_tokens=1000),
            _line("edge", "claude-haiku-5-5", input_tokens=100_000),
        ],
    )
    row = result["sessions"][0]
    entry = row["by_model"]["claude-haiku-5-5"]
    assert entry["long_prompt"] == _entry(input=50_000, cache_read=100_000, output=1000)
    assert entry["input"] == 151_000
    expected = (
        (50_000 * 0.5 + 100_000 * 0.05 + 1000 * 2.5)  # long call
        + (1000 * 0.1 + 1000 * 0.5)  # short call
        + 100_000 * 0.1  # exactly 100000 is still the short tier
    ) / 1_000_000
    assert _price(row) == pytest.approx(expected)


def test_long_prompt_is_absent_when_no_call_is_long(monkeypatch, tmp_path) -> None:
    _root, result = _collect(
        monkeypatch, tmp_path, [_line("a", "claude-opus-5-5", input_tokens=5)]
    )
    assert "long_prompt" not in result["sessions"][0]["by_model"]["claude-opus-5-5"]


def test_previous_cache_version_is_rebuilt(monkeypatch, tmp_path) -> None:
    repo_root, first = _collect(
        monkeypatch,
        tmp_path,
        [_line("a", "claude-opus-5-5", input_tokens=7, cache_creation_input_tokens=3)],
    )
    cache_path = claude_code_usage._persistent_cache_path(repo_root)
    document = json.loads(cache_path.read_text(encoding="utf-8"))
    assert document["version"] == claude_code_usage._CACHE_VERSION
    document["version"] = claude_code_usage._CACHE_VERSION - 1
    for entry in document["entries"].values():
        entry.pop("by_model")
        entry.pop("state", None)
    cache_path.write_text(json.dumps(document), encoding="utf-8")

    claude_code_usage._FILE_CACHE.clear()
    claude_code_usage._COLLECT_MEMO.clear()
    rebuilt = claude_code_usage.collect_claude_code_usage(repo_root)

    assert rebuilt == first
    assert rebuilt["sessions"][0]["by_model"]["claude-opus-5-5"]["input"] == 7
    stored = json.loads(cache_path.read_text(encoding="utf-8"))
    assert stored["version"] == claude_code_usage._CACHE_VERSION
    assert all("by_model" in entry for entry in stored["entries"].values())
