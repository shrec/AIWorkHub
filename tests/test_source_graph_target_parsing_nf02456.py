"""NF-2026-02456: a file-path ``target`` is a file scope, never a bogus symbol.

``body``/``function``/``slice`` with ``target=scripts/census_x_v1.py`` used to
split the path at its last dot, resolve the tail ``py`` as a symbol selector and
answer with an unrelated ``py()`` from a test file.  Separately, file mode with
``query="tests/x.py 120-185"`` and no target answered ``not_found``.  These
tests drive the MCP surface (``worker_ai_tools_mcp.source_graph_query``).
"""

from __future__ import annotations

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.repository_state import bootstrap_repository
from source_graph_content_helpers import content_payload

CENSUS_FILE = "scripts/census_x_v1.py"
MISC_FILE = "tests/test_misc.py"
JOIN_A = "pkg/surface_a.py"
JOIN_B = "pkg/surface_b.py"
RANGE_FILE = "tests/x.py"


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="repo")
    files = {
        CENSUS_FILE: "def main():\n    return 'census'\n",
        MISC_FILE: "def py():\n    return 'unrelated'\n",
        JOIN_A: "def surface_join(a):\n    return 'a'\n",
        JOIN_B: "def surface_join(b):\n    return 'b'\n",
        RANGE_FILE: "".join(f"x_{index} = {index}\n" for index in range(1, 241)),
    }
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    sg.build_index(root, incremental=False)
    return root


def _ctx(repo, name):
    w._CACHE.clear()
    return w.WorkerToolContext(
        task_id=f"t-{name}",
        runner="r",
        topic="topic",
        request_id=f"req-{name}",
        repo=repo,
        authority_repo=repo,
        # No focus list: the declared-target rescue must not hide a wrong answer.
        source_graph_targets=(),
        session_topic="topic",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
    )


def _query(repo, name, **kwargs):
    kwargs.setdefault("budget", 16)
    return w.source_graph_query(_ctx(repo, name), **kwargs)


def _files(payload):
    return [str(match["file_path"]) for match in payload.get("matches", [])]


def test_file_target_returns_the_files_symbol_not_the_extension_tail(repo):
    reply = _query(repo, "main", mode="body", query="main", target=CENSUS_FILE)
    assert reply["ok"] is True, reply
    payload = content_payload(reply)
    assert payload["query"] == "main"
    assert _files(payload) == [CENSUS_FILE]
    assert "census" in payload["matches"][0]["source"]
    assert MISC_FILE not in _files(payload)
    assert reply["query"] == "main"
    assert "resolution_note" not in reply


@pytest.mark.parametrize("mode", ["body", "function", "slice"])
def test_file_target_disambiguates_a_name_defined_in_two_files(repo, mode):
    for wanted in (JOIN_A, JOIN_B):
        reply = _query(
            repo, f"{mode}-{wanted[-4]}", mode=mode, query="surface_join", target=wanted,
        )
        assert reply["ok"] is True, reply
        payload = content_payload(reply)
        files = _files(payload)
        assert files, payload
        assert files[0] == wanted
        assert set(files) == {wanted}


@pytest.mark.parametrize("mode", ["body", "function", "slice"])
def test_file_target_without_the_symbol_fails_closed(repo, mode):
    reply = _query(repo, f"closed-{mode}", mode=mode, query="py", target=CENSUS_FILE)
    assert reply["ok"] is True, reply
    # Never another file's symbol.  body/function return nothing; slice keeps
    # its file-scoped neighborhood of the target file itself.
    if mode != "slice":
        assert reply["hit_count"] == 0
    assert set(_files(content_payload(reply))) <= {CENSUS_FILE}
    assert MISC_FILE not in _files(content_payload(reply))


@pytest.mark.parametrize("mode", ["body", "function"])
@pytest.mark.parametrize(
    "target", [f"{CENSUS_FILE}.main", "scripts.census_x_v1.main"],
)
def test_file_symbol_selector_still_resolves(repo, mode, target):
    reply = _query(repo, f"sel-{mode}", mode=mode, query="main", target=target)
    assert reply["ok"] is True, reply
    assert reply["hit_count"] >= 1
    assert _files(content_payload(reply)) == [CENSUS_FILE]


def test_selector_forms_never_tail_split_a_non_file_prefix(repo):
    assert w._selector_forms(CENSUS_FILE, repo) == [CENSUS_FILE]
    assert w._selector_forms("scripts/missing_mod.thing", repo) == ["scripts/missing_mod.thing"]
    assert w._selector_forms(f"{CENSUS_FILE}.main", repo) == [f"{CENSUS_FILE}.main", "main"]
    assert w._selector_forms("Klass.method", repo) == ["Klass.method", "method"]


def test_dotted_target_that_is_no_file_and_no_symbol_is_never_tail_split(repo):
    reply = _query(
        repo, "nodot", mode="body", query="py", target="scripts/census_x_v1.nomain",
    )
    assert reply["ok"] is True, reply
    assert reply["hit_count"] == 0
    assert MISC_FILE not in _files(content_payload(reply))


def test_a_differing_resolved_symbol_carries_a_resolution_note(repo):
    reply = _query(
        repo, "note", mode="body", query="entry", target=f"{CENSUS_FILE}.main",
    )
    assert reply["ok"] is True, reply
    assert _files(content_payload(reply)) == [CENSUS_FILE]
    note = reply["resolution_note"]
    assert note["requested"] == "entry"
    assert note["resolved"] == "main"
    assert note["via"] == "target_selector"


def test_a_resolved_symbol_equal_to_the_query_carries_no_note(repo):
    # The selector names the very symbol the caller asked for: nothing differs.
    reply = _query(
        repo, "same", mode="body", query="main", target=f"{CENSUS_FILE}.main",
    )
    assert reply["ok"] is True, reply
    assert _files(content_payload(reply)) == [CENSUS_FILE]
    assert "resolution_note" not in reply


def test_file_mode_trailing_range_without_target_matches_the_target_form(repo):
    split = _query(repo, "split", mode="file", query=f"{RANGE_FILE} 120-185")
    explicit = _query(repo, "explicit", mode="file", query="120-185", target=RANGE_FILE)
    assert split["ok"] is True and explicit["ok"] is True, (split, explicit)
    assert split["hit_count"] >= 1
    assert split["content_sha256"] == explicit["content_sha256"]
    assert content_payload(split) == content_payload(explicit)
    assert "x_120 = 120" in str(content_payload(split))
    assert split["resolution_note"] == {
        "requested": f"{RANGE_FILE} 120-185",
        "resolved": "120-185",
        "target": RANGE_FILE,
        "via": "query_path_range_split",
    }
    assert "resolution_note" not in explicit


def test_file_mode_without_a_trailing_range_keeps_todays_behaviour(repo):
    plain = _query(repo, "plain", mode="file", query=RANGE_FILE)
    assert plain["ok"] is True, plain
    assert plain["hit_count"] >= 1
    assert "resolution_note" not in plain
    prose = _query(repo, "prose", mode="file", query="see the notes 120-185")
    assert "resolution_note" not in prose
