"""NF-2026-03015: an installed runtime that lags canonical sources says so."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import runtime_generation  # noqa: E402


def _installed(tmp_path: Path, files: dict[str, bytes]) -> Path:
    package = tmp_path / "gs" / "runtime" / "generations" / "G1" / "runtime" / "aiworkhub"
    package.mkdir(parents=True)
    for name, data in files.items():
        (package / name).write_bytes(data)
    return package / "core.py"


def _canonical(tmp_path: Path, files: dict[str, bytes]) -> Path:
    repo = tmp_path / "repo"
    package = repo / "src" / "aiworkhub"
    package.mkdir(parents=True)
    for name, data in files.items():
        (package / name).write_bytes(data)
    return repo


def test_matching_sources_report_nothing_even_with_crlf(tmp_path):
    module = _installed(tmp_path, {"__init__.py": b"", "core.py": b"a = 1\r\nb = 2\r\n"})
    repo = _canonical(tmp_path, {"__init__.py": b"", "core.py": b"a = 1\nb = 2\n"})
    assert runtime_generation.source_lag(module, repo) is None
    assert "source_lag" not in runtime_generation.status(module, repo)


def test_differing_and_missing_sources_are_counted_with_five_paths_at_most(tmp_path):
    names = [f"m{index}.py" for index in range(7)]
    canonical = {"__init__.py": b"", "core.py": b"new\n", **{n: b"x\n" for n in names}}
    module = _installed(tmp_path, {"__init__.py": b"", "core.py": b"old\n"})
    repo = _canonical(tmp_path, canonical)
    lag = runtime_generation.source_lag(module, repo)
    assert lag is not None
    assert lag["count"] == 8
    assert lag["paths"] == ["core.py", "m0.py", "m1.py", "m2.py", "m3.py"]
    assert "runtime_source_lag" in str(lag["warning"])
    assert runtime_generation.status(module, repo)["source_lag"] == lag


def test_other_repositories_and_dev_checkouts_add_nothing(tmp_path):
    module = _installed(tmp_path, {"core.py": b"old\n"})
    other = tmp_path / "other"
    (other / "src").mkdir(parents=True)
    assert runtime_generation.source_lag(module, other) is None
    repo = _canonical(tmp_path, {"__init__.py": b"", "core.py": b"new\n"})
    dev = repo / "src" / "aiworkhub" / "core.py"
    assert runtime_generation.source_lag(dev, repo) is None
    assert "source_lag" not in runtime_generation.status(dev, repo)


def test_digest_is_cached_by_path_mtime_and_size(tmp_path, monkeypatch):
    module = _installed(tmp_path, {"__init__.py": b"", "core.py": b"old\n"})
    repo = _canonical(tmp_path, {"__init__.py": b"", "core.py": b"old\n"})
    assert runtime_generation.source_lag(module, repo) is None

    def refuse(*_a, **_k):
        raise AssertionError("an unchanged file must not be re-read")

    monkeypatch.setattr("builtins.open", refuse)
    assert runtime_generation.source_lag(module, repo) is None
    monkeypatch.undo()

    module.write_bytes(b"changed and longer\n")
    lag = runtime_generation.source_lag(module, repo)
    assert lag is not None and lag["paths"] == ["core.py"]
