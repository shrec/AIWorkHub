"""NF-2026-03158: the release cut finds key-shaped strings early and says why a push failed.

GitHub push protection refuses a push on the form of a live key alone, in any commit it
carries. The private_names step therefore scans each commit since the last release tag for
those shapes (before it reads the private-name list, so also without one) and names kind,
commit and path, never the matched text. A refused push reports the remote's own reason
lines and keeps the whole output in a log. Every key-shaped value here is built from parts:
no tracked file of this change holds one (the last test checks that).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from aiworkhub import private_names

GUARD_TESTS = "test_private_names_guard_nf02512"
ROOT = Path(__file__).resolve().parents[1]
TAG = "v0.1.0"
DASHES = "\u2014\u2014"


def _guard_tests() -> ModuleType:
    """The NF-2026-02512 test module: the one owner of the git fixture and the loader."""

    for name in (GUARD_TESTS, f"tests.{GUARD_TESTS}"):
        if name in sys.modules:
            return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        f"nf03158_{GUARD_TESTS}", Path(__file__).with_name(f"{GUARD_TESTS}.py")
    )
    assert spec is not None and spec.loader is not None
    if spec.name in sys.modules:
        return sys.modules[spec.name]
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


guard = _guard_tests()

# One value of each shape, built from parts so this file holds none.
VALUES: dict[str, str] = {
    "stripe": "sk_live_" + "abcdefghijklmnopqrstuvwxyz0123",
    "slack": "xox" + "b-" + "1234567890" + "-" + "abcdefghijklmnopqrstuvwx",
    "google": "AIza" + "B" * 35,
    "anthropic": "sk-ant-" + "api03" + "-" + "C" * 80,
}


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    private_names.clear_cache()
    yield
    private_names.clear_cache()


def _git(repo: Path, *args: str) -> str:
    return guard.git_fixture(repo, *args)


def _commit(repo: Path, relative: str, text: str, message: str) -> str:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    _git(repo, "add", "--", relative)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _tagged_repo(tmp_path: Path, before: str = "") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "src/pay.js", f"const a = 1;\n{before}", "first")
    _git(repo, "tag", TAG)
    return repo


def _step(
    repo: Path,
    *,
    since: str | None = TAG,
    key_shapes_allowed: bool = False,
    exit_code: int = 0,
) -> str:
    """``_step_private_names`` on a real repository (git is the real one)."""

    release_cut = guard._release_cut()

    def git(*args: str, **_kwargs: Any) -> Any:
        if exit_code:
            return release_cut.Completed(exit_code, "", "")
        done = subprocess.run(
            ["git", "-C", str(repo), *guard.GIT_FIXTURE_CONFIG, *args],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, check=False,
        )
        return release_cut.Completed(done.returncode, done.stdout, done.stderr)

    fake = SimpleNamespace(
        root=repo,
        _git=git,
        _last_release_tag=lambda: since,
        options=SimpleNamespace(key_shapes_allowed=key_shapes_allowed),
    )
    return release_cut.ReleaseCut._step_private_names(fake)


def _fails(repo: Path, **kwargs: Any) -> str:
    release_cut = guard._release_cut()
    with pytest.raises(release_cut.StepFailed) as failed:
        _step(repo, **kwargs)
    return str(failed.value)


def _skipped(repo: Path, **kwargs: Any) -> None:
    release_cut = guard._release_cut()
    with pytest.raises(release_cut.StepSkipped):
        _step(repo, **kwargs)


# -- the scan ---------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(VALUES))
def test_a_later_commit_that_adds_a_key_shape_fails_with_kind_commit_and_path(
    tmp_path: Path, kind: str
) -> None:
    repo = _tagged_repo(tmp_path)
    added = _commit(repo, "src/pay.js", f'const a = 1;\nconst k = "{VALUES[kind]}";\n', "add")

    text = _fails(repo)

    assert f"key_shaped_string:{kind}:{added[:8]}:src/pay.js" in text
    assert "--key-shapes-allowed" in text and "from parts" in text
    assert VALUES[kind] not in text
    assert VALUES[kind][8:] not in text


def test_a_string_a_later_commit_removes_again_still_fails(tmp_path: Path) -> None:
    repo = _tagged_repo(tmp_path)
    added = _commit(repo, "src/pay.js", f'const k = "{VALUES["stripe"]}";\n', "add")
    removed = _commit(repo, "src/pay.js", "const a = 1;\n", "remove")

    text = _fails(repo)

    assert f"key_shaped_string:stripe:{added[:8]}:src/pay.js" in text
    assert removed[:8] not in text and VALUES["stripe"] not in text


def test_old_strings_removed_lines_and_a_tagless_repository_do_not_fail(
    tmp_path: Path,
) -> None:
    repo = _tagged_repo(tmp_path, before=f'const k = "{VALUES["stripe"]}";\n')
    _commit(repo, "src/other.js", "const b = 2;\n", "unrelated")
    _skipped(repo)  # the string was there before the tag: not added by this release

    _commit(repo, "src/pay.js", "const a = 1;\n", "remove")  # a removed line
    _skipped(repo)

    _skipped(repo, since=None)  # no tag: nothing to compare with, no scan


def test_key_shapes_allowed_skips_only_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _tagged_repo(tmp_path)
    _commit(repo, "src/pay.js", f'const k = "{VALUES["stripe"]}";\n', "add")
    assert "key_shaped_string:stripe:" in _fails(repo)
    _skipped(repo, key_shapes_allowed=True)

    # The private-name check stays: with a list and a named store row it still fails.
    release_cut = guard._release_cut()
    (tmp_path / "guard").mkdir()  # guard._repo makes only the "repo" directory below it
    guard_repo = guard._repo(tmp_path / "guard")
    seeded = guard._seed_named_rows(guard_repo)
    guard._synthetic_list(guard_repo)
    monkeypatch.setattr(
        private_names, "scan_diff",
        lambda _root, since, _deny: {
            "schema_id": private_names.SCHEMA_ID, "since": since, "base": "a" * 40,
            "commits": 0, "added_lines": 0, "hits": [],
        },
    )
    run, calls = guard._step(
        release_cut, guard_repo, guard._stores(seeded), key_shapes_allowed=True
    )
    with pytest.raises(release_cut.StepFailed) as failed:
        run()
    assert str(failed.value).startswith("private_name_in_tracked_store:")
    assert not [args for args in calls if args[0] == "log"]


def test_a_failing_git_log_fails_without_its_output(tmp_path: Path) -> None:
    repo = _tagged_repo(tmp_path)

    assert _fails(repo, exit_code=3) == "key_shape_scan_unavailable:git_exit_3"


def test_the_scan_asks_git_once_for_the_added_lines_of_each_commit(tmp_path: Path) -> None:
    release_cut = guard._release_cut()
    run, calls = guard._step(release_cut, tmp_path, [])
    with pytest.raises(release_cut.StepSkipped):
        run()

    (args,) = calls
    assert args[0] == "log" and {"-p", "-U0", "--no-ext-diff", "--no-textconv"} <= set(args)
    assert f"-G{release_cut.KEY_SHAPE_ERE}" in args and args[-1] == f"{guard.RELEASE_TAG}..HEAD"


def test_hits_are_deduplicated_capped_and_read_only_from_added_lines() -> None:
    release_cut = guard._release_cut()
    stripe = VALUES["stripe"]
    marker = release_cut.KEY_SHAPE_COMMIT_MARKER

    def commit(sha: str, path: str, line: str) -> str:
        return (
            f"{marker}{sha}\n\ndiff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -0,0 +1 @@\n{line}\n"
        )

    log = commit("a" * 40, "x.js", f"+{stripe}") + commit("a" * 40, "x.js", f"+{stripe}")
    assert release_cut._key_shape_hits(log) == [("stripe", "a" * 8, "x.js")]
    # A removed line is not an added line; ``+++`` inside a hunk is added text.
    assert release_cut._key_shape_hits(commit("b" * 40, "y.js", f"-{stripe}")) == []
    assert release_cut._key_shape_hits(commit("b" * 40, "y.js", f"+++{stripe}")) == [
        ("stripe", "b" * 8, "y.js")
    ]
    assert release_cut._key_shape_hits(commit("c" * 40, "z.js", "+nothing here")) == []

    many = "".join(commit(f"{n:040x}", f"f{n}.js", f"+{stripe}") for n in range(23))
    hits = release_cut._key_shape_hits(many)
    text = release_cut._key_shape_failure(hits)
    assert len(hits) == 23 and text.count("key_shaped_string:") == 20 and "(+3 more)" in text
    assert stripe not in text


# -- the push ---------------------------------------------------------------


def _push(output: str, exit_code: int = 1) -> tuple[str, list[tuple[str, str]]]:
    """The StepFailed text of ``_step_push`` on a push that answered ``output``."""

    release_cut = guard._release_cut()
    logged: list[tuple[str, str]] = []

    def write_log(name: str, done: Any) -> str:
        logged.append((name, done.output))
        return f".scratch/release/9.9.9/{name}.log"

    fake = SimpleNamespace(
        options=SimpleNamespace(push=True),
        tag="v9.9.9",
        release_commit="a" * 40,
        _refuse_moved_head=lambda *_args, **_kwargs: None,
        _push_args=lambda: ["push", "origin", "refs/heads/main"],
        _git=lambda *_args, **_kwargs: release_cut.Completed(exit_code, "", output),
        _write_log=write_log,
        _require=release_cut.ReleaseCut._require,
    )
    # NF-2026-03197: the push step sends main alone through _push_refs, as push-tag the tag.
    fake._push_refs = lambda args, name: release_cut.ReleaseCut._push_refs(fake, args, name)
    with pytest.raises(release_cut.StepFailed) as failed:
        release_cut.ReleaseCut._step_push(fake)
    return str(failed.value), logged


def test_a_push_refused_by_github_reports_code_rule_path_and_link() -> None:
    url = "https://github.com/o/r/security/secret-scanning/unblock-secret/X"
    output = "\n".join(
        [
            "remote: error: GH013: Repository rule violations found for refs/heads/main.   ",
            "remote: ",
            "remote: - Push cannot contain secrets",
            "remote: ",
            f"remote:       {DASHES} Stripe API Key {DASHES}{DASHES}{DASHES}",
            "remote:        locations:",
            "remote:          - commit: a7099db9",
            "remote:            path: a/b.js:50",
            "remote:          - commit: 0123abcd",
            "remote:            path: a/b.js:50",
            "remote:        (?) To push, remove the secret from your commits, or follow:",
            f"remote:       {url}",
            "remote: ",
            "To github.com:o/r.git",
            " ! [remote rejected] main -> main (push declined due to repository rule violations)",
            "error: failed to push some refs to 'github.com:o/r.git'",
        ]
    )

    text, logged = _push(output)

    assert text.startswith("git push failed (exit 1; whole output in ")
    assert "GH013" in text and "Stripe API Key" in text and url in text
    assert text.count("a/b.js:50") == 1
    assert "failed to push some refs" not in text and "\n" not in text
    assert logged == [("push", output)]


def test_a_push_without_remote_lines_reports_as_before() -> None:
    output = "fatal: unable to access 'https://example.invalid/r.git/': Could not resolve host\n"
    output += "error: failed to push some refs to 'origin'"

    text, logged = _push(output)

    assert text == "git push failed (exit 1): error: failed to push some refs to 'origin'"
    assert logged == [("push", output)]


def test_the_remote_lines_of_a_push_are_capped_in_order() -> None:
    release_cut = guard._release_cut()
    output = "\n".join(f"remote: path: dir/file{n}.js:1" for n in range(30))

    lines = release_cut._push_refusal_lines(output)

    assert lines == [f"path: dir/file{n}.js:1" for n in range(12)]


# -- the files of this change ----------------------------------------------

CHANGED = (
    "scripts/release_cut.py",
    "tests/test_release_cut_key_shapes.py",
    "tests/test_release_cut.py",
    "tests/test_private_names_guard_nf02512.py",
    "tests/test_private_names_diff_scan_nf02823.py",
    "tests/test_release_cut_incremental_nf00976.py",
    "vscode-extension/test/system-log-dashboard.test.js",
)


def test_no_tracked_file_of_this_change_holds_a_key_shaped_literal() -> None:
    release_cut = guard._release_cut()
    present = [name for name in CHANGED if (ROOT / name).is_file()]
    assert "tests/test_release_cut_key_shapes.py" in present
    for name in present:
        text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
        assert release_cut.KEY_SHAPE_PATTERN.search(text) is None, name
