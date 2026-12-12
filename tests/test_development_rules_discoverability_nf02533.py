"""NF-2026-02533: the development rules tool the bootstrap hint names is reachable and documented.

* aiworkhub_manager_development_rules is LISTED on the manager profile, so tools/list carries it;
* every aiworkhub_* tool the bootstrap hint strings and the bootstrap toolsearch select string
  name is listed on the manager profile;
* docs/QUALITY_CONTROL.md documents the manifest: every RuleKind and the identifier limit;
* a malformed-identifier refusal names the field path, the pattern and the length limit.
"""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import development_rules, mcp_tool_metadata, server  # noqa: E402
from aiworkhub.manager_toolsearch_names import MANAGER_TOOLSEARCH_SELECT_NAMES  # noqa: E402

_TOOL = "aiworkhub_manager_development_rules"
_TOOL_TOKEN = re.compile(r"\baiworkhub_[a-z0-9_]+\b")
_DOC = _ROOT / "docs" / "QUALITY_CONTROL.md"
_SECTION_HEADING = "## Development rules manifest"
_KIND_HEADING = re.compile(r"^#### `([a-z_]+)`\s*$", re.MULTILINE)
_LIMIT = re.compile(r"at most (\d+) characters")


def _hint_branches() -> list[str]:
    """Every string _bootstrap_rules_hint can return, one call per branch."""

    valid = {"state": "valid", "rule_count": 2}
    cases = [
        ({"state": "absent"}, {"status": "unverified"}),  # generic hint
        (valid, {"status": "unverified"}),  # rules, no quality checks
        (valid, {"status": "invalid"}),  # rules, malformed quality config
        (valid, {}),  # rules, unknown quality status
        ({"state": "valid", "rule_count": 1}, {"status": "unverified"}),  # singular noun
    ]
    hints = [server._bootstrap_rules_hint(rules, checks) for rules, checks in cases]
    assert all(isinstance(hint, str) and hint for hint in hints)
    return [server._BOOTSTRAP_RULES_HINT, *hints]


def _doc_section() -> str:
    text = _DOC.read_text(encoding="utf-8")
    start = text.index(_SECTION_HEADING)
    following = re.search(r"^## ", text[start + len(_SECTION_HEADING):], re.MULTILINE)
    end = start + len(_SECTION_HEADING) + following.start() if following else len(text)
    return text[start:end]


def _minimal_manifest() -> dict:
    return copy.deepcopy(server._development_rules_example_manifest(development_rules))


def test_development_rules_tool_is_listed_on_manager() -> None:
    assert server.mcp_tool_listed(_TOOL, "manager") is True
    entry = mcp_tool_metadata.MCP_TOOL_PROFILES[_TOOL]
    assert entry.get("manager") == mcp_tool_metadata.MCP_VISIBILITY_LISTED


def test_bootstrap_hint_and_toolsearch_names_are_listed_on_manager() -> None:
    select = "select:" + ",".join(MANAGER_TOOLSEARCH_SELECT_NAMES)
    named: set[str] = set()
    for text in [*_hint_branches(), select]:
        named |= set(_TOOL_TOKEN.findall(text))
    assert _TOOL in named, "the bootstrap hint no longer names the development rules tool"
    assert set(MANAGER_TOOLSEARCH_SELECT_NAMES) <= named
    unlisted = sorted(name for name in named if not server.mcp_tool_listed(name, "manager"))
    assert unlisted == []


def test_doc_section_sits_next_to_the_quality_json_section() -> None:
    text = _DOC.read_text(encoding="utf-8")
    assert text.index("## Repository quality-check configuration") < text.index(_SECTION_HEADING)
    section = _doc_section()
    assert ".aiworkhub/config/development_rules.json" in section
    assert development_rules.SCHEMA_ID in section
    assert development_rules.SCHEMA_VERSION in section
    for key in ("id", "topic", "kind", "applicability", "allow", "forbid", "payload"):
        assert f"| `{key}` |" in section, key
    assert development_rules._IDENTIFIER_RE.pattern in section


def test_documented_kinds_equal_the_rule_kinds() -> None:
    documented = set(_KIND_HEADING.findall(_doc_section()))
    assert documented == {kind.value for kind in development_rules.RuleKind}


def test_documented_identifier_limit_equals_the_parser_limit() -> None:
    limits = {int(value) for value in _LIMIT.findall(_doc_section())}
    assert limits == {development_rules._MAX_IDENTIFIER_LENGTH}


def test_documented_payload_fields_are_the_parser_fields() -> None:
    # Each kind's bullet list names exactly the payload keys its parser requires.
    expected = {
        "coding_convention": {"guideline_ids", "severity"},
        "forbidden_pattern": {"severity", "rationale_id"},
        "performance": set(development_rules._PERFORMANCE_PAYLOAD_KEYS),
        "ownership_lifetime": set(development_rules._OWNERSHIP_PAYLOAD_KEYS),
        "concurrency": {"model", "min_headroom_fraction"},
        "evidence": {"required_evidence_types", "min_count"},
    }
    assert set(expected) == {kind.value for kind in development_rules.RuleKind}
    section = _doc_section()
    matches = list(_KIND_HEADING.finditer(section))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        fields = set(re.findall(r"^- `([a-z_]+)`:", section[match.end():end], re.MULTILINE))
        assert fields == expected[match.group(1)], match.group(1)


@pytest.mark.parametrize(
    "bad",
    [
        "Bad-Id",
        "x" * (development_rules._MAX_IDENTIFIER_LENGTH + 1),
    ],
)
def test_malformed_identifier_refusal_names_path_pattern_and_limit(bad: str) -> None:
    manifest = _minimal_manifest()
    manifest["rules"][0]["id"] = bad
    with pytest.raises(development_rules.ManifestValidationError) as caught:
        development_rules.parse_manifest(manifest)
    assert caught.value.reason is development_rules.ReasonCode.MALFORMED_IDENTIFIER
    message = caught.value.detail
    assert "rules[0].id: malformed identifier " in message
    assert f"pattern {development_rules._IDENTIFIER_RE.pattern}" in message
    assert f"max {development_rules._MAX_IDENTIFIER_LENGTH} chars" in message


def test_identifier_at_the_limit_is_accepted() -> None:
    manifest = _minimal_manifest()
    manifest["rules"][0]["id"] = "x" * development_rules._MAX_IDENTIFIER_LENGTH
    assert development_rules.parse_manifest(manifest).rules[0].id == "x" * 64
