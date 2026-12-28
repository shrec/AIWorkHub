#!/usr/bin/env python3
"""Synchronize and verify AIWorkHub release metadata projections."""

from __future__ import annotations

import argparse
from contextlib import closing
import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Iterable


VERSION_LITERAL = re.compile(
    r'^__version__\s*=\s*["\']([^"\']+)["\']\s*$', re.MULTILINE
)
RUNTIME_LITERAL = re.compile(
    r'^(const EXPECTED_MCP_PACKAGE_VERSION\s*=\s*)["\']([^"\']+)["\'](;\s*)$',
    re.MULTILINE,
)
VALID_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
# A cut release is a plain MAJOR.MINOR.PATCH whose patch never passes 99:
# x.y.99 rolls over to x.(y+1).0, never to x.y.100.
RELEASE_TRIPLE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
PATCH_CEILING = 99


def _release_triple(version: str, role: str) -> tuple[int, int, int]:
    match = RELEASE_TRIPLE.fullmatch(version)
    if match is None:
        raise ValueError(f"{role} version {version!r} is not a MAJOR.MINOR.PATCH release")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def successor_version(current: str) -> str:
    """The patch release after ``current``; x.y.99 rolls over to x.(y+1).0."""
    major, minor, patch = _release_triple(current, "current")
    if patch >= PATCH_CEILING:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def validate_successor(current: str, proposed: str) -> None:
    """Raise unless ``proposed`` is a release above ``current`` with a patch of at most 99."""
    expected = successor_version(current)
    release = _release_triple(proposed, "release")
    if release[2] > PATCH_CEILING:
        raise ValueError(
            f"release {proposed} has patch {release[2]} > {PATCH_CEILING}: x.y.{PATCH_CEILING} "
            f"rolls over to x.(y+1).0, so the release after {current} is {expected}"
        )
    if release <= _release_triple(current, "current"):
        raise ValueError(
            f"release {proposed} is not greater than the current version {current}; "
            f"the next release is {expected}"
        )


def validate_release(current: str, proposed: str, *, tag_exists: bool) -> bool:
    """Accept ``proposed`` as a successor of ``current`` or as the working version itself.

    NF-2026-02783: a local VSIX build writes its version into the version files before the
    cut, so the cut's own version may equal ``current`` while no tag names it yet; the
    bump is then already done. Returns True for that working version, False for a
    successor. Raises ValueError for a version below ``current`` or a successor rule
    break (``validate_successor``), and for the working version once its tag exists.
    """
    if _release_triple(proposed, "release") == _release_triple(current, "current"):
        if tag_exists:
            raise ValueError(
                f"release {proposed} is the current version {current} and tag "
                f"v{proposed} already exists; the next release is "
                f"{successor_version(current)}"
            )
        return True
    validate_successor(current, proposed)
    return False


def changelog_versions(root: Path) -> set[str]:
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    return set(re.findall(r"^## \[([^]]+)\]", text, re.MULTILINE))


def tag_version(tag: str) -> str:
    return tag[1:] if tag.startswith("v") else tag


# The heading CHANGELOG.md opens one release's notes with (changelog_section).
CHANGELOG_HEADING = "## [{version}]"


def changelog_section(root: Path, tag: str) -> str:
    """Return the CHANGELOG.md text under the tag's own ``## [version]`` heading, or raise."""
    version = tag_version(tag)
    if VALID_VERSION.fullmatch(version) is None:
        raise ValueError(f"release tag is not release-safe: {tag!r}")
    heading = CHANGELOG_HEADING.format(version=version)
    lines = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("\n")
    start = next((index for index, line in enumerate(lines) if line.startswith(heading)), None)
    if start is None:
        raise ValueError(f"CHANGELOG.md has no {heading!r} section for release tag {tag!r}")
    section: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("## ["):
            break
        section.append(line)
    while section and not section[0].strip():
        section.pop(0)
    while section and not section[-1].strip():
        section.pop()
    if not section:
        raise ValueError(f"CHANGELOG.md section {heading!r} is empty; a release needs notes")
    return "\n".join(section)


# Release-gating documents the extension's own static test asserts, and this
# check did not. v0.10.78 was tagged with `check` reporting ok and CI then
# failed extension-static.test.js on all four platforms, twice over: the
# extension README had no "What's new in <version>" heading and the extension
# CHANGELOG had no "## <version> —" section. A local gate that passes while the
# release gate fails is worse than no local gate, because it is trusted. The
# root README's own release-current section is a narrative projection too, so
# it is gated the same way instead of drifting silently behind the changelog.
NARRATIVE_PROJECTIONS: tuple[tuple[str, str], ...] = (
    ("vscode-extension/README.md", "What's new in {version}"),
    ("vscode-extension/CHANGELOG.md", "## {version} —"),
    ("README.md", "What's new in {version}"),
)

# Each release prepended a "What's new" section, so the extension README grew to 116.
SINGLE_WHATS_NEW_READMES: tuple[str, ...] = ("README.md", "vscode-extension/README.md")
WHATS_NEW_HEADING = re.compile(r"^## What's new in ", re.MULTILINE)
# Every document a release carries that is written by hand before the cut.
RELEASE_DOCUMENTS: tuple[str, ...] = (
    "CHANGELOG.md",
    *(relative for relative, _template in NARRATIVE_PROJECTIONS),
)


def whats_new_gap(text: str, version: str) -> str | None:
    """Why a README is not exactly one ``## What's new in`` section naming ``version``."""
    headings = [
        text[match.end() :].split("\n", 1)[0].strip()
        for match in WHATS_NEW_HEADING.finditer(text)
    ]
    if len(headings) > 1:
        return (
            "more than one '## What's new in' section; keep only the current "
            "release, history lives in the CHANGELOG"
        )
    if not headings:
        return f"no '## What's new in {version}' section heading"
    named = headings[0]
    if not named.startswith(version) or named[len(version) : len(version) + 1].strip():
        return f"its '## What's new in' section names {named!r}, not {version}"
    return None


def narrative_mismatches(root: Path, version: str) -> dict[str, str]:
    """Report every release document that does not yet name this version."""
    missing: dict[str, str] = {}
    for relative, template in NARRATIVE_PROJECTIONS:
        needle = template.format(version=version)
        path = root / relative
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            missing[relative] = f"unreadable: {relative}"
            continue
        if needle not in text:
            missing[relative] = f"missing {needle!r}"
        elif relative in SINGLE_WHATS_NEW_READMES:
            gap = whats_new_gap(text, version)
            if gap is not None:
                missing[relative] = gap
    return missing


def without_release_text(relative: str, text: str, version: str) -> str:
    """Release document ``relative``'s ``text`` less the release text a cut of ``version`` writes.

    The release text is each section, from its ``## `` heading to the next one, that the
    release writes: CHANGELOG.md's CHANGELOG_HEADING section and the extension CHANGELOG's
    NARRATIVE_PROJECTIONS section for ``version``, and a README's one ``## What's new in``
    section, whatever release it names, as each release replaces the one before it. Two
    texts of one document that are equal after this differ in release text alone, which is
    how release_cut keeps such a document out of the test-impact selector's diff. Lines
    compare with LF endings; a path that is not one of RELEASE_DOCUMENTS is a KeyError.
    """

    templates = {"CHANGELOG.md": CHANGELOG_HEADING, **dict(NARRATIVE_PROJECTIONS)}
    heading = templates[relative].format(version=version)
    whats_new = relative in SINGLE_WHATS_NEW_READMES
    kept: list[str] = []
    released = False
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("## ") and whats_new:
            released = WHATS_NEW_HEADING.match(line) is not None
        elif line.startswith("## "):
            released = line.startswith(heading)
        if not released:
            kept.append(line)
    return "\n".join(kept)


CANONICAL_VERSION_FILE = "src/aiworkhub/_version.py"
# The generated projections: what ``sync`` rewrites and ``projected_versions``
# reads (tests/test_release_cut.py asserts both name the same files).
PROJECTION_FILES: tuple[str, ...] = (
    "vscode-extension/package.json",
    "vscode-extension/package-lock.json",
    "vscode-extension/extension.js",
    "server.json",
)


def canonical_version(root: Path) -> str:
    source = (root / CANONICAL_VERSION_FILE).read_text(encoding="utf-8")
    match = VERSION_LITERAL.search(source)
    if match is None:
        raise ValueError(f"canonical version literal is missing from {CANONICAL_VERSION_FILE}")
    version = match.group(1)
    if VALID_VERSION.fullmatch(version) is None:
        raise ValueError(f"canonical version is not release-safe: {version!r}")
    return version


def projected_versions(root: Path) -> dict[str, str]:
    package = json.loads((root / "vscode-extension" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "vscode-extension" / "package-lock.json").read_text(encoding="utf-8"))
    extension_source = (root / "vscode-extension" / "extension.js").read_text(encoding="utf-8")
    runtime_match = RUNTIME_LITERAL.search(extension_source)
    server = json.loads((root / "server.json").read_text(encoding="utf-8"))
    return {
        "vscode-extension/package.json": str(package.get("version") or "missing"),
        "vscode-extension/package-lock.json": str(lock.get("version") or "missing"),
        "vscode-extension/package-lock.json#packages-root": str(
            ((lock.get("packages") or {}).get("") or {}).get("version") or "missing"
        ),
        "vscode-extension/extension.js": runtime_match.group(2) if runtime_match else "missing",
        "server.json": str(server.get("version") or "missing"),
        "server.json#packages-0": str(
            ((server.get("packages") or [{}])[0] or {}).get("version") or "missing"
        ),
    }


def check(root: Path, *, tag: str = "") -> dict[str, object]:
    canonical = canonical_version(root)
    projections = projected_versions(root)
    mismatches = {
        path: version for path, version in projections.items() if version != canonical
    }
    normalized_tag = tag_version(tag)
    if tag and normalized_tag != canonical:
        mismatches["release-tag"] = normalized_tag
    if canonical not in changelog_versions(root):
        mismatches["CHANGELOG.md"] = f"missing [{canonical}] section"
    mismatches.update(narrative_mismatches(root, canonical))
    return {
        "ok": not mismatches,
        "canonical_source": CANONICAL_VERSION_FILE,
        "canonical_version": canonical,
        "projections": projections,
        "release_tag": tag,
        "mismatches": mismatches,
    }


def _write_text_preserving_newlines(path: Path, text: str) -> None:
    """Write ``text`` with the exact newlines it contains.

    ``Path.write_text`` opens in text mode, and on Windows that translates every
    "\\n" into "\\r\\n". Measured on this repository: one ``sync`` rewrote
    vscode-extension/extension.js, package.json and package-lock.json from LF to
    CRLF -- 11,332 line endings changed in extension.js alone -- which turned a
    three-line version bump into a whole-file diff and broke a test that matches
    the extension source with an "\\n}\\n\\nasync function" pattern. A metadata
    projection must change the version and nothing else.
    """

    path.write_text(text, encoding="utf-8", newline="")


def _write_json(path: Path, value: object) -> None:
    _write_text_preserving_newlines(
        path, json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    )


def sync(root: Path) -> dict[str, object]:
    version = canonical_version(root)
    package_path = root / "vscode-extension" / "package.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    package["version"] = version
    _write_json(package_path, package)

    lock_path = root / "vscode-extension" / "package-lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["version"] = version
    lock.setdefault("packages", {}).setdefault("", {})["version"] = version
    _write_json(lock_path, lock)

    extension_path = root / "vscode-extension" / "extension.js"
    extension_source = extension_path.read_text(encoding="utf-8")
    rewritten, count = RUNTIME_LITERAL.subn(
        lambda match: f'{match.group(1)}"{version}"{match.group(3)}',
        extension_source,
        count=1,
    )
    if count != 1:
        raise ValueError("extension runtime version projection is missing or ambiguous")
    _write_text_preserving_newlines(extension_path, rewritten)

    server_path = root / "server.json"
    server = json.loads(server_path.read_text(encoding="utf-8"))
    packages = server.get("packages")
    if not isinstance(packages, list) or not packages or not isinstance(packages[0], dict):
        raise ValueError("server.json packages[0] is missing")
    server["version"] = version
    packages[0]["version"] = version
    _write_json(server_path, server)
    return check(root)


def bump(root: Path, version: str) -> dict[str, object]:
    """Make ``version`` canonical, then project it the way ``sync`` does.

    Anything but a successor of the current canonical version is refused
    (``validate_successor``), except the current version itself: a local VSIX build
    already wrote it as the working version (NF-2026-02783), so the bump is done and
    this is a no-op that only reports ``check``. Whether a tag already names that
    version is the caller's rule (``validate_release``). Only the ``__version__``
    literal changes: the rest of the canonical file, its newlines included, is kept
    byte for byte.
    """

    current = canonical_version(root)
    if version == current:
        return check(root)
    validate_successor(current, version)
    path = root / CANONICAL_VERSION_FILE
    source = path.read_bytes().decode("utf-8")
    match = VERSION_LITERAL.search(source)
    if match is None:
        raise ValueError(f"canonical version literal is missing from {CANONICAL_VERSION_FILE}")
    _write_text_preserving_newlines(
        path, source[: match.start(1)] + version + source[match.end(1) :]
    )
    return sync(root)


def sha256sums(paths: Iterable[Path], output: Path) -> dict[str, str]:
    resolved = sorted((path.resolve() for path in paths), key=lambda path: path.name)
    if not resolved:
        raise ValueError("at least one release artifact is required")
    names = [path.name for path in resolved]
    if len(names) != len(set(names)):
        raise ValueError("release artifact basenames must be unique")
    digests: dict[str, str] = {}
    for path in resolved:
        if not path.is_file() or path.stat().st_size <= 0:
            raise ValueError(f"release artifact is missing or empty: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        digests[path.name] = digest
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        "".join(f"{digest}  {name}\n" for name, digest in digests.items()),
        encoding="utf-8",
    )
    return digests


CHECKSUM_NOTE = "Verify downloaded artifacts against the attached `SHA256SUMS`."


def write_release_notes(root: Path, tag: str, output: Path) -> None:
    notes = f"{changelog_section(root, tag)}\n\n{CHECKSUM_NOTE}\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    _write_text_preserving_newlines(output, notes)


# NF-2026-02824: draft the release notes of one version from the commits since the last
# release. The source of a bullet is a commit's ``Resolves: NF-...`` trailer, never its
# subject; the title and kind come from the NeedFix ledger, opened read-only.
NEEDFIX_DB = ".aiworkhub/tasking/needfix.sqlite"
EXTENSION_CHANGELOG = "vscode-extension/CHANGELOG.md"
EXTENSION_README = "vscode-extension/README.md"
GIT_TIMEOUT_SECONDS = 60
# The NeedFix kinds listed under "### Fixed"; every other kind is listed under "### Changed".
FIXED_KINDS = frozenset({"bug", "regression", "security_risk"})
DRAFT_GROUPS: tuple[str, ...] = ("Fixed", "Changed")
NEEDFIX_ID = re.compile(r"(?<![0-9A-Za-z-])NF-[0-9]{4}-[0-9]{5}(?![0-9A-Za-z])")
RESOLVES_LINE = re.compile(r"^Resolves:[ \t]*(.*)$", re.IGNORECASE)
PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")
DATE_LITERAL = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"git {args[0]} exceeded {GIT_TIMEOUT_SECONDS}s") from exc
    if done.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def newest_release_tag(root: Path) -> str:
    """The nearest ``v*`` tag reachable from HEAD, or raise."""
    try:
        return _git(root, "describe", "--tags", "--abbrev=0", "--match", "v*", "HEAD").strip()
    except ValueError as exc:
        raise ValueError(f"no v* tag is reachable from HEAD; pass --since ({exc})") from exc


def resolves_trailer_ids(message: str) -> list[str]:
    """The NeedFix ids in the ``Resolves:`` lines of a commit message's trailer block.

    The trailer block is the last paragraph of the message and never its first one, so a
    subject line that mentions ``Resolves: NF-...`` does not count.
    """
    paragraphs = PARAGRAPH_BREAK.split(message.replace("\r\n", "\n").strip("\n"))
    if len(paragraphs) < 2:
        return []
    found: list[str] = []
    for line in paragraphs[-1].split("\n"):
        match = RESOLVES_LINE.match(line)
        if match is not None:
            found.extend(NEEDFIX_ID.findall(match.group(1)))
    return found


def commits_since(root: Path, since: str) -> list[dict[str, object]]:
    """Each commit in ``since..HEAD``, newest first, with the NeedFix ids it resolves."""
    if not since or since.startswith("-"):
        raise ValueError(f"--since {since!r} is not a tag or commit")
    try:
        _git(root, "rev-parse", "--verify", "--quiet", f"{since}^{{commit}}")
    except ValueError as exc:
        raise ValueError(f"--since {since!r} is not a commit in this repository") from exc
    out = _git(root, "log", "--format=%H%x1f%s%x1f%B%x1e", f"{since}..HEAD")
    commits: list[dict[str, object]] = []
    for record in out.split("\x1e"):
        record = record.lstrip("\n")
        if not record.strip():
            continue
        sha, subject, body = record.split("\x1f", 2)
        commits.append({"sha": sha, "subject": subject, "ids": resolves_trailer_ids(body)})
    return commits


def needfix_titles(root: Path, ids: Iterable[str]) -> dict[str, tuple[str, str]]:
    """``{id: (title, kind)}`` read from the NeedFix ledger opened read-only; unknown ids raise."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    db = root / NEEDFIX_DB
    if not db.is_file():
        raise ValueError(f"{NEEDFIX_DB} is missing; cannot title {len(wanted)} resolved NeedFix")
    found: dict[str, tuple[str, str]] = {}
    try:
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            for needfix_id in wanted:
                row = conn.execute(
                    "SELECT title, kind FROM needfix WHERE id = ?", (needfix_id,)
                ).fetchone()
                if row is not None:
                    found[needfix_id] = (str(row[0]), str(row[1]))
    except sqlite3.Error as exc:
        raise ValueError(f"{NEEDFIX_DB} could not be read: {exc}") from exc
    unknown = [needfix_id for needfix_id in wanted if needfix_id not in found]
    if unknown:
        raise ValueError(f"commits resolve NeedFix absent from {NEEDFIX_DB}: {', '.join(unknown)}")
    return found


def _draft_groups(resolved: list[dict[str, object]]) -> list[tuple[str, list[str]]]:
    """The non-empty ``(group, bullets)`` pairs of ``resolved``, Fixed first."""
    bullets: dict[str, list[str]] = {group: [] for group in DRAFT_GROUPS}
    for entry in resolved:
        bullets[str(entry["section"])].append(f"- {entry['title']} ({entry['needfix_id']})")
    return [(group, bullets[group]) for group in DRAFT_GROUPS if bullets[group]]


def _section_text(heading: str, groups: list[tuple[str, list[str]]], *, bold: bool) -> str:
    lines = [heading, ""]
    if not groups:
        lines += ["No NeedFix record is resolved by these commits.", ""]
    for group, bullets in groups:
        lines += [f"**{group}**" if bold else f"### {group}", "", *bullets, ""]
    return "\n".join(lines)


def _with_newlines_of(original: str, text: str) -> str:
    return text.replace("\n", "\r\n") if "\r\n" in original else text


def _insert_section(text: str, section: str, before: "re.Pattern[str] | None") -> str:
    """Put ``section`` (LF text ending in a newline) before the first line ``before`` matches."""
    lines = text.split("\n")
    new_lines = section.split("\n")
    if before is not None:
        for index, line in enumerate(lines):
            if before.match(line):
                lines[index:index] = new_lines
                return "\n".join(lines)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join([*lines, "", *new_lines])


def _replace_whats_new(text: str, section: str) -> str:
    """Replace the one ``## What's new in`` section; with none, add it before the first ``## ``."""
    lines = text.split("\n")
    starts = [index for index, line in enumerate(lines) if WHATS_NEW_HEADING.match(line)]
    if len(starts) > 1:
        raise ValueError("more than one '## What's new in' section; refusing to guess which to replace")
    if not starts:
        return _insert_section(text, section, re.compile(r"^## "))
    start = starts[0]
    end = next(
        (index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    lines[start:end] = section.split("\n")
    return "\n".join(lines)


def draft_notes(
    root: Path,
    version: str,
    *,
    since: str = "",
    write: bool = False,
    date: str = "",
) -> dict[str, object]:
    """Draft (and with ``write`` insert) the release notes of ``version`` from its commits."""
    if VALID_VERSION.fullmatch(version) is None:
        raise ValueError(f"release version is not release-safe: {version!r}")
    stamp = date or datetime.date.today().isoformat()
    try:
        if DATE_LITERAL.fullmatch(stamp) is None:
            raise ValueError(stamp)
        datetime.date.fromisoformat(stamp)
    except ValueError:
        raise ValueError(f"--date {stamp!r} is not a real YYYY-MM-DD date") from None
    base = since or newest_release_tag(root)
    commits = commits_since(root, base)
    titles = needfix_titles(root, (i for commit in commits for i in commit["ids"]))  # type: ignore[union-attr]
    by_id: dict[str, list[str]] = {}
    for commit in commits:
        for needfix_id in commit["ids"]:  # type: ignore[union-attr]
            shas = by_id.setdefault(needfix_id, [])
            if commit["sha"] not in shas:
                shas.append(str(commit["sha"]))
    resolved: list[dict[str, object]] = []
    for needfix_id in sorted(by_id):
        title, kind = titles[needfix_id]
        resolved.append(
            {
                "needfix_id": needfix_id,
                "title": " ".join(title.split()),
                "kind": kind,
                "section": "Fixed" if kind in FIXED_KINDS else "Changed",
                "commits": by_id[needfix_id],
            }
        )
    unresolved = [
        {"sha": commit["sha"], "subject": commit["subject"]}
        for commit in commits
        if not commit["ids"]
    ]
    groups = _draft_groups(resolved)
    templates = dict(NARRATIVE_PROJECTIONS)
    readme_heading = "## " + templates["README.md"].format(version=version)
    extension_heading = f"{templates[EXTENSION_CHANGELOG].format(version=version)} {stamp}"
    sections = {
        "CHANGELOG.md": _section_text(
            f"{CHANGELOG_HEADING.format(version=version)} - {stamp}", groups, bold=False
        ),
        EXTENSION_CHANGELOG: _section_text(extension_heading, groups, bold=False),
        "README.md": _section_text(readme_heading, groups, bold=True),
        EXTENSION_README: _section_text(readme_heading, groups, bold=True),
    }
    result: dict[str, object] = {
        "version": version,
        "since": base,
        "sections": sections,
        "resolved": resolved,
        "unresolved_commits": unresolved,
    }
    if write:
        result["written"] = _write_draft(root, version, sections, bool(resolved))
    return result


def _read_document(root: Path, relative: str) -> str:
    """The text of one release document, or a ValueError naming why it cannot be read."""
    try:
        return (root / relative).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{relative} is unreadable: {exc}") from exc


def _lf_text(relative: str, original: str) -> str:
    """``original`` with LF endings; a file that mixes CRLF and LF is refused."""
    if "\r\n" in original and "\n" in original.replace("\r\n", ""):
        raise ValueError(f"{relative} mixes CRLF and LF line endings; nothing written")
    return original.replace("\r\n", "\n")


def _write_documents(
    root: Path,
    updated: dict[str, str],
    originals: dict[str, str],
    version: str,
    subject: str,
) -> list[str]:
    """Write ``updated``; a failed write or a failed release check restores every file touched."""
    written: list[str] = []
    try:
        for relative, text in updated.items():
            written.append(relative)  # before the write, so a partial write is restored too
            _write_text_preserving_newlines(root / relative, text)
        leftover = narrative_mismatches(root, version)
        if leftover:
            raise ValueError(f"{subject} do not satisfy the release check: {leftover}")
    except (OSError, ValueError):
        for relative in written:
            _write_text_preserving_newlines(root / relative, originals[relative])
        raise
    return written


def _write_draft(
    root: Path, version: str, sections: dict[str, str], has_notes: bool
) -> list[str]:
    """Insert the drafted sections; refuse, writing nothing, when the version already has one."""
    if not has_notes:
        raise ValueError("no commit resolves a NeedFix; refusing to write empty release notes")
    if version in changelog_versions(root):
        raise ValueError(f"CHANGELOG.md already has a section for {version}; nothing written")
    originals = {relative: _read_document(root, relative) for relative in sections}
    extension_marker = dict(NARRATIVE_PROJECTIONS)[EXTENSION_CHANGELOG].format(version=version)
    if extension_marker in originals[EXTENSION_CHANGELOG]:
        raise ValueError(f"{EXTENSION_CHANGELOG} already has a section for {version}; nothing written")
    updated: dict[str, str] = {}
    for relative, original in originals.items():
        text = _lf_text(relative, original)
        if relative == "CHANGELOG.md":
            text = _insert_section(
                text, sections[relative], re.compile(r"^## \[(?!Unreleased\])")
            )
        elif relative == EXTENSION_CHANGELOG:
            text = _insert_section(text, sections[relative], re.compile(r"^## "))
        else:
            text = _replace_whats_new(text, sections[relative])
        updated[relative] = _with_newlines_of(original, text)
    return _write_documents(root, updated, originals, version, "drafted notes")


class HighlightsMissing(ValueError):
    """The CHANGELOG section of a release has no ``### Highlights`` bullet to project."""


HIGHLIGHTS_HEADING = "### Highlights"
BULLET_LINE = re.compile(r"^[-*+] \S")
CHANGELOG_RELEASE_HEADING = re.compile(r"^## \[([^\]]+)\]")
# The documents project_notes fills from the CHANGELOG.md section, in report order.
PROJECTED_DOCUMENTS: tuple[str, ...] = (EXTENSION_CHANGELOG, "README.md", EXTENSION_README)


def _trim_blank_edges(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _changelog_release(
    root: Path, version: str
) -> tuple[list[str], list[str], str, str]:
    """The (body, highlight bullets, date, previous version) of ``version`` in CHANGELOG.md.

    Raises ValueError, naming the cause, when the section, its ``### Highlights`` bullets
    (HighlightsMissing), its ``- YYYY-MM-DD`` date or the release before it are absent.
    """
    lines = _lf_text("CHANGELOG.md", _read_document(root, "CHANGELOG.md")).split("\n")
    heading = CHANGELOG_HEADING.format(version=version)
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{heading}")), None)
    if start is None:
        raise ValueError(f"CHANGELOG.md has no {heading!r} section for {version}")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## [")), len(lines)
    )
    body = _trim_blank_edges(lines[start + 1 : end])
    if not body:
        raise ValueError(f"CHANGELOG.md section {heading!r} is empty; a release needs notes")
    marker = next((i for i, line in enumerate(body) if line.rstrip() == HIGHLIGHTS_HEADING), None)
    bullets: list[str] = []
    if marker is not None:
        for line in body[marker + 1 :]:
            if line.startswith("## ") or line.startswith("### "):
                break
            bullets.append(line)
        bullets = _trim_blank_edges(bullets)
    if not any(BULLET_LINE.match(line) for line in bullets):
        raise HighlightsMissing(
            f"CHANGELOG.md section {heading!r} has no '{HIGHLIGHTS_HEADING}' with at least "
            "one bullet to project into the other release documents"
        )
    dated = re.fullmatch(
        rf"{re.escape(heading)} - ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})", lines[start].rstrip()
    )
    date = dated.group(1) if dated is not None else ""
    try:
        datetime.date.fromisoformat(date)
    except ValueError:
        raise ValueError(
            f"CHANGELOG.md heading {lines[start]!r} is not '{heading} - YYYY-MM-DD' with a real date"
        ) from None
    previous = ""
    for line in lines[end:]:
        named = CHANGELOG_RELEASE_HEADING.match(line)
        if named is not None and named.group(1) != "Unreleased":
            previous = named.group(1)
            break
    if not previous:
        raise ValueError(
            f"CHANGELOG.md has no release before {version}; 'Highlights since' needs one"
        )
    return body, bullets, date, previous


def _replace_extension_section(text: str, section: str, prefix: str) -> str:
    """Replace the one ``prefix`` section; with none, insert ``section`` before the first ``## ``."""
    lines = text.split("\n")
    starts = [index for index, line in enumerate(lines) if line.startswith(prefix)]
    if len(starts) > 1:
        raise ValueError(
            f"{EXTENSION_CHANGELOG} has more than one {prefix!r} section; refusing to guess "
            "which to replace"
        )
    if not starts:
        return _insert_section(text, section, re.compile(r"^## "))
    start = starts[0]
    end = next(
        (index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    lines[start:end] = section.split("\n")
    return "\n".join(lines)


def _drop_unreleased_extension_sections(text: str, known: set[str], previous: str) -> str:
    """Drop the sections above ``previous`` whose version CHANGELOG.md does not have.

    A version renamed before its release leaves the section projected for its old name.
    """
    lines = text.split("\n")
    starts = [index for index, line in enumerate(lines) if line.startswith("## ")]
    kept = lines[: starts[0]] if starts else lines
    for index, start in enumerate(starts):
        version = lines[start][3:].partition(" ")[0]
        if version == previous:
            return "\n".join([*kept, *lines[start:]])
        if version in known:
            kept.extend(lines[start : starts[index + 1] if index + 1 < len(starts) else None])
    return text


def project_notes(root: Path, version: str, *, write: bool = False) -> dict[str, object]:
    """Fill the extension CHANGELOG and both READMEs from the CHANGELOG.md section of ``version``.

    Without ``write`` nothing is written and ``differs`` names the documents that would
    change; with it only those are written (and restored together on a failed write).
    """
    if VALID_VERSION.fullmatch(version) is None:
        raise ValueError(f"release version is not release-safe: {version!r}")
    body, bullets, date, previous = _changelog_release(root, version)
    templates = dict(NARRATIVE_PROJECTIONS)
    extension_prefix = templates[EXTENSION_CHANGELOG].format(version=version)
    readme_heading = "## " + templates["README.md"].format(version=version)
    extension_section = "\n".join([f"{extension_prefix} {date}", "", *body, ""])
    readme_section = "\n".join(
        [readme_heading, "", f"Highlights since {previous}:", "", *bullets, ""]
    )
    changelog = _lf_text("CHANGELOG.md", _read_document(root, "CHANGELOG.md"))
    known = {
        named.group(1)
        for named in map(CHANGELOG_RELEASE_HEADING.match, changelog.split("\n"))
        if named is not None
    }
    originals = {relative: _read_document(root, relative) for relative in PROJECTED_DOCUMENTS}
    updated: dict[str, str] = {}
    for relative, original in originals.items():
        text = _lf_text(relative, original)
        if relative == EXTENSION_CHANGELOG:
            text = _replace_extension_section(text, extension_section, extension_prefix)
            text = _drop_unreleased_extension_sections(text, known, previous)
        else:
            try:
                text = _replace_whats_new(text, readme_section)
            except ValueError as refusal:
                raise ValueError(f"{relative}: {refusal}") from refusal
        updated[relative] = _with_newlines_of(original, text)
    differs = [relative for relative in PROJECTED_DOCUMENTS if updated[relative] != originals[relative]]
    result: dict[str, object] = {
        "version": version,
        "date": date,
        "previous": previous,
        "differs": differs,
    }
    if write:
        result["written"] = (
            _write_documents(
                root,
                {relative: updated[relative] for relative in differs},
                originals,
                version,
                "projected notes",
            )
            if differs
            else []
        )
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    subparsers = parser.add_subparsers(dest="command", required=True)
    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("--tag", default="")
    subparsers.add_parser("sync")
    bump_parser = subparsers.add_parser("bump")
    bump_parser.add_argument("version")
    sums_parser = subparsers.add_parser("checksums")
    sums_parser.add_argument("--output", type=Path, required=True)
    sums_parser.add_argument("artifacts", type=Path, nargs="+")
    notes_parser = subparsers.add_parser("notes")
    notes_parser.add_argument("--tag", required=True)
    notes_parser.add_argument("--output", type=Path, required=True)
    draft_parser = subparsers.add_parser("draft-notes")
    draft_parser.add_argument("--version", required=True)
    draft_parser.add_argument("--since", default="")
    draft_parser.add_argument("--date", default="")
    draft_parser.add_argument("--write", action="store_true")
    project_parser = subparsers.add_parser("project-notes")
    project_parser.add_argument("--version", required=True)
    project_parser.add_argument("--write", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "check":
            result = check(root, tag=args.tag)
        elif args.command == "sync":
            result = sync(root)
        elif args.command == "bump":
            result = bump(root, args.version)
        elif args.command == "draft-notes":
            drafted = draft_notes(
                root,
                args.version,
                since=args.since,
                write=args.write,
                date=args.date,
            )
            print(json.dumps(drafted, indent=2, sort_keys=True))
            return 0
        elif args.command == "project-notes":
            projected = project_notes(root, args.version, write=args.write)
            print(json.dumps(projected, indent=2, sort_keys=True))
            return 0
        elif args.command == "notes":
            write_release_notes(root, args.tag, args.output)
            result = {"ok": True, "output": str(args.output), "release_tag": args.tag}
        else:
            result = {
                "ok": True,
                "output": str(args.output),
                "sha256": sha256sums(args.artifacts, args.output),
            }
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
