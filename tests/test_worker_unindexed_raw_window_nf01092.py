"""Worker file mode serves a confined raw window for unindexed targets (NF-2026-01092).

An OpenCode worker's native read is denied (graph-first), so worker
``source_graph_query`` mode="file" is its only read path.  When Source Graph
cannot serve the exact target (not found / not yet indexed / excluded, or a
file in a declared card read root outside the index) the shared worker tool
answers a bounded raw text window labelled
``retrieval_reason="fallback:unindexed_raw_window"``.  The window is confined
to the card worktree or a declared read root, honours ``deny_read`` and refuses
link escapes, binary content and oversize files with stable reasons.  Indexed
files keep the canonical payload.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aiworkhub import repository_state
from aiworkhub import runtime_adapters
from aiworkhub import source_graph
from aiworkhub import worker_ai_tools_mcp as w

_INDEXED = "src/indexed_nf01092.py"
_INDEXED_BODY = b"def indexed_symbol_nf01092():\n    return 'canonical'\n"
_RAW = w.UNINDEXED_RAW_WINDOW_REASON


@pytest.fixture(autouse=True)
def _isolated_caches():
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()
    yield
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()


def _ctx(tmp_path: Path, *, contract: dict | None = None) -> w.WorkerToolContext:
    authority = tmp_path / "authority"
    workspace = tmp_path / "workspace"
    for root in (authority, workspace):
        (root / _INDEXED).parent.mkdir(parents=True, exist_ok=True)
        (root / _INDEXED).write_bytes(_INDEXED_BODY)
    repository_state.bootstrap_repository(authority)
    repository_state.bootstrap_repository(workspace)
    source_graph.build_index(authority, incremental=False)
    contract_path = None
    if contract is not None:
        contract_path = tmp_path / "home" / "worker_contract.json"
        contract_path.parent.mkdir(parents=True, exist_ok=True)
        contract_path.write_text(json.dumps(contract), encoding="utf-8")
    return w.WorkerToolContext(
        task_id="nf01092-task",
        runner="opencode",
        topic="task_mcp",
        request_id="nf01092-request",
        repo=workspace,
        authority_repo=authority,
        source_graph_targets=(_INDEXED,),
        allowed_writes=(_INDEXED,),
        session_topic="task_mcp",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        contract_packet_path=contract_path,
    )


def _file(ctx: w.WorkerToolContext, target: str, query: str | None = None) -> dict:
    return w.source_graph_query(
        ctx, mode="file", query=query or target, target=target, budget=16,
    )


def _content(reply: dict) -> dict:
    assert reply["ok"] is True, reply
    content = reply["content"]
    return content if isinstance(content, dict) else json.loads(content)


def _row(reply: dict) -> dict:
    matches = _content(reply)["matches"]
    assert len(matches) == 1, matches
    return matches[0]


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:  # capability probe
        pytest.skip(f"symlink creation unsupported here: {exc}")


def _lines(count: int) -> bytes:
    return "".join(f"set(LINE_{n} {n})\n" for n in range(1, count + 1)).encode()


def test_unindexed_worktree_file_is_served_as_head_window(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "CMakeLists.txt").write_bytes(_lines(600))

    reply = _file(ctx, "CMakeLists.txt")
    assert reply["retrieval_reason"] == _RAW
    # A fallback never counts as a live Source Graph hit.
    assert reply["hit_count"] == 0
    assert reply["fallback_hit_count"] == 1
    row = _row(reply)
    assert row["file_path"] == "CMakeLists.txt"
    assert row["retrieval_reason"] == _RAW
    assert row["preview"].startswith("set(LINE_1 1)\n")
    assert row["source_preview_line_start"] == 1
    assert row["source_preview_total_lines"] == 600
    assert row["preview_truncated"] is True
    end = row["source_preview_line_end"]
    assert end < 600
    assert row["source_preview_next_window"] == {
        "mode": "file", "target": "CMakeLists.txt",
        "query": f"{end + 1}-{end + source_graph.FILE_NEXT_WINDOW_LINES}",
    }


def test_unindexed_worktree_file_serves_exact_start_end_window(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    data = _lines(600)
    (ctx.repo / "cmake").mkdir()
    (ctx.repo / "cmake" / "deps.cmake").write_bytes(data)

    reply = _file(ctx, "cmake/deps.cmake", "450-452")
    assert reply["retrieval_reason"] == _RAW
    row = _row(reply)
    expected = source_graph.ranged_text_preview(data.decode(), (450, 452))
    assert row["preview"] == expected["source_preview"]
    assert "set(LINE_450 450)\n" in row["preview"]
    assert row["source_preview_line_start"] == expected["source_preview_line_start"]
    assert row["source_preview_line_end"] == expected["source_preview_line_end"]


@pytest.mark.parametrize(
    ("target", "query"),
    [
        # NF-2026-01098: the path:START-END query spelling file mode accepts.
        ("cmake/deps.cmake", "cmake/deps.cmake:450-452"),
        # A target carrying the window, outside source_graph_targets, so the
        # scope itself keeps the suffix and must be split before the read.
        ("cmake/deps.cmake:450-452", "cmake/deps.cmake:450-452"),
        ("cmake/deps.cmake:450-452", "cmake/deps.cmake"),
    ],
)
def test_unindexed_worktree_file_serves_path_suffixed_window(
    tmp_path: Path, target: str, query: str,
) -> None:
    ctx = _ctx(tmp_path)
    data = _lines(600)
    (ctx.repo / "cmake").mkdir()
    (ctx.repo / "cmake" / "deps.cmake").write_bytes(data)

    reply = _file(ctx, target, query)
    assert reply["retrieval_reason"] == _RAW
    row = _row(reply)
    expected = source_graph.ranged_text_preview(data.decode(), (450, 452))
    assert row["file_path"] == "cmake/deps.cmake"
    assert row["preview"] == expected["source_preview"]
    assert "set(LINE_450 450)\n" in row["preview"]
    assert "set(LINE_1 1)\n" not in row["preview"]
    assert row["source_preview_line_start"] == expected["source_preview_line_start"]
    assert row["source_preview_line_end"] == expected["source_preview_line_end"]
    assert "source_preview_next_window" not in row


def test_small_unindexed_file_is_served_whole(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    data = b'{"key": "value_nf01092"}'
    (ctx.repo / "data.json").write_bytes(data)
    row = _row(_file(ctx, "data.json"))
    assert row["preview"] == data.decode()
    assert row["preview_truncated"] is False
    assert "source_preview_next_window" not in row
    # NF-2026-01098: a whole file that fits the head carries no window metadata.
    assert "source_preview_line_start" not in row
    assert "source_preview_line_end" not in row


def test_read_root_file_is_served(tmp_path: Path) -> None:
    root = tmp_path / "external_root"
    (root / "sub").mkdir(parents=True)
    target = root / "sub" / "toolchain.cmake"
    target.write_bytes(b"set(READ_ROOT_MARKER_NF01092 1)\n")
    ctx = _ctx(tmp_path, contract={"card": {"read_roots": [str(root)]}})

    reply = _file(ctx, str(target))
    assert reply["retrieval_reason"] == _RAW
    row = _row(reply)
    assert "READ_ROOT_MARKER_NF01092" in row["preview"]
    assert row["file_path"] == str(target).replace("\\", "/")


def test_absolute_path_outside_every_read_root_stays_refused(tmp_path: Path) -> None:
    outside = tmp_path / "not_a_root" / "x.cmake"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"OUTSIDE_MARKER_NF01092\n")
    ctx = _ctx(tmp_path, contract={"read_roots": [str(tmp_path / "external_root")]})
    reply = _file(ctx, str(outside))
    assert reply["ok"] is False
    assert "path_outside_repo" in json.dumps(reply)
    assert "OUTSIDE_MARKER_NF01092" not in json.dumps(reply)


def test_deny_read_refuses_worktree_and_read_root_files(tmp_path: Path) -> None:
    root = tmp_path / "external_root"
    root.mkdir()
    (root / "secret.cfg").write_bytes(b"ROOT_SECRET_NF01092\n")
    ctx = _ctx(tmp_path, contract={
        "card": {"read_roots": [str(root)], "deny_read": ["secret*"]},
    })
    (ctx.repo / "secret.txt").write_bytes(b"TREE_SECRET_NF01092\n")

    for target, marker in (
        ("secret.txt", "TREE_SECRET_NF01092"),
        (str(root / "secret.cfg"), "ROOT_SECRET_NF01092"),
    ):
        reply = _file(ctx, target)
        text = json.dumps(reply)
        assert reply["ok"] is False, reply
        assert "card_deny_read:secret*" in text
        assert marker not in text


def test_symlink_escape_is_refused_in_worktree(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"ESCAPED_MARKER_NF01092\n")
    _symlink_or_skip(ctx.repo / "link.txt", outside)

    reply = _file(ctx, "link.txt")
    content = _content(reply)
    assert content.get("raw_window_refused") == "path_escape"
    assert reply.get("retrieval_reason") != _RAW
    assert "ESCAPED_MARKER_NF01092" not in json.dumps(reply)


def test_symlink_escape_is_refused_in_read_root(tmp_path: Path) -> None:
    root = tmp_path / "external_root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"ESCAPED_MARKER_NF01092\n")
    _symlink_or_skip(root / "link.cmake", outside)
    ctx = _ctx(tmp_path, contract={"read_roots": [str(root)]})

    reply = _file(ctx, str(root / "link.cmake"))
    assert _content(reply).get("raw_window_refused") == "path_escape"
    assert "ESCAPED_MARKER_NF01092" not in json.dumps(reply)


def test_dotdot_escape_from_read_root_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "external_root"
    root.mkdir()
    (tmp_path / "outside.txt").write_bytes(b"ESCAPED_MARKER_NF01092\n")
    ctx = _ctx(tmp_path, contract={"read_roots": [str(root)]})

    reply = _file(ctx, str(root) + "/../outside.txt")
    assert reply["ok"] is False
    assert "ESCAPED_MARKER_NF01092" not in json.dumps(reply)


def _directory_link_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    try:  # capability probe: an NTFS junction needs no symlink privilege
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError) as exc:
        pytest.skip(f"directory link creation unsupported here: {exc}")


def test_directory_link_escape_is_refused_in_worktree(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "leak.cmake").write_bytes(b"ESCAPED_MARKER_NF01092\n")
    _directory_link_or_skip(ctx.repo / "vendored", outside)

    reply = _file(ctx, "vendored/leak.cmake")
    assert _content(reply).get("raw_window_refused") == "path_escape"
    assert reply.get("retrieval_reason") != _RAW
    assert "ESCAPED_MARKER_NF01092" not in json.dumps(reply)


def test_confinement_names_stable_reasons(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.txt").write_bytes(b"ok\n")
    assert w._confined_regular_file(root, "../x")[1] == "path_escape"
    assert w._confined_regular_file(root, "a\x00b")[1] == "path_escape"
    assert w._confined_regular_file(root, "missing.txt")[1] == "not_found"
    assert w._confined_regular_file(root, "ok.txt")[1] == ""


def test_binary_file_is_refused(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "blob.dat").write_bytes(b"BINARY_MARKER\x00\x01\x02")
    reply = _file(ctx, "blob.dat")
    assert _content(reply).get("raw_window_refused") == "binary_content"
    assert "BINARY_MARKER" not in json.dumps(reply)


def test_oversize_file_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(w, "MAX_UNINDEXED_RAW_WINDOW_FILE_BYTES", 64)
    (ctx.repo / "big.txt").write_bytes(b"OVERSIZE_MARKER " * 16)
    reply = _file(ctx, "big.txt")
    assert _content(reply).get("raw_window_refused") == "file_too_large"
    assert "OVERSIZE_MARKER" not in json.dumps(reply)


def test_indexed_file_keeps_the_canonical_payload(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    reply = _file(ctx, _INDEXED)
    assert reply.get("retrieval_reason") != _RAW
    content = _content(reply)
    assert "raw_window_refused" not in content
    row = content["matches"][0]
    assert row["kind"] == "file"
    assert row.get("retrieval_reason") is None
    assert "indexed_symbol_nf01092" in json.dumps(content)


def test_opencode_native_read_stays_denied() -> None:
    permission = runtime_adapters.opencode_worker_permission_contract()
    deny = runtime_adapters.OPENCODE_PERMISSION_DENY
    assert permission["*"] == deny
    for tool in ("read", "edit", "write", "patch"):
        assert permission.get(tool, permission["*"]) == deny
