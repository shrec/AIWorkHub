import hashlib
import json
import subprocess

from aiworkhub import defect_attribution, needfix_store


def _git(repo_root, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(repo_root), capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _init_repo(repo_root):
    repo_root.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "init", "-q")
    _git(repo_root, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo_root, "config", "user.email", "test@example.com")
    _git(repo_root, "config", "user.name", "Test")
    return repo_root


def _commit(repo_root, path, content, message):
    full = repo_root / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content, encoding="utf-8", newline="")
    _git(repo_root, "add", path)
    _git(repo_root, "commit", "-q", "-m", message)
    return _git(repo_root, "rev-parse", "HEAD").strip()


def _blob_sha256(repo_root, commit, path):
    result = subprocess.run(
        ["git", "show", f"{commit}:{path}"],
        cwd=str(repo_root), capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    return hashlib.sha256(result.stdout).hexdigest()


def _base_content():
    return "def helper():\n    return 1\n\n\ndef other():\n    return 2\n"


def _build_receipt(*, task_id, request_id, claim_epoch, base_oid, promoted_paths, changed_path_hashes):
    payload = {
        "schema_id": needfix_store.ACCEPTED_OUTCOME_RECEIPT_SCHEMA_ID,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": claim_epoch,
        "base_oid": base_oid,
        "promoted_paths": sorted(promoted_paths),
        "changed_path_hashes": dict(changed_path_hashes),
        "attempt_artifact_manifest_id": hashlib.sha256(
            f"manifest:{task_id}:{request_id}".encode()
        ).hexdigest(),
    }
    payload["repository_revision"] = "sha256:" + hashlib.sha256(
        json.dumps(
            {"base_oid": base_oid, "changed_path_hashes": dict(changed_path_hashes)},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()
    ).hexdigest()
    payload["receipt_id"] = "sha256:" + hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return payload


def _identity(*, repository_id, task_id, request_id, receipt):
    return {
        "schema_id": needfix_store.CAUSED_BY_SCHEMA_ID,
        "repository_id": repository_id,
        "task_id": task_id,
        "request_id": request_id,
        "accepted_outcome_receipt": receipt,
    }


def test_attribution_ignores_content_match_at_a_different_path(tmp_path):
    repo_root = _init_repo(tmp_path / "repo")
    _commit(repo_root, "README.md", "root\n", "init")

    (repo_root / "src").mkdir(parents=True, exist_ok=True)
    (repo_root / "src" / "mod.py").write_text(_base_content(), encoding="utf-8", newline="")
    (repo_root / "pkg" / "b").mkdir(parents=True, exist_ok=True)
    (repo_root / "pkg" / "b" / "__init__.py").write_text("STUB\n", encoding="utf-8", newline="")
    _git(repo_root, "add", "src/mod.py", "pkg/b/__init__.py")
    _git(repo_root, "commit", "-q", "-m", "introduce src and an unrelated stub")
    introduce_commit = _git(repo_root, "rev-parse", "HEAD").strip()
    stub_hash = _blob_sha256(repo_root, introduce_commit, "pkg/b/__init__.py")

    fix_content = _base_content().replace("return 1", "return 100")
    fix_commit = _commit(repo_root, "src/mod.py", fix_content, "card fixes the bug")
    hash_mod = _blob_sha256(repo_root, fix_commit, "src/mod.py")

    receipt_fix = _build_receipt(
        task_id="TASK-FIX", request_id="req-fix", claim_epoch=1,
        base_oid=fix_commit, promoted_paths=["src/mod.py"], changed_path_hashes={"src/mod.py": hash_mod},
    )
    identity_fix = _identity(repository_id="repo-one", task_id="TASK-FIX", request_id="req-fix", receipt=receipt_fix)

    receipt_other = _build_receipt(
        task_id="TASK-A", request_id="req-a", claim_epoch=1,
        base_oid=introduce_commit, promoted_paths=["pkg/a/__init__.py"],
        changed_path_hashes={"pkg/a/__init__.py": stub_hash},
    )
    identity_other = _identity(repository_id="repo-one", task_id="TASK-A", request_id="req-a", receipt=receipt_other)

    accepted_receipts = [identity_fix, identity_other]

    index = defect_attribution._receipt_hash_index(accepted_receipts, "repo-one")
    assert defect_attribution._match_commit_to_identity_key(repo_root, introduce_commit, index) is None


def test_deleted_modified_src_lines_handles_leading_dashdash_content(tmp_path):
    repo_root = _init_repo(tmp_path / "repo")
    base = "line1\n-- marker\nline3\nline4\nline5\nline6_OLD\n"
    _commit(repo_root, "src/mod.py", base, "root")
    changed = "line1\nline3\nline4\nline5\nline6_NEW\n"
    fix_commit = _commit(repo_root, "src/mod.py", changed, "delete a '-- ' line and change another")
    parent_commit = _git(repo_root, "rev-parse", f"{fix_commit}^").strip()

    result = defect_attribution._deleted_modified_src_lines(repo_root, fix_commit, parent_commit)

    assert list(result.keys()) == ["src/mod.py"]
    assert len(result["src/mod.py"]) >= 2


def test_blamed_line_ranges_are_in_introducing_commit_coordinates(tmp_path):
    repo_root = _init_repo(tmp_path / "repo")
    _commit(repo_root, "src/mod.py", "a\nb\nc\n", "root")
    intro = _commit(repo_root, "src/mod.py", "a\nBUG\nc\n", "introduce")
    _commit(repo_root, "src/mod.py", "x1\nx2\nx3\na\nBUG\nc\n", "shift the bug down three lines")
    fix = _commit(repo_root, "src/mod.py", "x1\nx2\nx3\na\nb\nc\n", "fix")

    blame = defect_attribution.blame_fix(
        repo_root, {"src/mod.py": _blob_sha256(repo_root, fix, "src/mod.py")}
    )
    assert blame["reason"] is None
    assert blame["fix_commit"] == fix
    assert [(line.commit, line.line, line.orig_line) for line in blame["lines"]] == [(intro, 5, 2)]
    assert defect_attribution.blamed_line_ranges(blame["lines"]) == {"src/mod.py": [(2, 2)]}
    assert defect_attribution.blamed_line_ranges(blame["lines"], commits={"0" * 40}) == {}
