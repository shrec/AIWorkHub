"""NF-2026-02837: create widens a card to the tracked files that pin a written file's sha256."""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
for _path in (_TESTS.parent / "src", _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import core, needfix_store, task_store, task_templates  # noqa: E402
from aiworkhub import digest_pin_dependents as pins  # noqa: E402

# The owner of the create fixtures; reused, never copied.
create_base = importlib.import_module("test_policy_derived_allowed_writes_nf01946")
manager_repo = create_base.manager_repo

KEY = pins.DEPENDENTS_KEY
WRITTEN = "src/a.txt"
MANIFEST = "data/b.json"
OTHER = "docs/other.md"
CONTENT = b"pinned content\n"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
PINNED = {WRITTEN: [MANIFEST]}

# What ``repo`` reports as tracked. Only the first test below needs a real git index.
_TRACKED: set[str] = set()


def _write(root: Path, files: dict[str, bytes]) -> None:
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _track(root: Path, files: dict[str, bytes]) -> None:
    _write(root, files)
    _TRACKED.update(files)


def _manifest(digest: str = DIGEST) -> bytes:
    return json.dumps({"sha256": digest}).encode()


@pytest.fixture
def repo(manager_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A repo whose tracked files pin nothing yet."""
    _TRACKED.clear()
    monkeypatch.setattr(pins, "repository_tracked_paths", lambda _root: frozenset(_TRACKED))
    _track(manager_repo, {WRITTEN: CONTENT, OTHER: b"nothing pinned here\n"})
    pins.cache_clear()
    yield manager_repo
    pins.cache_clear()


@pytest.fixture
def pinned(repo: Path) -> Path:
    _track(repo, {MANIFEST: _manifest()})
    return repo


def _create(task_id: str, **overrides: Any) -> dict[str, Any]:
    return core.create_task(
        **create_base._create_args(
            task_id, **{"allowed_writes": [WRITTEN], "required_outputs": [WRITTEN], **overrides}
        )
    )


# --- create_task ---------------------------------------------------------------------------


def test_only_files_git_tracks_join_the_scope(manager_repo: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git executable not available to track fixture files")
    _write(manager_repo, {
        WRITTEN: CONTENT, MANIFEST: _manifest(), "data/untracked.json": _manifest(),
    })
    for args in (["init", "-q"], ["add", "--", WRITTEN, MANIFEST]):
        done = subprocess.run(
            [git, "-C", str(manager_repo), *args], check=False, capture_output=True
        )
        assert done.returncode == 0, done.stderr

    created = _create("T_GIT")

    assert created["ok"] is True, created
    assert created[KEY] == PINNED
    assert json.loads(created["stdout"])["allowed_writes"] == [WRITTEN, MANIFEST]


def test_create_adds_the_dependent_and_an_identical_retry_reconciles(pinned: Path) -> None:
    created = _create("T_PIN")

    assert created["ok"] is True, created
    assert created[KEY] == PINNED
    assert pins.SCAN_TRUNCATED_KEY not in created
    stored = task_store.get_task(pinned, "T_PIN")
    assert stored is not None
    assert stored["allowed_writes"] == [WRITTEN, MANIFEST]
    assert stored[KEY] == PINNED

    retry = _create("T_PIN")

    assert retry["ok"] is True, retry
    assert retry["receipt_state"] == "existing_identical"
    assert retry[KEY] == PINNED


@pytest.mark.parametrize("late_pin", ["locks/late.json", "data/late.json"])
def test_an_identical_retry_keeps_the_stored_scope_when_the_pins_changed(
    pinned: Path, late_pin: str
) -> None:
    created = _create("T_RETRY", forbidden=["locks"])
    assert created[KEY] == PINNED, created
    _track(pinned, {late_pin: _manifest()})

    retry = _create("T_RETRY", forbidden=["locks"])

    assert retry["ok"] is True, retry
    assert retry["receipt_state"] == "existing_identical"
    assert retry[KEY] == PINNED
    stored = task_store.get_task(pinned, "T_RETRY")
    assert stored is not None
    assert stored["allowed_writes"] == [WRITTEN, MANIFEST]
    # A new card over the same files does see the late pin.
    fresh = _create("T_FRESH", forbidden=["locks"])
    if late_pin.startswith("locks/"):
        assert fresh["stderr"] == f"digest_pin_dependent_outside_allowed_writes:{late_pin}"
    else:
        assert fresh[KEY] == {WRITTEN: [MANIFEST, late_pin]}


def test_a_dependent_the_caller_declared_is_not_reported_as_added(pinned: Path) -> None:
    writes = [WRITTEN, MANIFEST]

    created = _create("T_DECLARED", allowed_writes=writes)
    retry = _create("T_DECLARED", allowed_writes=writes)

    assert created[KEY] == {}
    assert json.loads(created["stdout"])["allowed_writes"] == writes
    assert retry["receipt_state"] == "existing_identical", retry


def test_create_adds_nothing_when_no_tracked_file_pins_a_digest(repo: Path) -> None:
    # An untracked file that pins the digest is not a dependent.
    (repo / "untracked.json").write_bytes(_manifest())

    created = _create("T_NONE")

    assert created["ok"] is True, created
    assert created[KEY] == {}
    assert pins.SCAN_TRUNCATED_KEY not in created
    card = json.loads(created["stdout"])
    assert card["allowed_writes"] == [WRITTEN]
    assert KEY not in card


@pytest.mark.parametrize("forbidden", [MANIFEST, "data", "data/*.json"])
def test_a_forbidden_dependent_refuses_creation_and_writes_no_card(
    pinned: Path, forbidden: str
) -> None:
    refused = _create("T_FORBIDDEN", forbidden=[forbidden])

    assert refused["ok"] is False
    assert refused["stderr"] == f"digest_pin_dependent_outside_allowed_writes:{MANIFEST}"
    assert refused["reason"] == "forbidden"
    assert refused["pinned_path"] == WRITTEN
    assert task_store.get_task(pinned, "T_FORBIDDEN") is None


def test_a_card_created_from_a_template_is_not_widened(repo: Path) -> None:
    expanded = task_templates.expand_template(
        "implementation_with_tests",
        production_paths=["src/mod.py"],
        test_paths=["tests/test_mod.py"],
        mandatory_changed_outputs=["src/mod.py"],
    )
    source = b"VALUE = 1\n"
    _track(repo, {"src/mod.py": source})
    fields = {
        name: expanded[name]
        for name in (
            "allowed_writes", "required_outputs", "validation", "validation_roles", "read_first",
        )
    }
    classified = _create("T_CLASSIFIED", **fields)
    assert classified["ok"] is True, classified
    receipt = json.loads(classified["stdout"])["template_provenance"]
    _track(repo, {MANIFEST: _manifest(hashlib.sha256(source).hexdigest())})

    created = _create("T_TEMPLATE", template_provenance=receipt, **fields)
    plain = _create("T_PLAIN", **fields)

    assert created["ok"] is True, created
    assert created[KEY] == {}
    assert json.loads(created["stdout"])["allowed_writes"] == expanded["allowed_writes"]
    # The same card without the receipt is widened, so the skip is what is measured.
    assert plain["ok"] is True, plain
    assert plain[KEY] == {"src/mod.py": [MANIFEST]}


def test_a_read_only_card_is_not_widened_or_scanned(
    pinned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pins, "find_dependents", lambda *a: pytest.fail("scanned"))

    created = _create("T_READ_ONLY", allowed_writes=[], required_outputs=[], read_only=True)

    assert created["ok"] is True, created
    assert created[KEY] == {}
    assert json.loads(created["stdout"])["allowed_writes"] == []


def test_a_second_create_reuses_the_cache_and_a_changed_file_is_rescanned(pinned: Path) -> None:
    first = _create("T_CACHE_1")
    scanned = pins.cache_info()
    assert scanned.misses == 2  # the manifest and the other file, never the written one
    assert scanned.hits == 0

    second = _create("T_CACHE_2")
    reused = pins.cache_info()

    assert reused.misses == scanned.misses
    assert reused.hits == 2
    assert second[KEY] == first[KEY] == PINNED
    (pinned / MANIFEST).write_bytes(b"{}")

    third = _create("T_CACHE_3")

    assert pins.cache_info().misses == scanned.misses + 1
    assert third[KEY] == {}


def test_needfix_convert_inherits_the_widening(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    near = "src/near.py"
    _track(repo, {
        near: CONTENT,
        MANIFEST: _manifest(),
        "tests/test_near.py": b"def test_near():\n    pass\n",
    })
    # A converted card requires a callback, so its origin session must be a real UUID.
    identity = {
        "provider": "claude",
        "session_id": "3f2b8c1e-5d47-4a96-8e0b-7c1d9a2f6b34",
        "route_state": "verified",
    }
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(identity))
    needfix_store.initialize_repository(repo)
    core.previewed_plan_cache_invalidate()
    record = needfix_store.add_needfix(
        repo,
        title="NF-2026-02837 digest pin dependents",
        description="A file that pins a written file's digest joins the scope at conversion.",
        status="accepted",
        kind="bug",
    )
    preview = core.needfix_preview_convert(record["id"], task_plan={
        "runner": "opencode_go_gemini-4-argon-contributor",
        "topic": "needfix-convert",
        "allowed_writes": [near],
        "required_outputs": [near],
        "validation": ["pytest -q tests/test_near.py"],
    })
    assert preview["convertible"] is True, preview

    committed = core.needfix_convert(record["id"], plan_digest=preview["plan_digest"])
    core.previewed_plan_cache_invalidate()

    stored = task_store.get_task(repo, committed["converted_task_id"])
    assert stored is not None
    assert MANIFEST in stored["allowed_writes"]
    assert stored[KEY] == {near: [MANIFEST]}


# --- find_dependents -----------------------------------------------------------------------


def test_an_uppercase_digest_matches_and_a_longer_hex_run_does_not(repo: Path) -> None:
    _track(repo, {"upper.lock": DIGEST.upper().encode(), "longer.txt": (DIGEST + "0").encode()})

    assert pins.find_dependents(repo, [WRITTEN]) == {WRITTEN: ["upper.lock"]}


def test_directories_globs_missing_and_escaping_paths_are_not_hashed(pinned: Path) -> None:
    (pinned.parent / "outside.txt").write_bytes(CONTENT)

    found = pins.find_dependents(pinned, ["src", "src/*.txt", "src/new.txt", "../outside.txt"])

    assert found == {}
    assert found.scan_truncated is False
    assert pins.cache_info().misses == 0


def test_an_empty_written_file_has_no_dependents(repo: Path) -> None:
    _track(repo, {
        "src/__init__.py": b"", "data/empty.json": _manifest(hashlib.sha256(b"").hexdigest()),
    })

    found = pins.find_dependents(repo, ["src/__init__.py"])

    assert found == {}
    assert found.scan_truncated is False


def test_a_written_file_that_cannot_be_examined_is_reported(
    pinned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pins, "_stat_regular", lambda _path: pins.CAUSE_UNREADABLE)

    found = pins.find_dependents(pinned, [WRITTEN])

    assert found == {}
    assert found.truncation_causes == [pins.CAUSE_UNREADABLE]


def test_a_binary_file_is_skipped_without_truncation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pins, "MAX_FILE_BYTES", 80)
    _track(repo, {"image.bin": b"\0" + DIGEST.encode() + b"x" * 100})

    found = pins.find_dependents(repo, [WRITTEN])

    assert found == {}
    assert found.scan_truncated is False


@pytest.mark.parametrize(
    ("bound", "cause"),
    [("MAX_FILE_BYTES", pins.CAUSE_FILE_BYTES), ("MAX_TOTAL_BYTES", pins.CAUSE_TOTAL_BYTES)],
)
def test_a_bound_is_reported_and_never_read_as_no_dependents(
    pinned: Path, monkeypatch: pytest.MonkeyPatch, bound: str, cause: str
) -> None:
    monkeypatch.setattr(pins, bound, 40)

    first = pins.find_dependents(pinned, [WRITTEN])
    again = pins.find_dependents(pinned, [WRITTEN])

    assert first == again == {}
    assert first.scan_truncated is True
    assert first.truncation_causes == again.truncation_causes == [cause]
    created = _create("T_TRUNCATED")
    assert created["ok"] is True, created
    assert created[pins.SCAN_TRUNCATED_KEY] == [cause]


def test_an_unreadable_file_is_reported_and_retried(
    pinned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_candidate: Any) -> Any:
        raise PermissionError("denied")

    with monkeypatch.context() as patched:
        patched.setattr(pins, "_scan_file", refuse)
        assert pins.find_dependents(pinned, [WRITTEN]).truncation_causes == [
            pins.CAUSE_UNREADABLE
        ]

    found = pins.find_dependents(pinned, [WRITTEN])
    assert found == PINNED
    assert found.scan_truncated is False


def test_a_missing_tracked_file_list_is_reported(pinned: Path) -> None:
    _TRACKED.clear()

    found = pins.find_dependents(pinned, [WRITTEN])

    assert found == {}
    assert found.truncation_causes == [pins.CAUSE_NO_TRACKED_PATHS]


# --- widen_allowed_writes ------------------------------------------------------------------


def test_one_dependent_of_two_written_files_is_appended_once(repo: Path) -> None:
    second = b"second\n"
    _track(repo, {
        "src/c.txt": second,
        MANIFEST: _manifest() + _manifest(hashlib.sha256(second).hexdigest()),
    })

    widening = pins.widen_allowed_writes(repo, [WRITTEN, "src/c.txt"], [])

    assert widening.allowed_writes == [WRITTEN, "src/c.txt", MANIFEST]
    assert widening.appended == {WRITTEN: [MANIFEST], "src/c.txt": [MANIFEST]}


def test_a_dependent_past_the_path_limit_is_refused(
    pinned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_templates, "MAX_PATHS_PER_FIELD", 1)

    widening = pins.widen_allowed_writes(pinned, [WRITTEN], [])

    assert widening.refused_path == MANIFEST
    assert widening.allowed_writes == [WRITTEN]
    assert widening.refusal_fields["reason"] == "allowed_writes_path_limit"
    assert widening.refusal_fields["allowed_writes_limit"] == 1


@pytest.mark.parametrize("entry", ["tests/**", "tests/"])
def test_a_dependent_a_declared_glob_or_directory_covers_is_already_in_scope(
    repo: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    _track(repo, {"src/x.py": CONTENT, "tests/data/pin.json": _manifest()})
    declared = ["src/x.py", entry]
    monkeypatch.setattr(task_templates, "MAX_PATHS_PER_FIELD", len(declared))
    assert pins.find_dependents(repo, declared) == {"src/x.py": ["tests/data/pin.json"]}

    widening = pins.widen_allowed_writes(repo, declared, [])

    assert widening.refused_path is None
    assert widening.allowed_writes == declared
    assert widening.appended == {}
