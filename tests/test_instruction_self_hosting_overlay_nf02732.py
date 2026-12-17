"""NF-2026-02732: generated instructions are universal; the AIWorkHub
self-hosting overlay renders only into the AIWorkHub source repository.

The overlay is the "Multicore by default" and "Incremental by default"
sections plus the manager-role lines "Intermediate release rule",
"Self-hosting break-glass authority" and "During self-hosting break-glass".
A hosted repository must receive none of it; the AIWorkHub source repository
must keep rendering exactly the bytes it carries today.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instruction_mcp as instr_mcp  # noqa: E402
from aiworkhub import agent_tool_instructions as instr  # noqa: E402
from aiworkhub import evidence_instruments  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]

# One distinctive marker per overlay line and section header.
OVERLAY_MARKERS = (
    "Multicore by default:",
    "Incremental by default:",
    "AIWorkHub is written for multiple cores",
    "so a scan cannot starve the interactive MCP server",
    "Threads for IO-bound work that releases the GIL",
    "Parallelism changes only how fast",
    "A path left sequential after measurement",
    "never re-verifies inputs that did not change",
    "fails closed to the full check",
    "resumes from the failed items plus what changed since",
    "A full path kept after measurement",
    "Intermediate release rule:",
    "cut and install the next intermediate release",
    "Self-hosting break-glass authority:",
    "build and install the replacement",
    "the manager may temporarily bypass Task MCP",
    "During self-hosting break-glass",
    "keep scope limited to restoring the task system",
)


def _hosted_renders() -> dict[str, str]:
    renders = {"canonical": instr.render_canonical(self_hosting=False)}
    for provider in instr.PROVIDERS:
        for script in (True, False):
            renders[f"{provider}:script={script}"] = instr.render_projection(
                provider, manager_edit_script=script, self_hosting=False,
            )
    return renders


def _managed_block(text: str) -> str:
    start = text.index(instr.START)
    end = text.index(instr.END, start) + len(instr.END)
    return text[start:end].strip() + "\n"


def _write_repo(root: Path, *, name: str | None, layout: bool) -> Path:
    """A repository whose package metadata names ``name`` and which carries the
    AIWorkHub source layout (the manager edit CLI) only when ``layout``."""
    root.mkdir(parents=True, exist_ok=True)
    if name is not None:
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.0.0"\n', encoding="utf-8",
        )
    if layout:
        script = root / instr.MANAGER_EDIT_SCRIPT
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_bytes(b"")
    return root


def test_hosted_render_lacks_every_overlay_marker() -> None:
    for label, text in _hosted_renders().items():
        for marker in OVERLAY_MARKERS:
            assert marker not in text, (label, marker)


def test_every_overlay_marker_is_in_the_self_render() -> None:
    """The markers are real: each one is present when the overlay renders."""
    canonical = instr.render_canonical(self_hosting=True)
    for marker in OVERLAY_MARKERS:
        assert marker in canonical, marker


def test_hosted_render_is_the_self_render_minus_the_overlay_lines() -> None:
    """The overlay is removed whole and nothing universal goes with it."""
    overlay_lines = {
        "Multicore by default:",
        "Incremental by default:",
        *(f"- {item}" for item in instr.POLICY.multicore),
        *(f"- {item}" for item in instr.POLICY.incremental),
        *(f"- {item}" for item in instr.POLICY.self_hosting_role),
    }
    assert len(instr.POLICY.self_hosting_role) == 3
    self_lines = instr.render_canonical(self_hosting=True).splitlines()
    hosted_lines = instr.render_canonical(self_hosting=False).splitlines()
    assert [line for line in self_lines if line not in overlay_lines] == hosted_lines
    assert not overlay_lines & set(hosted_lines)


def test_self_hosting_claude_block_is_the_generic_block_plus_the_overlay_only() -> None:
    """NF-2026-02738: the CLAUDE.md self-hosting render keeps the overlay (an
    AIWorkHub-only overlay, not a worker rule) and adds nothing else to the
    generic Claude manager block: no worker rules, no duplicate lines."""
    overlay_lines = {
        "Multicore by default:",
        "Incremental by default:",
        *(f"- {item}" for item in instr.POLICY.multicore),
        *(f"- {item}" for item in instr.POLICY.incremental),
        *(f"- {item}" for item in instr.POLICY.self_hosting_role),
        # The reference doc is generated only in the source repo, so only the
        # self-hosting block names it.
        f"Full policy: {instr.REFERENCE_DOC}",
    }
    for script in (True, False):
        self_lines = instr.render_seat_block(
            "CLAUDE.md", manager_edit_script=script, self_hosting=True,
        ).splitlines()
        generic_lines = instr.render_seat_block(
            "CLAUDE.md", manager_edit_script=script, self_hosting=False,
        ).splitlines()
        assert [line for line in self_lines if line not in overlay_lines] == generic_lines
        assert overlay_lines <= set(self_lines)
        assert len(self_lines) == len(set(self_lines)), script
        assert "Worker Order:" not in self_lines
        assert not any("aiworkhub_worker_" in line for line in self_lines)


def test_self_render_equals_the_checked_in_canonical_bytes() -> None:
    """The AIWorkHub source repo renders byte-identically to today: the three
    checked-in provider documents and the canonical policy document still carry
    exactly what the self-hosting render produces. The default is the hosted
    render, so the self render is always asked for explicitly."""
    canonical = instr.render_canonical(self_hosting=True)
    assert canonical != instr.render_canonical()
    doc = (_REPO_ROOT / "docs" / "AIWORKHUB_TOOL_USE_POLICY.md").read_bytes().decode("utf-8")
    assert canonical in doc
    for provider in instr.PROVIDERS:
        expected = instr.render_projection(provider, self_hosting=True)
        assert expected != instr.render_projection(provider)
        on_disk = (_REPO_ROOT / provider).read_bytes().decode("utf-8")
        assert _managed_block(on_disk) == expected, provider


def test_predicate_is_false_for_a_foreign_repo_named_aiworkhub(tmp_path: Path) -> None:
    named = _write_repo(tmp_path / "AIWorkHub", name="client-app", layout=False)
    assert instr.aiworkhub_source_repo(named) is False
    bare = _write_repo(tmp_path / "other" / "AIWorkHub", name=None, layout=False)
    assert instr.aiworkhub_source_repo(bare) is False
    lower = _write_repo(tmp_path / "aiworkhub", name="aiworkhub", layout=False)
    assert instr.aiworkhub_source_repo(lower) is False
    # A directory squatting on the marker path is not the source layout either.
    squat = _write_repo(tmp_path / "squat" / "AIWorkHub", name=None, layout=False)
    (squat / instr.MANAGER_EDIT_SCRIPT).mkdir(parents=True)
    assert instr.aiworkhub_source_repo(squat) is False


def test_predicate_reads_identity_not_the_directory(tmp_path: Path) -> None:
    source = _write_repo(tmp_path / "checkout-7f3a", name="aiworkhub", layout=True)
    assert instr.aiworkhub_source_repo(source) is True
    # A named subset of the preamble's gate: identity implies the edit CLI.
    for root in (source, tmp_path / "checkout-7f3a" / "..", tmp_path / "missing"):
        if instr.aiworkhub_source_repo(root):
            assert instr.manager_edit_script_present(root)


def test_contract_check_expects_the_hosted_render_in_a_hosted_repo(tmp_path: Path) -> None:
    hosted = _write_repo(tmp_path / "AIWorkHub", name="client-app", layout=False)
    report = evidence_instruments.contract_consistency_check(hosted)
    for provider in instr.PROVIDERS:
        expected = instr.render_projection(provider, manager_edit_script=False, self_hosting=False)
        digest = hashlib.sha256(expected.encode()).hexdigest()
        assert report["carriers"][provider]["expected_sha256"] == digest, provider


def test_contract_check_expects_the_self_render_in_the_source_repo(tmp_path: Path) -> None:
    source = _write_repo(tmp_path / "src-checkout", name="aiworkhub", layout=True)
    report = evidence_instruments.contract_consistency_check(source)
    for provider in instr.PROVIDERS:
        expected = instr.render_projection(provider, manager_edit_script=True, self_hosting=True)
        digest = hashlib.sha256(expected.encode()).hexdigest()
        assert report["carriers"][provider]["expected_sha256"] == digest, provider


def test_mcp_preview_and_dry_run_apply_thread_the_flag(tmp_path: Path) -> None:
    hosted = _write_repo(tmp_path / "AIWorkHub", name="client-app", layout=False)
    source = _write_repo(tmp_path / "source", name="aiworkhub", layout=True)
    for provider in instr.PROVIDERS:
        hosted_diff = instr_mcp.preview(repo_root=str(hosted), provider=provider)
        hosted_diff = hosted_diff["providers"][provider]["diff"]
        hosted_apply = instr_mcp.apply(repo_root=str(hosted), provider=provider)["diff"]
        source_diff = instr_mcp.preview(repo_root=str(source), provider=provider)
        source_diff = source_diff["providers"][provider]["diff"]
        for marker in ("Multicore by default:", "Self-hosting break-glass authority:"):
            assert marker not in hosted_diff, (provider, marker)
            assert marker not in hosted_apply, (provider, marker)
            assert marker in source_diff, (provider, marker)


def test_unflagged_render_fails_closed_to_the_hosted_render() -> None:
    """A caller that passes no flag never receives the overlay or its
    break-glass authority: every renderer defaults to the universal core."""
    unflagged = {"canonical": instr.render_canonical()}
    for provider in instr.PROVIDERS:
        unflagged[provider] = instr.render_projection(provider)
        unflagged[f"plan:{provider}"] = str(instr.build_apply_plan(provider, "")["planned_text"])
        unflagged[f"diff:{provider}"] = instr.diff_projection(provider, "")
    unflagged.update({f"all:{key}": text for key, text in instr.render_all().items()})
    for label, text in unflagged.items():
        for marker in OVERLAY_MARKERS:
            assert marker not in text, (label, marker)
    assert instr.render_canonical() == instr.render_canonical(self_hosting=False)


def test_this_repo_root_keeps_the_overlay_through_the_mcp_path() -> None:
    """The AIWorkHub source repository is still recognised by identity, and the
    MCP preview/apply path renders exactly its checked-in self-hosting bytes."""
    assert instr.aiworkhub_source_repo(_REPO_ROOT) is True
    for provider in instr.PROVIDERS:
        on_disk = (_REPO_ROOT / provider).read_bytes().decode("utf-8")
        assert "Self-hosting break-glass authority:" in on_disk, provider
        dry_run = instr_mcp.apply(repo_root=str(_REPO_ROOT), provider=provider)
        assert dry_run["ok"] is True, provider
        assert dry_run["would_change"] is False, provider
        preview = instr_mcp.preview(repo_root=str(_REPO_ROOT), provider=provider)
        assert preview["providers"][provider]["diff"] == "", provider


def test_predicate_needs_the_script_and_the_package_name(tmp_path: Path) -> None:
    """The edit CLI alone is not identity: any hosted repo can copy one file."""
    script_only = _write_repo(tmp_path / "script-only", name=None, layout=True)
    assert instr.manager_edit_script_present(script_only) is True
    assert instr.aiworkhub_source_repo(script_only) is False
    wrong_name = _write_repo(tmp_path / "wrong-name", name="client-app", layout=True)
    assert instr.aiworkhub_source_repo(wrong_name) is False
    unparsable = _write_repo(tmp_path / "unparsable", name=None, layout=True)
    (unparsable / "pyproject.toml").write_text("[project\nname = ", encoding="utf-8")
    assert instr.aiworkhub_source_repo(unparsable) is False
    undecodable = _write_repo(tmp_path / "undecodable", name=None, layout=True)
    (undecodable / "pyproject.toml").write_bytes(b"[project]\nname = \"\xff\xfe\"\n")
    assert instr.aiworkhub_source_repo(undecodable) is False
    source = _write_repo(tmp_path / "real", name="aiworkhub", layout=True)
    assert instr.aiworkhub_source_repo(source) is True


def _symlink_or_skip(link: Path, target: Path, *, directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        # Windows without the symlink privilege (WinError 1314) cannot create
        # one; the refusal is then decided on a host that can.
        pytest.skip(f"symlink creation unavailable on this host: {exc}")


def test_predicate_refuses_a_symlinked_script(tmp_path: Path) -> None:
    real = _write_repo(tmp_path / "real-source", name="aiworkhub", layout=True)
    hosted = _write_repo(tmp_path / "hosted", name="aiworkhub", layout=False)
    link = hosted / instr.MANAGER_EDIT_SCRIPT
    link.parent.mkdir(parents=True, exist_ok=True)
    _symlink_or_skip(link, real / instr.MANAGER_EDIT_SCRIPT, directory=False)
    # The preamble's gate follows the link; the identity predicate does not.
    assert instr.manager_edit_script_present(hosted) is True
    assert instr.aiworkhub_source_repo(hosted) is False


def test_predicate_refuses_a_script_resolving_outside_the_root(tmp_path: Path) -> None:
    real = _write_repo(tmp_path / "real-source", name="aiworkhub", layout=True)
    hosted = _write_repo(tmp_path / "hosted", name="aiworkhub", layout=False)
    scripts = hosted / Path(instr.MANAGER_EDIT_SCRIPT).parent
    _symlink_or_skip(scripts, real / Path(instr.MANAGER_EDIT_SCRIPT).parent, directory=True)
    assert instr.manager_edit_script_present(hosted) is True
    assert not (hosted / instr.MANAGER_EDIT_SCRIPT).is_symlink()
    assert instr.aiworkhub_source_repo(hosted) is False
