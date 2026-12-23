"""AppContainer XDG redirect for the opencode CLI family (NF-2026-02768).

Kilo CLI is a fork of opencode and both resolve their global data, config,
cache and state directories through the XDG base-directory contract.  Inside
a Windows AppContainer an unset XDG dir falls back to a profile location the
container token cannot ``lstat`` (EPERM at startup).  NF-2026-01649 fixed
this for kilo only; this module owns the single opencode-family policy so
every member gets the same request-local, pre-created XDG dirs under the
isolated HOME, which ``windows_appcontainer.request_scoped_grants`` already
grants with modify access.
"""

from __future__ import annotations

from pathlib import Path

from . import runtime_adapters, windows_build_env
from .worker_workspace import WorkspaceError

OPENCODE_FAMILY_XDG_ADAPTERS = frozenset(
    {
        runtime_adapters.OPENCODE_CLI_ADAPTER,
        runtime_adapters.GROK_KILO_ADAPTER,
    }
)
"""Adapters whose CLI resolves its own state via XDG base dirs."""

_XDG_HOME_LAYOUT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("XDG_DATA_HOME", (".local", "share")),
    ("XDG_CONFIG_HOME", (".config",)),
    ("XDG_CACHE_HOME", (".cache",)),
    ("XDG_STATE_HOME", (".local", "state")),
)

_ESCAPED = "appcontainer_xdg_state_escaped_isolated_home"
_PRELOAD_UNPLACED = "appcontainer_bun_preload_not_placed_in_isolated_home"
BUN_PRELOAD_ENV = "BUN_INSPECT_PRELOAD"


def appcontainer_xdg_env(adapter_id: str, home: Path) -> dict[str, str]:
    """Return pre-created request-local XDG dirs for an AppContainer launch.

    Empty for adapters outside the opencode family.  Every dir is created
    beneath the resolved isolated ``home`` and must resolve to itself; any
    symlink/junction escape fails closed with a named ``WorkspaceError``.
    """
    if adapter_id not in OPENCODE_FAMILY_XDG_ADAPTERS:
        return {}
    home_root = Path(home).resolve()
    if Path(home).absolute() != home_root:
        raise WorkspaceError(_ESCAPED)
    xdg_homes = [
        (key, home_root.joinpath(*parts)) for key, parts in _XDG_HOME_LAYOUT
    ]
    for _key, xdg_home in xdg_homes:
        if xdg_home.resolve() != xdg_home:
            raise WorkspaceError(_ESCAPED)
    env: dict[str, str] = {}
    for key, xdg_home in xdg_homes:
        xdg_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved = xdg_home.resolve(strict=True)
        if resolved != xdg_home or home_root not in resolved.parents:
            raise WorkspaceError(_ESCAPED)
        env[key] = str(resolved)
    # NF-2026-03115: Bun lstat-walks from the drive root, which the container
    # refuses; the preload answers that walk.  The compiled binary ignores
    # BUN_OPTIONS and honours BUN_INSPECT_PRELOAD.
    preload = windows_build_env.opencode_appcontainer_preload(home_root)
    if preload is None:
        raise WorkspaceError(_PRELOAD_UNPLACED)
    placed = preload.resolve(strict=True)
    if placed != preload or home_root not in placed.parents:
        raise WorkspaceError(_ESCAPED)
    env[BUN_PRELOAD_ENV] = placed.as_posix()
    return env
