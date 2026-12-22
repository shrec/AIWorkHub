"""One reader for the dashboard source text the static pytest checks assert on.

The entry file (extension.js, media/app.js, media/app.css) may be split into
modules (src/**/*.js, media/app/*.js, media/app/*.css). Each function returns the
entry text followed by every module in deterministic sorted order. While no module
directory exists the result is exactly the entry file text.
"""

from __future__ import annotations

from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "vscode-extension"


def _list_files(directory: Path, suffix: str, recursive: bool) -> list[Path]:
    if not directory.is_dir():
        return []
    candidates = directory.rglob("*") if recursive else directory.glob("*")
    found = [path for path in candidates if path.is_file() and path.name.endswith(suffix)]
    # Sorted by POSIX-style relative path so the order is identical on every platform.
    return sorted(found, key=lambda path: path.relative_to(directory).as_posix())


def _join_sources(entry: Path, modules: list[Path]) -> str:
    # A missing entry file raises: an unreadable source must fail the test, never read as empty.
    parts = [entry.read_text(encoding="utf-8")]
    parts.extend(module.read_text(encoding="utf-8") for module in modules)
    return "\n".join(parts)


def extension_source(root: Path = DEFAULT_ROOT) -> str:
    return _join_sources(root / "extension.js", _list_files(root / "src", ".js", True))


def app_source(root: Path = DEFAULT_ROOT) -> str:
    return _join_sources(root / "media" / "app.js", _list_files(root / "media" / "app", ".js", False))


def app_css(root: Path = DEFAULT_ROOT) -> str:
    return _join_sources(root / "media" / "app.css", _list_files(root / "media" / "app", ".css", False))
