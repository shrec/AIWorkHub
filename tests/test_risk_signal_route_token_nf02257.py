"""NF-2026-02257: a UI router/link change is not an authority boundary."""

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

from aiworkhub.quality_evidence import derive_risk_signals


@pytest.fixture(scope="module")
def card(production_cards):  # noqa: F811
    # A validated code card, as create_task stores it.
    return production_cards.card()


def test_flutter_router_and_link_change_is_not_authority_boundary(card) -> None:
    signals = derive_risk_signals(
        card,
        [
            "lib/router.dart",
            "lib/features/account/account_screen.dart",
            "lib/routes/settings_routes.dart",
        ],
    )
    assert "authority_boundary" not in signals


def test_route_path_token_still_marks_authority_boundary(card) -> None:
    for path in ("src/aiworkhub/manager_route.py", "src/routing/table.py"):
        assert "authority_boundary" in derive_risk_signals(card, [path]), path


def test_other_authority_markers_unchanged(card) -> None:
    assert "authority_boundary" in derive_risk_signals(card, ["src/app/policy.py"])
