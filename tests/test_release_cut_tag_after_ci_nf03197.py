"""NF-2026-03197: with --push, scripts/release_cut.py tags only a commit whose CI is green.

The tail of a --push cut is receipt, store_check, push (main alone), ci-watch, tag, push-tag
(the tag alone) and release-watch. A red or unsettled CI therefore leaves no tag, here or on
origin, so VERSION stays free: after a fix on main the same command releases the new HEAD as
that version, without an empty release commit, and its receipt supersedes the unpublished
build's ledger line. A failure from the receipt on is continued at its step by the same
command while HEAD, the package file and the tag still match the continuation record. Every
cut runs through tests/test_release_cut.py's runner: no test reaches git, GitHub, npm, WSL
or a real suite.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest

import test_release_cut as base
from aiworkhub import sdlc_deploy_proof

release_cut = base.release_cut
release_metadata = base.release_metadata
receipt = release_cut._load_sibling("release_receipt")
Completed = base.Completed

SHA = base.RELEASE_SHA
SHORT = SHA[:12]
# The commit an ordinary fix on main puts on top of a release commit whose CI was red.
FIX = "89abcdef0123456789abcdef0123456789abcdef"
# A commit no cut here made: another clone's tag target, an earlier unpublished build.
OTHER = "fedcba9876543210fedcba9876543210fedcba98"
VERSION, TAG = base.VERSION, base.TAG
MAIN_PUSH = ("git", "push", "origin", "refs/heads/main")
TAG_PUSH = ("git", "push", "origin", f"refs/tags/{TAG}")
OFFLINE = "fatal: unable to access origin: Could not resolve host: github.com\n"
TAIL = release_cut.TAIL_STEPS
# The record's checks a rerun starts with: HEAD, then which commit the tag names, if any.
RECORD_CHECKS = ["git rev-parse HEAD", "git rev-parse"]
# What each tail step runs through the runner (store_check and ci-watch: nothing).
TAIL_COMMANDS = {
    "receipt": ["receipt record"],
    "store_check": [],
    "push": ["git rev-parse HEAD", "git push"],
    "ci-watch": [],
    "tag": ["git rev-parse HEAD", "git rev-parse", "git tag"],
    "push-tag": ["git push"],
    "release-watch": ["gh release view"],
}


class Collector:
    """A CI collector: one answer per ref, and every ref it was asked for recorded."""

    def __init__(self, answer: Callable[[str], Any]) -> None:
        self.answer = answer
        self.refs: list[str] = []

    def __call__(self, ref: str) -> Any:
        self.refs.append(ref)
        return self.answer(ref)


def _red(ref: str) -> dict[str, Any]:
    failure = {
        "workflow": "CI",
        "job": "test (ubuntu-latest, 3.14)",
        "step": "Run Python tests",
        "url": "",
        "excerpt": "E   assert 1 == 2",
    }
    runs = [{"workflow": "CI", "status": "completed", "conclusion": "failure", "url": ""}]
    return {"state": "red", "sha": ref, "runs": runs, "failures": [failure]}


def _pending(ref: str) -> dict[str, Any]:
    runs = [{"workflow": "CI", "status": "in_progress", "conclusion": "", "url": ""}]
    return {"state": "pending", "sha": ref, "runs": runs, "failures": []}


def _unreadable(ref: str) -> dict[str, Any]:
    return {"unavailable": "gh_timeout", "ref": ref}


def _gh_missing(_call: Any) -> Any:
    raise FileNotFoundError("gh")


def _details(summary: dict[str, Any]) -> dict[str, str]:
    return {step["name"]: step["detail"] for step in summary["steps"]}


def _record(root: Path) -> Path:
    return root / ".scratch" / "release" / VERSION / release_cut.CONTINUATION_RECORD


def _ledger(root: Path, *entries: dict[str, Any]) -> Path:
    """Append ``entries`` to the repository's release ledger, one JSON line each."""

    path = root.joinpath(*sdlc_deploy_proof.LEDGER_REL)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    return path


def _built(commit: str, *, digest: str = "a" * 64, **extra: Any) -> dict[str, Any]:
    """A built line of VERSION as release_receipt.py record appends it."""

    return {
        "kind": "built",
        "version": VERSION,
        "release_commit": commit,
        "vsix_sha256": digest,
        "built_at": "2026-12-01T10:00:00Z",
        "previous_vsix": None,
        "target": "vscode_local",
        **extra,
    }


def _installed() -> dict[str, Any]:
    return {
        "kind": "installed",
        "version": VERSION,
        "server_version": VERSION,
        "installed_at": "2026-12-01T11:00:00Z",
        "target": "vscode_local",
    }


# -- the order of the tail -------------------------------------------------------------


def test_the_tail_pushes_main_then_watches_its_ci_then_tags_and_pushes_the_tag() -> None:
    assert TAIL == (
        "receipt",
        "store_check",
        "push",
        "ci-watch",
        "tag",
        "push-tag",
        "release-watch",
    )
    assert release_cut.STEPS[-len(TAIL) :] == TAIL
    # gh is read in the preflight, before any suite runs.
    assert "gh" in release_cut.PREFLIGHT_STEPS
    assert release_cut.STEPS.index("gh") < release_cut.STEPS.index("host_tests")


def test_with_push_the_tag_is_made_and_pushed_only_after_the_ci_of_the_pushed_main_is_green(
    tmp_path: Path,
) -> None:
    root = base._repo(tmp_path)
    runner = base.FakeRunner(root)
    seen: list[list[str]] = []

    def collector(ref: str) -> dict[str, Any]:
        seen.append(runner.labels)  # every command that ran when ci-watch read the CI
        return base.green_ci(ref)

    code, summary, _, _ = base._cut(root, "--push", runner=runner, ci_collector=collector)

    assert code == 0, summary["reason"]
    (before,) = seen
    assert before[-1] == "git push" and "git tag" not in before
    assert runner.labels[len(before) :] == [
        "git rev-parse HEAD",
        "git rev-parse",
        "git tag",
        "git push",
        "gh release view",
    ]
    # Two pushes, main alone and then the tag alone, neither forced nor atomic.
    assert runner.argv_of("git push") == [MAIN_PUSH, TAG_PUSH]
    assert runner.argv_of("git tag") == [("git", "tag", TAG)]
    assert not _record(root).exists()


@pytest.mark.parametrize(
    ("answer", "then"),
    [
        (_red, f"no tag was made, so {VERSION} stays free"),
        (_pending, "rerun the same command to continue at ci-watch"),
        (_unreadable, "rerun the same command to continue at ci-watch"),
    ],
    ids=["red", "unsettled", "unavailable"],
)
def test_a_ci_that_is_not_green_leaves_no_tag_here_or_on_origin(
    tmp_path: Path, answer: Callable[[str], Any], then: str
) -> None:
    root = base._repo(tmp_path)
    collector = Collector(answer)

    code, summary, _, runner = base._cut(
        root, "--push", "--ci-watch-minutes", "1", ci_collector=collector
    )

    assert code == 1 and summary["failed_step"] == "ci-watch"
    assert collector.refs and set(collector.refs) == {SHA}
    statuses = base._statuses(summary)
    assert statuses["push"] == "ok"
    assert {statuses[name] for name in ("tag", "push-tag", "release-watch")} == {"not_run"}
    assert "git tag" not in runner.labels and "gh release view" not in runner.labels
    assert runner.argv_of("git push") == [MAIN_PUSH]
    recovery = summary["recovery"]
    assert then in recovery and f"tag {TAG}" not in recovery
    assert "git reset" not in recovery and "git checkout" not in recovery


# -- the same version after a red CI -----------------------------------------------------


def test_after_a_red_ci_a_fix_on_main_is_released_as_the_same_version_without_an_empty_commit(
    tmp_path: Path,
) -> None:
    root = base._repo(tmp_path)
    code, summary, _, runner = base._cut(root, "--push", ci_collector=Collector(_red))
    assert code == 1 and summary["failed_step"] == "ci-watch"
    assert "git tag" not in runner.labels and "stays free" in summary["recovery"]
    # That cut's receipt, as release_receipt.py record appended it (the runner is a fake).
    _ledger(root, _built(SHA))
    # The fix is an ordinary commit on top: HEAD moves, every release file keeps VERSION.
    fixed = base.FakeRunner(root, {"git rev-parse HEAD": Completed(0, f"{FIX}\n")})
    green = Collector(base.green_ci)

    code, summary, _, runner = base._cut(root, "--push", runner=fixed, ci_collector=green)

    assert code == 0, summary["reason"]
    assert release_metadata.canonical_version(root) == VERSION
    details = _details(summary)
    assert f"working version already at {VERSION}" in details["version"]
    assert (
        f"unpublished build: {release_cut.RELEASE_LEDGER} holds a built line of {VERSION} "
        f"for {SHORT}"
    ) in details["tag_free"]
    assert f"HEAD already carries {VERSION} in every release file; nothing bumped" in (
        details["bump"]
    )
    assert f"HEAD {FIX} already carries {VERSION}" in details["commit"]
    assert "nothing committed" in details["commit"]
    assert f"it supersedes the unpublished build of {SHORT}" in details["receipt"]
    assert "git commit" not in runner.labels  # no empty release commit
    assert "pytest" in runner.labels and "wsl pytest" in runner.labels
    assert green.refs == [FIX]
    assert runner.argv_of("git push") == [MAIN_PUSH, TAG_PUSH]
    assert runner.argv_of("git tag") == [("git", "tag", TAG)]
    assert not _record(root).exists()


@pytest.mark.parametrize("current", [base.CURRENT, VERSION], ids=["successor", "head-carries"])
@pytest.mark.parametrize(
    ("responses", "named"),
    [
        ({"git rev-parse": Completed(0, f"{OTHER}\n")}, f"tag {TAG} already exists"),
        (
            {"git ls-remote": Completed(0, f"{OTHER}\trefs/tags/{TAG}\n")},
            f"tag {TAG} already exists on origin ({OTHER[:12]})",
        ),
        (
            {
                "git ls-remote": Completed(
                    0, f"{OTHER}\trefs/tags/{TAG}\n{SHA}\trefs/tags/{TAG}^{{}}\n"
                )
            },
            f"tag {TAG} already exists on origin ({SHORT})",
        ),
        (
            {"git ls-remote": Completed(128, "", OFFLINE)},
            f"whether {TAG} exists on origin is unknown",
        ),
    ],
    ids=["local", "origin", "origin-annotated", "origin-unreachable"],
)
def test_a_version_whose_tag_exists_here_or_on_origin_is_refused_before_any_suite(
    tmp_path: Path, responses: dict[str, Any], named: str, current: str
) -> None:
    root = base._repo(tmp_path, current=current)

    code, summary, _, runner = base._cut(
        root, "--push", runner=base.FakeRunner(root, responses)
    )

    assert code == 1 and named in summary["reason"]
    # The working version meets its own local tag in the version step, else tag_free does.
    local = "git rev-parse" in responses and current == VERSION
    assert summary["failed_step"] == ("version" if local else "tag_free")
    ran = set(runner.labels)
    assert not {"pytest", "wsl pytest", "npm package", "git commit", "git push", "git tag"} & ran
    assert release_metadata.canonical_version(root) == current  # nothing bumped
    assert summary["recovery"] is None and not _record(root).exists()


def test_a_release_file_at_another_version_is_refused_before_any_suite(tmp_path: Path) -> None:
    # HEAD names VERSION in the canonical file while a projection still names CURRENT: that
    # HEAD is no release commit, and metadata_check refuses it before the suites, as before.
    root = base._repo(tmp_path, current=VERSION)
    stale = {"name": "aiworkhub", "version": base.CURRENT}
    base._write(root / "vscode-extension" / "package.json", json.dumps(stale, indent=2) + "\n")

    code, summary, _, runner = base._cut(root, "--push")

    assert code == 1 and summary["failed_step"] == "metadata_check"
    assert f"vscode-extension/package.json: {base.CURRENT}" in summary["reason"]
    assert "already carries" not in _details(summary)["bump"]
    ran = set(runner.labels)
    assert not {"pytest", "wsl pytest", "npm package", "git commit", "git push", "git tag"} & ran
    assert not _record(root).exists()


# -- the preflight of the CI reader ------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "named"),
    [
        (_gh_missing, "gh is not installed"),
        (
            Completed(1, "", "You are not logged into any GitHub hosts. Run gh auth login\n"),
            "gh auth status exited 1",
        ),
    ],
    ids=["missing", "logged-out"],
)
def test_with_push_a_missing_or_logged_out_gh_is_refused_in_the_preflight(
    tmp_path: Path, response: Any, named: str
) -> None:
    root = base._repo(tmp_path)

    code, summary, _, runner = base._cut(
        root, "--push", runner=base.FakeRunner(root, {"gh auth status": response})
    )

    assert code == 1 and summary["failed_step"] == "gh"
    assert named in summary["reason"] and "--push" in summary["reason"]
    assert runner.labels == [
        "git status",
        "git symbolic-ref",
        "git rev-parse",
        "git ls-remote",
        "gh auth status",
    ]
    statuses = base._statuses(summary)
    after = release_cut.STEPS[release_cut.STEPS.index("gh") + 1 :]
    assert {statuses[name] for name in after} == {"not_run"}
    assert release_metadata.canonical_version(root) == base.CURRENT
    assert summary["recovery"] is None


def test_minutes_zero_with_push_is_refused_before_anything_runs(tmp_path: Path) -> None:
    root = base._repo(tmp_path)
    collector = Collector(base.green_ci)

    code, summary, _, runner = base._cut(
        root, "--push", "--ci-watch-minutes", "0", ci_collector=collector
    )

    assert code == 1 and summary["failed_step"] == "gh"
    assert (
        f"--push with --ci-watch-minutes 0 would tag {TAG} on a commit whose CI nobody saw"
    ) in summary["reason"]
    assert runner.calls == [] and collector.refs == []
    assert release_metadata.canonical_version(root) == base.CURRENT
    assert summary["recovery"] is None


def test_without_push_neither_gh_nor_a_ci_bound_is_needed(tmp_path: Path) -> None:
    root = base._repo(tmp_path)
    collector = Collector(base.green_ci)

    code, summary, _, runner = base._cut(
        root,
        "--ci-watch-minutes",
        "0",
        runner=base.FakeRunner(root, {"gh auth status": _gh_missing}),
        ci_collector=collector,
    )

    assert code == 0, summary["reason"]
    assert "gh auth status" not in runner.labels and collector.refs == []
    assert _details(summary)["gh"] == "--push not given; nothing waits for CI"


def test_without_push_the_cut_ends_with_a_local_tag_and_prints_the_publish_order(
    tmp_path: Path,
) -> None:
    root = base._repo(tmp_path)
    collector = Collector(base.green_ci)

    code, summary, lines, runner = base._cut(root, ci_collector=collector)

    assert code == 0, summary["reason"]
    assert runner.labels == base.LOCAL_CUT
    assert runner.argv_of("git tag") == [("git", "tag", TAG)] and collector.refs == []
    statuses = base._statuses(summary)
    assert statuses["tag"] == "ok"
    assert {statuses[name] for name in base.PUSH_ONLY} == {"skipped"}
    main = "git push origin refs/heads/main"
    wait = f"wait until the CI of {SHORT} is green"
    tag = f"git push origin refs/tags/{TAG}"
    (printed,) = [line for line in lines if line.startswith("skipped push:")]
    assert printed.index(main) < printed.index(wait) < printed.index(tag)
    push_tag = _details(summary)["push-tag"]
    assert tag in push_tag and main not in push_tag


# -- the release ledger -----------------------------------------------------------------


def test_an_unpublished_build_of_the_version_is_named_before_the_suites_and_superseded(
    tmp_path: Path,
) -> None:
    root = base._repo(tmp_path, current=VERSION)
    _ledger(root, _built(OTHER))

    code, summary, lines, _ = base._cut(root, "--push")

    assert code == 0, summary["reason"]
    note = (
        f"unpublished build: {release_cut.RELEASE_LEDGER} holds a built line of {VERSION} for "
        f"{OTHER[:12]} (built 2026-12-01T10:00:00Z) that no tag names; the receipt "
        "supersedes it"
    )
    details = _details(summary)
    assert note in details["tag_free"]
    assert details["receipt"].endswith(f"; it supersedes the unpublished build of {OTHER[:12]}")
    named = next(index for index, line in enumerate(lines) if note in line)
    suite = next(index for index, line in enumerate(lines) if line.startswith("run     host_tests:"))
    assert named < suite


def test_a_built_line_of_the_version_for_head_is_no_unpublished_build(tmp_path: Path) -> None:
    root = base._repo(tmp_path, current=VERSION)
    _ledger(root, _built(SHA))

    code, summary, _, _ = base._cut(root, "--push")

    assert code == 0, summary["reason"]
    details = _details(summary)
    held = f"{release_cut.RELEASE_LEDGER} already holds the built line of {VERSION} for HEAD"
    assert held in details["tag_free"] and "unpublished" not in details["tag_free"]
    assert "supersedes" not in details["receipt"]


@pytest.mark.parametrize(
    ("ledger_lines", "named"),
    [
        (
            [json.dumps(_built(OTHER)), json.dumps(_installed())],
            f"holds an installed line of {VERSION}: a published version is never rebuilt",
        ),
        (["{not json"], "cannot be read"),
    ],
    ids=["published", "unreadable"],
)
def test_a_published_version_or_an_unreadable_ledger_is_refused_before_any_suite(
    tmp_path: Path, ledger_lines: list[str], named: str
) -> None:
    root = base._repo(tmp_path, current=VERSION)
    path = root.joinpath(*sdlc_deploy_proof.LEDGER_REL)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(ledger_lines) + "\n", encoding="utf-8")

    code, summary, _, runner = base._cut(root, "--push")

    assert code == 1 and summary["failed_step"] == "tag_free"
    assert named in summary["reason"]
    assert not {"pytest", "npm package", "git push", "git tag"} & set(runner.labels)


def test_the_ledger_readers_take_the_newest_built_line_of_a_superseded_version(
    tmp_path: Path,
) -> None:
    first = _built(OTHER, digest="a" * 64)
    replaced = {key: first[key] for key in ("release_commit", "vsix_sha256", "built_at")}
    newer = _built(
        SHA,
        digest="b" * 64,
        built_at="2026-12-02T10:00:00Z",
        **{sdlc_deploy_proof.SUPERSEDES_KEY: replaced},
    )
    path = _ledger(tmp_path, first, newer, _installed())

    entries = sdlc_deploy_proof.parse_ledger(path)

    assert sdlc_deploy_proof.standing_built(entries, VERSION) == newer
    assert sdlc_deploy_proof.confirmed_releases(entries) == [(newer, _installed())]
    assert sdlc_deploy_proof.newest_confirmed(entries) == newer
    assert sdlc_deploy_proof.latest_confirmed(tmp_path) == newer
    assert receipt.load_ledger(path) == entries
    assert receipt.latest_confirmed(path) == newer


# release_receipt.py asks git only for HEAD and for this lookup of the tag.
TAG_LOOKUP = ("rev-parse", "--verify", "--quiet", f"refs/tags/{TAG}")


class ReceiptGit:
    """release_receipt.py's git: HEAD and the lookup of the tag answered, every call kept."""

    def __init__(self, head: str) -> None:
        self.head = head
        # rev-parse --verify --quiet exits 1 with no output for a tag that does not exist.
        self.tag = Completed(1)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, _repo_root: Path, *args: str) -> Any:
        self.calls.append(args)
        if args == ("rev-parse", "HEAD"):
            return Completed(0, self.head + "\n")
        assert args == TAG_LOOKUP, args
        return self.tag


def _receipt_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, ReceiptGit]:
    """A repository at VERSION, its package, and release_receipt.py's git at HEAD SHA."""

    root = tmp_path / "repo"
    version_file = root / "src" / "aiworkhub" / "_version.py"
    version_file.parent.mkdir(parents=True)
    version_file.write_text(f'__version__ = "{VERSION}"\n', encoding="utf-8")
    vsix = root / "dist" / f"aiworkhub-{VERSION}.vsix"
    vsix.parent.mkdir(parents=True)
    vsix.write_bytes(b"the package of the cut whose CI went red")
    git = ReceiptGit(SHA)
    monkeypatch.setattr(receipt, "_git", git)
    return root, vsix, git


def _receipt(root: Path, command: str, *extra: str) -> int:
    return receipt.main([command, "--version", VERSION, *extra, "--repo-root", str(root)])


@pytest.mark.parametrize("rebuilt", [False, True], ids=["same-package", "rebuilt-package"])
def test_the_receipt_of_the_fix_commit_appends_a_line_naming_the_unpublished_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebuilt: bool
) -> None:
    root, vsix, git = _receipt_repo(tmp_path, monkeypatch)
    assert _receipt(root, "record", "--vsix", str(vsix)) == 0
    git.head = FIX
    if rebuilt:
        vsix.write_bytes(b"the package of the fix commit")

    assert _receipt(root, "record", "--vsix", str(vsix)) == 0
    # The same package of the same commit is that receipt already: nothing is appended.
    assert _receipt(root, "record", "--vsix", str(vsix)) == 0

    entries = receipt.load_ledger(root.joinpath(*sdlc_deploy_proof.LEDGER_REL))
    replaced, standing = entries
    assert sdlc_deploy_proof.SUPERSEDES_KEY not in replaced
    assert (replaced["release_commit"], standing["release_commit"]) == (SHA, FIX)
    assert standing["vsix_sha256"] == receipt.sha256_file(vsix)
    assert standing[sdlc_deploy_proof.SUPERSEDES_KEY] == {
        "release_commit": SHA,
        "vsix_sha256": replaced["vsix_sha256"],
        "built_at": replaced["built_at"],
    }
    assert sdlc_deploy_proof.standing_built(entries, VERSION) == standing
    # Only the superseding receipt asked whether the tag exists; the repeat did not.
    assert git.calls.count(TAG_LOOKUP) == 1


@pytest.mark.parametrize(
    ("tag", "confirmed", "refusal"),
    [
        (Completed(0, SHA + "\n"), False, "a tagged version is never rebuilt"),
        (Completed(1), True, "a published version is never rebuilt"),
        (Completed(128, "", "fatal: bad object\n"), False, f"cannot tell whether tag {TAG} exists"),
    ],
    ids=["tagged", "published", "tag-unreadable"],
)
def test_the_receipt_never_supersedes_a_tagged_or_published_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tag: Any,
    confirmed: bool,
    refusal: str,
) -> None:
    root, vsix, git = _receipt_repo(tmp_path, monkeypatch)
    assert _receipt(root, "record", "--vsix", str(vsix)) == 0
    if confirmed:
        assert _receipt(root, "confirm", "--server-version", VERSION) == 0
    ledger = root.joinpath(*sdlc_deploy_proof.LEDGER_REL)
    before = ledger.read_bytes()
    git.head, git.tag = FIX, tag
    capsys.readouterr()

    assert _receipt(root, "record", "--vsix", str(vsix)) == 2

    assert refusal in capsys.readouterr().err
    assert ledger.read_bytes() == before


# -- continuing a failed tail step --------------------------------------------------------


def _failing_at(step: str, root: Path) -> tuple[dict[str, Any], Callable[[str], Any]]:
    """The runner responses and CI answer of a --push cut that fails at tail step ``step``."""

    if step == "store_check":
        base._seed_stores(root)

        def older_copy(_call: Any) -> None:
            # A store replaced by an older copy while the cut ran; store_check restores it.
            base._store(root, base.NEEDFIX_STORE, "needfix", ["NF-2026-00001", "NF-2026-00002"])

        return {"receipt record": older_copy}, base.green_ci
    if step == "ci-watch":
        return {}, _unreadable
    failing = {
        "receipt": {"receipt record": Completed(2, "", '{"error": "ledger locked"}\n')},
        "push": {"git push": Completed(128, "", OFFLINE)},
        "tag": {"git tag": Completed(128, "", f"fatal: cannot lock ref 'refs/tags/{TAG}'\n")},
        "push-tag": {"git push": base._on_call(2, Completed(128, "", OFFLINE))},
        "release-watch": {"gh release view": Completed(0, "maybe\n")},
    }
    return failing[step], base.green_ci


@pytest.mark.parametrize("step", TAIL)
def test_a_failure_from_the_receipt_on_is_continued_at_its_step_by_the_same_command(
    tmp_path: Path, step: str
) -> None:
    root = base._repo(tmp_path)
    responses, answer = _failing_at(step, root)
    code, summary, _, _ = base._cut(
        root, "--push", runner=base.FakeRunner(root, responses), ci_collector=answer
    )
    assert code == 1 and summary["failed_step"] == step
    recovery = summary["recovery"]
    assert f"release commit {SHA} carries {VERSION}" in recovery
    assert f"rerun the same command to continue at {step}" in recovery
    assert "git reset" not in recovery and "git checkout" not in recovery
    index = TAIL.index(step)
    held = json.loads(_record(root).read_text(encoding="utf-8"))
    assert held["release_commit"] == SHA and held["finished"] == list(TAIL[:index])
    assert held["vsix_sha256"] == receipt.sha256_file(root / base.VSIX)
    # The tag the first cut made, if it made one, names the release commit.
    tagged = {"git rev-parse": Completed(0, f"{SHA}\n")} if "tag" in held["finished"] else {}
    collector = Collector(base.green_ci)

    code, summary, _, rerun = base._cut(
        root, "--push", runner=base.FakeRunner(root, tagged), ci_collector=collector
    )

    assert code == 0, summary["reason"]
    statuses, details = base._statuses(summary), _details(summary)
    done = release_cut.STEPS[: release_cut.STEPS.index(step)]
    assert {statuses[name] for name in done} == {"skipped"}
    assert {details[name] for name in done} == {
        f"done by the cut of {SHORT}; continuing at {step}"
    }
    assert summary["completed_steps"] == list(TAIL[index:])
    # No suite, package, commit or receipt again: the record's checks, then the tail left.
    assert rerun.labels == [
        *RECORD_CHECKS,
        *[label for name in TAIL[index:] for label in TAIL_COMMANDS[name]],
    ]
    assert collector.refs == ([SHA] if index <= TAIL.index("ci-watch") else [])
    pushes = [MAIN_PUSH] if index <= TAIL.index("push") else []
    if index <= TAIL.index("push-tag"):
        pushes.append(TAG_PUSH)
    assert rerun.argv_of("git push") == pushes
    assert not _record(root).exists()


def test_a_tag_already_on_the_release_commit_is_kept_by_the_continued_tag_step(
    tmp_path: Path,
) -> None:
    root = base._repo(tmp_path)
    first = base.FakeRunner(root, {"git tag": Completed(128, "", "error: timed out\n")})
    assert base._cut(root, "--push", runner=first)[1]["failed_step"] == "tag"
    # The timed-out git tag made the tag after all, on the release commit.
    rerun = base.FakeRunner(root, {"git rev-parse": Completed(0, f"{SHA}\n")})

    code, summary, _, rerun = base._cut(root, "--push", runner=rerun)

    assert code == 0, summary["reason"]
    assert _details(summary)["tag"] == f"tag {TAG} already names {SHORT}; kept"
    assert "git tag" not in rerun.labels
    assert rerun.argv_of("git push") == [TAG_PUSH]


def _head_moved(root: Path) -> dict[str, Any]:
    return {"git rev-parse HEAD": Completed(0, f"{FIX}\n")}


def _package_rebuilt(root: Path) -> dict[str, Any]:
    (root / base.VSIX).write_bytes(b"another build")
    return {}


def _record_unreadable(root: Path) -> dict[str, Any]:
    _record(root).write_text("{not json", encoding="utf-8")
    return {}


def _snapshot_elsewhere(root: Path) -> dict[str, Any]:
    # store_check would restore the shared stores from this directory.
    record = json.loads(_record(root).read_text(encoding="utf-8"))
    record["store_snapshot"] = {"path": str(root / "elsewhere"), "snapshot": "elsewhere"}
    _record(root).write_text(json.dumps(record), encoding="utf-8")
    return {}


def _snapshot_missing(root: Path) -> dict[str, Any]:
    record = json.loads(_record(root).read_text(encoding="utf-8"))
    del record["store_snapshot"]
    _record(root).write_text(json.dumps(record), encoding="utf-8")
    return {}


@pytest.mark.parametrize(
    "change",
    [_head_moved, _package_rebuilt, _record_unreadable, _snapshot_elsewhere, _snapshot_missing],
    ids=["head", "vsix", "record", "snapshot", "no-snapshot-key"],
)
def test_a_changed_head_package_or_record_runs_the_ordinary_steps(
    tmp_path: Path, change: Callable[[Path], dict[str, Any]]
) -> None:
    root = base._repo(tmp_path)
    first = base.FakeRunner(root, {"git tag": Completed(128, "", "fatal: cannot lock ref\n")})
    assert base._cut(root, "--push", runner=first)[1]["failed_step"] == "tag"
    collector = Collector(base.green_ci)

    code, summary, _, rerun = base._cut(
        root, "--push", runner=base.FakeRunner(root, change(root)), ci_collector=collector
    )

    assert code == 0, summary["reason"]
    assert not any("done by the cut of" in detail for detail in _details(summary).values())
    assert {"pytest", "npm package", "receipt record"} <= set(rerun.labels)
    assert "git commit" not in rerun.labels  # HEAD carries VERSION: it is the release commit
    assert collector.refs == [FIX if change is _head_moved else SHA]
    assert rerun.argv_of("git push") == [MAIN_PUSH, TAG_PUSH]
    assert not _record(root).exists()


def test_a_tag_on_another_commit_is_never_moved_and_the_rerun_is_refused(tmp_path: Path) -> None:
    root = base._repo(tmp_path)
    first = base.FakeRunner(root, {"git tag": Completed(128, "", "fatal: cannot lock ref\n")})
    assert base._cut(root, "--push", runner=first)[1]["failed_step"] == "tag"
    # Meanwhile another clone tagged VERSION on another commit.
    elsewhere = base.FakeRunner(root, {"git rev-parse": Completed(0, f"{OTHER}\n")})
    collector = Collector(base.green_ci)

    code, summary, _, elsewhere = base._cut(
        root, "--push", runner=elsewhere, ci_collector=collector
    )

    assert code == 1 and summary["failed_step"] == "version"
    assert f"tag {TAG} already exists" in summary["reason"]
    assert collector.refs == []
    assert not {"git tag", "git push", "pytest"} & set(elsewhere.labels)
