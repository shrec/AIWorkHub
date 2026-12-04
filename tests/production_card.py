"""RM-2026-00037: production-shaped task cards for tests.

Twice a risk-signal test passed only because it hand-wrote its card as a dict
in a shape production never stores: ``derive_risk_signals`` read a top-level
``task_type`` while ``core.create_task`` keeps it under ``project_context``.
This module is the single owner of "a card as production persists it": every
card it returns was created by the real ``core.create_task`` path inside an
initialised canonical repository and read back with ``task_store.get_task``.
Nothing here assembles a card dict by hand.

Use the session fixture ``production_cards`` (import it into the test module)
and call ``production_cards.card(**overrides)``; each distinct override shape
is created once per importing test module and handed out as a deep copy, so
parametrized tests never run ``create_task`` once per parameter.
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import core, task_store  # noqa: E402

CLAUDE_SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"
DEFAULT_ALLOWED_WRITES: tuple[str, ...] = ("src/example.py",)
DEFAULT_VALIDATION: tuple[str, ...] = ("python -m pytest -q",)
# A bound, not a tuning knob: a session that needs more distinct card shapes
# than this is building cards per parameter, which is what the cache prevents.
MAX_CACHED_SHAPES = 256


class ProductionCardError(RuntimeError):
    """core.create_task refused the requested shape, or the row is missing."""


def _claude_manager_identity() -> dict[str, str]:
    return {
        "provider": "claude",
        "session_id": CLAUDE_SESSION_ID,
        "window_id": "claude_vscode_123",
    }


def initialize_card_repository(root: Path) -> Path:
    """Create ``root`` and initialise its canonical task store."""

    root.mkdir(parents=True)
    result = task_store.initialize_repository(root)
    if not result.get("ok"):
        raise ProductionCardError(f"production_card_repo_init_failed:{result!r}")
    return root


def _create_kwargs(task_id: str, overrides: dict[str, Any]) -> dict[str, Any]:
    read_only = overrides.get("read_only", False) is True
    writes: list[str] = (
        [] if read_only else list(overrides.get("allowed_writes", DEFAULT_ALLOWED_WRITES))
    )
    kwargs: dict[str, Any] = {
        "task_id": task_id,
        "title": "Production-shaped test card",
        "runner": "claude_worker",
        "topic": "coding",
        "objective": "A card built through core.create_task for a test.",
        "acceptance": ["the card is persisted exactly as production stores it"],
        "allowed_writes": writes,
        "required_outputs": list(writes),
        "validation": list(DEFAULT_VALIDATION),
        "custom_template_escape": "audited_custom_unclassified",
    }
    kwargs.update(overrides)
    return kwargs


def create_production_card(root: Path, task_id: str, **overrides: Any) -> dict[str, Any]:
    """Create one card through ``core.create_task`` and return the stored row.

    ``overrides`` are passed straight to ``create_task`` (``allowed_writes``,
    ``task_type``, ``read_only``, ``validation``, ``risk_tier``,
    ``work_kind``, ...); every other argument gets a valid default. The
    manager identity and repository environment are patched only for the
    duration of the call, so nothing leaks into the calling test.
    """

    kwargs = _create_kwargs(task_id, overrides)
    with pytest.MonkeyPatch.context() as patch:
        # The MCP server and quality gate bind AIWORKHUB_REPO_ROOT to the
        # canonical repo; core.repo_root refuses a differing AIWORKHUB_REPO.
        patch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
        patch.setenv("AIWORKHUB_REPO", str(root))
        patch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
        patch.setattr(core, "_claude_manager_identity", _claude_manager_identity)
        result = core.create_task(**kwargs)
    if result.get("ok") is not True:
        raise ProductionCardError(
            f"create_task_refused:{result.get('stderr')!r}:overrides={overrides!r}"
        )
    card = task_store.get_task(root, task_id)
    if card is None:
        raise ProductionCardError(f"created_card_not_persisted:{task_id}")
    return card


class ProductionCardFactory:
    """Session-scoped builder: one ``create_task`` per distinct shape."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cards: dict[str, dict[str, Any]] = {}

    def card(self, **overrides: Any) -> dict[str, Any]:
        key = json.dumps(overrides, sort_keys=True, default=repr)
        cached = self._cards.get(key)
        if cached is None:
            if len(self._cards) >= MAX_CACHED_SHAPES:
                raise ProductionCardError(
                    f"production_card_shape_limit_exceeded:{MAX_CACHED_SHAPES}"
                )
            task_id = f"RM37_CARD_{len(self._cards) + 1:04d}"
            cached = create_production_card(self.root, task_id, **overrides)
            self._cards[key] = cached
        return copy.deepcopy(cached)


@pytest.fixture(scope="session")
def production_cards(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[ProductionCardFactory]:
    root = initialize_card_repository(
        tmp_path_factory.mktemp("production_card") / "repo"
    )
    yield ProductionCardFactory(root)
