"""NF-2026-03053: finalizing a leaked lease inside a guard must not deadlock."""

from __future__ import annotations

import threading
from pathlib import Path

from aiworkhub import db_writer


def test_leaked_lease_finalized_inside_the_guards_releases(tmp_path: Path) -> None:
    db = tmp_path / "task_queue.sqlite"
    released = threading.Event()

    def leak_then_finalize() -> None:
        lease = db_writer.write_lease(db)
        lease.__enter__()
        # What cyclic GC does to a leaked lease: close its generator on the
        # running thread, here one already inside both critical sections.
        with db_writer._HOLDS_GUARD, db_writer._STATS_GUARD:
            lease.gen.close()
        released.set()

    threading.Thread(target=leak_then_finalize, daemon=True).start()

    assert released.wait(20), "releasing the lease self-deadlocked on its own guard"
    # Scoped: a lease that another test of this process leaked is not this test's subject.
    assert db_writer.over_budget_write_lease_holder(tmp_path) is None
    with db_writer.write_lease(db, timeout_s=5) as receipt:
        assert receipt["reentrant"] is False
