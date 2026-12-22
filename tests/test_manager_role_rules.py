"""NF-2026-00281-V2: the generated rules must teach the manager ROLE, not only
the tool protocol.

These tests pin the role statements the owner declared load-bearing so a future
edit cannot silently regress the projections back to protocol-only. The role
lives in the shared ``POLICY`` (so AGENTS.md and copilot-instructions.md get it
too -- a manager may be any model in that seat) and is restated, before the tool
protocol, in the Claude-specific ``CLAUDE_MANAGER_PREAMBLE``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402


# Load-bearing role statements. Each must survive in EVERY provider projection,
# because the role is carried by the shared POLICY, not by a Claude-only block.
ROLE_STATEMENTS = (
    "The manager does not write code",
    "distributes work to workers by difficulty and cost",
    "building features is the workers' job",
    "the manager is the independent reviewer",
    "independence is this role separation",
    "a single-provider install is fully supported and not degraded",
    "mechanical gates and tests first because they cannot be faked",
    "Every card that reaches review is closed the same turn",
    "returned with concrete code-level findings",
    "nothing accumulates",
    "Acceptance is decided by measurement",
    "does not ask the owner to approve a production accept",
    # NF-2026-03019: launch serializes a source overlap (replacing NF-2026-01126).
    "Launch serializes source-overlapping worktree cards",
    "overlap stays an advisory merge_risk",
    "A card's allowed_writes must include the tests that assert the contract it changes",
    "the production call sites it must wire",
    "it is never a requirement that one vendor review another",
    "Record obstacles as NeedFix with measured evidence",
    # NF-2026-02103: the auto-accept lane and the manager's remaining duty.
    "Clean low/medium candidates (all gates green, zero reviewer defects) are accepted by the auto-accept lane",
    "the manager reviews every candidate with findings or high risk and may revert an auto-accept",
)


# NF-2026-02732: role statements of the self-hosting overlay. They render only
# into the AIWorkHub source repository, so they are not in ROLE_STATEMENTS,
# which every render -- hosted included -- must carry.
SELF_HOSTING_ROLE_STATEMENTS = (
    "Intermediate release rule:",
    "cut and install the next intermediate release",
)


# NF-2026-03019 (replacing NF-2026-01126): every fragment of the launch rule
# that serializes a source overlap and keeps test/doc overlap advisory.
PARALLEL_LAUNCH_STATEMENTS = (
    "Launch serializes source-overlapping worktree cards",
    "a card whose source allowed_writes overlap a processing or review card gets them added to depends_on",
    "starts no worker and is refused as serialized_behind",
    "dependency autolaunch starts it once they are accepted",
    "parallel_overlap=true launches in parallel with merge_risks reported",
    "test-only or doc-only overlap stays an advisory merge_risk",
    "the accept-time three-way merge plus combined-tree revalidation stays the gate",
    "only in-place canonical writers (no worktree) own their scope exclusively",
    "unmet dependencies still serialize",
)


BREAK_GLASS_STATEMENTS = (
    "Self-hosting break-glass authority:",
    "installed AIWorkHub plugin or Task MCP itself blocks canonical task progress",
    "manager may temporarily bypass Task MCP",
    "implement the smallest replacement fix",
    "validate it independently, build and install the replacement",
    "return immediately to canonical Task MCP flow",
    "record the blocker and evidence",
    "preserve unrelated work",
    "keep scope limited to restoring the task system",
    "never use the exception for ordinary feature development",
)


# NF-2026-00294: the multicore-by-default principle rides the shared POLICY, so
# it must reach EVERY provider projection (not just the Claude preamble) and
# cannot silently regress. Each fragment is a distinctive slice of one of the
# five rendered principle lines.
MULTICORE_STATEMENTS = (
    "Multicore by default:",
    "AIWorkHub is written for multiple cores",
    "work that is independent per item runs across cores by default",
    "a sequential path is the exception",
    "derived from the observed core count, never a hardcoded constant",
    "leaves headroom so a scan cannot starve the interactive MCP server",
    "Parallelism changes only how fast, never what is measured or produced",
    "results stay identical to the sequential path",
    "Threads for IO-bound work that releases the GIL, processes for CPU-bound work",
    "chosen from a measurement, not a rule of thumb",
    "A path left sequential after measurement is a valid outcome",
)


def test_multicore_principle_present_in_every_provider_projection() -> None:
    """Criterion 7: the multicore-by-default principle cannot regress.

    It lives in the shared POLICY, so AGENTS.md and copilot must carry it just
    like CLAUDE.md -- the principle applies to any model writing code here, not
    only Claude.
    """
    rendered = instr.render_all(self_hosting=True)
    assert tuple(rendered) == instr.PROVIDERS
    for provider, text in rendered.items():
        for statement in MULTICORE_STATEMENTS:
            assert statement in text, f"{provider!r} missing multicore statement: {statement!r}"


def test_multicore_principle_is_in_the_shared_canonical_not_claude_only() -> None:
    """The principle rides the shared canonical body, so it is model-agnostic
    and is NOT confined to the Claude-specific preamble."""
    canonical = instr.render_canonical(self_hosting=True)
    for statement in MULTICORE_STATEMENTS:
        assert statement in canonical, statement
    # It is a shared-policy rule, not a Claude preamble line.
    assert "Multicore by default:" not in instr.CLAUDE_MANAGER_PREAMBLE


# NF-2026-00975 (owner rule 2026-11-27): the incremental-by-default principle
# follows the NF-2026-00294 multicore pattern -- it rides the shared POLICY, so
# every provider projection and the canonical document carry it. Each fragment
# is a distinctive slice of one of the four rendered principle lines.
INCREMENTAL_STATEMENTS = (
    "Incremental by default:",
    "A check, test run, scan or validation never re-verifies inputs that did not change",
    "results are keyed by a content digest of their inputs and reused while the digest matches",
    "A cache miss, unknown input or unmapped path fails closed to the full check",
    "incremental changes only how much is re-run, never what is proven",
    "A rerun after a failure resumes from the failed items plus what changed since, not from the start",
    "A full path kept after measurement is a valid outcome",
    "the recorded measurement justifies it",
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
# The four checked-in documents rendered from POLICY: three provider
# projections plus the canonical policy document.
_RENDERED_DOCUMENTS = (*instr.PROVIDERS, "docs/AIWORKHUB_TOOL_USE_POLICY.md")


def _incremental_section(text: str) -> str:
    start = text.index("Incremental by default:\n")
    end = text.index(instr.POLICY.finish, start)
    return text[start:end]


def test_incremental_principle_present_in_every_provider_projection() -> None:
    rendered = instr.render_all(self_hosting=True)
    assert tuple(rendered) == instr.PROVIDERS
    for provider, text in rendered.items():
        for statement in INCREMENTAL_STATEMENTS:
            assert statement in text, f"{provider!r} missing incremental statement: {statement!r}"


def test_incremental_principle_is_in_the_shared_canonical_right_after_multicore() -> None:
    canonical = instr.render_canonical(self_hosting=True)
    for statement in INCREMENTAL_STATEMENTS:
        assert statement in canonical, statement
    multicore = canonical.index("Multicore by default:")
    incremental = canonical.index("Incremental by default:")
    finish = canonical.index(instr.POLICY.finish)
    assert multicore < incremental < finish
    # Nothing sits between the last multicore line and the incremental header.
    last_multicore = f"- {instr.POLICY.multicore[-1]}\n"
    assert canonical[:incremental].endswith(last_multicore)
    assert "Incremental by default:" not in instr.CLAUDE_MANAGER_PREAMBLE


def test_incremental_section_in_every_checked_in_document_matches_the_renderer() -> None:
    """All four rendered documents carry the section byte-identical to the
    renderer output, so a hand edit or a stale re-render cannot pass."""
    expected = _incremental_section(instr.render_canonical(self_hosting=True))
    for statement in INCREMENTAL_STATEMENTS:
        assert statement in expected, statement
    for relative in _RENDERED_DOCUMENTS:
        text = (_REPO_ROOT / relative).read_bytes().decode("utf-8")
        assert _incremental_section(text) == expected, relative
    for provider in instr.PROVIDERS:
        on_disk = (_REPO_ROOT / provider).read_bytes().decode("utf-8")
        assert instr.render_projection(provider, self_hosting=True) in on_disk, provider


def test_role_present_in_every_provider_projection() -> None:
    """Criterion 6: the role cannot silently regress to protocol-only.

    Asserted on all three providers -- AGENTS.md and copilot must carry the role
    just like CLAUDE.md, because the shared POLICY (not a Claude-only block)
    holds it.
    """
    rendered = instr.render_all()
    assert tuple(rendered) == instr.PROVIDERS
    for provider, text in rendered.items():
        assert "Manager role:" in text, provider
        for statement in ROLE_STATEMENTS:
            assert statement in text, f"{provider!r} missing role statement: {statement!r}"


def test_role_is_in_the_shared_canonical_not_claude_only() -> None:
    """The role rides the shared canonical body, so it is model-agnostic."""
    canonical = instr.render_canonical()
    assert "Manager role:" in canonical
    for statement in ROLE_STATEMENTS:
        assert statement in canonical, statement


def test_self_hosting_break_glass_authority_reaches_every_provider() -> None:
    rendered = instr.render_all(self_hosting=True)
    for provider, text in rendered.items():
        for statement in (*BREAK_GLASS_STATEMENTS, *SELF_HOSTING_ROLE_STATEMENTS):
            assert statement in text, f"{provider!r} missing break-glass statement: {statement!r}"


def test_self_hosting_break_glass_authority_is_manager_only_and_bounded() -> None:
    canonical = instr.render_canonical(self_hosting=True)
    assert canonical.index("Manager role:") < canonical.index("Self-hosting break-glass authority:")
    assert canonical.index("Self-hosting break-glass authority:") < canonical.index("Order:")
    for statement in BREAK_GLASS_STATEMENTS:
        assert statement in canonical, statement


# NF-2026-02732: the inverse. A hosted repository is not AIWorkHub, so its
# render carries no self-hosting overlay -- no break-glass authority to step
# around the task system, no release rule, no multicore/incremental sections --
# while every universal role statement still reaches every provider.
def test_hosted_render_carries_no_self_hosting_overlay() -> None:
    overlay = (
        *BREAK_GLASS_STATEMENTS,
        *SELF_HOSTING_ROLE_STATEMENTS,
        *MULTICORE_STATEMENTS,
        *INCREMENTAL_STATEMENTS,
    )
    canonical = instr.render_canonical(self_hosting=False)
    rendered = dict(instr.render_all(self_hosting=False))
    for script in (True, False):
        rendered[f"CLAUDE.md:script={script}"] = instr.render_projection(
            "CLAUDE.md", manager_edit_script=script, self_hosting=False,
        )
    for label, text in {"canonical": canonical, **rendered}.items():
        for statement in overlay:
            assert statement not in text, (label, statement)
        assert "Manager role:" in text, label
        for statement in ROLE_STATEMENTS:
            assert statement in text, (label, statement)
        # The universal core still runs through to the finish line.
        assert text.count(instr.POLICY.finish) == 1, label
        # NF-2026-02738: the canonical still ends with its KB section; a hosted
        # per-seat block carries neither the KB section nor a reference to the
        # policy doc, which only the AIWorkHub source repo has.
        if label == "canonical":
            assert "KB:" in text, label
        else:
            assert instr.REFERENCE_DOC not in text, label


def test_role_precedes_the_tool_protocol_in_the_canonical() -> None:
    """The role goes in FRONT of the protocol; the protocol still follows."""
    canonical = instr.render_canonical()
    assert canonical.index("Manager role:") < canonical.index("Order:")


def test_parallel_launch_rule_is_the_worktree_merge_risk_rule() -> None:
    """NF-2026-03019: a source overlap with a processing/review card serializes
    the launch (depends_on, serialized_behind, dependency autolaunch) unless the
    launch passes parallel_overlap=true; test/doc-only overlap stays an advisory
    merge_risk and only in-place canonical writers keep exclusive scope. The
    NF-2026-01126 launch-in-parallel-despite-overlap rule is retired."""
    canonical = instr.render_canonical()
    for statement in PARALLEL_LAUNCH_STATEMENTS:
        assert statement in canonical, statement
    # The retired rules must be gone from the canonical and every projection.
    for retired in (
        "Launch in parallel only cards whose allowed_writes do not overlap",
        "two cards that need the same file are sequential work",
        "Launch worktree cards in parallel even when allowed_writes overlap",
    ):
        assert retired not in canonical, retired
        for provider, text in instr.render_all().items():
            assert retired not in text, (provider, retired)


def test_parallel_launch_rule_in_every_checked_in_document_matches_the_renderer() -> None:
    """The four checked-in copies carry the new rule line byte-identical to the
    renderer, and none still carries the retired sequential-work rule."""
    rule = next(
        line for line in instr.render_canonical().splitlines()
        if PARALLEL_LAUNCH_STATEMENTS[0] in line
    )
    for relative in _RENDERED_DOCUMENTS:
        text = (_REPO_ROOT / relative).read_bytes().decode("utf-8")
        assert text.splitlines().count(rule) == 1, relative
        assert "two cards that need the same file are sequential work" not in text, relative


def test_scope_rule_is_present() -> None:
    """A card's allowed_writes must include the asserting tests and call sites."""
    canonical = instr.render_canonical()
    assert "must include the tests that assert the contract it changes" in canonical
    assert "the production call sites it must wire" in canonical


def test_independence_is_role_separation_and_single_provider_is_supported() -> None:
    """Independence comes from role separation, not a second vendor/model/process."""
    canonical = instr.render_canonical()
    assert "the manager is the independent reviewer" in canonical
    assert "not a second vendor, model or process" in canonical
    assert "a single-provider install is fully supported and not degraded" in canonical
    # And routing is never a cross-vendor-review requirement.
    assert "it is never a requirement that one vendor review another" in canonical


def test_close_every_card_same_turn_and_decide_by_measurement() -> None:
    canonical = instr.render_canonical()
    assert "Every card that reaches review is closed the same turn" in canonical
    assert "accepted into the canonical tree" in canonical
    assert "blocked with a reason" in canonical
    assert "nothing accumulates" in canonical
    assert "Acceptance is decided by measurement" in canonical
    assert "does not ask the owner to approve a production accept" in canonical


def test_mechanical_gates_run_first_and_obstacles_are_needfix() -> None:
    canonical = instr.render_canonical()
    assert "mechanical gates and tests first because they cannot be faked" in canonical
    assert "Record obstacles as NeedFix with measured evidence" in canonical


def test_claude_preamble_states_the_role_before_the_protocol() -> None:
    """Criterion 1: CLAUDE_MANAGER_PREAMBLE leads with the role, ahead of the
    tool-startup protocol and ahead of the shared canonical body.

    Re-pinned by audit startup-5 (2026-09-08): the preamble used to restate
    three role sentences that the shared body already carries, so CLAUDE.md
    rendered each of them twice with wording drift ('different vendor' in the
    preamble, 'second vendor' in the body). The preamble still comes first and
    still names the role, but it binds the single 'Manager role:' statement to
    direct Claude chats instead of repeating it; every load-bearing sentence
    now appears exactly once in the rendered CLAUDE.md."""
    text = instr.render_projection("CLAUDE.md")
    # NF-2026-02738: the startup header leads; the seat binding is a startup
    # line, so the role statement still precedes the shared body.
    startup_at = text.index("Claude Code manager startup")
    binding_at = text.index('"Manager role:" rules')
    canonical_at = text.index("# AIWorkHub MCP tool-use policy")
    assert startup_at < binding_at < canonical_at
    assert '"Manager role:" rules' in instr.CLAUDE_MANAGER_PREAMBLE
    for required in (
        "The manager does not write code",
        "distributes work to workers by difficulty and cost",
        "the manager is the independent reviewer",
        "independence is this role separation",
        "a single-provider install is fully supported and not degraded",
        "Every card that reaches review is closed the same turn",
        "does not ask the owner to approve a production accept",
    ):
        assert text.count(required) == 1, required
        assert required not in instr.CLAUDE_MANAGER_PREAMBLE, required
    assert "different vendor" not in text


def test_preamble_role_is_claude_local_but_shared_role_reaches_all_providers() -> None:
    """The preamble block is CLAUDE.md-only; the shared role still reaches the
    other providers via the canonical body."""
    rendered = instr.render_all()
    # NF-2026-02738: the Claude block opens with its startup header.
    assert "Claude Code manager startup" in rendered["CLAUDE.md"]
    assert "Claude Code manager startup" not in rendered["AGENTS.md"]
    assert "Claude Code manager startup" not in rendered[".github/copilot-instructions.md"]
    # But the model-agnostic role IS in AGENTS.md / copilot.
    assert "The manager does not write code" in rendered["AGENTS.md"]
    assert "The manager does not write code" in rendered[".github/copilot-instructions.md"]


def test_manager_corrections_use_the_manager_semantic_editor() -> None:
    """Audit edit-1: the seat is allowed small precise corrections, and the
    same rule that binds workers binds those. scripts/manager_semantic_edit.py
    replaces one hash-verified line range ("Replace one hash-verified line
    range; never rewrite a file."), so the preamble names the instrument, its
    flags and the behaviour, not just an intention."""
    text = instr.render_projection("CLAUDE.md")
    rule = next(
        line
        for line in instr.CLAUDE_MANAGER_PREAMBLE.splitlines()
        if "manager_semantic_edit.py" in line
    )
    assert "scripts/manager_semantic_edit.py --path --start --end" in rule
    assert "replacement on stdin" in rule
    assert "replaces one hash-verified line range and never rewrites a file" in rule
    # NF-2026-02738: "The manager does not correct by whole-string rewrite."
    # restated "never rewrites a file" and was cut from the per-session block.
    assert "whole-string rewrite" not in rule
    assert text.count("manager_semantic_edit.py") == 1
    # The manager rule is CLAUDE-local; the Codex/Copilot seats carry the
    # shared semantic-edit mandate in their per-seat protocol.
    for provider in ("AGENTS.md", ".github/copilot-instructions.md"):
        assert "manager_semantic_edit.py" not in instr.render_projection(provider)
        assert f"- {instr.POLICY.semantic_edit[0]}" in instr.render_projection(provider)


def test_manager_semantic_editor_named_in_the_preamble_exists_and_says_so() -> None:
    """The sentence is checked against the script it names."""
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "manager_semantic_edit.py"
    )
    source = script.read_text(encoding="utf-8")
    assert "Replace one hash-verified line range; never rewrite a file." in source
    for flag in ("--path", "--start", "--end"):
        assert f'"{flag}"' in source
    assert "sys.stdin.buffer.read()" in source


def test_role_addition_keeps_every_projection_within_the_declared_caps() -> None:
    """The caps moved (documented in the module); render must still hold them."""
    assert len(instr.render_canonical().encode("utf-8")) <= instr.CANONICAL_MAX_BYTES
    for provider in instr.PROVIDERS:
        assert (
            len(instr.render_projection(provider).encode("utf-8"))
            <= instr.PROJECTION_MAX_BYTES
        )
