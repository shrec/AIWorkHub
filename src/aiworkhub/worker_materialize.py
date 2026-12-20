"""Card ``materialize`` globs and ``checkout`` mode for worker trees (NF-2026-02237).

A worker worktree is a sparse checkout of its declared closure.  A card may
widen what is present on disk -- never what it may write:

* ``materialize``: up to ``MAX_MATERIALIZE`` repo-relative globs added to the
  sparse-checkout pattern set (same path rules as ``allowed_writes``: no
  absolute path, no ``..``, no ``.git``).  The repo may add a default list
  under ``worker_materialize`` in ``.aiworkhub/config/project.json``.
* ``checkout``: ``"sparse"`` (default) or ``"full"`` (the whole ``HEAD`` tree).
  A card that states no ``checkout`` gets the repo default: the project
  config's ``worker_checkout`` when set, else ``"full"`` in a Dart/Flutter
  repository (``pubspec.yaml`` at the root, NF-2026-02251) or a non-Python
  build repository (NF-2026-02553), else ``"sparse"``.

Writes stay limited by ``allowed_writes``: materialized files are tracked
paths outside it, so the existing scope gate still rejects a change to them.
The card's ``forbidden`` paths never shape any tree (NF-2026-01119): they only
mean "the worker may not write here", which that same scope gate enforces.
Read exclusion is ``deny_read``'s job, not this module's.

A card that uses neither option, in a repo without a default list, produces
exactly the sparse pattern list it produced before this module existed.  This
module is the one owner of that rule for the worker tree, the validation tree
and the reviewer reproduction tree.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .dart_project import is_dart_project

MAX_MATERIALIZE = 64
MAX_PATTERN_CHARS = 512
CHECKOUT_MODES = ("sparse", "full")
DEFAULT_CHECKOUT = "sparse"
PROJECT_CONFIG_RELATIVE = (".aiworkhub", "config", "project.json")
PROJECT_CONFIG_KEY = "worker_materialize"
PROJECT_CHECKOUT_KEY = "worker_checkout"  # NF-2026-02553
# Root manifests whose quality gate needs the whole tree (NF-2026-02553) ...
NON_PYTHON_BUILD_MANIFESTS = (
    "CMakeLists.txt", "CMakePresets.json", "meson.build", "Cargo.toml", "go.mod",
    "pom.xml", "build.gradle", "build.gradle.kts", "package.json",
)
# ... unless a Python manifest says the sparse import closure applies.
PYTHON_BUILD_MANIFESTS = ("pyproject.toml", "setup.py", "setup.cfg")
MAX_PROJECT_CONFIG_BYTES = 1024 * 1024
EMPTY_SPARSE_PATTERN = "/__AIWORKHUB_EMPTY_SPARSE_WORKTREE__"
_DETAIL_CHARS = 240
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

RunGit = Callable[..., Any]
Failure = Callable[[str], BaseException]


class CardCheckoutError(ValueError):
    """A refused ``materialize``/``checkout`` value, with a stable reason code.

    ``str(exc)`` is ``<field>_invalid:<reason>:<detail>`` so task_create can
    return it verbatim as a typed lifecycle error.
    """

    def __init__(self, field: str, reason: str, detail: object = "") -> None:
        self.field = field
        self.reason = reason
        self.detail = str(detail)[:_DETAIL_CHARS]
        super().__init__(f"{field}_invalid:{reason}:{self.detail}")


def _check_glob(field: str, item: Any) -> str:
    if not isinstance(item, str):
        raise CardCheckoutError(field, "not_a_string", type(item).__name__)
    value = item.strip()
    if not value:
        raise CardCheckoutError(field, "empty")
    if len(value) > MAX_PATTERN_CHARS:
        raise CardCheckoutError(field, "too_long", f"{len(value)}>{MAX_PATTERN_CHARS}")
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        raise CardCheckoutError(field, "control_character", value.encode("unicode_escape"))
    if "\\" in value:
        raise CardCheckoutError(field, "backslash", value)
    if value.startswith("!"):
        raise CardCheckoutError(field, "negation", value)
    if value.startswith("/") or _DRIVE_RE.match(value):
        raise CardCheckoutError(field, "absolute", value)
    parts = value.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CardCheckoutError(field, "dot_or_empty_component", value)
    if any(part.casefold() == ".git" for part in parts):
        raise CardCheckoutError(field, "git_metadata", value)
    return value.rstrip("/")


def validate_materialize(raw: Any, *, field: str = "materialize") -> list[str]:
    """Normalized, order-preserving deduplicated globs; ``None`` is ``[]``."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise CardCheckoutError(field, "not_a_list", type(raw).__name__)
    if len(raw) > MAX_MATERIALIZE:
        raise CardCheckoutError(field, "too_many", f"{len(raw)}>{MAX_MATERIALIZE}")
    return list(dict.fromkeys(_check_glob(field, item) for item in raw))


def validate_checkout(raw: Any, *, field: str = "checkout") -> str:
    """``"sparse"`` or ``"full"``; ``None``/empty is the sparse default."""
    if raw is None or raw == "":
        return DEFAULT_CHECKOUT
    if not isinstance(raw, str) or raw.strip().lower() not in CHECKOUT_MODES:
        raise CardCheckoutError(field, "unknown_value", raw)
    return raw.strip().lower()


class ExplicitCheckout(str):
    """A ``checkout`` value the card stated, distinct from the absent default.

    In a Dart/Flutter repository the absent default resolves to ``"full"``
    (NF-2026-02251), so an explicit ``"sparse"`` is no longer the same card as
    no value and must be persisted.  Compares equal to the plain string.
    """

    __slots__ = ()


def validate_card_checkout(materialize: Any, checkout: Any) -> tuple[list[str], str]:
    """The task_create validator for both fields.

    A stated checkout comes back as :class:`ExplicitCheckout`.
    """
    globs = validate_materialize(materialize)
    value = validate_checkout(checkout)
    if checkout is None or checkout == "":
        return globs, value
    return globs, ExplicitCheckout(value)


def card_checkout_fields(materialize: Sequence[str], checkout: str) -> dict[str, Any]:
    """Card keys to persist: only non-default or explicitly stated values."""
    fields: dict[str, Any] = {}
    if materialize:
        fields["materialize"] = list(materialize)
    if checkout != DEFAULT_CHECKOUT or isinstance(checkout, ExplicitCheckout):
        fields["checkout"] = str(checkout)
    return fields


def _project_config(repo: str | os.PathLike[str], field: str) -> dict[str, Any]:
    """The repo's ``project.json`` object; absent is ``{}``.

    An unreadable, oversized or malformed config refuses (fail closed) with a
    :class:`CardCheckoutError` naming ``field``.
    """
    config = Path(repo).joinpath(*PROJECT_CONFIG_RELATIVE)
    if not config.exists():
        return {}
    if config.is_symlink() or not config.is_file():
        raise CardCheckoutError(field, "config_not_regular", config.name)
    try:
        with config.open("rb") as handle:
            payload = handle.read(MAX_PROJECT_CONFIG_BYTES + 1)
    except OSError as exc:
        raise CardCheckoutError(field, "config_unreadable", type(exc).__name__) from exc
    if len(payload) > MAX_PROJECT_CONFIG_BYTES:
        raise CardCheckoutError(field, "config_too_large", len(payload))
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CardCheckoutError(field, "config_invalid_json", type(exc).__name__) from exc
    if not isinstance(data, dict):
        raise CardCheckoutError(field, "config_not_an_object", type(data).__name__)
    return data


def repo_default_materialize(repo: str | os.PathLike[str]) -> list[str]:
    """``worker_materialize`` from the repo's project config; absent is ``[]``.

    An unreadable, oversized or malformed config refuses (fail closed): an
    unknown default must not silently become "nothing extra".
    """
    field = PROJECT_CONFIG_KEY
    return validate_materialize(_project_config(repo, field).get(field), field=field)


def repo_default_checkout(repo: str | os.PathLike[str]) -> str:
    """The checkout a card that states none gets in ``repo``.

    ``worker_checkout`` in the project config wins (NF-2026-02553); present, it
    must be ``"sparse"`` or ``"full"`` -- anything else, ``""`` and ``null``
    included, refuses (never silently sparse).  Else ``"full"`` for a
    Dart/Flutter project (``pubspec.yaml``, NF-2026-02251) or for a repo whose
    root holds a non-Python build manifest (CMake, Meson, Cargo, Go, Maven,
    Gradle, npm) and no Python manifest: the sparse closure is Python-import
    driven and leaves those quality gates without their build files.  Every
    other repository keeps the sparse default.  An unreadable root refuses.
    """
    field = PROJECT_CHECKOUT_KEY
    config = _project_config(repo, field)
    if field in config:
        configured = config[field]
        if configured is None or configured == "":
            raise CardCheckoutError(field, "unknown_value", configured)
        return validate_checkout(configured, field=field)
    try:
        if is_dart_project(repo):
            return "full"
        root = Path(repo)
        if any(root.joinpath(name).is_file() for name in PYTHON_BUILD_MANIFESTS):
            return DEFAULT_CHECKOUT
        build = any(root.joinpath(name).is_file() for name in NON_PYTHON_BUILD_MANIFESTS)
    except OSError as exc:
        raise CardCheckoutError("checkout", "repo_probe_failed", type(exc).__name__) from exc
    return "full" if build else DEFAULT_CHECKOUT


def checkout_create_warnings(checkout: Any, root: Path) -> list[dict[str, Any]]:
    """Card-create advisory rows for the validated ``checkout`` (NF-2026-02553).

    Non-blocking: a card that explicitly states ``"sparse"`` in a repo whose
    default resolves to ``"full"`` (Dart or non-Python build repo) likely
    starves its quality gate of the build files it needs.  Never raises: the
    card is already committed, so an unreadable or malformed repo default is
    reported as ``checkout_advisory_unavailable`` instead.
    """
    if not (isinstance(checkout, ExplicitCheckout) and checkout == "sparse"):
        return []
    try:
        default = repo_default_checkout(root)
    except CardCheckoutError as exc:
        return [{"code": "checkout_advisory_unavailable", "field": exc.field, "error": str(exc)}]
    if default != "full":
        return []
    return [{
        "code": "checkout_sparse_on_non_python_build_repo",
        "field": "checkout",
        "stated": "sparse",
        "repo_default": "full",
    }]


@dataclass(frozen=True)
class CheckoutPolicy:
    """The resolved materialize/checkout rule for one card.

    ``forbidden`` is deliberately not part of it: it restricts writes only
    (NF-2026-01119) and never shapes the worker or validation tree.
    """

    materialize: tuple[str, ...] = ()
    checkout: str = DEFAULT_CHECKOUT
    # Where ``finish`` reads the artifact manifest; not part of the card's rule.
    repo: str | os.PathLike[str] | None = field(default=None, compare=False, repr=False)

    @property
    def opted_in(self) -> bool:
        return bool(self.materialize) or self.checkout == "full"

    def sparse_patterns(self, base: Sequence[str]) -> list[str]:
        """The sparse-checkout pattern list for ``base`` exact/allowed patterns.

        Not opted in: ``base`` unchanged (or the empty sentinel) -- the
        byte-identical pre-NF-2026-02237 list.  Opted in: ``/*`` for a full
        checkout, else ``base`` plus the materialize globs.  No negatives.
        """
        if not self.opted_in:
            return list(base) or [EMPTY_SPARSE_PATTERN]
        if self.checkout == "full":
            return ["/*"]
        positives = sorted(set(base) | {f"/{glob}" for glob in self.materialize})
        return positives or [EMPTY_SPARSE_PATTERN]

    def remove_forbidden(self, path: Path, *, failure: Failure) -> list[str]:
        """Remove nothing: ``forbidden`` only restricts writes (NF-2026-01119).

        Kept, inert, for its remaining caller (the snapshot candidate tree).
        Writes under a forbidden path are refused by the write-scope check and
        read exclusion is ``deny_read``'s job, so no tree is ever pruned here.
        """
        del path, failure
        return []

    def expand_full_tree(
        self, path: Path, *, run: RunGit, timeout: float, failure: Failure
    ) -> None:
        """Materialize the whole ``HEAD`` tree: ``git sparse-checkout disable``.

        ``failure(detail)`` builds the caller's own error; ``detail`` is the
        stderr tail of the failing Git step.
        """
        result = run(
            ["git", "sparse-checkout", "disable"],
            cwd=path, timeout=timeout, phase="workspace_provision",
        )
        if result.returncode != 0:
            raise failure(str(result.stderr or "")[-500:])

    def finish(self, path: Path, *, run: RunGit, timeout: float, failure: Failure) -> None:
        """Post-sparse step: full expansion when asked, then the artifact mounts."""
        if self.checkout == "full":
            self.expand_full_tree(path, run=run, timeout=timeout, failure=failure)
        if self.repo is not None:
            mount_artifacts(path, self.repo, run=run, timeout=timeout, failure=failure)


def checkout_policy(
    card: Mapping[str, Any],
    repo: str | os.PathLike[str],
    *,
    error: Callable[[str], BaseException] | None = None,
) -> CheckoutPolicy:
    """Re-validate the card fields (fail closed) and merge the repo default.

    ``error`` converts a :class:`CardCheckoutError` into the caller's own
    error type; omitted, the ``CardCheckoutError`` propagates.
    """
    try:
        card_globs, stated = validate_card_checkout(
            card.get("materialize"), card.get("checkout")
        )
        # The materialize default first: a malformed project config keeps the
        # worker_materialize refusal it always produced.
        globs = tuple(dict.fromkeys([*repo_default_materialize(repo), *card_globs]))
        checkout = (
            str(stated) if isinstance(stated, ExplicitCheckout) else repo_default_checkout(repo)
        )
        if len(globs) > 2 * MAX_MATERIALIZE:
            raise CardCheckoutError("materialize", "too_many", len(globs))
        if not globs and checkout == DEFAULT_CHECKOUT:
            return CheckoutPolicy(repo=repo)  # neither option in effect: the legacy rule
        return CheckoutPolicy(globs, checkout, repo)
    except CardCheckoutError as exc:
        if error is None:
            raise
        raise error(str(exc)) from exc


def assert_git_toplevel(
    repo: Path,
    run: Callable[..., Any],
    *,
    error: Callable[[str], BaseException],
) -> None:
    """Refuse ``repo`` unless git itself reports it as its own toplevel.

    NF-2026-02428: a directory without a valid ``.git`` (none at all, or an
    empty/invalid ``.git`` directory git skips) makes discovery climb into an
    enclosing repository, so a worktree would be registered there.  A linked
    worktree or submodule (``.git`` file) is its own toplevel and passes.
    ``run`` is the caller's git runner, so its scrubbed environment (keeping
    ``GIT_CEILING_DIRECTORIES``) applies; ``repo`` must already be resolved.
    """
    result = run(["git", "rev-parse", "--show-toplevel"], cwd=repo)
    top = str(result.stdout or "").strip()
    if result.returncode != 0 or not top:
        raise error("repo_not_git_toplevel")
    if os.path.normcase(str(Path(top).resolve())) != os.path.normcase(str(repo)):
        raise error("repo_not_git_toplevel")


def expand_full_tree(
    path: Path,
    card: Mapping[str, Any],
    repo: str | os.PathLike[str],
    *,
    run: RunGit,
    timeout: float,
    failure: Failure,
) -> None:
    """Full-tree expansion for the validation and reproduction trees."""
    policy = checkout_policy(card, repo, error=failure)
    policy.expand_full_tree(path, run=run, timeout=timeout, failure=failure)
    mount_artifacts(path, repo, run=run, timeout=timeout, failure=failure)


def mount_artifacts(
    path: Path,
    repo: str | os.PathLike[str],
    *,
    run: RunGit,
    timeout: float,
    failure: Failure,
) -> None:
    """Mount the repo's artifact manifest read-only into ``path`` (NF-2026-02906).

    The manifest and the blobs come from the canonical ``repo``: a sparse tree
    does not hold the manifest.  The mounted digests go to the tree's receipt
    (``artifact_store.receipt_path``).  No manifest entry means no Git call, no
    mount and no receipt.  Any defect refuses through ``failure``.
    """
    from . import artifact_store, worker_workspace  # function-local: no import cycle

    try:
        entries = artifact_store.load_manifest(repo)
        if not entries:
            return
        mounts = artifact_store.mount(
            repo, path, entries, run=run, timeout=timeout,
            progress=worker_workspace._note_materialization_progress,
        )
        artifact_store.write_receipt(repo, path, mounts)
    except artifact_store.ArtifactStoreError as exc:
        raise failure(str(exc)) from exc


def card_materialize_globs(card: Mapping[str, Any]) -> list[str]:
    """NF-2026-02763: the card's OWN validated materialize globs.

    Never the repository default list.  The seed overlay and the launch
    request's audit record both read this one value, so the audit names
    exactly the globs whose live files seeded the worktree.
    """
    return list(validate_card_checkout(card.get("materialize"), card.get("checkout"))[0])


def materialize_overlay_seedable(source_root: Path, relative: str) -> bool:
    """Whether one expanded materialize path may be seeded from the live tree.

    Refuses bulk/secret trees (dependency/cache dirs, virtualenvs, runtime
    state, scratch, ``.env`` paths) and anything that is not a regular file
    reached through real directories inside ``source_root``: a symlink at any
    component, or a path whose resolution leaves the repository, seeds nothing.
    The denylist compares case-folded names, so ``.ENV`` or ``Node_Modules``
    on a case-insensitive filesystem is refused too.  An unreadable path fails
    closed with ``WorkspaceError``, never skipped.
    """
    from . import worker_workspace as _ww  # function-local: no import cycle

    parts = PurePosixPath(relative.replace("\\", "/")).parts
    folded = [part.casefold() for part in parts]
    if not folded or any(
        part in _ww._NPM_SUPPORT_EXCLUDED_DIRS
        or part in (".venv", "venv", ".aiworkhub", ".scratch")
        for part in folded
    ):
        return False
    if any(part == ".env" or part.startswith(".env.") for part in folded):
        return False
    try:
        current = source_root
        for part in parts:
            current = current / part
            if current.is_symlink():
                return False
        if not current.is_file():
            return False
        root = source_root.resolve()
        resolved = current.resolve()
        return resolved.is_relative_to(root) and resolved == root.joinpath(*parts)
    except OSError as exc:
        raise _ww.WorkspaceError(f"materialize_seed_unreadable:{relative}") from exc
