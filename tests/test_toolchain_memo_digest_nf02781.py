"""NF-2026-02781: the validation memo is keyed by the toolchain registry's content digest.

Editing ``toolchains.json`` under a running server must miss the memo (so the new
``path_prepend`` is served on the next run); an unchanged registry still hits it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import toolchain_registry, worker_ai_tools_mcp
from aiworkhub.toolchain_registry import REGISTRY_RELATIVE_PATH, REGISTRY_SCHEMA_ID

CTX = SimpleNamespace(request_id="req-nf02781")
COMMAND_SHA = "c" * 64
CANDIDATE_SHA = "d" * 64


def _write_registry(repo: Path, prepend: str) -> None:
    path = repo / REGISTRY_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_id": REGISTRY_SCHEMA_ID,
        "toolchains": {
            "cc": {
                "executables": ["cc-nf02781"],
                "roots": [str(repo.parent / "toolroot")],
                "path_prepend": [prepend],
            }
        },
    }
    path.write_text(json.dumps(document), encoding="utf-8")


def _key(repo: Path) -> tuple[str, str, str, str]:
    return worker_ai_tools_mcp._validation_memo_key(
        CTX, COMMAND_SHA, CANDIDATE_SHA, repo
    )


@pytest.fixture(autouse=True)
def _clean_memo():
    worker_ai_tools_mcp._validation_memo_reset()
    yield
    worker_ai_tools_mcp._validation_memo_reset()


def test_edited_registry_misses_the_memo_and_new_path_prepend_is_served(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    old_dir = str(tmp_path / "old-bin")
    new_dir = str(tmp_path / "new-bin")
    _write_registry(repo, old_dir)
    old_key = _key(repo)
    worker_ai_tools_mcp._remember_validation_receipt(old_key, {"returncode": 0})
    assert old_key in worker_ai_tools_mcp._VALIDATION_MEMO

    _write_registry(repo, new_dir)  # same candidate bytes, same command
    new_key = _key(repo)

    assert new_key != old_key
    assert new_key[:3] == old_key[:3]
    assert new_key not in worker_ai_tools_mcp._VALIDATION_MEMO
    # The launch path reads the registry fresh, so the miss serves the new PATH.
    toolchain = toolchain_registry.load_registry(repo).for_executable("cc-nf02781")
    assert toolchain is not None
    assert toolchain.path_prepend == (new_dir,)


def test_unchanged_registry_still_hits_the_memo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_registry(repo, str(tmp_path / "bin"))
    key = _key(repo)
    worker_ai_tools_mcp._remember_validation_receipt(key, {"returncode": 0})

    assert _key(repo) == key
    assert _key(repo) in worker_ai_tools_mcp._VALIDATION_MEMO
    assert key[2] == CANDIDATE_SHA  # candidate digest stays at index 2


def test_registry_digest_absent_and_content_addressed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert toolchain_registry.registry_digest(repo) == "absent"
    _write_registry(repo, str(tmp_path / "a"))
    first = toolchain_registry.registry_digest(repo)
    assert first not in ("absent", "")
    assert toolchain_registry.registry_digest(repo) == first
    (repo / REGISTRY_RELATIVE_PATH).unlink()
    assert toolchain_registry.registry_digest(repo) == "absent"


def test_unreadable_registry_never_repeats_a_digest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = repo / REGISTRY_RELATIVE_PATH
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x" * (toolchain_registry.MAX_REGISTRY_BYTES + 1))
    first = toolchain_registry.registry_digest(repo)
    second = toolchain_registry.registry_digest(repo)
    assert first.startswith("unreadable:")
    assert first != second
