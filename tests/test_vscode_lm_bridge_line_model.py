from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import semantic_edit, task_store, vscode_lm_bridge

_CASES: dict[str, bytes] = {
    "lf_trailing": b"one\ntwo\n",
    "lf_no_trailing": b"one\ntwo",
    "empty": b"",
    "crlf": b"one\r\ntwo\r\n",
    "crlf_no_trailing": b"one\r\ntwo",
    "bare_cr": b"one\rtwo\rthree\r",
    "vertical_tab": b"one\x0btwo\x0bthree",
    "form_feed": b"one\x0ctwo\x0cthree",
    "fs_x1c": b"one\x1ctwo\x1cthree",
    "gs_x1d": b"one\x1dtwo\x1dthree",
    "rs_x1e": b"one\x1etwo\x1ethree",
    "nel_u0085": "one\u0085two\u0085three".encode("utf-8"),
    "line_separator_u2028": "one\u2028two\u2028three".encode("utf-8"),
    "paragraph_separator_u2029": "one\u2029two\u2029three".encode("utf-8"),
    "mixed": b"a\rb\nc\x0bd\r\ne\x0cf",
    "only_newlines": b"\n\n\n",
}


def _create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: object):
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(tmp_path / "bridge"))
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    request_id = "0" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    for name, data in _CASES.items():
        (workspace / f"{name}.txt").write_bytes(data)
    return vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="bounded",
        model="glm-5.2",
        timeout_seconds=30,
        **kwargs,
    )


def test_path_contract_line_count_equals_semantic_edit_line_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _create(
        tmp_path,
        monkeypatch,
        allowed_writes=[f"{name}.txt" for name in _CASES],
    )
    contracts = json.loads(request.request_path.read_text(encoding="utf-8"))[
        "path_contracts"
    ]
    for name, data in _CASES.items():
        expected = len(semantic_edit._split_lines(data.decode("utf-8")))  # noqa: SLF001
        assert contracts[f"{name}.txt"]["line_count"] == expected, name


def test_path_contract_line_count_ignores_non_lf_separators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _create(
        tmp_path,
        monkeypatch,
        allowed_writes=["bare_cr.txt", "crlf.txt", "empty.txt", "lf_no_trailing.txt"],
    )
    contracts = json.loads(request.request_path.read_text(encoding="utf-8"))[
        "path_contracts"
    ]
    assert contracts["bare_cr.txt"]["line_count"] == 1
    assert contracts["crlf.txt"]["line_count"] == 2
    assert contracts["empty.txt"]["line_count"] == 0
    assert contracts["lf_no_trailing.txt"]["line_count"] == 2


def test_source_graph_mode_lines_is_refused_by_name_with_served_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(vscode_lm_bridge.BridgeError) as excinfo:
        _create(
            tmp_path,
            monkeypatch,
            allowed_writes=[],
            source_graph_request={"mode": "lines", "query": "1-10"},
        )
    message = str(excinfo.value)
    assert message != "bridge_source_graph_request_invalid"
    assert "lines" in message
    for served in vscode_lm_bridge.SOURCE_GRAPH_MODES:
        assert served in message


def test_source_graph_served_mode_is_still_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _create(
        tmp_path,
        monkeypatch,
        allowed_writes=[],
        source_graph_request={"mode": "focus", "query": "bootstrap"},
    )
    assert request.request_path.is_file()
