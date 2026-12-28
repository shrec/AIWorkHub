"""NF-2026-03264: one pending fix no longer walks every card's history commit by commit.

``explaining_card`` ends at the first promoted path whose bytes at the asked commit
differ, walks a survivor only up to that commit, and the walk reads many
(commit, path) pairs with one ``git cat-file --batch-check`` process per chunk.
Every answer equals the per-commit walk computed here through
``commit_path_sha256``; a NeedFix whose pass ended in ``BudgetExceeded`` backs off
instead of starving the ids behind it.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from test_attribution_receipt_backoff_nf03082 import repo  # noqa: E402,F401

from aiworkhub import sdlc_attribution, sdlc_sync  # noqa: E402

NONE_KEY = ("none", "none")
MARKER = "sdlc_sync:attribution:failed"


def _sha(text: str | bytes) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _build(tmp_path: Path, commits: list[dict]) -> tuple[Path, dict[int, str]]:
    """A repository built by ``git fast-import``; returns it and ``mark -> commit id``."""
    git_dir = tmp_path / "git"
    git_dir.mkdir()
    marks = tmp_path / "marks.txt"
    subprocess.run(["git", "init", "-q", "-b", "main", str(git_dir)], check=True)
    stream = bytearray()
    for entry in commits:
        stream += f"commit {entry.get('ref', 'refs/heads/main')}\nmark :{entry['mark']}\n".encode()
        stream += f"committer T <t@example.com> {1_700_000_000 + entry['mark']} +0000\n".encode()
        message = f"c{entry['mark']}".encode()
        stream += b"data %d\n%s\n" % (len(message), message)
        if entry.get("from") is not None:
            stream += f"from :{entry['from']}\n".encode()
        for merged in entry.get("merge", ()):
            stream += f"merge :{merged}\n".encode()
        for path, (mode, data) in entry.get("files", {}).items():
            body = data.encode("utf-8") if isinstance(data, str) else data
            stream += f"M {mode} inline ".encode() + path.encode("utf-8") + b"\n"
            stream += b"data %d\n%s\n" % (len(body), body)
        stream += b"\n"
    subprocess.run(
        ["git", "-C", str(git_dir), "fast-import", "--quiet", f"--export-marks={marks}"],
        input=bytes(stream), check=True,
    )
    oids: dict[int, str] = {}
    for line in marks.read_text(encoding="ascii").splitlines():
        mark, oid = line.split(" ")
        oids[int(mark.lstrip(":"))] = oid
    return git_dir, oids


def _file(text: str, mode: str = "100644") -> tuple[str, str]:
    return (mode, text)


def _reference(git_dir: Path, base: str, paths, hashes) -> tuple[str | None, str]:
    """The pre-NF-03264 answer: every descendant, every path, ``commit_path_sha256``."""
    commits = sdlc_attribution.descendant_commits(git_dir, base)
    assert commits is not None
    for commit in commits:
        observed: dict[str, str] = {}
        for relative in paths:
            digest = sdlc_attribution.commit_path_sha256(git_dir, commit, relative)
            if digest is None:
                break
            observed[relative] = digest
        else:
            if observed == dict(hashes):
                return commit, ""
    return None, sdlc_attribution.HASH_MISMATCH


def _card(task_id: str, base: str, hashes: dict[str, str]) -> sdlc_attribution.AcceptedCard:
    return sdlc_attribution.AcceptedCard(
        task_id=task_id, request_id=f"r-{task_id}", base_oid=base,
        promoted_paths=tuple(hashes), changed_path_hashes=hashes,
        identity={"task_id": task_id, "request_id": f"r-{task_id}"},
    )


@pytest.fixture
def git_calls(monkeypatch):
    calls: list[tuple[str, ...]] = []
    real = sdlc_attribution.git_run

    def spy(git_dir, *args, **kwargs):
        calls.append(args)
        return real(git_dir, *args, **kwargs)

    monkeypatch.setattr(sdlc_attribution, "git_run", spy)
    return calls


def _walks(calls) -> int:
    return sum(1 for args in calls if args and args[0] == "rev-list")


# --------------------------------------------------------------------------
# explaining_card: same answers, fewer walks
# --------------------------------------------------------------------------

def _two_path_history(tmp_path):
    return _build(tmp_path, [
        {"mark": 1, "files": {"a.txt": _file("a0"), "b.txt": _file("b0")}},
        {"mark": 2, "files": {"a.txt": _file("A1")}},
        {"mark": 3, "files": {"b.txt": _file("B1")}},
        {"mark": 4, "files": {"a.txt": _file("A2")}},
        {"mark": 5, "files": {"a.txt": _file("A1")}},
        {"mark": 6, "files": {"c.txt": _file("other")}},
    ])


def test_explaining_card_answers_equal_the_per_commit_walk(tmp_path, git_calls):
    git_dir, oid = _two_path_history(tmp_path)
    partial = _card("T-PART", oid[1], {"a.txt": _sha("A1"), "b.txt": _sha("never")})
    first = _card("T-FIRST", oid[1], {"a.txt": _sha("A1"), "b.txt": _sha("B1")})
    cards = (partial, first)

    holders = [
        _reference(git_dir, card.base_oid, card.promoted_paths, card.changed_path_hashes)[0]
        for card in cards
    ]
    for mark in range(2, 7):
        for path in ("a.txt", "b.txt"):
            expected = None
            for card, holder in zip(cards, holders, strict=True):
                if path in card.promoted_paths and holder == oid[mark]:
                    expected = card
                    break
            catalog = sdlc_attribution.AcceptedCatalog(git_dir, cards)
            assert catalog.explaining_card(path, oid[mark], exclude=NONE_KEY) == expected

    # The true first holder is returned; the same bytes later on are not the first.
    git_calls.clear()
    catalog = sdlc_attribution.AcceptedCatalog(git_dir, cards)
    assert catalog.explaining_card("a.txt", oid[3], exclude=NONE_KEY) is first
    assert _walks(git_calls) == 1  # only the card carrying every hash walked
    assert catalog.explaining_card("a.txt", oid[5], exclude=NONE_KEY) is None


def test_a_card_differing_at_another_promoted_path_starts_no_walk(tmp_path, git_calls):
    git_dir, oid = _two_path_history(tmp_path)
    partial = _card("T-PART", oid[1], {"a.txt": _sha("A1"), "b.txt": _sha("never")})
    git_calls.clear()
    catalog = sdlc_attribution.AcceptedCatalog(git_dir, (partial,))
    assert catalog.explaining_card("a.txt", oid[3], exclude=NONE_KEY) is None
    assert _walks(git_calls) == 0
    assert not any(args[:2] == ("cat-file", "--batch-check") for args in git_calls)


def test_a_stopped_walk_is_not_memoized_as_the_full_result(tmp_path):
    git_dir, oid = _two_path_history(tmp_path)
    card = _card("T-FIRST", oid[1], {"a.txt": _sha("A1"), "b.txt": _sha("B1")})
    catalog = sdlc_attribution.AcceptedCatalog(git_dir, (card,))
    assert catalog.holding_commit(card, stop_at=oid[2]) == (None, sdlc_attribution.HASH_MISMATCH)
    assert catalog.holding_commit(card) == (oid[3], "")  # the full walk still finds it
    assert catalog.holding_commit(card, stop_at=oid[2]) == (oid[3], "")  # memoized once found


def test_walk_cost_per_card_is_bounded_on_a_long_history(tmp_path, git_calls):
    commits = [{"mark": 1, "files": {"a.txt": _file("a0")}}]
    for mark in range(2, 61):
        files = {"a.txt": _file("target" if mark == 40 else f"a{mark}")}
        if 20 <= mark <= 24:
            files[f"b{mark - 20}.txt"] = _file("b")
        commits.append({"mark": mark, "files": files})
    git_dir, oid = _build(tmp_path, commits)
    cards = [
        _card(f"T-{index}", oid[1], {"a.txt": _sha("target"), f"b{index}.txt": _sha("b")})
        for index in range(5)
    ]
    # One card: the reference starts git per commit and path, and five of them on a
    # longer history ran past the per-test limit on a loaded disk.
    card = cards[0]
    assert _reference(git_dir, card.base_oid, card.promoted_paths, card.changed_path_hashes) == (
        oid[40], "",
    )
    git_calls.clear()
    for card in cards:
        before = len(git_calls)
        catalog = sdlc_attribution.AcceptedCatalog(git_dir, (card,))
        assert catalog.explaining_card("a.txt", oid[40], exclude=NONE_KEY) is card
        assert len(git_calls) - before <= 12  # a small constant, not 40 commits x paths x 2
    assert sum(1 for args in git_calls if args[:2] == ("cat-file", "--batch-check")) == len(cards)


# --------------------------------------------------------------------------
# first_holding_commit: batched lookups answer like the per-lookup walk
# --------------------------------------------------------------------------

SPACED = "dir/sp ace.txt"
UNICODE = "ünï/文件.txt"


def _tricky_history(tmp_path):
    return _build(tmp_path, [
        {"mark": 1, "files": {
            "link": _file("old"), SPACED: _file("x0"), UNICODE: _file("y0"),
            "tool.sh": _file("t", "100755"),
        }},
        {"mark": 2, "files": {
            "link": _file("target", "120000"), SPACED: _file("X"), UNICODE: _file("Y"),
        }},
        {"mark": 3, "ref": "refs/heads/side", "from": 1, "files": {"side.txt": _file("s")}},
        {"mark": 4, "merge": [3], "files": {"merge.txt": _file("m")}},
        {"mark": 5, "files": {"link": _file("other")}},
        {"mark": 6, "files": {"link": _file("target", "100755")}},
        {"mark": 7, "files": {"later.txt": _file("l")}},
    ])


@pytest.mark.parametrize("link_text", ["target", "absent-everywhere"])
def test_batched_walk_equals_the_per_lookup_walk(tmp_path, git_calls, link_text):
    git_dir, oid = _tricky_history(tmp_path)
    paths = ("link", SPACED, UNICODE)
    hashes = {"link": _sha(link_text), SPACED: _sha("X"), UNICODE: _sha("Y")}
    expected = _reference(git_dir, oid[1], paths, hashes)
    git_calls.clear()
    assert sdlc_attribution.first_holding_commit(git_dir, oid[1], paths, hashes) == expected
    if link_text == "target":
        # The symlink at commit 2 matches by bytes but is refused by the mode check.
        assert expected == (oid[6], "")
    assert sum(1 for args in git_calls if args[:2] == ("cat-file", "--batch-check")) == 1


def test_an_unusable_batch_falls_back_to_the_per_lookup_form(tmp_path, monkeypatch):
    git_dir, oid = _tricky_history(tmp_path)
    paths = ("link", SPACED, UNICODE)
    hashes = {"link": _sha("target"), SPACED: _sha("X"), UNICODE: _sha("Y")}
    expected = _reference(git_dir, oid[1], paths, hashes)
    real = sdlc_attribution.git_run

    def refusing(git_dir_, *args, **kwargs):
        if "--batch-check" in args:
            return 1, b""
        return real(git_dir_, *args, **kwargs)

    monkeypatch.setattr(sdlc_attribution, "git_run", refusing)
    assert sdlc_attribution.first_holding_commit(git_dir, oid[1], paths, hashes) == expected
    # A path with a newline is never batched; it answers as the per-lookup form does.
    assert sdlc_attribution.first_holding_commit(
        git_dir, oid[1], ("a\nb",), {"a\nb": _sha("x")},
    ) == (None, sdlc_attribution.HASH_MISMATCH)


# --------------------------------------------------------------------------
# deadline and stop_at
# --------------------------------------------------------------------------

def _linear(tmp_path, length: int = 30, revert_at: int | None = None):
    commits = [{"mark": 1, "files": {"a.txt": _file("a1")}}]
    for mark in range(2, length + 1):
        text = "same" if mark in (20, revert_at) else f"a{mark}"
        commits.append({"mark": mark, "files": {"a.txt": _file(text)}})
    return _build(tmp_path, commits)


def test_stop_at_ends_the_walk_and_never_records_past_what_it_examined(tmp_path):
    git_dir, oid = _linear(tmp_path, revert_at=25)
    hashes = {"a.txt": _sha("same")}
    walked: list[str] = []

    def run(stop_at):
        walked.clear()
        return sdlc_attribution.first_holding_commit(
            git_dir, oid[1], ("a.txt",), hashes, on_walked=walked.append, stop_at=stop_at,
        )

    assert run(oid[10]) == (None, sdlc_attribution.HASH_MISMATCH)
    assert walked == [oid[10]]
    assert run(oid[20]) == (oid[20], "") and walked == []
    assert run(oid[25]) == (oid[20], "")  # the true first holder, not the stop commit
    assert run(None) == (oid[20], "")
    assert run("f" * 40) == (oid[20], "")  # outside the descendant list: as today
    # An earlier walk already passed the stop commit: nothing is examined or recorded.
    walked.clear()
    assert sdlc_attribution.first_holding_commit(
        git_dir, oid[1], ("a.txt",), hashes,
        resume_after=oid[15], stop_at=oid[10], on_walked=walked.append,
    ) == (None, sdlc_attribution.HASH_MISMATCH)
    assert walked == []


def test_deadline_between_chunks_raises_and_reports_the_last_examined_commit(
    tmp_path, monkeypatch,
):
    git_dir, oid = _linear(tmp_path, length=121)
    now = [0.0]
    monkeypatch.setattr(
        sdlc_attribution, "time",
        SimpleNamespace(monotonic=lambda: now[0], time=lambda: 0.0, sleep=lambda _s: None),
    )
    monkeypatch.setattr(sdlc_attribution, "BATCH_CHECK_MAX_LINES", 50)
    descendants = sdlc_attribution.descendant_commits(git_dir, oid[1])
    assert descendants is not None
    walked: list[str] = []
    chunks: list[int] = []

    def seam(commits, paths):
        chunks.append(len(commits))
        now[0] = 500.0  # the first chunk ran past the deadline
        return sdlc_attribution.batch_path_digests(git_dir, commits, paths, {})

    with pytest.raises(sdlc_attribution.BudgetExceeded):
        sdlc_attribution.first_holding_commit(
            git_dir, oid[1], ("a.txt",), {"a.txt": _sha("nothing")},
            deadline=100.0, on_walked=walked.append, batch_digests=seam,
        )
    assert chunks == [50]
    assert walked == [descendants[49]]


# --------------------------------------------------------------------------
# sdlc_sync: a pass-budget NeedFix backs off and the ids behind it are tried
# --------------------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    now = [2_000_000.0]
    monkeypatch.setattr(sdlc_sync, "_now", lambda: now[0])
    monkeypatch.setattr(sdlc_sync.sdlc_control_bands, "evaluate", lambda root, rid: {})
    monkeypatch.setattr(sdlc_sync.sdlc_control_bands, "file_breaches", lambda root, rid, r: [])
    return now


def test_budget_exhausted_needfix_backs_off_and_does_not_block_the_rest(
    repo, clock, monkeypatch,
):
    first, second, third = "NF-2026-09301", "NF-2026-09302", "NF-2026-09303"
    tried: list[str] = []
    exhaust = [True]

    def attribute(root, repository_id, needfix_id, *, catalog, deadline=None):
        tried.append(needfix_id)
        if needfix_id == first and exhaust[0]:
            raise sdlc_attribution.BudgetExceeded(needfix_id)
        return SimpleNamespace(attributed=True, reason="")

    monkeypatch.setattr(
        sdlc_sync.sdlc_attribution, "load_accepted_catalog",
        lambda root, repository_id, *, deadline=None: object(),
    )
    monkeypatch.setattr(sdlc_sync.sdlc_attribution, "attribute_needfix", attribute)
    sdlc_sync._write_state(repo.state, pending_add={first, second, third})
    interval = sdlc_sync._attribution_base_interval()
    reason = sdlc_sync.PASS_BUDGET_EXHAUSTED

    def run():
        result = sdlc_sync.sync_once(repo.root, repo.repo_id)
        return result, result["parts"]["attribution"]

    result, summary = run()
    assert tried == [first, second, third]  # the ids behind it were still tried
    assert summary == {
        "state": "deferred", "reason": reason, "remaining": 1,
        "attributed": {second: "attributed", third: "attributed"},
    }
    assert MARKER not in result["failures"]
    assert sdlc_sync._read_pending(repo.state) == {first}
    assert sdlc_sync._read_attribution_backoff(repo.state) == {
        first: (1, reason, clock[0] + interval),
    }

    # The very next scan does not attempt it again.
    tried.clear()
    assert run()[1]["state"] == "backoff" and tried == []

    # After its delay it is attempted; exhausting again doubles the delay.
    clock[0] += interval
    assert run()[1]["state"] == "deferred" and tried == [first]
    assert sdlc_sync._read_attribution_backoff(repo.state) == {
        first: (2, reason, clock[0] + 2 * interval),
    }
    assert sdlc_sync._read_pending(repo.state) == {first}

    # Still pending until attributed, then it is done.
    exhaust[0] = False
    clock[0] += 2 * interval
    assert run()[1] == {"state": "ok", "attributed": {first: "attributed"}}
    assert sdlc_sync._read_pending(repo.state) == set()
    assert sdlc_sync._read_attribution_backoff(repo.state) == {}
