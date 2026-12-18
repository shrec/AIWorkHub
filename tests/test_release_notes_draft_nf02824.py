"""scripts/release_metadata.py draft-notes: release notes drafted from Resolves trailers.

Every test runs against a throwaway git repository and a throwaway needfix.sqlite
under tmp_path; nothing reads or writes the real repository.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "aiworkhub_release_metadata_draft", ROOT / "scripts" / "release_metadata.py"
)
assert SPEC is not None and SPEC.loader is not None
release_metadata = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = release_metadata
SPEC.loader.exec_module(release_metadata)

VERSION = "1.2.4"
DATE = "2026-02-03"
BUG_ID = "NF-2026-00001"
IDEA_ID = "NF-2026-00002"
SUBJECT_ONLY_ID = "NF-2026-00003"
DOCUMENTS = (
    "CHANGELOG.md",
    "vscode-extension/CHANGELOG.md",
    "README.md",
    "vscode-extension/README.md",
)
README = "# Project\n\n## What's new in 1.2.3\n\n- old note\n\n## Other\n\ntext\n"
FILES = {
    "CHANGELOG.md": (
        "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-01-01\n\n### Fixed\n\n- old (NF-2025-00001)\n"
    ),
    "vscode-extension/CHANGELOG.md": (
        "# Ext Changelog\n\n## 1.2.3 — 2026-01-01\n\n### Fixed\n\n- old\n"
    ),
    "README.md": README,
    "vscode-extension/README.md": README,
}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Draft Test",
            "-c",
            "user.email=draft-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, f"git {args} exited {done.returncode}: {done.stderr}"
    return done.stdout.strip()


def _commit(repo: Path, *messages: str) -> str:
    argv = ["commit", "--allow-empty"]
    for message in messages:
        argv += ["-m", message]
    _git(repo, *argv)
    return _git(repo, "rev-parse", "HEAD")


def _snapshot(repo: Path) -> dict[str, bytes]:
    return {name: (repo / name).read_bytes() for name in DOCUMENTS}


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for relative, text in FILES.items():
        _write(root, relative, text)
    _git(root, "add", *FILES)
    _commit(root, "release 1.2.3")
    _git(root, "tag", "v1.2.3")
    db = root / ".aiworkhub" / "tasking" / "needfix.sqlite"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE needfix (id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL)")
    conn.executemany(
        "INSERT INTO needfix VALUES (?, ?, ?)",
        [
            (BUG_ID, "Fix the parser crash", "bug"),
            (IDEA_ID, "Speed up the index", "improvement"),
            (SUBJECT_ONLY_ID, "Never resolved by subject", "bug"),
        ],
    )
    conn.commit()
    conn.close()
    return root


def _three_commits(repo: Path) -> tuple[str, str, str]:
    first = _commit(repo, "Fix parser", f"Resolves: {BUG_ID}")
    second = _commit(repo, "Faster index", "Some detail.", f"Resolves: {IDEA_ID}")
    third = _commit(repo, "Tidy without a trailer")
    return first, second, third


def _run(repo: Path, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, object]]:
    code = release_metadata.main(["--root", str(repo), "draft-notes", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_dry_run_groups_by_kind_lists_unresolved_and_writes_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _first, _second, third = _three_commits(repo)
    before = _snapshot(repo)
    code, result = _run(repo, capsys, "--version", VERSION, "--date", DATE)
    assert code == 0
    assert set(result) == {"version", "since", "sections", "resolved", "unresolved_commits"}
    assert result["version"] == VERSION
    assert result["since"] == "v1.2.3"
    assert [entry["needfix_id"] for entry in result["resolved"]] == [BUG_ID, IDEA_ID]
    assert result["unresolved_commits"] == [{"sha": third, "subject": "Tidy without a trailer"}]
    changelog = result["sections"]["CHANGELOG.md"]
    assert changelog.startswith(f"## [{VERSION}] - {DATE}\n")
    fixed = changelog.index("### Fixed")
    changed = changelog.index("### Changed")
    assert fixed < changelog.index(f"- Fix the parser crash ({BUG_ID})") < changed
    assert changed < changelog.index(f"- Speed up the index ({IDEA_ID})")
    assert result["sections"]["vscode-extension/CHANGELOG.md"].startswith(f"## {VERSION} — {DATE}\n")
    assert result["sections"]["README.md"].startswith(f"## What's new in {VERSION}\n")
    assert _snapshot(repo) == before


def test_since_defaults_to_newest_tag_and_can_be_given(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _commit(repo, "Old fix", f"Resolves: {BUG_ID}")
    _git(repo, "tag", "v1.2.4-rc")
    _commit(repo, "New fix", f"Resolves: {IDEA_ID}")
    _, defaulted = _run(repo, capsys, "--version", VERSION, "--date", DATE)
    assert defaulted["since"] == "v1.2.4-rc"
    assert [entry["needfix_id"] for entry in defaulted["resolved"]] == [IDEA_ID]
    _, explicit = _run(repo, capsys, "--version", VERSION, "--since", "v1.2.3", "--date", DATE)
    assert [entry["needfix_id"] for entry in explicit["resolved"]] == [BUG_ID, IDEA_ID]


def test_write_inserts_changelogs_and_replaces_each_readme_section(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _three_commits(repo)
    code, result = _run(repo, capsys, "--version", VERSION, "--date", DATE, "--write")
    assert code == 0
    assert sorted(result["written"]) == sorted(DOCUMENTS)
    assert release_metadata.narrative_mismatches(repo, VERSION) == {}
    for relative in ("README.md", "vscode-extension/README.md"):
        text = (repo / relative).read_text(encoding="utf-8")
        assert text.count("## What's new in") == 1
        assert "1.2.3" not in text
        assert f"- Fix the parser crash ({BUG_ID})" in text
        assert text.endswith("## Other\n\ntext\n")
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert changelog.index("## [Unreleased]") < changelog.index(f"## [{VERSION}]") < changelog.index("## [1.2.3]")
    assert f"- Speed up the index ({IDEA_ID})" in changelog
    extension = (repo / "vscode-extension/CHANGELOG.md").read_text(encoding="utf-8")
    assert extension.index(f"## {VERSION} — {DATE}") < extension.index("## 1.2.3")
    assert "Tidy without a trailer" not in changelog + extension


@pytest.mark.parametrize("present", ["CHANGELOG.md", "vscode-extension/CHANGELOG.md"])
def test_write_refuses_when_the_version_section_exists(
    repo: Path, capsys: pytest.CaptureFixture[str], present: str
) -> None:
    _three_commits(repo)
    section = f"## [{VERSION}] - {DATE}\n\n" if present == "CHANGELOG.md" else f"## {VERSION} — {DATE}\n\n"
    path = repo / present
    path.write_bytes((path.read_text(encoding="utf-8") + "\n" + section + "- hand written\n").encode("utf-8"))
    before = _snapshot(repo)
    code, result = _run(repo, capsys, "--version", VERSION, "--date", DATE, "--write")
    assert code != 0
    assert result["ok"] is False
    assert _snapshot(repo) == before


def test_subject_only_resolves_does_not_count(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    subject = _commit(repo, f"Fix it Resolves: {SUBJECT_ONLY_ID}")
    lone = _commit(repo, f"Resolves: {SUBJECT_ONLY_ID}")
    prose = _commit(
        repo,
        "Subject",
        f"The body mentions Resolves: {SUBJECT_ONLY_ID} inline.",
        "Signed-off-by: A <a@example.invalid>",
    )
    code, result = _run(repo, capsys, "--version", VERSION, "--date", DATE)
    assert code == 0
    assert result["resolved"] == []
    assert {entry["sha"] for entry in result["unresolved_commits"]} == {subject, lone, prose}


def test_unknown_needfix_is_refused_not_dropped(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _commit(repo, "Fix", "Resolves: NF-2026-09999")
    before = _snapshot(repo)
    code = release_metadata.main(["--root", str(repo), "draft-notes", "--version", VERSION, "--write"])
    assert code != 0
    assert "NF-2026-09999" in capsys.readouterr().out
    assert _snapshot(repo) == before


@pytest.mark.parametrize("date", ["2026-13-45", "2026-02-30"])
def test_impossible_date_is_refused(repo: Path, capsys: pytest.CaptureFixture[str], date: str) -> None:
    _three_commits(repo)
    code, result = _run(repo, capsys, "--version", VERSION, "--date", date)
    assert code != 0
    assert result["ok"] is False


def test_write_refuses_mixed_line_endings(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _three_commits(repo)
    _write(repo, "README.md", README.replace("\n", "\r\n", 1))
    before = _snapshot(repo)
    code, result = _run(repo, capsys, "--version", VERSION, "--date", DATE, "--write")
    assert code != 0
    assert "mixes CRLF and LF" in str(result["error"])
    assert _snapshot(repo) == before


def test_output_is_ascii_json_for_a_non_ascii_title(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    title = "Fix the parser crash " + chr(0x2014) + " " + chr(0x10DD)
    conn = sqlite3.connect(repo / ".aiworkhub" / "tasking" / "needfix.sqlite")
    conn.execute("UPDATE needfix SET title = ? WHERE id = ?", (title, BUG_ID))
    conn.commit()
    conn.close()
    _three_commits(repo)
    code = release_metadata.main(["--root", str(repo), "draft-notes", "--version", VERSION, "--date", DATE])
    out = capsys.readouterr().out
    assert code == 0
    assert out.isascii()
    assert json.loads(out)["resolved"][0]["title"] == title
