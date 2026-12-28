import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from aiworkhub import sdlc_deploy_proof
except ImportError:  # a bare checkout: read the ledger module from its src tree
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from aiworkhub import sdlc_deploy_proof

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]

_LEDGER_RELATIVE = Path(*sdlc_deploy_proof.LEDGER_REL)
_VERSION_FILE_RELATIVE = Path("src") / "aiworkhub" / "_version.py"
_VERSION_LITERAL = re.compile(r'__version__\s*=\s*"([^"]+)"')
_GIT_TIMEOUT_SECONDS = sdlc_deploy_proof.GIT_TIMEOUT_SECONDS
_GIT_ENV_BLOCKLIST = sdlc_deploy_proof.GIT_ENV_BLOCKLIST


class ReceiptRefused(Exception):
    pass


def _git_clean_env() -> dict[str, str]:
    # The one scrub the deploy proof uses, over the one _GIT_ENV_BLOCKLIST.
    return sdlc_deploy_proof.scrubbed_git_env()


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # git -C repo_root ARGS in the deploy proof's scrubbed environment; each
    # caller names a git that cannot start or times out as a refusal.
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_GIT_TIMEOUT_SECONDS,
        env=_git_clean_env(),
        check=False,
    )


def _tag_exists(repo_root: Path, tag: str) -> bool:
    # rev-parse --verify --quiet names an existing tag (exit 0) and exits 1 with
    # no output for a missing one; any other answer refuses, so a tag git
    # cannot read never passes for a free one (NF-2026-03197).
    try:
        result = _git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReceiptRefused(f"cannot tell whether tag {tag} exists: {exc}") from exc
    named = result.stdout.strip()
    if result.returncode == 1 and not named:
        return False
    if result.returncode != 0 or not named:
        raise ReceiptRefused(
            f"cannot tell whether tag {tag} exists (git rev-parse exit {result.returncode})"
        )
    return True


def _refuse_published_rebuild(
    repo_root: Path, entries: list[dict[str, Any]], version: str
) -> None:
    # NF-2026-03197: a version that a tag or an installed line names is released,
    # so its built line is never superseded.
    tag = f"v{version}"
    if _tag_exists(repo_root, tag):
        raise ReceiptRefused(
            f"built receipt for version {version!r} already exists and tag {tag} "
            "exists: a tagged version is never rebuilt"
        )
    if sdlc_deploy_proof.installed_line(entries, version) is not None:
        raise ReceiptRefused(
            f"built receipt for version {version!r} already exists and an installed line "
            "confirms it: a published version is never rebuilt"
        )


def _git_rev_parse_head(repo_root: Path) -> str:
    try:
        result = _git(repo_root, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReceiptRefused(f"git rev-parse HEAD failed: {exc}") from exc
    head = result.stdout.strip()
    if result.returncode != 0 or not head:
        raise ReceiptRefused("git rev-parse HEAD failed")
    return head


def _canonical_version(repo_root: Path) -> str:
    version_file = repo_root / _VERSION_FILE_RELATIVE
    try:
        source = version_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReceiptRefused(f"cannot read {_VERSION_FILE_RELATIVE.as_posix()}: {exc}") from exc
    match = _VERSION_LITERAL.search(source)
    if match is None:
        raise ReceiptRefused(
            f"__version__ literal missing from {_VERSION_FILE_RELATIVE.as_posix()}"
        )
    return match.group(1)


def sha256_file(path: Path) -> str:
    # The vsix_sha256 a built line records; the release cut keys its
    # continuation record by the same digest (NF-2026-03197).
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_sha256_file = sha256_file


def _relative_to_repo_root(path: Path, repo_root: Path) -> str:
    resolved = path.resolve()
    root = repo_root.resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        raise ReceiptRefused(f"path outside repository: {resolved.name}") from None
    return relative.as_posix()


def _resolve_ledger_path(repo_root: Path, ledger: str | None) -> Path:
    if ledger is None:
        return repo_root / _LEDGER_RELATIVE
    candidate = Path(ledger)
    return candidate if candidate.is_absolute() else repo_root / candidate


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_ledger(path: Path | str) -> list[dict[str, Any]]:
    # One parser: the SDLC deploy proof reads the same ledger through it.
    try:
        return sdlc_deploy_proof.parse_ledger(path)
    except sdlc_deploy_proof.ReleaseLedgerError as exc:
        raise ReceiptRefused(str(exc)) from exc


def latest_confirmed(path: Path | str) -> dict[str, Any] | None:
    return sdlc_deploy_proof.newest_confirmed(load_ledger(path))


def _append_line(ledger_path: Path, entry: dict[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry))
        handle.write("\n")


def _refuse(message: str) -> int:
    sys.stderr.write(json.dumps({"error": message}) + "\n")
    return 2


def _derive_previous_vsix(
    entries: list[dict[str, Any]], version: str, vsix_path: Path, repo_root: Path
) -> dict[str, str] | None:
    # The release recipe ends every release with an installed line, so the
    # rollback pointer comes from the built lines, never from the last line.
    built = [
        entry
        for entry in entries
        if entry.get("kind") == "built"
        and isinstance(entry.get("version"), str)
        and entry.get("version") != version
        and isinstance(entry.get("vsix_sha256"), str)
    ]
    if not built:
        return None
    installed = {entry.get("version") for entry in entries if entry.get("kind") == "installed"}
    confirmed = [entry for entry in built if entry["version"] in installed]
    chosen = (confirmed or built)[-1]
    recorded_sha256: str = chosen["vsix_sha256"]

    # A built line carries no vsix path: take one an earlier pointer recorded
    # for these bytes, else the new vsix's sibling named for that version.
    candidates: list[Path] = []
    for entry in reversed(entries):
        pointer = entry.get("previous_vsix")
        if (
            isinstance(pointer, dict)
            and pointer.get("sha256") == recorded_sha256
            and isinstance(pointer.get("path"), str)
        ):
            candidates.append(repo_root / pointer["path"])
    if version in vsix_path.name:
        # The ledger is tracked input: a version holding a path separator
        # must not steer the sibling name anywhere else.
        sibling_name = vsix_path.name.replace(version, chosen["version"])
        if (
            sibling_name not in ("", ".", "..")
            and "/" not in sibling_name
            and "\\" not in sibling_name
            and sibling_name == Path(sibling_name).name
        ):
            candidates.append(vsix_path.with_name(sibling_name))

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            relative = _relative_to_repo_root(candidate, repo_root)
        except ReceiptRefused:
            continue
        if _sha256_file(candidate) != recorded_sha256:
            continue
        return {"path": relative, "sha256": recorded_sha256}
    return None


def _cmd_record(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    try:
        canonical_version = _canonical_version(repo_root)
        if args.version != canonical_version:
            raise ReceiptRefused(
                f"version {args.version!r} does not match canonical version "
                f"{canonical_version!r} in {_VERSION_FILE_RELATIVE.as_posix()}"
            )

        vsix_path = Path(args.vsix)
        if not vsix_path.is_file():
            raise ReceiptRefused(f"vsix not found: {args.vsix}")
        vsix_sha256 = _sha256_file(vsix_path)

        previous_vsix: dict[str, str] | None = None
        if args.previous_vsix is not None:
            previous_path = Path(args.previous_vsix)
            if not previous_path.is_file():
                raise ReceiptRefused(f"previous vsix not found: {args.previous_vsix}")
            previous_vsix = {
                "path": _relative_to_repo_root(previous_path, repo_root),
                "sha256": _sha256_file(previous_path),
            }

        ledger_path = _resolve_ledger_path(repo_root, args.ledger)
        entries = load_ledger(ledger_path)
        release_commit = _git_rev_parse_head(repo_root)
        # NF-2026-03197: the newest built line of a version stands. The same bytes
        # of the same commit are this receipt already; another build of a version
        # that no tag and no installed line names yet (a cut whose CI went red) is
        # superseded by an appended line naming it, never refused.
        replaced = sdlc_deploy_proof.standing_built(entries, args.version)
        if replaced is not None:
            if (
                replaced.get("vsix_sha256") == vsix_sha256
                and replaced.get("release_commit") == release_commit
            ):
                return 0
            _refuse_published_rebuild(repo_root, entries, args.version)

        if previous_vsix is None:
            previous_vsix = _derive_previous_vsix(entries, args.version, vsix_path, repo_root)
    except ReceiptRefused as exc:
        return _refuse(str(exc))

    entry: dict[str, Any] = {
        "kind": "built",
        "version": args.version,
        "release_commit": release_commit,
        "vsix_sha256": vsix_sha256,
        "built_at": _iso_now(),
        "previous_vsix": previous_vsix,
        "target": "vscode_local",
    }
    if replaced is not None:
        entry[sdlc_deploy_proof.SUPERSEDES_KEY] = {
            key: replaced.get(key) for key in ("release_commit", "vsix_sha256", "built_at")
        }
    _append_line(ledger_path, entry)
    return 0


def _cmd_confirm(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    if args.server_version != args.version:
        return _refuse(
            f"server_version {args.server_version!r} does not match version {args.version!r}"
        )

    ledger_path = _resolve_ledger_path(repo_root, args.ledger)
    try:
        entries = load_ledger(ledger_path)
    except ReceiptRefused as exc:
        return _refuse(str(exc))
    has_built = any(
        entry.get("kind") == "built" and entry.get("version") == args.version
        for entry in entries
    )
    if not has_built:
        return _refuse(f"no built receipt exists for version {args.version!r}")

    already_installed = any(
        entry.get("kind") == "installed" and entry.get("version") == args.version
        for entry in entries
    )
    if already_installed:
        return 0

    _append_line(
        ledger_path,
        {
            "kind": "installed",
            "version": args.version,
            "installed_at": _iso_now(),
            "server_version": args.server_version,
        },
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_receipt",
        description="Append build/install receipts to the SDLC release ledger.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    record_parser = subparsers.add_parser("record", help="Record a built VSIX release.")
    record_parser.add_argument("--version", required=True)
    record_parser.add_argument("--vsix", required=True)
    record_parser.add_argument("--previous-vsix")
    record_parser.add_argument("--ledger")
    record_parser.add_argument("--repo-root", default=str(_DEFAULT_REPO_ROOT))
    record_parser.set_defaults(handler=_cmd_record)

    confirm_parser = subparsers.add_parser("confirm", help="Confirm a release was installed.")
    confirm_parser.add_argument("--version", required=True)
    confirm_parser.add_argument("--server-version", required=True)
    confirm_parser.add_argument("--ledger")
    confirm_parser.add_argument("--repo-root", default=str(_DEFAULT_REPO_ROOT))
    confirm_parser.set_defaults(handler=_cmd_confirm)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
