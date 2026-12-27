"""MCP tools/call extensions kept out of ``server.py`` (module size ratchet).

:func:`with_mailbox_notice` (NF-2026-02993): a direct-chat manager that runs no
``manager_callback_watch`` never reads dispatcher health, so a missing wake path
(``manager_mailbox._wake_path`` state ``missing``) is carried on the JSON result
of its own tool calls as ``mailbox_notice``.
"""

from __future__ import annotations

from typing import Any

MAILBOX_NOTICE_KEY = "mailbox_notice"


def with_mailbox_notice(result: Any, *, manager_profile: bool) -> Any:
    """``result`` plus ``mailbox_notice`` when a verified manager's wake path is missing.

    Only a manager-profile server (``manager_profile``, decided by the caller's
    ``mcp_surface``) whose process holds a verified mailbox route gets one, and
    only on a successful dict result: a worker or dashboard session, a non-dict
    result, a fail-closed ``ok: False`` reply or one that already carries a
    notice is returned unchanged.  The tool's own dict is never mutated.  Never
    raises: any failure returns ``result`` as it was.
    """

    if not manager_profile or not isinstance(result, dict):
        return result
    if result.get("ok") is False or MAILBOX_NOTICE_KEY in result:
        return result
    try:
        from . import core  # lazy: server imports core; this module stays cheap
        from . import manager_mailbox

        route = manager_mailbox.resolve_mailbox_route()
        if route is None:
            return result
        notice = manager_mailbox.mailbox_notice_once(core.repo_root(), route)
    except Exception:  # noqa: BLE001 -- the notice never fails the tool call
        return result
    if notice is None:
        return result
    return {**result, MAILBOX_NOTICE_KEY: notice}
