"""NF-2026-03359: the managed hook finds the AIWorkHub runtime in a hosted project.

The hook script runs as ``.claude/hooks/aiworkhub_tool_guard.py`` under an
interpreter where ``aiworkhub`` cannot be imported.  The server therefore
writes its runtime (``python``, ``runtime_entry``, ``package_parent``) into
``.aiworkhub/runtime/managed_guards.json`` and the hook starts the watch-wake
child, the stop capture, the capture reconcile and the compaction brief through
it.  Every hook call below runs in a ``python -I`` subprocess with the package
made unimportable, against a fake runtime root and a hosted repository that has
no ``src/aiworkhub``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import provider_tool_guards as guards  # noqa: E402
from aiworkhub import runtime_generation  # noqa: E402
from aiworkhub import tool_guard_hook as hook  # noqa: E402
from aiworkhub._version import __version__  # noqa: E402
from test_stop_hook_async_rewake_watch_nf02706 import SESSION, _db  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_COPY = REPO_ROOT / ".claude" / "hooks" / "aiworkhub_tool_guard.py"
HOOK_SOURCE = _SRC / "aiworkhub" / "tool_guard_hook.py"
HOOK_REL = ".claude/hooks/aiworkhub_tool_guard.py"
PYTHON = Path(sys.executable).as_posix()
CLIENT_SESSION = "sess-1"
CALLBACK_WAIT = "aiworkhub_claude_callback_wait"
WAKE_SETTINGS = {
    "hooks": {
        "Stop": [
            {
                "hooks": [
                    {"type": "command", "command": "hook.py --watch-wake", "asyncRewake": True}
                ]
            }
        ]
    }
}

# What every fake aiworkhub module does when the runtime entry starts it.
_RECORDER = """
import json, os, sys
from pathlib import Path

Path(os.environ["NF03359_OUT"], Path(__file__).stem + ".json").write_text(
    json.dumps({
        "argv": sys.argv[1:],
        "pythonpath": os.environ.get("PYTHONPATH", ""),
        "safepath": os.environ.get("PYTHONSAFEPATH", ""),
    }),
    encoding="utf-8",
)
"""
# Bytes, not text: a Windows text stdout would turn the newlines into CRLF.
_BRIEF_MODULE = _RECORDER + 'sys.stdout.buffer.write(b"## handoff\\nfake brief\\n")\n'

# Runs inside ``python -I``: aiworkhub is made unimportable, the hook copy is
# loaded by path and one hook function is called.
_PROGRAM = """
import contextlib, importlib.util, io, json, sys

sys.modules["aiworkhub"] = None
hook_path, root, name, args = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
spec = importlib.util.spec_from_file_location("hosted_hook", hook_path)
mod = importlib.util.module_from_spec(spec)
sys.modules["hosted_hook"] = mod
spec.loader.exec_module(mod)

if name == "wake":
    result = mod.watch_wake_child(root, "sess-1", 30)
elif name == "capture":
    result = mod.run_claude_stop_capture(args[0], root)
elif name == "reconcile":
    result = mod.run_claude_capture_reconcile(args[0], root)
elif name == "brief":
    result = mod.rehydrate_brief(root, "sess-1")
elif name == "command":
    result = mod.manager_watch_command(root, "sess-1")
elif name == "survey":
    result = {
        "wake": mod.watch_wake_child(root, "sess-1", 30),
        "capture": mod.run_claude_stop_capture(args[0], root),
        "reconcile": mod.run_claude_capture_reconcile(args[1], root),
        "brief": mod.rehydrate_brief(root, "sess-1"),
    }
elif name == "stop_main":
    data = json.dumps(args[0]).encode("utf-8")
    sys.stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = mod.main(["--stop"])
    result = {"rc": code, "out": buffer.getvalue()}
else:
    raise SystemExit("unknown call " + name)
sys.stdout.write(json.dumps(result) + "\\n")
"""


@dataclass
class Hosted:
    root: Path
    hook: Path
    out: Path
    storage: Path
    package_parent: Path
    entry: Path
    marker: Path
    tmp: Path

    def write_marker(self, **fields: Any) -> None:
        record: dict[str, Any] = {
            "version": __version__,
            "hook_sha256": hashlib.sha256(self.hook.read_bytes()).hexdigest(),
            "python": sys.executable,
            "runtime_entry": str(self.entry),
            "package_parent": str(self.package_parent),
        }
        record.update(fields)
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps(record), encoding="utf-8")

    def payload(self, **extra: object) -> dict[str, object]:
        transcript = self.tmp / "session.jsonl"
        transcript.write_text("", encoding="utf-8")
        return {"session_id": CLIENT_SESSION, "transcript_path": str(transcript), **extra}


@pytest.fixture
def hosted(tmp_path: Path) -> Hosted:
    storage = tmp_path / "storage" / "runtime"
    parent = storage / "generations" / "g1" / "runtime"
    package = parent / "aiworkhub"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    for module, text in (
        (hook.WATCHER_MODULE, _RECORDER),
        (hook.CLAUDE_CAPTURE_MODULE, _RECORDER),
        (hook.CLAUDE_RECONCILE_MODULE, _RECORDER),
        (hook.REHYDRATE_MODULE, _BRIEF_MODULE),
    ):
        (package / (module.rsplit(".", 1)[-1] + ".py")).write_text(text, encoding="utf-8")
    (storage / "current.json").write_text(
        json.dumps({"schema_id": runtime_generation.CURRENT_SCHEMA_ID, "generation": "g1"}),
        encoding="utf-8",
    )
    entry = storage / "bin" / runtime_generation.STABLE_ENTRY_NAME
    entry.parent.mkdir()
    entry.write_bytes(Path(runtime_generation.__file__).read_bytes())

    root = tmp_path / "host"
    hook_copy = root / HOOK_REL
    hook_copy.parent.mkdir(parents=True)
    hook_copy.write_bytes(HOOK_COPY.read_bytes())
    _db(root, [])
    out = tmp_path / "out"
    out.mkdir()
    state = Hosted(
        root=root,
        hook=hook_copy,
        out=out,
        storage=storage,
        package_parent=parent,
        entry=entry,
        marker=root / guards.MANAGED_GUARDS_MARKER_REL,
        tmp=tmp_path,
    )
    state.write_marker()
    return state


def _call(state: Hosted, name: str, *args: object) -> Any:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["NF03359_OUT"] = str(state.out)
    env["CLAUDE_PROJECT_DIR"] = str(state.root)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _PROGRAM, str(state.hook), str(state.root), name,
         json.dumps(list(args))],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert len(lines) == 1, proc.stdout
    return json.loads(lines[0])


def _record(state: Hosted, module: str) -> dict[str, Any]:
    path = state.out / (module.rsplit(".", 1)[-1] + ".json")
    return json.loads(path.read_text(encoding="utf-8"))


def _first_path_entry(record: dict[str, Any]) -> Path:
    return Path(record["pythonpath"].split(os.pathsep)[0]).resolve()


def _run_child(argv: list[str], env: dict[str, str]) -> None:
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr


# --- the four features start through the runtime the marker names ---------------------


def test_the_hook_copy_is_the_packaged_module() -> None:
    assert HOOK_COPY.read_bytes() == HOOK_SOURCE.read_bytes()


def test_watch_wake_child_starts_through_the_marker_entry(hosted: Hosted) -> None:
    argv, env = _call(hosted, "wake")

    assert argv[:3] == [PYTHON, hosted.entry.as_posix(), hook.WATCHER_MODULE]
    assert argv[3:] == [
        f"--repo={hosted.root.as_posix()}",
        "--provider=claude",
        f"--origin-thread-id={CLIENT_SESSION}",
        "--timeout=30",
        "--no-heartbeat",
    ]
    assert "PYTHONPATH" not in env  # the entry sets it itself
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["PYTHONSAFEPATH"] == "1"

    _run_child(argv, env)
    record = _record(hosted, hook.WATCHER_MODULE)
    assert record["argv"] == argv[3:]
    assert _first_path_entry(record) == hosted.package_parent.resolve()


def test_stop_capture_starts_through_the_marker_entry(hosted: Hosted) -> None:
    payload = hosted.payload()

    assert _call(hosted, "capture", payload) == "ran"

    record = _record(hosted, hook.CLAUDE_CAPTURE_MODULE)
    assert record["argv"] == [
        f"--repo={hosted.root.as_posix()}",
        f"--transcript={payload['transcript_path']}",
        f"--session-id={CLIENT_SESSION}",
    ]
    assert _first_path_entry(record) == hosted.package_parent.resolve()
    assert record["safepath"] == "1"


def test_capture_reconcile_starts_through_the_marker_entry(hosted: Hosted) -> None:
    payload = hosted.payload(source="compact")

    assert _call(hosted, "reconcile", payload) == "ran"

    record = _record(hosted, hook.CLAUDE_RECONCILE_MODULE)
    assert record["argv"][0] == f"--repo={hosted.root.as_posix()}"
    assert record["argv"][1] == f"--transcript-dir={Path(str(payload['transcript_path'])).parent}"
    assert "--order=newest" in record["argv"]
    assert _first_path_entry(record) == hosted.package_parent.resolve()


def test_compaction_brief_starts_through_the_marker_entry(hosted: Hosted) -> None:
    assert _call(hosted, "brief") == "## handoff\nfake brief\n"

    record = _record(hosted, hook.REHYDRATE_MODULE)
    assert record["argv"][:2] == ["--repo", str(hosted.root)]
    assert record["argv"][-1] == f"--origin-session={CLIENT_SESSION}"
    assert _first_path_entry(record) == hosted.package_parent.resolve()


def test_the_package_parent_form_runs_with_dash_m_and_pythonpath(hosted: Hosted) -> None:
    hosted.write_marker(runtime_entry="")

    argv, env = _call(hosted, "wake")

    assert argv[:3] == [PYTHON, "-m", hook.WATCHER_MODULE]
    assert env["PYTHONPATH"].split(os.pathsep)[0] == hosted.package_parent.as_posix()
    _run_child(argv, env)
    assert _record(hosted, hook.WATCHER_MODULE)["argv"] == argv[3:]


def test_a_marker_python_that_is_gone_falls_back_to_the_hook_interpreter(hosted: Hosted) -> None:
    hosted.write_marker(python=str(hosted.tmp / "gone" / "python"))

    argv, _env = _call(hosted, "wake")

    assert argv[:3] == [PYTHON, hosted.entry.as_posix(), hook.WATCHER_MODULE]


def test_the_marker_python_is_used_when_that_file_exists(hosted: Hosted) -> None:
    dummy = hosted.tmp / "venv" / "python-dummy"
    dummy.parent.mkdir()
    dummy.write_text("", encoding="utf-8")
    hosted.write_marker(python=str(dummy))

    argv, _env = _call(hosted, "wake")  # started by the marker's python only when it is run

    assert argv[:3] == [dummy.as_posix(), hosted.entry.as_posix(), hook.WATCHER_MODULE]


def test_an_entry_with_another_name_is_not_used(hosted: Hosted) -> None:
    other = hosted.entry.with_name("other-entry.py")
    other.write_bytes(hosted.entry.read_bytes())
    hosted.write_marker(runtime_entry=str(other))

    argv, _env = _call(hosted, "wake")

    assert argv[:3] == [PYTHON, "-m", hook.WATCHER_MODULE]  # the package parent answers


def test_the_published_watch_command_starts_the_same_launcher(hosted: Hosted) -> None:
    argv, _env = _call(hosted, "wake")
    words = shlex.split(_call(hosted, "command"))

    assert words[:3] == argv[:3]
    assert not words[0].startswith("PYTHONPATH=")


# --- an unusable marker behaves as before: no child, no exception, exit 0 -------------


def _bad_marker_missing(state: Hosted) -> None:
    state.marker.unlink()


def _bad_marker_oversized(state: Hosted) -> None:
    state.write_marker(pad="x" * 70000)


def _bad_marker_malformed(state: Hosted) -> None:
    state.marker.write_text("{not json", encoding="utf-8")


def _bad_marker_a_list(state: Hosted) -> None:
    state.marker.write_text("[1, 2]", encoding="utf-8")


def _bad_marker_foreign_types(state: Hosted) -> None:
    state.write_marker(python=5, runtime_entry=["x"], package_parent=7)


def _bad_marker_relative_entry(state: Hosted) -> None:
    state.write_marker(runtime_entry="bin/" + runtime_generation.STABLE_ENTRY_NAME, package_parent="")


def _bad_marker_package_less_parent(state: Hosted) -> None:
    state.write_marker(runtime_entry="", package_parent=str(state.tmp))


def _bad_marker_files_gone(state: Hosted) -> None:
    shutil.rmtree(state.storage)


@pytest.mark.parametrize(
    "damage",
    [
        _bad_marker_missing,
        _bad_marker_oversized,
        _bad_marker_malformed,
        _bad_marker_a_list,
        _bad_marker_foreign_types,
        _bad_marker_relative_entry,
        _bad_marker_package_less_parent,
        _bad_marker_files_gone,
    ],
)
def test_an_unusable_marker_starts_nothing(hosted: Hosted, damage: Any) -> None:
    damage(hosted)

    result = _call(hosted, "survey", hosted.payload(), hosted.payload(source="compact"))

    assert result == {
        "wake": None,
        "capture": "package_not_importable",
        "reconcile": "package_not_importable",
        "brief": None,
    }
    assert list(hosted.out.iterdir()) == []


def test_without_a_runtime_the_published_command_names_no_failing_command(hosted: Hosted) -> None:
    hosted.marker.unlink()

    text = _call(hosted, "command")

    assert "cannot start" in text
    assert "--repo" not in text


# --- the Stop hook only trusts the wake row when its child can start ------------------


@pytest.fixture
def stopping(hosted: Hosted) -> Hosted:
    # The hosted fixture holds an empty task database; start over with one processing card.
    path = hosted.root.joinpath(*hook.TASK_QUEUE_DB_PARTS)
    path.unlink()
    _db(hosted.root, [("task-1", "processing", SESSION)])
    settings = hosted.root / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(WAKE_SETTINGS), encoding="utf-8")
    return hosted


def _stop_payload(**extra: object) -> dict[str, object]:
    return {"session_id": SESSION, "stop_hook_active": False, "hook_event_name": "Stop", **extra}


def test_with_a_launcher_the_stop_is_allowed_as_today(stopping: Hosted) -> None:
    assert _call(stopping, "stop_main", _stop_payload()) == {"rc": 0, "out": ""}


def test_with_no_launcher_the_stop_blocks_once_with_the_callback_wait_advice(
    stopping: Hosted,
) -> None:
    stopping.marker.unlink()

    first = _call(stopping, "stop_main", _stop_payload())

    assert first["rc"] == 0
    decision = json.loads(first["out"])
    assert decision["decision"] == "block"
    assert CALLBACK_WAIT in decision["reason"]
    assert "task-1" in decision["reason"]
    assert hook.WATCHER_MODULE not in decision["reason"]
    assert "PYTHONPATH" not in decision["reason"]
    assert "--repo" not in decision["reason"]
    # Claude Code re-enters with stop_hook_active: the second Stop is allowed.
    assert _call(stopping, "stop_main", _stop_payload(stop_hook_active=True)) == {"rc": 0, "out": ""}


def test_without_the_wake_row_the_reason_carries_the_marker_launcher(stopping: Hosted) -> None:
    (stopping.root / ".claude" / "settings.json").write_text("{}", encoding="utf-8")

    first = _call(stopping, "stop_main", _stop_payload())

    reason = json.loads(first["out"])["reason"]
    assert hook.WATCHER_MODULE in reason
    assert stopping.entry.as_posix() in reason


# --- the server writes its runtime into the marker --------------------------------------


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "user-claude"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.fixture
def entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "bin" / runtime_generation.STABLE_ENTRY_NAME
    path.parent.mkdir()
    path.write_text("# entry\n", encoding="utf-8")
    monkeypatch.setattr(guards.runtime_generation, "ensure_stable_entry", lambda *a, **k: path)
    return path


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []
    real = guards._atomic_write

    def spy(path: Path, data: bytes | str) -> None:
        seen.append(path)
        real(path, data)

    monkeypatch.setattr(guards, "_atomic_write", spy)
    return seen


def _stale_install(root: Path) -> None:
    guards.apply_repository_guards(root)
    (root / HOOK_REL).write_bytes(b"# stale copy\n")


def _marker_record(root: Path) -> dict[str, Any]:
    return json.loads((root / guards.MANAGED_GUARDS_MARKER_REL).read_text(encoding="utf-8"))


def test_a_refresh_records_the_runtime_and_a_second_one_writes_nothing(
    repo: Path, entry: Path, writes: list[Path]
) -> None:
    _stale_install(repo)

    assert guards.refresh_repository_guards(repo)["state"] == "refreshed"

    record = _marker_record(repo)
    assert record["version"] == __version__
    assert record["python"] == sys.executable
    assert record["runtime_entry"] == str(entry)
    assert record["package_parent"] == str(Path(guards.__file__).resolve().parent.parent)
    assert (Path(record["package_parent"]) / "aiworkhub" / "__init__.py").is_file()
    writes.clear()
    before = (repo / guards.MANAGED_GUARDS_MARKER_REL).read_bytes()

    assert guards.refresh_repository_guards(repo) == {"state": "current"}
    assert writes == []
    assert (repo / guards.MANAGED_GUARDS_MARKER_REL).read_bytes() == before


def test_a_source_checkout_records_an_empty_runtime_entry(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(guards.runtime_generation, "ensure_stable_entry", lambda *a, **k: None)
    _stale_install(repo)

    guards.refresh_repository_guards(repo)

    assert _marker_record(repo)["runtime_entry"] == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("python", None),
        ("runtime_entry", None),
        ("package_parent", None),
        ("python", "/old/python"),
        ("runtime_entry", "/old/aiworkhub-runtime-entry.py"),
        ("package_parent", "/old/runtime"),
    ],
)
def test_missing_or_stale_runtime_fields_are_repaired_without_touching_the_guards(
    repo: Path,
    entry: Path,
    writes: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str | None,
) -> None:
    _stale_install(repo)
    guards.refresh_repository_guards(repo)
    good = _marker_record(repo)
    tampered = dict(good)
    if value is None:
        tampered.pop(field)
    else:
        tampered[field] = value
    (repo / guards.MANAGED_GUARDS_MARKER_REL).write_text(json.dumps(tampered), encoding="utf-8")
    writes.clear()

    def untouchable(_root: object) -> None:
        raise AssertionError("the guards are current; only the marker is rewritten")

    monkeypatch.setattr(guards, "apply_repository_guards", untouchable)

    assert guards.refresh_repository_guards(repo) == {"state": "current"}
    assert _marker_record(repo) == good
    assert len(writes) == 1  # the marker alone
    writes.clear()
    assert guards.refresh_repository_guards(repo) == {"state": "current"}
    assert writes == []


def test_a_runtime_entry_that_is_gone_is_rewritten_as_empty(
    repo: Path, entry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stale_install(repo)
    guards.refresh_repository_guards(repo)
    assert _marker_record(repo)["runtime_entry"] == str(entry)
    entry.unlink()
    monkeypatch.setattr(guards.runtime_generation, "ensure_stable_entry", lambda *a, **k: None)

    assert guards.refresh_repository_guards(repo) == {"state": "current"}
    assert _marker_record(repo)["runtime_entry"] == ""


def test_a_newer_runtime_marker_is_never_rewritten(repo: Path, entry: Path) -> None:
    _stale_install(repo)
    marker = repo / guards.MANAGED_GUARDS_MARKER_REL
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"version": "999.0.0", "hook_sha256": "x"}), encoding="utf-8")
    before = marker.read_bytes()

    assert guards.refresh_repository_guards(repo) == {
        "state": "skipped",
        "reason": "newer_runtime",
    }
    assert marker.read_bytes() == before
