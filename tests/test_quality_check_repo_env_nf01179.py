"""NF-2026-01179: the quality-gate check child must not inherit the canonical repo binding.

The check runs against the candidate tree (cwd). An AIWORKHUB_REPO_ROOT or
AIWORKHUB_REPO inherited from the MCP server would bind core.repo_root to the
canonical repository and fail candidate tests that bind their own repo.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from aiworkhub import quality_evidence

_CHILD_SCRIPT = (
    "import json, os\n"
    "keys = ('AIWORKHUB_REPO_ROOT', 'AIWORKHUB_REPO', 'NF01179_PROBE')\n"
    "seen = {k: v for k, v in os.environ.items() if k.upper() in keys}\n"
    "print(json.dumps(seen, sort_keys=True))\n"
)


def test_check_child_does_not_inherit_repo_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patched = dict(os.environ)
    patched["AIWORKHUB_REPO_ROOT"] = str(tmp_path / "canonical")
    patched["AIWORKHUB_REPO"] = str(tmp_path / "candidate")
    patched["AiWorkHub_Repo"] = str(tmp_path / "mixed-case")
    patched["NF01179_PROBE"] = "keep"
    monkeypatch.setattr(quality_evidence, "_process_environ", patched)

    status, stdout, stderr, _duration = quality_evidence._run_command_array(
        [sys.executable, "-c", _CHILD_SCRIPT],
        cwd=tmp_path,
        timeout_seconds=60,
    )

    assert status == quality_evidence.STATUS_PASSED, stderr
    seen = json.loads(stdout)
    assert not [key for key in seen if key.upper() in {"AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"}], seen
    assert seen.get("NF01179_PROBE") == "keep"
