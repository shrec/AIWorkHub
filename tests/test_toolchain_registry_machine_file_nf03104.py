"""NF-2026-03104: one machine-level toolchain registry valid for every repository.

``~/.config/aiworkhub/toolchains.json`` (or ``AIWORKHUB_TOOLCHAINS_FILE``) is merged
under ``<repo>/.aiworkhub/config/toolchains.json`` by the coordinator; ``{home}`` and
``{env:NAME}`` are expanded before sealing; a launched worker never reads it.
Every file here lives in ``tmp_path``: the developer's real machine file is never read.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, toolchain_registry
from aiworkhub.worker_workspace import WorkspaceError

_SCHEMA = toolchain_registry.REGISTRY_SCHEMA_ID


@pytest.fixture(autouse=True)
def _coordinator_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests run in a worker sandbox too: start as the coordinator, never a worker."""
    for name in list(os.environ):
        if name.startswith(toolchain_registry.WORKER_BINDING_ENV_PREFIX):
            monkeypatch.delenv(name)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub" / "config").mkdir(parents=True)
    return root


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "machine" / "toolchains.json"
    path.parent.mkdir()
    monkeypatch.setenv(toolchain_registry.MACHINE_REGISTRY_ENV, str(path))
    return path


def _entry(directory: Path, *executables: str, **extra: Any) -> dict[str, Any]:
    return {"executables": list(executables), "roots": [str(directory)], **extra}


def _document(**entries: dict[str, Any]) -> dict[str, Any]:
    return {"schema_id": _SCHEMA, "toolchains": entries}


def _write(path: Path, document: object) -> bytes:
    raw = json.dumps(document).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _repo_file(repo: Path) -> Path:
    return repo / toolchain_registry.REGISTRY_RELATIVE_PATH


def _merged(repo: Path) -> dict[str, Any]:
    raw = toolchain_registry._read_registry_bytes(repo)
    assert raw is not None
    return json.loads(raw)["toolchains"]


# --- machine file only / byte-exact passthrough -------------------------------


def test_a_machine_file_alone_registers_a_toolchain_for_a_repo_without_one(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    sdk = tmp_path / "sdk"
    _write(machine, _document(sdk=_entry(sdk, "sdkcc")))

    assert not _repo_file(repo).exists()
    toolchain = toolchain_registry.registered_toolchain("sdkcc", repo)
    assert toolchain is not None and toolchain.roots == (os.path.normpath(sdk),)
    status = toolchain_registry.registry_status(repo)
    assert status["state"] == "valid"
    assert [(row["name"], row["source"]) for row in status["toolchains"]] == [("sdk", "machine")]


def test_without_a_machine_file_or_token_the_repository_bytes_are_returned_exactly(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    raw = _write(_repo_file(repo), _document(a=_entry(tmp_path / "a", "acc")))
    raw = b"  " + raw + b"\n"  # not canonical: only a passthrough keeps this byte for byte
    _repo_file(repo).write_bytes(raw)

    assert not machine.exists()
    assert toolchain_registry._read_registry_bytes(repo) == raw
    assert toolchain_registry.registry_digest(repo) == hashlib.sha256(raw).hexdigest()
    assert toolchain_registry.load_registry(repo).sha256 == hashlib.sha256(raw).hexdigest()


def test_no_file_anywhere_is_absent_and_the_hint_names_both_files(repo: Path, machine: Path) -> None:
    assert toolchain_registry._read_registry_bytes(repo) is None
    status = toolchain_registry.registry_status(repo)
    hint = status["hint"]
    assert status["state"] == "absent"
    assert len(hint) <= 700
    assert ".aiworkhub/config/toolchains.json" in hint and "toolchains.json" in hint
    assert toolchain_registry.MACHINE_REGISTRY_DISPLAY in hint
    assert _SCHEMA in hint and "docs/GETTING_STARTED.md" in hint


# --- merge --------------------------------------------------------------------


def test_the_repository_wins_by_id_and_by_executable_and_nothing_refuses(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    _write(_repo_file(repo), _document(shared=_entry(tmp_path / "repo-sdk", "cc", "sc")))
    _write(
        machine,
        _document(
            shared=_entry(tmp_path / "machine-sdk", "machine_only"),  # same id
            other=_entry(tmp_path / "other", "cc", "ld"),  # same executable under another id
            clash=_entry(tmp_path / "clash", "sc"),  # nothing left: disappears
        ),
    )

    registry = toolchain_registry.load_registry(repo)

    assert [tc.id for tc in registry.toolchains] == ["other", "shared"]
    assert registry.for_executable("cc").id == "shared"  # type: ignore[union-attr]
    assert registry.get("other").executables == ("ld",)  # type: ignore[union-attr]
    assert registry.get("shared").roots == (os.path.normpath(tmp_path / "repo-sdk"),)  # type: ignore[union-attr]
    assert registry.for_executable("machine_only") is None
    sources = {r["name"]: r["source"] for r in toolchain_registry.registry_status(repo)["toolchains"]}
    assert sources == {"other": "machine", "shared": "repository"}


def test_a_duplicate_executable_inside_one_file_still_refuses(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    _write(machine, _document(a=_entry(tmp_path / "a", "cc"), b=_entry(tmp_path / "b", "cc")))
    with pytest.raises(WorkspaceError, match="executable_in_two_toolchains:cc"):
        toolchain_registry.load_registry(repo)

    machine.unlink()
    _write(_repo_file(repo), _document(a=_entry(tmp_path / "a", "cc"), b=_entry(tmp_path / "b", "cc")))
    with pytest.raises(WorkspaceError, match="executable_in_two_toolchains:cc"):
        toolchain_registry.load_registry(repo)


def test_the_sealed_bundle_and_digest_cover_the_merged_document(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    _write(_repo_file(repo), _document(a=_entry(tmp_path / "a", "acc")))
    _write(machine, _document(m=_entry(tmp_path / "m", "mcc")))

    sealed = toolchain_registry.seal_registry_bundle(repo)
    raw = base64.b64decode(sealed["registry_b64"])

    assert sealed["digest"] == hashlib.sha256(raw).hexdigest()
    assert sealed["digest"] == toolchain_registry.registry_digest(repo)
    assert sorted(json.loads(raw)["toolchains"]) == ["a", "m"]
    assert raw == json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode("utf-8")


def test_a_merge_over_the_toolchain_limit_refuses_by_name(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    half = toolchain_registry.MAX_TOOLCHAINS // 2 + 1
    _write(_repo_file(repo), _document(**{f"r{i}": _entry(tmp_path / "r", f"rc{i}") for i in range(half)}))
    _write(machine, _document(**{f"m{i}": _entry(tmp_path / "m", f"mc{i}") for i in range(half)}))
    with pytest.raises(WorkspaceError, match="toolchain_registry_invalid:merged_toolchains_exceed_limit"):
        toolchain_registry.load_registry(repo)


# --- tokens -------------------------------------------------------------------


def test_home_and_env_tokens_are_expanded_in_both_files(
    repo: Path, machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "profile"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("NF03104_SDK", str(tmp_path / "sdk"))
    _write(
        machine,
        _document(
            m=_entry(
                tmp_path / "unused", "mcc", path_prepend=["{home}/m/bin"]
            )
            | {
                "roots": ["{home}/m", "{env:NF03104_SDK}/x"],
                "env": {"M_HOME": "{home}/m", "TMP_DIR": "{request_temp}/m"},
            }
        ),
    )
    _write(
        _repo_file(repo),
        _document(r=_entry(tmp_path / "unused", "rcc") | {"roots": ["{env:NF03104_SDK}/r"]}),
    )

    registry = toolchain_registry.load_registry(repo)

    m = registry.get("m")
    assert m is not None
    assert m.roots == (os.path.normpath(home / "m"), os.path.normpath(tmp_path / "sdk" / "x"))
    assert m.path_prepend == (os.path.normpath(home / "m" / "bin"),)
    assert dict(m.env)["M_HOME"] == str(home) + "/m"
    assert dict(m.env)["TMP_DIR"] == "{request_temp}/m"  # stays late-bound
    assert registry.get("r").roots == (os.path.normpath(tmp_path / "sdk" / "r"),)  # type: ignore[union-attr]


@pytest.mark.parametrize("where", ["machine", "repository"])
@pytest.mark.parametrize("value", ["unset", "empty"])
def test_an_unset_or_empty_variable_refuses_naming_it_and_the_file(
    repo: Path,
    machine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    value: str,
) -> None:
    monkeypatch.delenv("NF03104_MISSING", raising=False)
    if value == "empty":
        monkeypatch.setenv("NF03104_MISSING", "")
    path = machine if where == "machine" else _repo_file(repo)
    _write(path, _document(a=_entry(tmp_path / "a", "acc") | {"roots": ["{env:NF03104_MISSING}/a"]}))

    with pytest.raises(WorkspaceError) as caught:
        toolchain_registry.load_registry(repo)

    text = str(caught.value)
    assert text.startswith("toolchain_registry_invalid:")
    assert "NF03104_MISSING" in text and str(path) in text
    status = toolchain_registry.registry_status(repo)
    assert status["state"] == "invalid" and str(path) in status["reason"]


# --- refusals still hold for machine entries ----------------------------------


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda e, repo: e.update(roots=["relative/sdk"]), "roots_not_absolute"),
        (lambda e, repo: e.update(roots=[str(repo / "inside")]), "roots_inside_repository"),
        (lambda e, repo: e.update(executables=["pytest"]), "executable_reserved"),
        (lambda e, repo: e.update(path_prepend=["bin"]), "path_prepend_not_absolute"),
    ],
    ids=["relative", "inside_repo", "reserved_python", "relative_prepend"],
)
def test_machine_entries_keep_every_registry_refusal_and_name_the_file(
    repo: Path, machine: Path, tmp_path: Path, mutate: Any, reason: str
) -> None:
    entry = _entry(tmp_path / "sdk", "sdkcc")
    mutate(entry, repo)
    _write(machine, _document(sdk=entry))

    with pytest.raises(WorkspaceError) as caught:
        toolchain_registry.load_registry(repo)

    assert f"toolchain_registry_invalid:{reason}" in str(caught.value)
    assert str(machine) in str(caught.value)


def test_a_machine_schema_mismatch_and_bad_json_name_the_machine_file(
    repo: Path, machine: Path
) -> None:
    machine.write_text(json.dumps({"schema_id": "aiworkhub.toolchains.v0", "toolchains": {}}))
    with pytest.raises(WorkspaceError, match="schema_id_mismatch") as caught:
        toolchain_registry.load_registry(repo)
    assert str(machine) in str(caught.value)

    machine.write_text("{not json")
    status = toolchain_registry.registry_status(repo)
    assert status["state"] == "invalid"
    assert status["reason"].startswith("toolchain_registry_invalid:not_json")
    assert str(machine) in status["reason"]


def test_a_repository_refusal_text_is_unchanged_by_a_machine_file(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    _write(machine, _document(m=_entry(tmp_path / "m", "mcc")))
    _write(_repo_file(repo), {"schema_id": "aiworkhub.toolchains.v0", "toolchains": {}})

    assert (
        toolchain_registry.registry_status(repo)["reason"]
        == "toolchain_registry_invalid:schema_id_mismatch"
    )


# --- a sandboxed process never reads the machine file -------------------------


def _sandbox_fixture_files(repo: Path, machine: Path, tmp_path: Path) -> bytes:
    raw = _write(_repo_file(repo), _document(a=_entry(tmp_path / "a", "acc")))
    _write(machine, _document(m=_entry(tmp_path / "m", "mcc")))
    return raw


def test_a_worker_process_reads_the_repository_file_only(
    repo: Path, machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _sandbox_fixture_files(repo, machine, tmp_path)
    assert sorted(_merged(repo)) == ["a", "m"]  # the coordinator sees both

    monkeypatch.setenv("AIWORKHUB_WORKER_MCP_REQUEST_ID", "req-nf03104")

    assert toolchain_registry._in_worker_sandbox()
    assert toolchain_registry._read_registry_bytes(repo) == raw
    assert [tc.id for tc in toolchain_registry.load_registry(repo).toolchains] == ["a"]
    assert toolchain_registry.registered_toolchain("mcc", repo) is None
    assert "machine_path" not in toolchain_registry.registry_consulted(repo)
    sealed = toolchain_registry.seal_registry_bundle(repo)
    assert base64.b64decode(sealed["registry_b64"]) == raw


def test_a_redirected_home_in_a_worker_never_finds_a_machine_file(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "worker-home"
    default = home / ".config" / "aiworkhub" / "toolchains.json"
    default.parent.mkdir(parents=True)
    _write(default, _document(m=_entry(tmp_path / "m", "mcc")))
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv(toolchain_registry.MACHINE_REGISTRY_ENV, raising=False)
    monkeypatch.setattr(core, "DEFAULT_COORDINATOR_TOKEN_FILE", home / ".config/aiworkhub/token")
    assert toolchain_registry.machine_registry_path() == default
    assert [tc.id for tc in toolchain_registry.load_registry(repo).toolchains] == ["m"]

    monkeypatch.setenv("AIWORKHUB_WORKER_MCP_REPO", str(repo))

    assert toolchain_registry.load_registry(repo).toolchains == ()
    assert toolchain_registry._read_registry_bytes(repo) is None


def test_a_worker_naming_its_own_machine_file_is_still_refused(
    repo: Path, machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(machine, _document(m=_entry(tmp_path / "m", "mcc")))  # AIWORKHUB_TOOLCHAINS_FILE is set
    monkeypatch.setenv("AIWORKHUB_WORKER_MCP_TASK_ID", "needfix-NF-2026-03104")

    assert toolchain_registry.load_registry(repo).toolchains == ()


def test_the_unsealed_in_sandbox_fallback_never_reads_the_machine_file(
    repo: Path, machine: Path, tmp_path: Path
) -> None:
    raw = _sandbox_fixture_files(repo, machine, tmp_path)
    unsealed = toolchain_registry.LaunchBoundRegistry(
        root=repo, digest="unreadable", registry_b64=None
    )

    assert unsealed.registry_bytes() == raw  # coordinator process, yet repository only
    assert toolchain_registry.load_registry(unsealed).get("m") is None


# --- single definition / conftest / docs --------------------------------------


def test_the_default_machine_file_sits_beside_the_coordinator_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(toolchain_registry.MACHINE_REGISTRY_ENV, raising=False)
    assert toolchain_registry.machine_registry_path() == (
        core.DEFAULT_COORDINATOR_TOKEN_FILE.parent / "toolchains.json"
    )


def test_the_worker_binding_prefix_covers_every_bound_variable() -> None:
    from aiworkhub import worker_ai_tools_mcp

    assert worker_ai_tools_mcp.BOUND_ENV_VARS
    assert all(
        name.startswith(toolchain_registry.WORKER_BINDING_ENV_PREFIX)
        for name in worker_ai_tools_mcp.BOUND_ENV_VARS
    )


def test_conftest_points_the_suite_at_a_machine_file_that_does_not_exist() -> None:
    configured = os.environ.get(toolchain_registry.MACHINE_REGISTRY_ENV, "")
    assert configured and not Path(configured).exists()
    assert Path(configured) != Path.home() / ".config" / "aiworkhub" / "toolchains.json"


def test_the_toolchain_registry_doc_section_documents_the_machine_file() -> None:
    doc = Path(__file__).resolve().parents[1] / "docs" / "GETTING_STARTED.md"
    data = doc.read_bytes()
    start = data.index(b"### Toolchain registry")
    section = data[start : data.index(b"\n## 3.", start)]

    # One line ending throughout: CRLF in a Windows checkout, LF in git and on Linux.
    assert section.count(b"\r\n") in (0, section.count(b"\n"))
    text = section.decode("utf-8")
    for needle in (
        "~/.config/aiworkhub/toolchains.json",
        "AIWORKHUB_TOOLCHAINS_FILE",
        "{home}",
        "{env:NAME}",
        "GRADLE_RO_DEP_CACHE",
        "GRADLE_USER_HOME",
        "PLATFORMIO_CORE_DIR",
        "CARGO_HOME",
        "QTDIR",
    ):
        assert needle in text
    assert len(re.findall(r"^#{2,3} ", text, flags=re.M)) == 1  # only its own heading
    for block in re.findall(r"```json\r?\n(.*?)```", text, flags=re.S):
        assert json.loads(block)["schema_id"] == _SCHEMA
