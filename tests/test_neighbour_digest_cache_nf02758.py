"""NF-2026-02758: per-test input-digest green cache for neighbour runs.

Every case runs ``run_neighbour_tests`` on a real tree under ``tmp_path`` (its own
repo, so its own store); only the pytest runner is a stand-in, recording the
tests each command asked for and answering green or red.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import neighbour_digest_cache as cache
from aiworkhub.worker_workspace import WorkspaceError

_ALPHA = "tests/test_alpha.py"
_BETA = "tests/test_beta.py"
_BETA_NODE = "tests/test_beta.py::test_b"
_TESTS = (_ALPHA, _BETA)
_SELECTION = neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=12)
_CARD = {"allowed_writes": [], "validation": ["python -m pytest tests/test_declared.py -q"]}
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "2 passed"}
_RED = {"returncode": 1, "timed_out": False, "stdout_tail": "boom"}
_LANE = {"validation_lane": "worker", "sandbox_backend": "windows_appcontainer"}
_HOST_LANE = {"validation_lane": "manager_host", "sandbox_backend": "vscode_lm_in_process"}

_FILES = {
    "pyproject.toml": "[tool.pytest.ini_options]\n",
    "src/pkg/__init__.py": "",
    "src/pkg/alpha.py": "A = 1\n",
    "src/pkg/beta.py": "B = 1\n",
    _ALPHA: "from pkg import alpha\n\n\ndef test_a():\n    assert alpha.A\n",
    _BETA: "from pkg import beta\n\n\ndef test_b():\n    assert beta.B\n",
}


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for relative, text in _FILES.items():
        _write(root, relative, text)
    return root


class _Runner:
    def __init__(self, row: dict[str, Any] = _GREEN) -> None:
        self.row = row
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        return [{"command": command, **self.row}]

    def ran(self) -> list[set[str]]:
        return [
            {token for token in command.split() if token.startswith("tests/")}
            for command in self.commands
        ]


def _run(
    repo: Path,
    *,
    selection: neighbours.NeighbourSelection = _SELECTION,
    route: dict[str, Any] | None = None,
    row: dict[str, Any] = _GREEN,
    **extra: Any,
) -> tuple[dict[str, Any], _Runner]:
    runner = _Runner(row)
    workspace = SimpleNamespace(repo=repo, path=repo, base_oid=None)
    evidence = neighbours.run_neighbour_tests(
        selection, _CARD, run=runner, workspace=workspace,
        route_metadata=dict(_LANE if route is None else route), **extra,
    )
    return evidence, runner


def _entries(repo: Path) -> list[Path]:
    store = cache.store_directory(repo)
    return sorted(store.glob("*.json")) if store.is_dir() else []


def test_a_second_run_on_an_unchanged_tree_runs_no_cacheable_entry(repo: Path) -> None:
    first, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]
    assert first[cache.DIGEST_CACHE_KEY] == {"hits": 0, "misses": 2, "reused": []}
    # Under the gitignored runtime store, one small file per key, no temp file left.
    store = repo / ".aiworkhub" / "runtime" / "neighbour_digest_cache"
    assert cache.store_directory(repo) == store
    assert len(_entries(repo)) == 2
    assert not [p for p in store.iterdir() if not p.name.endswith(".json")]

    second, runner = _run(repo)
    assert runner.commands == []  # nothing ran: every entry was a cached green
    assert second["passed"] is True
    assert second["selected"] == list(_TESTS)
    assert second["duration_seconds"] == 0.0
    assert second[cache.DIGEST_CACHE_KEY] == {"hits": 2, "misses": 0, "reused": list(_TESTS)}


def test_editing_one_closure_file_reruns_exactly_the_entries_whose_closure_holds_it(
    repo: Path,
) -> None:
    _run(repo)
    _write(repo, "src/pkg/alpha.py", "A = 2\n")
    evidence, runner = _run(repo)
    assert runner.ran() == [{_ALPHA}]
    assert evidence["selected"] == list(_TESTS)  # the full selection's evidence
    assert evidence[cache.DIGEST_CACHE_KEY] == {"hits": 1, "misses": 1, "reused": [_BETA]}
    # The new green result is recorded: a third run runs nothing.
    _third, runner = _run(repo)
    assert runner.commands == []


def test_a_package_init_in_the_closure_reruns_every_entry_importing_it(repo: Path) -> None:
    _run(repo)
    _write(repo, "src/pkg/__init__.py", "# changed\n")
    _evidence, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]


def test_the_entry_string_is_part_of_the_key(repo: Path) -> None:
    _run(repo)
    node = neighbours.NeighbourSelection(tests=(_ALPHA, _BETA_NODE), reason="", limit=12)
    evidence, runner = _run(repo, selection=node)
    assert runner.ran() == [{_BETA_NODE}]
    assert evidence[cache.DIGEST_CACHE_KEY]["reused"] == [_ALPHA]


def test_editing_pyproject_reruns_every_entry(repo: Path) -> None:
    _run(repo)
    _write(repo, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = \"-q\"\n")
    _evidence, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]


def test_a_conftest_on_the_path_reruns_every_entry_and_is_never_cached(repo: Path) -> None:
    _run(repo)
    _write(repo, "tests/conftest.py", "import pytest  # noqa: F401\n")
    evidence, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]
    # A conftest is a global invalidator in the closure: those entries always run.
    assert evidence[cache.DIGEST_CACHE_KEY] == {"hits": 0, "misses": 0, "reused": []}
    _again, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]


def test_a_different_lane_reruns_every_entry(repo: Path) -> None:
    _run(repo)
    _evidence, runner = _run(repo, route=_HOST_LANE)
    assert runner.ran() == [set(_TESTS)]
    other_backend = {**_LANE, "sandbox_backend": "linux_landlock"}
    _evidence, runner = _run(repo, route=other_backend)
    assert runner.ran() == [set(_TESTS)]
    # Each lane keeps its own green result.
    _evidence, runner = _run(repo, route=_HOST_LANE)
    assert runner.commands == []


def test_an_unknown_lane_neither_reads_nor_writes_the_cache(repo: Path) -> None:
    evidence, runner = _run(repo, route={})
    assert runner.ran() == [set(_TESTS)]
    assert cache.DIGEST_CACHE_KEY not in evidence
    assert _entries(repo) == []


def test_an_unknown_repo_neither_reads_nor_writes_the_cache(repo: Path) -> None:
    runner = _Runner()
    workspace = SimpleNamespace(path=repo, base_oid=None)
    evidence = neighbours.run_neighbour_tests(
        _SELECTION, _CARD, run=runner, workspace=workspace, route_metadata=dict(_LANE)
    )
    assert runner.ran() == [set(_TESTS)]
    assert cache.DIGEST_CACHE_KEY not in evidence
    assert _entries(repo) == []


def test_a_red_run_caches_nothing(repo: Path) -> None:
    with pytest.raises(WorkspaceError):
        _run(repo, row=_RED)
    assert _entries(repo) == []
    evidence, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]
    assert evidence[cache.DIGEST_CACHE_KEY]["hits"] == 0


def test_a_returned_run_that_is_not_green_for_an_entry_records_none_of_it() -> None:
    ran = [_ALPHA, _BETA]
    assert cache.green_entries({}, ran) == ran
    assert cache.green_entries({"base_red": {"nodes": [_ALPHA]}}, ran) == []
    assert cache.green_entries({"neighbour_flaky_rerun": {"nodes": [_ALPHA]}}, ran) == []
    assert cache.green_entries({neighbours.ENV_SKIPPED_KEY: [{"test": _ALPHA}]}, ran) == []
    assert cache.green_entries({"passed": False}, ran) == []
    assert cache.green_entries({"passed_neighbours": [_BETA]}, ran) == [_BETA]


def test_forced_tier_entries_always_run(repo: Path) -> None:
    for tier in ("invariant", "contract_gate", "referencing", "reach"):
        forced = neighbours.NeighbourSelection(
            tests=_TESTS, reason="", limit=12, **{tier: (_BETA,)}
        )
        _run(repo, selection=forced)
        evidence, runner = _run(repo, selection=forced)
        assert runner.ran() == [{_BETA}], tier
        assert evidence[cache.DIGEST_CACHE_KEY]["reused"] == [_ALPHA], tier


def test_a_corrupt_store_file_is_a_miss(repo: Path) -> None:
    _run(repo)
    first, second = _entries(repo)
    first.write_text("{not json", encoding="utf-8")
    # Well-formed JSON whose embedded key is not its own name is corrupt too.
    record = second.read_text(encoding="utf-8").replace('"key": "', '"key": "0')
    second.write_text(record, encoding="utf-8")
    evidence, runner = _run(repo)
    assert runner.ran() == [set(_TESTS)]
    assert evidence[cache.DIGEST_CACHE_KEY] == {"hits": 0, "misses": 2, "reused": []}
    # The green run rewrote both entries atomically: the next run runs nothing.
    _again, runner = _run(repo)
    assert runner.commands == []


def test_a_run_narrowed_by_the_cache_records_no_impact_shard(repo: Path) -> None:
    _run(repo)
    _write(repo, "src/pkg/alpha.py", "A = 3\n")
    evidence, runner = _run(repo, record_impact=True)
    assert runner.ran() == [{_ALPHA}]
    assert neighbours.IMPACT_RECORDER_ARG not in runner.commands[0]
    assert evidence["impact_recording_discarded"] == "partial_neighbour_run"
    assert neighbours.IMPACT_RECORDED_KEY not in evidence
    # Fully cached: still nothing recorded, and the evidence says why.
    cached, runner = _run(repo, record_impact=True)
    assert runner.commands == []
    assert cached["impact_recording_discarded"] == "partial_neighbour_run"


def test_the_store_is_bounded_by_an_entry_count_cap(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    for index in range(5):
        (store / f"{index:064x}.json").write_text("{}", encoding="utf-8")
    (store / ".tmp-x.part").write_text("", encoding="utf-8")
    assert cache._evict(store, cap=3) == 2
    assert len(list(store.glob("*.json"))) == 3
    assert (store / ".tmp-x.part").is_file()  # only entries are evicted
    assert cache.MAX_STORE_ENTRIES > 0


def test_a_store_that_refuses_a_temp_file_records_nothing_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("store refused")

    monkeypatch.setattr(cache.tempfile, "mkstemp", refuse)
    lookup = cache.CacheLookup(store=tmp_path / "store", keys={_ALPHA: "0" * 64})
    assert cache.record_green(lookup, {"passed": True}, [_ALPHA]) == 0
