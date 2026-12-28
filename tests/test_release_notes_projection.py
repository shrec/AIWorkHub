"""scripts/release_metadata.py project-notes: the CHANGELOG.md section fills three documents.

Every test runs against files under tmp_path; nothing reads or writes the real repository.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "aiworkhub_release_metadata_projection", ROOT / "scripts" / "release_metadata.py"
)
assert SPEC is not None and SPEC.loader is not None
release_metadata = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = release_metadata
SPEC.loader.exec_module(release_metadata)

VERSION = "1.2.4"
PREVIOUS = "1.2.3"
EXTENSION_CHANGELOG = "vscode-extension/CHANGELOG.md"
README = "README.md"
EXTENSION_README = "vscode-extension/README.md"
PROJECTED = (EXTENSION_CHANGELOG, README, EXTENSION_README)
DOCUMENTS = ("CHANGELOG.md", *PROJECTED)

BULLETS = (
    "- First, see [the guide](docs/guide.md#setup) and [below](#fixed).\n"
    "  A continued line.\n"
    "- Second."
)
BODY = f"### Highlights\n\n{BULLETS}\n\n### Fixed\n\n- A fix (NF-2026-00001)"
CHANGELOG = (
    "# Changelog\n\n## [Unreleased]\n\n"
    f"## [{VERSION}] - 2026-02-03\n\n{BODY}\n\n"
    f"## [{PREVIOUS}] - 2026-01-01\n\n### Fixed\n\n- old\n"
)
EXTENSION_SECTION = f"## {VERSION} — 2026-02-03\n\n{BODY}\n\n"
README_SECTION = f"## What's new in {VERSION}\n\nHighlights since {PREVIOUS}:\n\n{BULLETS}\n\n"

OLD_EXTENSION_CHANGELOG = f"# Ext Changelog\n\n## {PREVIOUS} — 2026-01-01\n\n### Fixed\n\n- old\n"
OLD_README = f"# Project\n\n## What's new in {PREVIOUS}\n\n- old note\n\n## Other\n\ntext\n"

PROJECTED_EXTENSION_CHANGELOG = (
    f"# Ext Changelog\n\n{EXTENSION_SECTION}"
    f"## {PREVIOUS} — 2026-01-01\n\n### Fixed\n\n- old\n"
)
PROJECTED_README = f"# Project\n\n{README_SECTION}## Other\n\ntext\n"


def _put(root: Path, relative: str, text: str, newline: str = "\n") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\n", newline).encode("utf-8"))


def _repo(
    root: Path,
    *,
    newline: str = "\n",
    changelog: str = CHANGELOG,
    extension_changelog: str = OLD_EXTENSION_CHANGELOG,
    readme: str = OLD_README,
    extension_readme: str = OLD_README,
) -> Path:
    _put(root, "CHANGELOG.md", changelog, newline)
    _put(root, EXTENSION_CHANGELOG, extension_changelog, newline)
    _put(root, README, readme, newline)
    _put(root, EXTENSION_README, extension_readme, newline)
    return root


def _snapshot(root: Path) -> dict[str, bytes]:
    return {name: (root / name).read_bytes() for name in DOCUMENTS}


def _expected(text: str, newline: str) -> bytes:
    return text.replace("\n", newline).encode("utf-8")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_projection_replaces_and_inserts_each_document_and_a_second_run_writes_nothing(
    tmp_path: Path, newline: str
) -> None:
    root = _repo(tmp_path, newline=newline)
    before = _snapshot(root)

    result = release_metadata.project_notes(root, VERSION, write=True)

    assert result["date"] == "2026-02-03" and result["previous"] == PREVIOUS
    assert result["differs"] == list(PROJECTED) and result["written"] == list(PROJECTED)
    after = _snapshot(root)
    assert after["CHANGELOG.md"] == before["CHANGELOG.md"]
    assert after[EXTENSION_CHANGELOG] == _expected(PROJECTED_EXTENSION_CHANGELOG, newline)
    assert after[README] == _expected(PROJECTED_README, newline)
    assert after[EXTENSION_README] == _expected(PROJECTED_README, newline)

    again = release_metadata.project_notes(root, VERSION, write=True)

    assert again["differs"] == [] and again["written"] == []
    assert _snapshot(root) == after


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_projection_inserts_a_missing_readme_section_and_replaces_a_stale_extension_one(
    tmp_path: Path, newline: str
) -> None:
    stale = (
        f"# Ext Changelog\n\n## {VERSION} — 2025-01-01\n\nstale text\n\n"
        f"## {PREVIOUS} — 2026-01-01\n\n- old\n"
    )
    root = _repo(
        tmp_path,
        newline=newline,
        extension_changelog=stale,
        readme="# Project\n\n## Other\n\ntext\n",
        extension_readme="# Project\n",
    )

    release_metadata.project_notes(root, VERSION, write=True)

    after = _snapshot(root)
    assert after[EXTENSION_CHANGELOG] == _expected(
        f"# Ext Changelog\n\n{EXTENSION_SECTION}## {PREVIOUS} — 2026-01-01\n\n- old\n", newline
    )
    assert after[README] == _expected(f"# Project\n\n{README_SECTION}## Other\n\ntext\n", newline)
    assert after[EXTENSION_README] == _expected(f"# Project\n\n{README_SECTION.rstrip()}\n", newline)
    assert release_metadata.project_notes(root, VERSION)["differs"] == []


@pytest.mark.parametrize("renamed", ["1.2.5", "1.2.4-rc.1"])
def test_a_version_renamed_before_release_leaves_no_section_behind(
    tmp_path: Path, renamed: str
) -> None:
    leftover = f"## {renamed} — 2026-02-02\n\n- projected under the old name\n\n"
    root = _repo(
        tmp_path,
        extension_changelog=OLD_EXTENSION_CHANGELOG.replace("## ", f"{leftover}## ", 1),
    )

    release_metadata.project_notes(root, VERSION, write=True)

    assert _snapshot(root)[EXTENSION_CHANGELOG] == _expected(PROJECTED_EXTENSION_CHANGELOG, "\n")


def test_an_older_extension_section_that_only_that_document_has_is_kept(tmp_path: Path) -> None:
    older = "\n## 1.0.0 — 2025-01-01\n\n- only here\n"
    root = _repo(tmp_path, extension_changelog=OLD_EXTENSION_CHANGELOG + older)

    release_metadata.project_notes(root, VERSION, write=True)

    after = _snapshot(root)[EXTENSION_CHANGELOG]
    assert after == _expected(PROJECTED_EXTENSION_CHANGELOG + older, "\n")


def test_without_write_nothing_is_written_and_the_differing_documents_are_named(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path, readme=PROJECTED_README)
    before = _snapshot(root)

    result = release_metadata.project_notes(root, VERSION)

    assert "written" not in result
    assert result["differs"] == [EXTENSION_CHANGELOG, EXTENSION_README]
    assert _snapshot(root) == before


def test_only_the_differing_documents_are_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, readme=PROJECTED_README)
    writes: list[str] = []
    real = release_metadata._write_text_preserving_newlines

    def spy(path: Path, text: str) -> None:
        writes.append(path.relative_to(root).as_posix())
        real(path, text)

    monkeypatch.setattr(release_metadata, "_write_text_preserving_newlines", spy)

    result = release_metadata.project_notes(root, VERSION, write=True)

    assert writes == [EXTENSION_CHANGELOG, EXTENSION_README]
    assert result["written"] == writes


def _changelog_of(section: str, tail: str = f"## [{PREVIOUS}] - 2026-01-01\n\n- old\n") -> str:
    return f"# Changelog\n\n{section}{tail}"


@pytest.mark.parametrize(
    ("overrides", "why"),
    [
        (
            {"changelog": f"# Changelog\n\n## [{PREVIOUS}] - 2026-01-01\n\n- old\n"},
            f"no '## [{VERSION}]' section",
        ),
        (
            {"changelog": _changelog_of(f"## [{VERSION}] - 2026-02-03\n\n- plain\n\n")},
            "'### Highlights'",
        ),
        (
            {
                "changelog": _changelog_of(
                    f"## [{VERSION}] - 2026-02-03\n\n### Highlights\n\nprose only\n\n"
                    "### Fixed\n\n- a\n\n"
                )
            },
            "'### Highlights'",
        ),
        (
            {
                "changelog": _changelog_of(
                    f"## [{VERSION}] - 2026-02-03\n\n### Fixed\n\n- a\n\n### Highlights\n\n"
                )
            },
            "'### Highlights'",
        ),
        (
            {"changelog": _changelog_of(f"## [{VERSION}]\n\n### Highlights\n\n- a\n\n")},
            "YYYY-MM-DD",
        ),
        (
            {"changelog": _changelog_of(f"## [{VERSION}] - 2026-02-30\n\n### Highlights\n\n- a\n\n")},
            "real date",
        ),
        (
            {"changelog": f"# Changelog\n\n## [{VERSION}] - 2026-02-03\n\n### Highlights\n\n- a\n"},
            "no release before",
        ),
        (
            {"readme": OLD_README + f"\n## What's new in {PREVIOUS}\n\n- again\n"},
            "README.md: more than one",
        ),
        (
            {"extension_readme": OLD_README + f"\n## What's new in {PREVIOUS}\n\n- again\n"},
            "vscode-extension/README.md: more than one",
        ),
        ({"readme": "# Project\r\n\n## Other\r\n"}, "README.md mixes CRLF and LF"),
        (
            {
                "extension_changelog": (
                    f"{OLD_EXTENSION_CHANGELOG}\n## {VERSION} — a\n\n## {VERSION} — b\n"
                )
            },
            "more than one",
        ),
    ],
)
def test_a_refusal_names_its_cause_and_writes_nothing(
    tmp_path: Path, overrides: dict[str, Any], why: str
) -> None:
    root = _repo(tmp_path, **overrides)
    before = _snapshot(root)

    with pytest.raises(ValueError) as raised:
        release_metadata.project_notes(root, VERSION, write=True)

    assert why in str(raised.value)
    assert _snapshot(root) == before


def test_a_changelog_without_highlights_raises_the_named_subclass(tmp_path: Path) -> None:
    root = _repo(tmp_path, changelog=_changelog_of(f"## [{VERSION}] - 2026-02-03\n\n- plain\n\n"))

    with pytest.raises(release_metadata.HighlightsMissing):
        release_metadata.project_notes(root, VERSION)


def test_an_unsafe_version_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    with pytest.raises(ValueError, match="not release-safe"):
        release_metadata.project_notes(root, "1.2.4/../x", write=True)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_failed_second_write_restores_every_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newline: str
) -> None:
    root = _repo(tmp_path, newline=newline)
    before = _snapshot(root)
    real = release_metadata._write_text_preserving_newlines
    calls = 0

    def failing_second(path: Path, text: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(release_metadata, "_write_text_preserving_newlines", failing_second)

    with pytest.raises(OSError, match="disk full"):
        release_metadata.project_notes(root, VERSION, write=True)

    assert _snapshot(root) == before


def test_the_project_notes_command_reports_and_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    before = _snapshot(root)

    assert release_metadata.main(["--root", str(root), "project-notes", "--version", VERSION]) == 0
    reported = json.loads(capsys.readouterr().out)
    assert reported["differs"] == list(PROJECTED) and "written" not in reported
    assert _snapshot(root) == before

    argv = ["--root", str(root), "project-notes", "--version", VERSION, "--write"]
    assert release_metadata.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["written"] == list(PROJECTED)
    assert (root / README).read_text(encoding="utf-8") == PROJECTED_README

    _put(root, "CHANGELOG.md", "# Changelog\n")
    assert release_metadata.main(argv) == 2
    assert "no '## [1.2.4]' section" in json.loads(capsys.readouterr().out)["error"]
