"""NF-2026-02862: one poll that loses the write lease must not fail the wait."""

from __future__ import annotations

import pytest

from aiworkhub import db_writer
from aiworkhub import hub_resource_queue as hrq

CPU = hrq.CPU_HEAVY


def _always_alive(_pid: int) -> bool:
    return True


def _lease_timeout() -> db_writer.WriteLeaseTimeout:
    return db_writer.WriteLeaseTimeout("task_queue.sqlite", 30.0, 30.0)


@pytest.fixture()
def db(tmp_path):
    return tmp_path / "runtime" / "task_queue.sqlite"


def test_a_transient_lease_timeout_keeps_the_fifo_place(db, monkeypatch):
    # acquire() polls through _take_or_ahead (try_take delegates to it), so the
    # lease timeout is injected there, only on the first poll of the first waiter.
    real_enqueue, real_take_or_ahead = hrq.enqueue, hrq._take_or_ahead
    enqueued: list[int] = []
    polled: list[int] = []
    second: list[int] = []

    def recording_enqueue(*args, **kwargs):
        enqueued.append(real_enqueue(*args, **kwargs))
        return enqueued[-1]

    def flaky_take_or_ahead(db_path, entry_id, **kwargs):
        if entry_id == enqueued[0]:
            polled.append(entry_id)
            if len(polled) == 1:
                raise _lease_timeout()
        return real_take_or_ahead(db_path, entry_id, **kwargs)

    def second_waiter_arrives(_seconds: float) -> None:
        second.append(real_enqueue(db, CPU, "second"))
        assert hrq.try_take(db, second[-1], is_alive=_always_alive) is False

    monkeypatch.setattr(hrq, "enqueue", recording_enqueue)
    monkeypatch.setattr(hrq, "_take_or_ahead", flaky_take_or_ahead)
    lease = hrq.acquire(
        db,
        CPU,
        "first",
        max_wait_seconds=60,
        sleep=second_waiter_arrives,
        is_alive=_always_alive,
    )

    assert enqueued == [lease.entry_id]
    assert polled == [lease.entry_id, lease.entry_id]
    assert len(second) == 1 and second[0] > lease.entry_id
    view = hrq.status(db)["resources"][0]
    assert view["holder"]["entry_id"] == lease.entry_id
    assert [waiter["owner"] for waiter in view["waiters"]] == ["second"]
    assert hrq.try_take(db, second[0], is_alive=_always_alive) is False
    assert hrq.release(db, lease.entry_id) is True
    assert hrq.try_take(db, second[0], is_alive=_always_alive) is True


def test_a_permanent_lease_timeout_ends_at_the_wait_deadline(db, monkeypatch):
    now = [0.0]
    polls: list[float] = []

    def blocked_take_or_ahead(*_args, **_kwargs):
        polls.append(now[0])
        raise _lease_timeout()

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(hrq, "_take_or_ahead", blocked_take_or_ahead)
    with pytest.raises(hrq.ResourceWaitTimeout, match="resource_wait_timeout:cpu_heavy:2s"):
        hrq.acquire(
            db,
            CPU,
            "late",
            max_wait_seconds=2,
            poll_seconds=0.5,
            sleep=sleep,
            clock=lambda: now[0],
            is_alive=_always_alive,
        )

    assert polls == [0.0, 0.5, 1.0, 1.5, 2.0]
    view = hrq.status(db)["resources"][0]
    assert view["holder"] is None
    assert view["waiters"] == []


@pytest.mark.parametrize("original", [RuntimeError("boom"), KeyboardInterrupt("stop")])
def test_a_cleanup_lease_timeout_does_not_replace_the_original(db, monkeypatch, original):
    released: list[int] = []

    def failing_take_or_ahead(*_args, **_kwargs):
        raise original

    def blocked_release(_db_path, entry_id):
        released.append(entry_id)
        raise _lease_timeout()

    monkeypatch.setattr(hrq, "_take_or_ahead", failing_take_or_ahead)
    monkeypatch.setattr(hrq, "release", blocked_release)
    with pytest.raises(type(original)) as caught:
        hrq.acquire(db, CPU, "req", max_wait_seconds=1, is_alive=_always_alive)

    assert caught.value is original
    assert len(released) == 1
