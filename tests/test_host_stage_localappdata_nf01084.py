"""NF-2026-01084: the host validation stage env gives AppContainer children a stage-owned LOCALAPPDATA/APPDATA."""

from __future__ import annotations

import os
import types
from pathlib import Path

import pytest

from aiworkhub import host_validation_stage as hvs


@pytest.mark.skipif(os.name != "nt", reason="LOCALAPPDATA/APPDATA are Windows profile variables")
def test_host_validation_env_sets_stage_owned_profile_dirs(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    home = tmp_path / "home"
    workspace = types.SimpleNamespace(path=repo, repo=repo, home=home)
    _argv, env = hvs.validation_command(workspace, ["python", "-c", "pass"], tmp_path / "scratch")
    for key in ("LOCALAPPDATA", "APPDATA"):
        value = Path(env[key])
        assert value.is_dir()
        assert value.is_relative_to(home)
        assert env[key] != os.environ.get(key)
