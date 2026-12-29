"""Run the POSIX test suite against a committed ref and return a compact verdict.

Windows skips the POSIX-only tests and CI runs with ``-x``, so before a release
tag the suite has to be replayed on Linux. This module does that mechanically:
``git archive`` of one commit goes into a fresh temporary directory OUTSIDE the
repository, is extracted there (inside WSL on a Windows host), and
``<interpreter> -m pytest -q -p no:cacheprovider -o pythonpath=`` runs with
``PYTHONPATH=src``. By default it tests the committed ref only: it never reads
an uncommitted working-tree file and never writes inside the repository. The
optional ``candidate``/``patch``/``where`` parameters (see
``posix_replay_candidate``) lay a sealed review candidate and a patch over
HEAD in the temporary tree and can run the suite locally as well. The
temporary directory is removed on success and on failure.

Every subprocess is an argv list; nothing here uses a shell.

Output: one JSON object with ``state`` (``passed`` | ``failed`` |
``unavailable`` | ``error``), the resolved commit, pytest's summary counts, at
most 50 failing node ids and a 4000-character tail. A WSL run also reports
``wsl_python_version`` and, when that is not CI's newest matrix leg
(``CI_NEWEST_PYTHON``), ``python_version_mismatch``: a report, never a failure.
Exit 0 when the suite was run to a verdict (``passed``/``failed``), exit 2
otherwise.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..platform_io import is_macos, is_windows
from ..validation_output_distill import _parse_node_line
from ._common import emit

SCHEMA_ID = "aiworkhub.posix_replay.v1"
MAX_FAILING_TESTS = 50
MAX_FAILING_ID_CHARS = 300
TAIL_CHARS = 4000
GIT_TIMEOUT_SECONDS = 120.0
SETUP_TIMEOUT_SECONDS = 300.0
# The recipe framework caps a run at 1800s; leave room to clean up and emit.
PYTEST_TIMEOUT_SECONDS = 1650.0
NO_VALUE = "all"
# ``where``: which side runs the tests (see posix_replay_candidate for the others).
DEFAULT_WHERE = "posix"
# Newest python-version leg of the CI test matrix (.github/workflows/ci.yml). The
# WSL gate reports a distro interpreter that is not this version; it never fails.
CI_NEWEST_PYTHON = "3.14"
_VERSION_PROBE = "import sys;print('%d.%d'%sys.version_info[:2])"

_SUMMARY = re.compile(
    r"^(?P<body>no tests ran|\d+ [a-z]+(?:, \d+ [a-z]+)*) in [0-9.]+s(?: \(.*\))?$"
)
_COUNT_KEYS = {
    "passed": "passed",
    "failed": "failed",
    "skipped": "skipped",
    "error": "errors",
    "errors": "errors",
}
_WSL_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")


class Refusal(Exception):
    """A stable ``state``/``reason`` pair that ends the run."""

    def __init__(self, state: str, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.state = state
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Completed:
    rc: int | None
    out: str
    err: str
    timed_out: bool = False


def _is_windows() -> bool:
    from aiworkhub.platform_io import is_windows

    return is_windows()


def _decode(raw: bytes | None) -> str:
    if not raw:
        return ""
    # wsl.exe reports its own errors in UTF-16LE (every other byte NUL); a
    # stray NUL in UTF-8 pytest output must not flip the whole decode.
    if raw.count(b"\x00") * 3 >= len(raw):
        try:
            return raw.decode("utf-16-le").replace("\x00", "")
        except UnicodeDecodeError:
            pass
    return raw.replace(b"\x00", b"").decode("utf-8", "replace")


def run_argv(
    argv: list[str],
    *,
    timeout: float,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Completed:
    """Run one argv list (never a shell) and capture decoded output."""
    try:
        done = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return Completed(None, _decode(exc.stdout), _decode(exc.stderr), timed_out=True)
    return Completed(done.returncode, _decode(done.stdout), _decode(done.stderr))


def pytest_argv(interpreter: str, tests: list[str]) -> list[str]:
    return [
        interpreter,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-o",
        "pythonpath=",
        *(tests or ["tests"]),
    ]


def wsl_argv(user: str | None, cd: str, inner: list[str]) -> list[str]:
    return ["wsl", *(["-u", user] if user else []), "--cd", cd, "-e", *inner]


def parse_summary(text: str) -> dict[str, Any]:
    """Counts from pytest's final ``N passed, M failed in 1.2s`` line."""
    counts: dict[str, Any] = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
    for line in reversed(text.splitlines()):
        match = _SUMMARY.match(line.strip("= \t\r"))
        if match is None:
            continue
        for number, word in re.findall(r"(\d+) ([a-z]+)", match.group("body")):
            if word in _COUNT_KEYS:
                counts[_COUNT_KEYS[word]] += int(number)
        return {**counts, "found": True}
    return {**counts, "found": False}


def _summary_node(line: str) -> str:
    """Node id of one ``FAILED``/``ERROR`` summary line.

    A plain cut at `` - `` is wrong inside a ``[...]`` parametrize id; the bracket-aware
    parser keeps it whole. It is used only when it extends the plain cut, so a path that
    holds a space keeps today's result.
    """
    plain = line.split(" ", 1)[1].split(" - ", 1)[0].strip()
    parsed = _parse_node_line(line)
    if parsed and len(parsed) > len(plain) and parsed.startswith(plain):
        return parsed
    return plain


def parse_failing(text: str) -> list[str]:
    """Node ids from the ``FAILED``/``ERROR`` short-summary lines, capped."""
    found: list[str] = []
    for line in text.splitlines():
        if not line.startswith(("FAILED ", "ERROR ")):
            continue
        node = _summary_node(line)
        if node and node not in found:
            found.append(node[:MAX_FAILING_ID_CHARS])
        if len(found) >= MAX_FAILING_TESTS:
            break
    return found


def parse_tests(raw: str) -> list[str]:
    tests = [] if raw.strip() in ("", NO_VALUE) else raw.split()
    for entry in tests:
        pure = PurePosixPath(entry)
        if (
            entry.startswith("-")
            or "\\" in entry
            or pure.is_absolute()
            or ".." in pure.parts
            or ":" in entry.split("::", 1)[0]
        ):
            raise Refusal("error", "invalid_tests", entry[:MAX_FAILING_ID_CHARS])
    return tests


def _check_interpreter(interpreter: str) -> str:
    if not interpreter or interpreter.startswith("-") or any(ch.isspace() for ch in interpreter):
        raise Refusal("error", "invalid_interpreter", interpreter[:80])
    return interpreter


def _check_wsl_user(raw: str) -> str | None:
    if raw.strip() in ("", NO_VALUE):
        return None
    if not _WSL_USER.match(raw):
        raise Refusal("error", "invalid_wsl_user", raw[:80])
    return raw


def _git(top: Path | None, *args: str) -> Completed:
    argv = ["git", *(["-C", str(top)] if top else []), *args]
    try:
        return run_argv(argv, timeout=GIT_TIMEOUT_SECONDS)
    except OSError as exc:
        raise Refusal("error", "git_unavailable", str(exc)) from exc


def resolve_commit(ref: str, *, repo: str | Path | None = None) -> tuple[Path, str]:
    """``(repository top-level, commit sha)`` for ``ref``.

    ``repo`` names the repository; ``None`` keeps the current directory's.
    """
    if not ref or ref.startswith("-") or any(ch.isspace() for ch in ref):
        raise Refusal("error", "invalid_ref", ref[:80])
    top = _git(Path(repo) if repo is not None else None, "rev-parse", "--show-toplevel")
    if top.rc != 0 or not top.out.strip():
        raise Refusal("error", "not_a_git_repository", top.err[:400])
    root = Path(top.out.strip())
    sha = _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    value = sha.out.strip()
    if sha.rc != 0 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise Refusal("error", "ref_not_found", ref[:80])
    return root, value


def export_archive(root: Path, sha: str, target: Path) -> None:
    done = _git(root, "archive", "--format=tar", "-o", str(target), sha)
    if done.rc != 0 or not target.is_file():
        raise Refusal("error", "git_archive_failed", done.err[:400])


def safe_extract(archive: Path, dest: Path) -> None:
    """Extract ``archive`` into ``dest``, refusing any member that escapes it."""
    base = dest.resolve()
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        for member in members:
            target = (base / member.name).resolve()
            if target != base and base not in target.parents:
                raise Refusal("error", "archive_member_escapes", member.name[:200])
            if member.issym() or member.islnk():
                link = (target.parent / member.linkname).resolve()
                if member.islnk():
                    link = (base / member.linkname).resolve()
                if link != base and base not in link.parents:
                    raise Refusal("error", "archive_link_escapes", member.name[:200])
        extra = {"filter": "fully_trusted"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(base, members=members, **extra)


def remove_tree(path: Path) -> bool:
    """Delete ``path`` even if a test left read-only directories behind."""
    for current, dirs, _files in os.walk(path):
        for name in [".", *dirs]:
            try:
                os.chmod(Path(current) / name, 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


def _wsl(user: str | None, cd: str, inner: list[str], timeout: float) -> Completed:
    try:
        return run_argv(wsl_argv(user, cd, inner), timeout=timeout)
    except OSError as exc:
        raise Refusal("unavailable", "wsl_not_runnable", str(exc)) from exc


def _wsl_failure(done: Completed, reason: str) -> Refusal:
    detail = (done.err or done.out)[-400:]
    return Refusal("unavailable", "wsl_timeout" if done.timed_out else reason, detail)


def _pytest_native(
    tree: Path, interpreter: str, tests: list[str], *, scrub_repo_env: bool = False
) -> Completed:
    env = {**os.environ, "PYTHONPATH": "src", "PYTHONDONTWRITEBYTECODE": "1"}
    if scrub_repo_env:
        # The suite under test must not be bound to the canonical repository.
        for name in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"):
            env.pop(name, None)
    try:
        return run_argv(
            pytest_argv(interpreter, tests),
            cwd=tree,
            env=env,
            timeout=PYTEST_TIMEOUT_SECONDS,
        )
    except OSError as exc:
        raise Refusal("error", "interpreter_unavailable", str(exc)) from exc


def _verdict(done: Completed) -> dict[str, Any]:
    text = done.out + ("\n" if done.out and done.err else "") + done.err
    summary = parse_summary(text)
    payload: dict[str, Any] = {
        **{key: summary[key] for key in ("passed", "failed", "skipped", "errors")},
        "failing_tests": parse_failing(text),
        "tail": text[-TAIL_CHARS:],
    }
    if done.timed_out:
        return {**payload, "state": "error", "reason": "pytest_timeout"}
    if not summary["found"]:
        reason = "interpreter_unavailable" if done.rc == 127 else "no_pytest_summary"
        return {**payload, "state": "error", "reason": reason}
    if summary["failed"] or summary["errors"]:
        return {**payload, "state": "failed"}
    if done.rc == 0:
        return {**payload, "state": "passed"}
    reason = "no_tests_collected" if done.rc == 5 else f"pytest_exit_{done.rc}"
    return {**payload, "state": "error", "reason": reason}


def python_version_report(version: str | None) -> dict[str, Any]:
    """``wsl_python_version`` plus a mismatch note when it is not CI's newest leg.

    A report, never a failure; an unreadable version (``None``) is a mismatch.
    """
    report: dict[str, Any] = {"wsl_python_version": version}
    if version != CI_NEWEST_PYTHON:
        report["python_version_mismatch"] = {"wsl": version, "ci_newest": CI_NEWEST_PYTHON}
    return report


def _wsl_python_version(user: str | None, cd: str, interpreter: str) -> str | None:
    """``major.minor`` of ``interpreter`` run the way the WSL pytest call runs it."""
    probed = _wsl(user, cd, [interpreter, "-c", _VERSION_PROBE], SETUP_TIMEOUT_SECONDS)
    lines = [line.strip() for line in probed.out.splitlines() if line.strip()]
    if probed.rc != 0 or not lines or not re.fullmatch(r"\d+\.\d+", lines[-1]):
        return None
    return lines[-1]


def _run_in_wsl(
    archive: Path,
    scratch: Path,
    user: str | None,
    interpreter: str,
    tests: list[str],
    *,
    report_exit_code: bool = False,
) -> dict[str, Any]:
    made = _wsl(user, "~", ["mktemp", "-d"], SETUP_TIMEOUT_SECONDS)
    lines = [line.strip() for line in made.out.splitlines() if line.strip()]
    directory = lines[-1] if lines else ""
    if made.rc != 0 or not directory.startswith("/"):
        raise _wsl_failure(made, "wsl_error")
    try:
        unpacked = _wsl(
            user,
            str(scratch),
            ["tar", "-xf", archive.name, "-C", directory],
            SETUP_TIMEOUT_SECONDS,
        )
        if unpacked.rc != 0:
            raise _wsl_failure(unpacked, "wsl_extract_failed")
        version = _wsl_python_version(user, directory, interpreter)
        inner = ["env", "PYTHONPATH=src", *pytest_argv(interpreter, tests)]
        done = _wsl(user, directory, inner, PYTEST_TIMEOUT_SECONDS)
        if done.rc in (-1, 0xFFFFFFFF):
            raise _wsl_failure(done, "wsl_error")
        verdict = {**_verdict(done), **python_version_report(version)}
        return {**verdict, "exit_code": done.rc} if report_exit_code else verdict
    finally:
        try:
            _wsl(user, "~", ["rm", "-rf", "--", directory], SETUP_TIMEOUT_SECONDS)
        except Refusal:
            pass


def _is_blank(raw: str) -> bool:
    """An optional string parameter left at its ``all`` sentinel (or empty)."""
    return raw.strip() in ("", NO_VALUE)


def replay(
    ref: str,
    tests_raw: str,
    interpreter: str,
    wsl_user_raw: str,
    *,
    repo: str | Path | None = None,
    candidate_raw: str = NO_VALUE,
    patch_raw: str = NO_VALUE,
    where_raw: str = DEFAULT_WHERE,
) -> dict[str, Any]:
    """One replay of ``ref``; ``repo`` names the repository (``None``: the cwd's).

    A background caller passes ``repo`` so the replay never depends on cwd.
    ``candidate_raw``/``patch_raw``/``where_raw`` select the composed replay of
    ``posix_replay_candidate``; left at their defaults the run is the plain
    archive replay and nothing of that module is imported.
    """
    started = time.monotonic()
    payload: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "state": "error",
        "ref": ref,
        "commit_sha": None,
        "platform": "windows" if is_windows() else "macos" if is_macos() else "linux",
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "failing_tests": [],
        "tail": "",
    }
    scratch: Path | None = None
    try:
        tests = parse_tests(tests_raw)
        interpreter = _check_interpreter(interpreter)
        user = _check_wsl_user(wsl_user_raw)
        windows = _is_windows()
        composed = not (
            _is_blank(candidate_raw) and _is_blank(patch_raw) and where_raw.strip() == DEFAULT_WHERE
        )
        if windows and not composed and shutil.which("wsl") is None:
            raise Refusal("unavailable", "wsl_not_found")
        root, sha = resolve_commit(ref, repo=repo)
        payload["commit_sha"] = sha
        plan = None
        if composed:
            from . import posix_replay_candidate as composer

            plan = composer.prepare(ref, candidate_raw, patch_raw, where_raw, root)
        scratch = Path(tempfile.mkdtemp(prefix="aiworkhub-posix-replay-")).resolve()
        if scratch == root.resolve() or root.resolve() in scratch.parents:
            raise Refusal("error", "temp_inside_repository", str(scratch))
        archive = scratch / "archive.tar"
        export_archive(root, sha, archive)
        if plan is not None:
            payload.update(
                composer.run(
                    plan,
                    root,
                    scratch=scratch,
                    archive=archive,
                    tests=tests,
                    interpreter=interpreter,
                    user=user,
                    windows=windows,
                )
            )
        elif windows:
            payload.update(_run_in_wsl(archive, scratch, user, interpreter, tests))
        else:
            tree = scratch / "tree"
            tree.mkdir()
            safe_extract(archive, tree)
            payload.update(_verdict(_pytest_native(tree, interpreter, tests)))
    except Refusal as refusal:
        payload.update(state=refusal.state, reason=refusal.reason)
        if refusal.detail:
            payload["tail"] = refusal.detail[-TAIL_CHARS:]
    except (OSError, tarfile.TarError) as exc:
        payload.update(state="error", reason="replay_failed", tail=str(exc)[-TAIL_CHARS:])
    finally:
        if scratch is not None:
            payload["temp_removed"] = remove_tree(scratch)
    payload["duration_seconds"] = round(time.monotonic() - started, 3)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--tests", default=NO_VALUE)
    parser.add_argument("--interpreter", default="python3")
    parser.add_argument("--wsl-user", default=NO_VALUE)
    parser.add_argument("--candidate", default=NO_VALUE)
    parser.add_argument("--patch", default=NO_VALUE)
    parser.add_argument("--where", default=DEFAULT_WHERE)
    args = parser.parse_args(argv)
    payload = replay(
        args.ref,
        args.tests,
        args.interpreter,
        args.wsl_user,
        candidate_raw=args.candidate,
        patch_raw=args.patch,
        where_raw=args.where,
    )
    answered = payload["state"] in ("passed", "failed")
    # ``both`` is green only when both sides passed; one side's verdict never speaks for the other.
    green = payload["state"] == "passed" if payload.get("where") == "both" else answered
    return emit(payload, ok=green, code=0 if answered else 2)


if __name__ == "__main__":
    # Run the package module itself, not this ``__main__`` copy: the composer
    # imports ``Refusal`` from the package module and must raise the class
    # ``replay`` catches.
    from aiworkhub.recipes.posix_replay import main as _package_main

    sys.exit(_package_main())
