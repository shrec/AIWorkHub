"""Card ``materialize`` globs and ``checkout`` mode for worker trees (NF-2026-02237).

A worker worktree is a sparse checkout of its declared closure.  A card may
widen what is present on disk -- never what it may write:

* ``materialize``: up to ``MAX_MATERIALIZE`` repo-relative globs added to the
  sparse-checkout pattern set (same path rules as ``allowed_writes``: no
  absolute path, no ``..``, no ``.git``).  The repo may add a default list
  under ``worker_materialize`` in ``.aiworkhub/config/project.json``.
* ``checkout``: ``"sparse"`` (default) or ``"full"`` (the whole ``HEAD`` tree).
  A card that states no ``checkout`` in a Dart/Flutter repository
  (``pubspec.yaml`` at the root) gets ``"full"`` (NF-2026-02251).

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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .dart_project import is_dart_project

MAX_MATERIALIZE = 64
MAX_PATTERN_CHARS = 512
CHECKOUT_MODES = ("sparse", "full")
DEFAULT_CHECKOUT = "sparse"
PROJECT_CONFIG_RELATIVE = (".aiworkhub", "config", "project.json")
PROJECT_CONFIG_KEY = "worker_materialize"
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


def validate_checkout(raw: Any) -> str:
    """``"sparse"`` or ``"full"``; ``None``/empty is the sparse default."""
    if raw is None or raw == "":
        return DEFAULT_CHECKOUT
    if not isinstance(raw, str) or raw.strip().lower() not in CHECKOUT_MODES:
        raise CardCheckoutError("checkout", "unknown_value", raw)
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


def repo_default_materialize(repo: str | os.PathLike[str]) -> list[str]:
    """``worker_materialize`` from the repo's project config; absent is ``[]``.

    An unreadable, oversized or malformed config refuses (fail closed): an
    unknown default must not silently become "nothing extra".
    """
    config = Path(repo).joinpath(*PROJECT_CONFIG_RELATIVE)
    field = PROJECT_CONFIG_KEY
    if not config.exists():
        return []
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
    return validate_materialize(data.get(field), field=field)


def repo_default_checkout(repo: str | os.PathLike[str]) -> str:
    """The checkout a card that states none gets in ``repo`` (NF-2026-02251).

    ``"full"`` for a Dart/Flutter project (``pubspec.yaml`` at the root): the
    sparse closure is Python-import driven and leaves ``flutter analyze``
    without ``lib/``, ``test/``, ``pubspec.*`` or the package config.  Every
    other repository keeps the sparse default.  An unreadable root refuses.
    """
    try:
        dart = is_dart_project(repo)
    except OSError as exc:
        raise CardCheckoutError("checkout", "repo_probe_failed", type(exc).__name__) from exc
    return "full" if dart else DEFAULT_CHECKOUT


@dataclass(frozen=True)
class CheckoutPolicy:
    """The resolved materialize/checkout rule for one card.

    ``forbidden`` is deliberately not part of it: it restricts writes only
    (NF-2026-01119) and never shapes the worker or validation tree.
    """

    materialize: tuple[str, ...] = ()
    checkout: str = DEFAULT_CHECKOUT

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
        """Post-sparse step of worker provisioning: full expansion when asked."""
        if self.checkout == "full":
            self.expand_full_tree(path, run=run, timeout=timeout, failure=failure)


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
        checkout = (
            str(stated) if isinstance(stated, ExplicitCheckout) else repo_default_checkout(repo)
        )
        globs = tuple(dict.fromkeys([*repo_default_materialize(repo), *card_globs]))
        if len(globs) > 2 * MAX_MATERIALIZE:
            raise CardCheckoutError("materialize", "too_many", len(globs))
        if not globs and checkout == DEFAULT_CHECKOUT:
            return CheckoutPolicy()  # neither option in effect: the legacy rule
        return CheckoutPolicy(globs, checkout)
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
