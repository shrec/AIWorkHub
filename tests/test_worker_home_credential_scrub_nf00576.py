"""NF-2026-00576: a retained request HOME keeps no copied provider credentials."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from aiworkhub import process_launcher, worker_workspace as ww

_KEPT = (
    Path("worker-contract-packet.json"),
    Path("logs") / "worker.log",
    Path("artifacts") / "candidate.patch",
)


def _tree(root: Path) -> set[Path]:
    return {p.relative_to(root) for p in root.rglob("*") if p.is_file()}


def _seed_kept(home: Path) -> dict[Path, bytes]:
    kept: dict[Path, bytes] = {}
    for relative in _KEPT:
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = f"keep:{relative.as_posix()}".encode()
        target.write_bytes(payload)
        kept[relative] = payload
    return kept


@pytest.mark.parametrize("final_state", ["review_ready", "terminal"])
def test_scrub_removes_exactly_the_launch_copied_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final_state: str
) -> None:
    source_home = tmp_path / "source"
    (source_home / ".codex").mkdir(parents=True)
    (source_home / ".codex" / "auth.json").write_text('{"token": "secret"}')
    monkeypatch.setenv("HOME", str(source_home))
    home = tmp_path / f"request-{final_state}"

    ww._credential_home(home, "codex_cli")
    launch_copied = _tree(home)
    assert Path(".codex") / "auth.json" in launch_copied
    kept = _seed_kept(home)

    assert ww.scrub_worker_home_credentials(home) == ""

    remaining = _tree(home)
    assert not (set(ww.projected_credential_relative_paths()) & remaining)
    # Exactly the files launch copied are gone; packets/logs/artifacts stay.
    assert launch_copied - remaining == launch_copied
    assert remaining == set(kept)
    for relative, payload in kept.items():
        assert (home / relative).read_bytes() == payload
    # Idempotent: a second scrub (e.g. review_ready then terminal) is clean.
    assert ww.scrub_worker_home_credentials(home) == ""


def test_scrub_covers_every_projected_credential_path(tmp_path: Path) -> None:
    home = tmp_path / "request"
    kept = _seed_kept(home)
    relatives = ww.projected_credential_relative_paths()
    assert Path(".claude") / ".credentials.json" in relatives
    assert Path(".codex") / "auth.json" in relatives
    assert any(r.name == "auth.json" and "opencode" in r.parts for r in relatives)
    for relative in relatives:
        (home / relative).parent.mkdir(parents=True, exist_ok=True)
        (home / relative).write_text("secret")

    assert ww.scrub_worker_home_credentials(home) == ""

    assert _tree(home) == set(kept)


def test_scrub_without_credentials_is_a_noop(tmp_path: Path) -> None:
    home = tmp_path / "request"
    kept = _seed_kept(home)
    assert ww.scrub_worker_home_credentials(home) == ""
    assert _tree(home) == set(kept)


def test_launch_copy_and_scrub_share_one_path_list() -> None:
    assert "_CODEX_CREDENTIAL_RELATIVE" in inspect.getsource(ww._credential_home)
    assert "_CLAUDE_CREDENTIAL_RELATIVE" in inspect.getsource(
        ww.refresh_claude_credential_projection
    )
    assert "OPENCODE_AUTH_RELATIVE_PATH" in inspect.getsource(ww._credential_home)
    scrub_source = inspect.getsource(ww.projected_credential_relative_paths)
    for name in ("_CLAUDE_CREDENTIAL_RELATIVE", "_CODEX_CREDENTIAL_RELATIVE"):
        assert name in scrub_source


def test_launcher_scrubs_retained_home_at_finalization() -> None:
    source = inspect.getsource(process_launcher)
    assert "scrub_worker_home_credentials(workspace.home)" in source
