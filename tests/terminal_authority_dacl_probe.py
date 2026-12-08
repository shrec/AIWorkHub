"""NF-2026-02558: the ONE measured terminal-authority key DACL probe.

A plain helper module (no ``test_`` prefix, not a conftest): test files that
mint a terminal-authority key import it and build their own skip fixture, so a
candidate never has to change a conftest to carry this environment skip.

Inside the AppContainer validation lane the token cannot open a freshly created
file for WRITE_DAC, so terminal_authority.load_or_create_key's owner-only DACL
hardening fails closed with exactly ``create_file_write_dac_failed:5``
(ERROR_ACCESS_DENIED) -- measured in the lane, while the host passes.
Production stays fail-closed; tests that mint a terminal-authority key skip
there, keyed on this ONE measured probe only.
"""

from __future__ import annotations

import os

import pytest

TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON = "create_file_write_dac_failed:5"
TERMINAL_AUTHORITY_DACL_SKIP_REASON = (
    "NF-2026-02558: terminal-authority key DACL hardening cannot open a new file "
    "for WRITE_DAC inside the AppContainer validation lane "
    "(create_file_write_dac_failed:5); host/CI run it"
)


def terminal_authority_dacl_blocked_by(hardened: object, reason: object) -> bool:
    """Whether one hardening result is exactly the measured WRITE_DAC refusal."""

    return hardened is False and reason == TERMINAL_AUTHORITY_WRITE_DAC_BLOCKED_REASON


def probe_terminal_authority_dacl_blocked(
    tmp_path_factory: pytest.TempPathFactory,
) -> bool:
    """Harden a fresh basetemp file exactly as the key create path does.

    The file is created ``O_CREAT | O_EXCL`` and its descriptor stays open
    while ``platform_io.windows_harden_owner_only_key_dacl`` (looked up at call
    time, the same owner function production calls) runs.  Blocked only on the
    exact ``create_file_write_dac_failed:5`` result; every other outcome -- a
    success, another error code, a non-Windows host, any exception -- is NOT
    blocked: the probe fails open to running the test.
    """

    from aiworkhub import platform_io

    try:
        directory = tmp_path_factory.mktemp("tadacl", numbered=True)
        probe = directory / "probe.key"
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except (OSError, ValueError):
        return False
    try:
        try:
            hardened, reason = platform_io.windows_harden_owner_only_key_dacl(probe)
        except Exception:  # noqa: BLE001 - an unknown result never skips
            return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            probe.unlink()
        except OSError:
            pass
    return terminal_authority_dacl_blocked_by(hardened, reason)
