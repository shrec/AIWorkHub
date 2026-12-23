#!/usr/bin/env python3
"""First-contact canary: how AIWorkHub enters a repository it has never seen.

Token-free and network-free. Clones a local source into a clean room under
``.aiworkhub/runtime/first_contact/<run id>/repo`` of this checkout, calls the
existing product functions step by step and writes one JSON artifact
(schema ``aiworkhub.first_contact.v1``). See docs/FIRST_CONTACT_CANARY.md.

Exit codes: 0 no step failed (unknown allowed), 1 a step failed or the room
could not be removed, 2 bad arguments or a refused source.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit, urlunsplit

# Importing the product must not write __pycache__ into this checkout.
sys.dont_write_bytecode = True

AIWORKHUB_ROOT = Path(__file__).resolve().parents[1]
_SRC = AIWORKHUB_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import quality_evidence, repository_state, source_graph  # noqa: E402
from aiworkhub import task_templates, toolchain_registry  # noqa: E402

SCHEMA_ID = "aiworkhub.first_contact.v1"
ROOM_RELATIVE = PurePosixPath(".aiworkhub/runtime/first_contact")
STATES = ("pass", "fail", "unknown")
EXIT_OK, EXIT_STEP_FAILED, EXIT_REFUSED = 0, 1, 2
CARD_TEMPLATE = "implementation_with_tests"
CARD_FALLBACK_TEMPLATE = "read_only_analysis"
MAX_LISTED = 50
# A drive-letter path, or a POSIX path under a host/user root, left after labelling.
_RESIDUAL_ABSOLUTE = re.compile(
    r"\b[A-Za-z]:[\\/][^\s\"'<>|]*"
    r"|(?<![\w:/.>])/(?:home|Users|root|tmp|var|private|mnt|opt|srv)/[^\s\"'<>|]*"
)

StepResult = tuple[str, str, dict[str, Any]]


class Refused(Exception):
    """A source or argument refused by name (exit 2)."""

    def __init__(self, name: str, detail: str = "") -> None:
        super().__init__(f"{name}:{detail}" if detail else name)
        self.name = name


def room_base() -> Path:
    """Parent of every run directory; the only place a run writes besides --out."""
    return AIWORKHUB_ROOT / Path(*ROOM_RELATIVE.parts)


def _git(args: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    """One argv git call: no network transport, no prompt, no optional lock writes."""
    argv = ["git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always"]
    if sys.platform == "win32":
        argv += ["-c", "core.longpaths=true"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        [*argv, *args],
        cwd=None if cwd is None else str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _rel(path: str | Path, room: Path) -> str:
    try:
        return Path(path).resolve().relative_to(room.resolve()).as_posix()
    except ValueError:
        return Path(path).name


def _public_remote_url(source: Path) -> str | None:
    """The source's origin URL only when it is a network URL, without credentials."""
    raw = _git(["config", "--get", "remote.origin.url"], cwd=source, check=False).stdout.strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme in {"http", "https", "ssh", "git"} and parts.hostname:
            host = parts.hostname + (f":{parts.port}" if parts.port else "")
            return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return None
    scp = re.fullmatch(r"[^@/\\]+@([^:/\\]+):(.+)", raw)
    return f"{scp.group(1)}:{scp.group(2)}" if scp else None


def _plan(args: argparse.Namespace) -> dict[str, Any]:
    """Validate the source and arguments before anything is written."""
    text = str(args.source)
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]+://", text) or re.match(r"^[^/\\]+@[^/\\]+:", text):
        raise Refused("source_not_local_path")
    source = Path(text).expanduser()
    if not source.is_dir():
        raise Refused("source_not_a_directory")
    source = source.resolve()
    if not (source / ".git").exists():
        raise Refused("source_not_a_git_clone")
    if (source / repository_state.HUB_DIRNAME).exists():
        raise Refused("source_carries_aiworkhub")
    revision = args.revision
    if revision is not None and (not revision or revision.startswith("-") or any(c.isspace() for c in revision)):
        raise Refused("revision_invalid")
    corpus_id = args.corpus_id
    if corpus_id is not None:
        from aiworkhub import external_qualification

        entries = {e["corpus_id"]: e for e in external_qualification.fixed_corpus_manifest()["entries"]}
        entry = entries.get(corpus_id)
        if entry is None:
            raise Refused("unknown_corpus_id", corpus_id)
        if revision is not None and revision != entry["repository_revision"]:
            raise Refused("revision_conflicts_with_corpus_pin", corpus_id)
        revision, url = entry["repository_revision"], entry["repository_url"]
    else:
        url = _public_remote_url(source)
    return {"source": source, "revision": revision, "corpus_id": corpus_id, "repository_url": url}


# --------------------------------------------------------------------------
# Steps: each returns (state, reason, facts); a raise is recorded as fail.
# --------------------------------------------------------------------------


def _clean_room(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    room.parent.mkdir(parents=True, exist_ok=True)
    clone = ["clone", "--no-hardlinks", "--no-checkout", "--quiet"]
    if sys.platform == "win32":
        clone += ["--config", "core.longpaths=true"]
    _git([*clone, "--", str(ctx["source"]), str(room)])
    revision = ctx["revision"]
    if revision is None:
        revision = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=room).stdout.strip()
    elif _git(["cat-file", "-e", f"{revision}^{{commit}}"], cwd=room, check=False).returncode != 0:
        if ctx["corpus_id"]:
            raise Refused("source_lacks_corpus_revision", ctx["corpus_id"])
        raise Refused("source_lacks_revision", revision)
    _git(["checkout", "--quiet", "--detach", revision], cwd=room)
    exact = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=room).stdout.strip()
    if (room / repository_state.HUB_DIRNAME).exists():
        raise Refused("revision_carries_aiworkhub", exact)
    ctx["repository_revision"] = exact
    facts: dict[str, Any] = {"room": "repo", "revision": exact, "submodules": "none_declared"}
    if (room / ".gitmodules").exists():
        facts["submodules"] = "declared_absent_not_fetched"
    return "pass", "", facts


def _bootstrap(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    env = {key: value for key, value in os.environ.items() if not key.startswith("AIWORKHUB_")}
    state = repository_state.bootstrap_repository(room, env=env, repo_name=room.name)
    if state.root.resolve() != room.resolve():
        return "fail", "bootstrap_bound_a_different_root", {}
    return "pass", "", {
        "manifest": _rel(state.manifest_path, room),
        "durable_dirs": sorted(_rel(path, room) for path in state.durable_paths.values()),
        "runtime_dir": _rel(state.runtime_path, room),
    }


def _index(ctx: dict[str, Any], key: str) -> StepResult:
    room: Path = ctx["room"]
    report = source_graph.build_index(room)
    ctx[key] = report
    db = Path(report.db_path)
    facts: dict[str, Any] = {
        "incremental": report.incremental,
        "files_seen": report.files_seen,
        "files_changed": report.files_changed,
        "files_unchanged": report.files_unchanged,
        "files_removed": report.files_removed,
        "files_skipped": report.files_skipped,
        "entities_written": report.entities_written,
        "edges_written": report.edges_written,
        "error_count": len(report.errors),
        "errors": list(report.errors[:5]),
        "extraction_seconds": round(report.extraction_seconds, 4),
        "phase_seconds": {name: round(value, 4) for name, value in sorted(report.phase_seconds.items())},
        "index_db": _rel(db, room),
        "index_db_bytes": db.stat().st_size if db.is_file() else None,
        "source_bytes": None,
        "source_bytes_reason": "BuildReport carries no source byte count",
    }
    if key == "index_cold":
        with contextlib.suppress(Exception):
            facts["lsp_configured_languages"] = list(source_graph._lsp_configured_languages())
    if report.errors:
        return "unknown", f"index_reported_errors:{len(report.errors)}", facts
    if report.files_seen == 0:
        return "unknown", "no_indexable_files", facts
    if key == "index_warm" and report.files_changed:
        return "unknown", f"warm_rebuild_changed_files:{report.files_changed}", facts
    return "pass", "", facts


def _index_cold(ctx: dict[str, Any]) -> StepResult:
    return _index(ctx, "index_cold")


def _index_warm(ctx: dict[str, Any]) -> StepResult:
    return _index(ctx, "index_warm")


def _indexed_paths(ctx: dict[str, Any]) -> list[str]:
    if "indexed_paths" not in ctx:
        db = Path(ctx["index_cold"].db_path)
        with contextlib.closing(source_graph.connect(db, read_only=True)) as conn:
            rows = conn.execute("SELECT file_path FROM files").fetchall()
        ctx["indexed_paths"] = sorted(str(row[0]).replace("\\", "/") for row in rows)
    return ctx["indexed_paths"]


def _exclusions(ctx: dict[str, Any]) -> StepResult:
    paths = _indexed_paths(ctx)
    policy = source_graph.load_ignore_policy(ctx["room"])
    skipped = frozenset(policy.exclude_dirs) | {repository_state.HUB_DIRNAME, ".git"}
    offenders = [path for path in paths if skipped.intersection(PurePosixPath(path).parts[:-1])]
    facts = {
        "indexed_files": len(paths),
        "checked_directory_names": len(skipped),
        "offender_count": len(offenders),
        "offenders": offenders[:MAX_LISTED],
    }
    if offenders:
        return "fail", f"indexed_paths_under_excluded_directories:{len(offenders)}", facts
    if not paths:
        return "unknown", "index_empty", facts
    return "pass", "", facts


def _toolchain(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    languages = quality_evidence.detect_languages(room)
    declared = quality_evidence.detect_declared_tools(room)
    installed = quality_evidence.detect_installed_tools(sorted(t for t, present in declared.items() if present))
    missing = sorted(tool for tool, present in installed.items() if not present)
    registry = toolchain_registry.registry_status(room)
    detected = sorted(lang for lang, present in languages.items() if present)
    facts = {
        "languages": detected,
        "declared_tools": sorted(t for t, present in declared.items() if present),
        "installed_tools": sorted(t for t, present in installed.items() if present),
        "declared_not_installed": missing,
        "toolchain_registry": registry,
    }
    if registry.get("state") == "invalid":
        return "unknown", f"toolchain_registry_invalid:{registry.get('reason', '')}", facts
    if missing:
        return "unknown", f"declared_tools_not_installed:{','.join(missing)}", facts
    if not detected:
        return "unknown", "no_language_manifest_detected", facts
    return "pass", "", facts


def _validation(ctx: dict[str, Any]) -> StepResult:
    room: Path = ctx["room"]
    status = quality_evidence.repo_config_status(room)
    checks = quality_evidence.load_repo_config(room).get("checks") or []
    commands = [check.get("command") for check in checks if isinstance(check, dict)]
    facts = {"derivation": "quality_evidence.load_repo_config", "status": status, "commands": commands}
    if not commands:
        return "unknown", f"product_derived_no_validation:{status.get('reason') or 'quality_checks_empty'}", facts
    return "pass", "", facts


def _card(ctx: dict[str, Any]) -> StepResult:
    paths = _indexed_paths(ctx)
    if not paths:
        return "unknown", "no_indexed_paths_for_card", {}
    production, tests = task_templates._partition_write_set(paths)
    if production and tests:
        suffix = PurePosixPath(tests[0]).suffix
        chosen = next((p for p in production if PurePosixPath(p).suffix == suffix), production[0])
        template, inputs = CARD_TEMPLATE, {
            "production_paths": [chosen],
            "test_paths": [tests[0]],
            "mandatory_changed_outputs": [chosen, tests[0]],
        }
    else:
        template, inputs = CARD_FALLBACK_TEMPLATE, {"production_paths": [(production or tests)[0]]}
    facts: dict[str, Any] = {"template": template, "inputs": inputs, "stored": False, "launched": False}
    try:
        card = task_templates.expand_template(template, **inputs)
        facts["validation"] = list(card["validation"])
        classification = task_templates.classify_task_card(
            allowed_writes=card["allowed_writes"],
            required_outputs=card["required_outputs"],
            validation=card["validation"],
            validation_roles=card["validation_roles"],
            work_kind=card["work_kind"],
            read_only=card["read_only"],
            read_first=card["read_first"],
            minimality_contract=card.get("minimality_contract"),
        )
    except task_templates.TaskTemplateError as exc:
        return "fail", f"card_refused:{exc}", facts
    facts["classified_as"] = classification.get("template_name")
    facts["classification_reason"] = classification.get("classification_reason")
    return "pass", "", facts


# (name, function name resolved at run time, prerequisite steps)
STEPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("clean_room", "_clean_room", ()),
    ("bootstrap", "_bootstrap", ("clean_room",)),
    ("index_cold", "_index_cold", ("bootstrap",)),
    ("index_warm", "_index_warm", ("index_cold",)),
    ("exclusions", "_exclusions", ("index_cold",)),
    ("toolchain", "_toolchain", ("clean_room",)),
    ("validation", "_validation", ("clean_room",)),
    ("card", "_card", ("index_cold",)),
)


def _row(name: str, state: str, reason: str, elapsed: float, facts: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "state": state, "reason": reason, "elapsed_seconds": round(elapsed, 4), "facts": facts}


def run_steps(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Run every step; a failed or skipped prerequisite skips its dependents as unknown."""
    rows: list[dict[str, Any]] = []
    blocked: dict[str, str] = {}
    for name, function_name, prerequisites in STEPS:
        dependency = next((dep for dep in prerequisites if dep in blocked), None)
        if dependency is not None:
            rows.append(_row(name, "unknown", f"skipped:{dependency}_{blocked[dependency]}", 0.0, {}))
            blocked[name] = "skipped"
            continue
        started = time.perf_counter()
        try:
            state, reason, facts = globals()[function_name](ctx)
        except Refused:
            raise
        except Exception as exc:  # recorded, never swallowed: the step is fail
            state, reason, facts = "fail", f"{type(exc).__name__}: {exc}", {}
        if state not in STATES:
            state, reason = "unknown", f"invalid_step_state:{state}"
        rows.append(_row(name, state, reason, time.perf_counter() - started, facts))
        if state == "fail":
            blocked[name] = "failed"
    return rows


# --------------------------------------------------------------------------
# Room lifetime, scrubbing, artifact.
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _scoped_temp(directory: Path) -> Iterator[None]:
    """Point every temp-file consumer of this run at the run directory."""
    directory.mkdir(parents=True, exist_ok=True)
    names = ("TMPDIR", "TEMP", "TMP")
    saved = {name: os.environ.get(name) for name in names}
    saved_tempdir = tempfile.tempdir
    try:
        for name in names:
            os.environ[name] = str(directory)
        tempfile.tempdir = str(directory)
        yield
    finally:
        tempfile.tempdir = saved_tempdir
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def remove_tree(path: Path) -> str:
    """Delete ``path``; read-only entries (git objects on Windows) are made writable and retried."""

    def _retry(function: Callable[[str], Any], target: str, _error: Any) -> None:
        os.chmod(target, stat.S_IWRITE)
        function(target)

    if not path.exists():
        return ""
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_retry)
        else:
            shutil.rmtree(path, onerror=_retry)
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def _scrubber(paths: list[tuple[Any, str]], user: str) -> Callable[[str], str]:
    variants: dict[str, str] = {}
    for raw, label in paths:
        if raw is None:
            continue
        for text in {str(raw), str(Path(raw).resolve()) if str(raw) else ""}:
            if len(text) > 3:
                for form in (text, text.replace("\\", "/"), text.replace("/", "\\")):
                    variants.setdefault(form, label)
    if len(user) >= 2:
        variants.setdefault(user, "<user>")
    flags = re.IGNORECASE if os.name == "nt" else 0
    compiled = [
        (re.compile(re.escape(form), flags), label)
        for form, label in sorted(variants.items(), key=lambda item: len(item[0]), reverse=True)
    ]

    def scrub(value: str) -> str:
        for pattern, label in compiled:
            value = pattern.sub(label, value)
        # Any absolute path no label covered (e.g. another root named in an error).
        return _RESIDUAL_ABSOLUTE.sub("<abs>", value)

    return scrub


def _scrub_tree(value: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(str(key)): _scrub_tree(item, scrub) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_tree(item, scrub) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub(str(value))


def _aiworkhub_revision() -> str | None:
    with contextlib.suppress(OSError):
        proc = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=AIWORKHUB_ROOT, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return None


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="first_contact_canary", description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="local git clone to enter (never written to)")
    parser.add_argument("--corpus-id", help="pin the revision from the fixed external corpus manifest")
    parser.add_argument("--revision", help="commit to check out (default: the source HEAD)")
    parser.add_argument("--out", help="artifact path (default: .aiworkhub/runtime/first_contact/<run id>.json)")
    parser.add_argument("--keep", action="store_true", help="keep the clean room after the run")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
    except SystemExit as exc:  # argparse: bad arguments are exit 2, --help is 0
        return exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    user = ""
    with contextlib.suppress(Exception):
        user = getpass.getuser()
    base_scrub = _scrubber(
        [(AIWORKHUB_ROOT, "<aiworkhub>"), (Path.home(), "<home>"), (args.source, "<source>")], user
    )
    try:
        plan = _plan(args)
    except Refused as exc:
        print(f"refused: {base_scrub(str(exc))}", file=sys.stderr)
        return EXIT_REFUSED

    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
    run_dir = room_base() / run_id
    room = run_dir / "repo"
    out = Path(args.out) if args.out else room_base() / f"{run_id}.json"
    scrub = _scrubber(
        [
            (room, "<room>"),
            (run_dir, "<run>"),
            (room_base(), "<first_contact>"),
            (plan["source"], "<source>"),
            (args.source, "<source>"),
            (out.parent, "<out>"),
            (AIWORKHUB_ROOT, "<aiworkhub>"),
            (tempfile.gettempdir(), "<tmp>"),
            (Path.home(), "<home>"),
        ],
        user,
    )
    ctx: dict[str, Any] = {**plan, "room": room}
    steps: list[dict[str, Any]] = []
    refused: Refused | None = None
    try:
        with _scoped_temp(run_dir / "tmp"):
            try:
                steps = run_steps(ctx)
            except Refused as exc:
                refused = exc
    finally:
        cleanup_error = "" if args.keep else remove_tree(run_dir)
    if refused is not None:
        print(f"refused: {scrub(str(refused))}", file=sys.stderr)
        return EXIT_REFUSED

    failed = [row["name"] for row in steps if row["state"] == "fail"]
    exit_code = EXIT_STEP_FAILED if failed or cleanup_error else EXIT_OK
    artifact = {
        "schema_id": SCHEMA_ID,
        "run_id": run_id,
        "os": {"system": platform.system(), "release": platform.release(), "machine": platform.machine()},
        "python_version": platform.python_version(),
        "aiworkhub_revision": _aiworkhub_revision(),
        "repository_url": plan["repository_url"],
        "repository_revision": ctx.get("repository_revision"),
        "corpus_id": plan["corpus_id"],
        "provider_tokens": 0,
        "network_used": False,
        "room": {
            "path": f"{ROOM_RELATIVE.as_posix()}/{run_id}/repo",
            "kept": bool(args.keep),
            "removed": not args.keep and not cleanup_error,
            "cleanup_error": cleanup_error,
        },
        "steps": steps,
        "summary": {state: sum(1 for row in steps if row["state"] == state) for state in STATES},
        "exit_code": exit_code,
    }
    text = json.dumps(_scrub_tree(artifact, scrub), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    for row in steps:
        reason = f" ({scrub(row['reason'])})" if row["reason"] else ""
        print(f"{row['name']}: {row['state']}{reason}")
    if cleanup_error:
        print(f"room cleanup failed: {scrub(cleanup_error)}")
    print(f"artifact: {scrub(str(out))}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
