"""An editable install's untracked ``*.egg-info`` is never an impact dependency.

A fresh validation worktree has no egg-info, so a recorded digest of
``src/aiworkhub.egg-info/entry_points.txt`` made ~6000 tests stale on every accept;
its content is derived from ``pyproject.toml``, which already forces the full suite.
"""

from aiworkhub.test_impact_select import is_ignored


def test_egg_info_paths_are_ignored():
    assert is_ignored("src/aiworkhub.egg-info/entry_points.txt")
    assert is_ignored("pkg.egg-info/PKG-INFO")


def test_sources_and_lookalikes_are_not_ignored():
    assert not is_ignored("src/aiworkhub/core.py")
    assert not is_ignored("docs/egg-info.md")
    assert not is_ignored("pyproject.toml")
