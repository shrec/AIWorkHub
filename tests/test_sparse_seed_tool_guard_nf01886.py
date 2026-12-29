from __future__ import annotations

import ast
from pathlib import Path

from aiworkhub import worker_workspace

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE = _REPO_ROOT / "src" / "aiworkhub"
_HOOK = "src/aiworkhub/tool_guard_hook.py"


def _file_with_name_literals(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "with_name"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.endswith(".py")
        ):
            continue
        base = node.func.value
        if (
            isinstance(base, ast.Call)
            and isinstance(base.func, ast.Name)
            and base.func.id == "Path"
            and len(base.args) == 1
            and isinstance(base.args[0], ast.Name)
            and base.args[0].id == "__file__"
        ):
            names.add(node.args[0].value)
    return names


def test_support_tuple_names_the_tool_guard_hook_and_loaders_are_unchanged() -> None:
    assert _HOOK in worker_workspace._VALIDATION_WORKER_PACKAGE_SUPPORT
    assert "tool_guard_hook.py" not in {
        filename for _name, filename in worker_workspace.RUNTIME_LOADED_PACKAGE_SIBLINGS
    }


def test_sparse_seed_closure_includes_tool_guard_hook(tmp_path: Path) -> None:
    for relative, text in (
        ("src/aiworkhub/__init__.py", ""),
        ("src/aiworkhub/example.py", "VALUE = 1\n"),
        (_HOOK, "HOOK = 1\n"),
        ("tests/test_example.py", "def test_x():\n    assert True\n"),
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    card = {
        "allowed_writes": ["src/aiworkhub/example.py"],
        "validation": ["python -m pytest tests/test_example.py -q"],
    }

    _live, _support, seeded = worker_workspace._declared_workspace_seed_closure(
        tmp_path, card, ("src/aiworkhub/example.py",)
    )

    assert _HOOK in seeded


def _sibling_reads(package: Path) -> tuple[dict[str, str], int]:
    """``src/aiworkhub/<name>`` -> the module reading it, and how many modules read any.

    NF-2026-03371: the call names ``with_name``, so a module whose text lacks it is never
    parsed; a module that has it is parsed and judged exactly as before.
    """
    reads: dict[str, str] = {}
    scanned = 0
    for source in sorted(package.glob("*.py")):
        text = source.read_text(encoding="utf-8")
        if "with_name" not in text:
            continue
        names = _file_with_name_literals(ast.parse(text, filename=str(source)))
        scanned += bool(names)
        for name in names:
            reads[f"src/aiworkhub/{name}"] = source.name
    return reads, scanned


def test_every_with_name_sibling_read_in_the_package_is_seeded() -> None:
    support = set(worker_workspace._VALIDATION_WORKER_PACKAGE_SUPPORT)
    reached = support | set(
        worker_workspace._resolve_local_python_imports(_REPO_ROOT, tuple(sorted(support)))
    )
    reads, scanned = _sibling_reads(_PACKAGE)
    assert scanned, "the with_name scan found no sibling reads at all"
    unseeded = {name: source for name, source in reads.items() if name not in reached}
    assert not unseeded


def test_planted_with_name_sibling_read_is_found(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        "from pathlib import Path\nSIB = Path(__file__).with_name('planted_sibling.py')\n",
        encoding="utf-8",
    )
    (tmp_path / "plain.py").write_text("VALUE = 1\n", encoding="utf-8")
    reads, scanned = _sibling_reads(tmp_path)
    assert reads == {"src/aiworkhub/planted_sibling.py": "reader.py"}
    assert scanned == 1
