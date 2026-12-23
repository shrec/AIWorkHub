from __future__ import annotations

import inspect
import json

import pytest

from aiworkhub import core, process_launcher, server, skill_registry
from aiworkhub.task_templates import (
    CANONICAL_MINIMALITY_CONTRACT,
    PROVENANCE_SCHEMA_ID,
    REGISTRY_VERSION,
    SCHEMA_ID,
    TEMPLATE_IDS,
    TEMPLATE_SPECS,
    TaskTemplateError,
    _custom_escape_provenance,
    skill_task_family,
    expand_template,
    template_provenance_payload,
    template_full_id,
)


def test_task_create_forwards_required_output_exception_contract(monkeypatch):
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)

    result = server.aiworkhub_task_create(
        task_id="TASK_REQUIRED_OUTPUT_MCP",
        title="Preserve accepted evidence",
        runner="codex_worker",
        topic="coding",
        objective="Update readiness without rewriting accepted evidence.",
        acceptance=["Evidence stays valid."],
        allowed_writes=["out/evidence.json", "out/READY.md"],
        required_outputs=["out/evidence.json", "out/READY.md"],
        allow_empty_required_outputs=["out/READY.md"],
        allow_unchanged_required_outputs=["out/evidence.json"],
        validation=["python -m pytest -q"],
    )

    assert result == {"ok": True}
    assert captured["allow_empty_required_outputs"] == ["out/READY.md"]
    assert captured["allow_unchanged_required_outputs"] == ["out/evidence.json"]


# The frozen task-create contract, in order. Adding a name here is a deliberate,
# reviewed act; the assertion below stays an exact ordered equality, so removing
# or reordering a parameter still fails, and so does an unreviewed addition.
_TASK_CREATE_CONTRACT = [
    "task_id",
    "title",
    "runner",
    "topic",
    "objective",
    "acceptance",
    "allowed_writes",
    "forbidden",
    "required_outputs",
    "allow_empty_required_outputs",
    "allow_unchanged_required_outputs",
    "validation",
    "priority",
    "task_type",
    "depends_on",
    "read_first",
    "immutable_inputs",
    "read_only",
    "max_live_tokens",
    "work_kind",
    "validation_roles",
    "risk_tier",
    # NF-2026-01101: a declared difficulty drives the worker effort tier.
    "difficulty",
]

# The skill selection vocabulary a card may declare. It is listed separately
# because it is not hand-maintained evidence: the positive control below
# derives the same set from ``core.create_task`` and fails if the two drift.
_TASK_CREATE_SKILL_VOCABULARY = [
    "skill_task_family",
    "skill_stage",
    "skill_triggers",
    "skill_applicability",
    "skill_path_scope",
]

# ``echo_card`` is the deliberate, reviewed addition of mcp-output-2 /
# card_launch-1: the tool now answers with a creation receipt and only echoes
# the persisted card in ``stdout`` when this is True.
#
# ``apply_contract_patch`` is the deliberate, reviewed addition of
# card_launch-7. 243 cards ended on an unchanged-required-output terminal and
# only 32 of 4,681 ever set ``allow_unchanged_required_outputs``, because the
# manager had to retype the exact paths and they must match required_outputs
# and allowed_writes byte for byte -- got wrong twice in the measured sample.
# The finalizer already holds that list, so it records a digest-named patch and
# the manager approves it by reference here. The patch can only ever name paths
# already present in BOTH lists, so approving one can never widen a card, and
# the resolved list still faces validate_required_output_exceptions unchanged.
#
# ``read_roots`` is the reviewed opt-in read grant for the worker sandbox (release 0.12.78).
_TASK_CREATE_TAIL = [
    "custom_template_escape", "apply_contract_patch", "echo_card", "wave_goal_binding", "read_roots",
    "deny_read", "host_commands", "host_sweep", "resource_class", "materialize", "checkout",
    "evidence", "blind",
]


def test_task_create_schema_remains_unchanged():
    assert list(inspect.signature(server.aiworkhub_task_create).parameters) == [
        *_TASK_CREATE_CONTRACT,
        *_TASK_CREATE_SKILL_VOCABULARY,
        *_TASK_CREATE_TAIL,
    ]


def test_every_skill_selection_field_core_accepts_is_reachable_over_mcp():
    """Positive control: the MCP surface exposes core's whole skill vocabulary.

    The list above is a change detector; on its own it cannot see a selection
    dimension that ``core.create_task`` accepts and the MCP tool never offers.
    That is not hypothetical -- it is the measured defect this control was
    written for: core carried all five ``skill_*`` parameters and the tool
    carried none, so 0 of 4,628 stored cards could declare the vocabulary that
    ``skill_registry.select`` matches on, and every selection ran against
    nothing. Deriving the set from core means a sixth dimension added upstream
    fails here instead of silently becoming unreachable.
    """
    core_skill_fields = [
        name
        for name in inspect.signature(core.create_task).parameters
        if name.startswith("skill_")
    ]
    mcp_skill_fields = [
        name
        for name in inspect.signature(server.aiworkhub_task_create).parameters
        if name.startswith("skill_")
    ]
    assert core_skill_fields, "core.create_task declares no skill vocabulary"
    assert mcp_skill_fields == core_skill_fields
    assert mcp_skill_fields == _TASK_CREATE_SKILL_VOCABULARY
    # Every declarable dimension is a closed selection vocabulary or a scope.
    assert set(skill_registry.SELECTION_VOCABULARIES) | {"path_scope"} == {
        name[len("skill_") :] for name in mcp_skill_fields
    }


def test_create_from_template_rejects_scope_but_accepts_validation_overrides():
    params = inspect.signature(server.aiworkhub_task_create_from_template).parameters
    for name in (
        "allowed_writes",
        "required_outputs",
        "read_first",
        "read_only",
        "task_type",
        "work_kind",
    ):
        assert name not in params
    assert params["validation"].default is None
    assert params["validation_roles"].default is None
    # The selection vocabulary is a per-card declaration on this surface too,
    # in core's order. Exact ordered equality: a removal, a reorder or an
    # unreviewed addition fails here.
    assert [
        name for name in params if name.startswith("skill_")
    ] == _TASK_CREATE_SKILL_VOCABULARY
    for name in _TASK_CREATE_SKILL_VOCABULARY:
        assert params[name].default is None


def test_every_skill_field_core_accepts_is_reachable_from_the_template_tool():
    """Positive control for the surface cards are ACTUALLY created on.

    The same control exists for ``aiworkhub_task_create``, and it did not see
    this gap because it only ever compared that one tool against core. Cards
    are created from templates -- ``aiworkhub_task_create`` is the legacy
    surface -- so the template tool carrying none of the five ``skill_*``
    dimensions is the real reason 0 of 4,628 stored cards declare the
    vocabulary ``skill_registry.select`` matches on. Deriving the expected set
    from ``core.create_task``'s live signature means a sixth dimension added
    upstream fails here instead of silently becoming unreachable, exactly as
    the fifth silently was.
    """
    core_skill_fields = [
        name
        for name in inspect.signature(core.create_task).parameters
        if name.startswith("skill_")
    ]
    template_skill_fields = [
        name
        for name in inspect.signature(
            server.aiworkhub_task_create_from_template
        ).parameters
        if name.startswith("skill_")
    ]
    assert core_skill_fields, "core.create_task declares no skill vocabulary"
    assert template_skill_fields == core_skill_fields
    assert template_skill_fields == _TASK_CREATE_SKILL_VOCABULARY
    # Every declarable dimension is a closed selection vocabulary or a scope.
    assert set(skill_registry.SELECTION_VOCABULARIES) | {"path_scope"} == {
        name[len("skill_") :] for name in template_skill_fields
    }


def test_create_from_template_forwards_the_declared_skill_vocabulary(monkeypatch):
    """Declared tokens reach core unchanged; core alone validates them."""
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_SKILL_FORWARD",
        title="Fix the leak",
        runner="codex_worker",
        topic="coding",
        objective="Close the leak and add a regression.",
        acceptance=["Leak is gone."],
        template_id="bugfix_with_regression",
        production_paths=["src/aiworkhub/a.py"],
        test_paths=["tests/test_a.py"],
        skill_task_family="refactor",
        skill_stage="review",
        skill_triggers=["unknown_or_empty_result"],
        skill_applicability=["quality_gate"],
        skill_path_scope="src/aiworkhub",
    )
    assert result["ok"] is True
    # An explicit family overrides the template's declared default (bugfix).
    assert captured["skill_task_family"] == "refactor"
    assert captured["skill_stage"] == "review"
    assert captured["skill_triggers"] == ["unknown_or_empty_result"]
    assert captured["skill_applicability"] == ["quality_gate"]
    assert captured["skill_path_scope"] == "src/aiworkhub"


@pytest.mark.parametrize("template_id", sorted(TEMPLATE_IDS))
def test_every_template_supplies_the_skill_family_it_declares(
    monkeypatch, template_id
):
    """The template is the default; only the card can override it.

    ``expand_template`` already resolves each template's DECLARED work kind to
    a real skill family, before ``_canonical_work_kind`` flattens five of the
    seven to ``generic``. That value was computed and thrown away here. Every
    built-in template names a family, so no card has to repeat what its
    template already knows.
    """
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    spec = TEMPLATE_SPECS[template_id]
    # cross_boundary_bugfix is the one template that requires both languages.
    cross = template_id == "cross_boundary_bugfix"
    production = ["src/aiworkhub/a.py"] + (["src/web/a.js"] if cross else [])
    tests = ["tests/test_a.py"] + (["tests/a.test.js"] if cross else [])
    production = production if spec.production_path_policy.allowed else None
    tests = tests if spec.test_path_policy.allowed else None
    result = server.aiworkhub_task_create_from_template(
        task_id=f"TASK_TEMPLATE_SKILL_DEFAULT_{template_id}",
        title="Declared family flows from the template",
        runner="codex_worker",
        topic="coding",
        objective="The card inherits the family its template declares.",
        acceptance=["Family is inherited."],
        template_id=template_id,
        production_paths=production,
        test_paths=tests,
    )
    assert result["ok"] is True
    expected = skill_task_family(spec.work_kind)
    assert expected, f"{template_id} declares no skill family"
    assert captured["skill_task_family"] == expected
    # The other four are not derivable from a template and stay unset.
    assert captured["skill_stage"] is None
    assert captured["skill_triggers"] is None
    assert captured["skill_applicability"] is None
    assert captured["skill_path_scope"] is None


def test_declaring_skill_vocabulary_adds_no_mandatory_output(monkeypatch):
    """A card field is not a path field.

    Every path a template lists becomes a required output, and a card whose
    listed path does not change fails. The five selection dimensions must not
    touch that contract: the write scope, the required outputs and the
    authenticated provenance are byte-identical with and without them.
    """
    captured: list[dict] = []

    def fake_create_task(**kwargs):
        captured.append(dict(kwargs))
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    common = dict(
        title="Fix the leak",
        runner="codex_worker",
        topic="coding",
        objective="Close the leak and add a regression.",
        acceptance=["Leak is gone."],
        template_id="bugfix_with_regression",
        production_paths=["src/aiworkhub/a.py"],
        test_paths=["tests/test_a.py"],
    )
    bare = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_SKILL_NO_OUTPUT_BARE", **common
    )
    declared = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_SKILL_NO_OUTPUT_DECLARED",
        skill_stage="review",
        skill_triggers=["unknown_or_empty_result"],
        skill_applicability=["quality_gate"],
        skill_path_scope="src/aiworkhub",
        **common,
    )
    assert bare["ok"] is True and declared["ok"] is True
    assert bare["template_provenance"] == declared["template_provenance"]
    for field in ("allowed_writes", "required_outputs", "read_first", "validation"):
        assert captured[0][field] == captured[1][field]
    assert captured[1]["required_outputs"] == ["src/aiworkhub/a.py", "tests/test_a.py"]


def test_create_from_template_bugfix_forwards_generated_fields(monkeypatch):
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "task_id": kwargs["task_id"]}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    card = expand_template(
        "bugfix_with_regression",
        production_paths=["src/a.py"],
        test_paths=["tests/test_a.py"],
        title="Fix the leak",
        objective="Close the leak and add a regression.",
    )
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_BUGFIX",
        title="Fix the leak",
        runner="codex_worker",
        topic="coding",
        objective="Close the leak and add a regression.",
        acceptance=["Leak is gone."],
        template_id="bugfix_with_regression",
        production_paths=["src/a.py"],
        test_paths=["tests/test_a.py"],
        forbidden=[".aiworkhub/**"],
        priority="high",
        risk_tier="high",
    )
    assert captured["allowed_writes"] == card["allowed_writes"]
    assert captured["required_outputs"] == card["required_outputs"]
    assert captured["required_outputs"] == ["src/a.py", "tests/test_a.py"]
    assert captured["read_first"] == card["read_first"]
    assert captured["read_only"] is card["read_only"] is False
    assert captured["task_type"] == card["task_type"]
    assert captured["work_kind"] == card["work_kind"] == "bugfix"
    assert captured["validation"] == card["validation"]
    assert captured["validation_roles"] == card["validation_roles"]
    assert captured["forbidden"] == [".aiworkhub/**"]
    assert captured["priority"] == "high"
    assert captured["risk_tier"] == "high"
    assert result["ok"] is True
    assert result["template_provenance"] == template_provenance_payload(
        card, classification_reason="explicit_template"
    )


def test_create_from_template_bugfix_preserves_explicit_required_output_subset(
    monkeypatch,
):
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_BUGFIX_SUBSET",
        title="Fix one production path",
        runner="codex_worker",
        topic="coding",
        objective="Keep the authenticated mandatory subset exact.",
        acceptance=["Only the declared output is mandatory."],
        template_id="bugfix_with_regression",
        production_paths=["src/a.py", "src/helper.py"],
        test_paths=["tests/test_a.py"],
        mandatory_changed_outputs=["src/a.py"],
    )
    assert result["ok"] is True
    assert captured["allowed_writes"] == [
        "src/a.py",
        "src/helper.py",
        "tests/test_a.py",
    ]
    assert captured["required_outputs"] == ["src/a.py"]


def test_create_from_template_rejects_duplicate_mandatory_outputs_before_create(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(
        server.core, "create_task", lambda **kwargs: calls.append(kwargs)
    )
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_BUGFIX_DUPLICATE",
        title="Reject duplicate outputs",
        runner="codex_worker",
        topic="coding",
        objective="Fail closed before persistence.",
        acceptance=["Duplicate paths are rejected."],
        template_id="bugfix_with_regression",
        production_paths=["src/a.py"],
        test_paths=["tests/test_a.py"],
        mandatory_changed_outputs=["src/a.py", "src/a.py"],
    )
    assert result["ok"] is False
    assert result["stderr"] == "invalid_mandatory_changed_output_path_duplicate"
    assert calls == []


def test_create_from_template_read_only_analysis(monkeypatch):
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_TEMPLATE_ANALYSIS",
        title="Inspect the module",
        runner="codex_worker",
        topic="analysis",
        objective="Report findings without writing.",
        acceptance=["Findings are bounded."],
        template_id="read_only_analysis",
        production_paths=["src/a.py"],
    )
    assert captured["read_only"] is True
    assert captured["allowed_writes"] == []
    assert captured["required_outputs"] == []
    assert captured["validation"] == []
    assert captured["validation_roles"] == []
    assert captured["work_kind"] == "generic"
    assert captured["read_first"] == ["src/a.py"]
    assert result["template_provenance"]["schema_id"] == PROVENANCE_SCHEMA_ID


def test_create_from_template_rejects_malformed_and_unsafe_before_create(monkeypatch):
    calls = []

    def fake_create_task(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    digest = template_full_id("bugfix_with_regression").split(":", 1)[1]
    flipped = "0" if digest[-1] != "0" else "1"
    forged = f"bugfix_with_regression@v{REGISTRY_VERSION}:{digest[:-1]}{flipped}"
    stale = f"bugfix_with_regression@v0:{digest}"
    kwargs = {
        "task_id": "TASK_TEMPLATE_REJECT",
        "title": "Should fail",
        "runner": "codex_worker",
        "topic": "coding",
        "objective": "Must not persist.",
        "acceptance": ["No card."],
        "production_paths": ["src/a.py"],
        "test_paths": ["tests/test_a.py"],
    }
    malformed = server.aiworkhub_task_create_from_template(
        template_id="bugfix_with_regression@v1", **kwargs
    )
    assert malformed["ok"] is False
    assert malformed["stderr"] == "template_id_malformed"
    digest_mismatch = server.aiworkhub_task_create_from_template(
        template_id=forged, **kwargs
    )
    assert digest_mismatch["ok"] is False
    assert digest_mismatch["stderr"] == "template_digest_mismatch"
    stale_result = server.aiworkhub_task_create_from_template(
        template_id=stale, **kwargs
    )
    assert stale_result["ok"] is False
    assert stale_result["stderr"] == "template_version_stale"
    unsafe = server.aiworkhub_task_create_from_template(
            template_id="bugfix_with_regression",
            task_id="TASK_TEMPLATE_REJECT",
            title="Should fail",
            runner="codex_worker",
            topic="coding",
            objective="Must not persist.",
            acceptance=["No card."],
            production_paths=["../escape.py"],
            test_paths=["tests/test_a.py"],
    )
    assert unsafe["ok"] is False
    assert unsafe["stderr"].startswith("invalid_production_path")
    assert calls == []


@pytest.mark.parametrize(
    ("template_id", "production_paths", "test_paths"),
    [
        ("read_only_analysis", ["src/a.py"], None),
        ("bugfix_with_regression", ["src/a.py"], ["tests/test_a.py"]),
        ("implementation_with_tests", ["src/mod.py"], ["tests/test_mod.py"]),
        ("test_only", None, ["tests/test_a.py"]),
        ("docs_change", ["docs/guide.md"], None),
        ("validation_replay", ["src/a.py"], ["tests/test_a.py"]),
    ],
)
def test_create_from_template_supports_each_template_class(
    monkeypatch, template_id, production_paths, test_paths
):
    captured = {}

    def fake_create_task(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    card = expand_template(
        template_id,
        production_paths=production_paths,
        test_paths=test_paths,
        title="Template class card",
        objective="Create from the authenticated template.",
    )
    result = server.aiworkhub_task_create_from_template(
        task_id=f"TASK_TEMPLATE_{template_id.upper()}",
        title="Template class card",
        runner="codex_worker",
        topic="coding",
        objective="Create from the authenticated template.",
        acceptance=["Card matches the template."],
        template_id=template_id,
        production_paths=production_paths,
        test_paths=test_paths,
    )
    assert captured["allowed_writes"] == card["allowed_writes"]
    assert captured["required_outputs"] == card["required_outputs"]
    assert captured["read_first"] == card["read_first"]
    assert captured["read_only"] is card["read_only"]
    assert captured["task_type"] == card["task_type"]
    assert captured["work_kind"] == card["work_kind"]
    assert captured["validation"] == card["validation"]
    assert captured["validation_roles"] == card["validation_roles"]
    assert result["template_provenance"]["template_full_id"] == template_full_id(
        template_id
    )


_TEMPLATE_PATHS = {
    "read_only_analysis": {"production_paths": ["src/a.py"]},
    "bugfix_with_regression": {
        "production_paths": ["src/a.py"],
        "test_paths": ["tests/test_a.py"],
    },
    "implementation_with_tests": {
        "production_paths": ["src/mod.py"],
        "test_paths": ["tests/test_mod.py"],
    },
    "test_only": {"test_paths": ["tests/test_a.py"]},
    "docs_change": {"production_paths": ["docs/guide.md"]},
    "validation_replay": {
        "production_paths": ["src/a.py"],
        "test_paths": ["tests/test_a.py"],
    },
    "cross_boundary_bugfix": {
        "production_paths": ["src/a.py", "src/a.js"],
        "test_paths": ["tests/test_a.py", "tests/a.test.js"],
    },
}

_CANONICAL_TASK_TYPES = ("code", "data_classification", "research")
_ORIGIN_THREAD_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _enable_real_core_create(monkeypatch, tmp_path):
    # NF-2026-02999 refuses a read_first path absent from the repository; the
    # read_only template derives read_first from production_paths (src/a.py)
    # and validation_replay reads its unwritten test path (tests/test_a.py),
    # so the repository this fixture binds for that check must actually contain
    # them. The real existence rule still runs, against the fixture repo.
    from aiworkhub import toolchain_authority

    for rel in ("src/a.py", "tests/test_a.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    real_missing = toolchain_authority.read_first_missing_entries
    monkeypatch.setattr(
        toolchain_authority,
        "read_first_missing_entries",
        lambda _repo, entries, allowed_writes=(): real_missing(
            tmp_path, entries, allowed_writes
        ),
    )
    db_path = tmp_path / "tasks.db"
    monkeypatch.setattr(server.core, "_canonical_db_path", lambda: db_path)
    monkeypatch.setattr(
        server.core,
        "_claude_manager_identity",
        lambda: {
            "provider": "codex",
            "thread_id": _ORIGIN_THREAD_ID,
            "route_state": "ready",
        },
    )
    monkeypatch.setattr(server.core, "_codex_manager_identity", lambda: None)
    monkeypatch.setattr(server.core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(
        server.core, "_verify_coordinator_capability", lambda runner: (True, "ok")
    )


def test_create_from_template_real_core_accepts_every_template_id(
    monkeypatch, tmp_path
):
    _enable_real_core_create(monkeypatch, tmp_path)
    created = []
    for template_id in TEMPLATE_IDS:
        paths = _TEMPLATE_PATHS[template_id]
        result = server.aiworkhub_task_create_from_template(
            task_id=f"TASK_TEMPLATE_REAL_{template_id.upper()}",
            title="Template class card",
            runner="codex_worker",
            topic="coding",
            objective="Create from the authenticated template.",
            acceptance=["Card matches the template."],
            template_id=template_id,
            production_paths=paths.get("production_paths"),
            test_paths=paths.get("test_paths"),
        )
        assert result.get("ok") is True, result
        assert result.get("created") is True, result
        assert result.get("stderr") != "invalid_task_type"
        card = expand_template(
            template_id,
            production_paths=paths.get("production_paths"),
            test_paths=paths.get("test_paths"),
            title="Template class card",
            objective="Create from the authenticated template.",
        )
        assert card["task_type"] in _CANONICAL_TASK_TYPES
        if card["read_only"]:
            assert result["risk_signals"] == []
            assert result["risk_tier"] == "low"
        created.append(template_id)
    assert created == list(TEMPLATE_IDS)


def _expected_template_card(template_id):
    paths = _TEMPLATE_PATHS[template_id]
    return expand_template(
        template_id,
        production_paths=paths.get("production_paths"),
        test_paths=paths.get("test_paths"),
        title="Roundtrip template card",
        objective="Authenticate a JSON round-tripped provenance receipt.",
    )


def _create_task_with_provenance(card, *, task_id, template_provenance):
    return server.core.create_task(
        task_id=task_id,
        title="Roundtrip template card",
        runner="codex_worker",
        topic="coding",
        objective="Authenticate a JSON round-tripped provenance receipt.",
        acceptance=["Card matches the template."],
        allowed_writes=list(card["allowed_writes"]),
        required_outputs=list(card["required_outputs"]),
        validation=list(card["validation"]),
        validation_roles=list(card["validation_roles"]),
        read_first=list(card["read_first"]),
        work_kind=card["work_kind"],
        read_only=card["read_only"],
        template_provenance=template_provenance,
        callback_required=False,
    )


def test_real_core_authenticates_json_roundtripped_provenance_every_template(
    monkeypatch, tmp_path
):
    # Every built-in template, including read_only_analysis, must create through
    # real core when its provenance is a plain JSON receipt (persisted and
    # reloaded, so the bound source card is gone). Core authenticates it against
    # the exact card fields it will create, restoring the writable card's
    # authoritative minimality contract before the embedded comparison.
    _enable_real_core_create(monkeypatch, tmp_path)
    for template_id in TEMPLATE_IDS:
        card = _expected_template_card(template_id)
        provenance = template_provenance_payload(
            card, classification_reason="explicit_template"
        )
        plain = json.loads(json.dumps(provenance))
        assert not hasattr(plain, "expanded_card")
        result = _create_task_with_provenance(
            card,
            task_id=f"TASK_ROUNDTRIP_{template_id.upper()}",
            template_provenance=plain,
        )
        assert result.get("ok") is True, (template_id, result)
        assert result.get("created") is True, (template_id, result)
        stored = json.loads(result["stdout"])
        bound = stored["template_provenance"]
        assert bound["template_name"] == template_id, (template_id, bound)
        assert bound["expanded_contract_digest"] == (
            provenance["expanded_contract_digest"]
        )


def test_real_core_rejects_tampered_minimality_roundtripped_provenance(
    monkeypatch, tmp_path
):
    _enable_real_core_create(monkeypatch, tmp_path)
    card = _expected_template_card("implementation_with_tests")
    provenance = template_provenance_payload(
        card, classification_reason="explicit_template"
    )
    plain = json.loads(json.dumps(provenance))
    # Strip the authoritative minimality contract from the embedded expansion:
    # the receipt no longer matches the writable card real core will create.
    plain["expanded_contract"]["minimality_contract"] = ""
    result = _create_task_with_provenance(
        card,
        task_id="TASK_ROUNDTRIP_TAMPER_MINIMALITY",
        template_provenance=plain,
    )
    assert result.get("ok") is False, result
    assert result.get("created") is not True, result
    assert result["stderr"] == "template_expanded_contract_mismatch", result


def test_real_core_rejects_tampered_paths_roundtripped_provenance(
    monkeypatch, tmp_path
):
    _enable_real_core_create(monkeypatch, tmp_path)
    card = _expected_template_card("implementation_with_tests")
    provenance = template_provenance_payload(
        card, classification_reason="explicit_template"
    )
    plain = json.loads(json.dumps(provenance))
    # Forge the receipt's declared write scope; it no longer matches the card.
    plain["expanded_contract"]["allowed_writes"] = ["src/evil.py"]
    result = _create_task_with_provenance(
        card,
        task_id="TASK_ROUNDTRIP_TAMPER_PATHS",
        template_provenance=plain,
    )
    assert result.get("ok") is False, result
    assert result.get("created") is not True, result
    assert result["stderr"] == "template_expanded_contract_mismatch", result


@pytest.mark.parametrize("path", ["--collect-only", "--exit-zero"])
def test_create_from_template_rejects_leading_hyphen_paths_before_create(
    monkeypatch, path
):
    calls = []

    def fake_create_task(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server.core, "create_task", fake_create_task)
    kwargs = {
        "task_id": "TASK_TEMPLATE_HYPHEN",
        "title": "Should fail",
        "runner": "codex_worker",
        "topic": "coding",
        "objective": "Must not persist.",
        "acceptance": ["No card."],
    }
    production = server.aiworkhub_task_create_from_template(
            template_id="bugfix_with_regression",
            production_paths=[path],
            test_paths=["tests/test_a.py"],
            **kwargs,
    )
    assert production["ok"] is False
    assert production["stderr"] == "invalid_production_path_leading_hyphen"
    test_path = server.aiworkhub_task_create_from_template(
            template_id="bugfix_with_regression",
            production_paths=["src/a.py"],
            test_paths=[path],
            **kwargs,
    )
    assert test_path["ok"] is False
    assert test_path["stderr"] == "invalid_test_path_leading_hyphen"
    assert calls == []


_EMPTY_OUTPUT_PATHS = {
    "production_paths": ["src/mod.py"],
    "test_paths": ["tests/test_mod.py"],
}


def _create_empty_output_template_card(monkeypatch, tmp_path, task_id):
    _enable_real_core_create(monkeypatch, tmp_path)
    return server.aiworkhub_task_create_from_template(
        task_id=task_id,
        title="Empty-output implementation card",
        runner="codex_worker",
        topic="coding",
        objective="Prove an authenticated empty mandatory-change set.",
        acceptance=["Nothing is mandatory to change."],
        template_id="implementation_with_tests",
        mandatory_changed_outputs=[],
        echo_card=True,
        **_EMPTY_OUTPUT_PATHS,
    )


def test_real_core_persists_canonical_minimality_for_empty_output_card(
    monkeypatch, tmp_path
):
    # NF-2026-00806: create hashed the writable card's authoritative minimality
    # contract into the receipt but never persisted the field, so launch --
    # which re-binds that receipt to the PERSISTED card -- refused a genuine
    # empty-required-outputs card as required_outputs_invalid.
    result = _create_empty_output_template_card(
        monkeypatch, tmp_path, "TASK_EMPTY_OUTPUT_MINIMALITY"
    )

    assert result.get("ok") is True, result
    assert result.get("created") is True, result
    stored = json.loads(result["stdout"])
    expansion = expand_template(
        "implementation_with_tests",
        mandatory_changed_outputs=[],
        **_EMPTY_OUTPUT_PATHS,
    )
    # The required-output contract itself is untouched.
    assert stored["required_outputs"] == []
    assert stored["allowed_writes"] == expansion["allowed_writes"]
    assert stored["minimality_contract"] == CANONICAL_MINIMALITY_CONTRACT
    assert process_launcher._validate_required_outputs_contract(stored) is None


def test_real_core_persists_minimality_for_non_empty_output_card(
    monkeypatch, tmp_path
):
    _enable_real_core_create(monkeypatch, tmp_path)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_NON_EMPTY_OUTPUT_MINIMALITY",
        title="Mandatory-output implementation card",
        runner="codex_worker",
        topic="coding",
        objective="Keep the declared mandatory outputs.",
        acceptance=["Both declared paths change."],
        template_id="implementation_with_tests",
        mandatory_changed_outputs=["src/mod.py", "tests/test_mod.py"],
        echo_card=True,
        **_EMPTY_OUTPUT_PATHS,
    )

    assert result.get("ok") is True, result
    stored = json.loads(result["stdout"])
    assert stored["required_outputs"] == ["src/mod.py", "tests/test_mod.py"]
    assert stored["minimality_contract"] == CANONICAL_MINIMALITY_CONTRACT
    assert process_launcher._validate_required_outputs_contract(stored) is None


def test_real_core_keeps_read_only_template_cards_free_of_minimality(
    monkeypatch, tmp_path
):
    _enable_real_core_create(monkeypatch, tmp_path)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_READ_ONLY_MINIMALITY",
        title="Read-only analysis card",
        runner="codex_worker",
        topic="coding",
        objective="Read without writing.",
        acceptance=["Nothing is written."],
        template_id="read_only_analysis",
        production_paths=["src/a.py"],
        echo_card=True,
    )

    assert result.get("ok") is True, result
    stored = json.loads(result["stdout"])
    assert stored["read_only"] is True
    # A read-only card has no write scope to keep minimal, and its expansion
    # never hashed a minimality contract; inventing one would change its digest.
    assert "minimality_contract" not in stored
    assert process_launcher._validate_required_outputs_contract(stored) is None


def test_created_empty_output_card_rejects_custom_escape_provenance_swap(
    monkeypatch, tmp_path
):
    # NF-2026-00806: the same really-created, really-persisted empty-output card
    # must not launch once its authenticated built-in receipt is replaced by an
    # audited custom-escape one over the identical fields. Card creation refuses
    # a writable custom-escape card with no required outputs, so reconstructing
    # its dropped top-level minimality contract at launch would accept exactly
    # what creation fails closed on.
    result = _create_empty_output_template_card(
        monkeypatch, tmp_path, "TASK_EMPTY_OUTPUT_CUSTOM_SWAP"
    )
    stored = json.loads(result["stdout"])
    assert process_launcher._validate_required_outputs_contract(stored) is None

    swapped = dict(stored)
    swapped["template_provenance"] = json.loads(
        json.dumps(_custom_escape_provenance(stored))
    )
    swapped.pop("minimality_contract")

    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        process_launcher._validate_required_outputs_contract(swapped)
    assert str(excinfo.value) == "required_outputs_invalid"


def test_created_empty_output_card_launches_without_top_level_minimality(
    monkeypatch, tmp_path
):
    # The historical 0.11.52 row: exactly this created card, minus the field it
    # never stored. Its built-in receipt still authenticates by reconstructing
    # the canonical contract, so the pending card can launch unchanged.
    result = _create_empty_output_template_card(
        monkeypatch, tmp_path, "TASK_EMPTY_OUTPUT_HISTORICAL"
    )
    historical = json.loads(result["stdout"])
    assert historical.pop("minimality_contract") == CANONICAL_MINIMALITY_CONTRACT

    assert process_launcher._validate_required_outputs_contract(historical) is None


def test_real_core_validation_override_keeps_package_gate(monkeypatch, tmp_path):
    # NF-2026-01041: an override replaced the expanded validation wholesale and
    # dropped the package gate. The persisted card keeps it exactly once, and
    # its receipt digest still matches the card's own stored fields.
    from aiworkhub import task_templates

    gate = " ".join(
        [task_templates.COMMAND_PYTHON, "-m", "pytest", "-q"]
        + list(task_templates.PACKAGE_GATE_TESTS)
    )
    _enable_real_core_create(monkeypatch, tmp_path)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_OVERRIDE_PACKAGE_GATE",
        title="Package override card",
        runner="codex_worker",
        topic="coding",
        objective="Keep the package gate.",
        acceptance=["Gate stays."],
        template_id="bugfix_with_regression",
        production_paths=["src/aiworkhub/widget.py"],
        test_paths=["tests/test_widget.py"],
        validation=["python3 -m pytest -q tests/test_widget.py", "git diff --check"],
        validation_roles=["reproduction", "regression"],
        echo_card=True,
    )

    assert result.get("ok") is True, result
    stored = json.loads(result["stdout"])
    assert stored["validation"][-1] == gate
    assert stored["validation"].count(gate) == 1
    assert len(stored["validation_roles"]) == len(stored["validation"])
    assert stored["template_provenance"]["expanded_contract_digest"] == (
        task_templates.expanded_contract_digest(stored)
    )
