"""NF-2026-02273: opt-in bounded live-heap census in doctor server_process.

NF-2026-01147: every census here runs in a fresh interpreter (``_in_child``). The census
starts with gc.collect() (doctor._heap_census), which in a long-lived xdist worker finalizes
whatever the tests before it leaked: test_census_never_includes_object_contents sat 11 min in
it in release 0.13.26 run 2, until faulthandler ended its worker. A child's heap holds only
what its own code made, so the module-namespace owner and content-marker checks run in the
child, on that child's own module globals, and the child prints what the census found as JSON
for the assertions here. Only the tests that never take a census run in this process.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import doctor

SRC = Path(__file__).resolve().parents[1] / "src"
FIVE_MB = 5 * 1024 * 1024
CONTENT_MARKER = "NF02273-CONTENT-MARKER-"
PAYLOAD_COUNT = 50
PAYLOAD_SIZE = 200 * 1024
# The constants above as each child's code sees them.
CHILD_CONSTANTS: dict[str, object] = {
    "FIVE_MB": FIVE_MB,
    "CONTENT_MARKER": CONTENT_MARKER,
    "PAYLOAD_COUNT": PAYLOAD_COUNT,
    "PAYLOAD_SIZE": PAYLOAD_SIZE,
}
# A census of a fresh interpreter's heap takes about a second; a child still running after
# this is ended and fails its test, long before the suite's per-test --timeout.
CHILD_TIMEOUT_SECONDS = 120.0
# What each child runs before its own code. A name that code assigns at its top level is a
# global of the child's __main__ module, whose namespace dict the census names as the owner.
CHILD_PRELUDE = """\
import json
import os
import sys

from aiworkhub import doctor


def census():
    reply = doctor.server_process(heap_census=True)
    found = reply["heap_census"]
    assert "error" not in found, found
    return found


def owned_here(entry):
    return entry["referrer"] == "module" and entry["referrer_name"] == __name__


def diagnosed(limit):
    doctor.task_db_holders = lambda: {}
    # NF-2026-03392: the health row reads the real transcript; a fixed row keeps the byte fits exact.
    doctor._context_graph_health_row = lambda: {"enabled": False}
    doctor.REPLY_MAX_BYTES = limit
    return doctor.diagnose({"probe": lambda: {"ok": True}}, heap_census=True)
"""


def _in_child(body: str) -> Any:
    """What ``body`` leaves in ``result``, run after CHILD_PRELUDE in a fresh interpreter.

    The child is this interpreter with src first on PYTHONPATH and CHILD_CONSTANTS as
    globals; it prints ``result`` as JSON on its last stdout line. Any failure in it, an
    assertion included, fails the calling test with the child's output.
    """

    code = "\n".join(
        [
            CHILD_PRELUDE,
            *(f"{name} = {value!r}" for name, value in CHILD_CONSTANTS.items()),
            textwrap.dedent(body),
            "print(json.dumps(result))",
        ]
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SRC), env.get("PYTHONPATH"))))
    env["PYTHONIOENCODING"] = "utf-8"
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SRC.parent,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=CHILD_TIMEOUT_SECONDS,
        check=False,
    )
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}"
    return json.loads(done.stdout.splitlines()[-1])


def test_default_server_process_shape_is_unchanged() -> None:
    default = doctor.server_process()
    explicit = doctor.server_process(heap_census=False)
    assert "heap_census" not in default
    assert set(default) == set(explicit)
    assert {
        "pid",
        "python_allocated_blocks",
        "runtime_generation",
        "superseded",
    } <= set(default)


def test_default_diagnose_reply_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "task_db_holders", lambda: {})
    monkeypatch.setattr(doctor, "_context_graph_health_row", lambda: {"enabled": False})
    reply = doctor.diagnose({"probe": lambda: {"ok": True}}, timeout_seconds=5.0)
    # NF-2026-03279 deliberately adds the stored-snapshot ``storage`` row.
    # NF-2026-03392 deliberately adds the on-demand ``context_graph_health`` row.
    assert set(reply) == {
        "schema_id",
        "verdict",
        "problems",
        "probes",
        "task_db_holders",
        "storage",
        "context_graph_health",
    }
    assert "server_process" not in reply


def test_census_shape_and_five_mb_bytes_in_largest_objects() -> None:
    child = _in_child(
        """
        _BIG_BYTES = bytes(FIVE_MB)
        found = census()
        hits = [
            entry
            for entry in found["largest_objects"]
            if entry["type"] == "bytes" and entry["len"] == FIVE_MB
        ]
        # The owner is the namespace of this child's own module.
        assert len(hits) == 1 and owned_here(hits[0]), hits
        result = {"census": found, "module": __name__, "pid": os.getpid()}
        """
    )
    # The census ran in a fresh interpreter, never in this long-lived test process.
    assert child["pid"] != os.getpid()
    census = child["census"]
    assert {
        "top_types",
        "largest_objects",
        "gc_counts",
        "census_seconds",
        "census_truncated",
    } <= set(census)
    assert census["census_truncated"] is False
    assert isinstance(census["census_seconds"], float) and census["census_seconds"] >= 0
    assert set(census["gc_counts"]) == {"before_collect", "collected", "after_collect"}
    assert len(census["gc_counts"]["before_collect"]) == 3
    assert isinstance(census["gc_counts"]["collected"], int)

    top = census["top_types"]
    assert 0 < len(top) <= doctor.HEAP_CENSUS_TOP_TYPES
    counts = [entry["count"] for entry in top]
    assert counts == sorted(counts, reverse=True)
    for entry in top:
        assert set(entry) == {"type", "count", "shallow_bytes"}
        assert isinstance(entry["type"], str)

    largest = census["largest_objects"]
    assert 0 < len(largest) <= doctor.HEAP_CENSUS_LARGEST_OBJECTS
    sizes = [entry["shallow_bytes"] for entry in largest]
    assert sizes == sorted(sizes, reverse=True)
    hits = [
        entry
        for entry in largest
        if entry["type"] == "bytes" and entry["len"] == FIVE_MB
    ]
    assert len(hits) == 1, largest
    hit = hits[0]
    assert hit["shallow_bytes"] >= FIVE_MB
    assert hit["referrer"] == "module"
    assert hit["referrer_name"] == child["module"] == "__main__"
    for entry in largest:
        assert set(entry) == {"type", "len", "shallow_bytes", "referrer", "referrer_name"}


def test_census_never_includes_object_contents() -> None:
    census = _in_child(
        """
        _MARKED_TEXT = CONTENT_MARKER * 100_000
        result = census()
        # Checked where the marked text lives, and below on what the child printed.
        assert CONTENT_MARKER not in json.dumps(result)
        """
    )
    assert any(
        entry["type"] == "str" and entry["len"] == len(CONTENT_MARKER) * 100_000
        for entry in census["largest_objects"]
    )
    assert CONTENT_MARKER not in json.dumps(census)


def test_object_cap_reports_truncation() -> None:
    census = _in_child(
        """
        doctor.HEAP_CENSUS_MAX_OBJECTS = 10
        result = census()
        """
    )
    assert census["census_truncated"] is True
    assert census["objects_scanned"] == 10
    assert sum(entry["count"] for entry in census["top_types"]) <= 10


def test_diagnose_with_census_attaches_server_process() -> None:
    reply = _in_child("result = diagnosed(1 << 20)")
    census = reply["server_process"]["heap_census"]
    assert census["largest_objects"] and census["top_types"]
    assert "largest_objects_dropped" not in census
    assert len(json.dumps(reply, separators=(",", ":"), sort_keys=True)) <= 1 << 20


def test_diagnose_drops_largest_objects_first_when_oversized() -> None:
    child = _in_child(
        """
        base = diagnosed(1 << 20)
        census = base["server_process"]["heap_census"]
        native = base["server_process"]["native_memory"]
        without_largest = dict(base)
        without_largest["server_process"] = dict(base["server_process"])
        # The optional sections (payload holders, mallinfo2) always give way before
        # largest_objects.
        without_largest["server_process"]["heap_census"] = {
            **census,
            "largest_objects": [],
            "largest_objects_dropped": True,
            "untracked_payload": {
                **census["untracked_payload"],
                "top_holders": [],
                "top_holders_dropped": True,
            },
        }
        if isinstance(native.get("mallinfo2"), dict):
            without_largest["server_process"]["native_memory"] = {
                **native,
                "mallinfo2": None,
                "reasons": {**native["reasons"], "mallinfo2": "dropped_to_fit_reply"},
            }
        # Room for everything except the largest-objects list (plus slack for gc/timing
        # jitter).
        limit = doctor._encoded_size(without_largest) + 256
        fitted = diagnosed(limit)
        result = {"base": base, "limit": limit, "fitted": fitted, "tiny": diagnosed(1)}
        """
    )
    assert doctor._encoded_size(child["base"]) > child["limit"]
    reply = child["fitted"]
    fitted = reply["server_process"]["heap_census"]
    assert fitted["largest_objects"] == []
    assert fitted["largest_objects_dropped"] is True
    assert fitted["untracked_payload"]["top_holders_dropped"] is True
    assert fitted["top_types"]
    assert "top_types_dropped" not in fitted
    assert "summaries_dropped" not in reply

    tiny = child["tiny"]
    dropped = tiny["server_process"]["heap_census"]
    assert dropped["largest_objects"] == [] and dropped["top_types"] == []
    assert dropped["largest_objects_dropped"] is True
    assert dropped["top_types_dropped"] is True
    assert dropped["untracked_payload"]["top_holders"] == []
    assert dropped["untracked_payload"]["top_holders_dropped"] is True
    assert tiny["server_process"]["native_memory"]["mallinfo2"] is None


def test_mcp_tool_exposes_heap_census_defaulting_false() -> None:
    from aiworkhub import server

    parameter = inspect.signature(server.aiworkhub_doctor_diagnose).parameters["heap_census"]
    assert parameter.default is False
    assert (server.aiworkhub_doctor_diagnose.__doc__ or "").lstrip().startswith("READ-ONLY:")


HOLDER_KEYS = {"type", "len", "payload_bytes", "referrer", "referrer_name"}


def test_untracked_payload_totals_and_top_holder() -> None:
    """NF-2026-02331: a module-level list of 50 x 200 KB bytes shows in totals and holders."""
    child = _in_child(
        """
        _PLANTED = [bytes([index]) * PAYLOAD_SIZE for index in range(PAYLOAD_COUNT)]
        found = census()
        hits = [
            entry
            for entry in found["untracked_payload"]["top_holders"]
            if entry["type"] == "list" and entry["len"] == PAYLOAD_COUNT
        ]
        # The holder is named by the namespace of this child's own module.
        assert len(hits) == 1 and owned_here(hits[0]), hits
        result = {"census": found, "module": __name__}
        """
    )
    census = child["census"]
    planted = PAYLOAD_COUNT * PAYLOAD_SIZE
    payload = census["untracked_payload"]
    assert set(payload["types"]) == {"str", "bytes", "bytearray"}
    for entry in payload["types"].values():
        assert set(entry) == {"count", "shallow_bytes"}
    assert payload["types"]["bytes"]["count"] >= PAYLOAD_COUNT
    assert payload["types"]["bytes"]["shallow_bytes"] >= planted
    assert payload["total_bytes"] >= planted
    assert payload["payloads_truncated"] is False

    holders = payload["top_holders"]
    assert 0 < len(holders) <= doctor.HEAP_CENSUS_LARGEST_OBJECTS
    held = [entry["payload_bytes"] for entry in holders]
    assert held == sorted(held, reverse=True)
    for entry in holders:
        assert set(entry) == HOLDER_KEYS
    hits = [entry for entry in holders if entry["type"] == "list" and entry["len"] == PAYLOAD_COUNT]
    assert len(hits) == 1, holders
    assert hits[0]["payload_bytes"] >= planted
    assert hits[0]["referrer"] == "module"
    assert hits[0]["referrer_name"] == child["module"] == "__main__"


def test_payload_reached_from_two_containers_is_counted_once() -> None:
    payload = _in_child(
        """
        shared = bytes([7]) * PAYLOAD_SIZE
        first = [shared]
        second = [shared, shared]
        doctor.gc.get_objects = lambda: [first, second]
        result = doctor._heap_census(doctor.HEAP_CENSUS_MAX_OBJECTS)["untracked_payload"]
        """
    )
    # The child is this interpreter, so its bytes object has the size one has here.
    size = sys.getsizeof(bytes([7]) * PAYLOAD_SIZE)
    assert payload["types"]["bytes"] == {"count": 1, "shallow_bytes": size}
    assert payload["types"]["str"] == {"count": 0, "shallow_bytes": 0}
    assert payload["total_bytes"] == size
    by_len = {entry["len"]: entry["payload_bytes"] for entry in payload["top_holders"]}
    assert by_len == {1: size, 2: 2 * size}


def test_payload_totals_are_bounded_by_max_objects() -> None:
    census = _in_child(
        """
        planted = [bytes([index]) * 64 for index in range(5)]
        doctor.gc.get_objects = lambda: [planted]
        result = doctor._heap_census(2)
        """
    )
    payload = census["untracked_payload"]
    assert census["objects_scanned"] == 1
    assert payload["types"]["bytes"]["count"] == 2
    assert payload["payloads_truncated"] is True
    # The holder still reports every payload byte it directly references.
    planted = [bytes([index]) * 64 for index in range(5)]
    assert payload["top_holders"][0]["payload_bytes"] == sum(sys.getsizeof(b) for b in planted)


def test_diagnose_drops_top_holders_before_largest_objects() -> None:
    child = _in_child(
        """
        base = diagnosed(1 << 20)
        census = base["server_process"]["heap_census"]
        without_holders = dict(base)
        without_holders["server_process"] = dict(base["server_process"])
        without_holders["server_process"]["heap_census"] = {
            **census,
            "untracked_payload": {
                **census["untracked_payload"],
                "top_holders": [],
                "top_holders_dropped": True,
            },
        }
        limit = doctor._encoded_size(without_holders) + 256
        result = {"base": base, "limit": limit, "fitted": diagnosed(limit)}
        """
    )
    base = child["base"]
    assert base["server_process"]["heap_census"]["untracked_payload"]["top_holders"]
    assert doctor._encoded_size(base) > child["limit"]
    reply = child["fitted"]
    fitted = reply["server_process"]["heap_census"]
    assert fitted["untracked_payload"]["top_holders"] == []
    assert fitted["untracked_payload"]["top_holders_dropped"] is True
    assert fitted["untracked_payload"]["types"]["bytes"]["count"] >= 0
    assert fitted["largest_objects"] and fitted["top_types"]
    assert "largest_objects_dropped" not in fitted
    assert "summaries_dropped" not in reply


def test_census_resolves_owners_without_get_referrers() -> None:
    """NF-2026-02334: gc.get_referrers walks the whole heap per object; never call it."""
    child = _in_child(
        """
        def refuse(*_objects):
            raise AssertionError("gc.get_referrers must not be called by the heap census")


        doctor.gc.get_referrers = refuse
        _BIG_BYTES = bytes(FIVE_MB)
        found = census()
        hits = [
            entry
            for entry in found["largest_objects"]
            if entry["type"] == "bytes" and entry["len"] == FIVE_MB
        ]
        assert len(hits) == 1 and owned_here(hits[0]), hits
        result = {"census": found, "module": __name__}
        """
    )
    census = child["census"]
    assert census["objects_skipped"] >= 0
    hits = [
        entry
        for entry in census["largest_objects"]
        if entry["type"] == "bytes" and entry["len"] == FIVE_MB
    ]
    assert len(hits) == 1, census["largest_objects"]
    assert hits[0]["referrer"] == "module"
    assert hits[0]["referrer_name"] == child["module"] == "__main__"


def test_register_owner_skips_the_shared_builtins_dict() -> None:
    """NF-2026-02334 review: every function references one builtins dict; register it never."""
    owners: dict[int, tuple[str, str]] = {}
    namespaces: list[dict[Any, Any]] = []
    shared = _in_child.__builtins__
    for fn in (_in_child, test_census_resolves_owners_without_get_referrers, _in_child):
        doctor._register_owner(fn, owners, namespaces)
    assert id(shared) not in owners
    assert all(namespace is not shared for namespace in namespaces)
    assert len({id(namespace) for namespace in namespaces}) == len(namespaces)
