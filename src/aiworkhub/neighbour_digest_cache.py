"""Per-test input-digest green cache for neighbour runs (NF-2026-02758).

Incremental by default at test granularity: a selected neighbour entry whose
content-digest key already has a GREEN result from any earlier run is not run again.

Key = sha256 over
  * the selection entry string exactly as it becomes pytest argv;
  * the sorted ``(path, test_impact_select.content_digest)`` pairs of its
    import-derived input closure (``accept_neighbour_tests._test_input_closure``);
  * an environment fingerprint: python implementation and version, platform, the
    validation lane and sandbox backend of the run (a sandbox lane skips nodes the
    host runs, so lanes never share a key), and the content digests of the pytest
    config files and of every ``conftest.py`` on the test's path.

Fail closed: only import-derived entries are cacheable. An entry of a tier in
``_ALWAYS_FORCED_TIERS`` or ``_TEXT_FORCED_TIERS``, an entry whose closure cannot be
proven, a closure holding a ``test_impact_select.is_global_invalidator`` path (a
``conftest.py`` included, so a test with a conftest on its path always runs), an
unreadable input, an unknown tree, repo or lane, a miss and an unreadable or corrupt
store entry all RUN. Only a returned run that is green by every rule records keys.

The store is ``<repo>/.aiworkhub/runtime/neighbour_digest_cache/`` (gitignored
runtime): one small JSON file per key, written atomically (temp file + ``os.replace``)
and bounded by :data:`MAX_STORE_ENTRIES` with oldest-mtime eviction.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .accept_neighbour_tests import NeighbourSelection

STORE_PARTS = (".aiworkhub", "runtime", "neighbour_digest_cache")
# Entry-count cap of the store; the oldest-mtime entries are evicted past it.
MAX_STORE_ENTRIES = 4096
# The evidence key: {"hits", "misses", "reused"} so the manager can measure hit rate.
DIGEST_CACHE_KEY = "digest_cache"
SCHEMA_ID = "aiworkhub.neighbour_digest_cache.v1"
_ENTRY_SUFFIX = ".json"
_TEMP_PREFIX = ".tmp-"
# A store entry is a few hundred bytes; anything larger is not one of ours.
_MAX_ENTRY_BYTES = 64 * 1024
# The route-metadata fields that decide the backend a neighbour run used
# (``process_launcher_validation.validation_route_kwargs`` reads exactly these).
_LANE_FIELDS = ("validation_lane", "sandbox_backend", "adapter_id")
# Evidence fields of a returned run that is not green for every entry it ran.
_NOT_GREEN_FIELDS = ("base_red", "neighbour_flaky_rerun", "unexecuted_unknown")


@dataclass(frozen=True)
class CacheLookup:
    """One run's cache consultation: the store, each cacheable entry's key, the hits."""

    store: Path
    keys: Mapping[str, str] = field(default_factory=dict)
    hits: tuple[str, ...] = ()
    misses: int = 0

    def evidence(self) -> dict[str, Any]:
        """The ``digest_cache`` evidence: hit and miss counts and the reused entries."""
        return {"hits": len(self.hits), "misses": self.misses, "reused": list(self.hits)}


def store_directory(repo: str | os.PathLike[str]) -> Path:
    """The store of ``repo``: ``<repo>/.aiworkhub/runtime/neighbour_digest_cache``."""
    return Path(repo).joinpath(*STORE_PARTS)


def _environment(route_metadata: Any) -> dict[str, str] | None:
    """The run's environment fingerprint, or ``None`` when its lane is unknown."""
    if not isinstance(route_metadata, Mapping):
        return None
    lane = {name: str(route_metadata.get(name) or "").strip() for name in _LANE_FIELDS}
    if not any(lane.values()):
        return None  # an unknown lane may skip what another runs: never cached
    return {
        "python_implementation": platform.python_implementation(),
        "python_version": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        **lane,
    }


def _read_optional(tree: Path, path: str) -> bytes | None:
    """The bytes of ``tree/path``, ``None`` when absent; any other read failure raises."""
    target = tree / path
    if not target.is_file():
        return None
    return target.read_bytes()


def _config_files() -> tuple[str, ...]:
    from .accept_neighbour_tests import _PYTEST_CONFIG_FILES

    return tuple(dict.fromkeys(("pyproject.toml", *_PYTEST_CONFIG_FILES)))


def _entry_key(
    tree: Path, entry: str, file: str, closure: Iterable[str], environment: Mapping[str, str]
) -> str | None:
    """The cache key of ``entry``, or ``None`` when an input cannot be digested."""
    from .test_impact_select import content_digest
    from .validation_skip_audit import conftest_chain

    try:
        pairs = sorted(
            (path, content_digest((tree / path).read_bytes())) for path in closure
        )
        config = [
            (path, content_digest(_read_optional(tree, path)))
            for path in (*_config_files(), *conftest_chain(file))
        ]
    except OSError:
        return None  # an unreadable input is unknown, never unchanged
    payload = {
        "schema": SCHEMA_ID,
        "entry": entry,
        "closure": pairs,
        "config": config,
        "environment": dict(sorted(environment.items())),
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _cacheable_keys(
    selection: NeighbourSelection,
    tests: Sequence[str],
    tree: Path,
    environment: Mapping[str, str],
) -> dict[str, str] | None:
    """Each import-derived entry of ``tests`` -> its key; ``None`` declines them all."""
    from .accept_neighbour_tests import (
        _ALWAYS_FORCED_TIERS,
        _TEXT_FORCED_TIERS,
        _canonical_path,
        _file_key,
        _node_key,
        _PartialReuseDeclined,
        _test_input_closure,
        _tier_files,
    )
    from .closure_probe_scope import shared_closure_probes
    from .test_impact_select import is_global_invalidator

    try:
        forced = _tier_files(selection, (*_ALWAYS_FORCED_TIERS, *_TEXT_FORCED_TIERS))
    except _PartialReuseDeclined:
        return None
    closures: dict[str, frozenset[str] | None] = {}
    keys: dict[str, str] = {}
    with shared_closure_probes():
        for entry in tests:
            node_key = _node_key(entry)
            if node_key is None or _file_key(node_key) in forced:
                continue  # a non-canonical or forced-tier entry always runs
            file = str(_canonical_path(entry.partition("::")[0]))
            if file not in closures:
                try:
                    closure: frozenset[str] | None = _test_input_closure(tree, file)
                except Exception:  # noqa: BLE001 -- an unproven closure always runs
                    closure = None
                if closure is not None and any(is_global_invalidator(p) for p in closure):
                    closure = None
                closures[file] = closure
            found = closures[file]
            if found is None:
                continue
            key = _entry_key(tree, entry, file, found, environment)
            if key is not None:
                keys[entry] = key
    return keys


def _entry_path(store: Path, key: str) -> Path:
    return store / f"{key}{_ENTRY_SUFFIX}"


def _is_green(store: Path, key: str) -> bool:
    """Whether ``key`` has a well-formed green entry; unreadable or corrupt is a miss."""
    try:
        with _entry_path(store, key).open("rb") as handle:
            data = handle.read(_MAX_ENTRY_BYTES + 1)
        if len(data) > _MAX_ENTRY_BYTES:
            return False
        record = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(record, dict)
        and record.get("schema") == SCHEMA_ID
        and record.get("key") == key
        and record.get("passed") is True
    )


def lookup_green(
    selection: NeighbourSelection,
    tests: Sequence[str],
    workspace: Any,
    route_metadata: Any,
) -> CacheLookup | None:
    """Consult the store for ``tests``; ``None`` when the cache cannot apply at all.

    ``selection`` supplies the tiers; ``tests`` are the entries this run would run.
    An unknown tree, repo or lane, or an unparseable tier, returns ``None``: every
    entry runs and nothing is recorded.
    """
    from .accept_neighbour_tests import _tree_root

    tree_root = _tree_root(workspace)
    repo = getattr(workspace, "repo", None)
    if tree_root is None or not isinstance(repo, (str, os.PathLike)) or not str(repo):
        return None
    environment = _environment(route_metadata)
    if environment is None:
        return None
    keys = _cacheable_keys(selection, tests, Path(tree_root), environment)
    if keys is None:
        return None
    store = store_directory(repo)
    hits = tuple(entry for entry in tests if entry in keys and _is_green(store, keys[entry]))
    return CacheLookup(store=store, keys=keys, hits=hits, misses=len(keys) - len(hits))


def _write_atomic(store: Path, key: str, entry: str) -> bool:
    """Write one green entry through a temp file and ``os.replace``; never torn."""
    record = {
        "schema": SCHEMA_ID,
        "key": key,
        "entry": entry,
        "passed": True,
        "recorded_at": round(time.time(), 3),
    }
    try:
        fd, temp = tempfile.mkstemp(prefix=_TEMP_PREFIX, suffix=".part", dir=store)
    except OSError:
        return False  # a store that refuses a temp file records nothing; the run stays green
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
        os.replace(temp, _entry_path(store, key))
        return True
    except OSError:
        return False  # e.g. a Windows replace racing a reader: the next green run records it
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _evict(store: Path, cap: int = MAX_STORE_ENTRIES) -> int:
    """Drop the oldest-mtime entries past ``cap``; returns how many were removed."""
    rows: list[tuple[float, str, Path]] = []
    try:
        with os.scandir(store) as entries:
            for item in entries:
                if not item.name.endswith(_ENTRY_SUFFIX) or item.name.startswith(_TEMP_PREFIX):
                    continue
                try:
                    rows.append((item.stat().st_mtime, item.name, Path(item.path)))
                except OSError:
                    continue
    except OSError:
        return 0
    removed = 0
    if len(rows) <= cap:
        return 0
    rows.sort()
    for _mtime, _name, path in rows[: len(rows) - cap]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def green_entries(evidence: Mapping[str, Any], ran: Sequence[str]) -> list[str]:
    """The entries of ``ran`` a returned run proved green, ``[]`` when it proved none.

    A returned run is not green for every entry when it carries ``base_red`` (nodes
    still failing), a flaky rerun, an env skip or an unknown changed test; a
    ``passed_neighbours`` list narrows the green entries to those it names.
    """
    from .accept_neighbour_tests import ENV_SKIPPED_KEY

    if evidence.get(ENV_SKIPPED_KEY) or any(evidence.get(name) for name in _NOT_GREEN_FIELDS):
        return []
    if evidence.get("passed") is False:
        return []
    if "passed_neighbours" in evidence:
        held = set(evidence.get("passed_neighbours") or ())
        return [entry for entry in ran if entry in held]
    return list(ran)


def record_green(cache: CacheLookup, evidence: Mapping[str, Any], ran: Sequence[str]) -> int:
    """Record the key of every cacheable entry a green run ran; returns how many."""
    entries = [entry for entry in green_entries(evidence, ran) if entry in cache.keys]
    if not entries:
        return 0
    try:
        cache.store.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    written = sum(_write_atomic(cache.store, cache.keys[entry], entry) for entry in entries)
    _evict(cache.store)
    return written


def with_cached(
    evidence: Mapping[str, Any], selection: NeighbourSelection, cache: CacheLookup
) -> dict[str, Any]:
    """``evidence`` of a narrowed run as the full selection's, plus ``digest_cache``.

    Cache hits count as passed: they are folded back into ``passed_neighbours`` (in
    selection order) when the run reported one.
    """
    out = dict(evidence)
    if cache.hits:
        out.update(selection.evidence())
        if "passed_neighbours" in evidence:
            held = set(evidence["passed_neighbours"]) | set(cache.hits)
            out["passed_neighbours"] = [test for test in selection.tests if test in held]
    out[DIGEST_CACHE_KEY] = cache.evidence()
    return out
