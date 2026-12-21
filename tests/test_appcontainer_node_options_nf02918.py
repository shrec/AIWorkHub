"""NF-2026-02918: every AppContainer command carries node's preserve-symlinks flags.

NF-2026-01009 adds ``--preserve-symlinks`` and ``--preserve-symlinks-main`` to a
node argv0, but a node spawned by a python test inherits only the environment
and dies on ``EPERM lstat`` of the drive root.  ``build_tool_env`` therefore
merges both flags into ``NODE_OPTIONS`` when ``appcontainer=True``.

Runs on any OS: the Windows gate and the toolchain/registry probes are faked,
following ``tests/test_windows_build_env.py``.
"""

from __future__ import annotations

import pytest

from aiworkhub import windows_build_env as wbe
from aiworkhub import worker_workspace_appcontainer_node as node_lane

_FLAGS = ("--preserve-symlinks", "--preserve-symlinks-main")
# Pre-set so the generator probe never runs and the overlay holds only what
# this card adds.
_BASE_ENV = {"PATH": "", "CMAKE_GENERATOR": "Ninja", "_CL_": "/Zi"}


@pytest.fixture(autouse=True)
def fake_windows_without_toolchain(monkeypatch):
    monkeypatch.setattr(wbe, "is_windows", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(wbe, "msvc_toolchain_env", lambda: {})
    monkeypatch.setattr(wbe, "registry_path_entries", lambda: ())


def _env(**extra: str) -> dict[str, str]:
    return {**_BASE_ENV, **extra}


def test_flags_are_the_node_lane_definition():
    assert wbe._APPCONTAINER_NODE_PRESERVE_SYMLINK_FLAGS is (
        node_lane._APPCONTAINER_NODE_PRESERVE_SYMLINK_FLAGS
    )
    assert tuple(wbe._APPCONTAINER_NODE_PRESERVE_SYMLINK_FLAGS) == _FLAGS


def test_absent_node_options_gets_both_flags():
    overlay = wbe.build_tool_env(_env(), appcontainer=True)
    assert overlay["NODE_OPTIONS"] == "--preserve-symlinks --preserve-symlinks-main"


def test_blank_node_options_gets_both_flags():
    overlay = wbe.build_tool_env(_env(NODE_OPTIONS="   "), appcontainer=True)
    assert overlay["NODE_OPTIONS"] == "--preserve-symlinks --preserve-symlinks-main"


def test_existing_tokens_kept_in_order_and_flags_appended_once():
    overlay = wbe.build_tool_env(
        _env(NODE_OPTIONS="--max-old-space-size=4096 --trace-warnings"),
        appcontainer=True,
    )
    value = overlay["NODE_OPTIONS"]
    assert value.split() == [
        "--max-old-space-size=4096",
        "--trace-warnings",
        *_FLAGS,
    ]


def test_one_flag_already_present_is_not_duplicated():
    overlay = wbe.build_tool_env(
        _env(NODE_OPTIONS="--preserve-symlinks-main --max-old-space-size=4096"),
        appcontainer=True,
    )
    tokens = overlay["NODE_OPTIONS"].split()
    assert tokens == [
        "--preserve-symlinks-main",
        "--max-old-space-size=4096",
        "--preserve-symlinks",
    ]
    for flag in _FLAGS:
        assert tokens.count(flag) == 1


def test_quoted_existing_value_is_kept_verbatim():
    existing = '--require "C:\\\\a  b\\\\hook.js"'
    overlay = wbe.build_tool_env(_env(NODE_OPTIONS=existing), appcontainer=True)
    assert overlay["NODE_OPTIONS"] == f"{existing} {' '.join(_FLAGS)}"


def test_repeat_calls_are_idempotent():
    env = _env(NODE_OPTIONS="--max-old-space-size=4096")
    first = {**env, **wbe.build_tool_env(env, appcontainer=True)}
    second = {**first, **wbe.build_tool_env(first, appcontainer=True)}
    assert second["NODE_OPTIONS"] == first["NODE_OPTIONS"]
    assert second["NODE_OPTIONS"].split().count("--preserve-symlinks") == 1
    assert second["NODE_OPTIONS"].split().count("--preserve-symlinks-main") == 1
    # Nothing left to add: the overlay does not restate an unchanged key.
    assert "NODE_OPTIONS" not in wbe.build_tool_env(first, appcontainer=True)


@pytest.mark.parametrize(
    "node_options",
    [None, "", "--max-old-space-size=4096", "--preserve-symlinks"],
)
def test_outside_the_container_node_options_is_never_touched(node_options):
    env = _env() if node_options is None else _env(NODE_OPTIONS=node_options)
    overlay = wbe.build_tool_env(env, appcontainer=False)
    assert "NODE_OPTIONS" not in overlay
    assert overlay == wbe.build_tool_env(_env(), appcontainer=False)


def test_off_windows_the_overlay_stays_empty(monkeypatch):
    monkeypatch.setattr(wbe, "is_windows", lambda *_args, **_kwargs: False)
    assert wbe.build_tool_env(_env(), appcontainer=True) == {}
