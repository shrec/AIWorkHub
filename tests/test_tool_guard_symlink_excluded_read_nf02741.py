"""NF-2026-02741: the excluded bounded Read is decided on the resolved target, with a ceiling.

A symlink whose own name an exclusion rule matches is judged as the place it
resolves to: an indexed file stays R5, a non-excluded scratch file stays R8, a
symlink loop or a dangling link is denied. A ``limit`` above
``READ_LIMIT_CEILING`` is denied exactly like an unbounded Read.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from aiworkhub import source_graph, tool_guard_hook  # noqa: E402

_CEILING = tool_guard_hook.READ_LIMIT_CEILING


def _put(root: Path, rel: str, text: str = "x = 1\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _repo(tmp_path: Path, additions: dict[str, object] | None = None) -> Path:
    root = tmp_path / "repo"
    policy = {
        "schema_id": source_graph.POLICY_SCHEMA_ID,
        "revision": 1,
        "include_roots": [".scratch", "src"],
        **(additions or {}),
    }
    _put(root, ".aiworkhub/config/source_graph.json", json.dumps(policy))
    return root.resolve()


def _link(link: Path, target: Path) -> None:
    """Create ``link`` -> ``target``, or skip where this host cannot (capability probe)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"validation_unsupported_in_sandbox: symlink creation denied ({exc})")


def _read_rule(path: Path, root: Path, **extra: object) -> str | None:
    verdict = tool_guard_hook.decide("Read", {"file_path": str(path), **extra}, root)
    return None if verdict is None else verdict[0]


def test_the_ceiling_is_one_named_positive_integer() -> None:
    assert type(_CEILING) is int and _CEILING > 0
    assert "READ_LIMIT_CEILING" in tool_guard_hook.__all__


@pytest.mark.parametrize("limit", [1, 20, _CEILING])
def test_a_limit_up_to_the_ceiling_opens_the_excluded_read(tmp_path: Path, limit: int) -> None:
    root = _repo(tmp_path)
    notes = _put(root, ".scratch/s1/notes.txt")

    assert _read_rule(notes, root, limit=limit) is None


@pytest.mark.parametrize("limit", [_CEILING + 1, 10**9])
def test_a_limit_above_the_ceiling_is_denied_like_an_unbounded_read(
    tmp_path: Path, limit: int
) -> None:
    root = _repo(tmp_path)
    notes = _put(root, ".scratch/s1/notes.txt")

    assert _read_rule(notes, root) == "R8"
    assert _read_rule(notes, root, limit=limit) == "R8"
    assert _read_rule(notes, root, offset=1, limit=limit) == "R8"


def test_a_glob_excluded_copy_stays_readable_above_the_ceiling(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"exclude_globs": [".scratch/*/ov/**"]})
    copy = _put(root, ".scratch/s1/ov/notes.txt")

    # Unbounded is allowed here, so a limit above the ceiling is too.
    assert _read_rule(copy, root) is None
    assert _read_rule(copy, root, limit=_CEILING + 1) is None


def test_an_excluded_name_linking_to_an_indexed_file_is_judged_as_that_file(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    source = _put(root, "src/probe.py")
    link = root / ".scratch" / "s1" / "notes.txt"
    _link(link, source)

    assert _read_rule(source, root, limit=20) == "R5"
    assert _read_rule(link, root, limit=20) == "R5"
    assert _read_rule(link, root) == "R5"


def test_an_excluded_name_linking_to_a_non_excluded_scratch_file_stays_r8(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    probe = _put(root, ".scratch/s1/probe.py")
    link = root / ".scratch" / "s1" / "notes.txt"
    _link(link, probe)

    assert _read_rule(probe, root, limit=20) == "R8"
    assert _read_rule(link, root, limit=20) == "R8"


def test_an_excluded_name_linking_outside_the_repository_is_judged_as_that_place(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    outside = _put(tmp_path, "outside/probe.py")
    link = root / ".scratch" / "s1" / "notes.txt"
    _link(link, outside)

    # The excluded-read decision never opens it: R8/R5 judge the resolved place.
    assert _read_rule(link, root, limit=20) == _read_rule(outside, root, limit=20)


def test_a_symlink_loop_with_an_excluded_name_is_denied(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    first = root / ".scratch" / "s1" / "notes.txt"
    second = root / ".scratch" / "s1" / "loop.txt"
    _link(first, second)
    _link(second, first)

    assert _read_rule(first, root, limit=20) is not None
    assert _read_rule(second, root, limit=20) is not None


def test_a_dangling_link_with_an_excluded_name_is_denied(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    link = root / ".scratch" / "s1" / "notes.txt"
    _link(link, root / ".scratch" / "s1" / "gone.txt")

    assert _read_rule(link, root, limit=20) == "R8"


@pytest.mark.parametrize("error", [RuntimeError("Symlink loop"), OSError(40, "loop")])
def test_an_unresolvable_target_is_denied_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    # Runs on every host: a resolution that raises (a loop on Python < 3.13) is
    # simulated, so the fail-closed branch is exercised without a real symlink.
    root = _repo(tmp_path)
    notes = _put(root, ".scratch/s1/notes.txt")
    assert _read_rule(notes, root, limit=20) is None
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "notes.txt":
            raise error
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)

    assert _read_rule(notes, root, limit=20) == "R8"


def test_the_managed_hook_is_a_byte_copy_of_the_guard() -> None:
    hook = _REPO / ".claude" / "hooks" / "aiworkhub_tool_guard.py"
    source = _REPO / "src" / "aiworkhub" / "tool_guard_hook.py"

    assert hook.read_bytes() == source.read_bytes()
