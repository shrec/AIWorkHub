"""Card ``materialize`` globs and ``checkout`` mode for worker trees (NF-2026-02237).

A worker worktree is the same tree the validation runs in: the whole ``HEAD``
tree unless the repository asks for sparse trees.  A card may narrow it to its
declared closure, or widen a sparse tree -- never what it may write:

* ``materialize``: up to ``MAX_MATERIALIZE`` repo-relative globs added to the
  sparse-checkout pattern set (same path rules as ``allowed_writes``: no
  absolute path, no ``..``, no ``.git``).  The repo may add a default list
  under ``worker_materialize`` in ``.aiworkhub/config/project.json``.
* ``checkout``: ``"sparse"`` (the declared closure only) or ``"full"`` (the
  whole ``HEAD`` tree).  A card that states no ``checkout`` gets the repo
  default: the project config's ``worker_checkout`` when set, else its
  ``validation_checkout``, else ``"full"`` (NF-2026-03159).

Writes stay limited by ``allowed_writes``: materialized files are tracked
paths outside it, so the existing scope gate still rejects a change to them.
The card's ``forbidden`` paths never shape any tree (NF-2026-01119): they only
mean "the worker may not write here", which that same scope gate enforces.
Read exclusion is ``deny_read``'s job, not this module's.

A sparse tree with neither option, in a repo without a default list, is
exactly the sparse pattern list it was before this module existed.  This
module is the one owner of that rule for the worker tree, the validation tree
and the reviewer reproduction tree.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

MAX_MATERIALIZE = 64
MAX_PATTERN_CHARS = 512
CHECKOUT_MODES = ("sparse", "full")
DEFAULT_CHECKOUT = "sparse"
PROJECT_CONFIG_RELATIVE = (".aiworkhub", "config", "project.json")
PROJECT_CONFIG_KEY = "worker_materialize"
PROJECT_CHECKOUT_KEY = "worker_checkout"  # NF-2026-02553
# NF-2026-02952: the validation-class trees' checkout; absent keeps the full tree.
PROJECT_VALIDATION_CHECKOUT_KEY = "validation_checkout"
DEFAULT_VALIDATION_CHECKOUT = "full"
EXPANDED_FULL_KEY = "validation_tree_expanded_full"
EXPANDED_FULL_PREFIX = EXPANDED_FULL_KEY + ":"
MAX_ADDED_PATHS = 4096
MAX_PINNED_BOOTSTRAP_ROUNDS = 16
# Files any closure resolver may probe beside the import graph, at any depth.
PINNED_BOOTSTRAP_NAMES = (
    "__init__.py", "conftest.py", ".gitignore", "pyproject.toml", "setup.cfg", "setup.py",
    "pytest.ini", "tox.ini", "package.json", "tsconfig.json", "CMakeLists.txt",
)
# NF-2026-02988: the import resolver judges an absolute import by probing the
# disk, so a module only the pinned commit has must be visible before it can be
# resolved.  Each bootstrap round therefore also shows the pinned ``.py``/``.pyi``
# files the visible closure NAMES by import (``git ls-tree`` paths, never a
# repo-wide glob: the bootstrap scales with the closure, not the repository).
PINNED_IMPORT_SUFFIXES = (".py", ".pyi")
MAX_PINNED_IMPORT_SOURCE_BYTES = 4 * 1024 * 1024
PINNED_FULL_FALLBACK_REASON = "pinned_closure_unknown"
MAX_PROJECT_CONFIG_BYTES = 1024 * 1024
EMPTY_SPARSE_PATTERN = "/__AIWORKHUB_EMPTY_SPARSE_WORKTREE__"
_DETAIL_CHARS = 240
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# NF-2026-02952: serializes a validation tree's sparse add / full expansion, so two
# rows of one tree never race on its index.lock or expand it twice.
_TREE_STEP_LOCK = threading.Lock()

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

    The absent default resolves to the repo's ``worker_checkout`` or
    ``validation_checkout`` (normally ``"full"``), so an explicit ``"sparse"``
    is not the same card as no value and must be persisted.  Compares equal to
    the plain string.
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
    included, refuses (never silently sparse).  Else the worker tree follows
    ``validation_checkout`` (``"full"`` when absent): a worker's own declared
    rows then run in the same tree the coordinator validates in.
    """
    field = PROJECT_CHECKOUT_KEY
    config = _project_config(repo, field)
    if field in config:
        configured = config[field]
        if configured is None or configured == "":
            raise CardCheckoutError(field, "unknown_value", configured)
        return validate_checkout(configured, field=field)
    return repo_validation_checkout(repo)


def checkout_create_warnings(checkout: Any, root: Path) -> list[dict[str, Any]]:
    """Card-create advisory rows for the validated ``checkout`` (NF-2026-02553).

    Non-blocking: a card that explicitly states ``"sparse"`` in a repo whose
    default resolves to ``"full"`` (every repo that did not ask for sparse
    trees) likely starves its own validation of files it needs.  Never raises:
    the card is already committed, so an unreadable or malformed repo default
    is reported as ``checkout_advisory_unavailable`` instead.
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
        "code": "checkout_sparse_in_full_repo",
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


def repo_validation_checkout(repo: str | os.PathLike[str]) -> str:
    """``validation_checkout`` of the repo's validation-class trees (NF-2026-02952).

    Absent is ``"full"``: every combined, neighbour-base, host-base and
    reproduction tree is the whole ``HEAD`` tree, exactly as before.  Present,
    it must be ``"sparse"`` or ``"full"``; anything else, ``""`` and ``null``
    included, refuses with the ``worker_checkout`` error shape (fail closed).
    """
    field = PROJECT_VALIDATION_CHECKOUT_KEY
    config = _project_config(repo, field)
    if field not in config:
        return DEFAULT_VALIDATION_CHECKOUT
    configured = config[field]
    if configured is None or configured == "":
        raise CardCheckoutError(field, "unknown_value", configured)
    return validate_checkout(configured, field=field)


def _validation_mode(repo: str | os.PathLike[str], failure: Failure) -> str:
    try:
        return repo_validation_checkout(repo)
    except CardCheckoutError as exc:
        raise failure(str(exc)) from exc


def tree_footprint(path: Path) -> dict[str, Any]:
    """Files and bytes on disk under ``path``, its ``.git`` excluded.

    A measurement for the provisioning record, never a gate: an unreadable
    directory records ``None`` counts and names the cause rather than a number
    that would understate the tree.
    """
    top = os.fspath(path)
    files = size = 0
    pending = [top]
    try:
        while pending:
            current = pending.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    if current == top and entry.name == ".git":
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                        continue
                    files += 1
                    size += entry.stat(follow_symlinks=False).st_size
    except OSError as exc:
        return {"files": None, "bytes": None, "footprint_error": type(exc).__name__}
    return {"files": files, "bytes": size}


def _git_step(
    path: Path, argv: list[str], *, run: RunGit, timeout: float, failure: Failure,
    input_text: str | None = None,
) -> Any:
    """One provisioning Git step; a non-zero exit refuses through ``failure``."""
    kwargs: dict[str, Any] = {"cwd": path, "timeout": timeout, "phase": "workspace_provision"}
    if input_text is not None:
        kwargs["input_text"] = input_text
    result = run(argv, **kwargs)
    if result.returncode != 0:
        step = ":".join(argv[1:3])
        raise failure(f"{step}:rc={result.returncode}:{str(result.stderr or '')[-400:]}")
    return result


def _sparse_add(
    path: Path, patterns: Sequence[str], *, run: RunGit, timeout: float, failure: Failure
) -> None:
    """``git sparse-checkout add`` of ``patterns`` (non-cone); none is no Git call."""
    if patterns:
        _git_step(
            path, ["git", "sparse-checkout", "add", "--stdin"], run=run, timeout=timeout,
            failure=failure, input_text="\n".join(patterns) + "\n",
        )


def expand_full_tree(
    path: Path,
    card: Mapping[str, Any],
    repo: str | os.PathLike[str],
    *,
    run: RunGit,
    timeout: float,
    failure: Failure,
) -> dict[str, Any]:
    """The checkout of the validation and reproduction trees (NF-2026-02952).

    ``validation_checkout`` absent or ``"full"``, or a card/repo ``checkout``
    of ``"full"``: ``git sparse-checkout disable``, exactly as before.
    ``"sparse"``: the tree keeps the sparse definition ``create_workspace``
    gave it -- the worker seed closure, which already holds the input closure
    of the declared validations and the applicable quality-gate checks
    (``_declared_workspace_seed_closure`` with its JS/npm/native resolvers) --
    and ``git sparse-checkout add`` puts the materialize globs beside it.
    ``forbidden`` shapes neither (NF-2026-01119).  Returns the tree's
    provisioning record: the mode plus files/bytes on disk.
    """
    policy = checkout_policy(card, repo, error=failure)
    mode = _validation_mode(repo, failure)
    record: dict[str, Any]
    if mode == "full" or policy.checkout == "full":
        policy.expand_full_tree(path, run=run, timeout=timeout, failure=failure)
        record = {"validation_checkout": "full"}
    else:
        globs = list(policy.materialize)
        _sparse_add(
            path, [f"/{glob}" for glob in globs], run=run, timeout=timeout, failure=failure
        )
        record = {"validation_checkout": "sparse", "materialize": globs}
    mount_artifacts(path, repo, run=run, timeout=timeout, failure=failure)
    record.update(tree_footprint(Path(path)))
    return record


def sparse_validation_tree(
    path: Path | None, repo: str | os.PathLike[str], *, run: RunGit, timeout: float,
    failure: Failure,
) -> bool:
    """Whether ``path`` is a validation tree still sparse under ``validation_checkout``.

    ``"full"`` (or absent) answers ``False`` without any Git call.  A tree
    once expanded to full has ``core.sparseCheckout`` off, so it is never
    expanded twice.
    """
    if path is None or _validation_mode(repo, failure) != "sparse" or not Path(path).is_dir():
        return False
    result = run(
        ["git", "config", "--bool", "core.sparseCheckout"],
        cwd=path, timeout=timeout, phase="workspace_provision",
    )
    return result.returncode == 0 and str(result.stdout or "").strip() == "true"


def expand_validation_tree_full(
    path: Path, reason: str, *, run: RunGit, timeout: float, failure: Failure
) -> str:
    """Expand one sparse validation tree to full; the ``validation_tree_expanded_full`` note."""
    _git_step(path, ["git", "sparse-checkout", "disable"], run=run, timeout=timeout, failure=failure)
    return EXPANDED_FULL_PREFIX + str(reason)[:_DETAIL_CHARS]


def add_validation_closure(
    path: Path,
    repo: str | os.PathLike[str],
    test_files: Sequence[str],
    *,
    run: RunGit,
    timeout: float,
    failure: Failure,
    record: dict[str, Any] | None = None,
) -> list[str]:
    """Add tests chosen after provisioning (file + import closure) to a sparse tree.

    No-op unless :func:`sparse_validation_tree`.  The closure is the neighbour
    stage's own (``_test_input_closure``), resolved in the tree and in the
    canonical ``repo``; a test whose closure is unknown in both, or a set over
    ``MAX_ADDED_PATHS``, expands the tree to full instead (never "nothing to
    add").  Returns the paths added.
    """
    tree = Path(path)
    files = sorted({
        relative for name in test_files
        if (relative := _tree_relative(tree, str(name).split("::", 1)[0])) is not None
    })
    if not files or not sparse_validation_tree(
        path, repo, run=run, timeout=timeout, failure=failure
    ):
        return []
    from .accept_neighbour_tests import _test_input_closure  # function-local: no cycle
    from .worker_workspace import _sparse_checkout_pattern

    reason = ""
    wanted: set[str] = set(files)
    for test_file in files:
        resolved = False
        for root in (tree, Path(repo)):
            if not (root / test_file).is_file():
                continue
            try:
                wanted |= _test_input_closure(root, test_file)
            except Exception:  # noqa: BLE001 -- the other root, else the full tree
                continue
            resolved = True
        if not resolved:
            reason = f"closure_unavailable:{test_file}"
            break
    missing = sorted(
        relative for relative in {_tree_relative(tree, entry) for entry in wanted}
        if relative is not None and not (tree / relative).exists()
    )
    if not reason and len(missing) > MAX_ADDED_PATHS:
        reason = f"added_paths_over_limit:{len(missing)}>{MAX_ADDED_PATHS}"
    with _TREE_STEP_LOCK:  # one sparse step per tree at a time (index.lock)
        # A sibling row may have expanded the tree to full meanwhile: no add then.
        if not sparse_validation_tree(tree, repo, run=run, timeout=timeout, failure=failure):
            return []
        if reason:
            note = expand_validation_tree_full(
                tree, reason, run=run, timeout=timeout, failure=failure
            )
            if record is not None:
                record[EXPANDED_FULL_KEY] = note
            return []
        _sparse_add(
            tree, [_sparse_checkout_pattern(relative) for relative in missing],
            run=run, timeout=timeout, failure=failure,
        )
    if record is not None:
        record["validation_tree_added_paths"] = len(missing)
    return missing


def _tree_relative(root: Path, name: str) -> str | None:
    """``name`` as a canonical path relative to ``root``; outside or unsafe is ``None``."""
    text = str(name).strip().replace("\\", "/")
    if not text or "\x00" in text:
        return None
    if text.startswith("/") or _DRIVE_RE.match(text):
        try:
            text = Path(os.path.abspath(text)).relative_to(os.path.abspath(root)).as_posix()
        except ValueError:
            return None
    while text.startswith("./"):
        text = text[2:]
    if any(part in ("", ".", "..") for part in text.split("/")):
        return None
    return text


def _tracked_paths(root: Path, *, run: RunGit, timeout: float) -> frozenset[str]:
    """Every index entry of ``root`` (skip-worktree ones included); unknown is empty."""
    result = run(
        ["git", "ls-files", "-z"], cwd=root, timeout=timeout, phase="workspace_provision"
    )
    if result.returncode != 0:
        return frozenset()
    return frozenset(row for row in str(result.stdout or "").split("\0") if row)


def missing_input_reason(
    path: Path, rows: Sequence[Any], *, run: RunGit, timeout: float
) -> str | None:
    """The first row's missing-input signature naming a tracked path absent from ``path``.

    The signatures are :func:`validation_runner.missing_input_signature`'s.  A
    named path counts only when the index tracks it (exactly, or as a path
    suffix for a module name) and it is not on disk; an unreadable index names
    nothing, so the original verdict stands.
    """
    from .validation_runner import missing_input_signature

    root = Path(path)
    tracked: list[frozenset[str]] = []

    def missing_tracked(name: str) -> bool:
        relative = _tree_relative(root, name)
        if relative is None:
            return False
        if not tracked:
            tracked.append(_tracked_paths(root, run=run, timeout=timeout))
        suffix = "/" + relative
        return any(
            (entry == relative or entry.endswith(suffix)) and not (root / entry).exists()
            for entry in tracked[0]
        )

    for row in rows:
        if isinstance(row, Mapping):
            reason = missing_input_signature(row, missing_tracked=missing_tracked)
            if reason is not None:
                return reason[:_DETAIL_CHARS]
    return None


def _rows_of(value: Any) -> Sequence[Any]:
    """Validation rows of an outcome: a row list, one row mapping, else none."""
    if isinstance(value, Mapping):
        return [value]
    return value if isinstance(value, (list, tuple)) else ()


def rerun_full_on_missing_input(
    path: Path | None,
    repo: str | os.PathLike[str],
    attempt: Callable[[], Any],
    *,
    run: RunGit,
    timeout: float,
    failure: Failure,
    record: dict[str, Any] | None = None,
) -> Any:
    """Run ``attempt``; on a sparse tree's missing-input failure expand once and rerun.

    Only a :func:`sparse_validation_tree` qualifies.  The rows are the returned
    list, or a raised error's ``results``.  A named missing tracked input
    expands the tree to full, records ``validation_tree_expanded_full:<reason>``
    under ``record`` and reruns the same ``attempt``: its outcome, pass or
    fail, is the full-tree outcome.  Anything else returns or raises as is.
    """
    if path is None or not sparse_validation_tree(
        path, repo, run=run, timeout=timeout, failure=failure
    ):
        return attempt()
    tree = Path(path)
    try:
        result = attempt()
    except Exception as exc:
        reason = missing_input_reason(
            tree, _rows_of(getattr(exc, "results", None)), run=run, timeout=timeout
        )
        if reason is None:
            raise
    else:
        reason = missing_input_reason(tree, _rows_of(result), run=run, timeout=timeout)
        if reason is None:
            return result
    with _TREE_STEP_LOCK:  # a sibling row of the same tree may have expanded it already
        if sparse_validation_tree(tree, repo, run=run, timeout=timeout, failure=failure):
            note = expand_validation_tree_full(
                tree, reason, run=run, timeout=timeout, failure=failure
            )
        else:
            note = EXPANDED_FULL_PREFIX + str(reason)[:_DETAIL_CHARS]
    if record is not None:
        record[EXPANDED_FULL_KEY] = note
    return attempt()


def _root_files(path: Path, *, run: RunGit, timeout: float, failure: Failure) -> list[str]:
    """The blobs at the root of ``HEAD`` (never a directory: that would be its whole tree)."""
    listed = _git_step(path, ["git", "ls-tree", "-z", "HEAD"], run=run, timeout=timeout,
                       failure=failure)
    names: list[str] = []
    for row in str(listed.stdout or "").split("\0"):
        meta, _tab, name = row.partition("\t")
        if name and meta.split(" ")[1:2] == ["blob"]:
            names.append(name)
    return names


def _set_sparse(
    path: Path, patterns: Sequence[str], *, run: RunGit, timeout: float, failure: Failure
) -> None:
    """Make ``patterns`` the tree's non-cone sparse set and check it out of ``HEAD``."""
    for argv, text in (
        (["git", "sparse-checkout", "init", "--no-cone"], None),
        (["git", "sparse-checkout", "set", "--no-cone", "--stdin"], "\n".join(patterns) + "\n"),
        (["git", "read-tree", "-mu", "HEAD"], None),
    ):
        _git_step(path, argv, run=run, timeout=timeout, failure=failure, input_text=text)


def _pinned_python_index(
    path: Path, *, run: RunGit, timeout: float, failure: Failure
) -> tuple[frozenset[str], dict[str, list[str]]]:
    """The pinned ``.py``/``.pyi`` paths, and each one under every path suffix it ends in.

    ``src/pkg/mod.py`` is indexed as ``src/pkg/mod.py``, ``pkg/mod.py`` and
    ``mod.py``, so an absolute import is matched against whatever import root
    the resolver may use, without knowing that root.  Read from the object
    database (``git ls-tree``): nothing is checked out.
    """
    listed = _git_step(path, ["git", "ls-tree", "-r", "-z", "--name-only", "HEAD"],
                       run=run, timeout=timeout, failure=failure)
    names = frozenset(
        name for name in str(listed.stdout or "").split("\0")
        if name.endswith(PINNED_IMPORT_SUFFIXES)
    )
    by_tail: dict[str, list[str]] = {}
    for name in sorted(names):
        parts = name.split("/")
        for start in range(len(parts)):
            by_tail.setdefault("/".join(parts[start:]), []).append(name)
    return names, by_tail


def _pinned_import_paths(
    path: Path,
    closure: Sequence[str],
    names: frozenset[str],
    by_tail: Mapping[str, list[str]],
    parsed: set[str],
) -> set[str]:
    """Pinned Python files the visible ``closure`` names by import (visibility only).

    Over-inclusive by design: a path only becomes visible to the resolver,
    which alone decides the closure; a full checkout would have shown it too.
    A file that is unreadable, oversized or not Python syntax adds nothing
    here -- the resolver judges that file on its own.
    """
    import ast

    from .python_import_closure import _import_spec  # the owner of the import vocabulary

    def module_paths(parts: Sequence[str]) -> list[str]:
        stem = "/".join(parts)
        return [f"{stem}{suffix}" for suffix in PINNED_IMPORT_SUFFIXES] + [
            f"{stem}/__init__{suffix}" for suffix in PINNED_IMPORT_SUFFIXES
        ]

    found: set[str] = set()
    for relative in closure:
        if relative in parsed or not relative.endswith(PINNED_IMPORT_SUFFIXES):
            continue
        parsed.add(relative)
        source = path / relative
        try:
            if source.is_symlink() or source.stat().st_size > MAX_PINNED_IMPORT_SOURCE_BYTES:
                continue
            tree = ast.parse(source.read_bytes(), filename=relative)
        except (OSError, SyntaxError, ValueError, RecursionError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            spec = _import_spec(node)
            if spec[0] == "i":
                dotted = [str(name).split(".") for name in spec[1]]
                base: PurePosixPath | None = None
            else:
                module = str(spec[1]).split(".") if spec[1] else []
                leaves = [str(name) for name in spec[3] if name != "*"]
                dotted = [module + [leaf] for leaf in leaves] + ([module] if module else [])
                base = None
                if int(spec[2]) > 0:
                    base = PurePosixPath(relative).parent
                    for _up in range(int(spec[2]) - 1):
                        base = base.parent
            for parts in dotted:
                for end in range(1, len(parts) + 1):
                    for tail in module_paths(parts[:end]):
                        if base is None:
                            found.update(by_tail.get(tail, ()))
                        else:
                            exact = (base / tail).as_posix()
                            if exact in names:
                                found.add(exact)
    return found


def pinned_seed_closure(
    path: Path,
    repo: Path,
    card: Mapping[str, Any],
    allowed: tuple[str, ...],
    *,
    resolve: Callable[[Path, Mapping[str, Any], tuple[str, ...]], Any],
    pattern: Callable[[str], str],
    run: RunGit,
    timeout: float,
    failure: Failure,
    full_fallback: list[str] | None = None,
) -> Any:
    """A pinned commit's declared closure without its full checkout (NF-2026-02952).

    ``path`` is a ``--no-checkout`` worktree at the pinned commit.  The
    resolvers read bytes, so a bootstrap sparse set is checked out first: the
    root blobs, ``.aiworkhub/config/``, the allowed patterns, every
    ``PINNED_BOOTSTRAP_NAMES`` file at any depth and the live closure as a
    guess.  The closure is then resolved from the pinned bytes on disk; each
    round adds it, plus the pinned Python files it names by import
    (NF-2026-02988: a module only the pinned commit has becomes visible, so
    the next round resolves it), until a round adds nothing.  JS requires and
    quoted includes get no such name widening: a pinned-only target they reach
    is visible only through the live guess or a card-named input, and a
    resolver refusal over it takes the full fallback below.  The visible set
    only decides what a resolver can see: the returned ``resolve`` result comes
    from pinned bytes alone, and the caller's final sparse set prunes
    everything else.

    An unknown closure -- a resolver refusal on the bootstrap view, or no fixed
    point within ``MAX_PINNED_BOOTSTRAP_ROUNDS`` -- fails closed.  Given a
    ``full_fallback`` list, the tree is expanded to the full pinned commit, the
    ``validation_tree_expanded_full:`` note is appended to it, and the closure is
    resolved again from the full tree (a refusal there stands); the caller must
    then keep the tree full.  Without the list the refusal propagates.
    """
    try:
        guess = list(resolve(repo, card, allowed)[2])
    except Exception:  # noqa: BLE001 -- a visibility guess only; the pinned bytes decide
        guess = []
    current = {pattern(relative) for relative in (*guess, *_root_files(
        path, run=run, timeout=timeout, failure=failure))}
    current |= set(PINNED_BOOTSTRAP_NAMES)
    current |= {"/.aiworkhub/config/"} | {f"/{relative}" for relative in allowed}
    # Card-named inputs as raw non-cone patterns, so a glob or directory one sees
    # every pinned file a full checkout would have shown it.
    from .worker_workspace import _READ_FIRST_RANGE  # function-local: no import cycle

    named = [
        *(_READ_FIRST_RANGE.sub("", str(entry)) for entry in card.get("read_first") or []),
        *(card.get("immutable_inputs") or []),
        *(card.get("materialize") or []),
    ]
    for entry in named:
        try:
            current.add("/" + _check_glob("bootstrap", entry))
        except CardCheckoutError:
            continue  # unsafe as a pattern: the pinned resolution still judges it
    python_names, python_tails = _pinned_python_index(
        path, run=run, timeout=timeout, failure=failure
    )
    parsed: set[str] = set()
    from .closure_probe_scope import CLOSURE_PROBE_SCOPE  # the owner of shared probe memos

    def resolve_fresh() -> Any:
        # Each round changes the tree, so a shared preflight scope's memos (a
        # miss recorded before this round's checkout) must never replay here.
        token = CLOSURE_PROBE_SCOPE.set(None)
        try:
            return resolve(path, card, allowed)
        finally:
            CLOSURE_PROBE_SCOPE.reset(token)

    cause = f"pinned_closure_not_converged:{MAX_PINNED_BOOTSTRAP_ROUNDS}"
    for _round in range(MAX_PINNED_BOOTSTRAP_ROUNDS):
        _set_sparse(path, sorted(current), run=run, timeout=timeout, failure=failure)
        try:
            resolved = resolve_fresh()
        except Exception as exc:
            if full_fallback is None:
                raise
            cause = f"resolve_refused:{type(exc).__name__}:{str(exc)[:_DETAIL_CHARS]}"
            break
        closure = list(resolved[2])
        imported = _pinned_import_paths(path, closure, python_names, python_tails, parsed)
        wanted = {pattern(relative) for relative in (*closure, *imported)} - current
        if not wanted:
            return resolved
        current |= wanted
    if full_fallback is None:
        raise failure(cause)
    full_fallback.append(expand_validation_tree_full(
        path, f"{PINNED_FULL_FALLBACK_REASON}:{cause}", run=run, timeout=timeout,
        failure=failure,
    ))
    return resolve_fresh()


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


_GLOB_CHARS = "*?["
MATERIALIZE_UNSEEDED_MAX = 20  # NF-2026-03252: entries named in one creation reply
MATERIALIZE_UNSEEDED_TEXT_MAX = 240
_UNSEEDED_TRACKED_PROBE_MAX = 200  # matched paths handed to one ``git ls-files``
_IGNORE_PROBE_NAME = ".aiworkhub-ignore-probe"  # child path asked to judge a directory


def materialize_scratch_prefix(glob: str) -> str | None:
    """The ``.scratch/<dir>`` prefix a card glob explicitly names, else ``None``.

    NF-2026-03252: a path under ``.scratch/`` is seedable only when the card's
    OWN materialize glob starts with the literal component ``.scratch`` followed
    by at least one more literal (non-glob) component.  ``**``, ``**/*.txt``,
    ``.scratch/**`` and ``.scratch/*/x`` name no scratch directory, so they never
    seed one; a ``..`` anywhere in the glob disqualifies it.
    """
    parts = glob.replace("\\", "/").split("/")
    while parts and parts[0] == ".":
        parts.pop(0)
    if len(parts) < 2 or parts[0].casefold() != ".scratch" or ".." in parts:
        return None
    second = parts[1]
    if not second or second == "." or any(ch in second for ch in _GLOB_CHARS):
        return None
    return f".scratch/{second}"


def materialize_expansion_glob(source_root: Path, glob: str) -> str:
    """The glob handed to the expander: a literal directory seeds its whole tree."""
    if not any(ch in glob for ch in _GLOB_CHARS) and (source_root / glob).is_dir():
        return f"{glob}/**"
    return glob


def materialize_scratch_owned_rows(source_root: Path, globs: Sequence[str]) -> frozenset[str]:
    """Expanded paths produced by a card glob that explicitly names ``.scratch/<dir>``.

    Each qualifying glob expands on its own, so the walk starts at its literal
    ``.scratch/<dir>`` prefix and never covers the whole repository.
    """
    from . import worker_workspace as _ww  # function-local: no import cycle

    rows: set[str] = set()
    for glob in globs:
        if materialize_scratch_prefix(glob) is not None:
            rows.update(
                _ww._expand_declared(source_root, [materialize_expansion_glob(source_root, glob)])
            )
    return frozenset(rows)


def _materialize_literal_prefix(glob: str) -> str:
    """The leading literal path of a card entry: everything before its first glob component."""
    parts: list[str] = []
    for part in glob.replace("\\", "/").split("/"):
        if any(ch in part for ch in _GLOB_CHARS):
            break
        if part not in ("", "."):
            parts.append(part)
    return "" if ".." in parts else "/".join(parts)


def _ignore_dir_scope(
    source_root: Path, directory: str, cache: dict[str, tuple[str, bool]]
) -> tuple[str, bool]:
    """(nearest enclosing repository directory, lies beyond a symlink) of a relative directory.

    The owner is ``""`` for the source repository itself, else the nearest
    directory at or above ``directory`` (below the source root) that holds a
    ``.git`` (a file for a submodule).  ``git check-ignore`` refuses a path
    inside a submodule or beyond a symlink with exit 128, so neither is asked
    of the outer repository.
    """
    if not directory:
        return "", False
    known = cache.get(directory)
    if known is None:
        owner, beyond = _ignore_dir_scope(source_root, directory.rpartition("/")[0], cache)
        current = source_root / directory
        known = (
            directory if os.path.lexists(current / ".git") else owner,
            beyond or current.is_symlink(),
        )
        cache[directory] = known
    return known


def _ignore_chain(
    source_root: Path, path: str, cache: dict[str, tuple[str, bool]]
) -> list[tuple[str, str]] | None:
    """The (repository, path relative to it) questions that decide whether ``path`` is ignored.

    A path inside a nested repository is asked of that repository, and the
    nested repository's own directory of the repository above it, up to the
    source root.  ``None`` when the path lies beyond a symlink.
    """
    chain: list[tuple[str, str]] = []
    while True:
        owner, beyond = _ignore_dir_scope(source_root, path.rpartition("/")[0], cache)
        if beyond:
            return None
        chain.append((owner, path[len(owner) + 1 :] if owner else path))
        if not owner:
            return chain
        path = owner


def _git_check_ignore(source_root: Path, repo_dir: str, relatives: Sequence[str]) -> set[str]:
    """One ``git check-ignore`` of ``relatives`` in one repository; exit 0 and 1 are answers."""
    import subprocess  # function-local: only a card with materialize entries spawns git

    from . import worker_workspace as _ww  # function-local: no import cycle

    payload = b"\0".join(item.encode("utf-8", "surrogateescape") for item in relatives) + b"\0"
    try:
        done = subprocess.run(
            ["git", "check-ignore", "-z", "--stdin"],
            cwd=source_root / repo_dir if repo_dir else source_root,
            input=payload,
            capture_output=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _ww.WorkspaceError(f"materialize_ignore_unknown:{exc}") from exc
    if done.returncode not in (0, 1):
        detail = done.stderr.decode("utf-8", "replace").strip()[:200]
        raise _ww.WorkspaceError(
            f"materialize_ignore_unknown:{repo_dir or '.'}:exit {done.returncode}:{detail}"
        )
    return {
        item.decode("utf-8", "surrogateescape") for item in done.stdout.split(b"\0") if item
    }


def materialize_ignore_filter(
    source_root: Path,
    globs: Sequence[str],
    rows: Sequence[str],
    *,
    name_dirs: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Split expanded materialize ``rows`` into (seeded, git-ignored and left out) (NF-2026-03382).

    A git-ignored file (untracked AND ignored; a tracked file never is) is
    seeded only when a card entry itself names an ignored place: the entry's
    literal path before its first glob component (all of it for an entry
    without a glob character) is ignored or lies inside an ignored directory,
    e.g. ``build/generated/**`` or the exact file ``srv/data/token``.  An entry
    such as ``configs/**`` that merely covers an ignored file seeds it not.
    Untracked files that are not ignored are seeded.  The second result maps
    each left-out row to the name the advisory shows: its topmost ignored
    directory with ``name_dirs`` (their ancestors join the same query), else
    the row.

    Git is asked once per repository (``git check-ignore -z --stdin``), never
    per file, and not at all for no rows or a source root that is no git
    repository (then every row is seeded).  A git failure inside a repository
    raises ``WorkspaceError`` ``materialize_ignore_unknown:<detail>``.
    """
    from . import worker_workspace as _ww  # function-local: no import cycle

    if not rows or not os.path.lexists(source_root / ".git"):
        return list(rows), {}
    prefixes = {glob: _materialize_literal_prefix(glob) for glob in globs}
    # ``git check-ignore`` treats a directory that holds a tracked file as
    # known to the index and says nothing about it, so a directory is asked
    # through a child path that no index holds: it is ignored exactly when the
    # directory (or something above it) is.
    probe = f"/{_IGNORE_PROBE_NAME}"
    wanted: dict[str, None] = dict.fromkeys(rows)
    for prefix in prefixes.values():
        if prefix:
            wanted[prefix] = wanted[prefix + probe] = None
    if name_dirs:
        for row in rows:
            parent = row.rpartition("/")[0]
            while parent:
                wanted.setdefault(parent + probe)
                parent = parent.rpartition("/")[0]
    cache: dict[str, tuple[str, bool]] = {}
    chains: dict[str, list[tuple[str, str]]] = {}
    queries: dict[str, dict[str, None]] = {}
    for path in wanted:
        chain = None if ".git" in path.split("/") else _ignore_chain(source_root, path, cache)
        if chain is not None:
            chains[path] = chain
            for owner, relative in chain:
                queries.setdefault(owner, {})[relative] = None
    # Sequential on purpose: one process per repository, nearly always only the
    # source repository itself; a nested repository is rare and its answer
    # needs no other.
    answers = {
        owner: _git_check_ignore(source_root, owner, list(relatives))
        for owner, relatives in queries.items()
    }

    def ignored(path: str) -> bool:
        return any(rel in answers[owner] for owner, rel in chains.get(path, ()))

    ignored_rows = [row for row in rows if ignored(row)]
    if not ignored_rows:
        return list(rows), {}
    allowed: set[str] = set()
    for glob, prefix in prefixes.items():
        if prefix and (ignored(prefix) or ignored(prefix + probe)):
            allowed.update(
                _ww._expand_declared(source_root, [materialize_expansion_glob(source_root, glob)])
            )
    left_out: dict[str, str] = {}
    for row in ignored_rows:
        if row in allowed:
            continue
        parts = row.split("/")
        left_out[row] = next(
            (
                top
                for top in ("/".join(parts[:depth]) for depth in range(1, len(parts)))
                if name_dirs and ignored(top + probe)
            ),
            row,
        )
    return [row for row in rows if row not in left_out], left_out


def materialize_overlay_seedable(
    source_root: Path, relative: str, *, scratch_rows: frozenset[str] = frozenset()
) -> bool:
    """Whether one expanded materialize path may be seeded from the live tree.

    Refuses bulk/secret trees (dependency/cache dirs, virtualenvs, runtime
    state, scratch, ``.env`` paths) and anything that is not a regular file
    reached through real directories inside ``source_root``: a symlink at any
    component, or a path whose resolution leaves the repository, seeds nothing.
    The denylist compares case-folded names, so ``.ENV`` or ``Node_Modules``
    on a case-insensitive filesystem is refused too.  An unreadable path fails
    closed with ``WorkspaceError``, never skipped.

    ``scratch_rows`` (NF-2026-03252, from ``materialize_scratch_owned_rows``)
    lifts the ``.scratch`` refusal for the first component of exactly those
    paths; every other denylisted name stays refused at every depth, also
    inside ``.scratch``.
    """
    from . import worker_workspace as _ww  # function-local: no import cycle

    parts = PurePosixPath(relative.replace("\\", "/")).parts
    folded = [part.casefold() for part in parts]
    scratch_ok = bool(folded) and folded[0] == ".scratch" and "/".join(parts) in scratch_rows
    if not folded or any(
        part in _ww._NPM_SUPPORT_EXCLUDED_DIRS
        or part in (".venv", "venv", ".aiworkhub")
        or (part == ".scratch" and not (scratch_ok and index == 0))
        for index, part in enumerate(folded)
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


def _any_tracked(source_root: Path, rows: Sequence[str]) -> bool:
    """True when git tracks at least one of ``rows``; unknown tracking is False."""
    import subprocess  # function-local: only the creation advisory spawns git

    try:
        done = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--", *[f":(literal){row}" for row in rows]],
            cwd=source_root,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout)


def materialize_unseeded_entries(source_root: Path, globs: Sequence[str]) -> list[str]:
    """Card-creation advisory: the globs that will seed nothing (NF-2026-03252).

    One ``<reason>:<glob>`` entry per glob, ``reason`` being ``nothing_matched``
    (no file or link on disk) or ``denied_path`` (matches exist, none seedable
    and none tracked, so neither the overlay nor the sparse checkout delivers
    one).  NF-2026-03382: a seeding glob also names what it leaves out as
    ``git_ignored:<path>`` (the topmost ignored directory, else the ignored
    file; see ``materialize_ignore_filter``), once per path; a glob whose only
    matches are such files gets these entries instead of ``denied_path``.
    Advisory only: a dependency may create the files.  Bounded to
    ``MATERIALIZE_UNSEEDED_MAX`` entries of ``MATERIALIZE_UNSEEDED_TEXT_MAX``
    characters; each glob expands alone through the launch expander, so a
    literal prefix is never a whole-repository walk.  A glob that cannot be
    expanded is skipped, and an ignore question git cannot answer adds no
    ``git_ignored`` entry; neither is invented into a warning or raised.
    """
    from . import worker_workspace as _ww  # function-local: no import cycle

    expanded: list[tuple[str, list[str], list[str]]] = []
    for glob in globs:
        try:
            rows = [
                row
                for row in _ww._expand_declared(
                    source_root, [materialize_expansion_glob(source_root, glob)]
                )
                if os.path.lexists(source_root / row)
            ]
            scratch = frozenset(rows) if materialize_scratch_prefix(glob) else frozenset()
            seedable = [
                row
                for row in rows
                if materialize_overlay_seedable(source_root, row, scratch_rows=scratch)
            ]
        except (_ww.WorkspaceError, OSError, ValueError):
            continue
        expanded.append((glob, rows, seedable))
    try:
        kept, left_out = materialize_ignore_filter(
            source_root,
            [glob for glob, _rows, _seedable in expanded],
            sorted({row for _glob, _rows, seedable in expanded for row in seedable}),
            name_dirs=True,
        )
    except (_ww.WorkspaceError, OSError, ValueError):
        kept, left_out = [row for _g, _r, seedable in expanded for row in seedable], {}
    kept_rows = frozenset(kept)
    entries: list[str] = []

    def add(entry: str) -> None:
        entry = entry[:MATERIALIZE_UNSEEDED_TEXT_MAX]
        if len(entries) < MATERIALIZE_UNSEEDED_MAX and entry not in entries:
            entries.append(entry)

    for glob, rows, seedable in expanded:
        named = [left_out[row] for row in seedable if row in left_out]
        reason = ""
        if not rows:
            reason = "nothing_matched"
        elif not any(row in kept_rows for row in seedable) and not (
            _any_tracked(source_root, rows[:_UNSEEDED_TRACKED_PROBE_MAX]) or named
        ):
            reason = "denied_path"
        if reason:
            add(f"{reason}:{glob}")
        for name in named:
            add(f"git_ignored:{name}")
    return entries
