"""NF-2026-02467: the worker prompt states each writable module's ratchet headroom.

Two workers finished red only on ``tests/test_module_size_ratchet.py`` because
the ceiling and the file's size were never in their prompt. These tests pin the
``MODULE_SIZE_BUDGET`` block: placed after the task contract (never in the
stable prefix), counted exactly as the ratchet test counts, fail-closed to an
``unavailable`` row, bounded, and absent -- byte-identical prompt -- when the
card writes no existing ``src/aiworkhub`` module or no repo root is passed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import card_contract_advice as advice
from aiworkhub import process_launcher_research_prompt as plrp
from aiworkhub import runtime_adapters
from aiworkhub import worker_prompt_size_budget as budget

CEILING = 100
CONTRACT_END = "\nEND_TASK_CONTRACT_JSON"
BLOCK_BEGIN = "\n\nMODULE_SIZE_BUDGET:\n"
BLOCK_END = "END_MODULE_SIZE_BUDGET"


def _repo(tmp_path: Path, *, ceiling_source: str | None = None) -> Path:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    if ceiling_source is None:
        ceiling_source = (
            "from pathlib import Path\n\n"
            f"MAX_AIWORKHUB_MODULE_LINES = {CEILING}\n"
        )
    if ceiling_source:
        (tests_dir / "test_module_size_ratchet.py").write_text(
            ceiling_source, encoding="utf-8"
        )
    package = tmp_path / "src" / "aiworkhub"
    package.mkdir(parents=True)
    # CRLF and no trailing newline: splitlines() counts 3.
    (package / "alpha.py").write_bytes(b"a = 1\r\nb = 2\r\nc = 3")
    return tmp_path


def _card(allowed_writes: Any) -> dict[str, Any]:
    return {"objective": "grow a module", "allowed_writes": allowed_writes}


def _prompt(card: dict[str, Any] | None, adapter_id: str | None = None, **kwargs: Any) -> str:
    return plrp.build_worker_prompt(
        task_id="T1",
        runner="claude_worker",
        topic="coding",
        card=card,
        adapter_id=adapter_id,
        **kwargs,
    )


def _block(prompt: str) -> str:
    start = prompt.index(BLOCK_BEGIN)
    return prompt[start : prompt.index(BLOCK_END, start) + len(BLOCK_END)]


@pytest.mark.parametrize("adapter_id", [None, "claude_cli"])
def test_block_lists_lines_ceiling_and_headroom_after_the_contract(
    tmp_path: Path, adapter_id: str | None
) -> None:
    repo = _repo(tmp_path)
    card = _card(
        [
            "src/aiworkhub/alpha.py",
            "src/aiworkhub/brand_new_module.py",  # not on disk yet: no row
            "src/aiworkhub/sub/*.py",  # glob: skipped
            "src/aiworkhub/pkg/",  # directory: skipped
            "src/aiworkhub/../../outside.py",  # escapes the package: skipped
            "src/other.py",
            "tests/test_x.py",
        ]
    )

    prompt = _prompt(card, adapter_id, repo_root=repo)

    block = _block(prompt)
    assert prompt.index(BLOCK_BEGIN) > prompt.index(CONTRACT_END)
    rows = [line for line in block.splitlines() if line.startswith("- ")]
    assert rows == [f"- src/aiworkhub/alpha.py: lines=3 ceiling={CEILING} headroom=97"]
    assert "tests/test_module_size_ratchet.py" in block
    assert "new module named in allowed_writes" in block
    assert "before finishing" in block
    # The stable prefix is exactly the runtime policy, unchanged by the block.
    prefix = runtime_adapters.render_adapter_worker_runtime_policy(adapter_id, card=card)
    assert BLOCK_BEGIN not in prefix
    assert prompt.startswith(prefix + "\n\nTASK_CONTRACT_JSON:\n")
    assert prompt.replace(block, "", 1) == _prompt(card, adapter_id)


def test_line_count_is_the_ratchet_tests_own_count(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    module = repo / "src" / "aiworkhub" / "beta.py"
    module.write_bytes(b"x = 1\n\n\ny = 2\r\n\r\n# tail\n")
    expected = len(module.read_text(encoding="utf-8").splitlines())

    block = budget.render_module_size_budget_block(
        repo, _card(["src/aiworkhub/beta.py"])
    )

    assert advice._module_line_count(repo, "src/aiworkhub/beta.py") == expected
    assert f"- src/aiworkhub/beta.py: lines={expected} " in block
    assert f"headroom={CEILING - expected}" in block


def test_no_repo_root_or_no_scoped_existing_file_is_byte_identical(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for card in (
        _card(["src/other.py", "tests/test_x.py", "docs/readme.md"]),
        _card(["src/aiworkhub/not_yet_written.py", "src/aiworkhub/*.py"]),
        _card([]),
        _card("src/aiworkhub/alpha.py"),  # malformed: not a list
        {"objective": "no allowed_writes key"},
    ):
        baseline = _prompt(card)
        assert _prompt(card, repo_root=None) == baseline
        assert _prompt(card, repo_root=repo) == baseline
    with_module = _card(["src/aiworkhub/alpha.py"])
    assert _prompt(with_module, repo_root=None) == _prompt(with_module)
    assert BLOCK_BEGIN not in _prompt(with_module)
    assert _prompt(None, repo_root=repo) == _prompt(None)


@pytest.mark.parametrize(
    ("ceiling_source", "reason"),
    [
        ("", "ratchet_test_missing"),
        ("LIMIT = 5\n", "ratchet_ceiling_not_found"),
        ("def broken(:\n", "ratchet_test_unparseable"),
    ],
)
def test_unreadable_ceiling_renders_an_unavailable_row_and_the_launch_renders(
    tmp_path: Path, ceiling_source: str, reason: str
) -> None:
    repo = _repo(tmp_path, ceiling_source=ceiling_source)

    prompt = _prompt(_card(["src/aiworkhub/alpha.py"]), repo_root=repo)

    rows = [line for line in _block(prompt).splitlines() if line.startswith("- ")]
    assert rows == [
        "- src/aiworkhub/alpha.py: lines=3 ceiling=unavailable "
        f"headroom=unavailable ({reason})"
    ]


def test_unreadable_file_renders_an_unavailable_row(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "src" / "aiworkhub" / "garbled.py").write_bytes(b"\xff\xfe\x00bad")

    block = budget.render_module_size_budget_block(
        repo, _card(["src/aiworkhub/garbled.py", "src/aiworkhub/alpha.py"])
    )

    assert (
        f"- src/aiworkhub/garbled.py: lines=unavailable ceiling={CEILING} "
        "headroom=unavailable (file_unreadable:UnicodeDecodeError)"
    ) in block
    assert f"- src/aiworkhub/alpha.py: lines=3 ceiling={CEILING} headroom=97" in block


def test_a_failing_reader_never_raises_and_never_blocks_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)

    def explode(_root: Path) -> tuple[int | None, str]:
        raise RuntimeError("boom")

    monkeypatch.setattr(advice, "_ratchet_ceiling", explode)

    prompt = _prompt(_card(["src/aiworkhub/alpha.py"]), repo_root=repo)

    assert "- unavailable (size_budget_render_failed:RuntimeError)" in _block(prompt)


def test_block_is_bounded_to_sixteen_rows(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    package = repo / "src" / "aiworkhub"
    paths = []
    for index in range(20):
        (package / f"mod_{index:02d}.py").write_text("x = 1\n", encoding="utf-8")
        paths.append(f"src/aiworkhub/mod_{index:02d}.py")
    paths.append("src/aiworkhub/zz_not_written_yet.py")  # never counted as unlisted

    block = budget.render_module_size_budget_block(repo, _card(paths))

    rows = [line for line in block.splitlines() if line.startswith("- ")]
    assert budget.MAX_SIZE_BUDGET_ROWS == 16
    assert len(rows) == 17
    assert all("lines=1 " in row for row in rows[:16])
    assert rows[16] == "- 4 more src/aiworkhub/ path(s) not listed (row cap 16)"


def test_a_backslash_escape_never_becomes_a_row(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "outside.py").write_text("x = 1\n", encoding="utf-8")

    block = budget.render_module_size_budget_block(
        repo, _card(["src/aiworkhub/alpha.py", "src/aiworkhub/..\\..\\outside.py"])
    )

    assert "alpha.py" in block
    assert "outside" not in block


def test_the_ceiling_reader_and_line_rule_have_one_owner() -> None:
    source = Path(budget.__file__).read_text(encoding="utf-8")
    assert "MAX_AIWORKHUB_MODULE_LINES" not in source
    assert ".read_text(" not in source
    assert "ast.parse" not in source
    assert "advice._ratchet_ceiling(" in source
    assert "advice._module_line_count(" in source
    ratchet_part = Path(advice.__file__).read_text(encoding="utf-8")
    assert "lines = _module_line_count(root, path)" in ratchet_part


@pytest.mark.parametrize(
    "module_name",
    ["process_launcher.py", "process_launcher_launch_isolated.py"],
)
def test_both_launch_call_sites_pass_the_repository_root(module_name: str) -> None:
    source = (Path(plrp.__file__).parent / module_name).read_text(encoding="utf-8")
    start = source.index("build_worker_prompt(\n")
    call = source[start : source.index("_budget_report=prompt_budget", start)]
    if "**full_prompt_args" in call:
        # The isolated launch builds the keyword dict first (NF-2026-02671).
        call = source[source.rindex("full_prompt_args: dict[str, Any] = {", 0, start) : start]
        assert '"repo_root": self.repo,' in call
    else:
        assert "repo_root=self.repo," in call
