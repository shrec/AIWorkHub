"""The autouse ``hermetic_gh_cli`` fixture keeps tests off the live gh CLI (NF-2026-02656)."""

from __future__ import annotations

import time

import pytest

from aiworkhub import ci_status
from conftest import wall_clock_scale

_SHA = "a" * 40
_GH_MISSING = (-1, "", "gh_not_found")


def test_autouse_stub_answers_gh_not_found(tmp_path):
    assert ci_status._run_gh(tmp_path, _SHA) == _GH_MISSING


@pytest.mark.wall_clock_bound
def test_base_ci_section_is_fast_and_unavailable(tmp_path):
    ci_status.clear_cache()
    started = time.monotonic()
    section = ci_status.base_ci_section(tmp_path, _SHA)
    elapsed = time.monotonic() - started
    ci_status.clear_cache()
    assert section["state"] == "unavailable"
    assert section["reason"] == "gh_not_found"
    assert elapsed < 2.0 * wall_clock_scale()


def test_test_level_monkeypatch_overrides_autouse_stub(tmp_path, monkeypatch):
    monkeypatch.setattr(ci_status, "_run_gh", lambda repo_root, sha: (-2, "", "gh_timeout"))
    assert ci_status._run_gh(tmp_path, _SHA) == (-2, "", "gh_timeout")
