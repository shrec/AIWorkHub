"""NF-2026-02619: the recorder's worker shards land wherever the tree lets them.

Measured: a recording run whose tree the validation sandbox grants ``read_execute`` only
(``_run_appcontainer_validation``) raised inside each xdist worker's
``pytest_sessionfinish`` and left no shard, so the map froze. The recorder now writes its
worker shards to the run's temp when the tree cannot hold them
(:func:`test_impact_recorder.fallback_shard_directory`), and the controller's complete
session merges them from there. The tree's shard directory is made uncreatable here (a
file in its place: chmod is denied in the sandbox), the same ``OSError`` the read-only
grant raises.

NF-2026-02979: a complete merge consumes exactly the session shards it read; a partial
session leaves them, and the controller clears any leftover once at the next session start.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
for _place in (_HERE.parent / "src", _HERE):
    if str(_place) not in sys.path:
        sys.path.insert(0, str(_place))

from aiworkhub import test_impact_recorder as recorder  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402
from test_test_impact_nf02054 import ALPHA, BETA, _FILES, _record  # noqa: E402

CORE = "src/app/core.py"


def _plain_tree(path: Path) -> Path:
    """The NF-2026-02054 fixture files without a git checkout: recording needs none."""
    for relative, text in _FILES.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return path


def _decoded(payload: bytes) -> dict[str, dict[str, Any]]:
    data = json.loads(payload)
    objects = data["objects"]
    return {
        nodeid: {**row, "code": sorted(objects[index] for index in row["code"])}
        for nodeid, row in data["tests"].items()
    }


def _block_tree_shards(tree: Path) -> Path:
    """A file where the tree's shard directory would go: creating it raises, like a read-only tree."""
    blocked = recorder.shard_directory(tree)
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("not a directory\n", encoding="utf-8")
    return blocked


def _fallback_root(tree: Path) -> Path:
    return recorder.fallback_shard_directory(tree).parent


def test_the_fallback_directory_uses_userprofile_without_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert recorder.fallback_shard_directory(tmp_path / "tree").is_relative_to(tmp_path)


# --- the release cut's complete session still rewrites the map -----------------------------


def test_a_complete_session_merge_rewrites_the_map_from_the_temp_shards(tmp_path: Path) -> None:
    tree = _plain_tree(tmp_path / "repo")
    _block_tree_shards(tree)
    try:
        payload = _record(tree, "2")
    finally:
        shutil.rmtree(_fallback_root(tree), ignore_errors=True)
    rows = _decoded(payload)
    assert {ALPHA, BETA} <= set(rows)
    assert json.loads(payload)["digests"][CORE] == tis.content_digest((tree / CORE).read_bytes())


def test_path_digests_refuses_a_path_outside_the_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "inside.txt").write_text("in", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    digests = recorder._path_digests(root, ["inside.txt", "missing.txt"])
    assert set(digests) == {"inside.txt", "missing.txt"}
    for bad in ("../secret.txt", str(secret)):
        with pytest.raises(recorder.RecorderError, match="shard_path_outside_root"):
            recorder._path_digests(root, [bad])


# --- NF-2026-02979: session shards are consumed by a complete merge only --------------------


def _fake_read(seen: list[list[str]], gaps: frozenset[str] = frozenset()) -> Any:
    def read(shards: list[Path]) -> SimpleNamespace:
        seen.append([shard.name for shard in shards])
        return SimpleNamespace(rows={}, files={}, gaps=set(gaps), import_time=set(), import_reads={})

    return read


def _session_shards(root: Path, *names: str) -> Path:
    directory = recorder.shard_directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("{}", encoding="utf-8")
    return directory


def _shard_names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob("*.json"))


def test_a_complete_merge_deletes_the_session_shards_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = _session_shards(tmp_path, "gw0.json", "gw1.json")
    nested = shards / "nested"
    nested.mkdir()
    (nested / "tree.json").write_text("{}", encoding="utf-8")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen))

    result = recorder.merge_shards(tmp_path)

    assert result.reason is None and result.map_path is not None, result
    assert result.map_path.is_file()
    assert seen == [["gw0.json", "gw1.json"]]
    assert _shard_names(shards) == []
    assert (nested / "tree.json").is_file()  # a subdirectory is untouched


def test_a_partial_merge_leaves_the_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = _session_shards(tmp_path, "gw0.json", "gw1.json")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen, frozenset({"stopped"})))

    result = recorder.merge_shards(tmp_path)

    assert result.map_path is None and result.reason is not None, result
    assert _shard_names(shards) == ["gw0.json", "gw1.json"]
    assert recorder.merge_shards(tmp_path / "empty").reason == "no_shards"


def test_a_stale_shard_of_an_earlier_session_is_never_merged_into_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = _session_shards(tmp_path, "gw3.json")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen, frozenset({"stopped"})))
    assert recorder.merge_shards(tmp_path).map_path is None  # the earlier session was partial
    assert _shard_names(shards) == ["gw3.json"]  # ...and left its shard

    def configure(worker_id: str | None) -> Any:
        plugin = recorder.ImpactRecorder(tmp_path, None)
        config = SimpleNamespace(
            pluginmanager=SimpleNamespace(get_plugin=lambda _name: plugin),
            option=SimpleNamespace(basetemp=None),
        )
        if worker_id is not None:
            config.workerinput = {
                "workerid": worker_id, recorder.SHARD_DIRECTORY_INPUT: str(shards),
            }
        recorder.pytest_configure(config)
        return plugin

    configure("gw0")  # an xdist worker joins the controller's session: nothing is cleared
    assert _shard_names(shards) == ["gw3.json"]
    configure(None)  # the controller starting a later session clears the leftover once
    assert _shard_names(shards) == []

    (shards / "gw0.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen))
    recorder.merge_shards(tmp_path)

    assert seen == [["gw3.json"], ["gw0.json"]]
