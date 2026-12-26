"""Calls and reads through an imported repository module are linked, exactly.

On this repository 96 % of the calls written ``module.f()`` and 43 % of the
calls of an imported name had no target, so ``impact`` and ``calls`` missed
most callers. The causes, each pinned below: ``from . import m`` recorded one
dot too many; a caller over 25,000 tokens was never read; ``m`` also matched
``test_m`` and so was ambiguous; a re-export was not followed; and an
incremental build looked again only at renamed functions. An index that was
updated must equal one built from nothing.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from test_cpp_resolver_incremental_nf02011 import _new_repo, _write
from test_sg_resolvers_incremental_nf02021 import _edges

CORE = """\
LIMIT = 3


def work():
    return 1


class Box:
    @classmethod
    def make(cls):
        return cls()
"""
CALLER = """\
import json

import core as script_core
import only_here
import pkg.core as p
from pkg import core as c, public_fn, star_fn
from pkg.core import Box, work as w


def run():
    p.work()
    c.work()
    w()
    public_fn()
    star_fn()
    Box.make()
    json.loads("1")
    only_here.hidden()
    script_core.work()
    p.late()
    return c.LIMIT


def passes():
    register(w)


def shadowed(p):
    return p.work()
"""
TREE = {
    "pkg/__init__.py": "from .core import work as public_fn\nfrom .star import *\n",
    "pkg/core.py": CORE,
    "pkg/star.py": "def star_fn():\n    return 2\n",
    "pkg/json.py": "def loads(text):\n    return text\n",
    "pkg/only_here.py": "def hidden():\n    return 4\n",
    "pkg/sibling.py": (
        "from . import core\nfrom .core import work\n\n\n"
        "def run():\n    core.work()\n    work()\n    return core.LIMIT\n"
    ),
    "tests/test_core.py": "LIMIT = 9\n\n\ndef work():\n    return 0\n",
    "tools/core.py": "def work():\n    return 5\n",
    "use/caller.py": CALLER,
    "use/big.py": (
        "from pkg import core\n\nROWS = [\n" + "    1, 1, 1, 1, 1, 1, 1, 1, 1, 1,\n" * 1_500
        + "]\n\n\ndef run():\n    return core.work()\n"
    ),
}


def _repo(tmp_path: Path, name: str, tree: dict[str, str]) -> Path:
    repo = _new_repo(tmp_path, name)
    for rel, text in tree.items():
        _write(repo, rel, text)
    sg.build_index(repo, incremental=False)
    return repo


def _links(repo: Path, rel: str, text: str) -> dict[str, str]:
    """The target of every call and read in ``rel``, by its source line."""

    lines = text.splitlines()
    return {
        lines[int(edge[5]) - 1].strip().removeprefix("return "): edge[4]
        for edge in _edges(repo)
        if edge[0] == rel and edge[1] in ("calls", "references")
        and edge[3] in lines[int(edge[5]) - 1]
    }


def test_every_import_form_reaches_the_one_definition_it_names(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "forms", TREE)

    links = _links(repo, "use/caller.py", CALLER.replace("return p.work()", "p.work() "))
    assert links == {
        "p.work()": "",  # The last one: a parameter named like the import.
        "c.work()": "pkg/core.py.work",
        "w()": "pkg/core.py.work",
        "public_fn()": "pkg/core.py.work",
        "star_fn()": "pkg/star.py.star_fn",
        "Box.make()": "pkg/core.py.Box.make",
        'json.loads("1")': "",  # The standard library, not pkg/json.py.
        "only_here.hidden()": "",  # Inside a package it is ``pkg.only_here``.
        "script_core.work()": "tools/core.py.work",
        "p.late()": "",
        "c.LIMIT": "pkg/core.py.LIMIT",
        "register(w)": "pkg/core.py.work",
    }
    callers = {
        (row["caller_file"], row["caller_symbol"].rsplit(".", 1)[-1])
        for row in sg.analytics_query(repo, "calls", "work", 64, target="pkg/core.py")["incoming_calls"]
    }
    assert callers == {
        ("use/caller.py", "run"), ("use/big.py", "run"), ("pkg/sibling.py", "run"),
    }
    assert _links(repo, "pkg/sibling.py", TREE["pkg/sibling.py"]) == {
        "core.work()": "pkg/core.py.work",
        "work()": "pkg/core.py.work",
        "core.LIMIT": "pkg/core.py.LIMIT",
    }


READER = """\
import functools
from pathlib import Path

from pkg.core import Box

try:
    from pkg.core import LIMIT
except ImportError:
    from core import LIMIT

if functools:
    from pkg.core import work
else:
    work = None

TOP = 1


def reads(arg: Box = LIMIT, where: Path = None):
    from pkg.star import star_fn as inside
    register(work)
    TABLE.get(1)
    register(local_fn)
    register(inside)
    work()
    return TOP


def hidden(LIMIT, rows):
    work = 2
    pairs = work, LIMIT
    return [TOP for TOP in rows], lambda Box: Box


def nested():
    def inner():
        return LIMIT
    try:
        return inner
    except Box:
        return None


def changes():
    global TOP
    TOP = TOP + 1


def local_fn():
    return 1


from pkg.core import TABLE
"""


def test_a_name_read_without_a_call_is_linked_too(tmp_path: Path) -> None:
    """A constant, a function passed as a value, a class in ``except``.

    Only calls and ``module.NAME`` were recorded, so 521 of 525 imported
    constants had no reader and a changed constant looked unused.
    """

    core = CORE + "\n\nTABLE = {}\n"
    repo = _repo(tmp_path, "reads", {
        "pkg/__init__.py": "", "pkg/core.py": core, "pkg/star.py": TREE["pkg/star.py"],
        "use/reader.py": READER,
    })

    reads = {
        (edge[2].partition("reader.py.")[2], edge[1], edge[3]): edge[4]
        for edge in _edges(repo) if edge[0] == "use/reader.py" and edge[1] in ("calls", "references")
    }
    assert {key: target for key, target in reads.items() if target} == {
        ("reads", "references", "Box"): "pkg/core.py.Box",
        ("reads", "references", "LIMIT"): "pkg/core.py.LIMIT",
        ("reads", "references", "work"): "pkg/core.py.work",
        ("reads", "calls", "work"): "pkg/core.py.work",
        ("reads", "references", "TABLE"): "pkg/core.py.TABLE",
        ("reads", "references", "local_fn"): "use/reader.py.local_fn",
        ("reads", "references", "inside"): "pkg/star.py.star_fn",
        ("reads", "references", "TOP"): "use/reader.py.TOP",
        ("nested", "references", "Box"): "pkg/core.py.Box",
        ("nested.inner", "references", "LIMIT"): "pkg/core.py.LIMIT",
        ("changes", "references", "TOP"): "use/reader.py.TOP",
    }
    assert not [key for key in reads if key[0] == "hidden" or key[2] == "Path"]

    # The replies say so: by name for the one definition, and in all three modes.
    readers = [
        {"caller_symbol": f"use/reader.py.{name}", "caller_file": "use/reader.py", "line": line}
        for name, line in (("nested.inner", 37), ("reads", 19))
    ]
    for reply in (
        sg.analytics_query(repo, "calls", "LIMIT", 64),
        sg.analytics_query(repo, "calls", "LIMIT", 64, target="pkg/core.py"),
        sg.impact(repo, "LIMIT"),
    ):
        assert reply["query_symbol"]["resolved"] == "pkg/core.py.LIMIT"
        assert sorted(reply["incoming_reads"], key=str) == readers
        assert reply["incoming_reads_total"] == 2
    dependents = sg.deps_query(repo, "LIMIT")["dependent_edges"]
    assert {row["src_qualname"] for row in dependents} == {row["caller_symbol"] for row in readers}
    assert "incoming_reads" not in sg.analytics_query(repo, "calls", "make", 64)
    unused = sg.analytics_query(repo, "deadmethods", "", 64, target="use/reader.py")
    assert "local_fn" not in str(unused["analysis"]["findings"])


# (what changes, {path: new text or None for a deleted file}, use/caller.py line, its target)
STEPS = [
    ("a function is added", {"pkg/core.py": CORE + "\n\ndef late():\n    return 6\n"},
     "p.late()", "pkg/core.py.late"),
    ("a function is deleted", {"pkg/core.py": CORE.replace("def work", "def works")},
     "public_fn()", ""),
    ("it comes back", {"pkg/core.py": CORE}, "public_fn()", "pkg/core.py.work"),
    ("a class loses a method", {"pkg/core.py": CORE.replace("def make", "def build")},
     "Box.make()", ""),
    ("a class regains it", {"pkg/core.py": CORE}, "Box.make()", "pkg/core.py.Box.make"),
    ("a constant is deleted", {"pkg/core.py": CORE.replace("LIMIT = 3\n", "")}, "c.LIMIT", ""),
    ("a constant comes back", {"pkg/core.py": CORE}, "c.LIMIT", "pkg/core.py.LIMIT"),
    ("a re-export moves", {
        "pkg/moved.py": "def work():\n    return 7\n",
        "pkg/__init__.py": "from .moved import work as public_fn\nfrom .star import *\n",
    }, "public_fn()", "pkg/moved.py.work"),
    ("a second module takes the name", {"alt/pkg/core.py": CORE}, "register(w)", ""),
    ("the second module goes", {"alt/pkg/core.py": None}, "register(w)", "pkg/core.py.work"),
    ("a star import loses its module", {"pkg/star.py": None}, "star_fn()", ""),
    ("the package stops re-exporting", {"pkg/__init__.py": ""}, "public_fn()", ""),
    ("the target module goes", {"pkg/core.py": None}, "Box.make()", ""),
]


@pytest.mark.parametrize("single_file", [False, True], ids=["build", "index_file"])
def test_an_updated_index_equals_a_fresh_one(tmp_path: Path, single_file: bool) -> None:
    tree = dict(TREE)
    repo = _repo(tmp_path, "updated", tree)
    for number, (what, change, line, target) in enumerate(STEPS):
        for rel, text in change.items():
            if text is None:
                del tree[rel]
                (repo / rel).unlink()
            else:
                tree[rel] = text
                _write(repo, rel, text)
            if single_file and text is None:
                sg.remove_file(repo, rel)
            elif single_file:
                sg.index_file(repo, rel, hashlib.sha256((repo / rel).read_bytes()).hexdigest())
        if not single_file:
            sg.build_index(repo, incremental=True)

        assert _links(repo, "use/caller.py", CALLER)[line] == target, what
        fresh = _repo(tmp_path, f"fresh{number}", tree)
        assert set(_edges(repo)) ^ set(_edges(fresh)) == set(), what
        assert len(_edges(repo)) == len(_edges(fresh)), what
        shutil.rmtree(fresh, ignore_errors=True)


def _revisions(repo: Path) -> dict[str, str]:
    conn = sqlite3.connect(sg.resolve_db_path(repo))
    try:
        rows = dict(conn.execute("SELECT file_path, build_revision FROM files"))
        last = conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()[0]
    finally:
        conn.close()
    return {**rows, "last_build": json.loads(last)["build_revision"]}


def test_an_older_runtime_continues_a_newer_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two windows of one repository, one not reloaded since an upgrade.

    Each used to rebuild the other's 1.5 GB index whole at every refresh.
    """

    own = sg.BUILD_REVISION
    series, _, number = own.rpartition(".v")
    newer, older = (f"{series}.v{int(number) + step}" for step in (1, -1))
    tree = {rel: TREE[rel] for rel in ("pkg/core.py", "pkg/sibling.py", "tools/core.py")}
    monkeypatch.setattr(sg, "BUILD_REVISION", newer)
    repo = _repo(tmp_path, "shared", tree)
    monkeypatch.setattr(sg, "BUILD_REVISION", own)

    assert sg.build_index(repo, incremental=True).files_changed == 0
    _write(repo, "tools/core.py", "def work():\n    return 6\n")
    assert sg.build_index(repo, incremental=True).files_changed == 1
    assert _revisions(repo) == {
        "pkg/core.py": newer, "pkg/sibling.py": newer, "tools/core.py": own, "last_build": newer,
    }

    # The newer runtime redoes only the row the older one wrote ...
    monkeypatch.setattr(sg, "BUILD_REVISION", newer)
    assert sg.build_index(repo, incremental=True).files_changed == 1
    assert set(_revisions(repo).values()) == {newer}
    # ... and an older index is still rebuilt, as is another series' index.
    for recorded in (older, "aiworkhub.source_graph.other.v99", f"{series}.vnext", None):
        assert not sg.revision_is_current(recorded), recorded
    monkeypatch.setattr(sg, "BUILD_REVISION", f"{series}.v{int(number) + 2}")
    assert sg.build_index(repo, incremental=True).files_changed == len(tree)
