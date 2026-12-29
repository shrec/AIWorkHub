"""Validation lane, seed closure and trusted-executable cluster of ``worker_workspace``.

NF-2026-02649: ``worker_workspace.py`` sat one line under the module size
ratchet, so this block moved here verbatim.  ``worker_workspace`` re-binds
every name defined below, so ``worker_workspace.<name>`` is the identical
object and callers keep using it.

Each moved function re-binds its complete runtime free-name set from the
``worker_workspace`` module object on entry (``VALIDATION_AUTHORITY_SEAM_NAMES``)
instead of importing those names here: the test suite monkeypatches
``worker_workspace``, and a name captured at import time would leave a patch
pointing at code this module no longer calls -- silently, with tests still
green.  Moved siblings are re-bound the same way, so a patch of
``worker_workspace.<sibling>`` still reaches its callers in this module.  The
names imported at module level below are needed at definition time only
(decorators, dataclasses, module constants, annotations).  This module never
imports ``worker_workspace`` at import time.

The authority-file / nested-locator verifiers stay in ``worker_workspace``:
the bare-script Landlock wrapper reaches them, and that entrypoint has no
package context to import a sibling module from.
"""

from __future__ import annotations

import ast
import subprocess
import types
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from .closure_probe_scope import shared_closure_probes

if TYPE_CHECKING:
    from .toolchain_authority import AuthoritySnapshot

# Function -> its complete runtime free-name set on ``worker_workspace``,
# re-bound on entry.  Annotation-only names are never evaluated and resolve
# from this module's own imports.
VALIDATION_AUTHORITY_SEAM_NAMES: Mapping[str, tuple[str, ...]] = types.MappingProxyType(
    {
        "_legacy_worktree_roots": ("Path", "hashlib", "os", "tempfile"),
        "_validation_quality_support": (
            "MAX_SEED_FILES",
            "WorkspaceError",
            "_VALIDATION_QUALITY_BASELINE_SECTIONS",
            "_VALIDATION_QUALITY_SUPPORT",
            "_relative_repo_path",
            "_require_beneath",
            "json",
        ),
        "_declared_workspace_seed_closure": (
            "PurePosixPath",
            "_READ_FIRST_RANGE",
            "_VALIDATION_WORKER_PACKAGE_SUPPORT",
            "_exact_required_card_inputs",
            "_expand_declared",
            "_extract_pytest_test_files",
            "_include_roots_from_card",
            "_npm_validation_support",
            "_repository_include_roots",
            "_resolve_literal_asset_requires",
            "_resolve_literal_repository_assets",
            "_resolve_local_js_requires",
            "_resolve_local_python_imports",
            "_resolve_local_quoted_includes",
            "_validation_file_operands",
            "_validation_quality_support",
            "repo_validation_input_paths",
            "subprocess",
        ),
        "probe_sandbox_lane_capabilities": (
            "_LL_REFER",
            "_METADATA_BROKER_SYSCALLS",
            "_landlock_supported_mutations",
            "landlock_abi_version",
        ),
        "_lane_operation_capability": (
            "_LANE_CAPABILITY_BY_OPERATION",
            "_LANE_OS_ONLY_OPERATIONS",
            "ast",
        ),
        "_lane_tolerated_lines": ("_LANE_TOLERATED_EXCEPTIONS", "ast"),
        "_declared_validation_targets": (
            "Path",
            "WorkspaceError",
            "_parse_validation_command_detailed",
        ),
        "declared_validation_lane_requirements": (
            "ValidationLaneRequirement",
            "_declared_validation_targets",
            "_lane_operation_capability",
            "_lane_tolerated_lines",
            "ast",
        ),
        "plan_validation_lane": (
            "VALIDATION_UNSUPPORTED_IN_SANDBOX",
            "ValidationLanePlan",
            "WorkspaceError",
            "declared_validation_lane_requirements",
            "probe_sandbox_lane_capabilities",
            "select_sandbox_backend",
        ),
        "preflight_validation_capabilities": (
            "Path",
            "WorkspaceError",
            "_declared_workspace_seed_closure",
            "_normalize_trusted_validation_executable_argv_with_roots",
            "_parse_validation_command_detailed",
            "_platform_io",
            "_relative_repo_path",
            "_trusted_root_supplies_validator_module",
            "os",
            "plan_validation_lane",
            "toolchain_unreachable_reason",
        ),
        "validation_toolchain_authority": (),
        "_run_version_probe": (
            "_VERSION_PROBE_RETRY_TIMEOUT_SECONDS",
            "_VERSION_PROBE_TIMEOUT_SECONDS",
            "subprocess",
        ),
        "_direct_trusted_version_fact": (
            "Path",
            "WorkspaceError",
            "_run_version_probe",
            "os",
            "sanitized_env",
            "subprocess",
            "tempfile",
        ),
        "trusted_validation_module_version": ("trusted_validation_executable_version",),
        "trusted_validation_executable_version": (
            "Path",
            "WorkerWorkspace",
            "WorkspaceError",
            "_ARGV_WRAPPING_SANDBOX_BACKENDS",
            "_direct_trusted_version_fact",
            "_run_version_probe",
            "sandbox_argv",
            "sanitized_env",
            "select_sandbox_backend",
            "subprocess",
            "sys",
            "tempfile",
            "uuid",
        ),
        "_verify_authority_receipt": ("WorkspaceError",),
        "_authority_receipt_file_fingerprint": (),
        "_authority_receipt_fact": ("Mapping", "Path", "WorkspaceError"),
        "_verify_authority_receipt_executable": (
            "Path",
            "WorkspaceError",
            "_authority_receipt_fact",
            "_authority_receipt_file_fingerprint",
            "stat",
        ),
    }
)


def _legacy_worktree_roots(repo: Path | None) -> tuple[Path, ...]:
    """Historical %TEMP% worktree roots retained only for upgrade-time GC.

    Covers two pre-current shapes: the flat pre-repo-runtime root
    ``<tempdir>/aiworkhub-worktrees``, and -- when ``repo`` is known -- the
    pre-0.11.94 repository-namespaced root
    ``<tempdir>/aiworkhub-worktrees/<sha256(normcase(resolved repo))[:16]>``
    that ``configured_worktree_root`` returned on Windows before commit
    71c2fe4 moved the default to ``<repo>/.aiworkhub/runtime/worktrees``.
    """
    from . import worker_workspace as _ww

    Path = _ww.Path
    hashlib = _ww.hashlib
    os = _ww.os
    tempfile = _ww.tempfile
    flat_root = (Path(tempfile.gettempdir()) / "aiworkhub-worktrees").resolve()
    if repo is None:
        return (flat_root,)
    digest = hashlib.sha256(
        os.path.normcase(str(Path(repo).resolve())).encode("utf-8")
    ).hexdigest()[:16]
    return (flat_root, (flat_root / digest).resolve())


def _validation_quality_support(
    source_root: Path,
    test_files: Iterable[str],
) -> tuple[str, ...]:
    """Return exact repository-owned artifacts consumed by selected checks."""
    from . import worker_workspace as _ww

    MAX_SEED_FILES = _ww.MAX_SEED_FILES
    WorkspaceError = _ww.WorkspaceError
    _VALIDATION_QUALITY_BASELINE_SECTIONS = _ww._VALIDATION_QUALITY_BASELINE_SECTIONS
    _VALIDATION_QUALITY_SUPPORT = _ww._VALIDATION_QUALITY_SUPPORT
    _relative_repo_path = _ww._relative_repo_path
    _require_beneath = _ww._require_beneath
    json = _ww.json
    seeded: set[str] = set()
    for test_file in test_files:
        for manifest_relative in _VALIDATION_QUALITY_SUPPORT.get(test_file, ()):
            manifest_path = source_root / manifest_relative
            _require_beneath(source_root, manifest_path)
            if manifest_path.is_symlink() or not manifest_path.is_file():
                raise WorkspaceError(
                    f"validation_worker_support_missing:{manifest_relative}"
                )
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise WorkspaceError(
                    f"validation_worker_support_invalid:{manifest_relative}"
                ) from exc
            if not isinstance(manifest, dict):
                raise WorkspaceError(
                    f"validation_worker_support_invalid:{manifest_relative}"
                )
            seeded.add(manifest_relative)
            for section_name in _VALIDATION_QUALITY_BASELINE_SECTIONS:
                section = manifest.get(section_name)
                if section is None:
                    continue
                baseline = section.get("baseline") if isinstance(section, dict) else None
                if not isinstance(baseline, list):
                    raise WorkspaceError(
                        f"validation_worker_support_invalid:{manifest_relative}"
                    )
                for entry in baseline:
                    raw_path = entry.get("path") if isinstance(entry, dict) else None
                    try:
                        relative = _relative_repo_path(raw_path)
                    except (TypeError, WorkspaceError) as exc:
                        raise WorkspaceError(
                            f"validation_worker_support_invalid:{manifest_relative}"
                        ) from exc
                    if (
                        not relative.startswith("src/aiworkhub/")
                        or not relative.endswith(".py")
                        or any(character in relative for character in "*?[")
                    ):
                        raise WorkspaceError(
                            f"validation_worker_support_invalid:{manifest_relative}"
                        )
                    candidate = source_root / relative
                    _require_beneath(source_root, candidate)
                    if not candidate.is_symlink() and not candidate.exists():
                        continue  # deleted since its row was written: nothing to seed
                    if candidate.is_symlink() or not candidate.is_file():
                        raise WorkspaceError(
                            f"validation_worker_support_missing:{relative}"
                        )
                    seeded.add(relative)
                    if len(seeded) > MAX_SEED_FILES:
                        raise _ww.seed_file_limit_error(
                            len(seeded),
                            source="validation authority",
                            entry=manifest_relative,
                            files=seeded,
                        )
    return tuple(sorted(seeded))


def _declared_workspace_seed_closure(
    source_root: Path,
    card: Mapping[str, Any],
    allowed: tuple[str, ...],
) -> tuple[list[str], tuple[str, ...], list[str]]:
    """Resolve one declared dependency closure from ``source_root`` bytes."""
    from . import worker_workspace as _ww

    PurePosixPath = _ww.PurePosixPath
    _READ_FIRST_RANGE = _ww._READ_FIRST_RANGE
    _VALIDATION_WORKER_PACKAGE_SUPPORT = _ww._VALIDATION_WORKER_PACKAGE_SUPPORT
    _exact_required_card_inputs = _ww._exact_required_card_inputs
    _expand_declared = _ww._expand_declared
    _extract_pytest_test_files = _ww._extract_pytest_test_files
    _include_roots_from_card = _ww._include_roots_from_card
    _npm_validation_support = _ww._npm_validation_support
    _repository_include_roots = _ww._repository_include_roots
    _resolve_literal_asset_requires = _ww._resolve_literal_asset_requires
    _resolve_literal_repository_assets = _ww._resolve_literal_repository_assets
    _resolve_local_js_requires = _ww._resolve_local_js_requires
    _resolve_local_python_imports = _ww._resolve_local_python_imports
    _resolve_local_quoted_includes = _ww._resolve_local_quoted_includes
    _validation_file_operands = _ww._validation_file_operands
    _validation_quality_support = _ww._validation_quality_support
    repo_validation_input_paths = _ww.repo_validation_input_paths
    subprocess = _ww.subprocess
    # This is the authoritative provisioning boundary.  Validate validation
    # operands first so unsafe repository paths retain their established
    # fail-closed precedence over missing exact card inputs, then add every
    # materialized input to the sparse seed set before provider launch.
    validation_inputs = _validation_file_operands(source_root, card, allowed)
    required_card_inputs = _exact_required_card_inputs(source_root, card, allowed)
    allowed_globs = [
        str(entry) for entry in allowed if any(ch in str(entry) for ch in "*?[")
    ]
    # NF-2026-03047: the launcher sets this key only on a Windows AppContainer
    # launch whose card declares read_roots; the bounded, already-vetted
    # repo-relative files are seeded like read_first, so they land in the tree
    # baseline and never in the candidate delta.
    from .card_read_roots import READ_ROOT_SEED_KEY

    declared = (
        [_READ_FIRST_RANGE.sub("", str(v)) for v in (card.get("read_first") or [])]
        + list(card.get("immutable_inputs") or [])
        + [entry for entry in allowed if str(entry) not in allowed_globs]
        + list(required_card_inputs)
        + list(validation_inputs)
        + [str(v) for v in (card.get(READ_ROOT_SEED_KEY) or [])]
    )
    # NF-2026-02763: sparse checkout seeds only TRACKED files at HEAD, so the
    # card's OWN materialize globs (never the repo default) also overlay their
    # live files, untracked ones included.  NF-2026-03382: a git-ignored file
    # (untracked AND ignored) is overlaid only when the entry itself names an
    # ignored place (its literal path before the first glob component is
    # ignored or inside an ignored directory, or it is the exact file), never
    # because a covering glob such as ``configs/**`` happens to match it; see
    # materialize_ignore_filter.  Only regular files inside the repository,
    # outside bulk/secret trees, are seeded (see materialize_overlay_seedable);
    # directories and symlinks stay the sparse checkout's job.
    from .worker_materialize import (
        card_materialize_globs,
        materialize_expansion_glob,
        materialize_ignore_filter,
        materialize_overlay_seedable,
        materialize_scratch_owned_rows,
    )

    # NF-2026-03252: ``.scratch`` seeds only for a card glob that itself names
    # ``.scratch/<dir>``; every other denylisted name stays refused.
    materialize_globs = card_materialize_globs(card)
    scratch_rows = materialize_scratch_owned_rows(source_root, materialize_globs)
    materialize_seeded = materialize_ignore_filter(
        source_root,
        materialize_globs,
        [
            relative
            for relative in _expand_declared(
                source_root,
                [materialize_expansion_glob(source_root, glob) for glob in materialize_globs],
            )
            if materialize_overlay_seedable(source_root, relative, scratch_rows=scratch_rows)
        ],
    )[0]
    declared += repo_validation_input_paths(source_root) if __package__ else []
    # NF-2026-02769: an allowed_writes GLOB is a write capability, not an
    # input.  When git can say which canonical files are tracked, the glob
    # seeds only those; an untracked or gitignored live file beneath it (a
    # build tree's CMakeCache.txt holding the canonical absolute path) is
    # seeded only when read_first / immutable_inputs / materialize / a
    # required card input / a validation input names it.  Unknown tracking
    # (no git, not a repository, git error) keeps the live expansion.
    allowed_seeded: list[str] = []
    if allowed_globs:
        tracked: set[str] | None = None
        try:
            listed = subprocess.run(
                ["git", "ls-files", "-z", "--cached", "--recurse-submodules"],
                cwd=source_root,
                capture_output=True,
                check=False,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            listed = None
        if listed is not None and listed.returncode == 0:
            tracked = {
                row
                for row in listed.stdout.decode("utf-8", "surrogateescape").split("\0")
                if row
            }
        if tracked is None:
            declared += allowed_globs
        else:
            # Filtered, never re-expanded: a tracked ``[ab].txt`` would glob
            # into siblings git never tracked.  A directory without a tracked
            # file is not walked: a build tree under ``out/**`` cost a full
            # walk and, past MAX_SEED_FILES, refused a card that seeds none of it.
            known = set(tracked)
            for row in tracked:
                while (row := row.rpartition("/")[0]) and row not in known:
                    known.add(row)
            allowed_seeded = [
                relative
                for relative in _expand_declared(
                    source_root, allowed_globs, skip=lambda path, _is_dir: path not in known
                )
                if relative in tracked
            ]
    # The vetted materialize paths join AFTER the expansion; expanding them
    # again would glob a name such as ``[ab].txt`` into siblings no check
    # ever saw.
    live_seeded = sorted(
        set(_expand_declared(source_root, declared))
        | set(materialize_seeded)
        | set(allowed_seeded)
    )
    live_seeded = _resolve_local_quoted_includes(
        source_root,
        live_seeded,
        include_roots=(
            _include_roots_from_card(card) + _repository_include_roots(source_root)
        ),
    )
    validation_rows = tuple(
        row
        for row in (card.get("validation") or [])
        if isinstance(row, str) and row.strip()
    )
    support_seeded: tuple[str, ...] = ()
    if validation_rows and any(
        relative.startswith("src/aiworkhub/") for relative in live_seeded
    ):
        support_seeded = tuple(
            relative
            for relative in _VALIDATION_WORKER_PACKAGE_SUPPORT
            if relative not in live_seeded
        )
    if validation_rows:
        test_files = _extract_pytest_test_files(source_root, validation_rows)
        quality_support = _validation_quality_support(source_root, test_files)
        support_seeded = tuple(
            sorted(set(support_seeded) | (set(quality_support) - set(live_seeded)))
        )
        if any(
            relative.startswith("src/aiworkhub/")
            for relative in (*live_seeded, *quality_support)
        ):
            support_seeded = tuple(
                sorted(
                    set(support_seeded)
                    | {
                        relative
                        for relative in _VALIDATION_WORKER_PACKAGE_SUPPORT
                        if relative not in live_seeded
                    }
                )
            )
        # A declared test may depend on a repository asset it never imports.
        # Repository content nominated that asset, not the card, so it stays
        # out of the ungated closures below and is followed only through its
        # own tracked, non-dot requires (extension.js -> ./runtime-*). A literal
        # ``.py`` asset is seeded alone: the import closure has no such gate,
        # and a package root the asset contributed would widen every import.
        asset_seeded = _resolve_literal_repository_assets(source_root, test_files)
        seeds_for_python_closure = (*live_seeded, *support_seeded, *test_files)
        python_seeded = _resolve_local_python_imports(
            source_root, seeds_for_python_closure
        )
        support_seeded = tuple(
            sorted(set(support_seeded) | (set(python_seeded) - set(live_seeded)))
        )
        js_seeded = _resolve_local_js_requires(
            source_root, (*live_seeded, *support_seeded)
        )
        support_seeded = tuple(
            sorted(set(support_seeded) | (set(js_seeded) - set(live_seeded)))
        )
        asset_closure = _resolve_literal_asset_requires(
            source_root, asset_seeded, (*live_seeded, *support_seeded)
        )
        support_seeded = tuple(
            sorted(set(support_seeded) | (set(asset_closure) - set(live_seeded)))
        )
        # NF-2026-02936: a test that opens a file through joined segments
        # (``path.join(root, "media", "app.css")``, ``REPO / "dir" / "f.py"``
        # in a local test helper) names no whole path literal.  Seed the
        # tracked files those segments spell, plus a JS test's package-root
        # assets, so a missed read widens the tree instead of ending in ENOENT.
        from .worker_workspace_path_segments import joined_path_segment_support

        segment_seeded = joined_path_segment_support(
            source_root,
            (
                *test_files,
                *validation_inputs,
                *(
                    relative
                    for relative in live_seeded
                    if any(relative in row for row in validation_rows)
                ),
            ),
        )
        # A segment-named JS file is a literal asset too: its relative requires
        # come with it.  The name is a guess, so an unresolved require drops
        # only this walk, never the launch.
        try:
            segment_seeded = _resolve_literal_asset_requires(
                source_root, segment_seeded, (*live_seeded, *support_seeded)
            )
        except _ww.WorkspaceError:
            pass
        support_seeded = tuple(
            sorted(set(support_seeded) | (set(segment_seeded) - set(live_seeded)))
        )
    npm_support_seeded = tuple(
        relative
        for relative in _npm_validation_support(source_root, validation_rows)
        if relative not in live_seeded
    )
    # The quality gate runs the AIWorkHub extension suite even when the card's
    # own rows are ``node --test`` (cards cannot bind ``npm --prefix``), so the
    # repository-root assets that suite asserts on are seeded for any card that
    # touches the AIWorkHub extension, without a dependency-tree check.
    from .worker_workspace_extension_seed import (  # NF-2026-01011
        aiworkhub_extension_repository_support,
        is_aiworkhub_extension_package,
    )
    if any(
        relative.startswith("vscode-extension/")
        for relative in (*live_seeded, *support_seeded)
    ) and is_aiworkhub_extension_package(source_root):
        extension_support = aiworkhub_extension_repository_support(source_root)
        npm_support_seeded = tuple(
            sorted(set(npm_support_seeded) | (extension_support - set(live_seeded)))
        )
    from .worker_workspace_native_seed import native_build_support  # NF-2026-02079
    native_seeded = set(native_build_support(source_root, validation_rows)) - set(live_seeded)
    from .worker_workspace_gate_seed import quality_gate_input_support  # NF-2026-01045: triggered gate inputs
    gate_seeded = quality_gate_input_support(source_root, (*allowed, *live_seeded)) - set(live_seeded)
    support_seeded = tuple(sorted(set(support_seeded) | set(npm_support_seeded) | native_seeded | gate_seeded))
    seeded = sorted(set(live_seeded) | set(support_seeded))
    ignore_candidates = {".gitignore"}
    for relative in seeded:
        parent = PurePosixPath(relative).parent
        while str(parent) not in {"", "."}:
            ignore_candidates.add((parent / ".gitignore").as_posix())
            parent = parent.parent
    ignore_seeded = {
        relative
        for relative in ignore_candidates
        if (source_root / relative).is_file()
        and not (source_root / relative).is_symlink()
    }
    live_seeded = sorted(set(live_seeded) | ignore_seeded)
    seeded = sorted(set(live_seeded) | set(support_seeded))
    return live_seeded, support_seeded, seeded


# ---- validation lane facts, established BEFORE the worker runs --------------
#
# ``compatible_validation_lane_unavailable`` and ``metadata_broker_denial`` were
# only ever reached through ``validation_runner.plan_validation_capability_replay``
# -- i.e. AFTER a worker had executed the card's declared commands, and therefore
# after the model had already been paid for.  Measured over four days: 13 of 84
# ``finalize_failed`` terminal events were ``validation_environment_blocked``, a
# family previously audited at 70.8M tokens and $36.02.  That taxonomy is correct
# and is preserved unchanged here; what was wrong is only WHEN the lane's
# limitations become visible.
#
# Two things about the lane are genuinely knowable before a token is spent, and
# both are established here:
#   * whether a secure lane can be provisioned on this host at all, and
#   * what that lane's structural capabilities actually MEASURE as.
#
# What is NOT knowable is deliberately not decided here.  Measured on this host
# (Landlock ABI 4): ``_landlock_supported_mutations`` grants ``_LL_REFER`` from
# ABI 2, so hardlinks are permitted and only fail when a specific source or
# destination falls outside the granted write scope; and the chmod family, though
# listed in ``_SECCOMP_DENIED_SYSCALLS``, is MEDIATED by the metadata broker,
# which allows the mutation on targets it owns.  Both denials are therefore
# path-dependent, not lane-wide.  A static "this lane cannot chmod/hardlink"
# refusal was built and then measured against the suite: it refused 49 of 382
# test files (12.8%), against 7 files that the live evidence actually implicates,
# and it refused call sites such as ``tests/test_task_liveness_reconciler.py``
# line 1185 that are wrapped in ``try/except OSError: pytest.skip(...)`` and so
# tolerate the denial cleanly.  Blocking correct work on an unmeasurable
# prediction is a worse defect than the late discovery it would replace, so the
# declared-demand scan below REPORTS and never refuses; ``validation_runner``
# keeps sole authority over the verdict, from real denials.


def probe_sandbox_lane_capabilities(backend: str) -> frozenset[str] | None:
    """Measure what this host's lane can actually do, or ``None`` if unestablished.

    Every member is read from a live host fact, never asserted:

    * ``hardlink`` -- ``landlock_abi_version()`` decides it, because
      ``_landlock_supported_mutations`` adds ``_LL_REFER`` (the right governing
      hardlink and cross-directory rename) only from ABI 2.  On an ABI-1 kernel
      the lane cannot link at all; from ABI 2 it can, within granted scope.
    * ``chmod`` -- present when the metadata broker brokers the chmod family,
      which is what turns an otherwise unconditional ``_SECCOMP_DENIED_SYSCALLS``
      entry into a mediated (and frequently permitted) operation.
    * ``nested_landlock`` / ``git_metadata`` -- exactly the pair
      ``validation_runner.plan_validation_capability_replay`` will authorize a
      least-privilege replay for.  ``tests/test_worker_workspace.py`` asserts the
      agreement so the two cannot drift.

    ``None`` means this lane has not been established by measurement, and callers
    must not draw any conclusion from it.
    """
    from . import worker_workspace as _ww

    _LL_REFER = _ww._LL_REFER
    _METADATA_BROKER_SYSCALLS = _ww._METADATA_BROKER_SYSCALLS
    _landlock_supported_mutations = _ww._landlock_supported_mutations
    landlock_abi_version = _ww.landlock_abi_version

    if backend != "landlock":
        # bubblewrap and the VS Code in-process lane have not been measured on
        # this axis. Reporting "unestablished" is the honest answer; inventing a
        # capability set for them would be exactly the unmeasured bound this
        # module exists to avoid.
        return None
    capabilities = {"nested_landlock", "git_metadata"}
    try:
        abi = landlock_abi_version()
    except Exception:  # pragma: no cover - defensive: probe must never raise
        abi = 0
    if abi and _landlock_supported_mutations(abi) & _LL_REFER:
        capabilities.add("hardlink")
    if _METADATA_BROKER_SYSCALLS:
        capabilities.add("chmod")
    return frozenset(capabilities)


# Denied metadata operation -> the ``validation_runner`` capability name it
# demands.  Limited to the two capabilities that taxonomy carries for a declared
# command (``chmod`` and ``hardlink``); the chown/utime/xattr families are denied
# too but surface at runtime as an unresolved ``oserror_eperm`` with no capability
# name, so naming them here could never be corroborated by the runtime verdict.
# ``symlink``/``symlink_to`` are deliberately absent: ``_LL_MAKE_SYM`` is granted.
_LANE_CAPABILITY_BY_OPERATION: Mapping[str, str] = types.MappingProxyType(
    {
        "chmod": "chmod",
        "fchmod": "chmod",
        "lchmod": "chmod",
        "fchmodat": "chmod",
        "link": "hardlink",
        "linkat": "hardlink",
        "link_to": "hardlink",
        "hardlink_to": "hardlink",
    }
)
# ``link``/``linkat`` are ordinary English words and a plain ``obj.link(...)``
# says nothing about hardlinks, so they count only as ``os.link``/``os.linkat``.
# The rest are unambiguous on any receiver (``os`` and ``pathlib.Path`` are the
# only things that define them).
_LANE_OS_ONLY_OPERATIONS = frozenset({"link", "linkat"})
# Exception types whose handler proves the call site tolerates a sandbox denial.
_LANE_TOLERATED_EXCEPTIONS = frozenset(
    {"OSError", "PermissionError", "EnvironmentError", "Exception", "BaseException"}
)


@dataclass(frozen=True)
class ValidationLaneRequirement:
    """One statically located call site that would exercise a lane capability."""

    capability: str
    command: str
    target: str
    line: int
    operation: str
    tolerated: bool


@dataclass(frozen=True)
class ValidationLanePlan:
    """The lane a card's declared validation would run in, established at preflight.

    ``reason`` is non-empty ONLY for a certainty: no securable lane exists on this
    host.  ``unmet`` is the advisory set -- capabilities the declared commands
    would exercise that the lane does not measure as providing.  It is reported,
    never enforced, because a denial is path-dependent (see the module comment
    above) and ``validation_runner`` decides the verdict from real denials.
    """

    backend: str
    provided: tuple[str, ...] | None
    exercised: tuple[str, ...]
    unmet: tuple[str, ...]
    requirements: tuple[ValidationLaneRequirement, ...]
    reason: str

    @property
    def available(self) -> bool:
        return not self.reason


def _lane_operation_capability(node: ast.Call) -> tuple[str, str] | None:
    """Name the capability a call site would exercise, or ``None`` for anything else."""
    from . import worker_workspace as _ww

    _LANE_CAPABILITY_BY_OPERATION = _ww._LANE_CAPABILITY_BY_OPERATION
    _LANE_OS_ONLY_OPERATIONS = _ww._LANE_OS_ONLY_OPERATIONS
    ast = _ww.ast

    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    operation = func.attr
    capability = _LANE_CAPABILITY_BY_OPERATION.get(operation)
    if capability is None:
        return None
    on_os = isinstance(func.value, ast.Name) and func.value.id == "os"
    if operation in _LANE_OS_ONLY_OPERATIONS and not on_os:
        return None
    return capability, f"{'os.' if on_os else ''}{operation}"


def _lane_tolerated_lines(tree: ast.AST) -> set[int]:
    """Line numbers inside a ``try`` that catches a sandbox denial.

    A call guarded by ``except OSError``/``PermissionError`` (or a bare
    ``except``) demonstrably survives the denial -- several tests in this
    repository do exactly that and then ``pytest.skip``.  Counting such a site as
    a lane demand is a false positive, so it is marked tolerated instead.
    """
    from . import worker_workspace as _ww

    _LANE_TOLERATED_EXCEPTIONS = _ww._LANE_TOLERATED_EXCEPTIONS
    ast = _ww.ast

    tolerated: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        catches = False
        for handler in node.handlers:
            if handler.type is None:
                catches = True
                break
            names = (
                handler.type.elts
                if isinstance(handler.type, ast.Tuple)
                else [handler.type]
            )
            for entry in names:
                label = (
                    entry.id
                    if isinstance(entry, ast.Name)
                    else entry.attr
                    if isinstance(entry, ast.Attribute)
                    else ""
                )
                if label in _LANE_TOLERATED_EXCEPTIONS:
                    catches = True
                    break
            if catches:
                break
        if not catches:
            continue
        for guarded in node.body:
            for inner in ast.walk(guarded):
                line = getattr(inner, "lineno", None)
                if line is not None:
                    tolerated.add(line)
    return tolerated


def _declared_validation_targets(repo: Path, command: str) -> tuple[str, ...]:
    """Repository ``.py`` files a command names EXPLICITLY -- never an expansion.

    A bare ``pytest``, a directory target or a ``-k`` selection yields nothing, so
    the scan only ever speaks about exact files whose contents are readable right
    now.  A whole-suite command's real target set is not knowable without
    collecting it, and is deliberately out of scope.
    """
    from . import worker_workspace as _ww

    Path = _ww.Path
    WorkspaceError = _ww.WorkspaceError
    _parse_validation_command_detailed = _ww._parse_validation_command_detailed

    try:
        argv, _components, _tmpdir, cwd_relative = _parse_validation_command_detailed(
            command
        )
    except (ValueError, WorkspaceError):
        return ()
    base = repo if cwd_relative is None else repo / cwd_relative
    targets: list[str] = []
    for token in argv[1:]:
        if token.startswith("-"):
            continue
        # pytest node ids ("tests/x.py::test_y") name the same file.
        path_part = token.split("::", 1)[0]
        if not path_part.endswith(".py"):
            continue
        candidate = Path(path_part)
        resolved = candidate if candidate.is_absolute() else base / candidate
        try:
            resolved = resolved.resolve(strict=True)
            relative = resolved.relative_to(repo.resolve())
        except (OSError, ValueError):
            continue
        if not resolved.is_file():
            continue
        targets.append(relative.as_posix())
    return tuple(dict.fromkeys(targets))


def declared_validation_lane_requirements(
    repo: Path, commands: Iterable[str]
) -> tuple[ValidationLaneRequirement, ...]:
    """Lane capabilities the declared validation would exercise, with evidence.

    Read from the declared targets' own syntax -- the same authority
    ``validation_runner.derive_validation_capability_profile`` already trusts for
    a declaration ("authoritative declared test metadata, never candidate
    stderr"), consulted before the run instead of after it.  Nothing here reads a
    candidate's output, so it cannot turn a genuine gate failure into an
    environment verdict: at preflight no candidate has run at all.

    Deliberately sequential.  Measured on this repository's largest declared
    target (``tests/test_worker_workspace.py``, 270KB / 7015 lines) ``ast.parse``
    takes 47.5ms and the whole scan 78ms, so a card's handful of commands stays
    well under the ~50-100ms per-worker startup a process pool would add for this
    CPU-bound (GIL-holding) parse.
    """
    from . import worker_workspace as _ww

    ValidationLaneRequirement = _ww.ValidationLaneRequirement
    _declared_validation_targets = _ww._declared_validation_targets
    _lane_operation_capability = _ww._lane_operation_capability
    _lane_tolerated_lines = _ww._lane_tolerated_lines
    ast = _ww.ast

    requirements: list[ValidationLaneRequirement] = []
    parsed: dict[str, list[tuple[str, int, str, bool]]] = {}
    for command in commands:
        if not isinstance(command, str) or not command.strip():
            continue
        for target in _declared_validation_targets(repo, command):
            if target not in parsed:
                found: list[tuple[str, int, str, bool]] = []
                try:
                    tree = ast.parse((repo / target).read_text(encoding="utf-8"))
                except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
                    # An unreadable or unparseable target proves nothing about
                    # the lane; leave it to the runtime classifier.
                    parsed[target] = []
                    continue
                tolerated = _lane_tolerated_lines(tree)
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    resolved = _lane_operation_capability(node)
                    if resolved is not None:
                        found.append(
                            (
                                resolved[0],
                                node.lineno,
                                resolved[1],
                                node.lineno in tolerated,
                            )
                        )
                parsed[target] = found
            for capability, line, operation, is_tolerated in parsed[target]:
                requirements.append(
                    ValidationLaneRequirement(
                        capability=capability,
                        command=command,
                        target=target,
                        line=line,
                        operation=operation,
                        tolerated=is_tolerated,
                    )
                )
    return tuple(requirements)


def plan_validation_lane(
    repo: Path, card: Mapping[str, Any], *, backend: str | None = None
) -> ValidationLanePlan:
    """Establish, before any worker runs, the lane this card would validate in.

    Security note: this NEVER shops for a more permissive lane.  The backend is
    the one ``select_sandbox_backend`` already chose (or the one the caller was
    given); if that lane cannot supply something, the answer is to report it,
    never to downgrade to weaker isolation.  An environment that cannot run the
    work is the platform's problem to fix, and silently relaxing the sandbox to
    manufacture a "compatible" lane would trade a costed, visible failure for an
    invisible loss of containment.
    """
    from . import worker_workspace as _ww

    VALIDATION_UNSUPPORTED_IN_SANDBOX = _ww.VALIDATION_UNSUPPORTED_IN_SANDBOX
    ValidationLanePlan = _ww.ValidationLanePlan
    WorkspaceError = _ww.WorkspaceError
    declared_validation_lane_requirements = _ww.declared_validation_lane_requirements
    probe_sandbox_lane_capabilities = _ww.probe_sandbox_lane_capabilities
    select_sandbox_backend = _ww.select_sandbox_backend

    if backend:
        selected = backend
    else:
        try:
            selected = select_sandbox_backend()
        except WorkspaceError as exc:
            # A certainty, knowable with zero tokens and no card input at all.
            # Previously this surfaced only from inside ``run_validations``,
            # after the model had been paid for.
            return ValidationLanePlan(
                backend="",
                provided=None,
                exercised=(),
                unmet=(),
                requirements=(),
                # ``VALIDATION_UNSUPPORTED_IN_SANDBOX`` is the name the runtime
                # path already gives this exact restriction, so the preflight
                # fact and the terminal event read identically and route to the
                # same recoverable bucket. ``exc`` already carries its own
                # restriction token, so it is not re-prefixed.
                reason=f"{VALIDATION_UNSUPPORTED_IN_SANDBOX}:{exc}",
            )
    provided = probe_sandbox_lane_capabilities(selected)
    commands = tuple(
        value
        for value in (card.get("validation") or [])
        if isinstance(value, str) and value.strip()
    )
    requirements = declared_validation_lane_requirements(repo, commands)
    exercised = tuple(
        sorted({item.capability for item in requirements if not item.tolerated})
    )
    unmet = () if provided is None else tuple(sorted(set(exercised) - set(provided)))
    return ValidationLanePlan(
        backend=selected,
        provided=None if provided is None else tuple(sorted(provided)),
        exercised=exercised,
        unmet=unmet,
        requirements=requirements,
        reason="",
    )


@shared_closure_probes()
def preflight_validation_capabilities(repo: Path, card: Mapping[str, Any]) -> tuple[str, ...]:
    """Return every statically provable missing validation capability.

    This deliberately composes the command parser, trusted-runtime normalizer,
    validator-recognition authority, and sparse dependency resolver used by the
    real validation path.  It does not execute a validation command and therefore
    cannot turn a candidate import/test failure into an infrastructure failure.
    """
    from . import worker_workspace as _ww

    Path = _ww.Path
    WorkspaceError = _ww.WorkspaceError
    _declared_workspace_seed_closure = _ww._declared_workspace_seed_closure
    _normalize_trusted_validation_executable_argv_with_roots = (
        _ww._normalize_trusted_validation_executable_argv_with_roots
    )
    _parse_validation_command_detailed = _ww._parse_validation_command_detailed
    _platform_io = _ww._platform_io
    _relative_repo_path = _ww._relative_repo_path
    _trusted_root_supplies_validator_module = _ww._trusted_root_supplies_validator_module
    os = _ww.os
    plan_validation_lane = _ww.plan_validation_lane
    toolchain_unreachable_reason = _ww.toolchain_unreachable_reason
    from . import validation_runner

    missing: set[str] = set()
    allowed = tuple(
        _relative_repo_path(value) for value in (card.get("allowed_writes") or [])
    )
    rows = tuple(
        value
        for value in (card.get("validation") or [])
        if isinstance(value, str) and value.strip()
    )
    closure_rows: list[str] = []
    for command in rows:
        if command.startswith("lane:"):
            from .build_lane import preflight_requirements
            missing.update(preflight_requirements(command))
            continue
        try:
            argv, _components, _tmpdir, cwd_relative = (
                _parse_validation_command_detailed(command)
            )
        except (ValueError, WorkspaceError) as exc:
            missing.add(f"command:{exc}")
            continue
        if cwd_relative is not None:
            cwd = repo / cwd_relative
            if not cwd.exists():
                missing.add(f"cwd:{cwd_relative}")
            elif not cwd.is_dir():
                missing.add(f"cwd_not_directory:{cwd_relative}")
        try:
            normalized, _roots = (
                _normalize_trusted_validation_executable_argv_with_roots(argv, repo)
            )
        except WorkspaceError as exc:
            missing.add(f"executable:{exc}")
            normalized = []
        if normalized:
            executable = Path(normalized[0])
            if not executable.is_file() or not os.access(executable, os.X_OK):
                missing.add(f"executable:{normalized[0]}")
            unreachable = toolchain_unreachable_reason(repo, argv[0])
            if unreachable:
                missing.add(unreachable)
            for module in validation_runner.dash_m_validator_modules(normalized):
                if not (
                    executable.is_file()
                    and _trusted_root_supplies_validator_module(executable, module)
                ):
                    missing.add(f"module:{module}")
        closure_rows.append(command)
    # The real worktree provisioning resolves ONE closure over the whole card,
    # so the launch check does the same: one closure over every row that
    # parsed (measured 2-4x faster than one closure per row).  Only when that
    # single resolution raises are the rows re-run alone, so each failing row
    # keeps its own byte-identical ``repository_input:`` message.
    if closure_rows:
        try:
            _declared_workspace_seed_closure(
                repo, {**card, "validation": closure_rows}, allowed
            )
        except WorkspaceError as union_exc:
            if len(closure_rows) == 1:
                # With one row the union IS the row: no second identical run.
                missing.add(f"repository_input:{union_exc}")
            else:
                row_failed = False
                for command in closure_rows:
                    try:
                        _declared_workspace_seed_closure(
                            repo, {**card, "validation": [command]}, allowed
                        )
                    except WorkspaceError as exc:
                        row_failed = True
                        missing.add(f"repository_input:{exc}")
                if not row_failed:
                    # Only the whole card trips it (e.g. a seed file limit):
                    # provisioning would fail on it after the launch.
                    missing.add(f"repository_input:{union_exc}")
    # Whether this host can provision a secure lane at all is knowable now, and
    # was previously discovered only inside ``run_validations`` -- after the model
    # had been paid for.  Emitting it here makes it a named, non-defect,
    # re-armable preflight requirement (the caller turns each entry into a
    # ``MissingRequirement`` BEFORE a worker is launched) rather than a terminal
    # event.  Only this certainty refuses; the lane's capability gaps are
    # path-dependent and are reported by ``plan_validation_lane`` instead.
    #
    # It refuses on LINUX ONLY, and CI is why. Landlock is a Linux facility and
    # bubblewrap is a Linux package, so ``select_sandbox_backend`` raises by
    # design on macOS and Windows. Refusing there turned a validation-time fact
    # into a launch-time one and blocked EVERY launch on both platforms -- the
    # macOS job failed with
    # ``task_contract_unwinnable:["validation_lane:...:landlock_unsupported"]``
    # on tests that never reach validation at all. On Linux the same raise means
    # a genuinely misconfigured host, which is exactly what should be refused
    # early; elsewhere it is the platform, not a defect, so the lane fact is
    # recorded by ``plan_validation_lane`` and the launch proceeds.
    plan = plan_validation_lane(repo, card)
    if not plan.available and _platform_io.is_linux():
        missing.add(f"validation_lane:{plan.reason}")
    return tuple(sorted(missing))


def validation_toolchain_authority(
    repo: Path, card: Mapping[str, Any]
) -> "AuthoritySnapshot":
    """Build the system-owned snapshot through this module's trusted boundary.

    The import is deliberately local because this file must remain executable
    as the standalone Landlock wrapper.  ``toolchain_authority`` calls the
    parser and normalizer above rather than maintaining a second resolver.
    """
    from .toolchain_authority import AuthoritySnapshot, build_authority_snapshot

    snapshot: AuthoritySnapshot = build_authority_snapshot(repo, card)
    return snapshot


_VERSION_PROBE_TIMEOUT_SECONDS = 5
_VERSION_PROBE_RETRY_TIMEOUT_SECONDS = 20


def _run_version_probe(argv: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run a ``--version`` probe, retrying once with a longer timeout.

    NF-2026-01713: a cold first launch (for example a Defender first scan of
    ``ctest.exe`` on a hosted Windows runner) can exceed the short timeout and
    was recorded as a version-less tool. Only ``TimeoutExpired`` is retried,
    once; a second timeout or any other error propagates to the caller's
    fail-closed handling.
    """
    from . import worker_workspace as _ww

    _VERSION_PROBE_RETRY_TIMEOUT_SECONDS = _ww._VERSION_PROBE_RETRY_TIMEOUT_SECONDS
    _VERSION_PROBE_TIMEOUT_SECONDS = _ww._VERSION_PROBE_TIMEOUT_SECONDS
    subprocess = _ww.subprocess
    try:
        return subprocess.run(argv, timeout=_VERSION_PROBE_TIMEOUT_SECONDS, **kwargs)
    except subprocess.TimeoutExpired:
        return subprocess.run(
            argv, timeout=_VERSION_PROBE_RETRY_TIMEOUT_SECONDS, **kwargs
        )


def _direct_trusted_version_fact(argv: tuple[str, ...]) -> str:
    """Probe an already-resolved trusted executable without a sandbox lane.

    NF-2026-00010: Windows has neither bubblewrap nor Landlock, so
    ``select_sandbox_backend`` raises there unless AppContainer resolves, and the
    editor-hosted backend owns no validation subprocess lane of its own.
    Returning an empty fact in those two cases recorded EVERY installed tool as
    version-less, and a card declaring ``node>=20.0.0``/``ruff>=0.12`` was then
    refused as ``task_contract_unwinnable`` on a host carrying Node v22.16.0 and
    Ruff 0.16.1 -- an unwinnable contract produced by the measurement, not by the
    toolchain.

    A version fact is coordinator-side toolchain verification, not a model or a
    native CLI launch, so measuring it here is the honest reading. ``argv[0]`` is
    the exact path the trusted normalizer already resolved: this adds no PATH
    lookup, no shell, and no repository cwd, and it stays fail-closed -- any
    error, non-zero exit, or empty output is still the empty fact that refuses.
    """
    from . import worker_workspace as _ww

    Path = _ww.Path
    WorkspaceError = _ww.WorkspaceError
    _run_version_probe = _ww._run_version_probe
    os = _ww.os
    sanitized_env = _ww.sanitized_env
    subprocess = _ww.subprocess
    tempfile = _ww.tempfile
    try:
        executable = Path(argv[0]).resolve(strict=True)
    except (IndexError, OSError):
        return ""
    if not executable.is_file() or not os.access(executable, os.X_OK):
        return ""
    try:
        env = sanitized_env(
            "validation",
            home=None,
            isolated_task_queue_db=False,
            verify_preprovisioned_home=False,
        )
    except WorkspaceError:
        return ""
    # A version probe never needs caller-supplied import roots. Dropping them
    # keeps a ``python -m <validator>`` probe from resolving a shadowed module.
    env.pop("PYTHONPATH", None)
    try:
        with tempfile.TemporaryDirectory(prefix="aiworkhub-version-probe-") as scratch:
            env["TMPDIR"] = scratch
            env["TMP"] = scratch
            env["TEMP"] = scratch
            result = _run_version_probe(
                [str(executable), *argv[1:]],
                cwd=scratch,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
    except (OSError, subprocess.SubprocessError, WorkspaceError):
        return ""
    output = (result.stdout or result.stderr).strip().splitlines()
    if result.returncode != 0 or not output:
        return ""
    return output[0][:256]


def trusted_validation_module_version(resolved: str, module: str) -> str:
    """Version fact for ``<interpreter> -m <module>``, never the interpreter's.

    The project registry declares Ruff as ``ruff`` OR ``python -m ruff``. Reading
    the second candidate's fact from ``argv[0]`` recorded the interpreter's
    version and compared it against Ruff's minimum, so the module is probed
    explicitly. ``-I`` isolates the run from ``PYTHONPATH``, the user site, and
    the working directory, which keeps the existing validator-module
    substitution defence intact rather than widening it.
    """
    from . import worker_workspace as _ww

    trusted_validation_executable_version = _ww.trusted_validation_executable_version
    if not module or not module.replace(".", "_").isidentifier():
        return ""
    return trusted_validation_executable_version(
        resolved, probe_args=("-I", "-m", module, "--version")
    )


def trusted_validation_executable_version(
    resolved: str, probe_args: tuple[str, ...] = ("--version",)
) -> str:
    """Read ``--version`` through the validation sandbox boundary."""
    from . import worker_workspace as _ww

    Path = _ww.Path
    WorkerWorkspace = _ww.WorkerWorkspace
    WorkspaceError = _ww.WorkspaceError
    _ARGV_WRAPPING_SANDBOX_BACKENDS = _ww._ARGV_WRAPPING_SANDBOX_BACKENDS
    _direct_trusted_version_fact = _ww._direct_trusted_version_fact
    _run_version_probe = _ww._run_version_probe
    sandbox_argv = _ww.sandbox_argv
    sanitized_env = _ww.sanitized_env
    select_sandbox_backend = _ww.select_sandbox_backend
    subprocess = _ww.subprocess
    sys = _ww.sys
    tempfile = _ww.tempfile
    uuid = _ww.uuid
    try:
        executable = Path(resolved).resolve(strict=True)
        running_interpreter = Path(sys.executable).resolve(strict=True)
    except OSError:
        return ""
    # The authoritative shortcut answers for the interpreter itself only. A
    # ``-m <module>`` probe asks about the module, so it must still be measured.
    if executable == running_interpreter and probe_args == ("--version",):
        version = sys.version_info
        return f"Python {version.major}.{version.minor}.{version.micro}"
    try:
        backend = select_sandbox_backend()
    except WorkspaceError:
        return _direct_trusted_version_fact((str(executable), *probe_args))
    if backend not in _ARGV_WRAPPING_SANDBOX_BACKENDS:
        # ``sandbox_argv`` wraps a command by REWRITING its argv, which only
        # bubblewrap and Landlock do. The editor-hosted backend owns no
        # subprocess lane, and the Windows AppContainer backend confines a
        # launched worker through a profile SID and a Job Object rather than an
        # argv prefix -- there is nothing to wrap a ``--version`` read in. Using
        # the wrapped path there returned the empty fact for every installed
        # tool, which is exactly the NF-2026-00010 failure this probe exists to
        # avoid, so a backend with no argv boundary is measured directly.
        return _direct_trusted_version_fact((str(executable), *probe_args))
    executable_roots: tuple[Path, ...] = (executable.parent,)
    python_runtime_identity_root: Path | None = None
    try:
        base_prefix = Path(sys.base_prefix).resolve(strict=True)
        executable.relative_to(base_prefix)
    except (OSError, ValueError):
        pass
    else:
        # Hosted Python installations keep libpython and their standard library
        # beside the interpreter, outside ``bin``.  Publishing only ``bin`` into
        # bubblewrap therefore makes an otherwise valid ``python --version``
        # fail with an empty fact.  The running interpreter's immutable base
        # prefix is already the trusted dependency boundary, so bind that whole
        # prefix read-only while keeping ordinary tools scoped to their parent.
        # CPython distributions may embed an absolute runtime prefix.  Mounting
        # that tree under the generic validation alias is therefore not enough:
        # the binary can still look for libpython/stdlib at the original path.
        # Preserve only this already-verified interpreter prefix at its identity
        # path; ordinary validation tools remain alias-mounted and path-scoped.
        executable_roots = ()
        python_runtime_identity_root = base_prefix
    try:
        with tempfile.TemporaryDirectory(prefix="aiworkhub-version-probe-") as raw:
            root = Path(raw)
            workspace = WorkerWorkspace(
                request_id=f"version-probe-{uuid.uuid4().hex}",
                repo=root,
                path=root / "worktree",
                home=root / "home",
                allowed_writes=(),
                parent_baseline={},
                workspace_baseline={},
            )
            workspace.path.mkdir(mode=0o700)
            # ``sandbox_argv`` always protects a worker's Git authority with a
            # dedicated read-only bind.  A synthetic version-probe workspace
            # has no checkout, so provide the bounded marker that makes the
            # same mount contract valid under bubblewrap as under Landlock.
            (workspace.path / ".git").write_text(
                "gitdir: /nonexistent/aiworkhub-version-probe\n",
                encoding="utf-8",
            )
            workspace.home.mkdir(mode=0o700)
            (workspace.home / "tmp").mkdir(mode=0o700)
            scratch = workspace.path / ".exec-scratch"
            scratch.mkdir(mode=0o700)
            wrapped = sandbox_argv(
                workspace,
                "validation",
                [str(executable), *probe_args],
                backend=backend,
                validation_exec_scratch=scratch,
                validation_executable_roots=executable_roots,
                validation_python_runtime_identity_root=python_runtime_identity_root,
            )
            env = sanitized_env(
                "validation",
                home=workspace.home if backend == "landlock" else None,
                isolated_task_queue_db=False,
                verify_preprovisioned_home=backend == "landlock",
            )
            env["TMPDIR"] = str(scratch)
            env["TMP"] = str(scratch)
            env["TEMP"] = str(scratch)
            result = _run_version_probe(
                wrapped,
                cwd="/",
                env=env,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
    except (OSError, subprocess.SubprocessError, WorkspaceError):
        return ""
    output = (result.stdout or result.stderr).strip().splitlines()
    if result.returncode != 0 or not output:
        return ""
    return output[0][:256]


def _verify_authority_receipt(
    receipt: Mapping[str, Any] | None,
    repo: Path,
    card: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, dict[str, object]]:  # NF-2026-02546: + re-mint evidence
    from . import worker_workspace as _ww

    WorkspaceError = _ww.WorkspaceError
    from . import toolchain_authority  # lazy: kept off the MCP first tools/list path

    try:
        fresh, fact = toolchain_authority.reverify_cache_identity_drift(receipt, repo, card)
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc
    return fresh, ({toolchain_authority.RECEIPT_REFRESH_FACT_KEY: fact} if fact else {})


def _authority_receipt_file_fingerprint(path: Path) -> str:
    from . import toolchain_authority

    return toolchain_authority.bounded_file_fingerprint(path)


def _authority_receipt_fact(
    receipt: Mapping[str, Any] | None, executable: str
) -> Mapping[str, Any] | None:
    from . import worker_workspace as _ww

    Mapping = _ww.Mapping
    Path = _ww.Path
    WorkspaceError = _ww.WorkspaceError
    if not receipt:
        return None
    if receipt.get("schema_id") != "aiworkhub.toolchain_authority.receipt.v1":
        raise WorkspaceError("validation_toolchain_authority_receipt_schema")
    try:
        canonical = str(Path(executable).resolve(strict=True))
    except OSError as exc:
        raise WorkspaceError("validation_toolchain_authority_executable_missing") from exc
    for raw in receipt.get("executables") or ():
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("canonical_path") or "") == canonical:
            return raw
    raise WorkspaceError("validation_toolchain_authority_executable_unreceipted")


def _verify_authority_receipt_executable(
    receipt: Mapping[str, Any] | None, executable: str
) -> Mapping[str, Any] | None:
    from . import worker_workspace as _ww

    Path = _ww.Path
    WorkspaceError = _ww.WorkspaceError
    _authority_receipt_fact = _ww._authority_receipt_fact
    _authority_receipt_file_fingerprint = _ww._authority_receipt_file_fingerprint
    stat = _ww.stat
    fact = _authority_receipt_fact(receipt, executable)
    if fact is None:
        return None
    try:
        path = Path(str(fact["canonical_path"])).resolve(strict=True)
        status = path.stat()
    except (KeyError, OSError) as exc:
        raise WorkspaceError("validation_toolchain_authority_executable_missing") from exc
    try:
        expected = (
            int(fact.get("device")),
            int(fact.get("inode")),
            int(fact.get("size")),
            int(fact.get("mode")),
            int(fact.get("mtime_ns")),
            str(fact.get("fingerprint") or ""),
        )
    except (TypeError, ValueError) as exc:
        raise WorkspaceError("validation_toolchain_authority_receipt_malformed") from exc
    observed = (
        status.st_dev,
        status.st_ino,
        status.st_size,
        stat.S_IMODE(status.st_mode),
        status.st_mtime_ns,
        _authority_receipt_file_fingerprint(path),
    )
    if observed != expected:
        raise WorkspaceError("validation_toolchain_authority_executable_identity_drift")
    return fact
