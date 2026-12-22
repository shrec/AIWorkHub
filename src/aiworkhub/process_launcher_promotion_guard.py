"""Promotion version guard, candidate reachability inputs and two control-signal errors.

NF-2026-02626: a pure move under the ``process_launcher`` line ratchet.  Every
body is byte-for-byte what it was in ``process_launcher``; the launcher
re-imports each name here, so each is the same object as
``process_launcher.<name>``.  Nothing here reads a ``process_launcher`` global,
and this module never imports ``process_launcher``.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import quality_review, sqlite_readonly


class _QualityReviewFinalized(RuntimeError):
    """Internal control signal: reviewer evidence reached canonical review."""


class _ReviewerReservationTerminalized(RuntimeError):
    """Internal control signal: a reserved reviewer attempt was terminalized.

    Raised by the ownership-aware ``_launch_isolated`` checkpoints when a stale
    pre-provider owner discovers its exact ``starting`` reservation was already
    terminalized by the bounded launch owner or reconcile.  It must never be
    raised once a real provider process exists.
    """


class PromotionVersionRegression(RuntimeError):
    """Promotion would move a version constant/projection BACKWARDS (NF-2026-00315).

    Raised at the promotion boundary when a candidate -- typically one whose
    worktree was cut BEFORE a release landed -- still carries an OLDER version
    constant or release-metadata projection than canonical.  Promoting it would
    silently revert ``src/aiworkhub/_version.py`` and every projection derived
    from it (the extension's ``EXPECTED_MCP_PACKAGE_VERSION`` runtime-compat
    check, ``vscode-extension/package.json``/``package-lock.json``), which would
    break every extension preflight.  The message names each offending file with
    both its candidate value and the canonical value it would clobber.
    """


PROMOTION_VERSION_REGRESSION_SCHEMA_ID = "aiworkhub.promotion_version_regression.v1"

VERSION_ORDER_REGRESSED = "regressed"
VERSION_ORDER_EQUAL = "equal"
VERSION_ORDER_AHEAD = "ahead"
VERSION_ORDER_UNVERIFIABLE = "unverifiable"

# Semantic-version core: ``MAJOR.MINOR.PATCH`` with an optional pre-release/build
# suffix, matching ``scripts/release_metadata.py``'s ``VALID_VERSION`` shape.
_RELEASE_VERSION_CORE_RE = re.compile(
    r"^\s*v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:[-+][0-9A-Za-z.-]+)?\s*$"
)


def _release_version_tuple(value: Any) -> tuple[int, int, int] | None:
    match = _RELEASE_VERSION_CORE_RE.match(str(value or ""))
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _promotion_version_fields(projection: Mapping[str, Any]) -> tuple[str, str, str]:
    file = str(projection.get("file") or projection.get("path") or "")
    candidate = projection.get("candidate_version", projection.get("candidate"))
    canonical = projection.get("canonical_version", projection.get("canonical"))
    return (
        file,
        "" if candidate is None else str(candidate),
        "" if canonical is None else str(canonical),
    )


def evaluate_promotion_version_regression(
    projections: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Classify each release-version projection a promotion is about to write.

    For every ``{file, candidate_version, canonical_version}`` projection the
    candidate value the promotion would WRITE is compared against the canonical
    value already on disk:

    * candidate BEHIND canonical  -> ``regressed`` (a named refusal reason);
    * candidate EQUAL to canonical -> ``equal`` (the normal case -- silent, no
      reason, nothing to refuse);
    * candidate AHEAD of canonical -> ``ahead`` (the release moved forward; the
      write is allowed);
    * either value unparseable -> ``unverifiable`` (fail-closed: a promotion
      that cannot prove it is not a regression is refused, naming the file).

    The returned record lists every regressed/unverifiable projection with both
    values, so the caller can refuse and name exactly which file, which
    candidate value and which canonical value.
    """

    checked: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    for projection in projections or ():
        if not isinstance(projection, Mapping):
            continue
        file, candidate, canonical = _promotion_version_fields(projection)
        cand_tuple = _release_version_tuple(candidate)
        canon_tuple = _release_version_tuple(canonical)
        if cand_tuple is None or canon_tuple is None:
            order = VERSION_ORDER_UNVERIFIABLE
            reason = (
                f"promotion_version_unverifiable:{file}:candidate={candidate!r}:"
                f"canonical={canonical!r} -- a release version could not be "
                "parsed, so the promotion cannot prove it is not a regression"
            )
        elif cand_tuple < canon_tuple:
            order = VERSION_ORDER_REGRESSED
            reason = (
                f"promotion_version_regression:{file}:candidate={candidate}:"
                f"canonical={canonical} -- promoting would move this version "
                "BACKWARDS relative to canonical and silently revert the release"
            )
        elif cand_tuple == canon_tuple:
            order = VERSION_ORDER_EQUAL
            reason = ""
        else:
            order = VERSION_ORDER_AHEAD
            reason = ""
        record = {
            "file": file,
            "candidate_version": candidate,
            "canonical_version": canonical,
            "order": order,
            "reason": reason,
        }
        checked.append(record)
        if order in (VERSION_ORDER_REGRESSED, VERSION_ORDER_UNVERIFIABLE):
            regressions.append(record)
    return {
        "schema_id": PROMOTION_VERSION_REGRESSION_SCHEMA_ID,
        "ok": not regressions,
        "refused": bool(regressions),
        "checked": checked,
        "regressions": regressions,
        "reasons": [record["reason"] for record in regressions],
    }


def refuse_version_regression(
    projections: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Promotion-boundary guard: raise when any version projection regresses.

    This is the check NF-2026-00315 was missing.  It belongs at the promotion
    boundary -- where both the candidate value about to be written and the
    canonical value already on disk are visible -- not in the worker, which
    cannot know what landed while it was running, and not in the card's
    ``forbidden`` list, which already barred those files and did not help
    because the reversion comes from a stale BASE, not from an edit.

    When the candidate equals canonical (the normal case) it is silent and
    returns the evaluation; when the candidate is ahead it allows the write;
    when any projection moves backwards (or cannot be verified) it raises
    :class:`PromotionVersionRegression`, whose message names every offending
    file with its candidate and canonical value -- a refusal, not a logged
    warning.
    """

    report = evaluate_promotion_version_regression(projections)
    if report["refused"]:
        raise PromotionVersionRegression("; ".join(report["reasons"]))
    return report


# ---------------------------------------------------------------------------
# Promotion-boundary version projections (NF-2026-00315).
#
# ``refuse_version_regression`` compares candidate-vs-canonical version values,
# but that comparison is only possible once the values are READ off disk at the
# promotion boundary: the candidate value about to be written lives in the
# candidate worktree, the canonical value already on disk lives in the manager
# repository.  These helpers extract each recognised release-version file's
# value from raw file bytes and assemble the projections the guard classifies,
# so a stale-base candidate still carrying an OLDER version cannot silently
# revert the release when promoted.
# ---------------------------------------------------------------------------
_VERSION_PROJECTION_FILES: tuple[str, ...] = (
    "src/aiworkhub/_version.py",
    "vscode-extension/extension.js",
    "vscode-extension/package.json",
    "vscode-extension/package-lock.json",
)
_VERSION_PY_LITERAL_RE = re.compile(
    r'^__version__\s*=\s*["\']([^"\']+)["\']\s*$', re.MULTILINE
)
_RUNTIME_LITERAL_RE = re.compile(
    r'EXPECTED_MCP_PACKAGE_VERSION\s*=\s*["\']([^"\']+)["\']'
)


def _extract_projection_version(relative: str, text: str) -> str | None:
    """Read one recognised release-version file's value from its raw bytes."""

    if relative == "src/aiworkhub/_version.py":
        match = _VERSION_PY_LITERAL_RE.search(text)
        return match.group(1) if match else None
    if relative == "vscode-extension/extension.js":
        match = _RUNTIME_LITERAL_RE.search(text)
        return match.group(1) if match else None
    if relative in (
        "vscode-extension/package.json",
        "vscode-extension/package-lock.json",
    ):
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(data, Mapping):
            return None
        value = data.get("version")
        return None if value is None else str(value)
    return None


_BASE_OID_RE = re.compile(r"[0-9a-fA-F]{7,64}")


def _workspace_version_base_reader(
    workspace: Any,
) -> Callable[[str], str | None] | None:
    """Reader of file text at the candidate's pinned base, or ``None`` without one.

    NF-2026-02919: the base is the commit the candidate was seeded from; the
    pin is read from the authority repo (``workspace.repo``), never from the
    candidate's own ``.git``.
    """

    base_oid = getattr(workspace, "base_oid", None)
    base_repo = getattr(workspace, "repo", None)
    if not base_repo or not isinstance(base_oid, str) or not _BASE_OID_RE.fullmatch(base_oid):
        return None
    try:
        return _git_base_reader(Path(base_repo), base_oid)
    except (TypeError, ValueError):
        return None


def _promotion_version_projections(
    repo_root: Path,
    workspace_root: Path,
    changed: Iterable[str],
    workspace: Any = None,
    base_reader: Callable[[str], str | None] | None = None,
) -> list[dict[str, Any]]:
    """Build ``{file, candidate_version, canonical_version}`` projections.

    Only the files a promotion is ABOUT to write (``changed``) are inspected,
    and only those that are recognised release-version files whose CANONICAL
    copy currently carries a version -- so there is a release value on disk that
    a regression could revert.  The candidate value is read from the candidate
    worktree (the exact bytes ``promote`` would write); an unreadable or
    unparseable candidate value for such a file is left empty so the guard fails
    closed (``unverifiable``) rather than promoting a version it cannot verify.

    NF-2026-02919: a candidate whose version equals its own BASE version never
    changed that line (the accept-time three-way merge keeps canonical's), so
    its stale value is not a regression and the file is skipped.  Only a
    successfully parsed candidate AND base value that are equal skip; a missing,
    unreadable or unparseable base keeps the file projected as before.
    """

    repo_root = Path(repo_root)
    workspace_root = Path(workspace_root)
    if base_reader is None and workspace is not None:
        base_reader = _workspace_version_base_reader(workspace)
    projections: list[dict[str, Any]] = []
    for raw in changed or ():
        relative = str(raw).replace("\\", "/")
        if relative not in _VERSION_PROJECTION_FILES:
            continue
        try:
            canonical_text = (repo_root / relative).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            # Canonical carries no such file: no release value on disk for a
            # promotion to move backwards, so there is nothing to guard here.
            continue
        canonical_version = _extract_projection_version(relative, canonical_text)
        if canonical_version is None:
            continue
        try:
            candidate_text = (workspace_root / relative).read_text(encoding="utf-8")
            candidate_version = _extract_projection_version(relative, candidate_text)
        except (OSError, UnicodeError):
            candidate_version = None
        if candidate_version is not None and base_reader is not None:
            try:
                base_text = base_reader(relative)
                base_version = (
                    None
                    if base_text is None
                    else _extract_projection_version(relative, base_text)
                )
            except (OSError, UnicodeError, ValueError):
                base_version = None
            if base_version is not None and base_version == candidate_version:
                continue
        projections.append(
            {
                "file": relative,
                "candidate_version": (
                    "" if candidate_version is None else candidate_version
                ),
                "canonical_version": canonical_version,
            }
        )
    return projections


# ---------------------------------------------------------------------------
# Candidate reachability inputs (NF-2026-00304).
#
# The reachability gate in ``quality_evidence.run_completion_quality_gate``
# reports every candidate addition no recognised entry point can reach.  It
# needs three things Source Graph already carries: the symbols the candidate
# defines in its changed files, the call/reference edges among them, and the
# recognised entry points.  These helpers read them from the CANDIDATE's own
# Source Graph index (the worker built it while running) -- the only index that
# carries edges INTO the candidate's new symbols -- and normalise everything to
# short symbol names so an unresolved edge target still matches its definition.
# Everything is best-effort and never raises: reachability is a non-blocking
# observation and must never break a promotion.
# ---------------------------------------------------------------------------
_REACHABILITY_MAX_EDGE_ROWS = 200_000


_MODULE_LEVEL_SYMBOL = "<module>"


def _top_level_symbol_dumps(tree: ast.Module) -> dict[str, str]:
    """Map each top-level function/class and ``Class.method`` to its AST dump.

    Keys are qualified (``Class.method`` for methods, the bare name at top
    level) and the LAST definition wins, exactly as Python binds a redefined
    name, so a later redefinition/shadowing is never hidden by an earlier one.
    Non-def/class top-level statements (imports, assignments, ``if __name__``
    blocks) are folded into one synthetic ``<module>`` entry.
    """

    dumps: dict[str, str] = {}
    module_level: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            dumps[node.name] = ast.dump(node)
        elif isinstance(node, ast.ClassDef):
            dumps[node.name] = ast.dump(node)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    dumps[f"{node.name}.{sub.name}"] = ast.dump(sub)
        else:
            module_level.append(ast.dump(node))
    if module_level:
        dumps[_MODULE_LEVEL_SYMBOL] = "\n".join(module_level)
    return dumps


def _contained_base_file(base_root: Path, relative: str) -> Path | None:
    """Return ``base_root / relative`` only when it stays inside ``base_root``."""

    rel = str(relative).replace("\\", "/")
    if not rel or Path(rel).is_absolute() or rel.startswith("/") or ".." in rel.split("/"):
        return None
    if re.match(r"^[A-Za-z]:", rel):
        return None
    try:
        root = base_root.resolve()
        target = (root / rel).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not target.is_relative_to(root):
        return None
    return target


def _candidate_changed_symbols(
    workspace_root: Path,
    changed_py: Iterable[str],
    base_root: Path | None = None,
    base_reader: Callable[[str], str | None] | None = None,
) -> list[dict[str, Any]]:
    """Enumerate the symbols the candidate defines in its changed Python files.

    This is symbol ENUMERATION over the candidate source (top-level functions,
    classes and their methods), not a call-graph analyser: the call/reference
    edges that decide reachability come from Source Graph.

    NF-2026-00328: with a base (``base_reader`` -- text of the base file, or
    ``None`` when the base has no such file -- else ``base_root``) the
    candidate AST is diffed against the base file: a name absent from the base
    is ``added``, a name whose AST differs is ``modified`` and an untouched
    neighbour is omitted, so an added orphan is distinguishable from code the
    candidate never changed.  A change confined to module-level statements is
    reported as the synthetic ``<module>`` symbol.  A base file that does not
    exist makes every symbol ``added``; an unreadable, unparsable or
    out-of-root base (or no base at all) keeps the conservative ``modified``.
    """

    symbols: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for relative in changed_py:
        try:
            source = (workspace_root / relative).read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, UnicodeError, SyntaxError, ValueError):
            continue
        base_dumps: dict[str, str] | None = None
        if base_reader is not None:
            try:
                base_text = base_reader(relative)
                base_dumps = (
                    {} if base_text is None else _top_level_symbol_dumps(ast.parse(base_text))
                )
            except (OSError, UnicodeError, SyntaxError, ValueError):
                base_dumps = None
        elif base_root is not None:
            base_file = _contained_base_file(base_root, relative)
            if base_file is not None:
                try:
                    base_dumps = _top_level_symbol_dumps(
                        ast.parse(base_file.read_text(encoding="utf-8"))
                    )
                except FileNotFoundError:
                    base_dumps = {}
                except (OSError, UnicodeError, SyntaxError, ValueError):
                    base_dumps = None
        for name, dump in _top_level_symbol_dumps(tree).items():
            key = (relative, name)
            if not name or key in seen:
                continue
            if base_dumps is None:
                if name == _MODULE_LEVEL_SYMBOL:
                    continue  # no base: per-symbol conservative labels suffice
                change = quality_review.CHANGE_MODIFIED
            elif name not in base_dumps:
                change = (
                    quality_review.CHANGE_MODIFIED
                    if name == _MODULE_LEVEL_SYMBOL
                    else quality_review.CHANGE_ADDED
                )
            elif base_dumps[name] != dump:
                change = quality_review.CHANGE_MODIFIED
            else:
                continue  # untouched neighbour: not a change
            seen.add(key)
            symbols.append({"symbol": name, "file": relative, "change": change})
        if base_dumps and _MODULE_LEVEL_SYMBOL in base_dumps:
            key = (relative, _MODULE_LEVEL_SYMBOL)
            if key not in seen and _MODULE_LEVEL_SYMBOL not in _top_level_symbol_dumps(tree):
                seen.add(key)
                symbols.append(
                    {
                        "symbol": _MODULE_LEVEL_SYMBOL,
                        "file": relative,
                        "change": quality_review.CHANGE_MODIFIED,
                    }
                )
    return symbols


def _git_base_reader(workspace_root: Path, base_oid: str) -> Callable[[str], str | None]:
    """Read a file's text at the pinned ``base_oid`` (``None`` when absent there)."""

    def _read(relative: str) -> str | None:
        rel = str(relative).replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in rel.split("/") or re.match(r"^[A-Za-z]:", rel):
            raise ValueError("base_path_outside_root")
        try:
            listed = subprocess.run(
                ["git", "-C", str(workspace_root), "ls-tree", "--name-only", base_oid, "--", rel],
                capture_output=True,
                check=False,
                timeout=30,
            )
            if listed.returncode != 0:
                raise OSError(f"git_ls_tree_failed:{listed.returncode}")
            if not listed.stdout.strip():
                return None
            shown = subprocess.run(
                ["git", "-C", str(workspace_root), "show", f"{base_oid}:{rel}"],
                capture_output=True,
                check=False,
                timeout=30,
            )
        except subprocess.SubprocessError as exc:
            raise OSError(f"git_base_read_failed:{type(exc).__name__}") from exc
        if shown.returncode != 0:
            raise OSError(f"git_show_failed:{shown.returncode}")
        return shown.stdout.decode("utf-8")

    return _read


def _read_candidate_short_name_edges(
    db_path: Path,
) -> tuple[list[dict[str, str]], list[dict[str, str]]] | None:
    """Read call/reference edges from the candidate Source Graph, short-named.

    Returns ``(call_edges, reference_edges)`` or ``None`` when the index cannot
    be read.  Endpoints are reduced to their short symbol name so an unresolved
    edge target (recorded only as ``dst_name``) still matches a candidate
    definition; short-name collisions bias toward reporting a symbol as reached
    (quiet), never toward a false unreachable finding that would cry wolf.
    """

    try:
        connection = sqlite_readonly.connect_readonly(db_path)
    except (OSError, sqlite3.Error):
        return None
    try:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            "SELECT kind, src_qualname, dst_qualname, dst_name FROM edges LIMIT ?",
            (_REACHABILITY_MAX_EDGE_ROWS,),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()

    call_edges: list[dict[str, str]] = []
    reference_edges: list[dict[str, str]] = []
    for kind, src_qualname, dst_qualname, dst_name in rows:
        src = str(src_qualname or "").rsplit(".", 1)[-1]
        dst = str(dst_name or dst_qualname or "").rsplit(".", 1)[-1]
        if not src or not dst:
            continue
        edge = {"src": src, "dst": dst}
        if str(kind or "") == "call":
            call_edges.append(edge)
        else:
            reference_edges.append(edge)
    return call_edges, reference_edges
