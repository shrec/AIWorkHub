"""NF-2026-01042: the validation_failed packet names dirty-at-seed canonical files."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import validation_failed_packet  # noqa: E402

_MAX_BYTES = 4096


def _card(workspace: dict | None = None, stdout: str = "FAILED tests/test_a.py::test_x\n") -> dict:
    evidence: dict = {
        "validation": [
            {"command": "pytest tests/test_a.py", "returncode": 1, "stdout_tail": stdout},
        ],
    }
    if workspace is not None:
        evidence["workspace"] = workspace
    return {
        "task_id": "TASK_DIRTY",
        "terminal_substatus": "validation_failed",
        "terminal_review": {"request_id": "req-dirty-1", "evidence": evidence},
    }


def _canonical_len(packet: dict) -> int:
    return len(validation_failed_packet.canonical_json(packet).encode("utf-8"))


def test_present_dirty_at_seed_is_sorted_counted_and_hinted() -> None:
    card = _card({"dirty_at_seed": ["src/b.py", "src/a.py", "src/b.py"]})

    packet = validation_failed_packet.build_packet(card)

    assert packet is not None
    assert packet["dirty_at_seed"] == {"paths": ["src/a.py", "src/b.py"], "count": 2, "truncated": False}
    hint = packet["dirty_at_seed_hint"]
    assert hint == validation_failed_packet.DIRTY_AT_SEED_HINT
    assert "\n" not in hint
    assert "uncommitted" in hint and "seeded" in hint
    assert _canonical_len(packet) <= _MAX_BYTES


def test_absent_or_empty_dirty_at_seed_adds_no_field() -> None:
    for workspace in (None, {}, {"dirty_at_seed": []}, {"dirty_at_seed": None}, {"dirty_at_seed": [""]}):
        packet = validation_failed_packet.build_packet(_card(workspace))
        assert packet is not None
        assert "dirty_at_seed" not in packet
        assert "dirty_at_seed_hint" not in packet


def test_truncated_list_keeps_first_sorted_paths_and_full_count() -> None:
    paths = [f"src/mod_{index:03d}.py" for index in range(57)]
    card = _card({"dirty_at_seed": list(reversed(paths))})

    packet = validation_failed_packet.build_packet(card)

    assert packet is not None
    dirty = packet["dirty_at_seed"]
    assert dirty["count"] == 57
    assert dirty["truncated"] is True
    assert dirty["paths"] == paths[:20]
    assert _canonical_len(packet) <= _MAX_BYTES


def test_long_paths_and_large_tail_keep_the_packet_byte_bound() -> None:
    paths = [f"src/{index:02d}/" + "d" * 600 + ".py" for index in range(40)]
    stdout = "x" * 5000 + "\nFAILED tests/test_a.py::test_x\n"
    card = _card({"dirty_at_seed": paths}, stdout=stdout)

    first = validation_failed_packet.build_packet(card)
    second = validation_failed_packet.build_packet(card)

    assert first == second
    assert first is not None
    assert _canonical_len(first) <= _MAX_BYTES
    assert first["truncated"] is True
    dirty = first["dirty_at_seed"]
    assert dirty["count"] == 40
    assert dirty["truncated"] is True
    assert len(dirty["paths"]) < 20
    assert all(len(path.encode("utf-8")) <= 256 for path in dirty["paths"])
    assert first["dirty_at_seed_hint"] == validation_failed_packet.DIRTY_AT_SEED_HINT
    assert len(first["failing"]) == 1


def test_long_dirty_list_is_trimmed_before_the_failing_tail() -> None:
    paths = [f"src/pkg_{index:03d}/" + "m" * 300 + ".py" for index in range(200)]
    stdout = "FAILED tests/test_a.py::test_x\nAssertionError: short tail\n"
    card = _card({"dirty_at_seed": paths}, stdout=stdout)

    packet = validation_failed_packet.build_packet(card)

    assert packet is not None
    assert _canonical_len(packet) <= _MAX_BYTES
    failing = packet["failing"]
    assert len(failing) == 1
    assert "AssertionError: short tail" in failing[0]["tail"]
    assert failing[0]["failing_nodeids"] == ["tests/test_a.py::test_x"]
    dirty = packet["dirty_at_seed"]
    assert dirty["truncated"] is True
    assert dirty["count"] == 200
    assert len(dirty["paths"]) < 20


def test_byte_truncated_paths_mark_truncated_and_are_not_duplicated() -> None:
    limit = validation_failed_packet._DIRTY_PATH_MAX_BYTES
    prefix = "src/" + "p" * limit
    card = _card({"dirty_at_seed": [prefix + "/a.py", prefix + "/b.py"]})

    packet = validation_failed_packet.build_packet(card)

    assert packet is not None
    dirty = packet["dirty_at_seed"]
    assert dirty["truncated"] is True
    assert dirty["count"] == 2
    assert len(dirty["paths"]) == len(set(dirty["paths"])) == 1
    assert all(len(path.encode("utf-8")) <= limit for path in dirty["paths"])
    assert _canonical_len(packet) <= _MAX_BYTES
