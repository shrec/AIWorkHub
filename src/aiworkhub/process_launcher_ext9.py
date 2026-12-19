"""Launcher-side re-export of request-directory creation (NF-2026-02828).

:func:`aiworkhub.platform_io.make_request_dir` and ``REQUEST_DIR_MODE`` have one
owner, ``platform_io`` (moved there by NF-2026-02876 so ``worker_ai_tools_mcp``
imports no ``process_launcher*`` module).  This module only re-exports the same
objects so ``process_launcher``, ``kilo_auth``, ``opencode_auth`` and
``worker_supervisor`` (as a direct script) keep importing them from here.
"""

from __future__ import annotations

try:
    from .platform_io import REQUEST_DIR_MODE, make_request_dir
except ImportError:  # direct-script entrypoint (worker_supervisor)
    from platform_io import REQUEST_DIR_MODE, make_request_dir  # type: ignore[no-redef]

__all__ = ["REQUEST_DIR_MODE", "make_request_dir"]
