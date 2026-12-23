"""NF-2026-03073: first-contact language detection and suggested checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import quality_evidence as qe

_FOUR_KEYS = {
    "config_present": False,
    "declared_check_count": 0,
    "status": "unverified",
    "reason": "quality_config_missing",
}


def _write(root: Path, name: str, text: str = "") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _suggested(root: Path) -> dict[str, list[str]]:
    return {row["language"]: row["command"] for row in qe.suggested_checks(root)}


@pytest.mark.parametrize(
    ("language", "filename"),
    [
        ("dart", "pubspec.yaml"),
        ("php", "composer.json"),
        ("ruby", "Gemfile"),
        ("platformio", "platformio.ini"),
        ("java", "settings.gradle"),
        ("java", "settings.gradle.kts"),
        ("dotnet", "App.sln"),
        ("dotnet", "App.slnx"),
        ("dotnet", "App.csproj"),
        ("dotnet", "App.fsproj"),
        ("dotnet", "App.vbproj"),
    ],
)
def test_detect_languages_from_root_files(tmp_path, language, filename):
    assert qe.detect_languages(tmp_path)[language] is False
    _write(tmp_path, filename)
    assert qe.detect_languages(tmp_path)[language] is True


def test_csproj_in_subdirectory_leaves_dotnet_false(tmp_path):
    _write(tmp_path, "src/App/App.csproj")
    languages = qe.detect_languages(tmp_path)
    assert languages["dotnet"] is False
    assert all(isinstance(value, bool) for value in languages.values())


def test_detect_languages_unreadable_root_is_false(tmp_path):
    languages = qe.detect_languages(tmp_path / "missing")
    assert languages["dotnet"] is False
    assert not any(languages.values())


def test_directory_named_like_a_project_file_is_not_dotnet(tmp_path):
    (tmp_path / "App.csproj").mkdir()
    assert qe.detect_languages(tmp_path)["dotnet"] is False


_PYTEST_INI = "[pytest]\n"
_GOOD_PACKAGE = json.dumps({"scripts": {"test": "jest"}})

# (id, files, expected language -> argv)
_RULE_ROWS = [
    (
        "c_cpp_cmake",
        {"CMakeLists.txt": ""},
        {"c_cpp": ["ctest", "--test-dir", "build", "--output-on-failure"]},
    ),
    ("c_cpp_makefile_only", {"Makefile": "all:\n"}, {}),
    ("dotnet", {"App.sln": ""}, {"dotnet": ["dotnet", "test"]}),
    ("dart_plain", {"pubspec.yaml": "name: x\n"}, {"dart": ["dart", "test"]}),
    (
        "dart_flutter",
        {"pubspec.yaml": "dependencies:\n  flutter:\n    sdk: flutter\n"},
        {"dart": ["flutter", "test"]},
    ),
    (
        "dart_sdk_constraint_is_not_flutter",
        {"pubspec.yaml": "environment:\n  sdk: '>=3.0.0 <4.0.0'\n"},
        {"dart": ["dart", "test"]},
    ),
    (
        "php_phpunit_xml",
        {"composer.json": "{}", "phpunit.xml": ""},
        {"php": ["php", "vendor/bin/phpunit"]},
    ),
    (
        "php_phpunit_dist",
        {"composer.json": "{}", "phpunit.xml.dist": ""},
        {"php": ["php", "vendor/bin/phpunit"]},
    ),
    ("php_without_phpunit_config", {"composer.json": "{}"}, {}),
    ("go", {"go.mod": "module x\n"}, {"go": ["go", "test", "./..."]}),
    ("rust", {"Cargo.toml": ""}, {"rust": ["cargo", "test"]}),
    ("node_with_test_script", {"package.json": _GOOD_PACKAGE}, {"node": ["npm", "test"]}),
    ("node_without_scripts", {"package.json": "{}"}, {}),
    ("node_scripts_without_test", {"package.json": '{"scripts": {"build": "x"}}'}, {}),
    ("node_empty_test_script", {"package.json": '{"scripts": {"test": ""}}'}, {}),
    ("node_non_string_test_script", {"package.json": '{"scripts": {"test": 1}}'}, {}),
    ("node_scripts_not_object", {"package.json": '{"scripts": "test"}'}, {}),
    ("node_not_object", {"package.json": "[1]"}, {}),
    ("node_malformed_json", {"package.json": "{not json"}, {}),
    (
        "node_oversized",
        {"package.json": _GOOD_PACKAGE[:-1] + ',"pad":"' + "x" * (1024 * 1024) + '"}'},
        {},
    ),
    (
        "python_pytest_declared",
        {"pyproject.toml": "", "pytest.ini": _PYTEST_INI},
        {"python": ["python", "-m", "pytest"]},
    ),
    ("platformio", {"platformio.ini": "[env]\n"}, {"platformio": ["pio", "test"]}),
    ("java_gradlew", {"build.gradle": "", "gradlew": ""}, {"java": ["./gradlew", "test"]}),
    (
        "java_gradlew_bat",
        {"build.gradle": "", "gradlew.bat": ""},
        {"java": ["gradlew.bat", "test"]},
    ),
    ("java_maven", {"pom.xml": ""}, {"java": ["mvn", "test"]}),
    ("java_gradle_without_wrapper", {"build.gradle": ""}, {}),
    (
        "ruby_rakefile",
        {"Gemfile": "", "Rakefile": ""},
        {"ruby": ["bundle", "exec", "rake", "test"]},
    ),
    ("ruby_without_rakefile", {"Gemfile": ""}, {}),
]


@pytest.mark.parametrize(
    ("files", "expected"),
    [pytest.param(files, expected, id=name) for name, files, expected in _RULE_ROWS],
)
def test_suggested_checks_rule(tmp_path, files, expected):
    for name, text in files.items():
        _write(tmp_path, name, text)
    assert _suggested(tmp_path) == expected


@pytest.mark.parametrize(
    ("newline", "trailer"),
    [
        pytest.param(b"\n", b"", id="lf"),
        pytest.param(b"\r\n", b"", id="crlf"),
        pytest.param(b"\r\n", b"  # pinned", id="crlf_comment"),
    ],
)
def test_dart_flutter_sdk_line_is_newline_style_independent(tmp_path, newline, trailer):
    lines = [b"dependencies:", b"  flutter:", b"    sdk: flutter" + trailer, b""]
    (tmp_path / "pubspec.yaml").write_bytes(newline.join(lines))
    assert _suggested(tmp_path) == {"dart": ["flutter", "test"]}


def test_python_without_pytest_config_is_not_suggested(tmp_path):
    _write(tmp_path, "requirements.txt", "requests\n")
    assert _suggested(tmp_path) == {}


def test_suggested_checks_empty_repository_and_missing_root(tmp_path):
    assert qe.suggested_checks(tmp_path) == []
    assert qe.suggested_checks(tmp_path / "missing") == []


def test_suggested_checks_row_shape(tmp_path):
    _write(tmp_path, "go.mod", "module x\n")
    assert qe.suggested_checks(tmp_path) == [{"language": "go", "command": ["go", "test", "./..."]}]


def test_status_empty_repository_has_exactly_the_four_keys(tmp_path):
    assert qe.repo_config_status(tmp_path) == _FOUR_KEYS


def test_status_carries_suggestions_without_declaring_them(tmp_path):
    _write(tmp_path, "go.mod", "module x\n")
    status = qe.repo_config_status(tmp_path)
    assert status["suggested_checks"] == [{"language": "go", "command": ["go", "test", "./..."]}]
    assert {key: status[key] for key in _FOUR_KEYS} == _FOUR_KEYS
    assert set(status) == set(_FOUR_KEYS) | {"suggested_checks"}


def test_status_without_derived_suggestion_omits_the_key(tmp_path):
    _write(tmp_path, "Makefile", "all:\n")
    assert qe.repo_config_status(tmp_path) == _FOUR_KEYS


def test_status_with_quality_json_is_unchanged(tmp_path):
    _write(tmp_path, "go.mod", "module x\n")
    _write(tmp_path, ".aiworkhub/quality.json", json.dumps({"checks": []}))
    assert qe.repo_config_status(tmp_path) == {
        "config_present": True,
        "declared_check_count": 0,
        "status": "unverified",
        "reason": "quality_checks_empty",
    }
    _write(
        tmp_path,
        ".aiworkhub/quality.json",
        json.dumps({"checks": [{"id": "t", "kind": "test", "command": ["x"]}]}),
    )
    assert qe.repo_config_status(tmp_path) == {
        "config_present": True,
        "declared_check_count": 1,
        "status": "configured",
        "reason": "",
    }


def test_suggestions_write_no_file(tmp_path):
    _write(tmp_path, "go.mod", "module x\n")
    before = sorted(path.name for path in tmp_path.rglob("*"))
    qe.repo_config_status(tmp_path)
    assert sorted(path.name for path in tmp_path.rglob("*")) == before
    assert not (tmp_path / ".aiworkhub").exists()
