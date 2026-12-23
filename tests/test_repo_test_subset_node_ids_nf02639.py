"""NF-2026-02639: the repo_test_subset recipe accepts pytest node ids."""

from __future__ import annotations

import subprocess

from aiworkhub.recipes import repo_test_subset as recipe


def test_node_id_is_checked_by_its_file_and_reaches_pytest(monkeypatch, tmp_path, capsys):
    (tmp_path / "test_x.py").write_text("def test_y(): pass\n", encoding="utf-8")
    monkeypatch.setattr(recipe.common, "REPO_ROOT", tmp_path)
    seen: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "1 passed\n", "")

    monkeypatch.setattr(recipe.subprocess, "run", fake_run)

    recipe.main(["--paths", "test_x.py::test_y"])
    assert seen[-1][-1] == "test_x.py::test_y"

    recipe.main(["--paths", "absent.py::test_y"])
    assert len(seen) == 1
    assert "path_not_found" in capsys.readouterr().out
