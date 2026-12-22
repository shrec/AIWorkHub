from __future__ import annotations

from pathlib import Path

import pytest

from _vscode_source import DEFAULT_ROOT, app_css, app_source, extension_source

ENTRIES = (
    (extension_source, ("extension.js",), ("src",)),
    (app_source, ("media", "app.js"), ("media", "app")),
    (app_css, ("media", "app.css"), ("media", "app")),
)


@pytest.mark.parametrize(("read", "entry_parts", "module_parts"), ENTRIES)
def test_entry_text_unchanged_without_module_dirs(read, entry_parts, module_parts) -> None:
    entry = DEFAULT_ROOT.joinpath(*entry_parts).read_text(encoding="utf-8")
    text = read()
    if DEFAULT_ROOT.joinpath(*module_parts).is_dir():
        assert text.startswith(entry)
    else:
        assert text == entry


def test_modules_follow_entry_in_sorted_order(tmp_path: Path) -> None:
    (tmp_path / "src" / "b").mkdir(parents=True)
    (tmp_path / "media" / "app").mkdir(parents=True)
    (tmp_path / "extension.js").write_text("E", encoding="utf-8")
    (tmp_path / "src" / "z.js").write_text("Z", encoding="utf-8")
    (tmp_path / "src" / "b" / "a.js").write_text("B", encoding="utf-8")
    (tmp_path / "src" / "a.js").write_text("A", encoding="utf-8")
    (tmp_path / "media" / "app.js").write_text("M", encoding="utf-8")
    (tmp_path / "media" / "app.css").write_text("C", encoding="utf-8")
    (tmp_path / "media" / "app" / "2.js").write_text("2", encoding="utf-8")
    (tmp_path / "media" / "app" / "1.js").write_text("1", encoding="utf-8")
    (tmp_path / "media" / "app" / "1.css").write_text("x", encoding="utf-8")
    assert extension_source(tmp_path) == "E\nA\nB\nZ"
    assert app_source(tmp_path) == "M\n1\n2"
    assert app_css(tmp_path) == "C\nx"
    with pytest.raises(FileNotFoundError):
        extension_source(tmp_path / "missing")
