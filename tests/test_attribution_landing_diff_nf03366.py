"""NF-2026-03366: a fix is attributed by the lines its own landing commit changed.

Every test builds real git repositories in pytest's request-scoped temp directory,
so the diff, the blame and the object reads under test are real git, not fakes.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import sdlc_attribution  # noqa: E402

REPOSITORY_ID = "repo-nf03366"
SOURCE = "src/feature.py"
_GIT = (
    "-c", "user.name=AIWorkHub test",
    "-c", "user.email=test@example.invalid",
    "-c", "core.autocrlf=false",
    "-c", "core.safecrlf=false",
)


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *_GIT, *args],
        input=stdin, capture_output=True, check=True,
    )
    return result.stdout.decode("utf-8").strip()


def _lines(texts: list[str]) -> str:
    return "".join(f"{text}\n" for text in texts)


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
        _git(repo, "add", "--", relative)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _card(repo: Path, task_id: str, base_oid: str, commit: str) -> sdlc_attribution.AcceptedCard:
    hashes = {SOURCE: sdlc_attribution.commit_path_sha256(repo, commit, SOURCE)}
    return sdlc_attribution.AcceptedCard(
        task_id=task_id,
        request_id=f"r-{task_id}",
        base_oid=base_oid,
        promoted_paths=(SOURCE,),
        changed_path_hashes=hashes,
        identity={"task_id": task_id, "request_id": f"r-{task_id}"},
    )


def _attribute(repo: Path, cards, *, write: bool = False, deadline=None):
    catalog = sdlc_attribution.AcceptedCatalog(repo, cards)
    return sdlc_attribution.attribute_needfix(
        repo, REPOSITORY_ID, "NF-1", catalog=catalog, write=write, deadline=deadline,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


@pytest.fixture
def cause_row(monkeypatch):
    monkeypatch.setattr(
        sdlc_attribution.needfix_store, "get_needfix",
        lambda _repo, _needfix_id: {"converted_task_id": "fix-1"},
    )


@pytest.fixture
def git_calls(monkeypatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    real = sdlc_attribution.git_run

    def spy(repo_root, *args, stdin=None):
        calls.append(args)
        return real(repo_root, *args, stdin=stdin)

    monkeypatch.setattr(sdlc_attribution, "git_run", spy)
    return calls


@pytest.fixture
def explained(monkeypatch) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []
    real = sdlc_attribution.AcceptedCatalog.explaining_card

    def spy(self, path, commit, *, exclude, deadline=None):
        asked.append((path, commit))
        return real(self, path, commit, exclude=exclude, deadline=deadline)

    monkeypatch.setattr(sdlc_attribution.AcceptedCatalog, "explaining_card", spy)
    return asked


def test_the_landing_diff_names_the_card_that_wrote_the_deleted_lines(repo, cause_row):
    # Card A wrote lines 1-3 and card C wrote line 4 (C's commit is the fix's
    # stale base). Card O rewrote lines 1-3 after C. The fix rewrote line 4 only.
    root = _commit(repo, {SOURCE: _lines(["l1", "l2", "l3", "l4"])}, "root")
    card_a = _commit(repo, {SOURCE: _lines(["a1", "a2", "a3", "l4"])}, "card A")
    card_c = _commit(repo, {SOURCE: _lines(["a1", "a2", "a3", "c4"])}, "card C")
    card_o = _commit(repo, {SOURCE: _lines(["o1", "o2", "o3", "c4"])}, "card O")
    fix = _commit(repo, {SOURCE: _lines(["o1", "o2", "o3", "f4"])}, "fix")
    cards = [
        _card(repo, "card-a", root, card_a),
        _card(repo, "card-c", root, card_c),
        _card(repo, "card-o", root, card_o),
        _card(repo, "fix-1", card_c, fix),
    ]

    # The old form, diffed and blamed from the stale base, names card A for the
    # three lines card O rewrote.
    old_ranges = sdlc_attribution.deleted_preimage_ranges(repo, card_c, fix, SOURCE)
    # git merges the adjacent changed lines 1-3 and 4 into one hunk, so the old form has one range.
    assert old_ranges == [(1, 4)]
    assert sdlc_attribution.blamed_commits(repo, card_c, SOURCE, old_ranges) == [
        card_a, card_a, card_a, card_c,
    ]

    # The landing's own change: its first parent is the diff and blame base.
    assert sdlc_attribution._landing_base(repo, fix, card_c) == card_o
    outcome = _attribute(repo, cards)
    assert outcome.attributed is True
    assert outcome.caused_by == {"task_id": "card-c", "request_id": "r-card-c"}


def test_twenty_hunks_in_one_file_start_one_blame_and_one_question(
    repo, cause_row, git_calls, explained,
):
    root = _commit(repo, {SOURCE: _lines([f"v{i}" for i in range(1, 41)])}, "root")
    card = _commit(repo, {SOURCE: _lines([f"c{i}" for i in range(1, 41)])}, "card")
    fix = _commit(
        repo,
        {SOURCE: _lines([f"f{i}" if i % 2 else f"c{i}" for i in range(1, 41)])},
        "fix",
    )
    outcome = _attribute(repo, [_card(repo, "card-c", root, card), _card(repo, "fix-1", card, fix)])

    assert outcome.caused_by == {"task_id": "card-c", "request_id": "r-card-c"}
    assert outcome.blamed_lines == {"card-c:r-card-c": 20}
    assert sum(1 for args in git_calls if args[0] == "blame") == 1
    assert explained == [(SOURCE, card)]


def test_fifty_lines_of_one_commit_ask_explaining_card_once(repo, cause_row, explained):
    root = _commit(repo, {SOURCE: _lines([f"v{i}" for i in range(1, 51)])}, "root")
    card = _commit(repo, {SOURCE: _lines([f"c{i}" for i in range(1, 51)])}, "card")
    fix = _commit(repo, {SOURCE: _lines([f"f{i}" for i in range(1, 51)])}, "fix")
    outcome = _attribute(repo, [_card(repo, "card-c", root, card), _card(repo, "fix-1", card, fix)])

    assert outcome.caused_by == {"task_id": "card-c", "request_id": "r-card-c"}
    assert outcome.blamed_lines == {"card-c:r-card-c": 50}
    assert explained == [(SOURCE, card)]


def test_one_blame_over_many_ranges_answers_each_line_as_one_blame_per_range(repo):
    _commit(repo, {SOURCE: _lines([f"v{i}" for i in range(1, 13)])}, "root")
    first = _commit(
        repo, {SOURCE: _lines([f"x{i}" if i <= 6 else f"v{i}" for i in range(1, 13)])}, "first",
    )
    tip = _commit(
        repo, {SOURCE: _lines([f"x{i}" if i <= 6 else f"y{i}" for i in range(1, 13)])}, "tip",
    )
    ranges = [(1, 2), (3, 3), (5, 9), (12, 12)]

    together = sdlc_attribution.blamed_commits(repo, tip, SOURCE, ranges)
    apart = [
        commit
        for line_range in ranges
        for commit in sdlc_attribution.blamed_commits(repo, tip, SOURCE, [line_range])
    ]
    assert len(together) == 9
    assert Counter(together) == Counter(apart) == Counter({first: 5, tip: 4})


def test_more_than_500_ranges_are_blamed_in_chunks_of_500(repo, git_calls):
    _commit(repo, {SOURCE: _lines([f"v{i}" for i in range(1, 1201)])}, "root")
    tip = _commit(repo, {SOURCE: _lines([f"c{i}" for i in range(1, 1201)])}, "tip")
    ranges = [(i, i) for i in range(1, 1201, 2)]

    assert sdlc_attribution.blamed_commits(repo, tip, SOURCE, ranges) == [tip] * 600
    assert sum(1 for args in git_calls if args[0] == "blame") == 2


def test_an_empty_range_list_starts_no_process(git_calls):
    assert sdlc_attribution.blamed_commits(Path("unused"), "f" * 40, SOURCE, []) == []
    assert git_calls == []


def test_the_landing_base_is_the_first_parent_and_falls_back_to_base_for_a_root(repo):
    root = _commit(repo, {SOURCE: "a\n"}, "root")
    child = _commit(repo, {SOURCE: "b\n"}, "child")

    assert sdlc_attribution._landing_base(repo, child, root) == root
    assert sdlc_attribution._landing_base(repo, root, "f" * 40) == "f" * 40
    assert sdlc_attribution._landing_base(repo, "not-an-oid", root) == root


def test_a_six_path_card_at_one_commit_starts_at_most_two_git_processes(repo, git_calls):
    base = _commit(
        repo,
        {"src/f1.py": "one\n", "src/f2.py": "two\n", "dir/inner.py": "inner\n"},
        "base",
    )
    script = _git(repo, "hash-object", "-w", "--stdin", stdin=b"echo x\n")
    link = _git(repo, "hash-object", "-w", "--stdin", stdin=b"src/f1.py")
    _git(repo, "update-index", "--add", "--cacheinfo", f"100755,{script},bin/x.sh")
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{link},link")
    _git(repo, "commit", "-q", "-m", "six paths")
    commit = _git(repo, "rev-parse", "HEAD")
    paths = ["src/f1.py", "src/f2.py", "bin/x.sh", "link", "dir", "gone.py"]
    card = sdlc_attribution.AcceptedCard(
        task_id="six",
        request_id="r-six",
        base_oid=base,
        promoted_paths=tuple(paths),
        changed_path_hashes={path: "0" * 64 for path in paths},
        identity={"task_id": "six", "request_id": "r-six"},
    )
    catalog = sdlc_attribution.AcceptedCatalog(repo, [card])

    before = len(git_calls)
    assert catalog._tree_carries_every_hash(card, commit) is False
    assert len(git_calls) - before <= 2

    digests = {path: catalog.path_sha256(commit, path) for path in paths}
    assert digests == {
        path: sdlc_attribution.commit_path_sha256(repo, commit, path) for path in paths
    }
    assert digests["src/f1.py"] is not None
    assert digests["bin/x.sh"] is not None
    assert digests["link"] is None
    assert digests["dir"] is None
    assert digests["gone.py"] is None


def test_the_deadline_stops_the_pass_between_git_steps_and_writes_nothing(
    repo, cause_row, monkeypatch,
):
    root = _commit(repo, {SOURCE: _lines(["v1", "v2", "v3"])}, "root")
    card = _commit(repo, {SOURCE: _lines(["c1", "c2", "c3"])}, "card")
    fix = _commit(repo, {SOURCE: _lines(["f1", "f2", "f3"])}, "fix")
    cards = [_card(repo, "card-c", root, card), _card(repo, "fix-1", card, fix)]

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        sdlc_attribution, "time",
        SimpleNamespace(monotonic=lambda: clock.now, time=time.time, sleep=time.sleep),
    )
    real = sdlc_attribution.git_run

    def slow(repo_root, *args, stdin=None):
        clock.now += 60.0  # every git step costs a minute of the pass budget
        return real(repo_root, *args, stdin=stdin)

    monkeypatch.setattr(sdlc_attribution, "git_run", slow)
    writes: list[object] = []
    monkeypatch.setattr(
        sdlc_attribution.needfix_store, "update_needfix",
        lambda *args, **kwargs: writes.append((args, kwargs)),
    )

    with pytest.raises(sdlc_attribution.BudgetExceeded):
        _attribute(repo, cards, write=True, deadline=clock.now + 30.0)
    assert writes == []
