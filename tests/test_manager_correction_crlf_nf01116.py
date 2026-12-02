"""NF-2026-01116: the manager_correction applier tolerates CRLF/LF skew.

Measured 2026-12-02 on hosted project revive-6a: a sealed CRLF file corrected
by an LF unified diff refused ``patch_context_mismatch`` because context lines
were compared byte-exactly, trailing ``\\r`` included. The applier now matches
context and removed lines ignoring exactly one trailing ``\\r`` and keeps the
file's own line-ending style in the result. Any other difference still refuses.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_accept_review  # noqa: E402

TARGET = "pkg/module.py"
LF_FILE = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
LF_CORRECTED = "def a():\n    return 10\n    # fixed\n\n\ndef b():\n    return 2\n"
CRLF_FILE = LF_FILE.replace("\n", "\r\n")
CRLF_CORRECTED = LF_CORRECTED.replace("\n", "\r\n")


def _patch(context: str = "def a():", newline: str = "\n") -> str:
    lines = [
        f"--- a/{TARGET}",
        f"+++ b/{TARGET}",
        "@@ -1,4 +1,5 @@",
        f" {context}",
        "-    return 1",
        "+    return 10",
        "+    # fixed",
        " ",
        " ",
        "",
    ]
    return newline.join(lines)


def _apply(patch: str, preimage: str) -> dict[str, str]:
    return process_launcher_accept_review.corrected_candidate_texts(
        patch, lambda relative: preimage
    )


def test_crlf_file_with_lf_patch_applies_and_stays_crlf() -> None:
    result = _apply(_patch(), CRLF_FILE)[TARGET]

    assert result == CRLF_CORRECTED
    # Every line terminator, including the added lines', is CRLF.
    assert "\n" not in result.replace("\r\n", "")


def test_lf_file_with_crlf_patch_applies_and_stays_lf() -> None:
    result = _apply(_patch(newline="\r\n"), LF_FILE)[TARGET]

    assert result == LF_CORRECTED
    assert "\r" not in result


def test_matching_endings_are_unchanged() -> None:
    assert _apply(_patch(), LF_FILE)[TARGET] == LF_CORRECTED
    assert _apply(_patch(newline="\r\n"), CRLF_FILE)[TARGET] == CRLF_CORRECTED


@pytest.mark.parametrize("preimage", [LF_FILE, CRLF_FILE], ids=["lf", "crlf"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf_patch", "crlf_patch"])
@pytest.mark.parametrize(
    "context",
    ["def a(): ", "def z():", "def  a():"],
    ids=["trailing_space", "content", "inner_whitespace"],
)
def test_real_context_mismatch_still_refuses(
    preimage: str, newline: str, context: str
) -> None:
    with pytest.raises(process_launcher_accept_review.ManagerCorrectionError) as excinfo:
        _apply(_patch(context=context, newline=newline), preimage)

    assert str(excinfo.value) == "patch_context_mismatch"


@pytest.mark.parametrize("preimage", [LF_FILE, CRLF_FILE], ids=["lf", "crlf"])
def test_removed_line_mismatch_still_refuses(preimage: str) -> None:
    patch = _patch().replace("-    return 1", "-    return 3")

    with pytest.raises(process_launcher_accept_review.ManagerCorrectionError) as excinfo:
        _apply(patch, preimage)

    assert str(excinfo.value) == "patch_context_mismatch"
