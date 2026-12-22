"""Manager context pruning 1/4: the rotation handoff carries a decision ledger and an archive index.

A ledger handoff (``decisions:`` / ``archive:`` sections) is cut section by section, so a long
archive never costs a decision; a legacy or free-text handoff keeps today's single-block clip.
"""

from __future__ import annotations

from aiworkhub import manager_loop as ml

DASH = "—"
# manager_loop._manager_rules now also names full=true for whole archived bodies.
ARCHIVE_RULE = (
    "Anything listed under archive: is not in your context. Before acting on it, call "
    "aiworkhub_manager_context_graph_range with its event ids (full=true for whole bodies)."
)


def _builder(max_bytes: int) -> ml.BriefBuilder:
    return ml.BriefBuilder(
        open_cards=lambda: "cards", state=lambda: "state", context=lambda: "context",
        rules=lambda: "rules", max_bytes=max_bytes,
    )


def _decisions(count: int = 5) -> list[str]:
    return [
        f"D-{n}: decision number {n} {DASH} why: reason number {n} is measured [ev:evt-{n}]"
        for n in range(1, count + 1)
    ]


def _archive(count: int = 40) -> list[str]:
    return [f"topic {n} {DASH} outcome {n} closed cleanly [ev:e{n}..e{n + 3}]" for n in range(1, count + 1)]


def _ledger(decisions: list[str], archive: list[str]) -> str:
    return "\n".join([
        "decisions:", *decisions, "open:", "- the one open thing", "next:", "- first action",
        "done:", "- finished this", "archive:", *archive,
    ])


def test_a_long_archive_is_cut_before_any_decision() -> None:
    decisions = _decisions()
    handoff = _ledger(decisions, _archive())
    builder = _builder(ml.MIN_BRIEF_BYTES * 8)

    brief = builder.build(handoff)

    assert len(brief.encode("utf-8")) <= ml.MIN_BRIEF_BYTES * 8
    assert all(line in brief for line in decisions)
    assert "- the one open thing" in brief and "- first action" in brief
    assert "[truncated]" in brief
    assert _archive()[-1] not in brief


def test_decisions_survive_when_everything_but_them_is_cut() -> None:
    decisions = _decisions()
    handoff = _ledger(decisions, _archive())
    room = len("decisions:") + sum(len(line.encode("utf-8")) + 1 for line in decisions)

    cut = ml._fit_handoff(handoff, room)

    assert len(cut.encode("utf-8")) <= room
    assert all(line in cut for line in decisions)
    assert "archive:" not in cut and "done:" not in cut


def test_a_superseded_decision_is_absent_from_the_next_brief_and_handoff() -> None:
    decisions = _decisions(3)
    decisions.append(f"D-4: replaces the second {DASH} why: it was wrong [ev:evt-9] (supersedes D-2)")
    handoff = _ledger(decisions, _archive(2))

    brief = _builder(ml.DEFAULT_BRIEF_BYTES).build(handoff)
    stored = ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES)

    for text in (brief, stored):
        assert "D-2:" not in text
        assert decisions[0] in text and decisions[2] in text and decisions[3] in text


def test_a_continuation_line_goes_with_its_superseded_decision() -> None:
    handoff = "\n".join([
        "decisions:", f"D-1: first {DASH} why: a [ev:1]", "  more about the first",
        f"D-2: second {DASH} why: b [ev:2] (supersedes D-1)", "open:", "- x",
    ])

    stored = ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES)

    assert "D-1:" not in stored and "more about the first" not in stored
    assert "D-2:" in stored


def test_a_decision_on_its_header_line_is_superseded_too() -> None:
    for header in ("decisions:", "**Decisions:**"):
        handoff = "\n".join([
            f"{header} D-1: first {DASH} why: a [ev:1]", f"D-2: second {DASH} why: b [ev:2] (supersedes D-1)",
            "archive:", f"topic {DASH} closed [ev:e1..e2]",
        ])

        stored = ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES)
        brief = _builder(ml.DEFAULT_BRIEF_BYTES).build(handoff)

        for text in (stored, brief):
            assert "D-1:" not in text and "D-2:" in text
        parsed = ml._parse_ledger(stored)
        assert parsed is not None and [text for text, _ in parsed.units["decisions"]][0].startswith("D-2:")


def test_building_twice_from_identical_inputs_is_byte_identical() -> None:
    handoff = _ledger(_decisions(), _archive())
    first = _builder(ml.MIN_BRIEF_BYTES * 8).build(handoff)
    second = _builder(ml.MIN_BRIEF_BYTES * 8).build(handoff)

    assert first == second
    assert ml._fit_handoff(handoff, 900) == ml._fit_handoff(handoff, 900)


def test_the_handoff_prompt_names_five_sections_in_order_with_line_formats() -> None:
    prompt = ml.HANDOFF_PROMPT
    marks = ["'decisions:'", "'open:'", "'next:'", "'done:'", "'archive:'"]
    positions = [prompt.index(mark) for mark in marks]

    assert positions == sorted(positions)
    assert f"`D-<n>: <decision> {DASH} why: <clause> [ev:<id>]`" in prompt
    assert f"`<topic> {DASH} <outcome> [ev:<first>..<last>]`" in prompt
    assert "(supersedes D-<m>)" in prompt
    formatted = prompt.format(reason="context_fill")
    assert "context_fill" in formatted and "{reason}" not in formatted


def test_the_manager_rules_state_that_archive_lines_are_not_in_context() -> None:
    assert ARCHIVE_RULE in ml._manager_rules().splitlines()


def test_a_legacy_or_free_text_handoff_renders_as_before() -> None:
    legacy = "done:\n" + "\n".join(f"- finished {n}" for n in range(200)) + "\nopen:\n- a\nnext:\n- b"
    free = "plain prose handoff " * 100
    builder = _builder(1024)
    room = 1024 - len(b"## handoff\n") - 1

    for handoff in (legacy, free):
        brief = builder.build(handoff)
        assert brief.startswith(f"## handoff\n{ml._clip(handoff.strip(), room)}\n")
        assert ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES) == ml._clip(handoff, ml.MAX_HANDOFF_BYTES)
        assert ml._parse_ledger(handoff) is None

    assert builder.build("").startswith(f"## handoff\n{ml.NO_HANDOFF}\n")


def test_a_mechanical_handoff_followed_by_a_ledger_merges_repeated_headers() -> None:
    handoff = "\n".join([
        "Mechanical handoff for s1", "done:", "- handled: x", "open:", "- last reply", "next:", "- rebuild",
        "", "decisions:", *_decisions(2), "open:", "- carried open", "archive:", *_archive(1),
    ])

    parsed = ml._parse_ledger(handoff)

    assert parsed is not None and parsed.head == ("Mechanical handoff for s1",)
    assert [text for text, _ in parsed.units["open"]] == ["- last reply", "- carried open"]
    assert ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES) == handoff
