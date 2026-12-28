"""Create-time advisory noise filters for ``core.create_task`` (NF-2026-01955).

Two policies, both advisory and never refusals:

* ``dedupe_runner_route_warnings``: the full runner-route advisory is reported
  once per (repo_root, runner) pair per process. Later creates for the same
  pair get one short ``runner_route_warnings_repeated:runner=<runner>`` marker.
* ``objective_path_is_scope_noise``: a path token that appears only in the
  objective prose is not a missing-scope warning when the card declares it
  read-only, or when it names no file in the repository.

``core.py`` keeps the producers and the call sites; the state and the policy
live here.
"""
from __future__ import annotations

import re
import threading
from pathlib import Path, PurePosixPath
from typing import Collection

_REPORTED_LOCK = threading.Lock()
_REPORTED_RUNNER_ROUTES: set[tuple[str, str]] = set()


def dedupe_runner_route_warnings(
    repo_root: Path, runner: str, warnings: list[str]
) -> list[str]:
    """Return ``warnings`` the first time a (repo_root, runner) pair reports
    them in this process, and one repeated marker on every later create."""
    if not warnings:
        return []
    identity = str(runner or "").strip()
    key = (str(repo_root), identity)
    with _REPORTED_LOCK:
        if key not in _REPORTED_RUNNER_ROUTES:
            _REPORTED_RUNNER_ROUTES.add(key)
            return list(warnings)
    return [f"runner_route_warnings_repeated:runner={identity}"]


def reset_runner_route_dedupe_for_tests() -> None:
    with _REPORTED_LOCK:
        _REPORTED_RUNNER_ROUTES.clear()


def objective_path_is_scope_noise(
    declared: str, read_only_paths: Collection[str], repo_root: Path
) -> bool:
    """True when an objective-only path token must not become a scope warning.

    A path the card declares read-only is intentional context. A path that
    names no file in the repository is prose, not a scope reference. A path
    whose existence cannot be read is not proven absent, so it keeps its
    warning (fail toward the advisory, never toward silence).
    """
    if declared in read_only_paths:
        return True
    try:
        return not (repo_root / declared).is_file()
    except OSError:
        return False


# NF-2026-02514: workers have no network access and no arbitrary shell, so an
# objective that needs a download stalls a paid session. Only objective and
# acceptance prose is scanned (never read_first/evidence), and a verb inside a
# path-like token (``docs/fetch_policy.md``, ``src/aiworkhub/fetch.py``) is not
# a request to fetch anything.
OBJECTIVE_NETWORK_ADVISORY_CODE = "objective_requires_network"
OBJECTIVE_NETWORK_EVIDENCE_MAX = 120
_NETWORK_PATTERN = re.compile(
    r"https?://[^\s<>\"'`)\]]+"
    r"|(?<![\w./\\-])(?:download|fetch|curl|wget)(?![\w/\\-]|\.\w)"
    r"|(?<![\w./\\-])obtain\b[^\n]{0,80}?\bfrom\b"
    r"|\b(?:pip|npm)\s+install\b",
    re.IGNORECASE,
)


def _network_evidence(text: object) -> str:
    """The first network-requiring span of one prose string, else ``""``."""
    if not isinstance(text, str):
        return ""
    found = _NETWORK_PATTERN.search(text)
    return found.group(0)[:OBJECTIVE_NETWORK_EVIDENCE_MAX] if found else ""


def objective_network_advisories(objective: object, acceptance: object) -> list[dict[str, str]]:
    """Advisory rows for an objective/acceptance that needs network access.

    Pure and advisory: at most one ``{"code", "evidence"}`` row, naming the first
    matched span (<=120 chars) of the objective, then of each acceptance item.
    An acceptance given as one string counts as a one-item list; anything that
    is not a string is ignored.
    """
    items = [acceptance] if isinstance(acceptance, str) else acceptance
    prose = [objective, *(items if isinstance(items, (list, tuple)) else [])]
    for text in prose:
        if evidence := _network_evidence(text):
            return [{"code": OBJECTIVE_NETWORK_ADVISORY_CODE, "evidence": evidence}]
    return []


def objective_network_advisory_fields(objective: object, acceptance: object) -> dict[str, list]:
    """``{"advisories": [...]}`` when a row exists, else ``{}`` so a clean plan has no key."""
    rows = objective_network_advisories(objective, acceptance)
    return {"advisories": rows} if rows else {}


# NF-2026-03303: a name tracked in more places than this is a common one
# (``__init__.py``, ``README.md``) and says nothing about a wrong directory.
ALLOWED_WRITES_ELSEWHERE_MAX = 3


def allowed_writes_elsewhere(
    repo_root: Path, allowed_writes: Collection[str]
) -> list[dict[str, object]]:
    """Absent ``allowed_writes`` files whose exact name git tracks elsewhere.

    ``[{"path", "exists_at"}]``.  A wrong directory costs a worker run: the real
    file is outside its scope, so it can only stop.  Git is asked only when a
    declared file is absent from a git checkout.
    """
    absent: dict[str, str] = {}
    for path in allowed_writes:
        if any(char in path for char in "*?["):
            continue
        try:
            if (repo_root / path).exists():
                continue
        except OSError:
            continue
        absent[path] = PurePosixPath(path).name
    if not absent or not (repo_root / ".git").exists():
        return []
    from .toolchain_authority import repository_tracked_paths

    names = set(absent.values())
    places: dict[str, list[str]] = {}
    for tracked in sorted(repository_tracked_paths(repo_root)):
        name = tracked.rpartition("/")[2]
        if name in names:
            places.setdefault(name, []).append(tracked)
    return [
        {"path": path, "exists_at": places[name]}
        for path, name in absent.items()
        if 0 < len(places.get(name, ())) <= ALLOWED_WRITES_ELSEWHERE_MAX
    ]
