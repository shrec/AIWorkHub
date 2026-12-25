"""NF-2026-03069: scripts/first_contact_canary.py on a small local git repository."""

from __future__ import annotations

import getpass
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "first_contact_canary.py"
STEP_NAMES = [
    "clean_room",
    "bootstrap",
    "index_cold",
    "index_warm",
    "exclusions",
    "toolchain",
    "validation",
    "card",
]

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _load_canary():
    spec = importlib.util.spec_from_file_location("first_contact_canary_nf03069", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def canary(tmp_path, monkeypatch):
    module = _load_canary()
    base = tmp_path / "hub" / ".aiworkhub" / "runtime" / "first_contact"
    monkeypatch.setattr(module, "room_base", lambda: base)
    return module


def _git(cwd: Path, *args: str) -> str:
    argv = ["git", "-C", str(cwd), "-c", "user.name=canary", "-c", "user.email=canary@example.invalid"]
    argv += ["-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args]
    proc = subprocess.run(argv, capture_output=True, text=True)
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.returncode}: {proc.stderr.strip()}"
    return proc.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_source(root: Path, extra: dict[str, str] | None = None) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    files = {
        "README.md": "# tiny\n",
        "pkg/__init__.py": "",
        "pkg/mod.py": "def add(a, b):\n    return a + b\n",
        "tests/test_mod.py": "from pkg.mod import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "node_modules/dep/index.js": "module.exports = 1;\n",
        **(extra or {}),
    }
    for rel, text in files.items():
        _write(root, rel, text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _snapshot(root: Path, *excluded: Path) -> dict[str, str]:
    """Every file under ``root`` (outside ``excluded``) -> sha256 of its bytes."""
    skip = [path.resolve() for path in excluded]
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        resolved = path.resolve()
        if any(resolved == s or s in resolved.parents for s in skip) or not path.is_file():
            continue
        out[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _assert_no_host_leak(text: str, *paths: Path) -> None:
    fold = (lambda s: s.casefold()) if os.name == "nt" else (lambda s: s)
    haystack = fold(text)
    for path in paths:
        for raw in {str(path), str(path.resolve())}:
            for form in {raw, raw.replace("\\", "/"), json.dumps(raw)[1:-1]}:
                assert fold(form) not in haystack, form
    user = getpass.getuser()
    if len(user) >= 3 and user not in {"runner", "root"}:  # shared accounts are not redacted
        assert user.casefold() not in text.casefold()


def _steps(artifact: dict) -> dict[str, dict]:
    return {row["name"]: row for row in artifact["steps"]}


@requires_git
def test_small_repository_writes_one_artifact_and_leaves_no_trace(canary, tmp_path):
    source = _make_source(tmp_path / "src_repo")
    head = _git(source, "rev-parse", "HEAD")
    out = tmp_path / "out" / "artifact.json"
    base = canary.room_base()
    before = _snapshot(tmp_path, base, out)

    code = canary.main(["--source", str(source), "--out", str(out)])

    artifact = json.loads(out.read_text(encoding="utf-8"))
    steps = _steps(artifact)
    assert code == 0, artifact["steps"]
    assert artifact["exit_code"] == 0
    assert [row["name"] for row in artifact["steps"]] == STEP_NAMES
    assert artifact["schema_id"] == "aiworkhub.first_contact.v1"
    assert artifact["provider_tokens"] == 0
    assert artifact["repository_revision"] == head
    assert artifact["os"]["system"] and artifact["python_version"]
    assert artifact["repository_url"] is None  # local clone without a network origin
    for row in artifact["steps"]:
        assert row["state"] in {"pass", "fail", "unknown"}
        assert set(row) == {"name", "state", "reason", "elapsed_seconds", "facts"}
        assert row["state"] != "unknown" or row["reason"], row
    # Cold and warm index are measured separately; the warm build changes nothing.
    assert steps["index_cold"]["facts"]["files_seen"] > 0
    assert steps["index_warm"]["facts"]["files_seen"] > 0
    assert steps["index_warm"]["facts"]["files_changed"] == 0
    assert steps["exclusions"]["state"] == "pass", steps["exclusions"]
    # A fresh repository declares no quality checks: unknown with the reason, never pass.
    assert steps["validation"]["state"] == "unknown"
    assert steps["validation"]["reason"].startswith("product_derived_no_validation:")
    assert steps["card"]["state"] == "pass", steps["card"]
    assert steps["card"]["facts"]["stored"] is False
    # The room is gone, the source and everything else is byte-identical.
    assert artifact["room"]["removed"] is True
    assert not any(base.iterdir())
    assert _snapshot(tmp_path, base, out) == before
    _assert_no_host_leak(out.read_text(encoding="utf-8"), tmp_path, Path.home(), ROOT)


@requires_git
def test_raising_step_is_fail_and_independent_steps_still_run(canary, tmp_path, monkeypatch):
    source = _make_source(tmp_path / "src_repo")
    out = tmp_path / "artifact.json"

    def explode(ctx):
        raise RuntimeError(f"boom in {ctx['room']}")

    monkeypatch.setattr(canary, "_toolchain", explode)
    code = canary.main(["--source", str(source), "--out", str(out), "--keep"])

    text = out.read_text(encoding="utf-8")
    steps = _steps(json.loads(text))
    assert code == 1
    assert steps["toolchain"]["state"] == "fail"
    assert steps["toolchain"]["reason"].startswith("RuntimeError: boom in <room>")
    for name in ("validation", "card", "index_cold", "exclusions"):
        assert not steps[name]["reason"].startswith("skipped:"), steps[name]
    _assert_no_host_leak(text, tmp_path, Path.home(), ROOT)
    # --keep left the room; removing it handles read-only git objects.
    base = canary.room_base()
    rooms = list(base.glob("*/repo"))
    assert len(rooms) == 1 and (rooms[0] / ".git").is_dir()
    assert canary.remove_tree(base) == ""
    assert not base.exists()


@requires_git
def test_failed_prerequisite_skips_only_its_dependents(canary, tmp_path, monkeypatch):
    source = _make_source(tmp_path / "src_repo")
    out = tmp_path / "artifact.json"

    def explode(_ctx):
        raise ValueError("no index")

    monkeypatch.setattr(canary, "_index_cold", explode)
    assert canary.main(["--source", str(source), "--out", str(out)]) == 1
    steps = _steps(json.loads(out.read_text(encoding="utf-8")))
    assert steps["index_cold"]["state"] == "fail"
    assert steps["index_cold"]["reason"] == "ValueError: no index"
    for name in ("index_warm", "exclusions", "card"):
        assert steps[name]["state"] == "unknown"
        assert steps[name]["reason"] == "skipped:index_cold_failed"
    for name in ("clean_room", "bootstrap", "toolchain", "validation"):
        assert not steps[name]["reason"].startswith("skipped:")


def _fake_clone(root: Path) -> Path:
    """A directory shaped like a clone; refusals decided before any git call need no git."""
    (root / ".git").mkdir(parents=True)
    return root


def test_source_carrying_aiworkhub_is_refused(canary, tmp_path, capsys):
    source = _fake_clone(tmp_path / "src_repo")
    _write(source, ".aiworkhub/project.json", "{}\n")
    out = tmp_path / "artifact.json"
    assert canary.main(["--source", str(source), "--out", str(out)]) == 2
    err = capsys.readouterr().err
    assert "source_carries_aiworkhub" in err
    _assert_no_host_leak(err, tmp_path, Path.home(), ROOT)
    assert not out.exists()
    assert not canary.room_base().exists()


@requires_git
def test_revision_carrying_aiworkhub_is_refused(canary, tmp_path, capsys):
    source = _make_source(tmp_path / "src_repo", {".aiworkhub/project.json": "{}\n"})
    carrying = _git(source, "rev-parse", "HEAD")
    _git(source, "rm", "-q", "-r", ".aiworkhub")
    _git(source, "commit", "-q", "-m", "drop hub")
    before = _snapshot(source)
    out = tmp_path / "artifact.json"

    code = canary.main(["--source", str(source), "--revision", carrying, "--out", str(out)])

    err = capsys.readouterr().err
    assert code == 2
    assert "revision_carries_aiworkhub" in err
    _assert_no_host_leak(err, tmp_path, Path.home(), ROOT)
    assert not out.exists()
    assert not any(canary.room_base().iterdir())
    assert _snapshot(source) == before


@requires_git
def test_source_lacking_the_pinned_corpus_revision_is_refused(canary, tmp_path, capsys):
    source = _make_source(tmp_path / "src_repo")
    out = tmp_path / "artifact.json"
    code = canary.main(["--source", str(source), "--corpus-id", "cpp-llvm-project", "--out", str(out)])
    assert code == 2
    assert "source_lacks_corpus_revision:cpp-llvm-project" in capsys.readouterr().err
    assert not out.exists()
    assert not any(canary.room_base().iterdir())


def test_unknown_corpus_and_bad_arguments_exit_2(canary, tmp_path, capsys):
    source = _fake_clone(tmp_path / "src_repo")
    assert canary.main(["--source", str(source), "--corpus-id", "no-such-corpus"]) == 2
    assert "unknown_corpus_id" in capsys.readouterr().err
    assert canary.main(["--source", str(source), "--revision=--upload-pack=x"]) == 2
    assert "revision_invalid" in capsys.readouterr().err
    assert canary.main([]) == 2
    assert canary.main(["--source", str(tmp_path / "missing")]) == 2
    assert "source_not_a_directory" in capsys.readouterr().err
    assert canary.main(["--source", str(tmp_path / "hub_absent")]) == 2
    plain = tmp_path / "plain"
    plain.mkdir()
    assert canary.main(["--source", str(plain)]) == 2
    assert "source_not_a_git_clone" in capsys.readouterr().err
    assert canary.main(["--source", "https://example.invalid/repo.git"]) == 2
    assert "source_not_local_path" in capsys.readouterr().err
    assert not canary.room_base().exists()


def test_scrubber_removes_host_paths_and_user_in_both_separators(canary, tmp_path):
    room = tmp_path / "hub" / "run" / "repo"
    scrub = canary._scrubber([(room, "<room>"), (tmp_path, "<tmp>")], "someone")
    text = f"{room}\\x {str(room).replace(chr(92), '/')}/y {tmp_path} someone"
    assert scrub(text) == "<room>\\x <room>/y <tmp> <user>"
    for shared in ("runner", "root"):  # NF-2026-03182: names nobody, and is an ordinary word here
        assert canary._scrubber([], shared)(f"{shared} repo_{shared}") == f"{shared} repo_{shared}"
    tree = canary._scrub_tree({"a": [str(room / "f.py")], str(tmp_path): 1}, scrub)
    _assert_no_host_leak(json.dumps(tree), tmp_path)


def test_remove_tree_deletes_a_room(canary, tmp_path):
    room = tmp_path / "run" / "repo"
    _write(room, ".git/objects/ab/cdef", "x")
    assert canary.remove_tree(tmp_path / "run") == ""
    assert not (tmp_path / "run").exists()
    assert canary.remove_tree(tmp_path / "run") == ""


@pytest.mark.parametrize(("failures", "removed"), [(2, True), (99, False)])
def test_remove_tree_repeats_a_pass_a_busy_file_stopped(
    canary, tmp_path, monkeypatch, failures, removed
):
    room = tmp_path / "run"
    _write(room, "held.txt", "x")
    real, calls = shutil.rmtree, []

    def busy(path, **kwargs):
        calls.append(path)
        if len(calls) <= failures:
            raise PermissionError(32, "in use")
        real(path, **kwargs)

    monkeypatch.setattr(canary.shutil, "rmtree", busy)
    monkeypatch.setattr(canary.time, "sleep", lambda _seconds: None)
    error = canary.remove_tree(room)
    monkeypatch.undo()
    assert room.exists() is not removed
    assert error == ("" if removed else "PermissionError: [Errno 32] in use")


def test_steps_after_clean_room_on_a_copied_room(canary, tmp_path, monkeypatch):
    """Steps 2-7 against a copied room; clean_room itself is covered by the git tests above."""
    source = _fake_clone(tmp_path / "src_repo")
    for rel, text in {
        "README.md": "# tiny\n",
        "pkg/__init__.py": "",
        "pkg/mod.py": "def add(a, b):\n    return a + b\n",
        "tests/test_mod.py": "from pkg.mod import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "node_modules/dep/index.js": "module.exports = 1;\n",
    }.items():
        _write(source, rel, text)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    def copied_room(ctx):
        shutil.copytree(ctx["source"], ctx["room"], ignore=shutil.ignore_patterns(".git"))
        ctx["repository_revision"] = "0" * 40
        return "pass", "", {"room": "repo"}

    monkeypatch.setattr(canary, "_clean_room", copied_room)
    out = tmp_path / "artifact.json"
    code = canary.main(["--source", str(source), "--out", str(out)])

    text = out.read_text(encoding="utf-8")
    artifact = json.loads(text)
    steps = _steps(artifact)
    assert [row["name"] for row in artifact["steps"]] == STEP_NAMES
    assert steps["bootstrap"]["state"] == "pass", steps["bootstrap"]
    assert steps["index_cold"]["facts"].get("files_seen", 0) > 0, steps["index_cold"]
    assert steps["index_warm"]["facts"].get("files_changed") == 0, steps["index_warm"]
    assert steps["exclusions"]["state"] == "pass", steps["exclusions"]
    assert steps["validation"]["state"] == "unknown"
    assert steps["card"]["state"] == "pass", steps["card"]
    assert artifact["room"]["removed"] is True, artifact["room"]
    assert code == 0, artifact["steps"]
    _assert_no_host_leak(text, tmp_path, Path.home(), ROOT)


def test_card_from_indexed_paths_is_accepted(canary):
    ctx = {"indexed_paths": ["README.md", "pkg/__init__.py", "pkg/mod.py", "tests/test_mod.py"]}
    state, reason, facts = canary._card(ctx)
    assert (state, reason) == ("pass", ""), facts
    assert facts["template"] == "implementation_with_tests"
    assert facts["inputs"]["test_paths"] == ["tests/test_mod.py"]
    assert facts["stored"] is False and facts["launched"] is False
