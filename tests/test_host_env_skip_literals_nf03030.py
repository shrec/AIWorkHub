"""NF-2026-03030: a green host stage is not failed by a concatenated reason or a truncated tail.

Two false failures of a sound candidate: (1) a pre-existing ``skipif`` whose
reason is implicitly concatenated (``reason=("a " "b")``) never matched the
raw-substring rule, and (2) the persisted ``stdout_tail`` (last
``SECTION_TAIL_CHARS``) was re-scanned although the full output lists more
skips than fit, so the reasons read as unreadable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiworkhub import host_validation_stage as hvs
from aiworkhub import validation_runner, validation_skip_audit as audit

TEST_FILE = "tests/test_worker_workspace_like.py"
COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {TEST_FILE}"
CARD: dict[str, Any] = {"task_id": "TASK_NF03030", "validation": [COMMAND]}
REASON = "bubblewrap is a Linux sandbox"
LOCATION = f"{TEST_FILE}:6"
SCOPE = {TEST_FILE}

CONCAT_BLOCK = """\
@pytest.mark.skipif(
    os.name == "nt",
    reason=("bubblewrap is a "
            "Linux sandbox"),
)
"""
ONE_LINE_BLOCK = '@pytest.mark.skipif(os.name == "nt", reason="bubblewrap is a " "Linux sandbox")\n'
SPLIT_ARGS_BLOCK = '@pytest.mark.skipif("bubblewrap is a ", reason="Linux sandbox")\n'
HEADER = "import os\n\nimport pytest\n\n\n"
BODY = "def test_bubblewrap_mount():\n    assert True\n"


def _roots(tmp_path: Path, base: str, candidate: str) -> tuple[Path, Path]:
    roots = []
    for name, text in (("cand", candidate), ("base", base)):
        path = tmp_path / name / TEST_FILE
        path.parent.mkdir(parents=True)
        path.write_bytes(text.encode("utf-8"))
        roots.append(tmp_path / name)
    return roots[0], roots[1]


def _exempt(tmp_path: Path, base: str, candidate: str) -> bool:
    cand_root, base_root = _roots(tmp_path, base, candidate)
    return audit.is_preexisting_platform_skip(LOCATION, REASON, SCOPE, cand_root, base_root)


def test_preexisting_concatenated_multiline_reason_is_exempt(tmp_path: Path) -> None:
    source = HEADER + CONCAT_BLOCK + BODY
    assert _exempt(tmp_path, source, source + "\n\ndef test_new():\n    assert True\n")


def test_preexisting_concatenated_single_line_reason_is_exempt(tmp_path: Path) -> None:
    source = HEADER + ONE_LINE_BLOCK + BODY
    assert _exempt(tmp_path, source, source)


def test_candidate_added_concatenated_skip_still_fails(tmp_path: Path) -> None:
    base = HEADER + "\n" + BODY
    assert not _exempt(tmp_path, base, HEADER + CONCAT_BLOCK + BODY)


def test_candidate_copied_concatenated_skip_still_fails(tmp_path: Path) -> None:
    source = HEADER + CONCAT_BLOCK + BODY
    copied = source + "\n\n" + CONCAT_BLOCK + "def test_copy():\n    assert True\n"
    assert not _exempt(tmp_path, source, copied)


def test_candidate_changed_concatenated_skip_still_fails(tmp_path: Path) -> None:
    base = HEADER + CONCAT_BLOCK + BODY
    changed = HEADER + CONCAT_BLOCK.replace('os.name == "nt"', "True") + BODY
    assert not _exempt(tmp_path, base, changed)


def test_reason_never_matches_across_two_arguments(tmp_path: Path) -> None:
    source = HEADER + SPLIT_ARGS_BLOCK + BODY
    assert not _exempt(tmp_path, source, source)


def _routed_row() -> dict[str, Any]:
    output = f"s.\nSKIPPED [1] {LOCATION}: {REASON}\n1 passed, 1 skipped in 0.10s\n"
    row = {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "sandbox_backend": "windows_appcontainer",
        "stdout_tail": output,
        **validation_runner.pytest_validation_evidence(output, 0),
    }
    routed = audit.apply_env_skip_audit(row, output, changed_paths=lambda: (TEST_FILE,))
    assert routed[audit.HOST_STAGE_COMMAND] == COMMAND
    return routed


def _spec() -> hvs.HostStageSpec:
    spec = hvs.parse_host_spec(hvs.card_with_env_skip_host_commands(CARD, [_routed_row()]))
    assert spec is not None
    return spec


def _stored_row(**extra: Any) -> dict[str, Any]:
    """A green stored row whose full output listed 53 skips but whose tail kept none of them."""
    full = "\n".join(f"SKIPPED [1] {TEST_FILE}:{n}: {REASON}" for n in range(7, 60))
    live = {"argv": ["x"], "returncode": 0, "stdout_tail": full + "\n329 passed, 53 skipped\n"}
    summary = hvs._row_summary(live, **extra)
    summary["stdout_tail"] = "...\n329 passed, 53 skipped in 1.00s\n"  # truncated tail
    return summary


def _argv(spec: hvs.HostStageSpec) -> tuple[str, ...]:
    return spec.commands[0]


def test_green_row_with_persisted_empty_verdict_is_not_rejudged() -> None:
    spec = _spec()
    row = _stored_row(**{hvs.PERSISTED_UNEXEMPT_SKIPS: []})
    assert not hvs.host_command_failed(spec, _argv(spec), row)
    assert hvs.judged_unexempt_skips(spec, _argv(spec), row) == []


def test_persisted_unexempt_verdict_fails_the_row() -> None:
    spec = _spec()
    entry = {"location": LOCATION, "reason": REASON}
    row = _stored_row(**{hvs.PERSISTED_UNEXEMPT_SKIPS: [entry]})
    assert hvs.host_command_failed(spec, _argv(spec), row)
    assert hvs.judged_unexempt_skips(spec, _argv(spec), row) == [entry]


def test_stored_row_without_the_verdict_field_still_fails_closed() -> None:
    spec = _spec()
    row = _stored_row()
    assert hvs.PERSISTED_UNEXEMPT_SKIPS not in row
    assert hvs.host_command_failed(spec, _argv(spec), row)


def test_malformed_verdict_field_fails_closed() -> None:
    spec = _spec()
    row = _stored_row(**{hvs.PERSISTED_UNEXEMPT_SKIPS: "none"})
    assert hvs.host_command_failed(spec, _argv(spec), row)


def test_stage_persists_the_verdict_judged_on_the_full_row() -> None:
    spec = _spec()
    full = "\n".join(f"SKIPPED [1] {TEST_FILE}:{n}: {REASON}" for n in range(7, 60))
    live = {"argv": ["x"], "returncode": 0, "stdout_tail": full + "\n329 passed, 53 skipped\n"}
    extra = hvs._unexempt_skips_extra(spec, _argv(spec), live)
    assert len(extra[hvs.PERSISTED_UNEXEMPT_SKIPS]) == 53
