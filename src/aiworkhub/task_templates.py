"""Pure deterministic registry of classified AIWorkHub task templates.

This module is additive and self-contained: it never imports or mutates
``core.py``, ``task_store.py`` or any other lifecycle module.  The output of
``expand_template`` is plain data for the existing authoritative
``create_task`` card, including one-to-one ``validation_roles``.

Determinism contract:

* Seven stable template IDs, each bound to one exact frozen definition.
* A full template ID is ``{name}@v{N}:{digest}`` where ``digest`` is the
  SHA-256 hex digest of the canonical definition JSON at registry version
  ``N``. Current full IDs are accepted, along with authenticated legacy-v1
  full IDs whose complete provenance and expanded payload still match exactly;
  stale or forged identities fail closed with a stable reason token.
* Expansion is a pure function of (template ID, explicit bounded paths):
  identical inputs always produce an identical payload.

Path contract (fail-closed, never coerced):

* Path entries must be actual ``str`` instances.
* Whitespace, control characters, backslashes, ``~``, glob characters,
  absolute paths, ``.``/``..`` components, leading-hyphen tokens,
  duplicates and any character outside the safe POSIX token set are
  rejected with stable reasons before any command is generated, so every
  generated validation command preserves exact, deterministic argv
  tokenization (single-space split, no quoting).

Scope vs. mandatory-change contract:

* ``production_paths``/``test_paths`` (and the ``allowed_writes``/``write_set``
  they expand into) are authenticated read/write *scope*: paths a worker is
  authorized to touch. They are never an implicit assertion that every one
  of them must change.
* ``required_outputs`` -- the set a downstream finalizer treats as
  ``required_output_unchanged``-eligible -- defaults to the complete write
  scope for ``bugfix_with_regression``, to the exact declared test paths
  for ``test_only`` (so its cards stay launch-valid), and to empty for
  every other template.
  An explicit ``mandatory_changed_outputs`` list overrides either default;
  every listed path must already be in scope or expansion fails closed.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import shlex
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence

# skill_registry is a pure, standalone, side-effect-free module (no filesystem,
# store, or lifecycle import), so this keeps the self-contained contract above.
# dart_project and source_graph_languages are imported inside the functions
# that use them, keeping ``import aiworkhub.server`` within its NF-2026-01988
# module budget.
from . import skill_registry

__all__ = [
    "AUDITED_CUSTOM_ESCAPE",
    "CALLER_VALIDATION_TEMPLATE_NAME",
    "DART_FLUTTER_TEMPLATE_NAME",
    "CANONICAL_MINIMALITY_CONTRACT",
    "CANONICAL_VALIDATION_PYTHON",
    "COMMAND_NODE",
    "COMMAND_PYTHON",
    "CONTRACT_PATCH_RELATIVE_DIR",
    "CONTRACT_PATCH_SCHEMA_ID",
    "DIFF_CHECK_COMMAND",
    "MAX_OBJECTIVE_LENGTH",
    "MAX_PATH_LENGTH",
    "MAX_PATHS_PER_FIELD",
    "MAX_TITLE_LENGTH",
    "ALLOWED_PRIORITIES",
    "ALLOWED_RISK_TIERS",
    "ALLOWED_DIFFICULTIES",
    "build_contract_patch",
    "canonical_validation_command",
    "contract_patch_digest",
    "load_contract_patch",
    "record_contract_patch",
    "validation_command_head_warnings",
    "PROVENANCE_SCHEMA_ID",
    "REGISTRY_VERSION",
    "SCHEMA_ID",
    "TEMPLATE_IDS",
    "TEMPLATE_SPECS",
    "TaskTemplateError",
    "TaskTemplateSpec",
    "VALIDATION_EXEMPTIONS",
    "VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY",
    "VALIDATION_EXEMPTION_READ_ONLY",
    "classify_task_card",
    "expand_template",
    "expanded_contract_digest",
    "reject_unchanged_public_test_outputs",
    "resolve_template",
    "resolve_validation_exemption",
    "skill_task_family",
    "split_command_argv",
    "template_full_id",
    "template_provenance_payload",
    "validate_custom_validation_roles",
    "validate_template_provenance",
    "with_package_gate",
]

SCHEMA_ID = "aiworkhub.task_templates.v1"
PROVENANCE_SCHEMA_ID = "aiworkhub.task_template_provenance.v1"
REGISTRY_VERSION = 1
REGISTRY_VERSION_TOKEN = f"v{REGISTRY_VERSION}"

MAX_PATHS_PER_FIELD = 128
MAX_PATH_LENGTH = 500
# One shared card-text budget for BOTH creation paths. Measured over 66
# refused creates: 18 of them carried an objective that the raw
# ``core.create_task`` path accepted (its own inline limit was 4000) and the
# template path refused (this constant was 2000), so the same text passed one
# tool and failed the other with no statement that two limits existed.
# ``core.create_task`` now reads these two names instead of respelling its own
# numbers, so there is exactly one boundary to discover. The permissive value
# is the shared one: unifying downward would have refused card text that is
# accepted and stored today.
MAX_TITLE_LENGTH = 300
MAX_OBJECTIVE_LENGTH = 4000

# Single owner for the create_task allowed-value vocabularies (moved from
# core.py so needfix preview and create_task refuse the same values).
ALLOWED_PRIORITIES: tuple[str, ...] = ("low", "normal", "high", "critical")
ALLOWED_RISK_TIERS: tuple[str, ...] = ("low", "medium", "high", "critical")
ALLOWED_DIFFICULTIES: tuple[str, ...] = ("bounded", "standard", "complex")

# The canonical interpreter head for every generated validation command.
#
# Measured across 5,793 declared validation commands: 12 first-token spellings
# for three tools (``python3`` 1,340, ``python`` 1,172, ``.venv/bin/python``
# 779, an absolute venv interpreter 42, bare ``pytest`` 23). All of the BARE
# python spellings are already one thing at execution time --
# ``worker_workspace._normalize_trusted_validation_executable_argv_with_authority``
# matches ``^python(3(\.N)?)?(\.exe)?$`` and replaces the head with
# ``sys.executable`` -- so folding them onto one spelling changes the bytes and
# nothing else.  ``python3`` is the fold target rather than ``python`` for two
# measured reasons: it is the majority spelling in the corpus, and
# ``worker_workspace._is_candidate_pytest_wrapper_command`` recognizes the
# candidate pytest wrapper only for the exact head ``python3``.
#
# Deliberately NOT a symbolic ``${AIWORKHUB_CANONICAL_PYTHON}`` token: the
# finalizer's ``run_validations`` performs no environment expansion. Such a
# token survives ``shlex.split`` intact, matches none of the head branches in
# the resolver above, and would be handed to ``execvpe`` verbatim -- turning
# every acceptance run into ENOENT.  The declared command IS the acceptance
# evidence, so the only spelling that can be byte-identical in the stored card,
# the worker prompt and ``run_validations`` is one the resolver already knows.
CANONICAL_VALIDATION_PYTHON = "python3"
COMMAND_PYTHON = CANONICAL_VALIDATION_PYTHON
COMMAND_NODE = "node"
DIFF_CHECK_COMMAND = "git diff --check"
AUDITED_CUSTOM_ESCAPE = "audited_custom_unclassified"
CUSTOM_TEMPLATE_NAME = "custom"
CALLER_VALIDATION_TEMPLATE_NAME = "custom_validation"
DART_FLUTTER_TEMPLATE_NAME = "dart_flutter_with_tests"
CANONICAL_MINIMALITY_CONTRACT = (
    "Keep changes bounded to the exact card contract. When Source Graph is required, "
    "use a focus or slice query to check an existing repository symbol or primitive "
    "before introducing a new abstraction. For equivalent solutions, prefer in order "
    "an existing repository primitive, the standard library or platform facade, an "
    "already-installed dependency, then the smallest new implementation. Minimality "
    "must not weaken correctness, security, trust-boundary requirements, portability, "
    "accessibility, or any exact card requirement."
)

_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_TOKEN_RE = re.compile(r"v[0-9]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_GLOB_CHARS_RE = re.compile(r"[*?\[\]]")
_UNSAFE_PATH_CHARS_RE = re.compile(r"[^A-Za-z0-9._+/-]")
_PATH_LIKE_TOKEN_RE = re.compile(
    r"^(?:\.\.?)$|[/\\]|::|\.(?:py|js|mjs|cjs|ts|tsx|jsx|json|md)$"
)
# Every file suffix Source Graph indexes, so a validation-embedded file operand
# is checked for every registered language, not only Python/Node. The fixed
# ``_PATH_LIKE_TOKEN_RE`` above is kept verbatim for option tokens
# (``--config=x.toml``): widening THAT would start refusing option spellings
# persisted cards already carry, and every classification revalidates them.
# Built on first use so ``source_graph_languages`` is not executed by a bare
# ``import aiworkhub.server`` (NF-2026-01988); the table is constant, so one
# bounded cached entry is exact.
@functools.lru_cache(maxsize=1)
def _indexed_path_suffixes() -> tuple[str, ...]:
    from .source_graph_languages import LANGUAGE_BY_EXTENSION

    return tuple(sorted(LANGUAGE_BY_EXTENSION))


def _is_path_like_token(token: str) -> bool:
    """Whether a validation argv token names a path that must be validated."""
    if _PATH_LIKE_TOKEN_RE.search(token):
        return True
    return not token.startswith("-") and token.endswith(_indexed_path_suffixes())


_PYTEST_NODEID_SELECTOR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Compiler include-root option whose path payload may be joined (``-Idir``) or
# separated (``-I dir``); only the payload is validated, never the option prefix.
_INCLUDE_ROOT_OPTION = "-I"
# MSBuild-style ``/name:value`` switches (``/p:Configuration=Debug``) are option
# tokens, not absolute paths (NF-2026-01806). They are recognized only after an
# MSBuild-driving head and only in the colon form with a slash-free value, so a
# bare ``/etc`` or ``/p:OutDir=/etc`` still gets the fail-closed path check.
_MSBUILD_SWITCH_HEADS = ("msbuild", "dotnet")
_MSBUILD_SWITCH_RE = re.compile(r"/[A-Za-z][A-Za-z0-9]*:[A-Za-z0-9._+=,-]*")
_PYTHON_SUFFIXES = (".py",)
_NODE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")
_NODE_TEST_MARKERS = (".test", ".spec")
_NODE_TEST_SUFFIXES = tuple(
    f"{marker}{suffix}" for marker in _NODE_TEST_MARKERS for suffix in _NODE_SUFFIXES
)


class TaskTemplateError(ValueError):
    """Fail-closed template rejection; ``str(exc)`` is a stable reason."""



@dataclass(frozen=True)
class _PathPolicy:
    required: bool
    allowed: bool


@dataclass(frozen=True)
class TaskTemplateSpec:
    """One exact frozen template definition."""

    name: str
    title: str
    objective: str
    task_type: str
    work_kind: str
    read_only: bool
    production_path_policy: _PathPolicy
    test_path_policy: _PathPolicy
    read_first_fields: tuple[str, ...]
    generates_pytest: bool
    generates_lint: bool
    generates_diff_check: bool


_REQUIRED = _PathPolicy(required=True, allowed=True)
_OPTIONAL = _PathPolicy(required=False, allowed=True)
_REJECTED = _PathPolicy(required=False, allowed=False)

_TEMPLATE_SPECS: dict[str, TaskTemplateSpec] = {
    "read_only_analysis": TaskTemplateSpec(
        name="read_only_analysis",
        title="Read-only analysis",
        objective=(
            "Analyze the explicit bounded production targets and report "
            "findings without writes, required outputs, or re-run validations."
        ),
        task_type="code",
        work_kind="analysis",
        read_only=True,
        production_path_policy=_OPTIONAL,
        test_path_policy=_REJECTED,
        read_first_fields=("production",),
        generates_pytest=False,
        generates_lint=False,
        generates_diff_check=False,
    ),
    "bugfix_with_regression": TaskTemplateSpec(
        name="bugfix_with_regression",
        title="Bugfix with regression test",
        objective=(
            "Fix the defect at the explicit production paths and cover it "
            "with regression tests at the explicit test paths; outputs "
            "exactly cover the atomic write set."
        ),
        task_type="code",
        work_kind="bugfix",
        read_only=False,
        production_path_policy=_REQUIRED,
        test_path_policy=_REQUIRED,
        read_first_fields=("production", "test"),
        generates_pytest=True,
        generates_lint=True,
        generates_diff_check=True,
    ),
    "implementation_with_tests": TaskTemplateSpec(
        name="implementation_with_tests",
        title="Implementation with tests",
        objective=(
            "Implement the requested behavior at the explicit production "
            "paths with explicit test coverage; outputs exactly cover the "
            "atomic write set."
        ),
        task_type="code",
        work_kind="implementation",
        read_only=False,
        production_path_policy=_REQUIRED,
        test_path_policy=_REQUIRED,
        read_first_fields=("production", "test"),
        generates_pytest=True,
        generates_lint=True,
        generates_diff_check=True,
    ),
    "test_only": TaskTemplateSpec(
        name="test_only",
        title="Test-only change",
        objective=(
            "Extend or repair tests at the explicit test paths only; "
            "production code is outside the write scope."
        ),
        task_type="code",
        work_kind="test",
        read_only=False,
        production_path_policy=_REJECTED,
        test_path_policy=_REQUIRED,
        read_first_fields=("test",),
        generates_pytest=True,
        generates_lint=True,
        generates_diff_check=True,
    ),
    "docs_change": TaskTemplateSpec(
        name="docs_change",
        title="Documentation change",
        objective=(
            "Update documentation at the explicit doc paths only; no code "
            "or test writes and no pytest or ruff re-run."
        ),
        task_type="code",
        work_kind="docs",
        read_only=False,
        production_path_policy=_REQUIRED,
        test_path_policy=_REJECTED,
        read_first_fields=("production",),
        generates_pytest=False,
        generates_lint=False,
        generates_diff_check=True,
    ),
    "validation_replay": TaskTemplateSpec(
        name="validation_replay",
        title="Validation replay",
        objective=(
            "Re-run targeted pytest, lint and diff-check validation over "
            "the explicit paths without any writes or required outputs."
        ),
        task_type="code",
        work_kind="replay",
        read_only=True,
        production_path_policy=_OPTIONAL,
        test_path_policy=_REQUIRED,
        read_first_fields=("production", "test"),
        generates_pytest=True,
        generates_lint=True,
        generates_diff_check=True,
    ),
    "cross_boundary_bugfix": TaskTemplateSpec(
        name="cross_boundary_bugfix",
        title="Cross-boundary bugfix",
        objective=(
            "Fix the defect across explicit Python and Node production "
            "paths and cover each language with its own tests; Python "
            "commands never include JavaScript paths."
        ),
        task_type="code",
        work_kind="bugfix",
        read_only=False,
        production_path_policy=_REQUIRED,
        test_path_policy=_REQUIRED,
        read_first_fields=("production", "test"),
        generates_pytest=True,
        generates_lint=True,
        generates_diff_check=True,
    ),
    # Language-neutral fallback (NF-2026-01072). The seven templates above only
    # reason about Python/Node, so a writable PHP/Go/Rust/... card with its own
    # validation used to end unclassified. This one is tried strictly after
    # them by ``classify_task_card``, accepts any write targets, and takes its
    # validation from the caller. It is registered here so the one existing
    # identity/provenance machinery authenticates it, but it is deliberately
    # NOT one of the public ``TEMPLATE_IDS``/``TEMPLATE_SPECS`` below: those
    # stay exactly the seven stable built-ins with byte-identical digests.
    CALLER_VALIDATION_TEMPLATE_NAME: TaskTemplateSpec(
        name=CALLER_VALIDATION_TEMPLATE_NAME,
        title="Caller-validated change",
        objective=(
            "Change the explicit write targets in any Source Graph language "
            "and prove the change with the caller-supplied validation "
            "commands; the required outputs must change."
        ),
        task_type="code",
        work_kind="generic",
        read_only=False,
        production_path_policy=_OPTIONAL,
        test_path_policy=_OPTIONAL,
        read_first_fields=("production", "test"),
        generates_pytest=False,
        generates_lint=False,
        generates_diff_check=False,
    ),
    # Dart/Flutter production + test change (NF-2026-02258). Tried after the
    # seven built-ins and before the caller-validated fallback; like that one
    # it takes its scope and work kind (bugfix or generic) from the card, but
    # derives its own validation from ``dart_project.FLUTTER_VALIDATION``. Also
    # outside the public ``TEMPLATE_IDS``/``TEMPLATE_SPECS``.
    DART_FLUTTER_TEMPLATE_NAME: TaskTemplateSpec(
        name=DART_FLUTTER_TEMPLATE_NAME,
        title="Dart/Flutter change with tests",
        objective=(
            "Change the explicit lib/ Dart production paths and cover them "
            "with the explicit test/ Dart tests; flutter analyze and flutter "
            "test validate the change and the required outputs must change."
        ),
        task_type="code",
        work_kind="implementation",
        read_only=False,
        production_path_policy=_REQUIRED,
        test_path_policy=_OPTIONAL,
        read_first_fields=("production", "test"),
        generates_pytest=False,
        generates_lint=False,
        generates_diff_check=False,
    ),
}

# Registered for identity/provenance, never public, and expanded from the
# card's own scope and work kind.
_CARD_SCOPED_TEMPLATES: frozenset[str] = frozenset(
    {CALLER_VALIDATION_TEMPLATE_NAME, DART_FLUTTER_TEMPLATE_NAME}
)

TEMPLATE_SPECS: MappingProxyType = MappingProxyType(
    {
        name: spec
        for name, spec in _TEMPLATE_SPECS.items()
        if name not in _CARD_SCOPED_TEMPLATES
    }
)
TEMPLATE_IDS: tuple[str, ...] = tuple(TEMPLATE_SPECS)


def _canonical_definition_payload(spec: TaskTemplateSpec) -> str:
    """Canonical JSON binding name, registry version and full definition."""
    payload = {
        "name": spec.name,
        "registry_version": REGISTRY_VERSION,
        "definition": asdict(spec),
    }
    if not spec.read_only:
        payload["minimality_contract"] = CANONICAL_MINIMALITY_CONTRACT
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


_LEGACY_REGISTRY_VERSION = 1


def _legacy_definition_digest(spec: TaskTemplateSpec) -> str:
    """Return the definition digest emitted by the original v1 registry."""
    payload = {
        "name": spec.name,
        "registry_version": _LEGACY_REGISTRY_VERSION,
        "definition": asdict(spec),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _definition_digest(spec: TaskTemplateSpec) -> str:
    return hashlib.sha256(
        _canonical_definition_payload(spec).encode("utf-8")
    ).hexdigest()


def template_full_id(name: str) -> str:
    """Return the exact ``{name}@v{N}:{digest}`` full ID for a short name."""
    if not isinstance(name, str):
        raise TaskTemplateError("template_id_not_string")
    if not name:
        raise TaskTemplateError("template_id_empty")
    if name not in _TEMPLATE_SPECS:
        raise TaskTemplateError("template_unknown")
    spec = _TEMPLATE_SPECS[name]
    return f"{spec.name}@{REGISTRY_VERSION_TOKEN}:{_definition_digest(spec)}"


def resolve_template(template_id: Any) -> TaskTemplateSpec:
    """Accept an exact short name or exact current full ID; fail closed."""
    if not isinstance(template_id, str):
        raise TaskTemplateError("template_id_not_string")
    if not template_id:
        raise TaskTemplateError("template_id_empty")
    if template_id in _TEMPLATE_SPECS:
        return _TEMPLATE_SPECS[template_id]
    name, at_marker, rest = template_id.partition("@")
    if not at_marker:
        raise TaskTemplateError("template_unknown")
    version, colon_marker, digest = rest.partition(":")
    if not colon_marker:
        raise TaskTemplateError("template_id_malformed")
    if version != REGISTRY_VERSION_TOKEN:
        if _VERSION_TOKEN_RE.fullmatch(version):
            raise TaskTemplateError("template_version_stale")
        raise TaskTemplateError("template_id_malformed")
    if not _HEX64_RE.fullmatch(digest):
        raise TaskTemplateError("template_id_malformed")
    if name not in _TEMPLATE_SPECS:
        raise TaskTemplateError("template_unknown")
    spec = _TEMPLATE_SPECS[name]
    if digest != _definition_digest(spec):
        raise TaskTemplateError("template_digest_mismatch")
    return spec


def _validated_path(entry: Any, field: str) -> str:
    """Validate one path entry fail-closed with a stable reason."""
    if not isinstance(entry, str):
        raise TaskTemplateError(f"invalid_{field}_path_not_string")
    if not entry:
        raise TaskTemplateError(f"invalid_{field}_path_empty")
    if len(entry) > MAX_PATH_LENGTH:
        raise TaskTemplateError(f"invalid_{field}_path_too_long")
    if _CONTROL_CHARS_RE.search(entry):
        raise TaskTemplateError(f"invalid_{field}_path_control_character")
    if any(character.isspace() for character in entry):
        raise TaskTemplateError(f"invalid_{field}_path_whitespace")
    if "\\" in entry:
        raise TaskTemplateError(f"invalid_{field}_path_backslash")
    if "~" in entry:
        raise TaskTemplateError(f"invalid_{field}_path_home_token")
    if _GLOB_CHARS_RE.search(entry):
        raise TaskTemplateError(f"invalid_{field}_path_glob_character")
    if entry.startswith("/"):
        raise TaskTemplateError(f"invalid_{field}_path_absolute")
    if entry.endswith("/"):
        raise TaskTemplateError(f"invalid_{field}_path_not_normalized")
    if _UNSAFE_PATH_CHARS_RE.search(entry):
        raise TaskTemplateError(f"invalid_{field}_path_unsafe_token")
    for component in entry.split("/"):
        if component == "" or component == ".":
            raise TaskTemplateError(f"invalid_{field}_path_not_normalized")
        if component == "..":
            raise TaskTemplateError(f"invalid_{field}_path_escape")
        if component.startswith("-"):
            raise TaskTemplateError(f"invalid_{field}_path_leading_hyphen")
    return entry


def _bounded_paths(value: Any, field: str) -> list[str]:
    """Validate a bounded, ordered, duplicate-free list of safe paths."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TaskTemplateError(f"invalid_{field}_paths")
    if len(value) > MAX_PATHS_PER_FIELD:
        raise TaskTemplateError(f"invalid_{field}_paths")
    paths: list[str] = []
    for entry in value:
        path = _validated_path(entry, field)
        if path in paths:
            raise TaskTemplateError(f"invalid_{field}_path_duplicate")
        paths.append(path)
    return paths


def _bounded_text(value: Any, field: str, limit: int) -> str:
    """Return the stripped text, naming exactly why it was refused.

    A bare ``invalid_<field>`` collapsed three different causes -- wrong type,
    empty, and over the limit -- into one word, and never stated the limit. A
    caller composing a card could only find the boundary by bisecting against
    the API. ``_validate_path`` a few lines above already names its cause
    (``_path_too_long``, ``_path_control_character``); this now matches it.
    """

    if not isinstance(value, str):
        raise TaskTemplateError(f"invalid_{field}:not_a_string:{type(value).__name__}")
    text = value.strip()
    if not text:
        raise TaskTemplateError(f"invalid_{field}:empty")
    if len(text) > limit:
        raise TaskTemplateError(
            f"invalid_{field}:too_long:{len(text)}_chars_exceeds_limit_{limit}"
        )
    return text


def clip_title(title: str) -> tuple[str, int | None]:
    """Clip an over-long title at a word boundary; return (title, original_length)."""

    if len(title) <= MAX_TITLE_LENGTH:
        return title, None
    cut = title.rfind(" ", 0, MAX_TITLE_LENGTH + 1)
    clipped = title[:cut] if cut > 0 else title[:MAX_TITLE_LENGTH]
    return clipped.rstrip(), len(title)


def _enforce_scope(
    spec: TaskTemplateSpec, production: list[str], tests: list[str]
) -> None:
    """Reject missing required paths and incompatible-scope paths."""
    for policy, paths, field in (
        (spec.production_path_policy, production, "production"),
        (spec.test_path_policy, tests, "test"),
    ):
        if policy.required and not paths:
            raise TaskTemplateError(f"missing_{field}_paths")
        if not policy.allowed and paths:
            raise TaskTemplateError(f"incompatible_scope_{field}_paths")


def split_command_argv(command: str) -> list[str]:
    """Split on single spaces only; validated paths never need quoting."""
    if not isinstance(command, str):
        raise TaskTemplateError("invalid_command")
    return command.split(" ")


# ---------------------------------------------------------------------------
# Canonical validation-command head (measured 2026-09-08).
#
# ``_BARE_PYTHON_INTERPRETER_RE`` below is the exact pattern
# ``worker_workspace`` uses to decide that a head is a bare python interpreter
# and must be replaced by ``sys.executable``. It is restated here rather than
# imported because ``task_templates`` is a pure, self-contained module with no
# lifecycle imports; ``tests/test_task_templates.py`` asserts the two patterns
# stay identical so the restatement cannot drift.
_BARE_PYTHON_INTERPRETER_RE = re.compile(r"^python(3(\.[0-9]+)?)?(\.[eE][xX][eE])?$")
# The exact literal ``worker_workspace._is_candidate_pytest_wrapper_command``
# recognizes, and only for the head ``python3``.
_CANDIDATE_PYTEST_WRAPPER = "tools/candidate_pytest.py"
# A repo-relative venv head. It resolves at finalization (the coordinator holds
# the real ``.venv``) but can never resolve for the WORKER: a worker worktree is
# a sparse checkout of tracked, card-declared files and ``.venv`` is not tracked.
_VENV_HEAD_PREFIXES = (".venv/bin/", ".venv/Scripts/")


def canonical_validation_command(command: Any) -> str:
    """Fold a validation command's head onto the canonical spelling.

    Only provably outcome-identical folds are performed, so the normalized
    command is acceptance evidence for exactly the same execution:

    * a bare python interpreter (``python``/``python3.12``/``python.exe``)
      becomes ``python3`` -- every one of those heads is already replaced by
      ``sys.executable`` by the finalizer's head resolver;
    * a bare ``pytest`` head becomes ``python3 -m pytest`` -- exactly the
      rewrite ``worker_workspace._normalize_pytest_validation_argv`` applies
      before execution.

    Everything else is returned unchanged, by design: an ABSOLUTE head is left
    exactly as declared, and so is a repo-relative head (``.venv/bin/python``,
    ``.venv/bin/ruff``) or a trusted bare validator (``ruff``/``mypy``/``node``
    /``git``), because those resolve through a different, root-bearing branch
    of the resolver and folding them would change which executable runs.

    Non-strings and unparseable commands are returned as-is; this function
    never refuses. Refusal remains ``worker_workspace.validation_argv``'s job.
    """
    if not isinstance(command, str):
        return command
    stripped = command.strip()
    if not stripped:
        return command
    argv = stripped.split(" ")
    # Preserve a leading supported env assignment / ``cd DIR &&`` prefix
    # untouched, and normalize only the executable head that follows it.
    prefix: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if "=" in token and token.split("=", 1)[0].isidentifier():
            prefix.append(token)
            index += 1
            continue
        if token == "cd" and index + 2 < len(argv) and argv[index + 2] == "&&":
            prefix.extend(argv[index : index + 3])
            index += 3
            continue
        break
    rest = argv[index:]
    if not rest:
        return command
    head, tail = rest[0], rest[1:]
    if head == CANONICAL_VALIDATION_PYTHON:
        return command
    if _BARE_PYTHON_INTERPRETER_RE.match(head):
        if tail[:1] == [_CANDIDATE_PYTEST_WRAPPER]:
            # The wrapper is recognized ONLY for the exact head ``python3``;
            # folding onto the canonical head is what makes it recognizable.
            pass
        rest = [CANONICAL_VALIDATION_PYTHON, *tail]
    elif head == "pytest":
        rest = [CANONICAL_VALIDATION_PYTHON, "-m", "pytest", *tail]
    else:
        return command
    return " ".join([*prefix, *rest])


def validation_command_head_warnings(command: Any) -> list[str]:
    """Advisory findings about a declared command head. Never a refusal.

    A ``.venv``-relative head is the measured landmine: it resolves for the
    coordinator at finalization and can never resolve inside the worker's
    sparse worktree, so the worker fails closed and submits an unvalidated
    candidate. Naming it at creation is the earliest point it can be seen.
    """
    if not isinstance(command, str) or not command.strip():
        return []
    argv = command.strip().split(" ")
    head = ""
    for token in argv:
        if "=" in token and token.split("=", 1)[0].isidentifier():
            continue
        if token in ("cd", "&&"):
            continue
        head = token
        break
    warnings: list[str] = []
    if head.startswith(_VENV_HEAD_PREFIXES):
        warnings.append(f"venv_relative_head_absent_from_worker_worktree:{head}")
    elif head.startswith("/") and "/.venv/" in head:
        warnings.append(f"absolute_venv_head_not_portable:{head}")
    unapproved = _unapproved_bare_head_warning(argv)
    if unapproved:
        warnings.append(unapproved)
    if head:
        # NF-2026-01079: the launch refuses this head in the Windows sandbox.
        from .windows_appcontainer import sandbox_unavailable_shell_head

        shell_head = sandbox_unavailable_shell_head(argv[argv.index(head):])
        if shell_head is not None:
            warnings.append(f"windows_sandbox_shell_unavailable:{shell_head}")
    return warnings


def _command_executable_head(argv: list[str]) -> str:
    """The executable token after any env assignments and ``cd DIR &&`` prefix."""
    index = 0
    while index < len(argv):
        token = argv[index]
        if "=" in token and token.split("=", 1)[0].isidentifier():
            index += 1
        elif token == "cd" and index + 2 < len(argv) and argv[index + 2] == "&&":
            index += 3
        else:
            return token
    return ""


def _unapproved_bare_head_warning(argv: list[str]) -> str:
    """``validation_head_not_approved:<head>`` naming the registry entry to add.

    Fires only for a bare head that no validation lane will accept: not a
    trusted system executable, not a Python validation executable or bare
    interpreter, not registered in ``toolchains.json`` and not a path.
    Advisory only (NF-2026-02164); an unreadable registry yields no warning
    rather than a guess.
    """
    head = _command_executable_head(argv)
    if (
        not head
        or "/" in head
        or "\\" in head
        or ":" in head
        or head in ("&&", "&")
        or _BARE_PYTHON_INTERPRETER_RE.match(head)
    ):
        return ""
    from .validation_toolchains import (
        PYTHON_VALIDATION_EXECUTABLES,
        SYSTEM_VALIDATION_EXECUTABLES,
    )

    if head in SYSTEM_VALIDATION_EXECUTABLES or head in PYTHON_VALIDATION_EXECUTABLES:
        return ""
    try:
        from .toolchain_registry import registered_toolchain

        if registered_toolchain(head) is not None:
            return ""
    except Exception:
        return ""
    from .validation_spawn_diagnosis import registry_entry_remedy

    found = shutil.which(head)
    if found:
        directory = Path(found).resolve(strict=False).parent
        root = str(directory.parent if directory.name.casefold() == "bin" else directory)
    else:
        root = f"<install root of {head}>"
    return f"validation_head_not_approved:{head}: {registry_entry_remedy(head, root)}"


# ---------------------------------------------------------------------------
# Contract patch: an approve-by-reference channel for the unchanged-output set.
#
# 243 tasks ended on ``required_output_unchanged`` /
# ``residual_contract_file_unchanged`` / ``required_output_mismatch`` /
# ``required_output_zero_bytes``, yet only 32 of 4,681 cards ever declared
# ``allow_unchanged_required_outputs`` -- because declaring it means retyping
# paths that must match ``required_outputs`` AND ``allowed_writes``
# byte-for-byte (the manager got that wrong twice in the measured sample).
# The finalizer already HOLDS the exact unchanged-path list. These helpers let
# it publish that list once, addressed by a digest, so the manager approves the
# exception by reference instead of retyping it.
#
# This is a proposal channel, never an application: nothing here widens a card
# on its own. ``core.create_task`` resolves a digest the manager passes and
# then runs the same ``validate_required_output_exceptions`` checks it runs on
# a typed list.
CONTRACT_PATCH_SCHEMA_ID = "aiworkhub.task_contract_patch.v1"
CONTRACT_PATCH_RELATIVE_DIR = ".aiworkhub/tasking/contract_patches"
_CONTRACT_PATCH_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


def _contract_patch_payload(
    *,
    task_id: str,
    allow_unchanged_required_outputs: Sequence[str],
    required_outputs: Sequence[str],
    allowed_writes: Sequence[str],
) -> dict[str, Any]:
    return {
        "schema_id": CONTRACT_PATCH_SCHEMA_ID,
        "task_id": str(task_id),
        "allow_unchanged_required_outputs": [
            str(path) for path in allow_unchanged_required_outputs
        ],
        "required_outputs": [str(path) for path in required_outputs],
        "allowed_writes": [str(path) for path in allowed_writes],
    }


def contract_patch_digest(payload: Mapping[str, Any]) -> str:
    """Digest of one canonical contract-patch payload."""
    canonical = {
        key: payload.get(key)
        for key in (
            "schema_id",
            "task_id",
            "allow_unchanged_required_outputs",
            "required_outputs",
            "allowed_writes",
        )
    }
    encoded = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_contract_patch(
    *,
    task_id: Any,
    unchanged_paths: Sequence[Any],
    required_outputs: Sequence[Any],
    allowed_writes: Sequence[Any],
) -> dict[str, Any]:
    """Build the machine-readable patch for one measured unchanged-output set.

    ``unchanged_paths`` is the exact list the finalizer computed. Only paths
    that are already BOTH a declared required output and inside the declared
    write scope are proposed -- the two byte-for-byte agreements the manager
    kept getting wrong -- so an accepted patch cannot widen the card.
    """
    outputs = [str(path) for path in required_outputs]
    writes = [str(path) for path in allowed_writes]
    output_set, write_set = set(outputs), set(writes)
    proposed: list[str] = []
    rejected: list[dict[str, str]] = []
    for raw in unchanged_paths:
        path = str(raw)
        if path in proposed:
            continue
        if path not in output_set:
            rejected.append({"path": path, "reason": "not_in_required_outputs"})
            continue
        if path not in write_set:
            rejected.append({"path": path, "reason": "not_in_allowed_writes"})
            continue
        proposed.append(path)
    payload = _contract_patch_payload(
        task_id=str(task_id),
        allow_unchanged_required_outputs=sorted(proposed),
        required_outputs=outputs,
        allowed_writes=writes,
    )
    payload["digest"] = contract_patch_digest(payload)
    payload["rejected"] = rejected
    payload["apply_hint"] = (
        "aiworkhub_task_create(..., apply_contract_patch="
        f"\"{payload['digest']}\") -- the manager still decides; nothing is "
        "applied automatically."
    )
    return payload


def _contract_patch_path(repo_root: Any, digest: str) -> Any:
    from pathlib import Path

    return Path(repo_root) / CONTRACT_PATCH_RELATIVE_DIR / f"{digest}.json"


def record_contract_patch(repo_root: Any, patch: Mapping[str, Any]) -> str:
    """Persist one patch under its own digest and return that digest.

    Idempotent by construction: the file name IS the digest of its content, so
    re-recording an identical patch rewrites identical bytes.
    """
    digest = str(patch.get("digest") or "")
    if not _CONTRACT_PATCH_DIGEST_RE.match(digest):
        raise TaskTemplateError("invalid_contract_patch_digest")
    expected = contract_patch_digest(patch)
    if digest != expected:
        raise TaskTemplateError("contract_patch_digest_mismatch")
    target = _contract_patch_path(repo_root, digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.tmp")
    temporary.write_text(
        json.dumps(dict(patch), sort_keys=True, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(target)
    return digest


def load_contract_patch(repo_root: Any, digest: Any) -> dict[str, Any]:
    """Load and re-authenticate one recorded patch by digest.

    Fails closed with a stable reason: an unknown digest, unreadable file, or
    content whose recomputed digest does not match its own name is refused
    rather than partially trusted.
    """
    token = str(digest or "").strip().lower()
    if not _CONTRACT_PATCH_DIGEST_RE.match(token):
        raise TaskTemplateError("invalid_contract_patch_digest")
    target = _contract_patch_path(repo_root, token)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskTemplateError(f"contract_patch_not_found:{token}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TaskTemplateError(f"contract_patch_unreadable:{token}") from exc
    if not isinstance(payload, dict):
        raise TaskTemplateError(f"contract_patch_unreadable:{token}")
    if payload.get("schema_id") != CONTRACT_PATCH_SCHEMA_ID:
        raise TaskTemplateError(f"contract_patch_schema_mismatch:{token}")
    if contract_patch_digest(payload) != token:
        raise TaskTemplateError(f"contract_patch_digest_mismatch:{token}")
    return payload


_CANONICAL_WORK_KINDS = frozenset({
    "generic",
    "bugfix",
    "refactor",
    "performance",
    "security",
    "data_ml",
})
_REQUIRED_VALIDATION_ROLES: dict[str, tuple[str, ...]] = {
    "bugfix": ("reproduction", "regression"),
    "refactor": ("parity",),
    "performance": ("baseline", "delta"),
    "security": ("negative_fixture",),
    "data_ml": ("schema", "distribution"),
}


def _canonical_work_kind(work_kind: str) -> str:
    if work_kind in _CANONICAL_WORK_KINDS:
        return work_kind
    return "generic"


def skill_task_family(work_kind: str) -> str:
    """Return the skill task family a template's DECLARED work kind names.

    ``work_kind`` on the card is the behavioral-contract key, constrained to
    ``quality_evidence.WORK_KINDS``; five of the seven built-in templates
    declare a work kind outside that set, so ``_canonical_work_kind`` flattens
    ``analysis``, ``implementation``, ``test``, ``docs`` and ``replay`` to
    ``generic``. That flattening is correct for the behavioral contract and
    fatal for skill selection, because ``generic`` is not a family any skill
    can be about. This reads the declared value instead, before the flattening,
    and answers "" for anything the skill vocabulary does not name -- an absent
    family selects nothing rather than selecting everything.
    """
    declared = str(work_kind or "").strip().lower()
    return declared if declared in skill_registry.SKILL_TASK_FAMILIES else ""


def _validation_roles_for(work_kind: str, validation: Sequence[str]) -> list[str]:
    """Seed a one-to-one role list for the live expansion path.

    This helper only assigns roles; the authoritative behavioral-contract
    check is ``normalize_behavioral_contract`` in ``quality_evidence`` (the one
    normalized authority, exercised by the classify/create-task path and its
    tests).  It deliberately keeps no duplicate fail-closed guard of its own,
    so no dead security control lingers here.
    """
    required = _REQUIRED_VALIDATION_ROLES.get(work_kind, ())
    roles: list[str] = []
    for index, _command in enumerate(validation):
        roles.append(required[index] if index < len(required) else "generic")
    return roles


def _is_python_path(path: str) -> bool:
    return path.endswith(_PYTHON_SUFFIXES)


def _is_node_path(path: str) -> bool:
    return path.endswith(_NODE_SUFFIXES)


_TEST_ROOT = "tests"
# Deterministic path-kind authority.  Only these exact suffixless paths are real
# directory targets eligible for pytest/Ruff; every other suffixless path is
# treated as an ordinary file and never routed.  This is an explicit allowlist
# rather than a first-character casing heuristic, so a suffixless file (a
# lowercase leaf such as ``tests/data`` or an underscore-prefixed leaf such as
# ``tests/_helpers``) can never be mistaken for a directory, while the sanctioned
# ``tests`` and ``tests/unit`` directory targets stay supported.
_SUFFIXLESS_DIRECTORY_TARGETS = frozenset({_TEST_ROOT, f"{_TEST_ROOT}/unit"})


def _is_suffixless_directory_target(path: str) -> bool:
    """Return True only for an explicitly sanctioned suffixless directory target.

    Membership in :data:`_SUFFIXLESS_DIRECTORY_TARGETS` is the sole authority, so
    ordinary suffixless files (``tests/Makefile``, ``tests/LICENSE``), lowercase
    or underscore-prefixed suffixless leaves under ``tests`` (``tests/data``,
    ``tests/_helpers``) and any nested leaf (``tests/fixtures/sample``) are never
    directory targets and never reach pytest or Ruff, without touching the
    filesystem or guessing a path kind from its name casing.
    """
    return path in _SUFFIXLESS_DIRECTORY_TARGETS


def _is_python_toolchain_path(path: str) -> bool:
    """Return True when a target is eligible for pytest/Ruff.

    A Python file, or a real suffixless directory target rooted at ``tests``
    (``tests``, ``tests/unit``).  Suffixless ordinary files (Makefile, LICENSE,
    Dockerfile), suffixless files nested under ``tests`` (``tests/Makefile``,
    ``tests/fixtures/sample``) and non-Python assets (JSON, TOML, Markdown,
    images) are never Python-toolchain targets and never reach pytest or Ruff.
    """
    if _is_python_path(path):
        return True
    return _is_suffixless_directory_target(path)


def _canonical_repo_relative_path(path: str) -> str:
    """Collapse separators and resolve ``.``/``..`` traversal.

    Windows separators and duplicate or leading ``./`` slashes are folded, and a
    ``..`` segment is resolved against the preceding real segment so traversal
    aliases (``tests/../tests/x``) canonicalize onto their true target.  A ``..``
    that would escape the repo root is preserved verbatim so it can never
    silently alias an in-repo output.
    """
    parts: list[str] = []
    for part in path.replace("\\", "/").strip().split("/"):
        if part in {"", "."}:
            continue
        if part == ".." and parts and parts[-1] != "..":
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _is_public_test_path(path: str) -> bool:
    return path == _TEST_ROOT or path.startswith(f"{_TEST_ROOT}/")


def _looks_like_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        _is_public_test_path(path)
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith(_NODE_TEST_SUFFIXES)
    )



# Repository gates that ANY change under the package trips, appended by the
# template so a card author never has to remember them. Each reads only `src/`
# and `tests/`, so a worker's sparse-checkout worktree can actually run them.
#
# tests/test_os_dependency_boundary.py is deliberately ABSENT: it imports
# check_os_dependency_boundary from scripts/, which no worker worktree
# contains, so declaring it fails a card at collection with ModuleNotFoundError
# no matter how correct the work is. That gate belongs to the manager on the
# canonical tree. Measured: it cost AIWORKHUB_01079 a full rerun after 227 of
# its own tests had passed.
#
# NF-2026-01216: the launch-denial classification gate is one node of
# test_aiworkhub_dependency_autolaunch_b905_v7.py; it imports only
# aiworkhub.dependency_autolaunch and scans src/aiworkhub, so a new
# unclassified denial reason fails the card that adds it, not main.
PACKAGE_ROOT = "src/aiworkhub/"
PACKAGE_GATE_TESTS: tuple[str, ...] = (
    "tests/test_module_size_ratchet.py",
    "tests/test_declared_invariants.py",
    "tests/test_aiworkhub_dependency_autolaunch_b905_v7.py"
    "::test_every_launch_denial_reason_in_the_codebase_is_classified",
)

# Modules that register MCP tools (an ``mcp.tool`` decorator or call) or own
# the metadata every published tool derives from (mcp_tool_metadata). A card
# writing one of them also trips the MCP tool-surface contract tests, which
# otherwise only combined-tree revalidation at accept caught (NF-2026-01216: a
# 168-word dashboard_mcp_app docstring over MAX_DOCSTRING_WORDS, 4630dfa6).
# manager_ai_tools/manager_recipe_tools/manager_skill_tools are absent: they
# register nothing; server.py wraps them in its own documented tools.
# tests/test_package_gate_surface_nf01216.py rescans the package so a new tool
# module cannot silently skip the gate.
MCP_SURFACE_MODULES: frozenset[str] = frozenset(
    {
        "src/aiworkhub/agent_tool_instruction_mcp.py",
        "src/aiworkhub/cli_adapter_readonly_tool.py",
        "src/aiworkhub/dashboard_mcp_app.py",
        "src/aiworkhub/mcp_tool_metadata.py",
        "src/aiworkhub/server.py",
        "src/aiworkhub/worker_ai_tools_mcp.py",
    }
)
MCP_SURFACE_GATE_TESTS: tuple[str, ...] = (
    "tests/test_dashboard_mcp_tool_descriptions.py",
    "tests/test_mcp_tool_metadata_tdqs.py",
    "tests/test_stdio_tools_list_parity_nf01642.py",
    "tests/test_mcp_tool_description_refs_nf02138.py",
)


# The package gate as cards stored it before NF-2026-01216 added the
# launch-denial node. A validation still carrying it keeps it byte for byte.
_LEGACY_PACKAGE_GATE_TESTS: tuple[str, ...] = PACKAGE_GATE_TESTS[:2]
# The surface gate as cards stored it before NF-2026-01178 added the
# tool-description reference scan; kept byte for byte the same way.
_LEGACY_MCP_SURFACE_GATE_TESTS: tuple[str, ...] = MCP_SURFACE_GATE_TESTS[:3]
# Each current gate paired with the legacy spelling a stored validation may
# still carry.
_LEGACY_GATES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (PACKAGE_GATE_TESTS, _LEGACY_PACKAGE_GATE_TESTS),
    (MCP_SURFACE_GATE_TESTS, _LEGACY_MCP_SURFACE_GATE_TESTS),
)


def _pytest_gate(tests: Sequence[str]) -> str:
    return " ".join([COMMAND_PYTHON, "-m", "pytest", "-q", *tests])


def _package_gate_commands(paths: Sequence[str]) -> list[str]:
    """The pytest commands for the gates a package change always trips.

    The package gate for any path under ``PACKAGE_ROOT``, then the MCP surface
    gate when one of those paths is in ``MCP_SURFACE_MODULES``.
    """
    names = [str(path) for path in paths]
    if not any(name.startswith(PACKAGE_ROOT) for name in names):
        return []
    gates = [PACKAGE_GATE_TESTS]
    if any(name in MCP_SURFACE_MODULES for name in names):
        gates.append(MCP_SURFACE_GATE_TESTS)
    return [_pytest_gate(gate) for gate in gates]


def _missing_package_gates(
    commands: Sequence[str], paths: Sequence[str]
) -> list[str]:
    """The derived gates ``commands`` does not already run, in derived order.

    Deduped by ``canonical_validation_command``. A validation carrying a
    legacy gate (``_LEGACY_GATES``) gets only the current entries it lacks, so
    no test the legacy command already names ever runs twice.
    """
    canonical = {canonical_validation_command(item) for item in commands}
    narrowed: dict[str, str] = {}
    for current, legacy in _LEGACY_GATES:
        if canonical_validation_command(_pytest_gate(legacy)) in canonical:
            narrowed[_pytest_gate(current)] = _pytest_gate(
                [test for test in current if test not in legacy]
            )
    missing: list[str] = []
    for gate in _package_gate_commands(paths):
        gate = narrowed.get(gate, gate)
        if canonical_validation_command(gate) not in canonical:
            missing.append(gate)
    return missing


_JS_RUNNER_RE = re.compile(r"(?<![\w-])(?:jest|vitest|mocha)(?![\w-])")
_JS_RUNNER_NAMES = frozenset({"jest", "vitest", "mocha"})
_MAX_PACKAGE_JSON_BYTES = 1 << 20


def _package_json_runs_js_tests(data: Any) -> bool:
    """Whether a parsed package.json has a test script and names a known runner."""
    if not isinstance(data, dict):
        return False
    scripts = data.get("scripts")
    script = scripts.get("test") if isinstance(scripts, dict) else None
    if not isinstance(script, str) or not script.strip():
        return False
    if _JS_RUNNER_RE.search(script):
        return True
    return any(
        isinstance(data.get(field), dict) and not _JS_RUNNER_NAMES.isdisjoint(data[field])
        for field in ("dependencies", "devDependencies")
    )


def _manifest_runs_js_tests(root: Path, parts: Sequence[str]) -> bool | None:
    """``None`` without a package.json here, else whether it runs jest/vitest/mocha.

    An oversized, unreadable, malformed or out-of-root manifest is present but
    unusable (``False``); it never raises and never reads outside ``root``.
    """
    try:
        candidate = root.joinpath(*parts, "package.json")
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
        resolved.relative_to(root)
        if resolved.stat().st_size > _MAX_PACKAGE_JSON_BYTES:
            return False
        return _package_json_runs_js_tests(
            json.loads(resolved.read_text(encoding="utf-8"))
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _js_package_dirs(node_tests: Sequence[str], repo_root: Path) -> dict[str, str]:
    """Test path -> package dir (``""`` = root) for tests whose nearest package runs jest/vitest/mocha.

    Only the nearest ancestor ``package.json`` inside ``repo_root`` decides; a
    test whose manifest is missing, unusable, without a test script or without
    a known runner is left out and keeps the ``node --test`` row.
    """
    try:
        root = Path(repo_root).resolve()
    except (OSError, RuntimeError, ValueError):
        return {}
    verdicts: dict[tuple[str, ...], bool | None] = {}
    found: dict[str, str] = {}
    for path in node_tests:
        parts = tuple(path.split("/")[:-1])
        for depth in range(len(parts), -1, -1):
            key = parts[:depth]
            if key not in verdicts:
                verdicts[key] = _manifest_runs_js_tests(root, key)
            if verdicts[key] is None:
                continue
            if verdicts[key]:
                found[path] = "/".join(key)
            break
    return found


def _stored_js_package_dirs(validation: Any) -> dict[str, str]:
    """Test path -> package dir carried by a stored card's npm test rows (no disk read)."""
    dirs: dict[str, str] = {}
    for row in validation if isinstance(validation, (list, tuple)) else ():
        tokens = row.split() if isinstance(row, str) else []
        if tokens[:3] == ["npm", "test", "--"]:
            directory, rels = "", tokens[3:]
        elif (
            len(tokens) > 5 and tokens[:2] == ["npm", "--prefix"] and tokens[3:5] == ["test", "--"]
        ):
            directory, rels = tokens[2], tokens[5:]
        else:
            continue
        for rel in rels:
            dirs[f"{directory}/{rel}" if directory else rel] = directory
    return dirs


def _node_test_rows(node_tests: Sequence[str], js_package_dirs: Mapping[str, str]) -> list[str]:
    """One ``npm test`` row per runner package, then one ``node --test`` row.

    Rows keep first-seen order. A path maps to a package only when that
    package directory is one of its ancestors and its relative path cannot
    read as an option; everything else stays in the single ``node --test`` row.
    """
    groups: dict[str | None, list[str]] = {}
    for path in node_tests:
        directory = js_package_dirs.get(path)
        if directory is not None and (
            (directory and not path.startswith(directory + "/"))
            or (path[len(directory) + 1 :] if directory else path).startswith("-")
        ):
            directory = None
        groups.setdefault(directory, []).append(path)
    rows: list[str] = []
    for directory, paths in groups.items():
        if directory is None:
            rows.append(" ".join([COMMAND_NODE, "--test", *paths]))
        elif directory:
            rels = [path[len(directory) + 1 :] for path in paths]
            rows.append(" ".join(["npm", "--prefix", directory, "test", "--", *rels]))
        else:
            rows.append(" ".join(["npm", "test", "--", *paths]))
    return rows


def _validation_commands_for(
    spec: TaskTemplateSpec,
    production: list[str],
    tests: list[str],
    js_package_dirs: Mapping[str, str] | None = None,
) -> list[str]:
    """Language/toolchain-aware validation commands in one deterministic order.

    Python-compatible targets drive pytest/Ruff and applicable JavaScript
    targets drive ``node --test`` in a single consolidated builder shared by
    every template.  Suffixless ordinary files (Makefile, LICENSE, Dockerfile)
    and non-Python assets (JSON, TOML, Markdown, images) are never routed to
    pytest or Ruff, while real suffixless directory targets such as ``tests``
    and ``tests/unit`` stay supported.
    """
    py_production = [path for path in production if _is_python_toolchain_path(path)]
    py_tests = [path for path in tests if _is_python_toolchain_path(path)]
    node_tests = [path for path in tests if _is_node_path(path)]
    if spec.name == "cross_boundary_bugfix":
        node_production = [path for path in production if _is_node_path(path)]
        if not (py_production or py_tests) or not (node_production or node_tests):
            raise TaskTemplateError("missing_cross_boundary_languages")
    validation: list[str] = []
    if spec.generates_pytest and py_tests:
        validation.append(
            " ".join([COMMAND_PYTHON, "-m", "pytest", "-q", *py_tests])
        )
    if spec.generates_lint and (py_production or py_tests):
        validation.append(
            " ".join(
                [COMMAND_PYTHON, "-m", "ruff", "check", *py_production, *py_tests]
            )
        )
    if spec.generates_pytest and node_tests:
        validation.extend(_node_test_rows(node_tests, js_package_dirs or {}))
    if spec.generates_diff_check:
        validation.append(DIFF_CHECK_COMMAND)
    for gate in [] if spec.read_only else _package_gate_commands(production):
        if gate not in validation:
            validation.append(gate)
    return validation


def with_package_gate(
    card: Mapping[str, Any], validation: Sequence[str], validation_roles: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Keep the derived package gates on a caller's validation override.

    NF-2026-01041: an override used to replace the expanded validation
    wholesale, so the gate ``_validation_commands_for`` derives for a package
    change silently vanished (AIWORKHUB_01198 then broke the size ratchet on
    main). A non-read-only card whose writes touch ``PACKAGE_ROOT`` gets each
    derived gate (the MCP surface gate too, NF-2026-01216) appended when the
    override does not already name it, with the role ``_validation_roles_for``
    gives any command past the required prefix.
    """
    commands, roles = list(validation), list(validation_roles)
    # A caller's own length mismatch stays theirs for normalization to report.
    if bool(card.get("read_only")) or len(commands) != len(roles):
        return commands, roles
    for gate in _missing_package_gates(
        commands, list(card.get("allowed_writes") or [])
    ):
        commands.append(gate)
        roles.append("generic")
    return commands, roles


def _required_test_path(output: str) -> str:
    """The slash-normalized ``tests/**/test_*.py`` path, or ``""`` for any other output."""
    path = str(output).strip().replace("\\", "/")
    if path.startswith("./"):
        path = path[2:]
    parts = path.split("/")
    if (
        len(parts) < 2
        or parts[0] != "tests"
        or any(not part or part in {".", ".."} for part in parts)
        or any(ch in path for ch in "*?[")
    ):
        return ""
    name = parts[-1]
    if not (name.startswith("test_") and name.endswith(".py")):
        return ""
    return path


def _validation_row_covers(row: str, test_path: str) -> bool:
    """True when a shlex token of ``row`` is ``test_path`` or a directory holding it."""
    text = str(row).replace("\\", "/")
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    for token in tokens:
        token = token.split("::", 1)[0]
        if token.startswith("./"):
            token = token[2:]
        token = token.rstrip("/")
        if not token:
            continue
        if token == "." or token == test_path or test_path.startswith(token + "/"):
            return True
    return False


def with_required_test_validation(
    required_outputs: Sequence[str],
    validation: Sequence[str],
    validation_roles: Sequence[str],
) -> tuple[list[str], list[str], list[str]]:
    """Append ``python -m pytest -q <path>`` for each required test no row runs.

    NF-2026-02780: a card whose ``required_outputs`` name a new
    ``tests/**/test_*.py`` file but whose validation never runs it reached
    review with that test never executed. A row covers a test file when one of
    its shlex tokens (any ``::node`` suffix stripped, slashes normalized) equals
    the path or is a directory prefix of it. Roles stay aligned: each appended
    row gets ``generic`` when the card carries roles. A caller's own
    commands/roles length mismatch is left for normalization to report.
    Returns ``(commands, roles, appended)``; ``appended`` is empty when nothing
    was added.
    """
    commands, roles = list(validation), list(validation_roles)
    if roles and len(commands) != len(roles):
        return commands, roles, []
    appended: list[str] = []
    for output in required_outputs:
        path = _required_test_path(output)
        if not path:
            continue
        if any(_validation_row_covers(row, path) for row in commands):
            continue
        row = f"python -m pytest -q {path}"
        commands.append(row)
        appended.append(row)
        if roles:
            roles.append("generic")
    return commands, roles, appended


def _planned_relative(raw: Any) -> str | None:
    """One exact, safe, repo-relative path, or ``None`` (never coerced)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or "\x00" in text or text.startswith("/") or ":" in text:
        return None
    if any(character in text for character in "*?["):
        return None
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return text


def planned_output_paths(card: Mapping[str, Any], repo_root: Path) -> list[str]:
    """Exact ``required_outputs`` absent from ``repo_root``: outputs to create.

    NF-2026-00647: a card that legitimately creates a new module/test lists it
    in ``required_outputs`` (and template expansion also lists it in
    ``read_first``). Such a path is an output the worker must CREATE, never an
    input it must already find: workspace provisioning must not seed it as a
    zero-byte placeholder and the Source Graph declared-input targets must not
    demand it indexed. Only an exact, safe relative path with nothing at all
    (no file, directory or symlink) at ``repo_root/<path>`` qualifies. A glob,
    unsafe or unreadable entry is never planned (fail closed: it keeps its
    declared-input treatment). Deterministic and sorted; bounded by the card.
    """
    values = card.get("required_outputs")
    if not isinstance(values, (list, tuple)):
        return []
    planned: set[str] = set()
    for raw in values:
        relative = _planned_relative(raw)
        if relative is None or relative in planned:
            continue
        try:
            (repo_root / relative).lstat()
        except FileNotFoundError:
            planned.add(relative)
        except OSError:
            continue
    return sorted(planned)


def split_read_first(
    card: Mapping[str, Any], repo_root: Path
) -> tuple[list[str], list[str]]:
    """``(read_first inputs, outputs_to_create)`` for ``card`` at ``repo_root``.

    ``read_first`` keeps every entry, in order, except a planned output (see
    ``planned_output_paths``; a ``:N``/``:N-M`` suffix is ignored when
    matching). The stored card is never rewritten, so a persisted template
    card still re-authenticates against a fresh expansion.
    """
    planned = planned_output_paths(card, repo_root)
    planned_set = set(planned)
    inputs: list[str] = []
    for entry in card.get("read_first") or []:
        path = _planned_relative(_read_first_entry_path(entry))
        if path is not None and path in planned_set:
            continue
        inputs.append(entry)
    return inputs, planned


def _caller_validation_commands(
    validation: Any, write_set: Sequence[str]
) -> list[str]:
    """The caller's own non-empty commands, plus the package gates if absent.

    Embedded paths get the same fail-closed checks as any custom validation.
    The gates are appended exactly as ``with_package_gate`` would, so a card
    already carrying them expands to its own validation byte for byte.
    """
    validate_custom_validation_roles(validation, None)
    commands = [] if validation is None else list(validation)
    if not commands or any(not command.strip() for command in commands):
        raise TaskTemplateError("caller_validation_requires_validation")
    commands.extend(_missing_package_gates(commands, write_set))
    return commands


def resolve_windows_host(windows_host: bool | None = None) -> bool:
    """``windows_host`` when given, else ``platform_io.is_windows()`` for this host.

    NF-2026-03068: the one place create-time checks resolve the host platform,
    so both branches stay testable by passing ``True``/``False`` explicitly.
    The platform probe itself is owned by ``platform_io`` (the sanctioned OS
    dependency boundary).
    """
    if windows_host is None:
        from . import platform_io  # Lazy: keeps the module's import surface unchanged.

        return platform_io.is_windows()
    if not isinstance(windows_host, bool):
        raise TaskTemplateError("windows_host_must_be_bool")
    return windows_host


WINDOWS_SANDBOX_ROW_REFUSAL = "validation_row_unsupported_in_windows_sandbox"


def windows_sandbox_unsupported_row(
    validation: Sequence[Any], *, windows_host: bool | None = None
) -> dict[str, Any] | None:
    """The first validation row the Windows AppContainer cannot start, else ``None``.

    NF-2026-03068: flutter and dart fail there before running anything
    (GetFinalPathNameByHandle / GetLongPathName answer error 5 for every path),
    so on a Windows host a row whose command head is one of them is refused at
    create with ``validation_row_unsupported_in_windows_sandbox:<index>:<head>``
    and the exact argv to move to ``host_commands``.  The head is found the way
    the AppContainer launcher finds it (``toolchain_grants.command_heads``,
    matched on ``TOOLCHAIN_HEAD_STEMS``), after the row's leading
    ``NAME=VALUE`` assignments; an argument or path that merely contains the
    word (``python tools/dart_check.py``) is not a head.  Off Windows nothing is
    refused.  The row is read both with POSIX quoting, as the validation lane
    reads it on every platform, and split on whitespace, so a Windows path head
    (``C:\\sdk\\bin\\flutter.bat``, whose backslashes POSIX quoting consumes)
    or an untokenisable row is still recognised.
    """
    if not resolve_windows_host(windows_host):
        return None
    from pathlib import PureWindowsPath

    # Lazy: keeps ``import aiworkhub.server`` within its NF-2026-01988 budget.
    from .toolchain_grants import TOOLCHAIN_HEAD_STEMS, command_heads
    from .validation_row_env import ASSIGNMENT_TOKEN_RE

    for index, command in enumerate(validation):
        text = str(command)
        readings: list[list[str]] = []
        try:
            readings.append(shlex.split(text))
        except ValueError:
            pass
        readings.append(text.split())
        match = None
        for argv in readings:
            start = 0
            while start < len(argv) and ASSIGNMENT_TOKEN_RE.match(argv[start]):
                start += 1
            stems = [
                PureWindowsPath(head).stem.casefold()
                for head in command_heads(argv[start:])
            ]
            stem = next((name for name in stems if name in TOOLCHAIN_HEAD_STEMS), None)
            if stem is not None:
                match = (argv, stem)
                break
        if match is not None:
            argv, stem = match
            return {
                "reason": f"{WINDOWS_SANDBOX_ROW_REFUSAL}:{index}:{stem}",
                "row": {"index": index, "head": stem, "command": text[:1000]},
                "move_to_host_commands": {
                    "argv": argv,
                    "instruction": (
                        f"{stem} cannot start in the Windows worker sandbox: remove "
                        f"validation[{index}] and add this exact argv to host_commands, "
                        "which the coordinator runs on the full candidate tree before accept"
                    ),
                },
            }
    return None


def _dart_flutter_validation(
    write_set: Sequence[str], required_outputs: Sequence[str], work_kind: Any
) -> list[str]:
    """``flutter analyze`` + ``flutter test`` for a ``lib/`` + ``test/`` Dart scope.

    Fail closed: every write must be ``lib/**.dart`` or ``test/**.dart`` with at
    least one of each, something must be required to change, and the work kind
    must carry the bugfix or generic role gate (NF-2026-02258).
    """
    # Lazy: keeps ``import aiworkhub.server`` within its module budget (NF-2026-01988).
    from .dart_project import (
        DART_TEMPLATE_WORK_KINDS,
        FLUTTER_VALIDATION,
        partition_dart_paths,
    )

    production, tests, other = partition_dart_paths(write_set)
    if other:
        raise TaskTemplateError("dart_flutter_path_outside_lib_or_test")
    if not production:
        raise TaskTemplateError("missing_production_paths")
    if not tests:
        raise TaskTemplateError("missing_test_paths")
    if not required_outputs:
        raise TaskTemplateError("dart_flutter_requires_required_outputs")
    if (
        work_kind is not None
        and _canonical_work_kind(str(work_kind)) not in DART_TEMPLATE_WORK_KINDS
    ):
        raise TaskTemplateError("dart_flutter_work_kind_unsupported")
    return list(FLUTTER_VALIDATION)


def check_validation_package_scripts(
    commands: Sequence[Any], package_root: Path | str
) -> None:
    """Refuse an npm validation row naming a script its package.json lacks.

    NF-2026-00735: imports the owner, ``task_plan.check_npm_validation_scripts``,
    and re-raises its refusal as ``TaskTemplateError`` with the identical
    reason token (``validation_package_script_missing:<dir>:<script>`` or a
    named manifest error) and the identical ``fields`` (``declared_scripts``).
    """
    from . import task_plan  # Lazy: NF-2026-01988 import budget.

    try:
        task_plan.check_npm_validation_scripts(commands, package_root)
    except task_plan.TaskPlanError as exc:
        error = TaskTemplateError(str(exc))
        error.fields = dict(exc.fields)  # type: ignore[attr-defined]
        raise error from exc


def expand_template(
    template_id: Any,
    *,
    production_paths: Sequence[Any] | None = None,
    test_paths: Sequence[Any] | None = None,
    title: Any = None,
    objective: Any = None,
    mandatory_changed_outputs: Sequence[Any] | None = None,
    validation: Sequence[Any] | None = None,
    work_kind: Any = None,
    package_root: Path | str | None = None,
    repo_root: Path | None = None,
    windows_host: bool | None = None,
    js_package_dirs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Expand one template plus explicit bounded paths into card fields.

    Returns plain data for the existing authoritative ``create_task`` card:
    read-first targets, an allowed-write scope, and deterministic validation
    commands. ``allowed_writes``/``write_set`` is the full authorized scope.
    For ``bugfix_with_regression``, omitted ``mandatory_changed_outputs``
    makes that exact scope mandatory; for ``test_only`` it defaults to the
    exact test paths; for ``docs_change`` it defaults to the exact production
    (doc) paths (NF-2026-00772), since that field is its entire write
    contract and a docs card that requires nothing to change defeats its own
    purpose. Every other template keeps an empty default. An explicitly
    supplied mandatory list -- including an explicit empty one -- remains
    authoritative for every template and must be a subset of the write scope:
    only the unresolved DEFAULT was ever the bug, never a caller's deliberate
    choice.

    ``validation`` and ``work_kind`` are accepted ONLY by the language-neutral
    ``custom_validation`` template, whose validation is caller-supplied by
    definition; every built-in derives both itself and refuses them. That
    template also defaults its mandatory outputs to the whole write scope and
    refuses an empty result, so a writable card always has something to prove.

    ``package_root`` (NF-2026-00735) runs ``check_validation_package_scripts``
    on the expanded validation against that repository root, refusing an
    ``npm [--prefix <dir>] run <script>`` row whose manifest lacks the script.
    Omitted, expansion stays a pure function of its inputs (provenance
    re-expansion depends on that); ``create_task`` always runs the same check.

    ``repo_root`` (NF-2026-00647), when given, adds ``outputs_to_create``: the
    required outputs absent from that canonical tree, which launch treats as
    outputs to create rather than read_first inputs (see ``split_read_first``).
    Omitted, the payload is byte-identical to before.

    ``windows_host`` (NF-2026-03068) only affects ``dart_flutter_with_tests``:
    flutter and dart cannot start in the Windows AppContainer, so on a Windows
    host (``None`` resolves via ``resolve_windows_host``) its two Flutter rows move to
    ``host_commands`` (argv lists the coordinator runs on the full candidate
    tree) and ``validation`` is empty; elsewhere the payload is unchanged.
    Provenance re-expansion passes the layout the stored card carries.

    ``repo_root`` also selects the JS runner (NF-2026-03075): a test path whose
    nearest ``package.json`` has a ``scripts.test`` and names jest, vitest or
    mocha runs as ``npm [--prefix <dir>] test -- <paths>``; every other JS/TS
    test keeps ``node --test``. ``js_package_dirs`` (test path -> package dir,
    ``""`` for the root) replaces that disk lookup; provenance re-expansion
    passes what the stored card's npm rows carry.
    """
    spec = resolve_template(template_id)
    caller_validated = spec.name == CALLER_VALIDATION_TEMPLATE_NAME
    dart = spec.name == DART_FLUTTER_TEMPLATE_NAME
    if (not caller_validated and validation is not None) or (
        spec.name not in _CARD_SCOPED_TEMPLATES and work_kind is not None
    ):
        raise TaskTemplateError("template_validation_not_caller_supplied")
    production = _bounded_paths(
        () if production_paths is None else production_paths, "production"
    )
    tests = _bounded_paths(() if test_paths is None else test_paths, "test")
    _enforce_scope(spec, production, tests)
    if set(production) & set(tests):
        raise TaskTemplateError("duplicate_path_across_fields")
    write_set: list[str] = [] if spec.read_only else [*production, *tests]
    if spec.name == "bugfix_with_regression" or caller_validated or dart:
        mandatory_default: Sequence[Any] = write_set
    elif spec.name == "test_only":
        mandatory_default = tests
    elif spec.name == "docs_change":
        mandatory_default = production
    else:
        mandatory_default = ()
    mandatory = _bounded_paths(
        mandatory_default
        if mandatory_changed_outputs is None
        else mandatory_changed_outputs,
        "mandatory_changed_output",
    )
    write_scope = set(write_set)
    for path in mandatory:
        if path not in write_scope:
            raise TaskTemplateError("mandatory_changed_output_out_of_scope")
    mandatory_set = set(mandatory)
    required_outputs = [path for path in write_set if path in mandatory_set]
    read_first: list[str] = []
    for field_name in spec.read_first_fields:
        read_first.extend(production if field_name == "production" else tests)
    host_commands: list[list[str]] = []
    if caller_validated:
        if not required_outputs:
            raise TaskTemplateError("caller_validation_requires_required_outputs")
        validation = _caller_validation_commands(validation, write_set)
    elif dart:
        validation = _dart_flutter_validation(write_set, required_outputs, work_kind)
        if resolve_windows_host(windows_host):
            host_commands = [split_command_argv(command) for command in validation]
            validation = []
    else:
        if js_package_dirs is None:
            js_package_dirs = (
                _js_package_dirs([p for p in tests if _is_node_path(p)], repo_root)
                if repo_root is not None
                else {}
            )
        validation = _validation_commands_for(
            spec, production, tests, js_package_dirs
        )
    if package_root is not None:
        check_validation_package_scripts(validation, package_root)
    resolved_title = spec.title if title is None else title
    if isinstance(resolved_title, str):
        resolved_title = clip_title(resolved_title.strip())[0]
    resolved_objective = spec.objective if objective is None else objective
    work_kind = _canonical_work_kind(
        spec.work_kind if work_kind is None else str(work_kind)
    )
    # NF-2026-03072: the Windows Dart layout keeps the roles the sandbox layout
    # gives the same rows, aligned one-to-one with host_commands.
    validation_roles = _validation_roles_for(
        work_kind, validation or [" ".join(argv) for argv in host_commands]
    )
    return {
        "schema_id": SCHEMA_ID,
        "template_id": spec.name,
        "template_full_id": (
            f"{spec.name}@{REGISTRY_VERSION_TOKEN}:{_definition_digest(spec)}"
        ),
        "registry_version": REGISTRY_VERSION,
        "definition_digest": _definition_digest(spec),
        "title": _bounded_text(resolved_title, "title", MAX_TITLE_LENGTH),
        "objective": _bounded_text(
            resolved_objective, "objective", MAX_OBJECTIVE_LENGTH
        ),
        "task_type": spec.task_type,
        "work_kind": work_kind,
        # The family the template DECLARES, before work_kind is flattened to
        # the behavioral-contract vocabulary. Additive: expanded_contract_digest
        # hashes an explicit field whitelist, which this key is not part of, so
        # every stored template provenance keeps authenticating unchanged.
        "skill_task_family": skill_task_family(spec.work_kind),
        "read_only": spec.read_only,
        "read_first": read_first,
        "allowed_writes": list(write_set),
        "required_outputs": required_outputs,
        "write_set": list(write_set),
        "validation": validation,
        "validation_roles": validation_roles,
        # NF-2026-03068: present only for the Windows-host Dart/Flutter layout;
        # outside ``expanded_contract_digest``'s whitelist, so every persisted
        # provenance keeps authenticating unchanged.
        **({"host_commands": host_commands} if host_commands else {}),
        **(
            {"minimality_contract": CANONICAL_MINIMALITY_CONTRACT}
            if not spec.read_only
            else {}
        ),
        # NF-2026-00647: additive and outside ``expanded_contract_digest``'s
        # whitelist, so persisted provenance keeps authenticating unchanged.
        **(
            {
                "outputs_to_create": planned_output_paths(
                    {"required_outputs": required_outputs}, repo_root
                )
            }
            if repo_root is not None
            else {}
        ),
    }


def expanded_contract_digest(
    card: Mapping[str, Any], *, trusted_legacy_definition_digest: str | None = None
) -> str:
    """Hash one canonical expanded payload shape.

    ``trusted_legacy_definition_digest`` is retained for API compatibility but
    is deliberately not an authority.  Legacy-v1 hashing is selected only for
    a complete, internally consistent persisted provenance record.
    """
    minimality_contract = card.get("minimality_contract")
    del trusted_legacy_definition_digest
    legacy_v1 = _authenticated_legacy_v1_provenance(card) is not None
    provenance = card.get("template_provenance")
    current_builtin_claim = False
    if isinstance(provenance, Mapping):
        name = provenance.get("template_name")
        if isinstance(name, str) and name in _TEMPLATE_SPECS:
            current_builtin_claim = provenance.get("definition_digest") == (
                _definition_digest(_TEMPLATE_SPECS[name])
            )
            embedded = provenance.get("expanded_contract")
            if (
                minimality_contract is None
                and current_builtin_claim
                and isinstance(embedded, Mapping)
            ):
                minimality_contract = embedded.get("minimality_contract")
    if (
        minimality_contract is None
        and not bool(card.get("read_only"))
        and not current_builtin_claim
    ):
        minimality_contract = CANONICAL_MINIMALITY_CONTRACT
    payload = {
        "allowed_writes": list(card.get("allowed_writes") or []),
        "read_first": list(card.get("read_first") or []),
        "read_only": bool(card.get("read_only")),
        "required_outputs": list(card.get("required_outputs") or []),
        "validation": list(card.get("validation") or []),
        "validation_roles": list(card.get("validation_roles") or []),
        "work_kind": str(card.get("work_kind") or "generic"),
    }
    if not legacy_v1:
        payload["minimality_contract"] = str(minimality_contract or "")
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


_READ_FIRST_LINE_RANGE = re.compile(
    r"\A(?P<path>.+?):(?P<start>[0-9]+)(?:-(?P<end>[0-9]+))?\Z"
)


def _read_first_entry_path(entry: Any) -> Any:
    """Strip one valid ``:N`` / ``:N-M`` line-range suffix from a read_first entry.

    NF-2026-01956: ``reject_review``'s ``read_first_amendment`` accepts read_first
    entries carrying a line-range suffix, so a card may legitimately declare
    ``docs/x.md:270-290``. A template expansion only ever emits bare paths, so
    the suffix is stripped before comparing. Only the exact grammar is
    stripped -- N and M positive integers with N <= M; anything else (``:abc``,
    ``:0``, ``:9-3``) is returned unchanged and therefore still fails closed.
    """
    if not isinstance(entry, str):
        return entry
    match = _READ_FIRST_LINE_RANGE.match(entry)
    if match is None:
        return entry
    start = int(match.group("start"))
    end_text = match.group("end")
    end = start if end_text is None else int(end_text)
    if start < 1 or end < start:
        return entry
    return match.group("path")


def _read_first_matches(declared: Any, expected: Any) -> bool:
    """Whether declared read_first equals an expansion's, modulo line ranges."""
    if not isinstance(declared, (list, tuple)) or not isinstance(
        expected, (list, tuple)
    ):
        return declared == expected
    return len(declared) == len(expected) and all(
        left == right or _read_first_entry_path(left) == right
        for left, right in zip(declared, expected)
    )


def _read_first_is_advisory(name: str, card: Mapping[str, Any]) -> bool:
    """Whether ``read_first`` is a reading hint rather than part of the template.

    NF-2026-03091: ``read_first`` widens no write scope and no gate. For
    ``custom_validation`` on an ordinary Python card -- a Python file in
    ``allowed_writes`` and only Python validation commands -- it is therefore
    kept as declared (an omitted one takes the template's own list) instead of
    having to equal ``allowed_writes``. Every other card keeps the exact match:
    the seven built-ins, and the non-Python cards that
    ``_auto_select_caller_validation`` classifies, which still require an
    omitted ``read_first``. The predicate reads only digest-bound card fields,
    so classification and launch authentication always agree on it.
    """
    if name != CALLER_VALIDATION_TEMPLATE_NAME:
        return False
    writes = card.get("allowed_writes") or []
    commands = card.get("validation") or []
    return (
        bool(commands)
        and any(_is_python_path(path) for path in writes)
        and all(
            isinstance(command, str) and _is_python_validation_command(command)
            for command in commands
        )
    )


_EXPECTED_LIST_MAX_CHARS = 240


def _expected_list_suffix(expected: Any) -> str:
    """`` (expected [...])`` for a list-valued mismatch, bounded; else empty."""
    if not isinstance(expected, (list, tuple)):
        return ""
    text = json.dumps(list(expected), ensure_ascii=True, separators=(",", ":"))
    if len(text) > _EXPECTED_LIST_MAX_CHARS:
        text = text[: _EXPECTED_LIST_MAX_CHARS - 3] + "..."
    return f" (expected {text})"


def _template_roles_match(declared: Any, expanded: Mapping[str, Any]) -> bool:
    """Whether a stored card's ``validation_roles`` match a fresh expansion.

    Exact, as always, with one named exception (NF-2026-03072): a
    ``dart_flutter_with_tests`` card in the Windows host layout (empty
    ``validation``, rows in ``host_commands``) stored before its roles aligned
    with ``host_commands`` carries ``[]``. That layout could only be created
    as generic work, and ``[]`` normalizes to exactly the all-``generic`` list
    a fresh expansion yields, so it still authenticates; any other role list
    must match exactly.
    """
    expected = list(expanded.get("validation_roles") or [])
    if declared == expected:
        return True
    return (
        expanded.get("template_id") == DART_FLUTTER_TEMPLATE_NAME
        and not expanded.get("validation")
        and isinstance(declared, (list, tuple))
        and not declared
        and bool(expected)
        and all(role == "generic" for role in expected)
    )


def _expansion_field_matches(field: str, declared: Any, expected: Any) -> bool:
    """Whether a persisted card field still matches a fresh template expansion.

    Every field but ``validation`` and ``read_first`` is compared exactly, as
    it always was. ``read_first`` is compared after stripping a valid
    ``:N``/``:N-M`` line-range suffix (see ``_read_first_entry_path``).

    ``validation`` is compared on the CANONICAL command instead, and the reason
    is measured: 435 persisted cards in this repository carry template
    provenance and a bare ``python`` head, the spelling
    ``_validation_commands_for`` emitted before ``COMMAND_PYTHON`` became
    ``python3``. A byte-exact comparison against a fresh expansion would
    de-authenticate every one of them -- and a de-authenticated template card
    fails ``_validate_required_outputs_contract`` at launch with
    ``required_outputs_invalid``. Their stored ``expanded_contract_digest`` is
    unaffected either way: it is computed from the card's OWN fields, never from
    a re-expansion, so nothing here weakens the digest.

    This is not a relaxation of authority. ``canonical_validation_command``
    folds only heads that the finalizer's own resolver already maps to one
    executable, so two commands that compare equal here select the same
    interpreter and the same file arguments. It cannot make a card authenticate
    against a template that validates different files, different flags, or a
    different tool.
    """
    if field == "read_first":
        return _read_first_matches(declared, expected)
    if field != "validation":
        return declared == expected
    if not isinstance(declared, (list, tuple)) or not isinstance(
        expected, (list, tuple)
    ):
        return declared == expected
    if len(declared) != len(expected):
        return False
    return all(
        canonical_validation_command(left) == canonical_validation_command(right)
        for left, right in zip(declared, expected)
    )


def _authenticated_legacy_v1_provenance(
    card: Mapping[str, Any],
) -> dict[str, Any] | None:
    provenance = card.get("template_provenance")
    if not isinstance(provenance, dict) or "minimality_contract" in card:
        return None
    try:
        validated = validate_template_provenance(provenance, expanded_card=card)
    except TaskTemplateError:
        return None
    name = validated["template_name"]
    if name not in _TEMPLATE_SPECS:
        return None
    spec = _TEMPLATE_SPECS[name]
    if validated["definition_digest"] != _legacy_definition_digest(spec):
        return None
    writes = list(card.get("allowed_writes") or [])
    input_paths = list(card.get("read_first") or []) if spec.read_only else writes
    production, tests = _partition_write_set(input_paths)
    try:
        expected = expand_template(
            name,
            production_paths=production,
            test_paths=tests,
            mandatory_changed_outputs=list(card.get("required_outputs") or []),
        )
    except TaskTemplateError:
        return None
    for field in (
        "allowed_writes",
        "read_first",
        "read_only",
        "required_outputs",
        "validation",
        "validation_roles",
        "work_kind",
    ):
        if not _expansion_field_matches(field, card.get(field), expected[field]):
            return None
    legacy_payload = {
        "allowed_writes": writes,
        "read_first": list(card.get("read_first") or []),
        "read_only": bool(card.get("read_only")),
        "required_outputs": list(card.get("required_outputs") or []),
        "validation": list(card.get("validation") or []),
        "validation_roles": list(card.get("validation_roles") or []),
        "work_kind": str(card.get("work_kind") or "generic"),
    }
    digest = hashlib.sha256(
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if validated["expanded_contract_digest"] != digest:
        return None
    return validated


def authenticated_template_name(card: Mapping[str, Any]) -> str | None:
    """The built-in template a stored card provably expands from, else ``None``.

    NF-2026-00463: the launcher selects the provider-free replay lane from this
    authenticated identity -- the card's ``template_provenance`` validated by
    ``validate_template_provenance`` against the card's OWN expanded contract
    (definition digest plus expanded-contract digest) -- never from a look-alike
    field such as ``work_kind`` alone. Absent, forged or drifted provenance, and
    the audited custom escape, return ``None``.
    """
    provenance = card.get("template_provenance")
    if not isinstance(provenance, dict):
        return None
    try:
        validated = validate_template_provenance(dict(provenance), expanded_card=card)
    except TaskTemplateError:
        return None
    name = validated.get("template_name")
    return name if isinstance(name, str) and name in _TEMPLATE_SPECS else None


def _authenticated_current_provenance(
    card: Mapping[str, Any],
) -> dict[str, Any] | None:
    provenance = card.get("template_provenance")
    if not isinstance(provenance, dict):
        return None
    if "minimality_contract" not in card:
        return _authenticated_legacy_v1_provenance(card)
    try:
        validated = validate_template_provenance(provenance, expanded_card=card)
    except TaskTemplateError:
        return None
    name = validated["template_name"]
    if name not in _TEMPLATE_SPECS:
        return None
    writes = list(card.get("allowed_writes") or [])
    spec = _TEMPLATE_SPECS[name]
    if spec.name in _CARD_SCOPED_TEMPLATES:
        expansion_inputs = _card_scoped_inputs(spec.name, card)
    else:
        input_paths = (
            list(card.get("read_first") or []) if spec.read_only else writes
        )
        production, tests = _partition_write_set(input_paths)
        expansion_inputs = {
            "production_paths": production,
            "test_paths": tests,
            "mandatory_changed_outputs": list(card.get("required_outputs") or []),
            # NF-2026-03075: the JS runner choice is read back from the card.
            "js_package_dirs": _stored_js_package_dirs(card.get("validation")),
        }
    try:
        expected = expand_template(name, **expansion_inputs)
    except TaskTemplateError:
        return None
    fields = (
        "allowed_writes",
        "read_first",
        "read_only",
        "required_outputs",
        "validation",
        "validation_roles",
        "work_kind",
        "minimality_contract",
    )
    for field in fields:
        if field == "validation_roles" and _template_roles_match(card.get(field), expected):
            continue
        # NF-2026-03091: an advisory read_first is not re-derived from the
        # expansion. It stays bound by the embedded expanded_contract equality
        # and the expanded_contract_digest checked above and below, so editing
        # it after creation (outside the audited amendment path, which re-binds
        # the provenance) still de-authenticates the card.
        if (
            field == "read_first"
            and isinstance(card.get(field), (list, tuple))
            and _read_first_is_advisory(name, card)
        ):
            continue
        if not _expansion_field_matches(field, card.get(field), expected.get(field)):
            return None
    if validated["expanded_contract_digest"] != expanded_contract_digest(card):
        return None
    return validated


class _BoundTemplateProvenance(dict[str, Any]):
    """Ephemeral provenance carrying its independently expanded source card."""

    def __init__(self, payload: Mapping[str, Any], expanded_card: Mapping[str, Any]):
        super().__init__(payload)
        self.expanded_card = dict(expanded_card)


def template_provenance_payload(
    card: Mapping[str, Any], *, classification_reason: str
) -> dict[str, Any]:
    if not isinstance(classification_reason, str) or not classification_reason.strip():
        raise TaskTemplateError("classification_reason_invalid")
    name = str(card.get("template_id") or "")
    digest = str(card.get("definition_digest") or "")
    version = int(card.get("registry_version") or REGISTRY_VERSION)
    payload = {
        "schema_id": PROVENANCE_SCHEMA_ID,
        "template_name": name,
        "template_full_id": str(
            card.get("template_full_id") or f"{name}@v{version}:{digest}"
        ),
        "registry_version": version,
        "definition_digest": digest,
        "classification_reason": classification_reason.strip(),
        "expanded_contract_digest": expanded_contract_digest(card),
    }
    if name in _TEMPLATE_SPECS:
        payload["expanded_contract"] = {
            field: card.get(field)
            for field in (
                "allowed_writes",
                "read_first",
                "read_only",
                "required_outputs",
                "validation",
                "validation_roles",
                "work_kind",
                "minimality_contract",
            )
        }
        return _BoundTemplateProvenance(payload, card)
    return payload


def _validated_validation_token(token: str) -> None:
    path_token = token
    if "::" in token:
        path_token, selector = token.split("::", 1)
        if (
            not path_token
            or not selector
            or ":" in path_token
            or selector.startswith(":")
            or selector.endswith(":")
        ):
            raise TaskTemplateError("invalid_validation_path_unsafe_token")
        for part in selector.split("::"):
            if not part or not _PYTEST_NODEID_SELECTOR_RE.fullmatch(part):
                raise TaskTemplateError("invalid_validation_path_unsafe_token")
    _validated_path(path_token, "validation")


_EMBEDDED_PATH_TOKEN_CHARS = 200


# NF-2026-02448: where tree preparation belongs instead of a path-laden check.
# NF-2026-02638: a literal (no workspace_prepare import at module load); the
# test suite pins it against workspace_prepare.CONFIG_RELATIVE_PATH/CONFIG_KEY.
EMBEDDED_PATH_PREPARE_REMEDY = (
    "tree preparation belongs in .aiworkhub/config/project.json workspace_prepare"
)


def _embedded_path_refusal(
    token: str, reason: str, *, head: bool = False
) -> TaskTemplateError:
    """``invalid_validation_embedded_path:<token>:<reason>`` (NF-2026-02166).

    An absolute executable head stays refused by design; the message then also
    names the ``toolchains.json`` registration that makes the bare name usable.
    The remedy is purely lexical (no filesystem access on the caller's token)
    and is added only for a token within the bound, so the text stays bounded.
    Every refusal then ends with ``EMBEDDED_PATH_PREPARE_REMEDY`` (NF-2026-02448):
    a repo command that prepares the tree is the ``workspace_prepare`` hook,
    not a validation command.  The reason prefix is unchanged.
    """
    text = (
        f"invalid_validation_embedded_path:{token[:_EMBEDDED_PATH_TOKEN_CHARS]}:{reason}"
    )
    if (
        head
        and reason == "invalid_validation_path_absolute"
        and len(token) <= _EMBEDDED_PATH_TOKEN_CHARS
    ):
        from pathlib import PurePosixPath

        from .toolchain_registry import REGISTRY_RELATIVE_PATH
        from .validation_spawn_diagnosis import _install_root, registry_entry_remedy

        pure = PurePosixPath(token.replace("\\", "/"))
        text += (
            f"; register the bare name in {REGISTRY_RELATIVE_PATH.as_posix()}: "
            + registry_entry_remedy(pure.name, _install_root(pure).as_posix())
        )
    return TaskTemplateError(text + "; " + EMBEDDED_PATH_PREPARE_REMEDY)


def validate_custom_validation_roles(
    validation: Any, validation_roles: Any
) -> None:
    if isinstance(validation, (str, bytes)) or (
        validation is not None and not isinstance(validation, (list, tuple))
    ):
        raise TaskTemplateError("invalid_validation_not_string")
    if isinstance(validation_roles, (str, bytes)) or (
        validation_roles is not None and not isinstance(validation_roles, (list, tuple))
    ):
        raise TaskTemplateError("invalid_validation_roles_not_string")
    if validation is not None and len(validation) > MAX_PATHS_PER_FIELD:
        raise TaskTemplateError("invalid_validation")
    if validation_roles is not None and len(validation_roles) > MAX_PATHS_PER_FIELD:
        raise TaskTemplateError("invalid_validation_roles")
    # NF-2026-01017: ``-DNAME=<abs>`` beneath a bound card read_root is a host
    # toolchain path, not a repo path; no bound root keeps it refused.
    from .validation_argv_paths import host_define_beneath_read_root

    for item in () if validation is None else validation:
        if not isinstance(item, str):
            raise TaskTemplateError("invalid_validation_not_string")
        tokens = split_command_argv(item)
        msbuild_switches = bool(tokens) and (
            tokens[0].rsplit("/", 1)[-1].lower().removesuffix(".exe")
            in _MSBUILD_SWITCH_HEADS
        )
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if token == _INCLUDE_ROOT_OPTION:
                # Separated include root (``-I dir``): the next token is the real
                # path operand and is validated exactly like the joined ``-Idir``
                # payload. A dangling ``-I`` or one whose operand is itself an
                # option is malformed and rejected, never silently skipped.
                if index >= len(tokens) or tokens[index].startswith("-"):
                    raise _embedded_path_refusal(token, "include_root_operand_missing")
                payload = tokens[index]
                index += 1
            elif token.startswith(_INCLUDE_ROOT_OPTION):
                # Joined include root (``-Idir``): validate only the path payload
                # so it matches the separated ``-I dir`` form exactly.
                payload = token[len(_INCLUDE_ROOT_OPTION) :]
            elif not token or not _is_path_like_token(token):
                continue
            elif host_define_beneath_read_root(token):
                continue
            elif (
                msbuild_switches
                and index > 1
                and _MSBUILD_SWITCH_RE.fullmatch(token)
                and ".." not in token
            ):
                continue
            else:
                payload = token
                # A validation directory operand may have one terminal slash.
                # Do not alter executable/include-root/node-id or card path rules,
                # original length limits, or the argv spelling eventually executed.
                if index > 1 and len(payload) <= MAX_PATH_LENGTH and "::" not in payload and payload.endswith("/"):
                    payload = payload[:-1]
            try:
                _validated_validation_token(payload)
            except TaskTemplateError as exc:
                raise _embedded_path_refusal(
                    payload, str(exc), head=index == 1 and payload == token
                ) from exc
    for item in () if validation_roles is None else validation_roles:
        if not isinstance(item, str):
            raise TaskTemplateError("invalid_validation_roles_not_string")


def reject_unchanged_public_test_outputs(
    allow_unchanged: Sequence[Any], required_outputs: Sequence[Any]
) -> None:
    required = {
        _canonical_repo_relative_path(item).lower()
        for item in required_outputs
        if isinstance(item, str)
    }
    required.discard("")
    for item in allow_unchanged:
        if not isinstance(item, str):
            raise TaskTemplateError("unchanged_required_public_test_output")
        normalized = _canonical_repo_relative_path(item).lower()
        if _is_public_test_path(normalized) and normalized in required:
            raise TaskTemplateError("unchanged_required_public_test_output")


# ---------------------------------------------------------------------------
# Zero-validation gate.
#
# The test gate used to be opt-in: a card that declared no validation commands
# ran zero tests and still reached ``review_ready`` with
# ``deterministic_verification.evidence_verdict.nothing_measured = true``.  A
# positive measured failure is short-circuited before a reviewer launch, but
# "we did not measure" deliberately falls through to a full review, so a card
# with nothing declared bypassed both gates.
#
# Every card now either declares validation commands or carries ONE explicit
# named exemption token.  The exemption is a name, never an absence: an empty
# list, an empty string or any non-string is refused, so a card can never
# become exempt by declaring nothing.
#
# There is exactly one legitimate reason, taken from the code rather than
# guessed.  A card with a write scope always has something to measure.  A
# read-only card with no write scope has nothing to run: that is the
# ``read_only_analysis`` template (the only registry template whose spec
# generates no pytest, lint or diff-check command), and it is also the exact
# shape every ``quality_review`` reviewer child is created with.  Reviewer
# children reach ``create_task`` classified as ``read_only_analysis`` with
# ``read_only=True`` and empty ``allowed_writes``/``required_outputs``, so
# naming this one exemption keeps every reviewer launch working.
#
# ``docs_change`` and ``validation_replay`` need no exemption and get none:
# ``docs_change`` always emits ``git diff --check`` and ``validation_replay``
# requires test paths, so neither can expand to an empty command list.
#
# Measured 2026-09-07 against the 4,628 cards in .aiworkhub/tasking/
# task_queue.sqlite: 1,607 declare validation, 2,982 empty-validation cards
# match this exemption (2,930 of them reviewer children), and 39 (0.84%) do
# not.  All 39 are legacy rows created before the ``read_only`` field existed
# and all 39 are already terminal (22 archived, 9 superseded, 8 finished); no
# pending or in-flight card is refused.
VALIDATION_EXEMPTION_READ_ONLY = "read_only_no_write_scope"
# NF-2026-03068: a writable card whose checks cannot run in the worker sandbox
# (flutter/dart in the Windows AppContainer) declares them as ``host_commands``,
# which the coordinator runs on the full candidate tree; accept refuses anything
# but a passed host stage (``host_validation_stage.accept_gate``). The
# precondition is a non-empty, already validated ``host_commands`` list;
# ``host_sweep`` alone does not qualify.
VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY = "host_commands_only"
VALIDATION_EXEMPTIONS: tuple[str, ...] = (
    VALIDATION_EXEMPTION_READ_ONLY,
    VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY,
)


def resolve_validation_exemption(
    *,
    validation: Any,
    read_only: Any,
    allowed_writes: Any,
    required_outputs: Any,
    declared: Any = None,
    host_commands: Any = None,
) -> str | None:
    """Name why a card may reach review with nothing measured, or fail closed.

    Returns ``None`` when the card declares validation commands, the exact
    exemption token when the card legitimately has nothing to run, and raises
    ``TaskTemplateError`` with a stable reason otherwise.  ``declared`` is an
    optional caller-supplied token; when omitted the exemption is derived from
    the card's own explicit ``read_only``/write-scope declarations and stamped
    on the card by name, so the reason a card measured nothing is always
    readable downstream instead of being inferred from an empty list.

    ``host_commands`` is the card's validated host-stage argv list (see
    ``host_validation_stage.card_host_fields``); a non-empty list makes an
    otherwise writable card ``host_commands_only`` (NF-2026-03068).
    """
    declared_given = declared is not None
    if declared_given and (not isinstance(declared, str) or not declared.strip()):
        # An empty list, an empty string, ``False`` and ``0`` are all absences,
        # not names.  Refusing them here is what stops "declare nothing" from
        # quietly becoming "exempt from everything".
        raise TaskTemplateError("invalid_validation_exemption_not_named")
    if validation:
        if declared_given:
            raise TaskTemplateError("validation_exemption_with_validation")
        return None
    eligible = (
        read_only is True
        and not list(allowed_writes or [])
        and not list(required_outputs or [])
    )
    host_eligible = isinstance(host_commands, (list, tuple)) and bool(host_commands)
    if declared_given:
        token = declared.strip()
        if token not in VALIDATION_EXEMPTIONS:
            raise TaskTemplateError("unknown_validation_exemption")
        if token == VALIDATION_EXEMPTION_READ_ONLY and not eligible:
            raise TaskTemplateError("validation_exemption_precondition_unmet")
        if token == VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY and not host_eligible:
            raise TaskTemplateError("validation_exemption_precondition_unmet")
        return token
    if eligible:
        return VALIDATION_EXEMPTION_READ_ONLY
    if host_eligible:
        return VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY
    raise TaskTemplateError("validation_required")


def validate_template_provenance(
    payload: Any,
    *,
    expanded_card: Mapping[str, Any] | None = None,
    read_roots: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Bind the card's validated ``read_roots`` (NF-2026-01017), then validate.

    The roots authorize ``-DNAME=<abs>`` host toolchain paths beneath them
    for exactly this validation; with none, every absolute path stays refused.
    """
    from .validation_argv_paths import declared_read_roots

    with declared_read_roots(read_roots):
        return _validate_template_provenance_unbound(
            payload, expanded_card=expanded_card
        )


def _validate_template_provenance_unbound(
    payload: Any,
    *,
    expanded_card: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate provenance and bind built-ins to their exact expanded card.

    Built-in provenance is not self-authenticating: its expanded digest must be
    checked against the card fields it claims to describe.  Passing that card
    also enables the explicitly supported legacy-v1 upgrade path; callers no
    longer need a private compatibility flag.
    """
    if not isinstance(payload, dict):
        raise TaskTemplateError("template_provenance_invalid")
    if expanded_card is None and isinstance(payload, _BoundTemplateProvenance):
        expanded_card = payload.expanded_card
    required = (
        "schema_id",
        "template_name",
        "template_full_id",
        "registry_version",
        "definition_digest",
        "classification_reason",
        "expanded_contract_digest",
    )
    if any(key not in payload for key in required):
        raise TaskTemplateError("template_provenance_invalid")
    name = payload["template_name"]
    full_id = payload["template_full_id"]
    version = payload["registry_version"]
    definition_digest = payload["definition_digest"]
    reason = payload["classification_reason"]
    expanded_digest = payload["expanded_contract_digest"]
    if payload["schema_id"] != PROVENANCE_SCHEMA_ID:
        raise TaskTemplateError("template_provenance_schema_mismatch")
    if not isinstance(name, str) or not name:
        raise TaskTemplateError("template_provenance_invalid")
    if not isinstance(full_id, str) or not full_id:
        raise TaskTemplateError("template_provenance_invalid")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise TaskTemplateError("template_provenance_invalid")
    if not isinstance(definition_digest, str) or not _HEX64_RE.fullmatch(
        definition_digest
    ):
        raise TaskTemplateError("template_provenance_invalid")
    if not isinstance(reason, str) or not reason.strip():
        raise TaskTemplateError("classification_reason_invalid")
    if not isinstance(expanded_digest, str) or not _HEX64_RE.fullmatch(
        expanded_digest
    ):
        raise TaskTemplateError("template_provenance_invalid")
    expected_full_id = f"{name}@v{version}:{definition_digest}"
    if full_id != expected_full_id:
        raise TaskTemplateError("template_provenance_identity_mismatch")
    if name == CUSTOM_TEMPLATE_NAME:
        if version != REGISTRY_VERSION:
            raise TaskTemplateError("template_version_stale")
        embedded_contract = payload.get("expanded_contract")
        if expanded_card is None or not isinstance(embedded_contract, Mapping):
            raise TaskTemplateError("template_expanded_contract_required")
        bound_contract = {
            field: expanded_card.get(field)
            for field in (
                "allowed_writes",
                "read_first",
                "read_only",
                "required_outputs",
                "validation",
                "validation_roles",
                "work_kind",
                "minimality_contract",
            )
        }
        if dict(embedded_contract) != bound_contract:
            raise TaskTemplateError("template_expanded_contract_mismatch")
        digest_card = dict(expanded_card)
        digest_card.pop("template_provenance", None)
        if expanded_digest != expanded_contract_digest(digest_card):
            raise TaskTemplateError("template_expanded_contract_mismatch")
        canonical_definition = {
            "name": CUSTOM_TEMPLATE_NAME,
            "registry_version": REGISTRY_VERSION,
            "escape": AUDITED_CUSTOM_ESCAPE,
            "expanded_contract_digest": expanded_digest,
        }
        canonical_digest = hashlib.sha256(
            json.dumps(
                canonical_definition, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        if definition_digest != canonical_digest:
            raise TaskTemplateError("template_digest_mismatch")
        if reason != "audited_custom_escape":
            raise TaskTemplateError("template_provenance_invalid")
        return {
            "schema_id": PROVENANCE_SCHEMA_ID,
            "template_name": name,
            "template_full_id": full_id,
            "registry_version": version,
            "definition_digest": definition_digest,
            "classification_reason": reason,
            "expanded_contract_digest": expanded_digest,
            "expanded_contract": dict(embedded_contract),
        }
    if name not in _TEMPLATE_SPECS:
        raise TaskTemplateError("template_unknown")
    spec = _TEMPLATE_SPECS[name]
    current_digest = _definition_digest(spec)
    legacy_digest = _legacy_definition_digest(spec)
    is_current = version == REGISTRY_VERSION and definition_digest == current_digest
    is_legacy = (
        version == _LEGACY_REGISTRY_VERSION
        and definition_digest == legacy_digest
    )
    if not is_current and not is_legacy:
        if version not in {REGISTRY_VERSION, _LEGACY_REGISTRY_VERSION}:
            raise TaskTemplateError("template_version_stale")
        raise TaskTemplateError("template_digest_mismatch")
    embedded_contract = payload.get("expanded_contract")
    if expanded_card is None:
        raise TaskTemplateError("template_expanded_contract_required")
    if (
        embedded_contract is not None
        and embedded_contract
        != {
            field: expanded_card.get(field)
            for field in embedded_contract
        }
    ):
        raise TaskTemplateError("template_expanded_contract_mismatch")
    digest_payload = {
        "allowed_writes": list(expanded_card.get("allowed_writes") or []),
        "read_first": list(expanded_card.get("read_first") or []),
        "read_only": bool(expanded_card.get("read_only")),
        "required_outputs": list(expanded_card.get("required_outputs") or []),
        "validation": list(expanded_card.get("validation") or []),
        "validation_roles": list(expanded_card.get("validation_roles") or []),
        "work_kind": str(expanded_card.get("work_kind") or "generic"),
    }

    def _canonical_expanded_digest(include_minimality: bool) -> str:
        payload = dict(digest_payload)
        if include_minimality:
            minimality = expanded_card.get("minimality_contract")
            if minimality is None and not payload["read_only"]:
                minimality = CANONICAL_MINIMALITY_CONTRACT
            payload["minimality_contract"] = str(minimality or "")
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    # A read-only template's current and legacy definition digests coincide, so
    # ``is_current`` and ``is_legacy`` can both hold for one authentic receipt.
    # The current registry hashes the empty minimality contract into the
    # expansion while the pre-minimality legacy registry omitted it. Authenticate
    # against the format each identity actually claims -- current (with the
    # minimality contract) or legacy (without) -- instead of dropping minimality
    # whenever the legacy digest merely happens to match. A forged expansion that
    # matches neither format still fails closed.
    authenticated = (
        is_current and expanded_digest == _canonical_expanded_digest(True)
    ) or (is_legacy and expanded_digest == _canonical_expanded_digest(False))
    if not authenticated:
        raise TaskTemplateError("template_expanded_contract_mismatch")
    validated = {
        "schema_id": PROVENANCE_SCHEMA_ID,
        "template_name": name,
        "template_full_id": full_id,
        "registry_version": version,
        "definition_digest": definition_digest,
        "classification_reason": reason.strip(),
        "expanded_contract_digest": expanded_digest,
    }
    if embedded_contract is not None:
        validated["expanded_contract"] = embedded_contract
    return validated


def _partition_write_set(paths: Sequence[str]) -> tuple[list[str], list[str]]:
    production: list[str] = []
    tests: list[str] = []
    for path in paths:
        if _looks_like_test_path(path):
            tests.append(path)
        else:
            production.append(path)
    return production, tests


def _caller_validation_inputs(card: Mapping[str, Any]) -> dict[str, Any]:
    """Expansion inputs that reproduce a caller-validated card from its fields.

    The write scope is passed as ONE field in declared order (a language-neutral
    card has no Python/Node test partition to impose), and validation and work
    kind are the card's own. Classification and launch authentication both use
    this, so the two can never re-expand the same card differently.
    """
    return {
        "production_paths": list(card.get("allowed_writes") or []),
        "mandatory_changed_outputs": list(card.get("required_outputs") or []),
        "validation": list(card.get("validation") or []),
        "work_kind": card.get("work_kind") or "generic",
    }


def _card_scoped_inputs(name: str, card: Mapping[str, Any]) -> dict[str, Any]:
    """Expansion inputs for a template whose scope and work kind are the card's.

    The Dart/Flutter template derives its own validation, so it gets the
    caller-validated inputs minus ``validation``.  Its layout is read from the
    card itself, never from the host running the check (NF-2026-03068): an
    empty ``validation`` is the Windows host layout (the Flutter rows live in
    ``host_commands``), anything else the sandbox layout.  A card stored before
    that change, or created on another platform, therefore re-expands to
    exactly what it carries on every host.
    """
    inputs = _caller_validation_inputs(card)
    if name == DART_FLUTTER_TEMPLATE_NAME:
        inputs["windows_host"] = not inputs.pop("validation")
    return inputs


def _custom_escape_provenance(card: Mapping[str, Any]) -> dict[str, Any]:
    expanded_digest = expanded_contract_digest(card)
    payload = {
        "name": CUSTOM_TEMPLATE_NAME,
        "registry_version": REGISTRY_VERSION,
        "escape": AUDITED_CUSTOM_ESCAPE,
        "expanded_contract_digest": expanded_digest,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_id": PROVENANCE_SCHEMA_ID,
        "template_name": CUSTOM_TEMPLATE_NAME,
        "template_full_id": f"{CUSTOM_TEMPLATE_NAME}@{REGISTRY_VERSION_TOKEN}:{digest}",
        "registry_version": REGISTRY_VERSION,
        "definition_digest": digest,
        "classification_reason": "audited_custom_escape",
        "expanded_contract_digest": expanded_digest,
        "expanded_contract": {
            field: card.get(field)
            for field in (
                "allowed_writes",
                "read_first",
                "read_only",
                "required_outputs",
                "validation",
                "validation_roles",
                "work_kind",
                "minimality_contract",
            )
        },
    }


def classify_task_card(
    *, read_roots: Sequence[str] | None = None, **fields: Any
) -> dict[str, Any]:
    """Classify a card with its validated ``read_roots`` bound (NF-2026-01017).

    ``fields`` are exactly :func:`_classify_task_card_unbound`'s keywords.
    """
    from .validation_argv_paths import declared_read_roots

    with declared_read_roots(read_roots):
        return _classify_task_card_unbound(**fields)


def _classify_task_card_unbound(
    *,
    allowed_writes: Sequence[str],
    required_outputs: Sequence[str],
    validation: Sequence[str],
    validation_roles: Sequence[str] | None = None,
    work_kind: str = "generic",
    read_only: bool = False,
    read_first: Sequence[str] | None = None,
    allow_unchanged_required_outputs: Sequence[str] | None = None,
    custom_escape: str | None = None,
    template_provenance: Mapping[str, Any] | None = None,
    minimality_contract: str | None = None,
) -> dict[str, Any]:
    validate_custom_validation_roles(validation, validation_roles)
    writes = list(allowed_writes)
    outputs = list(required_outputs)
    commands = list(validation)
    roles = list(validation_roles or [])
    first = list(read_first or [])
    unchanged = (
        ()
        if allow_unchanged_required_outputs is None
        else allow_unchanged_required_outputs
    )
    reject_unchanged_public_test_outputs(unchanged, outputs)
    production, tests = _partition_write_set(writes)
    has_python = any(_is_python_path(path) for path in writes)
    has_node = any(_is_node_path(path) for path in writes)
    candidates: list[tuple[str, str]] = []
    if has_python and has_node:
        candidates.append(
            ("cross_boundary_bugfix", "compatible_cross_boundary_bugfix")
        )
    if work_kind == "bugfix":
        candidates.append(
            ("bugfix_with_regression", "compatible_bugfix_with_regression")
        )
    if (
        work_kind in {"generic", "implementation"}
        and has_python
        and not has_node
        and production
        and tests
        and not read_only
    ):
        candidates.append(
            (
                "implementation_with_tests",
                "compatible_generic_python_production_plus_test",
            )
        )
    seen = {name for name, _reason in candidates}
    for name in TEMPLATE_IDS:
        if name not in seen:
            candidates.append((name, f"compatible_{name}"))
    # Tried strictly after the seven built-ins, so every card one of them
    # classifies keeps exactly the identity it had before. A Dart card tries
    # the Dart/Flutter template (NF-2026-02258) before the generic fallback.
    from .dart_project import is_dart_path  # Lazy: NF-2026-01988 import budget.

    if any(is_dart_path(path) for path in writes):
        candidates.append((DART_FLUTTER_TEMPLATE_NAME, "compatible_dart_flutter_with_tests"))
    candidates.append(
        (CALLER_VALIDATION_TEMPLATE_NAME, "compatible_caller_supplied_validation")
    )
    card_view = {
        "allowed_writes": writes,
        "required_outputs": outputs,
        "validation": commands,
        "validation_roles": roles,
        "work_kind": work_kind,
        "read_only": read_only,
        "read_first": first,
    }
    if minimality_contract is not None:
        card_view["minimality_contract"] = minimality_contract
    if template_provenance is not None:
        card_view["template_provenance"] = template_provenance
        if template_provenance.get("template_name") == CUSTOM_TEMPLATE_NAME:
            if custom_escape != AUDITED_CUSTOM_ESCAPE:
                raise TaskTemplateError(
                    f"custom_escape_invalid:custom_template_escape expected "
                    f"{AUDITED_CUSTOM_ESCAPE!r}, got {custom_escape!r}"
                )
            return validate_template_provenance(
                dict(template_provenance), expanded_card=card_view
            )
        authenticated = _authenticated_current_provenance(card_view)
        if authenticated is None:
            authenticated = _authenticated_legacy_v1_provenance(card_view)
        if authenticated is None:
            raise TaskTemplateError("template_legacy_identity_invalid")
        return authenticated
    closest_template: str | None = None
    closest_field: str | None = None
    closest_expected: Any = None
    closest_rank = -1
    field_rank = {
        "expand_error": 0,
        "allowed_writes": 1,
        "required_outputs": 2,
        "validation": 3,
        "read_only": 4,
        "work_kind": 5,
        "read_first": 6,
        "validation_roles": 7,
        "minimality_contract": 8,
    }
    for name, reason in candidates:
        try:
            if name in _CARD_SCOPED_TEMPLATES:
                expanded = expand_template(
                    name, **_card_scoped_inputs(name, card_view)
                )
            else:
                expanded = expand_template(
                    name,
                    production_paths=production,
                    test_paths=tests,
                    mandatory_changed_outputs=outputs,
                    js_package_dirs=_stored_js_package_dirs(commands),
                )
        except TaskTemplateError:
            rank = field_rank["expand_error"]
            if rank > closest_rank:
                closest_template, closest_field, closest_rank = name, "expand_error", rank
                closest_expected = None
            continue
        if (
            expanded["allowed_writes"] != writes
            or expanded["required_outputs"] != outputs
            or expanded["validation"] != commands
            or expanded["read_only"] is not read_only
        ):
            bad_field = (
                "allowed_writes"
                if expanded["allowed_writes"] != writes
                else "required_outputs"
                if expanded["required_outputs"] != outputs
                else "validation"
                if expanded["validation"] != commands
                else "read_only"
            )
            rank = field_rank[bad_field]
            if rank > closest_rank:
                closest_template, closest_field, closest_rank = name, bad_field, rank
                closest_expected = expanded[bad_field]
            continue
        if (
            name in _CARD_SCOPED_TEMPLATES
            and expanded["work_kind"] != work_kind
        ):
            # Launch re-expands this card and compares work_kind exactly, so a
            # non-canonical declared kind must not classify here and then fail
            # authentication later.
            rank = field_rank["work_kind"]
            if rank > closest_rank:
                closest_template, closest_field, closest_rank = name, "work_kind", rank
                closest_expected = expanded["work_kind"]
            continue
        # NF-2026-03091: read_first is a reading hint for custom_validation (see
        # _read_first_is_advisory), so a declared list is kept as declared and
        # an omitted one takes the template's own.
        read_first_advisory = _read_first_is_advisory(name, card_view)
        if not read_first_advisory and not _read_first_matches(
            first, list(expanded["read_first"])
        ):
            rank = field_rank["read_first"]
            if rank > closest_rank:
                closest_template, closest_field, closest_rank = name, "read_first", rank
                closest_expected = list(expanded["read_first"])
            continue
        if not _template_roles_match(roles, expanded):
            rank = field_rank["validation_roles"]
            if rank > closest_rank:
                closest_template, closest_field, closest_rank = name, "validation_roles", rank
                closest_expected = list(expanded.get("validation_roles") or [])
            continue
        if (
            minimality_contract is not None
            and minimality_contract != expanded.get("minimality_contract")
        ):
            rank = field_rank["minimality_contract"]
            if rank > closest_rank:
                closest_template, closest_field, closest_rank = name, "minimality_contract", rank
                closest_expected = None
            continue
        stored = dict(card_view)
        if read_first_advisory and not first:
            stored["read_first"] = list(expanded["read_first"])
        for field in (
            "template_id",
            "template_full_id",
            "registry_version",
            "definition_digest",
            "minimality_contract",
        ):
            if field in expanded:
                stored[field] = expanded[field]
        return template_provenance_payload(stored, classification_reason=reason)
    escape = "" if custom_escape is None else custom_escape
    if escape == AUDITED_CUSTOM_ESCAPE:
        # NF-2026-00772: no template matched (that path already enforces its
        # own required_outputs contract, empty-permitting only for the exact
        # templates that declare it -- e.g. implementation_with_tests), so
        # the audited escape is the sole remaining authority over this card.
        # It must not silently smuggle through a writable card nothing is
        # ever required to prove changed; a read-only card legitimately has
        # no required_outputs, but read_only can never be inferred here.
        if not read_only and not outputs:
            raise TaskTemplateError(
                "custom_escape_writable_requires_required_outputs"
            )
        return _custom_escape_provenance(card_view)
    if escape:
        raise TaskTemplateError(
            f"custom_escape_invalid:custom_template_escape expected "
            f"{AUDITED_CUSTOM_ESCAPE!r}, got {escape!r}"
        )
    auto_selected = _auto_select_caller_validation(
        card_view, minimality_contract=minimality_contract
    )
    if auto_selected is not None:
        return auto_selected
    message = (
        f"template_unclassified:no registered template matched; closest "
        f"{closest_template}: {closest_field} differs"
        f"{_expected_list_suffix(closest_expected)}; or pass "
        f"custom_template_escape='audited_custom_unclassified'"
    )
    raise TaskTemplateError(message[:512])


# Suffixes that keep a card on the Python classification path: a card touching
# any of them never auto-selects the language-neutral template (NF-2026-01015).
_PYTHON_SOURCE_SUFFIXES: tuple[str, ...] = (".py", ".pyi")
# Normalized validation heads (basename, lowercase, ``.exe`` stripped) that keep
# a card on the Python classification path: a non-Python placeholder write with
# Python-driven validation is a Python card and still fails closed. Python test
# runners/launchers (uv, poetry, tox, nox, coverage, py.test) count as Python.
_PYTHON_VALIDATION_HEADS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "pythonw",
        "py",
        "pytest",
        "py.test",
        "uv",
        "poetry",
        "tox",
        "nox",
        "coverage",
        "{python}",
        COMMAND_PYTHON,
    }
)
_PYTHON_VERSIONED_HEAD_RE = re.compile(r"pythonw?[0-9]+(?:\.[0-9]+)*")
_ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
AUTO_CALLER_VALIDATION_REASON = "auto_selected_custom_validation_non_python_card"


def _normalized_command_head(token: str) -> str:
    """Basename of an argv token, lowercased with any ``.exe`` suffix removed.

    Both ``/`` and ``\\`` separate path components so POSIX and Windows
    spellings normalize identically on every host.
    """
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def _is_python_validation_command(command: str) -> bool:
    """Whether a validation command is driven by a Python interpreter/pytest.

    Leading ``env`` (any path spelling, e.g. ``/usr/bin/env``) and
    ``NAME=value`` assignments are skipped; the head is then normalized by
    ``_normalized_command_head``. An unparseable or empty command is treated
    as Python (fail closed).
    """
    try:
        tokens = split_command_argv(command)
    except (TaskTemplateError, ValueError):
        return True
    index = 0
    while index < len(tokens) and (
        _normalized_command_head(tokens[index]) == "env"
        or _ENV_ASSIGNMENT_RE.fullmatch(tokens[index])
    ):
        index += 1
    # An env option (-i, -u NAME, -S "...") hides the real head: fail closed.
    if index >= len(tokens) or tokens[index].startswith("-"):
        return True
    head = _normalized_command_head(tokens[index])
    return head in _PYTHON_VALIDATION_HEADS or bool(
        _PYTHON_VERSIONED_HEAD_RE.fullmatch(head)
    )


def _auto_select_caller_validation(
    card_view: Mapping[str, Any], *, minimality_contract: str | None
) -> dict[str, Any] | None:
    """Classify an unmatched non-Python card to ``custom_validation``.

    NF-2026-01015: a hosted C++/CMake (or any other non-Python) card matches
    no built-in template only because it declares no ``read_first`` and no
    ``validation_roles``; it previously needed the audited escape on every
    card. Only a writable card with non-empty required_outputs and
    caller-declared validation that passes ``validate_custom_validation_roles``
    (checked here; a failure means "do not auto-select", never a new refusal
    code), whose allowed_writes and required_outputs contain no Python file
    and whose every validation head is non-Python (cmake/ctest/make/cargo/
    npm/...) qualifies. Only a raw card that declares neither read_first nor
    validation_roles is auto-selected; the template's own read_first and
    validation_roles are then stored. Returns ``None`` (caller raises
    ``template_unclassified``) whenever any condition does not hold.
    """
    writes = list(card_view.get("allowed_writes") or [])
    outputs = list(card_view.get("required_outputs") or [])
    commands = list(card_view.get("validation") or [])
    read_only = card_view.get("read_only")
    if (
        read_only is not False
        or not outputs
        or not commands
        or card_view.get("read_first")
        or card_view.get("validation_roles")
    ):
        return None
    if any(path.endswith(_PYTHON_SOURCE_SUFFIXES) for path in (*writes, *outputs)):
        return None
    if any(
        not isinstance(command, str) or _is_python_validation_command(command)
        for command in commands
    ):
        return None
    try:
        validate_custom_validation_roles(commands, None)
        expanded = expand_template(
            CALLER_VALIDATION_TEMPLATE_NAME,
            **_card_scoped_inputs(CALLER_VALIDATION_TEMPLATE_NAME, card_view),
        )
    except TaskTemplateError:
        return None
    if (
        expanded["allowed_writes"] != writes
        or expanded["required_outputs"] != outputs
        or expanded["validation"] != commands
        or expanded["read_only"] is not False
        or expanded["work_kind"] != card_view.get("work_kind")
        or (
            minimality_contract is not None
            and minimality_contract != expanded.get("minimality_contract")
        )
    ):
        return None
    stored = dict(card_view)
    stored["read_first"] = list(expanded["read_first"])
    stored["validation_roles"] = list(expanded["validation_roles"])
    for field in (
        "template_id",
        "template_full_id",
        "registry_version",
        "definition_digest",
        "minimality_contract",
    ):
        if field in expanded:
            stored[field] = expanded[field]
    return template_provenance_payload(
        stored, classification_reason=AUTO_CALLER_VALIDATION_REASON
    )
