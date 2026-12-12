"""NF-2026-02527: Source Graph indexes CMake build code.

``CMakeLists.txt`` (exact, case-sensitive basename) and ``*.cmake`` are the
``cmake`` language. The basename rule wins over the ``.txt`` suffix exclusion
in discovery, file mode, bodygrep and the tool guard, while every other
``.txt`` stays excluded and a basename never bypasses excluded directories or
globs. A disabled ``cmake`` language drops both forms.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_ast as sgast
from aiworkhub import source_graph_languages as sglanguages
from aiworkhub import source_graph_partition as sgpart
from aiworkhub import tool_guard_hook
from aiworkhub.repository_state import bootstrap_repository

ROOT_CMAKE = (
    "cmake_minimum_required(VERSION 3.20)\n"  # 1
    "project(Demo CXX)\n"  # 2
    "# add_executable(commented_out main.cpp)\n"  # 3
    "include(cmake/Helpers.cmake)\n"  # 4
    "add_subdirectory(tests)\n"  # 5
    "add_executable(demo_app\n"  # 6
    "    src/main.cpp\n"  # 7
    "    src/app.cpp\n"  # 8
    ")\n"  # 9
    "add_library(demo_core STATIC src/core.cpp)\n"  # 10
    'set(UNIQUE_MARKER_NF02527 "ON")\n'  # 11
)
TESTS_CMAKE = "add_executable(demo_tests test_main.cpp)\n"
HELPERS_CMAKE = (
    "# Shared helpers\n"  # 1
    "function(demo_helper target)\n"  # 2
    '  message(STATUS "helper (${target})")\n'  # 3
    "  target_compile_options(${target} PRIVATE -Wall)\n"  # 4
    "endfunction()\n"  # 5
    "\n"  # 6
    "MACRO(demo_macro)\n"  # 7
    "  set(X 1)\n"  # 8
    "ENDMACRO()\n"  # 9
)
PRESETS_JSON = '{"version": 6, "configurePresets": []}\n'

FILES = {
    "CMakeLists.txt": ROOT_CMAKE,
    "tests/CMakeLists.txt": TESTS_CMAKE,
    "cmake/Helpers.cmake": HELPERS_CMAKE,
    "CMakePresets.json": PRESETS_JSON,
    "notes.txt": "plain notes\n",
    "other.txt": "other notes\n",
    "CMakeLists.txt.bak": "add_executable(stale stale.cpp)\n",
    # A basename match never bypasses an excluded directory or glob.
    "CMakeFiles/CMakeLists.txt": "add_executable(generated g.cpp)\n",
    "third_party/CMakeLists.txt": "add_library(vendored v.cpp)\n",
}
INDEXED = {"CMakeLists.txt", "tests/CMakeLists.txt", "cmake/Helpers.cmake", "CMakePresets.json"}
CMAKE_FILES = ("CMakeLists.txt", "tests/CMakeLists.txt", "cmake/Helpers.cmake")


def _write_policy(root: Path, *, disabled: list[str], revision: int = 1) -> None:
    config = sg.ignore_config_path(root)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({
            "schema_id": sg.POLICY_SCHEMA_ID,
            "revision": revision,
            "exclude_dirs": ["CMakeFiles"],
            "exclude_globs": ["third_party/**"],
            "disabled_languages": disabled,
        }),
        encoding="utf-8",
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "cmakefield"
    root.mkdir()
    bootstrap_repository(root, repo_name="cmakefield")
    for relative, text in FILES.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _write_policy(root, disabled=[])
    sg.build_index(root, incremental=False)
    return root


def _file_languages(root: Path) -> dict[str, str]:
    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        return {
            str(row["file_path"]): str(row["language"])
            for row in conn.execute("SELECT file_path, language FROM files")
        }
    finally:
        conn.close()


def _entities(root: Path, file_path: str) -> dict[str, tuple[str, int, int, str]]:
    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        return {
            str(row["name"]): (
                str(row["kind"]), int(row["line_start"]), int(row["line_end"]), str(row["signature"]),
            )
            for row in conn.execute(
                "SELECT name, kind, line_start, line_end, signature FROM entities WHERE file_path = ?",
                (file_path,),
            )
        }
    finally:
        conn.close()


def _guard_indexed(policy: tool_guard_hook.IndexPolicy, rel: str) -> bool:
    """The guard's verdict for ``rel``: every ancestor and the file admitted."""

    parts = rel.split("/")
    for depth in range(1, len(parts)):
        if not tool_guard_hook.index_admits(
            policy, "/".join(parts[:depth]), is_dir=True, ignored=False,
        ):
            return False
    return tool_guard_hook.index_admits(policy, rel, is_dir=False, ignored=False)


def _sg_indexed(root: Path) -> set[str]:
    return {path.relative_to(root.resolve()).as_posix() for path in sg.iter_source_files(root)}


def test_registry_has_cmake_family_with_basename_rule() -> None:
    assert len(sglanguages.LANGUAGE_BY_ID) == 35
    spec = sglanguages.LANGUAGE_BY_ID["cmake"]
    assert spec.extensions == (".cmake",)
    assert spec.filenames == ("CMakeLists.txt",)
    assert sglanguages.LANGUAGE_BY_FILENAME == {"CMakeLists.txt": "cmake"}
    assert "CMakeLists.txt" in sglanguages.INDEXED_FILENAMES
    assert ".txt" not in sglanguages.INDEXED_EXTENSIONS
    assert sglanguages.language_for_path(Path("CMakeLists.txt")) == "cmake"
    assert sglanguages.language_for_path(Path("a/b/CMakeLists.txt")) == "cmake"
    assert sglanguages.language_for_path(Path("cmake/Helpers.cmake")) == "cmake"
    assert sglanguages.language_for_path(Path("CMakePresets.json")) == "json"
    assert sglanguages.language_for_path(Path("notes.txt")) is None
    assert sglanguages.language_for_path(Path("cmakelists.txt")) is None
    assert sglanguages.language_for_path(Path("CMakeLists.txt.bak")) is None


def test_full_index_has_cmake_rows_and_excludes_other_text(repo: Path) -> None:
    languages = _file_languages(repo)
    for relative in CMAKE_FILES:
        assert languages.get(relative) == "cmake", (relative, languages)
    assert languages.get("CMakePresets.json") == "json"
    for relative in (
        "notes.txt", "other.txt", "CMakeLists.txt.bak",
        "CMakeFiles/CMakeLists.txt", "third_party/CMakeLists.txt",
    ):
        assert relative not in languages, relative


def test_file_mode_serves_a_cmakelists_window(repo: Path) -> None:
    result = sg.file_query(repo, "CMakeLists.txt", line_range=(6, 9))
    assert result.get("reason") != "excluded_by_policy", result
    assert "reason" not in result, result
    assert result["contexts"], result
    context = result["contexts"][0]
    assert context["file_path"] == "CMakeLists.txt"
    assert context["found"] is True
    assert "add_executable(demo_app" in context["source_preview"]
    assert "src/app.cpp" in context["source_preview"]


@pytest.mark.parametrize(
    ("path", "kind", "rule"),
    [
        ("notes.txt", "suffix", ".txt"),
        ("CMakeLists.txt.bak", "suffix", ".bak"),
        ("CMakeFiles/CMakeLists.txt", "directory", "CMakeFiles"),
        ("third_party/CMakeLists.txt", "glob", "third_party/**"),
    ],
)
def test_file_mode_still_excludes_by_policy(repo: Path, path: str, kind: str, rule: str) -> None:
    result = sg.file_query(repo, path, line_range=(1, 1))
    assert result["found"] is False
    assert result["reason"] == "excluded_by_policy"
    assert result["rule_kind"] == kind
    assert result["rule"] == rule
    assert result["contexts"] == []
    assert "source_preview" not in result


@pytest.mark.parametrize("target", [None, "CMakeLists.txt"])
def test_bodygrep_finds_a_cmakelists_literal_with_its_line(repo: Path, target: str | None) -> None:
    result = sg.bodygrep_query(repo, "UNIQUE_MARKER_NF02527", target=target)
    hits = [
        (match["file_path"], int(match["line_start"]))
        for match in result["matches"]
    ]
    assert ("CMakeLists.txt", 11) in hits, result


def test_body_mode_returns_cmake_function_and_macro_spans(repo: Path) -> None:
    helper = sg.body_query(repo, "demo_helper")
    rows = [row for row in helper["matches"] if row["file_path"] == "cmake/Helpers.cmake"]
    assert rows, helper
    assert rows[0]["kind"] == "function"
    assert (rows[0]["line_start"], rows[0]["line_end"]) == (2, 5)
    assert "endfunction()" in rows[0]["source"]

    macro = sg.body_query(repo, "demo_macro")
    rows = [row for row in macro["matches"] if row["file_path"] == "cmake/Helpers.cmake"]
    assert rows, macro
    assert rows[0]["kind"] == "macro"
    assert (rows[0]["line_start"], rows[0]["line_end"]) == (7, 9)
    assert "ENDMACRO()" in rows[0]["source"]
    kind, start, end, signature = _entities(repo, "cmake/Helpers.cmake")["demo_macro"]
    assert (kind, start, end) == ("macro", 7, 9)
    assert signature == "MACRO(demo_macro)"


def test_cmake_targets_are_entities_with_line_spans(repo: Path) -> None:
    root_entities = _entities(repo, "CMakeLists.txt")
    kind, start, end, signature = root_entities["demo_app"]
    assert (kind, start, end) == ("module", 6, 9)
    assert signature.startswith("add_executable(demo_app")
    kind, start, end, signature = root_entities["demo_core"]
    assert (kind, start, end) == ("module", 10, 10)
    assert signature == "add_library(demo_core STATIC src/core.cpp)"
    # A commented-out command is not an entity.
    assert "commented_out" not in root_entities
    assert _entities(repo, "tests/CMakeLists.txt")["demo_tests"][:3] == ("module", 1, 1)


def test_cmake_has_its_own_extractor_and_never_reaches_cpp(tmp_path: Path) -> None:
    cmake_id = sgast.CMAKE_LEXICAL_EXTRACTOR_ID
    assert sgast.expected_extractor_ids(Path("CMakeLists.txt")) == frozenset({cmake_id})
    assert sgast.expected_extractor_ids(Path("x/Helpers.cmake")) == frozenset({cmake_id})
    assert sgast.expected_extractor_ids(Path("x/main.cpp")) == frozenset({sgast.CPP_LEXICAL_EXTRACTOR_ID})
    assert sgast.expected_extractor_ids(Path("notes.txt")) == frozenset()

    source = (
        "#[[ add_library(hidden_comment h.c) ]]\n"
        'set(S "add_library(hidden_string s.c)")\n'
        "#[==[\nfunction(hidden_bracket)\nendfunction()\n]==]\n"
        "function(dup)\nendfunction()\n"
        "function(dup)\nendfunction()\n"
        "function(unterminated)\n"
        "  set(Y 2)\n"
    )
    path = tmp_path / "CMakeLists.txt"
    extraction = sgast.extract_file_from_bytes(
        tmp_path, path, source.encode("utf-8"), build_revision="test",
    )
    assert extraction.language == "cmake"
    assert extraction.status == "ok"
    assert {entity.extractor for entity in extraction.entities} == {cmake_id}
    names = [entity.name for entity in extraction.entities]
    assert "hidden_comment" not in names
    assert "hidden_string" not in names
    assert "hidden_bracket" not in names
    qualnames = [entity.qualname for entity in extraction.entities]
    assert len(qualnames) == len(set(qualnames))
    assert names.count("dup") == 2
    unterminated = next(entity for entity in extraction.entities if entity.name == "unterminated")
    assert (unterminated.kind, unterminated.line_start, unterminated.line_end) == ("function", 11, 12)


def test_basename_wins_over_suffix_and_guard_agrees_with_index(repo: Path) -> None:
    policy = tool_guard_hook.load_index_policy(repo.resolve())
    assert "CMakeLists.txt" in policy.indexed_filenames
    admits = tool_guard_hook.index_admits
    assert admits(policy, "CMakeLists.txt", is_dir=False, ignored=False)
    assert admits(policy, "tests/CMakeLists.txt", is_dir=False, ignored=False)
    assert not admits(policy, "other.txt", is_dir=False, ignored=False)
    assert not admits(policy, "CMakeLists.txt.bak", is_dir=False, ignored=False)
    assert not admits(policy, "cmakelists.txt", is_dir=False, ignored=False)
    # A gitignored CMakeLists.txt outside every include root stays unindexed.
    assert not admits(policy, "CMakeLists.txt", is_dir=False, ignored=True)

    indexed = _sg_indexed(repo) & set(FILES)
    guarded = {relative for relative in FILES if _guard_indexed(policy, relative)}
    assert indexed == guarded == INDEXED

    sg_policy = sg.load_ignore_policy(repo)
    assert sg_policy.indexed_filenames == policy.indexed_filenames
    for relative in FILES:
        assert sgpart._admits(sg_policy, relative, repo_root=repo) is (relative in INDEXED), relative


def test_disabled_cmake_drops_both_forms(repo: Path) -> None:
    _write_policy(repo, disabled=["cmake"], revision=2)
    sg.build_index(repo, incremental=True)

    languages = _file_languages(repo)
    for relative in CMAKE_FILES:
        assert relative not in languages, relative
    assert languages.get("CMakePresets.json") == "json"

    policy = tool_guard_hook.load_index_policy(repo.resolve())
    assert policy.indexed_filenames == frozenset()
    assert ".cmake" not in policy.indexed_extensions
    guarded = {relative for relative in FILES if _guard_indexed(policy, relative)}
    assert guarded == {"CMakePresets.json"}
    assert _sg_indexed(repo) & set(FILES) == {"CMakePresets.json"}

    for relative in ("CMakeLists.txt", "cmake/Helpers.cmake"):
        result = sg.file_query(repo, relative, line_range=(1, 1))
        assert result["reason"] == "excluded_by_policy", result
        assert (result["rule_kind"], result["rule"]) == ("language", "cmake")


def test_bracket_open_mid_token_is_not_a_bracket_argument(tmp_path: Path) -> None:
    # CMake only opens a bracket argument at the start of an argument; an
    # unquoted element may carry "[[" mid-token without masking what follows.
    source = "set(X a[[b)\nadd_library(foo src.cpp)\n"
    path = tmp_path / "CMakeLists.txt"
    extraction = sgast.extract_file_from_bytes(
        tmp_path, path, source.encode("utf-8"), build_revision="test",
    )
    assert extraction.status == "ok"
    foo = next((entity for entity in extraction.entities if entity.name == "foo"), None)
    assert foo is not None, [entity.name for entity in extraction.entities]
    assert (foo.kind, foo.line_start, foo.line_end) == ("module", 2, 2)
