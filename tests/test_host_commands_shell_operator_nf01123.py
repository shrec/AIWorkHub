"""NF-2026-01123: host_commands refuse whole-token shell operators at card create."""

from __future__ import annotations

import pytest

from aiworkhub import host_validation_stage
from aiworkhub.host_validation_stage import HostStageError, card_host_fields

OPERATORS = ("|", "||", "&", "&&", ";", ">", ">>", "<", "2>", "2>&1", "&>")


def test_operator_set_is_the_declared_list() -> None:
    assert host_validation_stage.SHELL_OPERATOR_TOKENS == frozenset(OPERATORS)


def test_pipe_to_tee_is_refused_with_named_cause() -> None:
    with pytest.raises(HostStageError) as info:
        card_host_fields([["ctest", "|", "tee", "x"]], None)
    text = str(info.value)
    assert text.startswith("host_command_invalid:0:shell_operator:|")
    assert "run without a shell" in text
    assert len(text) <= 200


@pytest.mark.parametrize("operator", OPERATORS)
def test_each_whole_token_operator_is_refused(operator: str) -> None:
    commands = [["python", "-V"], ["python", "-m", "pytest", operator, "out.txt"]]
    with pytest.raises(HostStageError) as info:
        card_host_fields(commands, None)
    assert str(info.value).startswith(f"host_command_invalid:1:shell_operator:{operator};")


@pytest.mark.parametrize(
    "token",
    ["-k", "&&&", "a&&b", "x&", "--out=&x", "adapter or derive"],
)
def test_token_merely_containing_operator_chars_is_accepted(token: str) -> None:
    argv = ["python", "-m", "pytest", "-q", token]
    assert card_host_fields([argv], None) == {"host_commands": [argv]}


@pytest.mark.parametrize("token", ["a|b", "x>y", "--out=>x", "2>&1x"])
def test_token_containing_pipe_or_redirect_chars_is_one_argument(token: str) -> None:
    argv = ["python", "-m", "pytest", "-q", token]
    assert card_host_fields([argv], None) == {"host_commands": [argv]}


def test_token_of_only_operator_chars_is_refused_by_the_tokenizer() -> None:
    with pytest.raises(HostStageError) as info:
        card_host_fields([["python", "-m", "pytest", "-q", "|>"]], None)
    text = str(info.value)
    assert ":shell_operator:" not in text
    assert text.startswith("host_command_invalid:0:validation_shell_syntax_forbidden")


def test_plain_argv_round_trips_unchanged() -> None:
    argv = ["python", "-m", "pytest", "-q", "tests/x.py"]
    assert card_host_fields([argv], None) == {"host_commands": [argv]}
