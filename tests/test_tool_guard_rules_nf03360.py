"""Tool guard rules of NF-2026-03360: hand-written text over an indexed file, kill by pgrep,
Grep limited by glob/type, git grep pathspecs and one-level listings.

Every case runs ``decide`` on a small repository: ``src/x.py`` is indexed, ``notes.txt`` is not.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import tool_guard_hook as hook  # noqa: E402

BASH = "Bash"
PWSH = "PowerShell"
BOTH = (BASH, PWSH)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    files = {
        "src/x.py": "foo = 1\n",
        "notes.txt": "needle\n",
        ".git/config": "[core]\n",
        ".aiworkhub/runtime/x.json": "{}\n",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    (tmp_path / "outside.py").write_bytes(b"x = 1\n")
    return root.resolve()


def _rule(repo: Path, tool: str, tool_input: dict[str, object]) -> str | None:
    verdict = hook.decide(tool, tool_input, repo)
    return None if verdict is None else verdict[0]


def _shell(repo: Path, tool: str, command: str) -> str | None:
    return _rule(repo, tool, {"command": command})


# --- D2: hand-written text over an existing indexed file (R7) ----------------------------

BASH_REFUSED_WRITES = [
    "echo 'foo = 2' > src/x.py",
    "echo foo >> src/x.py",
    "echo foo >| src/x.py",
    "echo foo >src/x.py",
    "echo foo &> src/x.py",
    "printf 'foo\\n' > src/x.py",
    "cat > src/x.py <<EOF\nfoo = 2\nEOF",
    "cat > src/x.py <<< 'foo = 2'",
    "echo foo | tee src/x.py",
    "echo foo | tee -a src/x.py",
    "cat <<EOF | tee src/x.py\nfoo = 2\nEOF",
    "echo hi > ./src/../src/x.py",
]
BASH_ALLOWED_WRITES = [
    "python gen.py > src/x.py",
    "pip freeze > src/x.py",
    "npm run build > src/x.py",
    "python gen.py | tee src/x.py",
    "echo hi > notes.txt",
    "echo hi | tee notes.txt",
    "echo hi > src/new.py",
    "echo hi 2>&1",
    "echo hi >&2",
    "echo hi > /dev/null",
    "echo hi > .git/config",
    "echo hi > .aiworkhub/runtime/x.json",
    "echo hi > ../outside.py",
    "echo hi > .scratch/s1/out.txt",
    "echo hi > $UNSET_NF03360_DIR/x.py",
    "ls src > notes.txt",
]
PWSH_REFUSED_WRITES = [
    "Write-Output 'foo = 2' > src/x.py",
    "Write-Host foo > src/x.py",
    "echo foo >> src/x.py",
    "'foo = 2' > src/x.py",
    "\"foo = 2\" > src/x.py",
    "'foo = 2' | Out-File src/x.py",
    "'foo = 2' | Set-Content -Path src/x.py",
    "'foo = 2' | Add-Content src/x.py",
    "'foo = 2' | tee src/x.py",
    "'foo = 2' | Tee-Object -FilePath src/x.py",
    "@'\nfoo = 2\n'@ | Set-Content src/x.py",
    "@'\nfoo = 2\n'@ > src/x.py",
]
PWSH_ALLOWED_WRITES = [
    "python gen.py > src/x.py",
    "& 'gen.exe' > src/x.py",
    "Get-Process | Out-File src/x.py",
    "Write-Output 'foo' > notes.txt",
    "'foo' > notes.txt",
    "'foo' | Set-Content notes.txt",
    "Write-Output 'foo' 2>&1",
    "Write-Output 'foo' > $null",
]


@pytest.mark.parametrize("command", BASH_REFUSED_WRITES)
def test_bash_hand_written_text_over_an_indexed_file_is_refused(repo: Path, command: str) -> None:
    assert _shell(repo, BASH, command) == "R7"


@pytest.mark.parametrize("command", BASH_ALLOWED_WRITES)
def test_bash_other_redirections_stay_allowed(repo: Path, command: str) -> None:
    assert _shell(repo, BASH, command) is None


@pytest.mark.parametrize("command", PWSH_REFUSED_WRITES)
def test_pwsh_hand_written_text_over_an_indexed_file_is_refused(repo: Path, command: str) -> None:
    assert _shell(repo, PWSH, command) == "R7"


@pytest.mark.parametrize("command", PWSH_ALLOWED_WRITES)
def test_pwsh_other_redirections_stay_allowed(repo: Path, command: str) -> None:
    assert _shell(repo, PWSH, command) is None


def test_a_redirect_target_is_judged_against_the_current_folder(repo: Path) -> None:
    verdict = hook.decide(BASH, {"command": "echo hi > x.py"}, repo, cwd=str(repo / "src"))
    assert verdict is not None and verdict[0] == "R7"
    assert hook.decide(BASH, {"command": "echo hi > x.py"}, repo) is None


# --- D3: kill by pgrep (R9) ---------------------------------------------------------------

KILL_REFUSED = [
    "kill $(pgrep -f vite)",
    "kill -9 $(pgrep -f vite)",
    'kill "$(pgrep -f vite)"',
    "kill $(pidof node)",
    "kill `pgrep -f vite`",
    "kill $(pgrep -f vite | head -1)",
    "pgrep -f vite | xargs kill",
    "pgrep -f vite | xargs -r kill -9",
    "pidof node | xargs kill",
    "pgrep -f vite | sort | xargs kill",
    'kill $(echo "$(pgrep -f vite)")',
    "kill $(pgrep -P $$ -P 1)",
]
KILL_ALLOWED = [
    "kill 1234",
    "kill -9 1234",
    "kill $PID",
    "kill $!",
    "kill $(cat server.pid)",
    "pgrep -P $$",
    "pgrep -f vite",
    "kill $(pgrep -P $$)",
    "kill $(pgrep -P$$)",
    "pgrep -P $$ | xargs kill",
    "echo $(pgrep -f vite)",
]


@pytest.mark.parametrize("command", KILL_REFUSED)
def test_kill_of_a_pgrep_result_is_r9(repo: Path, command: str) -> None:
    assert _shell(repo, BASH, command) == "R9"


@pytest.mark.parametrize("command", KILL_ALLOWED)
def test_kill_of_a_known_pid_or_own_children_stays_allowed(repo: Path, command: str) -> None:
    assert _shell(repo, BASH, command) is None


# --- D4: Grep limited by glob or type -----------------------------------------------------


def _grep(repo: Path, **fields: object) -> str | None:
    return _rule(repo, "Grep", {"pattern": "needle", **fields})


def _with_path(repo: Path, fields: dict[str, object]) -> dict[str, object]:
    resolved = dict(fields)
    if "path" in resolved:
        resolved["path"] = str(repo / str(resolved["path"]))
    return resolved


@pytest.mark.parametrize(
    "fields",
    [
        {"glob": "*.txt"},
        {"glob": "*.{txt,log}"},
        {"glob": "**/*.txt"},
        {"glob": "*.txt *.log"},
        {"type": "txt"},
        {"glob": "*.py", "type": "txt"},
        {"glob": "*.txt", "type": "py"},
        {"glob": "*.txt", "path": "src"},
    ],
)
def test_grep_limited_to_files_no_indexed_file_matches_is_allowed(
    repo: Path, fields: dict[str, object]
) -> None:
    assert _grep(repo, **_with_path(repo, fields)) is None


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"glob": "*.py"},
        {"glob": "*.{txt,py}"},
        {"glob": "*.txt,*.py"},
        {"glob": "src/*.py"},
        {"glob": "x.py"},
        {"glob": "!*.py"},
        {"type": "py"},
        {"type": "unknown-type"},
        {"glob": "*.py", "type": "py"},
        {"glob": "*.py", "path": "src"},
    ],
)
def test_grep_that_an_indexed_file_can_match_is_refused(
    repo: Path, fields: dict[str, object]
) -> None:
    assert _grep(repo, **_with_path(repo, fields)) == "R1"


@pytest.mark.parametrize(
    ("name", "file_type"),
    [("a.vue", "js"), ("a.mdx", "md"), ("a.zsh", "sh"), ("a.rake", "ruby"), ("a.inl", "cpp"),
     ("a.phtml", "php")],
)
def test_grep_type_selects_every_indexed_suffix_ripgrep_does(
    repo: Path, name: str, file_type: str
) -> None:
    (repo / "only").mkdir()
    (repo / "only" / name).write_bytes(b"needle\n")
    assert _grep(repo, path=str(repo / "only"), type=file_type) == "R1"


def test_a_context_that_cannot_be_built_still_closes_the_membership(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []

    def fail(base: Path) -> None:
        raise OSError(base)

    monkeypatch.setattr(hook, "load_index_policy", fail)
    monkeypatch.setattr(hook.SourceGraphMembership, "close", lambda self: closed.append(True))
    with pytest.raises(OSError):
        hook._evaluate("Read", {"file_path": "src/x.py"}, repo, held=[])
    assert closed == [True]


def test_grep_above_the_repository_judges_the_glob_at_the_repository(repo: Path) -> None:
    above = str(repo.parent)
    assert _grep(repo, path=above, glob="*.txt") is None
    assert _grep(repo, path=above, glob="*.py") == "R1"
    assert _grep(repo, path=above, glob="elsewhere/*.txt") is None
    assert _grep(repo, path=above, glob="repo/src/*.py") == "R1"


# --- D5: git grep pathspecs -----------------------------------------------------------------

GIT_GREP_ALLOWED = [
    "git grep -n needle -- notes.txt",
    "git grep needle -- '*.txt'",
    "git grep -e needle -- notes.txt .git",
    "git -C . grep needle -- notes.txt",
]
GIT_GREP_REFUSED = [
    "git grep needle",
    "git grep needle --",
    "git grep needle -- src",
    "git grep needle -- src/x.py",
    "git grep needle -- '*.py'",
    "git grep needle -- notes.txt src",
    "git grep needle -- .",
    "git grep needle -- ':(exclude)notes.txt'",
    "git grep needle -- ':!notes.txt'",
    "git grep needle -- notes.txt ':!src'",
]


@pytest.mark.parametrize("tool", BOTH)
@pytest.mark.parametrize("command", GIT_GREP_ALLOWED)
def test_git_grep_of_unindexed_pathspecs_is_allowed(repo: Path, tool: str, command: str) -> None:
    assert _shell(repo, tool, command) is None


@pytest.mark.parametrize("tool", BOTH)
@pytest.mark.parametrize("command", GIT_GREP_REFUSED)
def test_git_grep_that_reaches_an_indexed_file_is_refused(
    repo: Path, tool: str, command: str
) -> None:
    assert _shell(repo, tool, command) == "R1"


# --- D6: one-level listings -------------------------------------------------------------------

LISTING_ALLOWED = [
    "find . -maxdepth 1 -type f",
    "find src -maxdepth 1",
    "find . -maxdepth 0",
    "find -L src -maxdepth 1 -name '*.py'",
    "tree -L 1",
    "tree -L1 src",
    "fd --max-depth 1",
    "fd --max-depth=1 py src",
    "fd -d 1",
]
LISTING_REFUSED = [
    "find . -type f",
    "find src -maxdepth 2",
    "find . -maxdepth 1 -maxdepth 3",
    "find src",
    "tree",
    "tree -L 2",
    "tree -L 2 src",
    "fd",
    "fd --max-depth 2",
    "fd -d 3 py src",
]


@pytest.mark.parametrize("tool", BOTH)
@pytest.mark.parametrize("command", LISTING_ALLOWED)
def test_one_level_listings_are_allowed(repo: Path, tool: str, command: str) -> None:
    assert _shell(repo, tool, command) is None


@pytest.mark.parametrize("tool", BOTH)
@pytest.mark.parametrize("command", LISTING_REFUSED)
def test_deeper_listings_are_refused(repo: Path, tool: str, command: str) -> None:
    assert _shell(repo, tool, command) == "R2"


# --- cost: scratch_reader_match reuses what _evaluate built ---------------------------------


def test_scratch_reader_match_reuses_a_handed_over_policy_and_membership(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = repo / ".scratch" / "s1" / "read.py"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"print(1)\n")
    policy = hook.load_index_policy(repo)
    membership = hook.SourceGraphMembership(repo)
    closed: list[int] = []

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the policy was loaded again")

    monkeypatch.setattr(hook, "load_index_policy", refuse)
    monkeypatch.setattr(hook.SourceGraphMembership, "close", lambda self: closed.append(1))
    command = "python .scratch/s1/read.py src/x.py"
    # No Source Graph database: the membership is unknown, so the match stays silent.
    handed = hook.scratch_reader_match(
        BASH, {"command": command}, repo, repo, policy=policy, membership=membership
    )
    assert handed is None
    assert closed == []


def test_scratch_reader_match_without_handed_objects_closes_its_own(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    monkeypatch.setattr(hook.SourceGraphMembership, "close", lambda self: closed.append(1))
    assert hook.scratch_reader_match(BASH, {"command": "echo .scratch"}, repo, repo) is None
    assert closed == [1]
