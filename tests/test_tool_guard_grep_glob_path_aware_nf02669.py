"""NF-2026-02669: built-in Grep/Glob are judged by the place they search.

The tool guard denies built-in Grep (R1) and Glob (R2) only when the target is
inside the repository and indexed -- the same membership/gitignore test Read
and the shell rules use. An outside, gitignored or unindexed target is allowed;
a ``path`` that names no resolvable place is denied (fail closed). With the
guard installed the installer drops exactly the six path-blind raw-discovery
denies an earlier install wrote; without it they stay.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import provider_tool_guards, source_graph, tool_guard_hook  # noqa: E402
from aiworkhub.runtime_adapters import CLAUDE_RAW_DISCOVERY_DENIES  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
MATCHER = "Bash|PowerShell|Read|Edit|Write|Grep|Glob"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub" / "runtime").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "x.py").write_bytes(b"foo = 1\n")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.py").write_bytes(b"foo = 2\n")
    return root.resolve()


def _git(root: Path, *args: str) -> None:
    # Run from inside the scratch tree: a sandboxed child may be unable to
    # stat the inherited cwd ("unable to get current working directory").
    subprocess.run(["git", "-C", str(root), *args], check=True, cwd=root)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "gitrepo"
    root.mkdir()
    try:
        _git(root, "init", "-q")
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"validation_unsupported_in_sandbox: git unavailable ({exc})")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / ".aiworkhub" / "runtime").mkdir(parents=True)
    (root / ".gitignore").write_text("out/\n.aiworkhub/\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "x.py").write_text("foo = 1\n", encoding="utf-8")
    (root / "out").mkdir()
    (root / "out" / "bundle.js").write_text("var foo = 1;\n", encoding="utf-8")
    _git(root, "add", ".gitignore", "src/x.py")
    _git(root, "commit", "-qm", "init")
    return root.resolve()


def _decide(root: Path, tool: str, tool_input: dict[str, Any]) -> tuple[str, str] | None:
    return tool_guard_hook.decide(tool, tool_input, root, str(root), "session-1")


# --- Grep (R1) ---------------------------------------------------------------


def test_grep_without_a_path_searches_the_cwd_and_is_denied(repo: Path) -> None:
    verdict = _decide(repo, "Grep", {"pattern": "foo"})
    assert verdict is not None and verdict[0] == "R1"


@pytest.mark.parametrize("path", ["src", "src/x.py", "", "  "])
def test_grep_of_indexed_source_is_denied(repo: Path, path: str) -> None:
    verdict = _decide(repo, "Grep", {"pattern": "foo", "path": path})
    assert verdict is not None and verdict[0] == "R1"


def test_grep_of_an_absolute_indexed_path_is_denied(repo: Path) -> None:
    verdict = _decide(repo, "Grep", {"pattern": "foo", "path": str(repo / "src")})
    assert verdict is not None and verdict[0] == "R1"


def test_grep_of_an_excluded_dir_is_allowed(repo: Path) -> None:
    assert _decide(repo, "Grep", {"pattern": "foo", "path": "node_modules"}) is None
    assert _decide(repo, "Grep", {"pattern": "foo", "path": "node_modules/pkg/index.py"}) is None


def test_grep_outside_the_repository_is_allowed(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "y.py").write_bytes(b"foo = 3\n")
    assert _decide(repo, "Grep", {"pattern": "foo", "path": str(outside)}) is None
    assert _decide(repo, "Grep", {"pattern": "foo", "path": str(outside / "y.py")}) is None


def test_grep_of_a_gitignored_dir_is_allowed(git_repo: Path) -> None:
    assert _decide(git_repo, "Grep", {"pattern": "foo", "path": "out"}) is None
    assert _decide(git_repo, "Grep", {"pattern": "foo", "path": "out/bundle.js"}) is None
    verdict = _decide(git_repo, "Grep", {"pattern": "foo", "path": "src"})
    assert verdict is not None and verdict[0] == "R1"


# --- Glob (R2) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_input",
    [
        {"pattern": "**/*.py"},
        {"pattern": "src/**/*.py"},
        {"pattern": "**/*.py", "path": "src"},
        {"pattern": "*.py", "path": "src"},
    ],
)
def test_glob_of_indexed_source_is_denied(repo: Path, tool_input: dict[str, Any]) -> None:
    verdict = _decide(repo, "Glob", tool_input)
    assert verdict is not None and verdict[0] == "R2"


def test_glob_of_an_excluded_dir_is_allowed(repo: Path) -> None:
    assert _decide(repo, "Glob", {"pattern": "node_modules/**/*.py"}) is None
    assert _decide(repo, "Glob", {"pattern": "**/*.py", "path": "node_modules"}) is None


def test_glob_outside_the_repository_is_allowed(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert _decide(repo, "Glob", {"pattern": "**/*.py", "path": str(outside)}) is None


def test_glob_of_a_gitignored_dir_is_allowed(git_repo: Path) -> None:
    assert _decide(git_repo, "Glob", {"pattern": "out/**/*.js"}) is None
    assert _decide(git_repo, "Glob", {"pattern": "**/*.js", "path": "out"}) is None
    verdict = _decide(git_repo, "Glob", {"pattern": "src/**/*.py"})
    assert verdict is not None and verdict[0] == "R2"


# --- Source Graph membership (no git needed) -----------------------------------


def _publish_members(root: Path, members: dict[str, str]) -> None:
    """A Source Graph generation whose files table lists exactly ``members``."""
    marker = "CREATE TABLE IF NOT EXISTS entities"
    ddl = source_graph.SCHEMA.split(marker)[0]
    db = root.joinpath(*tool_guard_hook.SOURCE_GRAPH_DB_PARTS)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(ddl)
        build = {"build_revision": "test", "finished_at": "2026-12-14T00:00:00Z"}
        conn.execute("INSERT INTO meta(key, value) VALUES ('last_build', ?)", (json.dumps(build),))
        conn.executemany(
            "INSERT INTO files(file_path, language, status, source_hash, indexed_at, build_revision)"
            " VALUES (?, 'python', ?, 'h', '2026-12-14T00:00:00Z', 'test')",
            sorted(members.items()),
        )
        conn.commit()
    finally:
        conn.close()


def test_unindexed_targets_are_allowed_and_members_stay_guarded(repo: Path) -> None:
    (repo / "gen").mkdir()
    (repo / "gen" / "made.py").write_bytes(b"foo = 4\n")
    (repo / "data.py").write_bytes(b"foo = 5\n")
    _publish_members(repo, {"src/x.py": "ok", "data.py": "declared_input_unindexed"})

    assert _decide(repo, "Grep", {"pattern": "foo", "path": "gen"}) is None
    assert _decide(repo, "Grep", {"pattern": "foo", "path": "gen/made.py"}) is None
    assert _decide(repo, "Grep", {"pattern": "foo", "path": "data.py"}) is None
    assert _decide(repo, "Glob", {"pattern": "**/*.py", "path": "gen"}) is None
    assert _decide(repo, "Glob", {"pattern": "gen/**/*.py"}) is None
    grep = _decide(repo, "Grep", {"pattern": "foo", "path": "src"})
    glob = _decide(repo, "Glob", {"pattern": "src/**/*.py"})
    assert grep is not None and grep[0] == "R1"
    assert glob is not None and glob[0] == "R2"


def test_a_gitignored_dir_is_allowed_without_a_git_binary(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same check-ignore answer, faked, so the sandbox cannot skip it."""
    (repo / "out").mkdir()
    (repo / "out" / "bundle.js").write_bytes(b"var foo = 1;\n")
    (repo / "out" / "gen.py").write_bytes(b"foo = 6\n")

    def ignored(path: Path, root: Path) -> bool:
        try:
            return "out" in Path(path).resolve().relative_to(Path(root).resolve()).parts
        except ValueError:
            return False

    monkeypatch.setattr(tool_guard_hook, "_git_ignored", ignored)

    assert _decide(repo, "Grep", {"pattern": "foo", "path": "out"}) is None
    assert _decide(repo, "Grep", {"pattern": "foo", "path": "out/gen.py"}) is None
    assert _decide(repo, "Glob", {"pattern": "out/**/*.py"}) is None
    assert _decide(repo, "Glob", {"pattern": "**/*.py", "path": "out"}) is None
    grep = _decide(repo, "Grep", {"pattern": "foo", "path": "src"})
    glob = _decide(repo, "Glob", {"pattern": "src/**/*.py"})
    assert grep is not None and grep[0] == "R1"
    assert glob is not None and glob[0] == "R2"


# --- fail closed / no state ----------------------------------------------------


@pytest.mark.parametrize("tool", ["Grep", "Glob"])
def test_an_unresolvable_path_is_denied(
    repo: Path, tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UNSET_NF02669", raising=False)
    rule = "R1" if tool == "Grep" else "R2"
    for path in ("$UNSET_NF02669/src", "src\x00x", 7, ["src"]):
        verdict = _decide(repo, tool, {"pattern": "foo", "path": path})
        assert verdict is not None and verdict[0] == rule, path


@pytest.mark.parametrize("tool", ["Grep", "Glob"])
def test_a_root_without_aiworkhub_state_allows_everything(tmp_path: Path, tool: str) -> None:
    bare = tmp_path / "bare"
    (bare / "src").mkdir(parents=True)
    (bare / "src" / "x.py").write_bytes(b"foo = 1\n")
    assert _decide(bare.resolve(), tool, {"pattern": "**/*.py", "path": "src"}) is None


# --- installer -----------------------------------------------------------------


def _settings(root: Path) -> dict[str, Any]:
    path = root / provider_tool_guards.CLAUDE_SETTINGS_REL
    return json.loads(path.read_text(encoding="utf-8"))


def _seed(root: Path) -> None:
    path = root / provider_tool_guards.CLAUDE_SETTINGS_REL
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({
            "model": "sonnet",
            "permissions": {
                "allow": ["Read", "Bash(git status)"],
                "deny": ["Bash(curl *)", *CLAUDE_RAW_DISCOVERY_DENIES, "WebFetch"],
            },
        }),
        encoding="utf-8",
    )


@pytest.mark.parametrize("read_only", [False, True])
def test_the_installed_guard_drops_exactly_the_six(tmp_path: Path, read_only: bool) -> None:
    root = (tmp_path / "tree").resolve()
    root.mkdir()
    _seed(root)

    first = provider_tool_guards.apply_workspace_guards(root, read_only=read_only)
    text = (root / provider_tool_guards.CLAUDE_SETTINGS_REL).read_text(encoding="utf-8")
    second = provider_tool_guards.apply_workspace_guards(root, read_only=read_only)

    settings = _settings(root)
    assert first["changed"] == [
        ".claude/settings.json",
        ".claude/hooks/aiworkhub_tool_guard.py",
    ]
    assert second["changed"] == []
    assert (root / provider_tool_guards.CLAUDE_SETTINGS_REL).read_text(encoding="utf-8") == text
    # Owner entries keep their order; the role's own non-discovery denies
    # (a reviewer's ReportFindings/ScheduleWakeup) are appended as before.
    role = provider_tool_guards.claude_tree_deny(read_only=read_only, hook_installed=True)
    assert not (set(CLAUDE_RAW_DISCOVERY_DENIES) & set(role))
    assert settings["permissions"]["deny"] == ["Bash(curl *)", "WebFetch", *role]
    assert settings["permissions"]["allow"] == ["Read", "Bash(git status)"]
    assert settings["model"] == "sonnet"
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == (
        provider_tool_guards.claude_tool_guard_matcher(read_only=read_only)
    )
    assert first["deny"] == list(role)
    hook = root / provider_tool_guards.CLAUDE_TOOL_GUARD_HOOK_REL
    assert hook.read_bytes() == (_SRC / "aiworkhub" / "tool_guard_hook.py").read_bytes()


def test_the_repository_install_reports_no_raw_discovery_deny(tmp_path: Path) -> None:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _seed(root)

    result = provider_tool_guards.apply_repository_guards(root)

    assert result["claude_raw_discovery_denied"] == []
    assert _settings(root)["permissions"]["deny"] == ["Bash(curl *)", "WebFetch"]


def test_without_the_guard_the_six_stay(tmp_path: Path) -> None:
    root = (tmp_path / "tree").resolve()
    root.mkdir()
    _seed(root)
    path = root / provider_tool_guards.CLAUDE_SETTINGS_REL

    settings, _ = provider_tool_guards._merge_claude_settings(path, hook_installed=False)
    assert set(CLAUDE_RAW_DISCOVERY_DENIES) <= set(settings["permissions"]["deny"])
    assert {"Bash(curl *)", "WebFetch"} <= set(settings["permissions"]["deny"])

    # Auto-detection: no hook copy in the tree means no guard.
    settings, _ = provider_tool_guards._merge_claude_settings(path)
    assert set(CLAUDE_RAW_DISCOVERY_DENIES) <= set(settings["permissions"]["deny"])

    # A stale copy is not the guard either.
    hook = root / provider_tool_guards.CLAUDE_TOOL_GUARD_HOOK_REL
    hook.parent.mkdir(parents=True)
    hook.write_bytes(b"# stale guard\n")
    settings, _ = provider_tool_guards._merge_claude_settings(path)
    assert set(CLAUDE_RAW_DISCOVERY_DENIES) <= set(settings["permissions"]["deny"])

    for read_only in (False, True):
        assert provider_tool_guards.claude_tree_deny(
            read_only=read_only, hook_installed=False
        ) == provider_tool_guards.claude_settings_deny(read_only=read_only)
        assert not (
            set(CLAUDE_RAW_DISCOVERY_DENIES)
            & set(provider_tool_guards.claude_tree_deny(read_only=read_only, hook_installed=True))
        )


def test_a_failed_guard_install_writes_the_six_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "tree").resolve()
    root.mkdir()
    path = root / provider_tool_guards.CLAUDE_SETTINGS_REL
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"permissions": {"deny": ["Bash(curl *)"]}}), encoding="utf-8"
    )
    monkeypatch.setattr(provider_tool_guards, "_TOOL_GUARD_SOURCE", tmp_path / "missing.py")

    with pytest.raises(provider_tool_guards.ProviderGuardError, match="source_unreadable"):
        provider_tool_guards.apply_workspace_guards(root, read_only=False)

    deny = _settings(root)["permissions"]["deny"]
    assert deny[0] == "Bash(curl *)"
    assert set(CLAUDE_RAW_DISCOVERY_DENIES) <= set(deny)
    assert not (root / provider_tool_guards.CLAUDE_TOOL_GUARD_HOOK_REL).exists()


def test_the_tracked_tree_is_the_guarded_installer_output() -> None:
    path = REPO_ROOT / provider_tool_guards.CLAUDE_SETTINGS_REL
    settings, changed = provider_tool_guards._merge_claude_settings(path)

    assert changed is False
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == MATCHER
    assert not (set(CLAUDE_RAW_DISCOVERY_DENIES) & set(settings["permissions"]["deny"]))
    hook = REPO_ROOT / provider_tool_guards.CLAUDE_TOOL_GUARD_HOOK_REL
    assert hook.read_bytes() == (_SRC / "aiworkhub" / "tool_guard_hook.py").read_bytes()


# --- review rework: ancestor roots, missing paths, role-aware matcher ----------


def _rule(root: Path, tool: str, tool_input: dict[str, Any]) -> str | None:
    verdict = _decide(root, tool, tool_input)
    return None if verdict is None else verdict[0]


def test_grep_of_the_parent_directory_is_denied(repo: Path) -> None:
    assert _rule(repo, "Grep", {"pattern": "foo", "path": ".."}) == "R1"


def test_grep_of_an_absolute_ancestor_is_denied(repo: Path) -> None:
    for ancestor in (repo.parent, repo.parent.parent):
        assert _rule(repo, "Grep", {"pattern": "foo", "path": str(ancestor)}) == "R1", ancestor


def test_glob_climbing_above_the_repository_is_denied(repo: Path) -> None:
    assert _rule(repo, "Glob", {"pattern": "../**/*.py"}) == "R2"
    assert _rule(repo, "Glob", {"pattern": "**/*.py", "path": str(repo.parent)}) == "R2"


def test_a_sibling_outside_the_repository_stays_allowed(repo: Path, tmp_path: Path) -> None:
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (sibling / "z.py").write_bytes(b"foo = 7\n")
    assert _decide(repo, "Glob", {"pattern": "**/*.py", "path": str(sibling)}) is None
    assert _decide(repo, "Glob", {"pattern": "../sibling/**/*.py"}) is None
    assert _decide(repo, "Grep", {"pattern": "foo", "path": "../sibling"}) is None
    # A glob-free pattern names one place, not the tree below its parent.
    assert _decide(repo, "Glob", {"pattern": "../sibling/z.py"}) is None


def test_a_root_without_aiworkhub_state_allows_an_ancestor_search(tmp_path: Path) -> None:
    bare = (tmp_path / "bare").resolve()
    (bare / "src").mkdir(parents=True)
    (bare / "src" / "x.py").write_bytes(b"foo = 1\n")
    assert _decide(bare, "Grep", {"pattern": "foo", "path": ".."}) is None


def test_a_missing_grep_path_inside_the_repository_is_denied(repo: Path, tmp_path: Path) -> None:
    assert _rule(repo, "Grep", {"pattern": "foo", "path": "src/missing"}) == "R1"
    assert _decide(repo, "Grep", {"pattern": "foo", "path": str(tmp_path / "gone")}) is None


def test_the_guard_matcher_is_role_aware(tmp_path: Path) -> None:
    assert provider_tool_guards.CLAUDE_TOOL_GUARD_MATCHER == MATCHER
    matchers = {}
    for read_only in (False, True):
        root = (tmp_path / f"tree-{read_only}").resolve()
        root.mkdir()
        provider_tool_guards.apply_workspace_guards(root, read_only=read_only)
        matchers[read_only] = _settings(root)["hooks"]["PreToolUse"][0]["matcher"]
    build = set(matchers[False].split("|"))
    reviewer = set(matchers[True].split("|"))
    assert {"Grep", "Glob"} <= build
    assert not ({"Grep", "Glob"} & reviewer)
    assert reviewer == {"Bash", "PowerShell", "Read", "Edit", "Write"}


def test_a_reviewer_tree_inheriting_the_build_matcher_is_rematched(tmp_path: Path) -> None:
    root = (tmp_path / "tree").resolve()
    root.mkdir()
    provider_tool_guards.apply_workspace_guards(root, read_only=False)

    result = provider_tool_guards.apply_workspace_guards(root, read_only=True)

    rows = _settings(root)["hooks"]["PreToolUse"]
    assert result["changed"] == [".claude/settings.json"]
    assert [row["matcher"] for row in rows] == [
        provider_tool_guards.CLAUDE_TOOL_GUARD_READ_ONLY_MATCHER
    ]
