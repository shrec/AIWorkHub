"""NF-2026-02517: may an accept reuse the finalizer receipt, or what must re-run?

Nearly every real catch of the accept-time re-run is drift: another card landed
in canonical between the candidate's base and the accept. When canonical did not
move into the candidate's validation inputs, the same commands on the same inputs
give the same answer, so the recorded green receipt stands. This module is the
one decision API for that:

* :func:`request_base_commit` -- the request's recorded workspace base oid.
* :func:`select_revalidation` -- ``("reuse_receipt", ())`` when the delta between
  that base and ``canonical_head`` misses the validation closure and every
  contract-tier guard rule's inputs; else ``("revalidate", tests)`` with the
  sorted guard and neighbour tests the delta selects; ``("revalidate", None)`` --
  the full declared validation plus neighbour run -- on any unknown input.

Slice 1: the accept enforces only ``reuse_receipt`` (through the identity
override in ``process_launcher_validation._receipt_decision_covers``); a
``revalidate`` selection is shadow evidence and the accept still runs today's
full set.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Tuple

from . import accept_neighbour_tests as _neighbours
from . import process_launcher_validation as _validation
from . import worker_workspace as _worker_workspace
from .request_metadata_limits import REQUEST_METADATA_MAX_BYTES
from .worker_workspace import WorkerWorkspace

MODE_REUSE_RECEIPT = "reuse_receipt"
MODE_REVALIDATE = "revalidate"
# Where the accept carries a reuse_receipt decision inside the finalizer reuse
# mapping it hands the declared-validation run.
DECISION_KEY = "revalidation_decision"
# The combined_tree evidence key: ``{mode, tests, base, head}``.
EVIDENCE_KEY = "revalidation"
REQUEST_METADATA_SUFFIX = ".request.json"

Decision = Tuple[str, Optional[Tuple[str, ...]]]
_FULL_RUN: Decision = (MODE_REVALIDATE, None)
_REUSE: Decision = (MODE_REUSE_RECEIPT, ())


class RevalidationInputError(LookupError):
    """A request, its metadata or its base commit is unknown; ``cause`` names which."""

    def __init__(self, cause: str, request_id: Any) -> None:
        self.cause = cause
        self.request_id = str(request_id)[:128]
        super().__init__(f"revalidation_input_unknown:{cause}:{self.request_id}")


def _repo_root(repo: Path | str | None) -> Path:
    if repo is not None:
        return Path(repo).resolve()
    from . import core

    return Path(core.repo_root()).resolve()


def _process_dir(root: Path, process_dir: Path | str | None) -> Path:
    if process_dir is not None:
        return Path(process_dir)
    from .process_launcher import PROCESS_DIR_DEFAULT_REL, PROCESS_DIR_ENV

    return Path(os.environ.get(PROCESS_DIR_ENV, str(root / PROCESS_DIR_DEFAULT_REL)))


def _request_record(
    request_id: Any, root: Path, process_dir: Path | str | None
) -> tuple[dict[str, Any], WorkerWorkspace]:
    """The coordinator's ``<request_id>.request.json`` and its workspace, or a named error."""

    from .worker_steering import SteeringError, validate_request_id

    try:
        valid = validate_request_id(request_id)
    except SteeringError:
        raise RevalidationInputError("request_id_invalid", request_id) from None
    if valid != request_id:  # never a stripped or coerced id as a file name
        raise RevalidationInputError("request_id_invalid", request_id)
    path = _process_dir(root, process_dir) / f"{valid}{REQUEST_METADATA_SUFFIX}"
    try:
        with path.open("rb") as handle:
            raw = handle.read(REQUEST_METADATA_MAX_BYTES + 1)
    except FileNotFoundError:
        raise RevalidationInputError("request_unknown", request_id) from None
    except OSError as exc:
        raise RevalidationInputError(
            f"request_unreadable:{type(exc).__name__}", request_id
        ) from None
    if len(raw) > REQUEST_METADATA_MAX_BYTES:
        raise RevalidationInputError("request_metadata_too_large", request_id)
    try:
        metadata = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RevalidationInputError("request_metadata_unparseable", request_id) from None
    if not isinstance(metadata, dict) or metadata.get("request_id") != valid:
        raise RevalidationInputError("request_metadata_mismatch", request_id)
    payload = metadata.get("workspace")
    if not isinstance(payload, dict):
        raise RevalidationInputError("workspace_metadata_missing", request_id)
    try:
        workspace = WorkerWorkspace.from_metadata(payload)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise RevalidationInputError(
            f"workspace_metadata_invalid:{type(exc).__name__}", request_id
        ) from None
    if workspace.request_id != valid or workspace.repo != root:
        raise RevalidationInputError("workspace_identity_mismatch", request_id)
    return metadata, workspace


def request_base_commit(
    request_id: str,
    *,
    repo: Path | str | None = None,
    process_dir: Path | str | None = None,
) -> str:
    """The request's recorded workspace base oid; :class:`RevalidationInputError` if unknown.

    Read through ``WorkerWorkspace.from_metadata`` from the coordinator's
    ``<process_dir>/<request_id>.request.json`` (``process_dir`` defaults to the
    launcher's ``AIWORKHUB_PROCESS_DIR`` or its repository default).
    """

    root = _repo_root(repo)
    _metadata, workspace = _request_record(request_id, root, process_dir)
    base = workspace.base_oid
    if not isinstance(base, str) or not _validation._OID.fullmatch(base):
        raise RevalidationInputError("base_oid_unknown", request_id)
    return base


def _is_commit(root: Path, oid: str) -> bool:
    result = _worker_workspace._run(["git", "cat-file", "-e", f"{oid}^{{commit}}"], cwd=root)
    return result.returncode == 0


def _is_collected_test(root: Path, path: str) -> bool:
    return bool(_neighbours._COLLECTED_TEST_PATH.fullmatch(path)) and (root / path).is_file()


def _mappable(root: Path, path: str, guarded: set[str]) -> bool:
    """Can the selection relate ``path`` to tests: a guard input, a module or a test."""

    return (
        path in guarded
        or bool(_neighbours._production_paths([path]))
        or _is_collected_test(root, path)
    )


def select_revalidation(
    repo: Path | str,
    request_id: str,
    canonical_head: str,
    *,
    process_dir: Path | str | None = None,
    authority: Mapping[str, Any] | None = None,
    extra_paths: Iterable[Any] = (),
) -> Decision:
    """``(mode, tests)`` for an accept of ``request_id`` on ``canonical_head``.

    The delta is ``git diff --name-only base canonical_head`` plus ``extra_paths``
    (the uncommitted canonical paths a peer promotion left, which HEAD does not
    show). ``("reuse_receipt", ())`` when that delta is empty, or when each of its
    paths lies outside the validation closure
    (``process_launcher_validation.validation_closure_paths`` over ``authority``,
    default the request metadata) and outside every ``CONTRACT_TIER_RULES``
    rule's inputs. Otherwise ``("revalidate", tests)``: the sorted union of the
    triggered rules' tests, the changed test files, and ``select_neighbour_tests``
    over the relevant delta paths (with no declared commands, so a declared test
    importing a drifted module stays selected). Any unknown input -- request,
    commit, git error, closure, or a relevant path no lane maps -- is
    ``("revalidate", None)``: the full declared validation plus neighbour run.
    """

    try:
        return _select(
            Path(repo).resolve(), request_id, canonical_head, process_dir, authority, extra_paths
        )
    except Exception:  # noqa: BLE001 -- any doubt is the full declared + neighbour run
        return _FULL_RUN


def _select(
    root: Path,
    request_id: str,
    canonical_head: str,
    process_dir: Path | str | None,
    authority: Mapping[str, Any] | None,
    extra_paths: Iterable[Any],
) -> Decision:
    try:
        metadata, workspace = _request_record(request_id, root, process_dir)
    except RevalidationInputError:
        return _FULL_RUN
    base = workspace.base_oid if isinstance(workspace.base_oid, str) else ""
    for oid in (base, canonical_head):
        if not (isinstance(oid, str) and _validation._OID.fullmatch(oid)):
            return _FULL_RUN  # never let a non-hex value reach git's argv
        if not _is_commit(root, oid):
            return _FULL_RUN
    if base == canonical_head:
        committed: frozenset[str] = frozenset()
        added: frozenset[str] = frozenset()
    else:
        moved = _validation.committed_delta_paths(root, base, canonical_head)
        new = _validation.committed_delta_paths(root, base, canonical_head, added_only=True)
        if moved is None or new is None:
            return _FULL_RUN
        committed, added = moved, new
    # Uncommitted paths have no recorded status: each counts as added (fail closed).
    uncommitted = frozenset(_worker_workspace._relative_repo_path(str(p)) for p in extra_paths)
    delta = sorted(committed | uncommitted)
    if not delta:
        return _REUSE
    if authority is None:
        if not isinstance(metadata.get("validation"), list):
            return _FULL_RUN  # a closure without the validation operands is not the closure
        authority = metadata
    closure = _validation.validation_closure_paths(root, authority, workspace.allowed_writes)
    if closure is None:
        return _FULL_RUN
    # NF-2026-02698: the repository's declared tree rules join the drift predicate; a
    # malformed policy raises and select_revalidation turns that into the full run.
    guards = _neighbours.contract_tier_drift(delta, added | uncommitted, repo_root=root)
    guarded = {path for paths in guards.values() for path in paths}
    relevant = [
        path
        for path in delta
        # A deleted module is absent from a closure derived on the current tree.
        if path in closure or path in guarded
        or (path.endswith(".py") and not (root / path).exists())
    ]
    if not relevant:
        return _REUSE
    if not all(_mappable(root, path, guarded) for path in relevant):
        return _FULL_RUN
    selection = _neighbours.select_neighbour_tests(root, relevant, ())
    if (
        selection.direct_omitted
        or selection.direct_reason.startswith("direct_scan_failed")
        or selection.contract_tier_reason
    ):
        return _FULL_RUN  # an importer the selection could not name is unknown
    tests = set(selection.tests)
    for rule in _neighbours.CONTRACT_TIER_RULES:
        if rule.rule in guards:
            tests.update(test for test in rule.tests if (root / test).is_file())
    tests.update(path for path in relevant if _is_collected_test(root, path))
    return MODE_REVALIDATE, tuple(sorted(tests))


def accept_decision(
    repo: Path | str,
    *,
    request_id: str,
    base: Any,
    canonical_head: str,
    process_dir: Path | str | None = None,
    authority: Mapping[str, Any] | None = None,
    candidate_paths: Iterable[Any] = (),
) -> dict[str, Any]:
    """The accept's ``{mode, tests, base, head}`` record from one :func:`select_revalidation`.

    The uncommitted canonical paths outside the candidate join the delta.
    """

    try:
        candidate = {_worker_workspace._relative_repo_path(str(p)) for p in candidate_paths}
        uncommitted = [
            path
            for path in _worker_workspace._canonical_worktree_delta_paths(Path(repo))
            if path not in candidate
        ]
        mode, tests = select_revalidation(
            repo,
            request_id,
            canonical_head,
            process_dir=process_dir,
            authority=authority,
            extra_paths=uncommitted,
        )
    except Exception:  # noqa: BLE001 -- an unknown delta is the full run
        mode, tests = _FULL_RUN
    return {
        "mode": mode,
        "tests": None if tests is None else list(tests),
        "base": base,
        "head": canonical_head,
    }


def receipt_reuse(
    reuse: Mapping[str, Any] | None,
    decision: Mapping[str, Any] | None,
    *,
    request_id: str,
    canonical_head: str,
    corrected: bool,
) -> Mapping[str, Any] | None:
    """``reuse`` carrying a ``reuse_receipt`` ``decision`` for this HEAD, else ``reuse`` as is.

    A manager correction never carries one: the corrected bytes were not validated.
    """

    if (
        corrected
        or not isinstance(reuse, Mapping)
        or not isinstance(decision, Mapping)
        or decision.get("mode") != MODE_REUSE_RECEIPT
        or decision.get("head") != canonical_head
        or not isinstance(reuse.get("full_validation_snapshot"), Mapping)
    ):
        # Never forward a decision the caller's mapping already carried: only
        # this HEAD's reuse_receipt may stand for the declared run.
        if isinstance(reuse, Mapping) and DECISION_KEY in reuse:
            return {key: value for key, value in reuse.items() if key != DECISION_KEY}
        return reuse
    return {**reuse, DECISION_KEY: {**decision, "request_id": request_id}}


def union_run_reuse(
    reuse: Mapping[str, Any] | None,
    *,
    repo: Path | str,
    drift: Iterable[str] | None,
    touched: bool,
    request_id: str,
    base: Any,
    canonical_head: Any,
) -> Mapping[str, Any] | None:
    """NF-2026-03291: ``reuse`` carrying a ``reuse_receipt`` decision when only unrelated files moved.

    The union run of this very accept executed the declared commands on the corrected
    candidate bytes; the second declared run may reuse it when canonical moved only
    outside the validation neighbourhood and every contract tier rule's inputs.
    ``drift`` is the pin-to-live canonical drift (``None`` is unknown) and ``touched``
    the neighbourhood verdict on it. The digest check in
    ``process_launcher_validation._receipt_decision_covers`` stays the authority on the
    closure content. Any other case, and any exception, returns ``reuse`` unchanged.
    """

    try:
        if (
            not isinstance(reuse, Mapping)
            or reuse.get("reused_from") != _validation.ACCEPT_UNION_REUSE_SOURCE
            or drift is None
            or touched is not False
            or not isinstance(canonical_head, str)
            or not _validation._OID.fullmatch(canonical_head)
            # Every drifted path counts as added: the fail-closed superset.
            or _neighbours.contract_tier_drift(drift, drift, repo_root=repo)
        ):
            return reuse
        decision = {
            "mode": MODE_REUSE_RECEIPT,
            "tests": [],
            "base": base,
            "head": canonical_head,
            "request_id": request_id,
        }
        return {**reuse, DECISION_KEY: decision}
    except Exception:  # noqa: BLE001 -- an unknown or raising table is the second run
        return reuse
