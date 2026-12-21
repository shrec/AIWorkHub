"""NF-2026-02913: a predecessor too large to inline reaches the worker as a readable file."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_research_prompt as research_prompt  # noqa: E402
from aiworkhub import promotion_merge  # noqa: E402
from aiworkhub import rework_overlay_packet  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

BIG = "src/big.txt"
MID = "src/mid.txt"
SMALL = "src/small.txt"
PATHS = (BIG, MID, SMALL)
BEGIN = "REWORK_BASE_DRIFT_CONFLICTS_JSON:\n"
END = "\nEND_REWORK_BASE_DRIFT_CONFLICTS_JSON"
BASE = "".join(f"line-{index}\n" for index in range(1, 9)).encode("utf-8")
MAIN = BASE.replace(b"line-1\n", b"canonical-1\n", 1)


def _pred(pad_lines: int) -> bytes:
    pad = "".join(f"pad-{index:06d}\n" for index in range(pad_lines)).encode("utf-8")
    return BASE.replace(b"line-1\n", b"predecessor-1\n", 1) + pad


PRED = {
    BIG: _pred(7_500),  # ~82 KiB: over the 64 KiB notice store bound
    MID: _pred(1_900),  # ~21 KiB: inlined in the notice, over the prompt bound
    SMALL: _pred(0),
}


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=False,
    )


def _commit(repo: Path, files: dict[str, bytes], message: str) -> None:
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        assert _git(repo, "add", relative).returncode == 0
    assert _git(repo, "commit", "-q", "-m", message).returncode == 0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    root = tmp_path / "parent"
    root.mkdir(parents=True)
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Readable Predecessor Tests").returncode == 0
    assert _git(root, "config", "core.autocrlf", "false").returncode == 0
    _commit(root, {"README.md": b"base\n", **{path: BASE for path in PATHS}}, "base")
    return root


def _seed(repo: Path) -> tuple[worker_workspace.WorkerWorkspace, dict[str, object]]:
    """The predecessor edits line 1 of every path; canonical edits it too."""
    card = {"allowed_writes": list(PATHS)}
    predecessor = worker_workspace.create_workspace(repo, "readable-pred", card, "validation")
    try:
        for path, content in PRED.items():
            (predecessor.path / path).write_bytes(content)
        rework: dict[str, object] = {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": "readable-pred",
            "task_id": "task-1",
            "claim_epoch": 1,
            "workspace": predecessor.as_metadata(),
            "changed_path_hashes": {path: _sha(content) for path, content in PRED.items()},
        }
        _commit(repo, {path: MAIN for path in PATHS}, "canonical drift")
        successor = worker_workspace.create_workspace(
            repo, "readable-succ", {**card, "rework_predecessor": rework}, "validation"
        )
        return successor, rework
    finally:
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def _packet(
    successor: worker_workspace.WorkerWorkspace, rework: dict[str, object]
) -> dict[str, object]:
    def writer(path: Path, packet: dict[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(packet), encoding="utf-8")

    keys = ("request_id", "task_id", "changed_path_hashes")
    card = {"rework_predecessor": {key: rework[key] for key in keys}}
    _path, packet = rework_overlay_packet.materialize_worker_rework_overlay(
        successor, "task-1", card, worker_workspace.materialize_rework_overlay,
        writer, worker_workspace.WorkspaceError, lambda *_a, **_k: "task-1",
    )
    assert packet is not None
    return packet


def _block(prompt: str) -> dict[str, object]:
    start = prompt.index(BEGIN) + len(BEGIN)
    return json.loads(prompt[start:prompt.index(END, start)])


def test_oversized_predecessor_is_written_readable_and_named_in_the_prompt(repo: Path) -> None:
    successor, rework = _seed(repo)
    try:
        for path in PATHS:
            assert (successor.path / path).read_bytes() == MAIN
        root = rework_overlay_packet.rework_conflict_predecessor_root(successor.home)
        for path, content in PRED.items():
            copy = root.joinpath(*path.split("/"))
            assert copy.read_bytes() == content
        # The copies live in the request HOME root, outside the worktree and
        # outside task_mcp_worker_runtime (which the worker sandbox refuses).
        assert root.resolve().is_relative_to(successor.home.resolve())
        assert not root.resolve().is_relative_to(successor.path.resolve())
        runtime = (successor.home / "task_mcp_worker_runtime").resolve()
        assert not root.resolve().is_relative_to(runtime)

        packet = _packet(successor, rework)
        notice = packet["base_drift_conflicts"]
        assert isinstance(notice, dict)
        assert "rework_deltas" not in notice["instruction"]
        records = {item["path"]: item for item in notice["records"]}
        assert records[BIG]["truncated"] is True
        assert records[MID]["truncated"] is False  # inline in the notice ...
        for path in PATHS:  # ... and every record still names its copy
            readable = Path(records[path]["predecessor_path"])
            assert _sha(readable.read_bytes()) == records[path]["predecessor_sha256"]

        card = {
            "allowed_writes": list(PATHS),
            "validation": ["python -m pytest tests/test_x.py -q"],
            "rework_predecessor": rework,
        }
        conflicts = research_prompt.rework_conflicts_for_launch(card, packet)
        prompt = research_prompt.build_worker_prompt(
            task_id="task-1", runner="claude_opus", topic="needfix", card=card,
            rework_conflicts=conflicts,
        )
        block = _block(prompt)
        instruction = str(block["instruction"])
        assert "rework_deltas" not in instruction and "blob" not in instruction
        assert "predecessor_path" in instruction
        entries = {entry["path"]: entry for entry in block["conflicts"]}  # type: ignore[union-attr]
        for path in (BIG, MID):
            entry = entries[path]
            assert entry["truncated"] is True
            assert "content_text" not in entry and "content_base64" not in entry
            readable = Path(entry["predecessor_path"])
            assert readable.resolve().is_relative_to(successor.home.resolve())
            assert _sha(readable.read_bytes()) == entry["predecessor_sha256"] == _sha(PRED[path])
            assert readable.read_bytes() == PRED[path]
        small = entries[SMALL]
        assert small["truncated"] is False
        assert small["content_text"] == PRED[SMALL].decode("utf-8")
        assert "predecessor_path" not in small
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


def _record(path: str, content: bytes) -> dict[str, object]:
    return rework_overlay_packet.rework_conflict_record(path, "content", b"base\n", content)


def test_inline_records_are_unchanged_and_stale_copies_are_never_named(tmp_path: Path) -> None:
    small = b"small\n"
    big = b"b" * 40_000
    located = rework_overlay_packet.materialize_rework_conflict_predecessors(
        tmp_path, [_record("a.py", small), _record("pkg/b.py", big)]
    )
    bounded = rework_overlay_packet.bound_rework_conflict_records(located, 1_000)
    entries = {entry["path"]: entry for entry in bounded}
    assert entries["a.py"] == {
        "path": "a.py",
        "kind": "content",
        "base_sha256": _sha(b"base\n"),
        "predecessor_sha256": _sha(small),
        "content_text": "small\n",
        "truncated": False,
    }
    assert entries["pkg/b.py"]["truncated"] is True
    assert Path(entries["pkg/b.py"]["predecessor_path"]).read_bytes() == big

    # A copy that no longer hashes to predecessor_sha256 is dropped, not named.
    Path(entries["pkg/b.py"]["predecessor_path"]).write_bytes(b"tampered")
    again = rework_overlay_packet.bound_rework_conflict_records(located, 1_000)
    stale = {entry["path"]: entry for entry in again}["pkg/b.py"]
    assert stale["truncated"] is True and "predecessor_path" not in stale


@pytest.mark.parametrize("path", ["../escape.py", "/abs.py", "a\\b.py", "C:/x.py", "a/../b.py"])
def test_unsafe_paths_refuse_by_name(tmp_path: Path, path: str) -> None:
    with pytest.raises(ValueError, match="^rework_conflict_predecessor_path_invalid"):
        rework_overlay_packet.materialize_rework_conflict_predecessors(
            tmp_path, [_record(path, b"x\n")]
        )


def test_unverifiable_bytes_refuse_and_the_notice_raises_by_name(tmp_path: Path) -> None:
    tampered = {**_record("t.py", b"real\n"), "content_base64": "Zm9yZ2VkCg=="}
    with pytest.raises(ValueError, match="^rework_conflict_predecessor_digest_mismatch"):
        rework_overlay_packet.materialize_rework_conflict_predecessors(tmp_path, [tampered])
    with pytest.raises(
        worker_workspace.WorkspaceError, match="^rework_conflict_predecessor_failed"
    ):
        promotion_merge.write_rework_conflict_notice(tmp_path, {"t.py": ""}, [tampered])


def test_a_readable_path_outside_the_predecessor_root_is_never_read(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"secret\n")
    digest = hashlib.sha256(b"secret\n").hexdigest()
    assert rework_overlay_packet._verified_predecessor_path(str(outside), digest) is None
    inside = tmp_path / rework_overlay_packet.REWORK_CONFLICT_PREDECESSOR_DIR / "secret.txt"
    inside.parent.mkdir()
    inside.write_bytes(b"secret\n")
    assert rework_overlay_packet._verified_predecessor_path(str(inside), digest) == str(inside)
