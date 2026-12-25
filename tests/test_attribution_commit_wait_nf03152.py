"""NF-2026-03152: an origin search that ran before the accept commit existed is retried.

The accept commit appears seconds after the accept event, so the first
attribution answers ``fix_commit_not_found``. That answer goes through the
existing backoff (not a failure) for ``ATTRIBUTION_COMMIT_WAIT_ATTEMPTS``
attempts in total; a raised exception and every other reason keep their
behaviour. The walk runs over a real git repository and the real
``HoldingWalkStore``.
"""

from __future__ import annotations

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
from test_sdlc_attribution_pass_nf02068 import _commit, _git, _sha  # noqa: E402

from aiworkhub import sdlc_attribution, sdlc_sync  # noqa: E402

NF = "NF-2026-09152"
PATH = "src/pkg/fixed.py"
NOT_FOUND = sdlc_attribution.UNKNOWN_FIX_COMMIT_NOT_FOUND
MARKER = "sdlc_sync:attribution:failed"


@pytest.fixture
def clock(monkeypatch):
    now = [2_000_000.0]
    monkeypatch.setattr(sdlc_sync, "_now", lambda: now[0])
    monkeypatch.setattr(sdlc_sync.sdlc_control_bands, "evaluate", lambda root, rid: {})
    monkeypatch.setattr(sdlc_sync.sdlc_control_bands, "file_breaches", lambda root, rid, r: [])
    return now


def _git_repo(tmp_path):
    git_dir = tmp_path / "git"
    git_dir.mkdir()
    _git(git_dir, "init", "-q")
    _git(git_dir, "config", "user.email", "fixture@example.com")
    _git(git_dir, "config", "user.name", "Fixture")
    _git(git_dir, "config", "commit.gpgsign", "false")
    _git(git_dir, "config", "core.autocrlf", "false")
    base = _commit(git_dir, {PATH: "base\n"}, "base")
    _commit(git_dir, {PATH: "unrelated\n"}, "before the accept commit")
    card = sdlc_attribution.AcceptedCard(
        task_id="T-WAIT", request_id="r-wait", base_oid=base,
        promoted_paths=(PATH,), changed_path_hashes={PATH: _sha("fixed\n")},
        identity={"task_id": "T-WAIT"},
    )
    return git_dir, card


def _run(repo, clock_now=None):
    result = sdlc_sync.sync_once(repo.root, repo.repo_id)
    return result, result["parts"]["attribution"]


def _install(monkeypatch, outcomes, loads):
    def load_accepted_catalog(root, repository_id, *, deadline=None):
        loads.append(1)
        return outcomes["catalog"]()

    def attribute_needfix(root, repository_id, needfix_id, *, catalog, deadline=None):
        return outcomes["attribute"](needfix_id, catalog, deadline)

    monkeypatch.setattr(sdlc_sync.sdlc_attribution, "load_accepted_catalog", load_accepted_catalog)
    monkeypatch.setattr(sdlc_sync.sdlc_attribution, "attribute_needfix", attribute_needfix)


def test_commit_added_after_a_finished_walk_is_found_by_the_retry(
    repo, clock, monkeypatch, tmp_path
):
    git_dir, card = _git_repo(tmp_path)
    loads: list[int] = []

    def attribute(needfix_id, catalog, deadline):
        commit, _failure = catalog.holding_commit(card, deadline=deadline)
        if commit is None:
            return SimpleNamespace(attributed=False, reason=NOT_FOUND)
        return SimpleNamespace(attributed=True, reason="")

    _install(
        monkeypatch,
        {"catalog": lambda: sdlc_attribution.AcceptedCatalog(git_dir, [card]), "attribute": attribute},
        loads,
    )
    sdlc_sync._write_state(repo.state, pending_add={NF})
    interval = sdlc_sync._attribution_base_interval()

    result, first = _run(repo)
    assert first == {"state": "ok", "attributed": {}, "commit_pending": {NF: 1}}
    assert MARKER not in result["failures"] and "failed" not in first
    assert sdlc_sync._read_attribution_backoff(repo.state) == {NF: (1, NOT_FOUND, clock[0] + interval)}
    assert sdlc_sync._read_pending(repo.state) == {NF}
    walk = sdlc_sync.HoldingWalkStore(repo.state).read_walk((card.task_id, card.request_id, card.base_oid))
    assert walk is not None and walk[0] == sdlc_attribution.WALK_THROUGH

    # Before the retry time: backoff, and the catalog is not loaded again.
    clock[0] += interval - 1
    waiting = _run(repo)[1]
    assert waiting["state"] == "backoff" and waiting["waiting"] == 1
    assert loads == [1]

    # The accept commit now exists; the finished walk resumes and finds it.
    landed = _commit(git_dir, {PATH: "fixed\n"}, "accept commit")
    clock[0] += 1
    second = _run(repo)[1]
    assert second == {"state": "ok", "attributed": {NF: "attributed"}}
    assert sdlc_sync._read_pending(repo.state) == set()
    assert sdlc_sync._read_attribution_backoff(repo.state) == {}
    assert sdlc_sync.HoldingWalkStore(repo.state).read_walk(
        (card.task_id, card.request_id, card.base_oid)
    ) == (sdlc_attribution.WALK_FOUND, landed)


def test_attempts_are_bounded_and_the_last_reason_is_final(repo, clock, monkeypatch):
    loads: list[int] = []
    _install(
        monkeypatch,
        {
            "catalog": object,
            "attribute": lambda *_: SimpleNamespace(attributed=False, reason=NOT_FOUND),
        },
        loads,
    )
    sdlc_sync._write_state(repo.state, pending_add={NF})
    limit = sdlc_sync.ATTRIBUTION_COMMIT_WAIT_ATTEMPTS
    assert limit == 8
    for attempt in range(1, limit):
        result, summary = _run(repo)
        assert summary == {"state": "ok", "attributed": {}, "commit_pending": {NF: attempt}}
        assert MARKER not in result["failures"]
        assert sdlc_sync._read_pending(repo.state) == {NF}
        clock[0] += sdlc_sync.ATTRIBUTION_BACKOFF_MAX_SECONDS + 1
    result, last = _run(repo)
    assert last == {"state": "ok", "attributed": {NF: NOT_FOUND}}
    assert MARKER not in result["failures"]
    assert sdlc_sync._read_pending(repo.state) == set()
    assert sdlc_sync._read_attribution_backoff(repo.state) == {}
    assert len(loads) == limit


def test_exceptions_and_other_reasons_keep_their_behaviour(repo, clock, monkeypatch):
    raising, waiting, other = "NF-2026-09201", "NF-2026-09202", "NF-2026-09203"

    def attribute(needfix_id, catalog, deadline):
        if needfix_id == raising:
            raise RuntimeError("exploded")
        reason = NOT_FOUND if needfix_id == waiting else sdlc_attribution.UNKNOWN_NOT_CONVERTED
        return SimpleNamespace(attributed=False, reason=reason)

    _install(monkeypatch, {"catalog": object, "attribute": attribute}, [])
    sdlc_sync._write_state(repo.state, pending_add={raising, waiting, other})

    result, summary = _run(repo)
    assert summary["state"] == "partial"
    assert summary["failed"] == {raising: "RuntimeError: exploded"}
    assert summary["commit_pending"] == {waiting: 1}
    assert summary["attributed"] == {other: sdlc_attribution.UNKNOWN_NOT_CONVERTED}
    assert MARKER in result["failures"]
    assert sdlc_sync._read_pending(repo.state) == {raising, waiting}

    # A raised exception is retried with no attempt limit and never dropped.
    for _ in range(sdlc_sync.ATTRIBUTION_COMMIT_WAIT_ATTEMPTS + 2):
        clock[0] += sdlc_sync.ATTRIBUTION_BACKOFF_MAX_SECONDS + 1
        _run(repo)
    assert sdlc_sync._read_pending(repo.state) == {raising}
    assert sdlc_sync._read_attribution_backoff(repo.state)[raising][0] > 8
