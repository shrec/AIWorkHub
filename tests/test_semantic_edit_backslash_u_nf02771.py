"""NF-2026-02771: a semantic edit writes ``new`` exactly as the argument decodes.

The tool argument is JSON-decoded once by the transport; neither the worker
apply path nor the manager script may decode or encode it again.  The text
below is built with ``chr`` so this file itself carries no escape sequence
that could be re-interpreted on the way in.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

from aiworkhub import worker_ai_tools_mcp as worker_tools

BS = chr(92)
NL = chr(10)
NBSP = chr(0xA0)

# Six characters: backslash, u, 0, 0, A, 0 -- plus a backslash-n pair and a
# doubled backslash, all as literal characters (no NBSP, no newline).
SIX = BS + "u00A0"
LITERAL = "char *s = " + chr(34) + SIX + BS + "n" + BS + BS + chr(34) + ";"
REL = "src/probe.c"


def _repo(tmp_path: Path, old_line: str) -> Path:
    repo = tmp_path / "worktree"
    target = repo / "src" / "probe.c"
    target.parent.mkdir(parents=True)
    target.write_bytes(("first;" + NL + old_line + NL + "last;" + NL).encode("utf-8"))
    return repo


def _session(repo: Path):
    ctx = worker_tools.WorkerToolContext(
        task_id="TASK",
        runner="runner",
        topic="topic",
        request_id="request",
        repo=repo,
        authority_repo=repo,
        source_graph_targets=(REL,),
        session_topic="topic",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        allowed_writes=("src/*",),
    )
    return worker_tools.WorkerSemanticEditSession(ctx)


def _expected(new: str) -> bytes:
    return ("first;" + NL + new + NL + "last;" + NL).encode("utf-8")


def _worker_apply(repo: Path, new: str, *, allow: bool, key: str) -> dict:
    session = _session(repo)
    prepared = session.prepare(file_path=REL, start_line=2, end_line=2)
    assert prepared["ok"] is True
    return session.apply(
        target_id=prepared["target_id"],
        new=new,
        idempotency_key=key,
        allow_escape_level_change=allow,
    )


def _load_manager_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "manager_semantic_edit.py"
    if not path.is_file():
        # A sparse worker checkout carries no scripts/ tree; the full
        # repository run exercises the manager path.
        pytest.skip("scripts/manager_semantic_edit.py is not in this checkout")
    spec = importlib.util.spec_from_file_location("manager_semantic_edit_nf02771", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _manager_apply(
    monkeypatch: pytest.MonkeyPatch, repo: Path, new: str, *, allow: bool
) -> int:
    module = _load_manager_script()
    stdin = io.TextIOWrapper(io.BytesIO(new.encode("utf-8")), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stdin)
    argv = ["--repo", str(repo), "--path", REL, "--start", "2", "--end", "2"]
    if allow:
        argv.append("--allow-escape-level-change")
    return module.main(argv)


def test_literal_text_has_no_nbsp_and_no_newline() -> None:
    assert NBSP not in LITERAL
    assert NL not in LITERAL
    assert SIX in LITERAL
    assert LITERAL.count(BS) == 4


@pytest.mark.parametrize(
    "old_line",
    ["char *s = " + chr(34) + "x" + chr(34) + ";", "char *s = " + chr(34) + NBSP + chr(34) + ";"],
)
def test_worker_apply_writes_literal_backslash_sequences_verbatim(
    tmp_path: Path, old_line: str
) -> None:
    repo = _repo(tmp_path, old_line)

    result = _worker_apply(repo, LITERAL, allow=False, key="k-plain")

    assert result["ok"] is True, result
    assert (repo / REL).read_bytes() == _expected(LITERAL)


def test_worker_apply_with_allow_flag_writes_verbatim(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "char *s = " + chr(34) + "x" + chr(34) + ";")

    result = _worker_apply(repo, LITERAL, allow=True, key="k-allow")

    assert result["ok"] is True, result
    assert (repo / REL).read_bytes() == _expected(LITERAL)


def test_escape_guard_refuses_then_allow_flag_writes_verbatim(tmp_path: Path) -> None:
    # The old line already holds the doubled spelling; re-emitting it with one
    # backslash fewer is an escape-level change the guard must refuse, and the
    # documented opt-in must then write the single-backslash bytes untouched.
    doubled = "char *s = " + chr(34) + BS + BS + "u00A0" + chr(34) + ";"
    single = "char *s = " + chr(34) + SIX + chr(34) + ";"
    repo = _repo(tmp_path, doubled)

    refused = _worker_apply(repo, single, allow=False, key="k-refuse")

    assert refused["ok"] is False
    assert refused["reason"].startswith("semantic_edit_escape_level_changed")
    assert (repo / REL).read_bytes() == _expected(doubled)

    allowed = _worker_apply(repo, single, allow=True, key="k-allow-2")

    assert allowed["ok"] is True, allowed
    written = (repo / REL).read_bytes()
    assert written == _expected(single)
    assert NBSP.encode("utf-8") not in written
    assert written.count(BS.encode("ascii")) == 1


def test_escape_guard_gained_direction_refuses_then_allow_writes_verbatim(
    tmp_path: Path,
) -> None:
    single = "char *s = " + chr(34) + SIX + chr(34) + ";"
    doubled = "char *s = " + chr(34) + BS + BS + "u00A0" + chr(34) + ";"
    repo = _repo(tmp_path, single)

    refused = _worker_apply(repo, doubled, allow=False, key="k-refuse-2")

    assert refused["ok"] is False
    assert (repo / REL).read_bytes() == _expected(single)

    allowed = _worker_apply(repo, doubled, allow=True, key="k-allow-3")

    assert allowed["ok"] is True, allowed
    assert (repo / REL).read_bytes() == _expected(doubled)


def test_worker_one_shot_apply_writes_verbatim(tmp_path: Path) -> None:
    old_line = "char *s = " + chr(34) + "x" + chr(34) + ";"
    repo = _repo(tmp_path, old_line)

    result = _session(repo).apply_or_one_shot(
        new=LITERAL,
        idempotency_key="k-one-shot",
        file_path=REL,
        start_line=2,
        end_line=2,
        expected_first_line=old_line,
        expected_last_line=old_line,
    )

    assert result["ok"] is True, result
    assert (repo / REL).read_bytes() == _expected(LITERAL)


def test_manager_script_stdin_writes_literal_backslash_sequences_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path, "char *s = " + chr(34) + "x" + chr(34) + ";")

    code = _manager_apply(monkeypatch, repo, LITERAL + NL, allow=False)

    assert code == 0, capsys.readouterr().err
    assert (repo / REL).read_bytes() == _expected(LITERAL)


def test_manager_script_escape_guard_then_allow_flag_writes_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    doubled = "char *s = " + chr(34) + BS + BS + "u00A0" + chr(34) + ";"
    single = "char *s = " + chr(34) + SIX + chr(34) + ";"
    repo = _repo(tmp_path, doubled)

    refused = _manager_apply(monkeypatch, repo, single + NL, allow=False)

    assert refused == 1
    assert "semantic_edit_escape_level_changed" in capsys.readouterr().err
    assert (repo / REL).read_bytes() == _expected(doubled)

    allowed = _manager_apply(monkeypatch, repo, single + NL, allow=True)

    assert allowed == 0, capsys.readouterr().err
    written = (repo / REL).read_bytes()
    assert written == _expected(single)
    assert NBSP.encode("utf-8") not in written
