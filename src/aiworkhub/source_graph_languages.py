"""Canonical Source Graph language registry.

The registry is intentionally dependency-free and truthful about capability:
Python has an AST extractor; PHP, C/C++/CUDA, JavaScript/TypeScript, Rust, Go,
Java, C# and Dart have conservative structural lexical extractors, and SQL has
a bounded DDL lexical extractor (tables, columns, indexes, triggers, views). Every other
registered language receives exact file-level evidence. Keeping discovery and capability in one table prevents the
historic bug where VS Code advertised a language but Source Graph silently
ignored its files.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class LanguageSpec:
    id: str
    label: str
    extensions: tuple[str, ...]
    capability: str = "file_evidence"
    # Exact, case-sensitive basenames (``CMakeLists.txt``) that belong to this
    # family whatever their suffix. A basename match wins over the suffix rule
    # (NF-2026-02527), so ``CMakeLists.txt`` is CMake while other ``.txt`` is not.
    filenames: tuple[str, ...] = ()


# Exactly 35 repository language/file families.  Families keep the dashboard
# usable (for example one C/C++ switch) while covering the extensions users
# expect from a polyglot repository, including structured JSON/XML inputs and
# the Markdown documents that carry repository contracts and roadmaps.
LANGUAGE_SPECS: tuple[LanguageSpec, ...] = (
    LanguageSpec("python", "Python", (".py", ".pyi"), "semantic_ast"),
    LanguageSpec("php", "PHP", (".php", ".phtml", ".php3", ".php4", ".php5", ".php7", ".php8"), "semantic_lexical"),
    LanguageSpec("javascript", "JavaScript", (".js", ".jsx", ".mjs", ".cjs"), "semantic_lexical"),
    LanguageSpec("typescript", "TypeScript", (".ts", ".tsx", ".mts", ".cts"), "semantic_lexical"),
    LanguageSpec("cpp", "C / C++ / CUDA / OpenCL / Metal", (".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".ipp", ".inl", ".inc", ".cu", ".cuh", ".cl", ".metal"), "semantic_lexical"),
    LanguageSpec("csharp", "C#", (".cs",), "semantic_lexical"),
    LanguageSpec("java", "Java", (".java",), "semantic_lexical"),
    LanguageSpec("kotlin", "Kotlin", (".kt", ".kts")),
    LanguageSpec("scala", "Scala", (".scala", ".sc")),
    LanguageSpec("go", "Go", (".go",), "semantic_lexical"),
    LanguageSpec("rust", "Rust", (".rs",), "semantic_lexical"),
    LanguageSpec("swift", "Swift", (".swift",)),
    LanguageSpec("objective_c", "Objective-C", (".m", ".mm")),
    LanguageSpec("ruby", "Ruby", (".rb", ".rake", ".gemspec")),
    LanguageSpec("perl", "Perl", (".pl", ".pm", ".t")),
    LanguageSpec("lua", "Lua", (".lua",)),
    LanguageSpec("r", "R", (".r", ".rmd")),
    LanguageSpec("julia", "Julia", (".jl",)),
    LanguageSpec("dart", "Dart", (".dart",), "semantic_lexical"),
    LanguageSpec("elixir", "Elixir", (".ex", ".exs")),
    LanguageSpec("erlang", "Erlang", (".erl", ".hrl")),
    LanguageSpec("haskell", "Haskell", (".hs", ".lhs")),
    LanguageSpec("clojure", "Clojure", (".clj", ".cljs", ".cljc", ".edn")),
    LanguageSpec("fsharp", "F#", (".fs", ".fsi", ".fsx")),
    LanguageSpec("visual_basic", "Visual Basic", (".vb",)),
    LanguageSpec("shell", "Shell", (".sh", ".bash", ".zsh", ".fish")),
    LanguageSpec("powershell", "PowerShell", (".ps1", ".psm1", ".psd1")),
    LanguageSpec("sql", "SQL", (".sql",), "semantic_lexical"),
    # CMake build code: ``*.cmake`` modules plus every ``CMakeLists.txt``
    # (exact basename; CMake itself only reads that spelling).
    LanguageSpec("cmake", "CMake", (".cmake",), "semantic_lexical", filenames=("CMakeLists.txt",)),
    LanguageSpec(
        "json",
        "JSON / JSON Lines",
        (".json", ".jsonc", ".json5", ".geojson", ".jsonl", ".ndjson"),
    ),
    LanguageSpec("yaml", "YAML", (".yaml", ".yml")),
    # Id stays "toml" so existing ``disabled_languages`` entries keep working;
    # the family also carries INI and systemd/udev/networkd unit text that
    # Linux projects keep core logic in (NF-2026-01019). No secret-bearing
    # suffix such as ``.env`` belongs here.
    LanguageSpec(
        "toml",
        "TOML / INI / systemd config",
        (
            ".toml",
            ".ini",
            ".cfg",
            ".conf",
            ".service",
            ".socket",
            ".timer",
            ".mount",
            ".path",
            ".target",
            ".rules",
            ".network",
            ".netdev",
            ".link",
            ".desktop",
        ),
    ),
    LanguageSpec(
        "xml",
        "XML",
        (
            ".xml",
            ".xsd",
            ".xsl",
            ".xslt",
            ".svg",
            ".vcxproj",
            ".filters",
            ".props",
            ".targets",
            ".csproj",
            ".vbproj",
            ".fsproj",
        ),
    ),
    LanguageSpec("web", "Web markup / styles", (".html", ".htm", ".css", ".scss", ".sass", ".less", ".vue", ".svelte")),
    LanguageSpec("documentation", "Markdown documentation", (".md", ".markdown", ".mdx")),
)

LANGUAGE_BY_ID: dict[str, LanguageSpec] = {spec.id: spec for spec in LANGUAGE_SPECS}
LANGUAGE_BY_EXTENSION: dict[str, str] = {
    extension: spec.id
    for spec in LANGUAGE_SPECS
    for extension in spec.extensions
}
INDEXED_EXTENSIONS: tuple[str, ...] = tuple(sorted(LANGUAGE_BY_EXTENSION))
LANGUAGE_BY_FILENAME: dict[str, str] = {
    filename: spec.id
    for spec in LANGUAGE_SPECS
    for filename in spec.filenames
}
INDEXED_FILENAMES: tuple[str, ...] = tuple(sorted(LANGUAGE_BY_FILENAME))
LANGUAGE_CAPABILITIES: dict[str, str] = {
    spec.id: spec.capability for spec in LANGUAGE_SPECS
}

if len(LANGUAGE_BY_ID) != 35:  # pragma: no cover - import-time invariant
    raise RuntimeError("source_graph_language_registry_must_have_35_families")
if len(LANGUAGE_BY_EXTENSION) != sum(len(spec.extensions) for spec in LANGUAGE_SPECS):
    raise RuntimeError("source_graph_language_extension_collision")
if len(LANGUAGE_BY_FILENAME) != sum(len(spec.filenames) for spec in LANGUAGE_SPECS):
    raise RuntimeError("source_graph_language_filename_collision")


def language_for_path(path: Path) -> str | None:
    """The family of ``path``: an exact basename match wins over the suffix."""

    by_name = LANGUAGE_BY_FILENAME.get(path.name)
    if by_name is not None:
        return by_name
    return LANGUAGE_BY_EXTENSION.get(path.suffix.lower())


def public_registry(*, disabled_languages: frozenset[str] = frozenset()) -> list[dict[str, object]]:
    from . import source_graph_semantic

    rows: list[dict[str, object]] = []
    for spec in LANGUAGE_SPECS:
        row: dict[str, object] = {
            "id": spec.id,
            "label": spec.label,
            "extensions": list(spec.extensions),
            "capability": spec.capability,
            "enabled": spec.id not in disabled_languages,
        }
        if spec.filenames:
            row["filenames"] = list(spec.filenames)
        if spec.id in source_graph_semantic.SUPPORTED_LANGUAGES:
            semantic = source_graph_semantic.parser_capability(spec.id)
            row["active_capability"] = (
                "semantic_tree_sitter" if semantic["available"] else spec.capability
            )
            row["semantic_parser"] = semantic
        else:
            row["active_capability"] = spec.capability
        rows.append(row)
    return rows


__all__ = [
    "INDEXED_EXTENSIONS",
    "INDEXED_FILENAMES",
    "LANGUAGE_BY_EXTENSION",
    "LANGUAGE_BY_FILENAME",
    "LANGUAGE_BY_ID",
    "LANGUAGE_CAPABILITIES",
    "LANGUAGE_SPECS",
    "LanguageSpec",
    "language_for_path",
    "public_registry",
]
