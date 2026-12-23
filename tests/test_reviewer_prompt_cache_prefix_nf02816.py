"""NF-2026-02816: the lenses of one candidate share one byte-identical prompt prefix.

Measured (7 days, 502 reviewer attempts): the first reviewer message wrote a
median 53,000 tokens to the prompt cache and read a median 3,800, so the lenses
of ONE candidate never reused each other's prefix.  The prompt now carries every
lens-invariant instruction and the lens-invariant packet sections first, and
the lens name, lens checklist, lens-sliced packet sections, packet digest and
per-attempt paths after them.

Measured on this file's fixture (correctness vs security, inline transport,
claude_cli and vscode_lm alike): the common byte prefix was 74 bytes before the
change (the prompts diverged at "Review lens: ") while the shared evidence
ended at byte 11,052; after it the common prefix is 8,556 bytes and the shared
evidence ends at byte 8,537.  Prompt sizes are unchanged (10,531 / 11,440 bytes
on claude_cli): text moved, none was added or dropped.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from aiworkhub import quality_review, quality_reviewer

LENSES = ("correctness", "security")
_PATH = "src/module.py"
_SHARED_SOURCE_MARKER = "NF02816_SHARED_SOURCE_LINE"
_SHARED_OBJECTIVE = "NF02816 shared objective every lens judges"


def _scoped_audit(lens: str) -> dict:
    packet = {
        "task_id": "task-nf02816",
        "review_lens": {"lens_kind": lens},
        "changed_paths": [{"path": _PATH}],
        "known_unknowns": [f"{lens} graph boundary"],
    }
    return {
        "schema_id": "aiworkhub.scoped_audit.v1",
        "fingerprint": hashlib.sha256(
            json.dumps(
                packet, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
        ).hexdigest(),
        "known_unknowns": packet["known_unknowns"],
        "packet": packet,
    }


def _full_packet() -> dict:
    excerpt = (
        "@@ -1,1 +1,1 @@\n-old_line = 0\n+" + _SHARED_SOURCE_MARKER + " = 1\n"
    )
    size = len(excerpt.encode("utf-8"))
    return quality_reviewer.build_review_packet(
        request_id="req-nf02816",
        task_id="task-nf02816",
        claim_epoch=1,
        worker_provider="adapter-a",
        changed_path_hashes={_PATH: "a" * 64},
        objective=_SHARED_OBJECTIVE,
        acceptance=["the shared acceptance line"],
        source_evidence={
            _PATH: {
                "candidate_sha256": "a" * 64,
                "excerpt": excerpt,
                "excerpt_bytes": size,
                "source_bytes": size,
            }
        },
        scoped_audits={lens: _scoped_audit(lens) for lens in LENSES},
    )


def _lens_packets() -> tuple[dict, dict[str, dict]]:
    full = _full_packet()
    return full, {
        lens: quality_reviewer.build_lens_packet(full, lens=lens) for lens in LENSES
    }


def _common_prefix_bytes(first: str, second: str) -> int:
    return len(os.path.commonprefix([first.encode("utf-8"), second.encode("utf-8")]))


def _end_of(prompt: str, needle: str) -> int:
    encoded = prompt.encode("utf-8")
    index = encoded.find(needle.encode("utf-8"))
    assert index >= 0, needle[:120]
    return index + len(needle.encode("utf-8"))


def _shared_needles(full: dict) -> list[str]:
    """The candidate evidence and contract every lens of this candidate receives."""

    return [
        quality_reviewer.canonical_packet_text(full["contract"]),
        quality_reviewer.canonical_packet_text(full["target"]),
        quality_reviewer.canonical_packet_text(full["candidate"]["changed_paths"]),
        quality_reviewer.canonical_packet_text(full["candidate"]["source_evidence"]),
    ]


@pytest.mark.parametrize("adapter_id", ["claude_cli", "vscode_lm"])
def test_shared_candidate_evidence_lies_inside_the_common_prefix(
    adapter_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(quality_reviewer.REVIEW_PACKET_FILE_ROOT_ENV, raising=False)
    full, packets = _lens_packets()
    assert packets["correctness"]["packet_sha256"] != packets["security"]["packet_sha256"]
    prompts = {
        lens: quality_review.assemble_reviewer_prompt(
            packets[lens], lens=lens, adapter_id=adapter_id
        )
        for lens in LENSES
    }
    common = _common_prefix_bytes(prompts["correctness"], prompts["security"])
    shared_end = max(
        _end_of(prompt, needle)
        for prompt in prompts.values()
        for needle in _shared_needles(full)
    )
    measurement = (
        f"adapter={adapter_id} common_prefix_bytes={common} "
        f"shared_evidence_end_bytes={shared_end} "
        f"prompt_bytes={[len(p.encode('utf-8')) for p in prompts.values()]}"
    )
    assert shared_end <= common, measurement
    for lens, prompt in prompts.items():
        encoded = prompt.encode("utf-8")
        assert encoded.find(f"Review lens: {lens}.\n".encode()) >= common, measurement
        assert encoded.find(packets[lens]["packet_sha256"].encode()) >= common, measurement
        assert (
            encoded.find(f"candidate.scoped_audits.{lens} is".encode()) >= common
        ), measurement
    security = prompts["security"].encode("utf-8")
    assert security.find(quality_reviewer.SECURITY_LENS_CHECKLIST.encode("utf-8")) >= common


@pytest.mark.parametrize("adapter_id", ["claude_cli", "vscode_lm"])
def test_no_lens_loses_an_instruction_or_any_evidence(
    adapter_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(quality_reviewer.REVIEW_PACKET_FILE_ROOT_ENV, raising=False)
    _full, packets = _lens_packets()
    for lens, packet in packets.items():
        prompt = quality_review.assemble_reviewer_prompt(
            packet, lens=lens, adapter_id=adapter_id
        )
        # Every byte of the sealed lens packet is still in the prompt, inline.
        assert quality_review.extract_inline_packet(prompt) == packet
        for instruction in (
            quality_reviewer.INLINE_PACKET_INSPECTION_INSTRUCTION,
            quality_reviewer.HUNK_REVIEW_SURFACE_INSTRUCTION,
            quality_reviewer.INSPECT_EVERY_CANDIDATE_PATH_INSTRUCTION,
            quality_reviewer.UNCONFIRMED_GATE_RESULT_INSTRUCTION,
            quality_reviewer.READ_FIRST_PRECEDENCE_INSTRUCTION,
            quality_reviewer._ALREADY_ESTABLISHED_MECHANICALLY,
            quality_reviewer.EXHAUSTIVE_SINGLE_PASS_INSTRUCTION,
            quality_reviewer.PARALLEL_TOOL_CALLS_INSTRUCTION,
            quality_reviewer.QUALITY_REVIEW_FINDING_SCHEMA_DOC,
            "You are an independent, strictly read-only quality reviewer.\n",
            "Report only concrete items supported by file/line or check evidence. ",
            f"Review lens: {lens}.\n",
            f"candidate.scoped_audits.{lens} is the graph-scoped audit for this lens",
            quality_reviewer.default_lens_instruction(lens),
        ):
            assert instruction in prompt, instruction[:80]
        # The finding output contract is unchanged, byte for byte.
        assert (
            "Finish by calling aiworkhub_worker_quality_review_submit exactly once with "
            f'{{"packet_sha256":"{packet["packet_sha256"]}","lens":"{lens}",'
            '"findings":[...]}. '
            "Do not print or simulate a receipt and do not invoke lifecycle tools. "
            "The request-bound tool derives task, request, claim, target and "
            "reviewer identity.\n"
        ) in prompt


def test_lens_packets_differ_only_at_the_declared_lens_variant_sections() -> None:
    full, packets = _lens_packets()
    first, second = packets["correctness"], packets["security"]
    top_variant = set(quality_reviewer.LENS_VARIANT_PACKET_KEYS)
    candidate_variant = set(quality_reviewer.LENS_VARIANT_CANDIDATE_KEYS)
    for key in (set(first) | set(second)) - top_variant - {"candidate"}:
        assert first.get(key) == second.get(key) == full.get(key), key
    for key in (set(first["candidate"]) | set(second["candidate"])) - candidate_variant:
        assert first["candidate"].get(key) == second["candidate"].get(key), key


def test_cache_prefix_text_is_the_canonical_packet_with_variant_sections_last() -> None:
    packet = {
        "candidate": {
            "changed_paths": [{"path": _PATH, "sha256": "a" * 64}],
            "delta": {"paths": {_PATH: {"unchanged_since_reviewed": False}}},
            "review_scope": {"mode": "full"},
            "scoped_audits": {"security": {"known_unknowns": []}},
            "source_evidence": [{"path": _PATH, "excerpt": "+x\n"}],
        },
        "contract": {"objective": "o"},
        "development_rules": {"rules": []},
        "packet_sha256": "b" * 64,
        "prior_review": {"lenses": {"security": {"findings": []}}},
        "schema_id": "s",
        "target": {"task_id": "t"},
    }
    canonical = quality_reviewer.canonical_packet_text(packet)
    text = quality_reviewer.cache_prefix_packet_text(packet)
    assert json.loads(text) == packet
    assert len(text.encode("utf-8")) == len(canonical.encode("utf-8"))
    first_variant = min(
        text.index(f'"{key}":')
        for key in ("delta", "scoped_audits", "packet_sha256", "prior_review")
    )
    for key in ("changed_paths", "review_scope", "source_evidence", "contract",
                "development_rules", "schema_id", "target"):
        assert text.index(f'"{key}":') < first_variant, key


def test_per_attempt_packet_paths_follow_the_shared_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file-transport launch names its per-attempt scratch path after the prefix."""

    monkeypatch.delenv(quality_reviewer.REVIEW_PACKET_FILE_ROOT_ENV, raising=False)
    _full, packets = _lens_packets()
    prompts = {
        lens: quality_reviewer.build_review_prompt(
            packets[lens], lens=lens,
            packet_file=str(tmp_path / f"{lens}-attempt-packet.json"),
            packet_root=tmp_path,
        )
        for lens in LENSES
    }
    common = _common_prefix_bytes(prompts["correctness"], prompts["security"])
    for lens, prompt in prompts.items():
        assert "QUALITY_REVIEW_PACKET_FILE:" in prompt
        assert _end_of(prompt, quality_reviewer.QUALITY_REVIEW_FINDING_SCHEMA_DOC) <= common
        assert prompt.encode("utf-8").find(f"{lens}-attempt".encode()) >= common
