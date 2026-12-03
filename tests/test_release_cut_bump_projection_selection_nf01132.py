"""NF-2026-01132: what only the release changed stays out of the test-impact selector's diff.

The 0.13.24 and 0.13.25 cuts ran the whole suite, their impact selections too wide for one
argv (1251 of 1251 and 1266 of 1266 test files), though besides a few test files their
windows changed only the four release documents and the files the bump rewrites, and
_impact_targets kept only the version file out of the diff the selector reads. Now each file
the bump is the only change of, and each release document whose only change since the base
is its release text (release_metadata.without_release_text), stays out as well, from a
release tag and from a resume record's commit alike, and the RELEASE_TEXT_TESTS that exist
run in their place. A release file with any other change, a base whose blobs cannot be read
and a changed path the map does not record that no test names still run the whole suite.

No test here runs pytest, npm, WSL or git: every command goes to a fake runner, each
revision's blobs come from a table, and test_impact_select.select_tests is a fake that
honours the pathspecs it is asked with. While a release file is in its diff it answers every
test file, as the selector answered those two windows, else each changed test file alone;
with MAX_IMPACT_COMMAND_CHARS one character short of this repository's every test file,
that answer is too wide for one argv, as 1266 test files were for the real one.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

import pytest

from test_release_cut import count_what_it_streamed


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "aiworkhub_release_cut_nf01132", ROOT / "scripts" / "release_cut.py"
)
assert SPEC is not None and SPEC.loader is not None
release_cut = importlib.util.module_from_spec(SPEC)
# Its dataclasses resolve their string annotations through sys.modules.
sys.modules[SPEC.name] = release_cut
SPEC.loader.exec_module(release_cut)
release_metadata = release_cut.release_metadata
Completed = release_cut.Completed
NEIGHBOURS, IMPACT = release_cut._impact_modules()

CURRENT = "0.12.99"
VERSION = "0.13.0"
BASE = f"v{CURRENT}"
# HEAD when the failed cut recorded its host run, which the rerun resumes from.
SINCE = "89abcdef0123456789abcdef0123456789abcdef"
RELEASE_SHA = "0123456789abcdef0123456789abcdef01234567"
LINUX_ROOT = "/mnt/z/repo"
SUMMARY_HEADER = "=========================== short test summary info ============================"
DASH = "—"  # the em dash after VERSION in the extension CHANGELOG's release heading
EXCLUDE = ":(exclude)"
VERSION_FILE = release_metadata.CANONICAL_VERSION_FILE
GENERATED: tuple[str, ...] = (VERSION_FILE, *release_metadata.PROJECTION_FILES)
DOCUMENTS: tuple[str, ...] = tuple(release_metadata.RELEASE_DOCUMENTS)
# What a release changes: the version file, its four projections and the four documents.
RELEASE_FILES: tuple[str, ...] = (*GENERATED, *DOCUMENTS)
IMPACT_MODULE = "src/aiworkhub/alpha.py"
CHANGED_TESTS: tuple[str, ...] = ("tests/test_changed_one.py", "tests/test_changed_two.py")
INVARIANT_TESTS: tuple[str, ...] = tuple(NEIGHBOURS.INVARIANT_TESTS)
RELEASE_TEXT_TESTS: tuple[str, ...] = tuple(release_cut.RELEASE_TEXT_TESTS)
UNRELATED_TESTS: tuple[str, ...] = tuple(f"tests/test_unrelated_{n}.py" for n in range(8))
EVERY_TEST: list[str] = sorted(
    {*INVARIANT_TESTS, *CHANGED_TESTS, *RELEASE_TEXT_TESTS, *UNRELATED_TESTS}
)
# The narrowed lane: the changed test files, the invariants and the release-text tests.
NARROWED: list[str] = sorted({*CHANGED_TESTS, *INVARIANT_TESTS, *RELEASE_TEXT_TESTS})
TOO_WIDE = f"impact_map_selection_too_wide:{len(EVERY_TEST)}"
FAILED_NODE = f"{CHANGED_TESTS[1]}::test_two"
FAILED = Completed(
    1, f"..F.\n{SUMMARY_HEADER}\nFAILED {FAILED_NODE} - assert 0\n1 failed, 4 passed in 1.00s\n"
)
FAILS_ALONE_TOO = Completed(1, f"{SUMMARY_HEADER}\nFAILED {FAILED_NODE} - assert 0\n1 failed\n")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _dumped(value: Any) -> str:
    return json.dumps(value, indent=2) + "\n"


def _generated(version: str, *, edited: str = "") -> dict[str, str]:
    """The version file and its projections naming ``version``, as release_metadata.bump
    writes them; the ``edited`` one also carries a change of its own, which no bump makes."""

    def more(path: str, **fields: Any) -> dict[str, Any]:
        return fields if path == edited else {}

    package, lock = "vscode-extension/package.json", "vscode-extension/package-lock.json"
    extension = "vscode-extension/extension.js"
    entry = {"name": "aiworkhub", "version": version}
    registry = {"registryType": "pypi", "identifier": "aiworkhub", "version": version}
    return {
        VERSION_FILE: f'__version__ = "{version}"\n'
        + ('__all__ = ["__version__"]\n' if edited == VERSION_FILE else ""),
        package: _dumped({**entry, **more(package, displayName="AIWorkHub")}),
        lock: _dumped({**entry, "packages": {"": dict(entry)}, **more(lock, lockfileVersion=3)}),
        extension: f'const EXPECTED_MCP_PACKAGE_VERSION = "{version}";\n'
        + ("const TOOL_COUNT = 1;\n" if edited == extension else ""),
        "server.json": _dumped(
            {
                "name": "io.github.shrec/aiworkhub",
                "version": version,
                "packages": [registry],
                **more("server.json", description="AIWorkHub"),
            }
        ),
    }


def _documents(*, release: bool, edited: str = "") -> dict[str, str]:
    """The four release documents as the base tag holds them, or with VERSION's release text
    written (``release``); the ``edited`` one also changed outside its release text."""

    notes = "- One release cut script."
    if release:
        changelog = f"## [{VERSION}] - 2026-11-07\n\n{notes}\n\n"
        extension = f"## {VERSION} {DASH} 2026-11-07\n\n{notes}\n\n"
        whats_new = f"{VERSION} {DASH} 2026-11-07\n\n{notes}"
    else:
        changelog = extension = ""
        whats_new = f"{CURRENT} {DASH} 2026-11-06\n\n- Older."

    def older(path: str) -> str:
        return "- Older, reworded." if path == edited else "- Older."

    def readme(path: str) -> str:
        install = "pip install 'aiworkhub[mcp]'" if path == edited else "pip install aiworkhub"
        return f"# AIWorkHub\n\n## What's new in {whats_new}\n\n## Install\n\n{install}\n"

    return {
        "CHANGELOG.md": (
            f"# Changelog\n\n## [Unreleased]\n\n{changelog}"
            f"## [{CURRENT}] - 2026-11-06\n\n{older('CHANGELOG.md')}\n"
        ),
        "vscode-extension/CHANGELOG.md": (
            f"# Changelog\n\n{extension}## {CURRENT} {DASH} 2026-11-06\n\n"
            f"{older('vscode-extension/CHANGELOG.md')}\n"
        ),
        "README.md": readme("README.md"),
        "vscode-extension/README.md": readme("vscode-extension/README.md"),
    }


def _base() -> dict[str, str]:
    """Every release file as the base tag holds it."""

    return {**_generated(CURRENT), **_documents(release=False)}


def _head(edited: str = "") -> dict[str, str]:
    """Every release file as HEAD holds it before the bump: VERSION's release text written,
    as this repository commits it before a cut, and ``edited`` changed by a commit too."""

    return {**_generated(CURRENT, edited=edited), **_documents(release=True, edited=edited)}


def _repo(root: Path, *, edited: str = "", recorded: bool = True) -> Path:
    """A clean checkout of HEAD (_head) with every test file of EVERY_TEST.

    The map records IMPACT_MODULE as it is and, when ``recorded``, every release file as the
    base tag holds it, as the whole-suite run of that tag's cut left them.
    """

    for path, text in {**_head(edited), IMPACT_MODULE: "def alpha():\n    return 1\n"}.items():
        _write(root / path, text)
    for test in EVERY_TEST:
        _write(root / test, "def test_it():\n    pass\n")
    texts = {IMPACT_MODULE: (root / IMPACT_MODULE).read_text(encoding="utf-8")}
    if recorded:
        texts.update(_base())
    digests = {path: IMPACT.content_digest(text.encode("utf-8")) for path, text in texts.items()}
    _write(
        IMPACT.map_directory(root) / IMPACT.MAP_FILE_NAME,
        json.dumps({"schema_id": IMPACT.SCHEMA_ID, "digests": digests}),
    )
    return root


def _blobs(monkeypatch: pytest.MonkeyPatch, revs: dict[str, dict[str, str]]) -> None:
    """Answer read_blobs(root, rev, paths) from ``revs``; a rev it does not list is unreadable."""

    def read_blobs(_root: Path, rev: str, paths: Sequence[str]) -> dict[str, bytes | None]:
        if rev not in revs:
            raise IMPACT.SelectionError(f"git_failed:cat-file:128:{rev}")
        texts = revs[rev]
        return {path: texts[path].encode("utf-8") if path in texts else None for path in paths}

    monkeypatch.setattr(IMPACT, "read_blobs", read_blobs)


class Selector:
    """test_impact_select.select_tests over a table of the paths changed since each base.

    A ``:(exclude)PATH`` pathspec it is asked with leaves PATH out of its diff. While a
    release file is in that diff it answers every test file, as the selector answered the
    0.13.24 and 0.13.25 windows; otherwise each changed test file alone.
    """

    def __init__(self, windows: dict[str, tuple[str, ...]]) -> None:
        self.windows = windows
        self.asked: list[tuple[str, tuple[str, ...]]] = []

    def __call__(self, _root: Path, base: str, *, paths: Sequence[str] = ()) -> Any:
        self.asked.append((base, tuple(paths)))
        left_out = {spec[len(EXCLUDE) :] for spec in paths if spec.startswith(EXCLUDE)}
        diff = tuple(sorted(path for path in self.windows[base] if path not in left_out))
        if any(path in RELEASE_FILES for path in diff):
            picked = {test: ("release_file_in_the_diff",) for test in EVERY_TEST}
        else:
            picked = {path: ("changed_test",) for path in diff if IMPACT.is_test_module(path)}
        return IMPACT.Selection(False, (), picked, diff)


def _selector(monkeypatch: pytest.MonkeyPatch, windows: dict[str, tuple[str, ...]]) -> Selector:
    """A Selector in place of select_tests, and every test file one character too wide."""

    selector = Selector(windows)
    monkeypatch.setattr(IMPACT, "select_tests", selector)
    monkeypatch.setattr(NEIGHBOURS, "MAX_IMPACT_COMMAND_CHARS", len(" ".join(EVERY_TEST)) - 1)
    return selector


def _left_out(*paths: str) -> tuple[str, ...]:
    """The pathspecs _impact_targets asks the selector with to leave ``paths`` out."""

    return (".", *(f"{EXCLUDE}{path}" for path in sorted(paths)))


def _guarded(argv: Sequence[str]) -> list[str]:
    """The command of one ``sh -c 'cd -- DIR || exit 97; exec CMD'`` call."""

    assert len(argv) == 5 and list(argv[:4]) == ["wsl", "-e", "sh", "-c"], argv
    _guard, separator, command = argv[4].partition(" || exit 97; exec ")
    assert separator, argv[4]
    return shlex.split(command)


def _label(argv: Sequence[str]) -> str:
    """A short stable name for one command."""

    argv = list(argv)
    if argv[0] == "git":
        if argv[1] == "rev-parse" and argv[-1] == "HEAD":
            return "git rev-parse HEAD"
        return f"git {argv[1]}"
    if argv[0] == "wsl":
        inner = _guarded(argv) if argv[1:3] == ["-e", "sh"] else argv[argv.index("-e") + 1 :]
        return "wsl pytest" if "pytest" in inner else f"wsl {inner[0]}"
    if argv[0] == "npm":
        return "npm package"
    if argv[1:3] == ["-m", "pytest"]:
        return "pytest"
    if len(argv) > 2 and argv[1] == "scripts/release_receipt.py":
        return f"receipt {argv[2]}"
    raise AssertionError(f"the cut ran an unexpected command: {argv}")


class FakeRunner:
    """Records every command; answers from ``responses`` by label, else as a passing cut.

    A response may be a callable of the argv: what it returns answers the command. A suite
    run that exits 0 or 1 leaves its record the collected line (count_what_it_streamed).
    """

    def __init__(self, root: Path, responses: dict[str, Any] | None = None) -> None:
        self.root = root
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Any = None,
        timeout: float | None = None,
    ) -> Any:
        call = tuple(argv)
        self.calls.append(call)
        name = _label(call)
        response = self.responses.get(name)
        if callable(response):
            response = response(call)
        done = response if response is not None else self._passing(name, call)
        if name in ("pytest", "wsl pytest"):
            count_what_it_streamed(self.root, call, done)
        return done

    def _passing(self, name: str, call: tuple[str, ...]) -> Any:
        if name == "git symbolic-ref":
            return Completed(0, "main\n")
        if name == "git rev-parse":
            return Completed(1)  # --verify of an absent tag
        if name == "git rev-parse HEAD":
            return Completed(0, f"{RELEASE_SHA}\n")
        if name == "git describe":
            return Completed(0, f"{BASE}\n")
        if name == "wsl wslpath":
            windows = Path(call[-1])
            return Completed(0, f"{LINUX_ROOT}/{windows.relative_to(self.root).as_posix()}\n")
        if name == "git archive":
            output = next(token for token in call if token.startswith("--output="))
            Path(output.split("=", 1)[1]).write_bytes(b"tar")
            return Completed(0)
        if name == "npm package":
            _write(self.root / "vscode-extension" / "dist" / f"aiworkhub-{VERSION}.vsix", "vsix")
            return Completed(0)
        if name in ("pytest", "wsl pytest"):
            return Completed(0, "........\n12 passed in 1.00s\n")
        return Completed(0)

    def argv_of(self, name: str) -> list[tuple[str, ...]]:
        return [call for call in self.calls if _label(call) == name]


def _full_then_alone(full: Any, alone: Any) -> Callable[[tuple[str, ...]], Any]:
    """A host suite response: ``full`` for the xdist run, ``alone`` for the serial rerun."""

    def respond(call: tuple[str, ...]) -> Any:
        return alone if call[call.index("-n") + 1] == "0" else full

    return respond


def _cut(root: Path, runner: FakeRunner) -> dict[str, Any]:
    """Cut VERSION in ``root`` through ``runner``; the JSON summary it ends with."""

    lines: list[str] = []
    host = release_cut.Host(
        root=root,
        runner=runner,
        python="python",
        cpu_count=16,
        env={"PATH": "fake-bin"},
        is_windows=True,
        out=lines.append,
    )
    release_cut.main([VERSION], host=host)
    summary: dict[str, Any] = json.loads(lines[-1])
    return summary


def _targets(runner: FakeRunner) -> tuple[list[str], list[str]]:
    """What the host suite and the WSL suite ran first: the tokens after their basetemp."""

    def after_basetemp(argv: Sequence[str]) -> list[str]:
        index = next(i for i, token in enumerate(argv) if token.startswith("--basetemp="))
        return list(argv[index + 1 :])

    host = runner.argv_of("pytest")[0]
    wsl = _guarded(runner.argv_of("wsl pytest")[0])
    return after_basetemp(host), after_basetemp(wsl)


# -- a release document's release text ---------------------------------------------------


@pytest.mark.parametrize("path", DOCUMENTS)
def test_without_release_text_leaves_out_the_release_text_and_nothing_else(path: str) -> None:
    def strip(text: str) -> str:
        return release_metadata.without_release_text(path, text, VERSION)

    base = _documents(release=False)[path]
    released = _documents(release=True)[path]
    assert released != base and strip(released) == strip(base)
    # Line endings change nothing; a change outside the release text stays.
    assert strip(released.replace("\n", "\r\n")) == strip(base)
    assert strip(_documents(release=True, edited=path)[path]) != strip(base)


def test_without_release_text_refuses_a_path_that_is_no_release_document() -> None:
    with pytest.raises(KeyError):
        release_metadata.without_release_text(VERSION_FILE, '__version__ = "0.13.0"\n', VERSION)


# -- the window of a release tag -----------------------------------------------------------


def test_bump_only_projections_and_release_documents_leave_only_the_changed_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 0.13.24 and 0.13.25 window: the release files and two changed test files."""

    root = _repo(tmp_path)
    _blobs(monkeypatch, {BASE: _base(), "HEAD": _head()})
    selector = _selector(monkeypatch, {BASE: (*RELEASE_FILES, *CHANGED_TESTS)})
    runner = FakeRunner(root)

    summary = _cut(root, runner)

    assert summary["ok"] is True, summary["reason"]
    host, wsl = _targets(runner)
    # The changed test files, the invariants and the tests asserting the release text.
    assert host == wsl == NARROWED
    assert summary["test_selection"] == {
        "lane": "impact_map",
        "base_tag": BASE,
        "selected_count": len(NARROWED),
        "fallback_reason": None,
    }
    # The selector read a diff without any of the nine release files. The map records each
    # as the tag holds it, and each still counted as changed: none is a stale dependency.
    assert selector.asked == [(BASE, _left_out(*RELEASE_FILES))]


@pytest.mark.parametrize("edited", RELEASE_FILES)
def test_a_release_file_with_a_change_no_release_makes_still_runs_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: str
) -> None:
    """A commit since the tag changed it beyond the bump or the release text, so the
    selector reads it, and its answer, every test file, is too wide."""

    root = _repo(tmp_path, edited=edited)
    _blobs(monkeypatch, {BASE: _base(), "HEAD": _head(edited)})
    selector = _selector(monkeypatch, {BASE: (*RELEASE_FILES, *CHANGED_TESTS)})
    runner = FakeRunner(root)

    summary = _cut(root, runner)

    assert summary["ok"] is True, summary["reason"]
    assert _targets(runner) == (["tests"], ["tests"])
    assert summary["test_selection"] == {
        "lane": "full_suite",
        "base_tag": BASE,
        "selected_count": None,
        "fallback_reason": TOO_WIDE,
    }
    others = [path for path in RELEASE_FILES if path != edited]
    assert selector.asked == [(BASE, _left_out(*others))]


def test_a_base_whose_blobs_cannot_be_read_leaves_every_release_file_in_the_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing proves a change the bump's or the release text's, so nothing is left out.
    root = _repo(tmp_path, recorded=False)
    _blobs(monkeypatch, {})
    selector = _selector(monkeypatch, {BASE: (*RELEASE_FILES, *CHANGED_TESTS)})
    runner = FakeRunner(root)

    summary = _cut(root, runner)

    assert summary["ok"] is True, summary["reason"]
    assert _targets(runner) == (["tests"], ["tests"])
    assert summary["test_selection"]["fallback_reason"] == TOO_WIDE
    assert selector.asked == [(BASE, ())]


def test_an_unmapped_path_no_test_names_still_runs_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    beta = "src/aiworkhub/beta.py"
    _write(root / beta, "BETA = 1\n")
    _blobs(monkeypatch, {BASE: _base(), "HEAD": _head()})
    selector = _selector(monkeypatch, {BASE: (*RELEASE_FILES, *CHANGED_TESTS, beta)})
    runner = FakeRunner(root)

    summary = _cut(root, runner)

    assert summary["ok"] is True, summary["reason"]
    assert _targets(runner) == (["tests"], ["tests"])
    assert summary["test_selection"] == {
        "lane": "full_suite",
        "base_tag": BASE,
        "selected_count": None,
        "fallback_reason": f"impact_map_unmapped:{beta}",
    }
    # The release files left the diff all the same; the unmapped path stayed in it.
    assert selector.asked == [(BASE, _left_out(*RELEASE_FILES))]


# -- the window of a resume record's commit ------------------------------------------------


def test_the_resume_window_leaves_what_only_the_release_changed_out_of_its_diff_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun resumes its host suite from the commit the failed cut recorded, SINCE.

    Since SINCE the bump rewrote its files again, the fix edited the release notes and the
    failed test; only that test's file is left for the selector, as from the tag.
    """

    # The failed cut's record names HEAD then, as git would, without a git.
    monkeypatch.setattr(release_cut.ReleaseCut, "_head_commit", lambda _self: SINCE)
    root = _repo(tmp_path, recorded=False)
    _blobs(monkeypatch, {BASE: _base(), SINCE: _head(), "HEAD": _head()})
    windows = {
        BASE: (*RELEASE_FILES, *CHANGED_TESTS),
        SINCE: (*GENERATED, "CHANGELOG.md", CHANGED_TESTS[1]),
    }
    selector = _selector(monkeypatch, windows)
    failing = FakeRunner(root, {"pytest": _full_then_alone(FAILED, FAILS_ALONE_TOO)})
    summary = _cut(root, failing)
    assert summary["failed_step"] == "host_tests", summary["reason"]
    # The recovery line's checkout of what the bump rewrote, then the fix.
    for path, text in _generated(CURRENT).items():
        _write(root / path, text)
    _write(root / CHANGED_TESTS[1], "def test_two():\n    assert True\n")
    changelog = root / "CHANGELOG.md"
    notes = "- One release cut script."
    _write(
        changelog,
        changelog.read_text(encoding="utf-8").replace(notes, f"{notes}\n- Its test fixed."),
    )
    selector.asked.clear()
    runner = FakeRunner(root)

    summary = _cut(root, runner)

    assert summary["ok"] is True, summary["reason"]
    host, wsl = _targets(runner)
    # The fixed file absorbs its failed node; the invariants and release-text tests run too.
    assert host == sorted({CHANGED_TESTS[1], *INVARIANT_TESTS, *RELEASE_TEXT_TESTS})
    # The WSL suite never ran in the failed cut: it runs the tag's narrowed selection.
    assert wsl == NARROWED
    assert summary["test_selection"] == {
        "lane": "resume",
        "base_tag": BASE,
        "selected_count": len(host),
        "fallback_reason": f"host_tests_resumed:since:{SINCE[:12]}:failed:1",
    }
    # From the tag all nine release files left the diff; since SINCE the bump's five and the
    # CHANGELOG, the one document changed since then.
    assert selector.asked == [
        (BASE, _left_out(*RELEASE_FILES)),
        (SINCE, _left_out(*GENERATED, "CHANGELOG.md")),
    ]
