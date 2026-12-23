"""NF-2026-03005: timeout settings, defaults and the one load-aware extension."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import wall_clock_scale

from aiworkhub import quality_evidence, reviewer_launch_admission, timeout_settings
from aiworkhub.process_launcher import ProcessManager

LOADED = {"source": "test", "load": 99.0, "cores": 2, "exceeded": True}
IDLE = {"source": "test", "load": 0.1, "cores": 2, "exceeded": False}
REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_settings(repo: Path, payload: object, *, raw: bytes | None = None) -> None:
    path = repo.joinpath(*timeout_settings.SETTING_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw if raw is not None else json.dumps(payload).encode("utf-8"))


def _valid(**values: object) -> dict[str, object]:
    return {"schema_id": timeout_settings.SETTING_SCHEMA_ID, **values}


def test_defaults_are_the_current_fixed_values() -> None:
    assert timeout_settings.DEFAULT_REVIEWER_LAUNCH_SECONDS == (
        ProcessManager._QUALITY_REVIEW_LAUNCH_OWNER_SECONDS
    )
    assert timeout_settings.DEFAULT_VALIDATION_SECONDS == (
        quality_evidence.DEFAULT_COMMAND_TIMEOUT_SECONDS
    )
    assert timeout_settings.read_timeout_settings(None) == dict(timeout_settings.DEFAULTS)


def test_valid_file_overrides_per_key(tmp_path: Path) -> None:
    _write_settings(tmp_path, _valid(reviewer_launch_seconds=900, validation_seconds=1200))
    assert timeout_settings.read_timeout_settings(tmp_path) == {
        "reviewer_launch_seconds": 900,
        "validation_seconds": 1200,
    }
    _write_settings(tmp_path, _valid(validation_seconds=45, reviewer_launch_seconds="9"))
    assert timeout_settings.read_timeout_settings(tmp_path) == {
        "reviewer_launch_seconds": 300,
        "validation_seconds": 45,
    }


@pytest.mark.parametrize(
    "payload",
    [
        _valid(reviewer_launch_seconds=True, validation_seconds=True),
        _valid(reviewer_launch_seconds=1, validation_seconds=10**9),
        _valid(reviewer_launch_seconds=12.5, validation_seconds=None),
        {"schema_id": "other", "reviewer_launch_seconds": 900, "validation_seconds": 900},
        ["not", "an", "object"],
    ],
)
def test_invalid_settings_fall_back_to_defaults(tmp_path: Path, payload: object) -> None:
    _write_settings(tmp_path, payload)
    assert timeout_settings.read_timeout_settings(tmp_path) == dict(timeout_settings.DEFAULTS)


def test_missing_malformed_and_oversized_files_fall_back(tmp_path: Path) -> None:
    assert timeout_settings.read_timeout_settings(tmp_path) == dict(timeout_settings.DEFAULTS)
    _write_settings(tmp_path, None, raw=b"{not json")
    assert timeout_settings.read_timeout_settings(tmp_path) == dict(timeout_settings.DEFAULTS)
    padding = " " * (timeout_settings.SETTING_MAX_BYTES + 1)
    raw = json.dumps(_valid(validation_seconds=900)).encode("utf-8") + padding.encode("ascii")
    _write_settings(tmp_path, None, raw=raw)
    assert timeout_settings.read_timeout_settings(tmp_path) == dict(timeout_settings.DEFAULTS)


def test_setting_seconds_keeps_the_callers_default_when_unset(tmp_path: Path) -> None:
    key = timeout_settings.REVIEWER_LAUNCH_KEY
    assert timeout_settings.setting_seconds(tmp_path, key, 0.05) == 0.05
    assert timeout_settings.setting_seconds(None, key, 0.05) == 0.05
    assert timeout_settings.setting_seconds(tmp_path, "unknown_key", 7) == 7
    _write_settings(tmp_path, _valid(reviewer_launch_seconds=600))
    assert timeout_settings.setting_seconds(tmp_path, key, 0.05) == 600


def test_host_load_uses_loadavg_against_the_core_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timeout_settings.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(timeout_settings.os, "getloadavg", lambda: (4.5, 1.0, 1.0), raising=False)
    assert timeout_settings.host_load()["exceeded"] is True
    monkeypatch.setattr(timeout_settings.os, "getloadavg", lambda: (4.0, 1.0, 1.0), raising=False)
    assert timeout_settings.host_load()["exceeded"] is False


def test_unmeasurable_load_is_never_an_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(timeout_settings.os, "getloadavg", raising=False)
    monkeypatch.setattr(timeout_settings, "_windows_cpu_busy_fraction", lambda _s: None)
    assert timeout_settings.host_load()["exceeded"] is False

    def boom() -> dict[str, object]:
        raise RuntimeError("probe failed")

    assert timeout_settings.TimeoutExtension(boom).extend(5) is None


def test_extension_is_granted_at_most_once() -> None:
    extension = timeout_settings.TimeoutExtension(lambda: LOADED)
    first = extension.extend(300)
    assert first is not None and first["timeout_extended"] is True
    assert first["extension_seconds"] == 300 and first["cores"] == 2
    assert extension.extend(300) is None
    assert timeout_settings.TimeoutExtension(lambda: IDLE).extend(300) is None


_SLEEP = [sys.executable, "-c", "import time; time.sleep(2.0); print('done')"]


def _env() -> dict[str, str]:
    import os

    return dict(os.environ)


def test_run_load_aware_extends_once_and_records_receipt(tmp_path: Path) -> None:
    receipt: dict[str, object] = {}
    completed = timeout_settings.run_load_aware(
        _SLEEP, cwd=tmp_path, env=_env(), timeout_seconds=1.5,
        receipt=receipt, probe=lambda: LOADED,
    )
    assert completed.returncode == 0 and "done" in completed.stdout
    assert receipt["timeout_extension"]["timeout_extended"] is True  # type: ignore[index]


@pytest.mark.wall_clock_bound
def test_run_load_aware_kills_when_idle_or_after_the_one_extension(tmp_path: Path) -> None:
    idle_receipt: dict[str, object] = {}
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        timeout_settings.run_load_aware(
            _SLEEP, cwd=tmp_path, env=_env(), timeout_seconds=0.5,
            receipt=idle_receipt, probe=lambda: IDLE,
        )
    assert "timeout_extension" not in idle_receipt
    assert time.monotonic() - started < 1.9 * wall_clock_scale()
    calls: list[int] = []

    def loaded() -> dict[str, object]:
        calls.append(1)
        return LOADED

    with pytest.raises(subprocess.TimeoutExpired):
        timeout_settings.run_load_aware(
            [sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path, env=_env(),
            timeout_seconds=0.4, probe=loaded,
        )
    assert calls == [1]


def test_declared_check_run_records_the_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timeout_settings, "host_load", lambda: dict(LOADED))
    receipt: dict[str, object] = {}
    status, stdout, stderr, _duration = quality_evidence._run_command_array(
        _SLEEP, cwd=tmp_path, timeout_seconds=2, execution_receipt=receipt,
    )
    assert status == quality_evidence.STATUS_PASSED and "done" in stdout, (status, stderr)
    assert "timeout_extension" in receipt and "timeout_line" not in receipt
    monkeypatch.setattr(timeout_settings, "host_load", lambda: dict(IDLE))
    receipt = {}
    status, *_rest = quality_evidence._run_command_array(
        _SLEEP, cwd=tmp_path, timeout_seconds=1, execution_receipt=receipt,
    )
    assert status == quality_evidence.STATUS_FAILED and "timeout_line" in receipt


def test_run_declared_checks_default_comes_from_the_validation_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[object, ...]] = []
    real = timeout_settings.setting_seconds

    def spy(repo: object, key: str, default: float) -> float:
        value = real(repo, key, default)
        seen.append((key, default, value))
        return value

    monkeypatch.setattr(timeout_settings, "setting_seconds", spy)
    monkeypatch.setattr(quality_evidence, "load_repo_config", lambda _root: {"checks": []})
    _write_settings(tmp_path, _valid(validation_seconds=777))
    quality_evidence.run_declared_checks(tmp_path, policy_root=tmp_path)
    assert seen == [(timeout_settings.VALIDATION_KEY, 300, 777)]


class _FakeLauncher:
    ident = None

    def __init__(self, alive_for: float) -> None:
        self._until = time.monotonic() + alive_for

    def is_alive(self) -> bool:
        return time.monotonic() < self._until

    def join(self, timeout: float | None = None) -> None:
        time.sleep(min(timeout or 0.0, 0.01))


def _fake_manager(events: list[tuple[str, str]], repo: object = None) -> SimpleNamespace:
    return SimpleNamespace(
        repo=repo,
        _QUALITY_REVIEW_LAUNCH_OWNER_SECONDS=0.05,
        _reviewer_source_graph_prewarm_live=lambda _rid: False,
        _reviewer_provider_committed=lambda _rid: False,
        _reviewer_admission_wait_seconds=lambda _launcher: None,
        _reviewer_admission_ended_at=lambda _launcher: None,
        _publish_reviewer_progress=lambda _rid, phase, detail, **_kw: events.append((phase, detail)),
    )


def test_reviewer_owner_join_extends_once_under_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timeout_settings, "host_load", lambda: dict(LOADED))
    events: list[tuple[str, str]] = []
    manager = _fake_manager(events)
    join = reviewer_launch_admission._reviewer_launch_owner_join
    assert join(manager, _FakeLauncher(0.08), "req") == "completed"
    assert [phase for phase, _ in events] == ["launch_timeout_extended"]
    assert json.loads(events[0][1])["timeout_extended"] is True
    events.clear()
    assert join(manager, _FakeLauncher(1e9), "req") == "timeout"
    assert [phase for phase, _ in events] == ["launch_timeout_extended"]


def test_reviewer_owner_join_times_out_without_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timeout_settings, "host_load", lambda: dict(IDLE))
    events: list[tuple[str, str]] = []
    join = reviewer_launch_admission._reviewer_launch_owner_join
    assert join(_fake_manager(events), _FakeLauncher(1e9), "req") == "timeout"
    assert events == []


def test_reviewer_owner_join_reads_the_repository_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timeout_settings, "host_load", lambda: dict(IDLE))
    asked: list[tuple[object, str, float]] = []

    def fake(repo: object, key: str, default: float) -> float:
        asked.append((repo, key, default))
        return 0.03

    monkeypatch.setattr(timeout_settings, "setting_seconds", fake)
    join = reviewer_launch_admission._reviewer_launch_owner_join
    assert join(_fake_manager([], tmp_path), _FakeLauncher(1e9), "req") == "timeout"
    assert asked == [(tmp_path, timeout_settings.REVIEWER_LAUNCH_KEY, 0.05)]


def test_dashboard_mirrors_the_python_setting_contract() -> None:
    source = (REPO_ROOT / "vscode-extension" / "extension.js").read_text(encoding="utf-8")
    assert f'"{timeout_settings.SETTING_SCHEMA_ID}"' in source
    assert "reviewer_launch_seconds: 300, validation_seconds: 300" in source
    assert f"TIMEOUT_SETTING_MIN_SECONDS = {timeout_settings.MIN_TIMEOUT_SECONDS};" in source
    assert f"TIMEOUT_SETTING_MAX_SECONDS = {timeout_settings.MAX_TIMEOUT_SECONDS};" in source
    assert f"TIMEOUT_SETTING_MAX_BYTES = {timeout_settings.SETTING_MAX_BYTES};" in source
    assert re.search(r'"timeouts\.json"', source)
    assert '"updateTimeoutSettings"' in source
