"""NF-2026-02461: the reviewer sees the card's read_first rules and the gate rule."""

from __future__ import annotations

import hashlib

import pytest

from aiworkhub import quality_reviewer

DIGEST = hashlib.sha256(b"candidate").hexdigest()
DOC_DIGEST = hashlib.sha256(b"standard doc").hexdigest()


def _packet(**kwargs):
    return quality_reviewer.build_review_packet(
        request_id="req1",
        task_id="task1",
        claim_epoch=1,
        worker_provider="adapter-a",
        changed_path_hashes={"src/mod.py": DIGEST},
        **kwargs,
    )


def test_read_first_entries_reach_the_packet_with_hash_and_excerpt():
    packet = _packet(
        read_first=[
            {
                "path": "docs/standards/workers.md",
                "sha256": DOC_DIGEST,
                "excerpt": "Use exactly 4 workers.",
            },
            "src/mod.py",
        ]
    )

    assert packet["contract"]["read_first"] == [
        {
            "path": "docs/standards/workers.md",
            "sha256": DOC_DIGEST,
            "excerpt": "Use exactly 4 workers.",
        },
        {"path": "src/mod.py", "sha256": None},
    ]


@pytest.mark.parametrize("value", [None, []])
def test_absent_read_first_adds_nothing(value):
    baseline = _packet()
    packet = _packet(read_first=value)

    assert "read_first" not in packet["contract"]
    assert packet == baseline


def test_read_first_changes_the_sealed_digest():
    assert (
        _packet(read_first=["docs/a.md"])["packet_sha256"]
        != _packet()["packet_sha256"]
    )


def test_read_first_excerpt_is_cut_at_the_bound_and_marked():
    cap = quality_reviewer.MAX_READ_FIRST_EXCERPT_CHARS
    packet = _packet(read_first=[{"path": "docs/a.md", "excerpt": "x" * (cap + 5)}])

    row = packet["contract"]["read_first"][0]
    assert row["excerpt"] == "x" * cap
    assert row["excerpt_truncated"] is True


def test_read_first_repeated_path_is_kept_once():
    packet = _packet(read_first=["docs/a.md", "docs\\a.md"])

    assert [r["path"] for r in packet["contract"]["read_first"]] == ["docs/a.md"]


def test_read_first_over_the_entry_bound_is_refused():
    paths = [f"docs/{i}.md" for i in range(quality_reviewer.MAX_READ_FIRST_ENTRIES + 1)]

    with pytest.raises(quality_reviewer.ReviewerEvidenceError):
        _packet(read_first=paths)


@pytest.mark.parametrize("path", ["", "/etc/passwd", "../secret.md", "a/../b.md"])
def test_read_first_unsafe_path_is_refused(path):
    with pytest.raises(quality_reviewer.ReviewerEvidenceError):
        _packet(read_first=[path])


def test_read_first_malformed_hash_is_refused():
    with pytest.raises(quality_reviewer.ReviewerEvidenceError):
        _packet(read_first=[{"path": "docs/a.md", "sha256": "nothex"}])


def test_prompt_carries_the_precedence_and_gate_sentences():
    packet = _packet(read_first=["docs/a.md"])
    prompt = quality_reviewer.build_review_prompt(packet, lens="correctness")

    assert quality_reviewer.READ_FIRST_PRECEDENCE_INSTRUCTION in prompt
    assert quality_reviewer.UNCONFIRMED_GATE_RESULT_INSTRUCTION in prompt
    assert "outranks a generic best practice" in prompt
    assert "must quote the rule it overrides" in prompt
    assert "is an observation, never a process_limit" in prompt
    assert "process_limit is only for code you could not read" in prompt
    assert '"read_first"' in prompt
