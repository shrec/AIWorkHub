"""NF-2026-02463: a ``Resolves:`` trailer older than a NeedFix row must not close it.

The NeedFix store was reset once, so ids are reused while git history still
holds ``Resolves: NF-...`` trailers that closed different rows under the same
ids. A trailer resolves a row only when the commit's committer time is at or
after the row's ``created_at``; an older trailer leaves the row unchanged and
is named ``trailer_predates_row`` in the row's events.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from aiworkhub import needfix_ingest, needfix_store


@pytest.fixture
def git_repo():
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td)
        assert needfix_store.initialize_repository(repo)["initialized"] is True
        try:
            _git(repo, "init", "-q")
        except subprocess.CalledProcessError as exc:
            pytest.skip(f"git init unavailable (rc={exc.returncode})")
        yield repo


def _git(repo: Path, *args: str, committer_epoch: int | None = None) -> str:
    env = dict(os.environ)
    if committer_epoch is not None:
        env["GIT_COMMITTER_DATE"] = f"{committer_epoch} +0000"
        env["GIT_AUTHOR_DATE"] = f"{committer_epoch} +0000"
    result = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(repo), *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout.strip()


def _commit(repo: Path, filename: str, message: str, committer_epoch: int) -> str:
    (repo / filename).write_text(message, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-q", "-m", message, committer_epoch=committer_epoch)
    return _git(repo, "rev-parse", "HEAD")


def _accepted(repo: Path, title: str) -> str:
    rec = needfix_store.capture_proposal(repo, title=title, description=title)
    needfix_store.triage_needfix(repo, rec["id"])
    return needfix_store.accept_needfix(repo, rec["id"])["id"]


def _events(repo: Path, nfid: str, name: str) -> list[dict]:
    return [e for e in needfix_store.list_events(repo, nfid) if e["event"] == name]


def test_trailer_committed_before_the_row_leaves_it_open(git_repo: Path):
    nfid = _accepted(git_repo, "reused-id-old-trailer")
    sha = _commit(
        git_repo, "old.txt", f"Old fix\n\nResolves: {nfid}\n",
        committer_epoch=int(time.time()) - 3600,
    )

    needfix_ingest._reconcile_commit_trailers_on_read(git_repo)

    row = needfix_store.get_needfix(git_repo, nfid)
    assert row["status"] == "accepted"
    assert row["resolved_at"] is None
    assert f"git:{sha}" not in row["evidence_refs"]
    assert _events(git_repo, nfid, "commit_trailer_resolved") == []
    named = _events(git_repo, nfid, "trailer_predates_row")
    assert len(named) == 1
    assert named[0]["detail"]["commit"] == sha


def test_trailer_committed_after_the_row_resolves_it(git_repo: Path):
    nfid = _accepted(git_repo, "reused-id-new-trailer")
    sha = _commit(
        git_repo, "new.txt", f"New fix\n\nResolves: {nfid}\n",
        committer_epoch=int(time.time()) + 3600,
    )

    needfix_ingest._reconcile_commit_trailers_on_read(git_repo)

    row = needfix_store.get_needfix(git_repo, nfid)
    assert row["status"] == "resolved"
    assert f"git:{sha}" in row["evidence_refs"]
    assert _events(git_repo, nfid, "trailer_predates_row") == []


def test_old_and_new_trailers_for_the_same_id_resolve_from_the_new_one(git_repo: Path):
    nfid = _accepted(git_repo, "reused-id-both")
    now = int(time.time())
    _commit(git_repo, "old.txt", f"Old\n\nResolves: {nfid}\n", now - 3600)
    new_sha = _commit(git_repo, "new.txt", f"New\n\nResolves: {nfid}\n", now + 3600)

    needfix_ingest._reconcile_commit_trailers_on_read(git_repo)

    row = needfix_store.get_needfix(git_repo, nfid)
    assert row["status"] == "resolved"
    assert f"git:{new_sha}" in row["evidence_refs"]


def test_rescanning_the_old_trailer_does_not_duplicate_the_event(git_repo: Path):
    nfid = _accepted(git_repo, "reused-id-rescan")
    sha = _commit(
        git_repo, "old.txt", f"Old\n\nResolves: {nfid}\n",
        committer_epoch=int(time.time()) - 3600,
    )

    needfix_ingest._reconcile_commit_trailers_on_read(git_repo)
    assert needfix_store.record_trailer_not_applied(
        git_repo, nfid, sha, int(time.time()) - 3600, "predates_row"
    ) is False

    assert len(_events(git_repo, nfid, "trailer_predates_row")) == 1


@pytest.mark.parametrize(
    ("created_at", "committed_ts", "expected"),
    [
        ("2026-01-01T00:00:10+00:00", 1767225610, "ok"),
        ("2026-01-01T00:00:10.900000+00:00", 1767225610, "ok"),
        ("2026-01-01T00:00:10+00:00", 1767225609, "predates_row"),
        ("2026-01-01T00:00:10+00:00", None, "time_unverified"),
        ("2026-01-01T00:00:10+00:00", "1767225610", "time_unverified"),
        ("2026-01-01T00:00:10+00:00", True, "time_unverified"),
        ("not-a-time", 1767225610, "time_unverified"),
        (None, 1767225610, "time_unverified"),
        ("2026-01-01T00:00:10", 1767225610, "time_unverified"),
    ],
)
def test_time_verdict_fails_closed(created_at, committed_ts, expected):
    assert needfix_store.trailer_time_verdict(created_at, committed_ts) == expected


def test_unparseable_commit_time_does_not_resolve(git_repo: Path, monkeypatch):
    nfid = _accepted(git_repo, "reused-id-unparseable-time")
    _commit(
        git_repo, "fix.txt", f"Fix\n\nResolves: {nfid}\n",
        committer_epoch=int(time.time()) + 3600,
    )
    real_run = subprocess.run

    def garbled(args, *a, **kw):
        result = real_run(args, *a, **kw)
        if "log" in args and "--stdin" in args:
            result.stdout = result.stdout.replace("\x1f", "\x1fgarbled", 1)
        return result

    monkeypatch.setattr(needfix_ingest.subprocess, "run", garbled)

    needfix_ingest._reconcile_commit_trailers_on_read(git_repo)

    row = needfix_store.get_needfix(git_repo, nfid)
    assert row["status"] == "accepted"
    assert len(_events(git_repo, nfid, "trailer_time_unverified")) == 1
