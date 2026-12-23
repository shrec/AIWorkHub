"""NF-2026-03076: the per-file savepoints of one build nest in one transaction.

``with conn:`` opens no transaction, so the first ``SAVEPOINT sg_write_<i>``
used to be the outermost one and its RELEASE a full commit with an fsync: a
cold index paid one disk sync per file, and a build that died mid-merge had
already published part of itself.

Run: python3 -m pytest -q tests/test_source_graph_merge_one_transaction_nf03076.py
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

from test_source_graph_fts_self_repair import (  # noqa: E402
    _repo_with_index,
    _stop_daemons,  # noqa: F401 -- autouse fixture
    sg,
)


class _BuildDied(BaseException):
    """Not an ``Exception``: no per-file containment may swallow it."""


@pytest.mark.parametrize("incremental", [True, False])
def test_a_build_that_dies_mid_merge_publishes_none_of_its_files(
    tmp_path, monkeypatch, incremental
):
    root = _repo_with_index(tmp_path, "one_transaction")
    for name in ("alpha", "beta"):
        (root / f"{name}.py").write_text(
            f"def {name}_renamed():\n    return 1\n", encoding="utf-8"
        )
    real_connect = sqlite3.connect
    releases: list[bool] = []

    class _DyingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            cursor = super().execute(sql, *args)
            if str(sql).startswith("RELEASE sg_write_"):
                releases.append(self.in_transaction)
                if len(releases) == 2:
                    raise _BuildDied
            return cursor

    def connect(*args, **kwargs):
        kwargs.setdefault("factory", _DyingConnection)
        return real_connect(*args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        with pytest.raises(_BuildDied):
            sg.build_index(root, incremental=incremental)

    # A RELEASE that leaves the transaction open committed nothing.
    assert releases == [True, True]
    assert sg.focus(root, "alpha_marker", budget=8)["matches"]
    assert sg.focus(root, "beta_marker", budget=8)["matches"]

    sg.build_index(root, incremental=incremental)
    assert sg.focus(root, "alpha_renamed", budget=8)["matches"]
    assert sg.focus(root, "beta_renamed", budget=8)["matches"]
