"""NF-2026-02823: the private-name guard also scans what a release adds.

Every name here is synthetic (the NF-2026-02512 fixtures'). ``scan_diff`` checks only the
lines ``since..HEAD`` adds to tracked text files, the paths it adds, and its commit
messages; it reports path:line or sha:line and counts, never the name. Lines that existed
at ``since`` never block, a clean diff passes, and no list is a no-op.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from aiworkhub import private_names

GUARD_TESTS = "test_private_names_guard_nf02512"


def _guard_tests() -> ModuleType:
    """The NF-2026-02512 test module, the one owner of the synthetic names, the deny-list
    fixture, the no-echo check, the git fixture and the release_cut loader."""

    for name in (GUARD_TESTS, f"tests.{GUARD_TESTS}"):
        if name in sys.modules:
            return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        f"nf02823_{GUARD_TESTS}", Path(__file__).with_name(f"{GUARD_TESTS}.py")
    )
    assert spec is not None and spec.loader is not None
    if spec.name in sys.modules:
        return sys.modules[spec.name]
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


guard = _guard_tests()
NAME: str = guard.NAME
OTHER: str = guard.OTHER


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    private_names.clear_cache()
    yield
    private_names.clear_cache()


def _write(repo: Path, relative: str, data: str | bytes) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


def _commit(repo: Path, message: str, *paths: str) -> str:
    guard.git_fixture(repo, "add", "--", *paths)
    guard.git_fixture(repo, "commit", "-q", "-m", message)
    return guard.git_fixture(repo, "rev-parse", "HEAD").strip()


def _base_repo(tmp_path: Path, *, listed: bool = True) -> Path:
    """A repository tagged at a release whose README already names a listed name."""

    repo = tmp_path / "repo"
    repo.mkdir()
    guard.git_fixture(repo, "init", "-q")
    _write(repo, "README.md", f"intro\nlegacy line about {NAME}\nend\n")
    _write(repo, "docs/guide.md", "guide\n")
    _commit(repo, f"seed, mentioning {NAME} before the release", "README.md", "docs/guide.md")
    guard.git_fixture(repo, "tag", guard.RELEASE_TAG)
    if listed:
        guard._synthetic_list(repo)  # git-ignored in a real repo; never added here
    return repo


def _scan(repo: Path) -> dict[str, Any]:
    deny = private_names.load(repo)
    assert deny is not None
    return private_names.scan_diff(repo, guard.RELEASE_TAG, deny)


def _cli(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
    code = private_names.main(["scan", "--since", guard.RELEASE_TAG, "--repo", str(repo)])
    out = capsys.readouterr().out
    return code, json.loads(out), out


# -- reproduction ----------------------------------------------------------------------


def test_scan_diff_reports_an_added_line_and_a_commit_message_by_place_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _base_repo(tmp_path)
    _write(repo, "README.md", f"intro\nlegacy line about {NAME}\nend\nbuilt for {NAME.upper()}\n")
    added = _commit(repo, "extend the readme", "README.md")
    _write(repo, "docs/guide.md", "guide\nmore\n")
    named = _commit(repo, f"tune the guide\n\nas {OTHER.lower()} asked", "docs/guide.md")

    found = _scan(repo)
    assert found["commits"] == 2
    assert found["added_lines"] == 2
    assert found["hits"] == [
        {"kind": "line", "where": "README.md", "line": 4},
        {"kind": "commit", "where": named, "line": 3},
    ]
    failure = private_names.diff_scan_failure(found["hits"])
    assert "private_name_in_added_line:README.md:4" in failure
    assert f"private_name_in_commit_message:{named}:3" in failure
    assert failure.endswith("hits=2")
    assert added not in failure  # its message names nothing
    guard._no_echo(failure, json.dumps(found))

    code, report, out = _cli(repo, capsys)
    assert code == 1
    assert report["state"] == "hit" and report["hit_count"] == 2
    assert report["hits"][0].startswith("private_name_in_added_line:README.md:4")
    guard._no_echo(out)


def test_an_added_path_naming_a_listed_name_is_reported_under_its_alias(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    relative = f"notes/{NAME}/plan.md"
    _write(repo, relative, "plan\n")
    _commit(repo, "add a plan", relative)
    found = _scan(repo)
    shown = f"notes/{private_names.DEFAULT_ALIAS}/plan.md"
    assert found["hits"] == [{"kind": "path", "where": shown, "line": 0}]
    failure = private_names.diff_scan_failure(found["hits"])
    assert failure == f"private_name_in_added_path:{shown}; hits=1"
    guard._no_echo(failure, json.dumps(found))


def test_binary_files_are_skipped_and_a_plus_plus_line_is_content(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    _write(repo, "blob.bin", b"\x00\x01" + NAME.encode("utf-8") + b"\x00\x02")
    _write(repo, "docs/guide.md", f"guide\n++ {NAME} heading\n")
    _commit(repo, "binary and guide", "blob.bin", "docs/guide.md")
    found = _scan(repo)
    assert found["hits"] == [{"kind": "line", "where": "docs/guide.md", "line": 2}]


def test_a_text_file_marked_undiffable_by_attribute_is_still_scanned(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    _write(repo, ".gitattributes", "secret.txt -diff\n")
    _write(repo, "secret.txt", f"one\nfor {NAME}\n")
    _commit(repo, "attributes and a file", ".gitattributes", "secret.txt")
    found = _scan(repo)
    assert found["hits"] == [{"kind": "line", "where": "secret.txt", "line": 2}]
    assert found["added_lines"] == 3
    guard._no_echo(json.dumps(found))


def test_parse_added_lines_counts_new_side_lines_per_hunk() -> None:
    patch = "\n".join(
        [
            "diff --git a/x.txt b/x.txt",
            "index 1..2 100644",
            "--- a/x.txt",
            "+++ b/x.txt",
            "@@ -2 +2 @@",
            "-old",
            "+new two",
            "@@ -9,0 +10,2 @@",
            "+ten",
            "+++ eleven",
            "\\ No newline at end of file",
            'diff --git "a/q\\"uote.txt" "b/q\\"uote.txt"',
            "new file mode 100644",
            "--- /dev/null",
            '+++ "b/q\\"uote.txt"',
            "@@ -0,0 +1 @@",
            "+first",
            "",
        ]
    )
    assert list(private_names.parse_added_lines(patch)) == [
        ("x.txt", 2, "new two"),
        ("x.txt", 10, "ten"),
        ("x.txt", 11, "++ eleven"),
        ('q"uote.txt', 1, "first"),
    ]
    with pytest.raises(private_names.PrivateNamesError) as caught:
        list(private_names.parse_added_lines("diff --git a/x b/x\n@@ broken @@\n"))
    assert str(caught.value) == "tracked_diff_unavailable:unparsable_hunk_header"


def _hunks(*lines: str) -> list[tuple[str, int, str]]:
    patch = "\n".join(["diff --git a/x b/x", "--- a/x", "+++ b/x", *lines, ""])
    return list(private_names.parse_added_lines(patch))


def test_parse_added_lines_counts_a_context_line_between_added_lines() -> None:
    assert _hunks("@@ -4 +4,3 @@", "+four", " kept", "+six") == [("x", 4, "four"), ("x", 6, "six")]


def test_parse_added_lines_skips_only_the_old_last_line_that_gained_its_newline() -> None:
    marker = "\\ No newline at end of file"
    # The re-emitted line is skipped once and still counted; a second copy of it is new.
    assert _hunks("@@ -3 +3,3 @@", "-last", marker, "+last", "+last", "+more") == [
        ("x", 4, "last"),
        ("x", 5, "more"),
    ]
    # A changed last line is new text, and the memory ends with its hunk.
    assert _hunks(
        "@@ -3 +3 @@", "-last", marker, "+last one", "@@ -9,0 +10 @@", "+last"
    ) == [("x", 3, "last one"), ("x", 10, "last")]
    # An old line that had its newline is not remembered, whatever the new side lacks.
    assert _hunks("@@ -3 +3 @@", "-last", "+last", marker) == [("x", 3, "last")]


def test_an_unresolvable_or_option_like_ref_fails_closed(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    deny = private_names.load(repo)
    assert deny is not None
    with pytest.raises(private_names.PrivateNamesError) as caught:
        private_names.scan_diff(repo, "v9.9.9", deny)
    assert str(caught.value) == "tracked_diff_unavailable:ref_unresolved"
    for ref in ("", "--output=x", "-p"):
        with pytest.raises(private_names.PrivateNamesError) as refused:
            private_names.scan_diff(repo, ref, deny)
        assert str(refused.value) == "tracked_diff_unavailable:ref_refused"
    assert not (repo / "x").exists()


def test_release_step_fails_on_a_diff_hit_naming_places_and_counts_only(tmp_path: Path) -> None:
    release_cut = guard._release_cut()
    repo = _base_repo(tmp_path)
    _write(repo, "docs/guide.md", f"guide\nfor {NAME}\n")
    named = _commit(repo, f"guide for {OTHER}", "docs/guide.md")
    run, _calls = guard._step(release_cut, repo, [])
    with pytest.raises(release_cut.StepFailed) as failed:
        run()
    text = str(failed.value)
    assert "private_name_in_added_line:docs/guide.md:2" in text
    assert f"private_name_in_commit_message:{named}:1" in text
    assert text.endswith("hits=2")
    guard._no_echo(text)


def test_release_step_refuses_when_no_previous_release_tag_resolves(tmp_path: Path) -> None:
    release_cut = guard._release_cut()
    repo = _base_repo(tmp_path)
    run, _calls = guard._step(release_cut, repo, [], since=None)
    with pytest.raises(release_cut.StepFailed) as failed:
        run()
    assert str(failed.value) == "private_names_diff_unchecked:no_previous_release_tag"
    run, _calls = guard._step(release_cut, repo, [], since="v9.9.9")
    with pytest.raises(release_cut.StepFailed) as failed:
        run()
    assert str(failed.value) == "tracked_diff_unavailable:ref_unresolved"


# -- the same contract over canned git output (no git process needed) ---------------------

BASE_SHA = "a" * 40
CLEAN_SHA = "b" * 40
NAMED_SHA = "c" * 40


def _canned_git(
    monkeypatch: pytest.MonkeyPatch,
    *,
    names: str,
    patch: str,
    log: str,
    code: int = 0,
    numstat: str = "",
    blob: bytes = b"",
    text_patch: str = "",
) -> list[tuple[str, ...]]:
    """Answer scan_diff's git calls from text, recording each argv."""

    calls: list[tuple[str, ...]] = []

    def run(_root: Any, args: Any, _prefix: str) -> subprocess.CompletedProcess[bytes]:
        argv = tuple(args)
        calls.append(argv)
        if "cat-file" in argv:
            return subprocess.CompletedProcess(list(argv), code, blob, b"")
        if "rev-parse" in argv:
            out = f"{BASE_SHA}\n"
        elif "--numstat" in argv:
            out = numstat
        elif "--text" in argv:
            out = text_patch
        elif "--name-only" in argv:
            out = names
        elif "diff" in argv:
            out = patch
        else:
            out = log
        return subprocess.CompletedProcess(list(argv), code, out.encode("utf-8"), b"")

    monkeypatch.setattr(private_names, "_git_run", run)
    return calls


def _deny() -> Any:
    entries = [(NAME, private_names.DEFAULT_ALIAS), (OTHER, "partner project")]
    return private_names._compile(entries)


def _patch_adding(path: str, start: int, *lines: str) -> str:
    body = [f"+{line}" for line in lines]
    return "\n".join(
        [
            f"diff --git a/{path} b/{path}",
            "index 1111111..2222222 100644",
            f"--- a/{path}",
            f"+++ b/{path}",
            f"@@ -{start - 1},0 +{start},{len(lines)} @@",
            *body,
            "",
        ]
    )


def test_scan_diff_over_canned_git_reports_places_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _canned_git(
        monkeypatch,
        names=f"README.md\0notes/{NAME}/plan.md\0",
        patch=_patch_adding("README.md", 4, f"built for {NAME.upper()}", "plain")
        + _patch_adding(f"notes/{NAME}/plan.md", 1, "plan"),
        log=f"{CLEAN_SHA}\nextend the readme\n\0{NAMED_SHA}\ntune it\n\nas {OTHER.lower()} asked\n",
    )
    found = private_names.scan_diff(Path("."), guard.RELEASE_TAG, _deny())
    shown = f"notes/{private_names.DEFAULT_ALIAS}/plan.md"
    assert found["base"] == BASE_SHA and found["since"] == guard.RELEASE_TAG
    assert found["commits"] == 2 and found["added_lines"] == 3
    assert found["hits"] == [
        {"kind": "path", "where": shown, "line": 0},
        {"kind": "line", "where": "README.md", "line": 4},
        {"kind": "commit", "where": NAMED_SHA, "line": 3},
    ]
    failure = private_names.diff_scan_failure(found["hits"])
    assert failure == (
        f"private_name_in_added_path:{shown}; private_name_in_added_line:README.md:4; "
        f"private_name_in_commit_message:{NAMED_SHA}:3; hits=3"
    )
    guard._no_echo(failure, json.dumps(found))
    # The range is the resolved base..HEAD; the ref is resolved, never passed raw.
    assert calls[0][-1] == f"{guard.RELEASE_TAG}^{{commit}}"
    assert all(f"{BASE_SHA}..HEAD" in argv for argv in calls[1:])
    patches = [argv for argv in calls if "-U0" in argv]
    assert len(patches) == 1  # nothing git calls binary: no second diff
    assert "--no-textconv" in patches[0] and "--text" not in patches[0]
    assert "diff.interHunkContext=0" in patches[0]
    logs = [argv for argv in calls if "log" in argv]
    assert len(logs) == 1 and "i18n.logOutputEncoding=UTF-8" in logs[0]


def test_a_ref_naming_a_listed_name_is_echoed_under_its_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _canned_git(monkeypatch, names="", patch="", log="")
    found = private_names.scan_diff(Path("."), f"release/{NAME}", _deny())
    assert found["since"] == f"release/{private_names.DEFAULT_ALIAS}"
    guard._no_echo(json.dumps(found))


def test_parse_binary_numstat_reads_plain_and_rename_records() -> None:
    listing = "-\t-\tz.bin\0" "3\t1\tREADME.md\0" "2\t0\t\0a.md\0b.md\0" "-\t-\t\0old.dat\0new.dat\0"
    assert private_names.parse_binary_numstat(listing) == [
        ("old.dat", "new.dat"),
        ("z.bin", "z.bin"),
    ]
    assert private_names.parse_binary_numstat("") == []
    for broken in ("-\t-\0", "x\t1\ta.md\0", "-\t3\ta.md\0", "-\t-\t\0old.dat\0"):
        with pytest.raises(private_names.PrivateNamesError) as caught:
            private_names.parse_binary_numstat(broken)
        assert str(caught.value) == "tracked_diff_unavailable:unparsable_numstat_record"


def test_a_text_file_git_calls_binary_is_diffed_again_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _canned_git(
        monkeypatch,
        names="",
        patch="diff --git a/new.txt b/new.txt\nBinary files a/old.txt and b/new.txt differ\n",
        log="",
        numstat="-\t-\t\0old.txt\0new.txt\0",
        blob=f"one\nfor {NAME}\n".encode(),
        text_patch=_patch_adding("new.txt", 2, f"for {NAME}"),
    )
    found = private_names.scan_diff(Path("."), guard.RELEASE_TAG, _deny())
    assert found["hits"] == [{"kind": "line", "where": "new.txt", "line": 2}]
    assert found["added_lines"] == 1
    assert ("cat-file", "blob", "HEAD:new.txt") in calls
    again = [argv for argv in calls if "--text" in argv]
    assert len(again) == 1 and "-U0" in again[0]
    # Both sides of the rename, so git still pairs them and old lines stay old.
    assert again[0][-3:] == ("--", ":(top,literal)old.txt", ":(top,literal)new.txt")


def test_negative_a_real_binary_is_never_diffed_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _canned_git(
        monkeypatch,
        names="",
        patch="",
        log="",
        numstat="-\t-\tblob.bin\0",
        blob=b"\x00\x01" + NAME.encode(),
        text_patch=_patch_adding("blob.bin", 1, NAME),
    )
    found = private_names.scan_diff(Path("."), guard.RELEASE_TAG, _deny())
    assert found["hits"] == [] and found["added_lines"] == 0
    assert any("cat-file" in argv for argv in calls)
    assert not any("--text" in argv for argv in calls)


def test_scan_diff_lists_at_most_the_limit_and_counts_the_rest() -> None:
    hits = [{"kind": "line", "where": "a.md", "line": n} for n in range(1, 61)]
    failure = private_names.diff_scan_failure(hits)
    assert failure.count("private_name_in_added_line:") == private_names.MAX_LISTED_HITS
    assert failure.endswith(f"and_{60 - private_names.MAX_LISTED_HITS}_more; hits=60")


def test_scan_diff_fails_closed_when_git_cannot_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _canned_git(monkeypatch, names="", patch="", log="", code=128)
    with pytest.raises(private_names.PrivateNamesError) as caught:
        private_names.scan_diff(Path("."), guard.RELEASE_TAG, _deny())
    assert str(caught.value) == "tracked_diff_unavailable:ref_unresolved"

    def broken(_root: Any, args: Any, _prefix: str) -> subprocess.CompletedProcess[bytes]:
        code = 0 if "rev-parse" in args else 129
        return subprocess.CompletedProcess(list(args), code, f"{BASE_SHA}\n".encode(), b"")

    monkeypatch.setattr(private_names, "_git_run", broken)
    with pytest.raises(private_names.PrivateNamesError) as caught:
        private_names.scan_diff(Path("."), guard.RELEASE_TAG, _deny())
    assert str(caught.value) == "tracked_diff_unavailable:git_exit_129"
    with pytest.raises(private_names.PrivateNamesError) as caught:
        list(private_names.parse_commit_messages("not-a-sha\nmessage\n"))
    assert str(caught.value) == "tracked_diff_unavailable:unparsable_commit_record"


def test_negative_canned_pre_existing_and_clean_lines_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A modified line whose old text named NAME: only the new text is an added line.
    patch = "\n".join(
        [
            "diff --git a/README.md b/README.md",
            "--- a/README.md",
            "+++ b/README.md",
            "@@ -3 +3 @@",
            f"-legacy line about {NAME}",
            "+legacy line about the hosted project",
            "diff --git a/blob.bin b/blob.bin",
            "Binary files a/blob.bin and b/blob.bin differ",
            "",
        ]
    )
    _canned_git(
        monkeypatch,
        names="README.md\0",
        patch=patch,
        log=f"{CLEAN_SHA}\nreword the readme\n",
    )
    found = private_names.scan_diff(Path("."), guard.RELEASE_TAG, _deny())
    assert found["hits"] == [] and found["added_lines"] == 1 and found["commits"] == 1
    assert private_names.diff_scan_failure(found["hits"]) == "hits=0"


# -- negative fixtures -----------------------------------------------------------------


def test_negative_pre_existing_lines_are_never_reported(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    # The legacy line and the seed commit's message both name NAME; neither is in range.
    _write(repo, "README.md", f"intro\nlegacy line about {NAME}\nthe end\n")
    _commit(repo, "reword the end", "README.md")
    _write(repo, "docs/moved.md", "guide\n")
    (repo / "docs" / "guide.md").unlink()
    _commit(repo, "move the guide", "docs/moved.md", "docs/guide.md")
    found = _scan(repo)
    assert found["hits"] == []
    assert found["commits"] == 2
    assert found["added_lines"] == 1  # the rename adds no line


def test_negative_an_old_last_line_that_gains_its_newline_is_not_reported(
    tmp_path: Path,
) -> None:
    repo = _base_repo(tmp_path)
    _write(repo, "docs/tail.md", f"tail\nlegacy {NAME}")
    _commit(repo, "a file without a final newline", "docs/tail.md")
    guard.git_fixture(repo, "tag", "-f", guard.RELEASE_TAG)
    _write(repo, "docs/tail.md", f"tail\nlegacy {NAME}\nclean\n")
    _commit(repo, "append a line", "docs/tail.md")
    found = _scan(repo)
    assert found["hits"] == []
    assert found["commits"] == 1 and found["added_lines"] == 1


def test_negative_a_renamed_undiffed_text_file_keeps_its_old_lines_old(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    legacy = f"legacy {NAME}\n" + "".join(f"line {n}\n" for n in range(20))
    _write(repo, ".gitattributes", "*.txt -diff\n")
    _write(repo, "old.txt", legacy)
    _commit(repo, "an undiffed file", ".gitattributes", "old.txt")
    guard.git_fixture(repo, "tag", "-f", guard.RELEASE_TAG)
    (repo / "old.txt").unlink()
    _write(repo, "new.txt", legacy + "clean\n")
    _commit(repo, "move it", "old.txt", "new.txt")
    found = _scan(repo)
    assert found["hits"] == [] and found["added_lines"] == 1


def test_negative_a_diff_naming_no_listed_name_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _base_repo(tmp_path)
    # Not word-bounded hits: a longer word and a single word of a two-word name.
    _write(repo, "docs/guide.md", f"guide\n{NAME}ian tooling\n{OTHER.split()[0]} only\n")
    _commit(repo, "plain guide", "docs/guide.md")
    found = _scan(repo)
    assert found["hits"] == [] and found["added_lines"] == 2
    assert private_names.diff_scan_failure([]) == "hits=0"
    code, report, _out = _cli(repo, capsys)
    assert code == 0 and report["state"] == "clean" and report["hits"] == []


def test_negative_an_empty_range_passes(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path)
    found = _scan(repo)
    assert found == {**found, "commits": 0, "added_lines": 0, "hits": []}


def test_negative_no_list_is_a_no_op_that_never_asks_git(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any) -> Any:
        raise AssertionError("no list: git is never asked")

    monkeypatch.setattr(private_names, "_git_run", refuse)
    repo = tmp_path / "plain"
    _write(repo, "docs/guide.md", f"guide\nfor {NAME}\n")
    assert private_names.load(repo) is None
    code, report, out = _cli(repo, capsys)
    assert code == 0 and report["state"] == "no_list" and report["hits"] == []
    guard._no_echo(out)


def test_negative_no_list_is_a_no_op_in_a_repository(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _base_repo(tmp_path, listed=False)
    _write(repo, "docs/guide.md", f"guide\nfor {NAME}\n")
    _commit(repo, f"guide for {NAME}", "docs/guide.md")
    assert private_names.load(repo) is None
    code, report, out = _cli(repo, capsys)
    assert code == 0 and report["state"] == "no_list" and report["hits"] == []
    guard._no_echo(out)


def test_negative_release_step_passes_on_a_clean_diff_and_skips_without_a_list(
    tmp_path: Path,
) -> None:
    release_cut = guard._release_cut()
    repo = _base_repo(tmp_path, listed=False)
    _write(repo, "docs/guide.md", "guide\nclean\n")
    _commit(repo, "clean guide", "docs/guide.md")
    run, calls = guard._step(release_cut, repo, [])
    with pytest.raises(release_cut.StepSkipped):
        run()
    # no list: git is asked only for the key-shape scan (NF-2026-03158), never for names
    assert all(f"-G{release_cut.KEY_SHAPE_ERE}" in args for args in calls)
    guard._synthetic_list(repo)
    done = run()
    assert "1 added lines and 1 commit messages since v0.1.0" in done
    assert "name none of the 2 listed names" in done
