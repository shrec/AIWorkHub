from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, server, task_store, task_templates  # noqa: E402


def _patch_create(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo.resolve()))
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo.resolve()))
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda *args, **kwargs: (True, "")
    )
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "01234567-89ab-4def-8123-456789abcdef",
            "route_state": "verified",
        },
    )
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", repo.resolve())


def _ready_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _patch_create(monkeypatch, repo)
    return repo


def test_default_task_create_is_template_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    expanded = task_templates.expand_template(
        "implementation_with_tests",
        production_paths=["src/mod.py"],
        test_paths=["tests/test_mod.py"],
    )
    result = server.aiworkhub_task_create(
        task_id="TASK_NF390_DEFAULT",
        title="Template first create",
        runner="codex_worker_nf390",
        topic="task_mcp",
        objective=expanded["objective"],
        acceptance=["classify generic python cards"],
        allowed_writes=expanded["allowed_writes"],
        required_outputs=expanded["required_outputs"],
        validation=expanded["validation"],
        validation_roles=expanded["validation_roles"],
        read_first=expanded["read_first"],
        work_kind="generic",
    )
    assert result["ok"] is True
    # Deliberate contract change (mcp-output-2 / card_launch-1): the tool
    # answers with a creation receipt that carries the server-derived
    # provenance once, not the card the caller typed; the persisted card is
    # only echoed on echo_card=True (asserted below).
    created = result
    assert created["schema_id"] == "aiworkhub.task_create_receipt.v1"
    assert "stdout" not in created
    assert created["receipt_state"] == "created"
    assert created["template_provenance"]["template_name"] == (
        "implementation_with_tests"
    )
    assert created["template_provenance"]["classification_reason"] == (
        "compatible_generic_python_production_plus_test"
    )
    stored = task_store.get_task(repo, "TASK_NF390_DEFAULT")
    assert stored is not None
    assert stored["template_provenance"] == created["template_provenance"]
    assert created["risk_tier"] == stored["risk_tier"]
    assert created["validation_roles"] == stored["validation_roles"]
    assert len(created["card_sha256"]) == 64 and created["card_bytes"] > 0
    echoed = server.aiworkhub_task_create(
        task_id="TASK_NF390_DEFAULT_ECHO",
        title="Template first create",
        runner="codex_worker_nf390",
        topic="task_mcp",
        objective=expanded["objective"],
        acceptance=["classify generic python cards"],
        allowed_writes=expanded["allowed_writes"],
        required_outputs=expanded["required_outputs"],
        validation=expanded["validation"],
        validation_roles=expanded["validation_roles"],
        read_first=expanded["read_first"],
        work_kind="generic",
        echo_card=True,
    )
    assert json.loads(echoed["stdout"])["task_id"] == "TASK_NF390_DEFAULT_ECHO"

def test_unclassified_raw_task_create_fails_without_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create(
        task_id="TASK_NF390_RAW",
        title="Raw unclassified",
        runner="codex_worker_nf390",
        topic="task_mcp",
        objective="Write an odd file",
        acceptance=["must fail closed"],
        allowed_writes=["src/odd.txt"],
        required_outputs=["src/odd.txt"],
        validation=["python -m pytest -q tests/test_missing.py"],
        work_kind="generic",
    )
    assert result["ok"] is False
    assert result["stderr"].startswith("template_unclassified:")
    escaped = server.aiworkhub_task_create(
        task_id="TASK_NF390_RAW_OK",
        title="Raw audited escape",
        runner="codex_worker_nf390",
        topic="task_mcp",
        objective="Write an odd file",
        acceptance=["explicit audited escape"],
        allowed_writes=["src/odd.txt"],
        required_outputs=["src/odd.txt"],
        validation=["python -m pytest -q tests/test_missing.py"],
        work_kind="generic",
        custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
    )
    assert escaped["ok"] is True
    # Receipt shape (mcp-output-2): provenance rides on the receipt itself.
    assert escaped["template_provenance"]["classification_reason"] == (
        "audited_custom_escape"
    )


def test_nf772_custom_escape_writable_card_requires_required_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audited custom escape has no template contract of its own to fall
    back on, so it must never accept a writable card asserting a mandatory
    write while requiring nothing to prove it happened."""
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create(
        task_id="TASK_NF772_ESCAPE_EMPTY",
        title="Raw audited escape, no required outputs",
        runner="codex_worker_nf772",
        topic="task_mcp",
        objective="Write an odd file",
        acceptance=["must fail closed"],
        allowed_writes=["src/odd.txt"],
        required_outputs=[],
        validation=["python -m pytest -q tests/test_missing.py"],
        work_kind="generic",
        custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
    )
    assert result["ok"] is False
    assert result["stderr"] == "custom_escape_writable_requires_required_outputs"


def test_custom_escape_create_accepts_joined_include_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    validation = [
        "g++ -Isrc/cpu/include -fsyntax-only src/cpu/src/scalar.cpp",
        "clang++ -I src/cpu/include -fsyntax-only src/cpu/src/scalar.cpp",
        "git diff --check",
    ]
    result = server.aiworkhub_task_create(
        task_id="TASK_NF607_INCLUDE_OK",
        title="Include root parity",
        runner="codex_worker_nf607",
        topic="task_mcp",
        objective="Validate compiler include roots",
        acceptance=["joined and separated include roots accepted"],
        allowed_writes=["src/cpu/src/scalar.cpp"],
        required_outputs=["src/cpu/src/scalar.cpp"],
        validation=validation,
        work_kind="generic",
        custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
    )
    assert result["ok"] is True
    stored = task_store.get_task(repo, "TASK_NF607_INCLUDE_OK")
    assert stored is not None
    assert stored["validation"] == validation


def test_custom_escape_create_rejects_unsafe_include_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create(
        task_id="TASK_NF607_INCLUDE_BAD",
        title="Unsafe include root",
        runner="codex_worker_nf607",
        topic="task_mcp",
        objective="Reject unsafe include roots",
        acceptance=["unsafe include roots stay rejected"],
        allowed_writes=["src/cpu/src/scalar.cpp"],
        required_outputs=["src/cpu/src/scalar.cpp"],
        validation=["g++ -I../secret -fsyntax-only src/cpu/src/scalar.cpp"],
        work_kind="generic",
        custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
    )
    assert result["ok"] is False
    assert result["stderr"] == (
        "invalid_validation_embedded_path:../secret:invalid_validation_path_escape"
        "; " + task_templates.EMBEDDED_PATH_PREPARE_REMEDY
    )


def test_custom_escape_create_rejects_malformed_separated_include_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create(
        task_id="TASK_NF607_INCLUDE_MALFORMED",
        title="Malformed separated include root",
        runner="codex_worker_nf607",
        topic="task_mcp",
        objective="Reject malformed separated include options",
        acceptance=["a dangling or option-operand -I stays rejected"],
        allowed_writes=["src/cpu/src/scalar.cpp"],
        required_outputs=["src/cpu/src/scalar.cpp"],
        validation=["g++ -I -fsyntax-only src/cpu/src/scalar.cpp"],
        work_kind="generic",
        custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
    )
    assert result["ok"] is False
    assert result["stderr"] == (
        "invalid_validation_embedded_path:-I:include_root_operand_missing"
        "; " + task_templates.EMBEDDED_PATH_PREPARE_REMEDY
    )


def test_task_show_returns_stored_provenance_not_live_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    expanded = task_templates.expand_template(
        "bugfix_with_regression",
        production_paths=["src/a.py"],
        test_paths=["tests/test_a.py"],
    )
    created = server.aiworkhub_task_create_from_template(
        task_id="TASK_NF390_SHOW",
        title=expanded["title"],
        runner="codex_worker_nf390",
        topic="task_mcp",
        objective=expanded["objective"],
        acceptance=["show stored provenance"],
        template_id="bugfix_with_regression",
        production_paths=["src/a.py"],
        test_paths=["tests/test_a.py"],
    )
    assert created["ok"] is True
    created_return = created["template_provenance"]
    stored = task_store.get_task(repo, "TASK_NF390_SHOW")
    assert stored is not None
    persisted = dict(stored["template_provenance"])
    assert persisted == created_return
    monkeypatch.setattr(task_templates, "_definition_digest", lambda spec: "11" * 32)
    monkeypatch.setattr(
        task_templates,
        "classify_task_card",
        lambda **kwargs: {
            **persisted,
            "classification_reason": "poisoned_live_classifier",
            "definition_digest": "22" * 32,
            "template_full_id": "bugfix_with_regression@v1:" + ("22" * 32),
        },
    )
    shown = server.aiworkhub_task_show("TASK_NF390_SHOW", detail="full")
    assert shown["ok"] is True
    reloaded = json.loads(shown["stdout"])
    assert reloaded["template_provenance"] == persisted
    assert reloaded["template_provenance"]["classification_reason"] == (
        "explicit_template"
    )
    assert reloaded["template_provenance"]["definition_digest"] == (
        expanded["definition_digest"]
    )


def test_from_template_serializes_full_provenance_into_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(
        task_id="TASK_NF390_FROM",
        title="From template",
        runner="codex_worker_nf390",
        topic="task_mcp",
        objective="Fix across languages",
        acceptance=["persist explicit template identity"],
        template_id="cross_boundary_bugfix",
        production_paths=["src/a.py", "src/a.js"],
        test_paths=["tests/test_a.py", "tests/a.test.js"],
    )
    assert result["ok"] is True
    provenance = result["template_provenance"]
    assert provenance["template_name"] == "cross_boundary_bugfix"
    assert provenance["classification_reason"] == "explicit_template"
    stored = task_store.get_task(repo, "TASK_NF390_FROM")
    assert stored is not None
    assert stored["template_provenance"] == provenance
    assert provenance["expanded_contract"]["minimality_contract"] == (
        task_templates.CANONICAL_MINIMALITY_CONTRACT
    )
    assert provenance["expanded_contract_digest"] == (
        task_templates.expanded_contract_digest(stored)
    )
    assert "node --test tests/a.test.js" in stored["validation"]
    assert all(
        ".js" not in command
        for command in stored["validation"]
        if command.startswith("python ")
    )


def _from_template_kwargs(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "task_id": "TASK_NF390_ERR",
        "title": "From template error",
        "runner": "codex_worker_nf390",
        "topic": "task_mcp",
        "objective": "Fail closed",
        "acceptance": ["no raw exception"],
        "template_id": "bugfix_with_regression",
        "production_paths": ["src/a.py"],
        "test_paths": ["tests/test_a.py"],
    }
    payload.update(overrides)
    return payload


def test_from_template_test_only_persists_test_paths_as_required_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs(
            task_id="TASK_NF656_TEST_ONLY",
            title="Test only regression",
            objective="Add regression tests only",
            template_id="test_only",
            production_paths=None,
            test_paths=["tests/test_nf656.py"],
        )
    )
    assert result["ok"] is True
    assert result["template_provenance"]["template_name"] == "test_only"
    stored = task_store.get_task(repo, "TASK_NF656_TEST_ONLY")
    assert stored is not None
    assert stored["required_outputs"] == ["tests/test_nf656.py"]
    assert stored["allowed_writes"] == ["tests/test_nf656.py"]
    rejected = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs(
            task_id="TASK_NF656_TEST_ONLY_EMPTY",
            template_id="test_only",
            production_paths=None,
            test_paths=[],
        )
    )
    assert rejected["ok"] is False
    assert rejected["stderr"] == "missing_test_paths"
    assert task_store.get_task(repo, "TASK_NF656_TEST_ONLY_EMPTY") is None


def _assert_lifecycle_error(result: dict[str, object], stderr: str) -> None:
    assert result["ok"] is False
    assert result["returncode"] == 2
    assert result["command"] == []
    assert result["stdout"] == ""
    assert result["stderr"] == stderr


def test_from_template_malformed_template_id_is_lifecycle_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs(template_id="bugfix_with_regression@v1")  # type: ignore[arg-type]
    )
    _assert_lifecycle_error(result, "template_id_malformed")


def test_from_template_stale_template_version_is_lifecycle_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs(  # type: ignore[arg-type]
            template_id="bugfix_with_regression@v0:" + ("ab" * 32)
        )
    )
    _assert_lifecycle_error(result, "template_version_stale")


def test_from_template_unsafe_path_is_lifecycle_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs(production_paths=["src/a.py;rm"])  # type: ignore[arg-type]
    )
    _assert_lifecycle_error(result, "invalid_production_path_unsafe_token")


def test_from_template_normalize_valueerror_is_lifecycle_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise ValueError("invalid_work_kind")

    monkeypatch.setattr(server.quality_evidence, "normalize_behavioral_contract", _boom)
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs()  # type: ignore[arg-type]
    )
    _assert_lifecycle_error(result, "invalid_work_kind")
    assert result["allowed_work_kinds"] == list(server.quality_evidence.WORK_KINDS)
    assert result["allowed_validation_roles"] == list(
        server.quality_evidence.VALIDATION_ROLES
    )


def test_from_template_provenance_error_is_lifecycle_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)

    def _boom(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise task_templates.TaskTemplateError("classification_reason_invalid")

    monkeypatch.setattr(task_templates, "template_provenance_payload", _boom)
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs()  # type: ignore[arg-type]
    )
    _assert_lifecycle_error(result, "classification_reason_invalid")


def test_from_template_validation_override_is_authenticated_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    validation = [
        "python3 scripts/release_metadata.py check --tag v0.10.65",
        "python3 scripts/check_release_assurance.py",
        "python3 scripts/check_evidence_pack.py",
        "python3 scripts/check_public_docs.py",
        "git diff --check",
    ]
    roles = ["generic"] * len(validation)
    kwargs = _from_template_kwargs(
        task_id="TASK_NF489_OVERRIDE",
        template_id="docs_change",
        production_paths=["CHANGELOG.md", "vscode-extension/README.md"],
        test_paths=None,
        validation=validation,
        validation_roles=roles,
    )

    first = server.aiworkhub_task_create_from_template(**kwargs)  # type: ignore[arg-type]
    assert first["ok"] is True
    stored = task_store.get_task(repo, "TASK_NF489_OVERRIDE")
    assert stored is not None
    assert stored["validation"] == validation
    assert stored["validation_roles"] == roles
    assert first["template_provenance"] == stored["template_provenance"]
    assert first["template_provenance"]["expanded_contract_digest"] == (
        task_templates.expanded_contract_digest(stored)
    )

    retry = server.aiworkhub_task_create_from_template(**kwargs)  # type: ignore[arg-type]
    assert retry["ok"] is True
    assert retry["created"] is False
    assert retry["reconciled"] is True
    assert retry["receipt_state"] == "existing_identical"

    changed = server.aiworkhub_task_create_from_template(  # type: ignore[arg-type]
        **{**kwargs, "validation": [*validation[:-1], "git status --short"]}
    )
    assert changed["ok"] is False
    assert changed["stderr"] == "task_already_exists:TASK_NF489_OVERRIDE"
    assert {"validation", "template_provenance"} <= set(
        changed["conflict_fields"]
    )


@pytest.mark.parametrize(
    ("overrides", "stderr"),
    [
        ({"validation": ["git diff --check"]}, "validation_override_pair_required"),
        ({"validation_roles": ["generic"]}, "validation_override_pair_required"),
        (
            {
                "validation": ["git diff --check", "git status --short"],
                "validation_roles": ["generic"],
            },
            (
                "validation_roles_length_mismatch:expected=2:supplied=1:"
                "required=reproduction,regression:hint=one_command_may_declare=reproduction+regression"
            ),
        ),
        (
            {
                "validation": ["git diff --check"],
                "validation_roles": ["not-a-role"],
            },
            "invalid_validation_role",
        ),
    ],
)
def test_from_template_validation_override_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
    stderr: str,
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(  # type: ignore[arg-type]
        **_from_template_kwargs(**overrides)
    )
    _assert_lifecycle_error(result, stderr)


_PACKAGE_GATE = " ".join(
    [task_templates.COMMAND_PYTHON, "-m", "pytest", "-q"]
    + list(task_templates.PACKAGE_GATE_TESTS)
)
_BUGFIX_OVERRIDE = ["python3 -m pytest -q tests/test_a.py", "git diff --check"]
_BUGFIX_ROLES = ["reproduction", "regression"]


def _stored_override_card(
    repo: Path, task_id: str, **overrides: object
) -> dict[str, object]:
    kwargs = _from_template_kwargs(
        task_id=task_id,
        production_paths=["src/aiworkhub/a.py"],
        validation=list(_BUGFIX_OVERRIDE),
        validation_roles=list(_BUGFIX_ROLES),
    )
    kwargs.update(overrides)
    result = server.aiworkhub_task_create_from_template(**kwargs)  # type: ignore[arg-type]
    assert result["ok"] is True, result
    stored = task_store.get_task(repo, task_id)
    assert stored is not None
    assert result["template_provenance"]["expanded_contract_digest"] == (
        task_templates.expanded_contract_digest(stored)
    )
    return stored


def test_from_template_validation_override_keeps_package_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NF-2026-01041: the override used to drop the derived package gate.
    repo = _ready_repo(tmp_path, monkeypatch)
    stored = _stored_override_card(repo, "TASK_NF1041_GATE")
    assert stored["validation"] == [*_BUGFIX_OVERRIDE, _PACKAGE_GATE]
    assert stored["validation_roles"] == [*_BUGFIX_ROLES, "generic"]


def test_from_template_validation_override_naming_gate_is_not_duplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    validation = [*_BUGFIX_OVERRIDE, _PACKAGE_GATE]
    roles = [*_BUGFIX_ROLES, "generic"]
    stored = _stored_override_card(
        repo, "TASK_NF1041_NAMED", validation=validation, validation_roles=roles
    )
    assert stored["validation"] == validation
    assert stored["validation_roles"] == roles


def test_from_template_validation_override_outside_package_gets_no_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    stored = _stored_override_card(
        repo, "TASK_NF1041_OUTSIDE", production_paths=["src/a.py"]
    )
    assert stored["validation"] == _BUGFIX_OVERRIDE
    assert stored["validation_roles"] == _BUGFIX_ROLES


_CPP_VALIDATION = [
    "msbuild Server.sln /p:Configuration=Debug",
    "ctest --test-dir build -C Debug",
]


def test_nf1806_custom_validation_creates_cpp_card_from_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NF-2026-01806: a C++/MSBuild repo must be able to create a card through
    # the language-neutral template with its own build/test commands.
    repo = _ready_repo(tmp_path, monkeypatch)
    # The template's own work kind is generic, so its roles are too; launch
    # re-expands the card and compares roles exactly.
    roles = ["generic", "generic"]
    result = server.aiworkhub_task_create_from_template(
        **_from_template_kwargs(  # type: ignore[arg-type]
            task_id="TASK_NF1806_CPP",
            title="C++ session fix",
            objective="Fix the session handshake",
            template_id=task_templates.CALLER_VALIDATION_TEMPLATE_NAME,
            production_paths=["src/net/session.cpp"],
            test_paths=["tests/net/session_test.cpp"],
            validation=list(_CPP_VALIDATION),
            validation_roles=roles,
        )
    )
    assert result["ok"] is True, result
    assert result["template_provenance"]["template_name"] == "custom_validation"
    stored = task_store.get_task(repo, "TASK_NF1806_CPP")
    assert stored is not None
    assert stored["validation"] == _CPP_VALIDATION
    assert stored["validation_roles"] == roles
    assert not any(
        "pytest" in command or "ruff" in command for command in stored["validation"]
    )
    assert stored["allowed_writes"] == [
        "src/net/session.cpp",
        "tests/net/session_test.cpp",
    ]


def test_nf1806_template_list_discovers_custom_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    templates = server.aiworkhub_task_template_list()["templates"]
    by_name = {item["name"]: item for item in templates}
    entry = by_name["custom_validation"]
    assert entry["language_neutral"] is True
    assert entry["validation_source"] == "caller"
    assert entry["full_id"] == task_templates.template_full_id("custom_validation")
    assert entry["generates_pytest"] is False
    assert entry["generates_lint"] is False
    # The seven built-ins stay exactly TEMPLATE_IDS and carry no caller flag.
    assert task_templates.CALLER_VALIDATION_TEMPLATE_NAME not in (
        task_templates.TEMPLATE_IDS
    )
    for name in task_templates.TEMPLATE_IDS:
        assert by_name[name]["language_neutral"] is False
        assert by_name[name]["validation_source"] == "template"


def test_nf1806_custom_validation_show_names_cpp_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    shown = server.aiworkhub_task_template_show("custom_validation")
    assert shown["ok"] is True
    assert shown["template"]["language_neutral"] is True
    validation_guidance = shown["creation_guidance"]["validation"]
    assert "MSBuild" in validation_guidance
    assert "CTest" in validation_guidance
    for command in _CPP_VALIDATION:
        assert command in validation_guidance


def test_task_template_list_is_deterministic_and_repository_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)

    first = server.aiworkhub_task_template_list()
    second = server.aiworkhub_task_template_list()

    assert first == second
    assert first["ok"] is True
    assert first["registry_version"] == task_templates.REGISTRY_VERSION
    assert first["repository"] == core.repository_current()
    assert first["repository"]["repo_id"]
    templates = first["templates"]
    listed = [
        *task_templates.TEMPLATE_IDS,
        task_templates.CALLER_VALIDATION_TEMPLATE_NAME,
    ]
    assert [item["name"] for item in templates] == listed
    assert [item["full_id"] for item in templates] == [
        task_templates.template_full_id(name) for name in listed
    ]


def test_task_template_list_exposes_creation_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    item = server.aiworkhub_task_template_list()["templates"][0]
    assert {
        "name",
        "full_id",
        "definition_digest",
        "title",
        "objective",
        "task_type",
        "work_kind",
        "read_only",
        "production_path_policy",
        "test_path_policy",
        "read_first_fields",
        "generates_pytest",
        "generates_lint",
        "generates_diff_check",
    } <= item.keys()


def test_task_template_show_short_and_full_ids_are_equivalent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    name = "bugfix_with_regression"
    full_id = task_templates.template_full_id(name)

    short = server.aiworkhub_task_template_show(name)
    full = server.aiworkhub_task_template_show(full_id)

    assert short == full
    assert short["ok"] is True
    assert short["template"]["name"] == name
    assert short["template"]["full_id"] == full_id


@pytest.mark.parametrize(
    ("template_id", "reason"),
    [
        ("missing", "template_unknown"),
        ("bugfix_with_regression@v0:" + ("a" * 64), "template_version_stale"),
        (
            "bugfix_with_regression@v1:" + ("a" * 64),
            "template_digest_mismatch",
        ),
    ],
)
def test_task_template_show_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    template_id: str,
    reason: str,
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_template_show(template_id)
    assert result["ok"] is False
    assert result["reason"] == reason
    assert result["repository"]["repo_id"]


def test_task_template_show_documents_deterministic_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    guidance = server.aiworkhub_task_template_show(
        "implementation_with_tests"
    )["creation_guidance"]
    assert "aiworkhub_task_create_from_template" in guidance["selection"]
    assert "read_first" in guidance["scope"]
    assert "not mandatory changed outputs" in guidance["scope"]
    assert "behavioral roles" in guidance["validation"]
    assert "uncapped by default" in guidance["token_budget"]
    assert task_templates.AUDITED_CUSTOM_ESCAPE in guidance["exception"]


_WAVE_BINDING = {
    "roadmap_id": "RM-2026-00066",
    "goal_id": "lsp",
    "predecessor_task_id": "LSP_V1",
}


def test_template_create_forwards_wave_goal_binding_only_when_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_repo(tmp_path, monkeypatch)
    calls: list[dict[str, object]] = []

    def create(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"ok": False, "returncode": 2, "stderr": "stop"}

    monkeypatch.setattr(core, "create_task", create)
    kwargs = _from_template_kwargs(
        task_id="TASK_WAVE_TEMPLATE",
        # Prose that names a wave must never be read as a binding.
        title="Wave successor for RM-2026-00066 lsp after LSP_V1",
    )
    binding = dict(_WAVE_BINDING)

    server.aiworkhub_task_create_from_template(**kwargs)  # type: ignore[arg-type]
    server.aiworkhub_task_create_from_template(  # type: ignore[arg-type]
        **kwargs, wave_goal_binding=binding
    )

    # An old template caller reaches core with exactly the call it made
    # before the field existed; a declared binding is forwarded unchanged.
    assert "wave_goal_binding" not in calls[0]
    forwarded = calls[1].pop("wave_goal_binding")
    assert forwarded is binding
    assert forwarded == _WAVE_BINDING
    assert calls[1] == calls[0]


@pytest.mark.parametrize(
    ("binding", "code"),
    [
        ({"roadmap_id": "RM-2026-00066", "goal_id": "lsp"}, "keys"),
        ({**_WAVE_BINDING, "extra": "x"}, "keys"),
        ("RM-2026-00066/lsp/LSP_V1", "keys"),
        ({**_WAVE_BINDING, "roadmap_id": "not a roadmap"}, "roadmap_id"),
        ({**_WAVE_BINDING, "predecessor_task_id": 7}, "predecessor_task_id"),
        (
            {**_WAVE_BINDING, "predecessor_task_id": "TASK_WAVE_BAD"},
            "self_succession",
        ),
    ],
)
def test_template_create_malformed_wave_goal_binding_fails_closed_in_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding: object,
    code: str,
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    result = server.aiworkhub_task_create_from_template(  # type: ignore[arg-type]
        **_from_template_kwargs(task_id="TASK_WAVE_BAD"),
        wave_goal_binding=binding,
    )
    assert result["ok"] is False
    assert f"invalid_wave_goal_binding:{code}" in json.dumps(result)
    assert task_store.get_task(repo, "TASK_WAVE_BAD") is None
