"""NF-2026-03021: a restart of a deterministic refusal replays it while its inputs hold.

A manager polling ``restart_accept_job_id`` started the refused job again on
every call, so a ``parent_changed_since_launch`` refusal cost the whole accept
phase each time and the reply no longer said why. Now the stored refusal is
handed back, writing nothing, while the candidate bytes and the canonical bytes
of its conflicting paths are the ones it names; a restart that runs names the
refusal it set aside, and why it was not replayed.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_job
from aiworkhub import host_validation_stage as hvs
from aiworkhub import promotion_conflict_detail as pcd
from test_accept_job_detached_nf02739 import (  # noqa: F401
    JOIN_SECONDS,
    REQUEST_ID,
    TASK_ID,
    _Accept,
    _card_seams,
    _Manager,
    _never_started,
    threads,
    wakes,
)
from test_accept_job_restart_by_id_nf02827 import (  # noqa: F401
    ACCEPTED,
    _directory,
    _restart,
    _Runs,
    _start,
    _tree,
    runs,
)

CANONICAL = b"canonical bytes\n"
CANDIDATE = b"candidate bytes\n"
BASELINE = b"baseline bytes\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _conflict_outcome(relative: str) -> dict[str, Any]:
    """The refusal the accept stores, built by the owner of its format."""
    error = f"parent_changed_since_launch:{relative}" + pcd.conflict_detail(
        _sha(BASELINE), _sha(CANONICAL), _sha(CANDIDATE)
    )
    reply = pcd.promotion_conflict_reply(error)
    assert reply is not None
    return {"ok": False, **reply, "request_id": REQUEST_ID, "task_id": TASK_ID}


def _scene(tmp_path, runs, threads, monkeypatch, outcome):  # noqa: F811
    """A finished job whose stored refusal is ``outcome``; ``a.py`` exists on both sides."""
    canonical, candidate = tmp_path / "canon", tmp_path / "cand"
    for root, data in ((canonical, CANONICAL), (candidate, CANDIDATE)):
        root.mkdir()
        (root / "a.py").write_bytes(data)
    workspace = SimpleNamespace(repo=canonical, path=candidate)
    monkeypatch.setattr(accept_job, "_replay_workspace", lambda *_args: workspace)
    runs.accept = _Accept(outcome)
    assert _start()["state"] == "validating"
    threads[0].join(JOIN_SECONDS)
    directory = _directory(tmp_path)
    assert (directory / hvs.RESULT_FILE).exists()
    return SimpleNamespace(
        canonical=canonical, candidate=candidate, directory=directory, outcome=outcome
    )


@pytest.fixture
def conflicted(tmp_path, runs, threads, wakes, monkeypatch):  # noqa: F811
    return _scene(tmp_path, runs, threads, monkeypatch, _conflict_outcome("a.py"))


def _rerun(runs, threads, reply, scene):  # noqa: F811
    """Assert the restart ran the accept again; return the superseded refusal it named."""
    assert reply["state"] == "validating"
    threads[1].join(JOIN_SECONDS)
    assert len(runs.calls) == 2
    archived = list(scene.directory.glob(accept_job.SUPERSEDED_RESULT_GLOB))
    assert [path.name for path in archived] == [reply["superseded_refusal"]["archived_as"]]
    return reply["superseded_refusal"]


def test_unchanged_inputs_replay_the_stored_refusal_without_running(
    tmp_path, conflicted, runs, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    before = _tree(tmp_path)

    first, second = _restart(), _restart()

    for reply in (first, second):
        assert reply["ok"] is False and reply["state"] == "done"
        assert reply["replayed"] is True and "superseded_refusal" not in reply
        assert reply["outcome"] == conflicted.outcome
        assert reply["hint"] == accept_job.REPLAY_HINT
    assert len(runs.calls) == 1
    assert _tree(tmp_path) == before
    assert (conflicted.directory / hvs.RESULT_FILE).exists()
    assert not list(conflicted.directory.glob(accept_job.SUPERSEDED_RESULT_GLOB))


def test_changed_canonical_bytes_rerun_and_name_the_superseded_refusal(
    conflicted, runs, threads  # noqa: F811
):
    (conflicted.canonical / "a.py").write_bytes(BASELINE)
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), conflicted)

    assert superseded["error"] == conflicted.outcome["error"][: accept_job.MAX_ERROR_CHARS]
    assert superseded["error_class"] == "promotion_conflict"
    assert superseded["replay_declined"] == "canonical_changed:a.py"


def test_changed_candidate_bytes_rerun_and_name_the_superseded_refusal(
    conflicted, runs, threads  # noqa: F811
):
    (conflicted.candidate / "a.py").write_bytes(CANDIDATE + b"more\n")
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), conflicted)

    assert superseded["replay_declined"] == "candidate_changed:a.py"


def test_a_removed_canonical_path_is_a_changed_input(conflicted, runs, threads):  # noqa: F811
    (conflicted.canonical / "a.py").unlink()
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), conflicted)

    assert superseded["replay_declined"] == "canonical_changed:a.py"


def test_an_unmapped_refusal_keeps_the_full_rerun(
    tmp_path, runs, threads, wakes, monkeypatch  # noqa: F811
):
    refused = {"ok": False, "error": "accept_blocked:reviewer"}
    scene = _scene(tmp_path, runs, threads, monkeypatch, refused)
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), scene)

    assert superseded["error"] == "accept_blocked:reviewer"
    assert superseded["replay_declined"] == accept_job.DECLINED_UNMAPPED


def test_an_unknown_candidate_fails_closed_to_the_rerun(
    conflicted, runs, threads, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(accept_job, "_replay_workspace", lambda *_args: None)
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), conflicted)

    assert superseded["replay_declined"] == accept_job.DECLINED_CANDIDATE_UNKNOWN


@pytest.mark.parametrize("relative", ["../escape.py", "/abs.py", "C:/abs.py", "a/../../b.py"])
def test_a_stored_path_that_leaves_its_root_is_never_hashed(
    tmp_path, runs, threads, wakes, monkeypatch, relative  # noqa: F811
):
    outcome = _conflict_outcome(relative)
    assert pcd.conflict_entries([outcome["error"]])["promotion_conflicts"][0]["path"] == relative
    scene = _scene(tmp_path, runs, threads, monkeypatch, outcome)
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), scene)

    assert superseded["replay_declined"] == f"{accept_job.DECLINED_PATH_UNSAFE}:{relative}"


def test_a_truncated_stored_error_is_not_mapped(
    tmp_path, runs, threads, wakes, monkeypatch  # noqa: F811
):
    outcome = _conflict_outcome("a.py")
    outcome["error"] = outcome["error"][:-10]
    scene = _scene(tmp_path, runs, threads, monkeypatch, outcome)
    runs.accept = _Accept(ACCEPTED)

    superseded = _rerun(runs, threads, _restart(), scene)

    assert superseded["replay_declined"] == accept_job.DECLINED_UNMAPPED


def test_a_job_without_a_stored_result_is_restarted_as_before(
    conflicted, runs, threads  # noqa: F811
):
    (conflicted.directory / hvs.RESULT_FILE).unlink()
    runs.accept = _Accept(ACCEPTED)

    reply = _restart()

    assert reply["ok"] is True and reply["state"] == "validating"
    assert "superseded_refusal" not in reply and "replayed" not in reply
    threads[1].join(JOIN_SECONDS)
    assert len(runs.calls) == 2


def test_the_replayable_prefixes_are_a_subset_of_the_owners_pre_write_prefixes():
    assert set(accept_job.REPLAYABLE_REFUSAL_PREFIXES) <= set(pcd.PRE_WRITE_CONFLICT_PREFIXES)


def test_the_candidate_root_is_unknown_for_a_card_without_workspace_evidence():
    assert accept_job._replay_workspace(_Manager(), REQUEST_ID, TASK_ID) is None
