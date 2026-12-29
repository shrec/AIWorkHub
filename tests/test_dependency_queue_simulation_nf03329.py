"""NF-2026-03329: a seeded queue simulation over the real dependency autolaunch.

Each seed resets one temporary task store and runs a random sequence of create,
launch, finish, accept, rework, transient-refusal, holds-lapse and restart
events.  Every reconcile step goes through the REAL ``reconcile``,
``reconcile_after_accept``, ``reconcile_startup`` and
``add_launch_serialization``.  Only the launcher is a stand-in: it claims the
row compare-and-set (pending/unclaimed -> processing/claimed) and answers an
overlap with ``add_launch_serialization`` the way ``launch_phase_timing``
does (``serialized_behind`` when edges were added, a cycle refusal when every
edge would close one).

Invariants:

(a) after the drain every card is finished and no pending card has all its
    dependencies accepted (a launch the queue should have made is missing);
(b) no card is started while it is already running;
(c) the depends_on graph, serialization edges included, has no cycle;
(d) two waiting cards that want the same file are started oldest-first, where
    "oldest" is creation time, as the documented rule NF-2026-03277 states:
    ``reconcile`` walks children by created_at (task_id as tie-break), so a
    younger card with an earlier name never takes shared files from an older
    waiting one.  The task wording "not started before the older one more than
    once" would tolerate one inversion per pair; that cannot be enforced, because
    every card starts once and a single inversion would stay invisible.  So zero
    inversions are tolerated.  Only an older card that could launch right now
    counts: authored dependencies accepted, serialization blockers no longer
    writing (the rule reconcile applies in its ``waiting`` list), no backoff hold,
    and no running card on its files.  A card "began waiting" at the event where
    it first waited; that only decides which cards are waiting, not the order.
    Checked at launch time.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import random
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dependency_autolaunch, task_store  # noqa: E402

# The store helpers and constants are imported from the NF-2026-03277 module,
# not copied (single_definition).  Pytest puts tests/ on sys.path for it.
import test_dependent_order_and_waiting_nf03277 as store_helpers  # noqa: E402
from test_dependent_order_and_waiting_nf03277 import (  # noqa: E402
    LOCKED,
    OLD,
    RUNNER,
    TOPIC,
    _db,
    _insert_card,
)

# About 0.4 s a seed.  Every third seed breaks under the NF-2026-03277 order
# regression, so 40 catch it; 200 were run once when this module was written.
SEED_COUNT = 40
FILES = ("src/alpha.py", "src/beta.py", "src/gamma.py")
RUNNING = ("processing", "review")
EVENT_WEIGHTS = {
    "create": 3,
    "launch": 3,
    "finish": 2,
    "accept": 3,
    "rework": 1,
    "refuse": 1,
    "lapse": 1,
    "restart": 1,
}
# Tables a seed starts from empty.  The store itself is created once per module.
RESET_TABLES = (
    "tasks",
    "task_events",
    "dependency_autolaunch_holds",
    "dependency_autolaunch_manager_holds",
)


def _reset(db: Path) -> None:
    conn = sqlite3.connect(db)
    try:
        for table in RESET_TABLES:
            try:
                conn.execute(f"DELETE FROM {table}")
            except sqlite3.OperationalError:
                pass  # reconcile creates the holds tables on its first pass
        conn.commit()
    finally:
        conn.close()


def _rows(conn: sqlite3.Connection) -> dict[str, dependency_autolaunch._TaskRow]:
    found = conn.execute(
        "SELECT task_id, status, worker_status, card_json, created_at, updated_at "
        "FROM tasks WHERE COALESCE(archived_at, '') = ''"
    ).fetchall()
    rows: dict[str, dependency_autolaunch._TaskRow] = {}
    for item in found:
        try:
            card = json.loads(item["card_json"] or "{}")
        except (TypeError, ValueError):
            card = {}
        rows[str(item["task_id"])] = dependency_autolaunch._TaskRow(
            task_id=str(item["task_id"]),
            runner=RUNNER,
            topic=TOPIC,
            status=str(item["status"] or ""),
            worker_status=str(item["worker_status"] or ""),
            card=card if isinstance(card, dict) else {},
            updated_at=str(item["updated_at"] or ""),
            created_at=str(item["created_at"] or ""),
        )
    return rows


def _held_ids(conn: sqlite3.Connection) -> set[str]:
    try:
        return {str(r[0]) for r in conn.execute("SELECT task_id FROM dependency_autolaunch_holds")}
    except sqlite3.OperationalError:
        return set()


def _files(row: dependency_autolaunch._TaskRow) -> set[str]:
    value = row.card.get("allowed_writes")
    return {str(item) for item in value} if isinstance(value, list) else set()


def _state(row: dependency_autolaunch._TaskRow) -> str:
    return dependency_autolaunch._state(row)


def _deps_accepted(
    row: dependency_autolaunch._TaskRow,
    rows: dict[str, dependency_autolaunch._TaskRow],
    *,
    skip_serialized: bool,
) -> bool:
    serialized = (
        set(dependency_autolaunch._serialized_behind(row.card)) if skip_serialized else set()
    )
    for dep in dependency_autolaunch._depends_on(row.card):
        if dep in serialized:
            continue
        other = rows.get(dep)
        if other is None or _state(other) != "success":
            return False
    return True


def _find_cycle(rows: dict[str, dependency_autolaunch._TaskRow]) -> list[str] | None:
    graph = {
        tid: [dep for dep in dependency_autolaunch._depends_on(row.card) if dep in rows]
        for tid, row in rows.items()
    }
    colour: dict[str, int] = {}  # 1 = on the current path, 2 = finished
    for start in sorted(graph):
        if start in colour:
            continue
        colour[start] = 1
        path = [start]
        stack = [iter(graph[start])]
        while stack:
            nxt = next(stack[-1], None)
            if nxt is None:
                colour[path.pop()] = 2
                stack.pop()
                continue
            if colour.get(nxt) == 1:
                return path[path.index(nxt):] + [nxt]
            if nxt not in colour:
                colour[nxt] = 1
                path.append(nxt)
                stack.append(iter(graph[nxt]))
    return None


class _Simulation:
    def __init__(self, seed: int, repo: Path, *, broken_claim: bool = False) -> None:
        self.seed = seed
        self.repo = repo
        # One connection for the whole seed.  It holds no transaction between
        # statements, so the owner's BEGIN IMMEDIATE is never blocked by it.
        self.conn = sqlite3.connect(_db(repo))
        self.conn.row_factory = sqlite3.Row
        self.rng = random.Random(seed)
        self.broken_claim = broken_claim
        self.events: list[str] = []
        self.violations: list[str] = []
        self.calls: Counter[str] = Counter()
        self.event_no = 0
        # task_id -> (event number it began waiting in, creation index)
        self.waiting_since: dict[str, tuple[int, int]] = {}
        self.refuse_next = False
        self.created: list[str] = []

    def close(self) -> None:
        self.conn.close()

    def _rows(self) -> dict[str, dependency_autolaunch._TaskRow]:
        return _rows(self.conn)

    # -- bookkeeping -----------------------------------------------------

    def _log(self, text: str) -> None:
        self.events.append(f"{len(self.events) + 1:03d} {text}")

    def _mark_waiting(self, task_id: str) -> None:
        if task_id in self.created and task_id not in self.waiting_since:
            self.waiting_since[task_id] = (self.event_no, self.created.index(task_id))

    def _note_outcome(self, outcome: dict[str, Any]) -> None:
        for entry in outcome.get("delayed") or []:
            if entry.get("reason") == "waiting_dependencies":
                self._mark_waiting(str(entry["task_id"]))

    @staticmethod
    def _summary(outcome: dict[str, Any]) -> str:
        launched = [str(e["task_id"]) for e in outcome.get("launched") or []]
        delayed = [(str(e["task_id"]), str(e.get("reason"))) for e in outcome.get("delayed") or []]
        skipped = [(str(e["task_id"]), str(e.get("reason"))) for e in outcome.get("skipped") or []]
        return f"launched={launched} delayed={delayed} skipped={skipped}"

    def _set_row(self, task_id: str, status: str, worker: str) -> None:
        self.conn.execute(
            "UPDATE tasks SET status=?, worker_status=? WHERE task_id=?",
            (status, worker, task_id),
        )
        self.conn.commit()

    def _claim(self, task_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE tasks SET status='processing', worker_status='claimed', updated_at=? "
            "WHERE task_id=? AND status='pending' AND COALESCE(worker_status, '') IN ('', 'unclaimed')",
            (datetime.now(timezone.utc).isoformat(), task_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    # -- the launcher stand-in ---------------------------------------------

    def _overlapping_writers(self, task_id: str, rows: dict[str, dependency_autolaunch._TaskRow]) -> list[str]:
        mine = _files(rows[task_id])
        return [
            other
            for other in sorted(rows)
            if other != task_id and _state(rows[other]) in RUNNING and mine & _files(rows[other])
        ]

    def _reconcile_waits(self, row: dependency_autolaunch._TaskRow, rows: dict[str, dependency_autolaunch._TaskRow]) -> bool:
        """Whether reconcile's own ``waiting`` rule (dependency_autolaunch.py, NF-2026-03033)
        keeps this card waiting: an authored dependency must be accepted; a
        serialization blocker only has to stop writing (``_dependency_met``)."""
        serialized = dependency_autolaunch._serialized_behind(row.card)
        for dep in dependency_autolaunch._depends_on(row.card):
            if dep in serialized:
                if not dependency_autolaunch._dependency_met(dep, rows.get(dep), serialized):
                    return True
            elif rows.get(dep) is None or _state(rows[dep]) != "success":
                return True
        return False

    def _inversions(self, task_id: str, rows: dict[str, dependency_autolaunch._TaskRow]) -> list[str]:
        """Older waiting cards that could launch now and share a file with ``task_id``."""
        if task_id not in self.waiting_since:
            return []
        mine = _files(rows[task_id])
        held = _held_ids(self.conn)
        found: list[str] = []
        for other in sorted(rows):
            row = rows[other]
            if other == task_id or other not in self.waiting_since:
                continue
            # Oldest by creation (NF-2026-03277), not by when each began waiting.
            if self.created.index(other) >= self.created.index(task_id):
                continue
            if not mine & _files(row) or _state(row) != "pending" or other in held:
                continue
            if self._reconcile_waits(row, rows):
                continue
            if self._overlapping_writers(other, rows):
                continue
            found.append(other)
        return found

    def _start(self, task_id: str, *, reconcile_path: bool) -> dict[str, Any]:
        rows = self._rows()
        row = rows.get(task_id)
        if row is None:
            return {"ok": False, "stderr": "card_missing"}
        state = _state(row)
        if state != "pending":
            if state in RUNNING:
                self.violations.append(f"(b) {task_id} started while {state}")
            return {"ok": False, "stderr": f"not_pending:{state}"}
        if reconcile_path and self.refuse_next:
            self.refuse_next = False
            self.calls["refusal"] += 1
            return {"ok": False, "stderr": LOCKED}
        blockers = self._overlapping_writers(task_id, rows)
        if blockers:
            self.calls["add_launch_serialization"] += 1
            outcome = dependency_autolaunch.add_launch_serialization(self.repo, task_id, blockers)
            if not outcome.get("ok"):
                return {"ok": False, "stderr": f"serialization_unrecorded:{outcome.get('reason')}"}
            if outcome.get("added"):
                self.calls["serialized_answer"] += 1
                self._mark_waiting(task_id)
                added = [str(item) for item in outcome["added"]]
                return {
                    "ok": False,
                    "blocked_reason": "serialized_behind:" + ",".join(added),
                    "serialized_behind": added,
                }
            if outcome.get("cyclic"):
                return {
                    "ok": False,
                    "blocked_reason": "serialization_cycle:" + ",".join(outcome["cyclic"]),
                }
        if self.broken_claim:
            # Deliberately broken launcher: reports a start and claims nothing.
            return {"ok": True, "process_started": True}
        older = self._inversions(task_id, rows)
        if not self._claim(task_id):
            return {"ok": False, "stderr": "claim_lost"}
        if older:
            detail = "; ".join(
                f"{other}: state={_state(rows[other])} deps={dependency_autolaunch._depends_on(rows[other].card)} "
                f"serialized={dependency_autolaunch._serialized_behind(rows[other].card)} "
                f"files={sorted(_files(rows[other]))} overlapping_writers={self._overlapping_writers(other, rows)}"
                for other in older
            )
            self.violations.append(
                f"(d) {task_id} (waiting since event {self.waiting_since[task_id][0]}) was started "
                f"while older waiting {older} could launch and share its files [{detail}]"
            )
        self.waiting_since.pop(task_id, None)
        return {"ok": True, "process_started": True}

    def _launch_reconcile(self, task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        return dict(self._start(task_id, reconcile_path=True))

    # -- invariants ---------------------------------------------------------

    def _check_after_event(self) -> None:
        if self.violations:
            raise AssertionError("; ".join(self.violations))
        cycle = _find_cycle(self._rows())
        if cycle:
            raise AssertionError(f"(c) depends_on cycle {' -> '.join(cycle)}")

    def _check_final(self) -> None:
        rows = self._rows()
        for task_id in sorted(rows):
            row = rows[task_id]
            if _state(row) == "pending" and _deps_accepted(row, rows, skip_serialized=False):
                raise AssertionError(f"(a) {task_id} is pending although its dependencies are accepted")
        unfinished = [tid for tid in self.created if _state(rows[tid]) != "success"]
        if unfinished:
            raise AssertionError(f"(a) cards never finished after the drain: {unfinished}")

    # -- events -------------------------------------------------------------

    def _applicable(self, total: int, rows: dict[str, dependency_autolaunch._TaskRow]) -> list[str]:
        kinds: list[str] = []
        if len(self.created) < total:
            kinds.append("create")
        if self._launchable(rows):
            kinds.append("launch")
        if any(_state(r) == "processing" for r in rows.values()):
            kinds.append("finish")
        if any(_state(r) in RUNNING for r in rows.values()):
            kinds.append("accept")
        if any(_state(r) == "review" for r in rows.values()):
            kinds.append("rework")
        kinds += ["refuse", "lapse", "restart"]
        return kinds

    def _launchable(self, rows: dict[str, dependency_autolaunch._TaskRow]) -> list[str]:
        return [
            tid
            for tid in sorted(rows)
            if _state(rows[tid]) == "pending"
            and rows[tid].worker_status.strip().lower() in dependency_autolaunch.ACTIVE_WORKER_STATUSES
            and _deps_accepted(rows[tid], rows, skip_serialized=False)
        ]

    def _running_ids(self, rows: dict[str, dependency_autolaunch._TaskRow], states: tuple[str, ...]) -> list[str]:
        return [tid for tid in sorted(rows) if _state(rows[tid]) in states]

    def _create(self) -> None:
        index = len(self.created)
        task_id = f"t{self.rng.randrange(1000):03d}-{index}"
        earlier = list(self.created)
        deps = self.rng.sample(earlier, self.rng.randint(0, min(2, len(earlier))))
        files = sorted(self.rng.sample(FILES, self.rng.randint(1, 2)))
        _insert_card(
            self.repo,
            task_id,
            created_at=f"2026-01-01T00:{index:02d}:00+00:00",
            depends_on=deps,
            allowed_writes=files,
        )
        self.created.append(task_id)
        self._log(f"create {task_id} depends_on={deps} files={files}")

    def _do_launch(self, rows: dict[str, dependency_autolaunch._TaskRow]) -> None:
        task_id = self.rng.choice(self._launchable(rows))
        result = self._start(task_id, reconcile_path=False)
        self._log(f"launch {task_id} -> {json.dumps(result, sort_keys=True)[:160]}")

    def _do_finish(self, rows: dict[str, dependency_autolaunch._TaskRow]) -> None:
        task_id = self.rng.choice(self._running_ids(rows, ("processing",)))
        self._set_row(task_id, "review", "review")
        self._log(f"finish {task_id} (review)")

    def _do_accept(self, rows: dict[str, dependency_autolaunch._TaskRow]) -> None:
        task_id = self.rng.choice(self._running_ids(rows, RUNNING))
        self._set_row(task_id, "finished", "done")
        self.calls["reconcile_after_accept"] += 1
        outcome = dependency_autolaunch.reconcile_after_accept(self.repo, task_id, self._launch_reconcile)
        self._note_outcome(outcome)
        self._log(f"accept {task_id}; reconcile_after_accept {self._summary(outcome)}")

    def _do_rework(self, rows: dict[str, dependency_autolaunch._TaskRow]) -> None:
        task_id = self.rng.choice(self._running_ids(rows, ("review",)))
        # reject-review's default disposition ("pending", core.py:5703): back to
        # pending, claim released, so the card is launchable again.
        self._set_row(task_id, "pending", "unclaimed")
        self.waiting_since.pop(task_id, None)
        self._log(f"rework {task_id} -> pending/unclaimed")

    def _do_refuse(self) -> None:
        self.refuse_next = True
        self._log("next reconcile launch refused transiently")

    def _do_lapse(self) -> None:
        self._lapse()
        self._log("holds lapsed (next_attempt_at in the past)")

    def _lapse(self) -> None:
        try:
            self.conn.execute("UPDATE dependency_autolaunch_holds SET next_attempt_at=?", (OLD,))
            self.conn.commit()
        except sqlite3.OperationalError:
            pass  # no reconcile has created the holds table yet

    def _do_restart(self) -> None:
        self.calls["reconcile_startup"] += 1
        outcome = dependency_autolaunch.reconcile_startup(self.repo, self._launch_reconcile)
        self._note_outcome(outcome)
        self._log(f"restart; reconcile_startup {self._summary(outcome)}")

    def _drain(self) -> None:
        bound = 3 * len(self.created) + 5
        self._log(f"drain (bound {bound} rounds)")
        for round_no in range(1, bound + 1):
            self.event_no += 1
            self._lapse()
            rows = self._rows()
            # Root cards carry no depends_on, so reconcile never starts them;
            # the manager's launch does.  Launch every still-pending root.
            for task_id in sorted(rows):
                row = rows[task_id]
                if _state(row) == "pending" and not dependency_autolaunch._depends_on(row.card):
                    self._start(task_id, reconcile_path=False)
            for task_id in self._running_ids(self._rows(), RUNNING):
                self._set_row(task_id, "finished", "done")
                self.calls["reconcile_after_accept"] += 1
                outcome = dependency_autolaunch.reconcile_after_accept(self.repo, task_id, self._launch_reconcile)
                self._note_outcome(outcome)
            self.calls["reconcile"] += 1
            outcome = dependency_autolaunch.reconcile(self.repo, trigger_task_id="drain", launch=self._launch_reconcile)
            self._note_outcome(outcome)
            self._log(f"drain round {round_no}: {self._summary(outcome)}")
            self._check_after_event()
            rows = self._rows()
            # Done only when nothing runs and no pending card is dependency-ready.
            # A ready card held by a transient refusal keeps the drain going, so
            # the next round lapses its hold and the queue must start it.
            ready = [
                tid for tid, r in rows.items()
                if _state(r) == "pending" and _deps_accepted(r, rows, skip_serialized=False)
            ]
            if not ready and not self._running_ids(rows, RUNNING):
                return
        raise AssertionError(f"drain did not settle within {bound} rounds")

    def run(self) -> None:
        total = self.rng.randint(4, 10)
        steps = self.rng.randint(10, 22)
        for _ in range(steps):
            self.event_no += 1
            rows = self._rows()
            kinds = self._applicable(total, rows)
            kind = self.rng.choices(kinds, weights=[EVENT_WEIGHTS[k] for k in kinds])[0]
            if kind == "create":
                self._create()
            elif kind in ("launch", "finish", "accept", "rework"):
                getattr(self, f"_do_{kind}")(rows)
            else:
                getattr(self, f"_do_{kind}")()
            self._check_after_event()
        while len(self.created) < total:
            self.event_no += 1
            self._create()
            self._check_after_event()
        self._drain()
        self._check_after_event()
        self._check_final()


@pytest.fixture(scope="module")
def store(tmp_path_factory) -> Path:
    """One temporary task store for the module; every seed resets its tables."""
    root = tmp_path_factory.mktemp("queue-simulation") / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    return root


@pytest.fixture(autouse=True)
def _quota_reroute_isolated(monkeypatch) -> None:
    # NF-2026-01674's quota-circuit reroute runs a route verdict for every
    # launchable card on every pass, which dominated a seed's cost on this
    # host.  The queue ordering under test does not depend on it, and its own
    # behaviour is covered by tests/test_quota_circuit_auto_reroute_nf01674.py.
    monkeypatch.setattr(
        dependency_autolaunch, "_quota_circuit_reroute", lambda root, child: {"action": "none"}
    )


@pytest.fixture(autouse=True)
def _store_path_verified_once(monkeypatch) -> None:
    # The helpers verify the whole store again for every card they insert, which
    # was half of a seed's time; the module's one store never changes.
    once = functools.lru_cache(maxsize=None)(_db)
    monkeypatch.setattr(store_helpers, "_db", once)
    monkeypatch.setattr(sys.modules[__name__], "_db", once)


def _run(seed: int, repo: Path, monkeypatch: pytest.MonkeyPatch, *, broken_claim: bool = False) -> _Simulation:
    _reset(_db(repo))
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo))
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    sim = _Simulation(seed, repo, broken_claim=broken_claim)
    try:
        sim.run()
    except Exception as exc:  # re-raised with the seed and the whole event list
        raise AssertionError(
            f"queue simulation failed: seed={seed}\n"
            "events:\n  " + "\n  ".join(sim.events)
            + f"\nfailure: {type(exc).__name__}: {exc}"
        ) from exc
    finally:
        sim.close()
    return sim


def test_seeded_queue_simulation_stays_green(store, monkeypatch):
    calls: Counter[str] = Counter()
    for seed in range(SEED_COUNT):
        calls.update(_run(seed, store, monkeypatch).calls)
    for name in ("reconcile", "reconcile_after_accept", "reconcile_startup", "add_launch_serialization"):
        assert calls[name] > 0, f"the simulation never called the real {name}: {dict(calls)}"
    assert calls["serialized_answer"] > 0, f"no serialized_behind answer was exercised: {dict(calls)}"
    assert calls["refusal"] > 0, f"no transient refusal was exercised: {dict(calls)}"


def test_broken_launch_order_goes_red(store, monkeypatch):
    original = dependency_autolaunch._read_rows

    def unordered(conn):
        # Launch order falls back to task_id, the NF-2026-03277 regression.
        return {tid: dataclasses.replace(row, created_at="") for tid, row in original(conn).items()}

    monkeypatch.setattr(dependency_autolaunch, "_read_rows", unordered)
    with pytest.raises(AssertionError) as info:
        for seed in range(SEED_COUNT):
            _run(seed, store, monkeypatch)
    message = str(info.value)
    assert "queue simulation failed: seed=" in message
    assert "events:" in message


def test_launcher_that_claims_nothing_goes_red(store, monkeypatch):
    with pytest.raises(AssertionError, match=r"queue simulation failed: seed=0"):
        _run(0, store, monkeypatch, broken_claim=True)
