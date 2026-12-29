"""NF-2026-03371: the package-walking guards of the ``source_inventory`` contract-tier rule.

Each test here reads every ``src/aiworkhub`` module as data, so no import edge links a
changed module to it. ``CONTRACT_TIER_RULES`` names this file, so any change under
``src/aiworkhub/*.py`` runs it. Three single-walk guards moved here from larger files so
the rule does not have to run those files whole.
"""

from __future__ import annotations

import ast
import importlib
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

autolaunch = importlib.import_module("aiworkhub.dependency_autolaunch")
storage_retention = importlib.import_module("aiworkhub.storage_retention")


def test_leased_connection_wrapper_is_defined_once_and_used_by_consumers() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"
    definitions: list[str] = []
    factories: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "_LeasedConnection":
                definitions.append(rel)
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "factory":
                    continue
                value = kw.value
                if (
                    isinstance(value, ast.Attribute)
                    and value.attr == "_LeasedConnection"
                    and isinstance(value.value, ast.Name)
                    and value.value.id == "db_writer"
                ):
                    factories.append(rel)
    assert definitions == ["db_writer.py"]
    # ``task_store.py`` joined this list with NF-2026-00846: its ``_connect`` is
    # the one write-capable opener every direct caller reaches (task_engine's
    # settlement paths, learning_commit_store, process_launcher_accept_review),
    # so leasing it there is what removed the last unserialized writers.
    assert factories == [
        "callback_store.py",
        "core.py",
        "review_lifecycle.py",
        "review_orchestrator.py",
        "task_store.py",
    ]


def test_no_source_module_still_references_lane_c() -> None:
    package = Path(storage_retention.__file__).resolve().parent
    offenders = [
        path.relative_to(package).as_posix()
        for path in sorted(package.rglob("*.py"))
        for needle in ("cleanup_accepted_artifacts", "_artifact_gc")
        if needle in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_discover_parses_only_the_modules_that_can_mint_a_reason(monkeypatch) -> None:
    """At most one parse per module that names LaunchRejected or is a listed producer,
    and the same mapping as an unfiltered scan of every module."""
    package_root = SRC / "aiworkhub"
    listed = {module for module, _function in autolaunch.LAUNCH_DENIAL_DECISION_PRODUCERS}
    listed |= {name for name, _ in autolaunch.LAUNCH_DENIAL_RAISE_PRODUCERS if "*" not in name}
    candidates = Counter(
        text
        for path in sorted(package_root.rglob("*.py"))
        for text in [path.read_text(encoding="utf-8")]
        if "LaunchRejected" in text or path.name in listed
    )
    parsed: list[str] = []
    real_parse = ast.parse

    def counting_parse(source, *args, **kwargs):
        parsed.append(source)
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    filtered = autolaunch.discover_launch_denial_reasons(package_root)
    parses = Counter(parsed)
    assert sum(parses.values()) <= sum(candidates.values())
    assert not (parses - candidates), "a module outside the candidates was parsed"

    monkeypatch.setattr(autolaunch, "_may_declare_denial", lambda *_args: True)
    unfiltered = autolaunch.discover_launch_denial_reasons(package_root)
    assert len(filtered) > 90, f"denial scan collapsed to {len(filtered)} reasons"
    assert filtered == unfiltered


def test_a_planted_unclassified_launch_rejected_reason_is_named(tmp_path: Path) -> None:
    """A candidate that mints a reason the registry does not classify is named by the scan.

    fab508a0 shipped a LaunchRejected reason that nothing classified, and the classification
    test stayed red since; this pins that the scan names such a reason, so the guard fails.
    """
    package = tmp_path / "aiworkhub"
    package.mkdir()
    (package / "planted_producer.py").write_text(
        "from x import LaunchRejected\n"
        "def go():\n"
        "    raise LaunchRejected('brand_new_unclassified_reason: planted')\n",
        encoding="utf-8",
    )
    assert autolaunch.unclassified_denial_reasons(package) == {
        "brand_new_unclassified_reason": ("planted_producer.py:3",)
    }


def test_every_launch_denial_reason_in_the_codebase_is_classified():
    """Anti-drift: a new launch-denial reason must be claimed or disclaimed.

    A hand-maintained tuple fell 1.7% behind production because nothing failed
    when a new reason appeared.  This enumerates the declared producers from
    source, so an unclassified denial is visible instead of silently absent.
    """
    package_root = SRC / "aiworkhub"
    discovered = autolaunch.discover_launch_denial_reasons(package_root)
    # Guard against a vacuous pass: a renamed producer must not turn this test
    # into an assertion over an empty scan.
    assert len(discovered) > 90, f"denial scan collapsed to {len(discovered)} reasons"
    for anchor in (
        "collision_guard_failed",
        "runner_adapter_mismatch",
        "quality_review_binding_required",
        "card_scoped_identity_mismatch",
        "validation_only_replay_predecessor_mismatch",
    ):
        assert anchor in discovered, f"{anchor} not discovered by the producer scan"

    unclassified = autolaunch.unclassified_among(discovered)
    assert unclassified == {}, (
        "launch-denial reasons the dependency registry neither claims as "
        "deterministic nor disclaims as transient: "
        + ", ".join(
            f"{reason} ({'; '.join(sites)})" for reason, sites in unclassified.items()
        )
    )
