"""Claude Code PreToolUse guard routing raw discovery, reads and edits to AIWorkHub tools.

This module is standalone and stdlib-only on purpose: ``provider_tool_guards``
copies it byte-for-byte to ``.claude/hooks/aiworkhub_tool_guard.py`` and the
managed hook runs that copy with whatever ``python`` the session resolves, so it
can import nothing from ``aiworkhub``.

A PreToolUse hook that exits 2 blocks the tool call, so this script never does:
the only way it refuses anything is a positive rule match, for which it prints
exactly one ``permissionDecision: deny`` object and exits 0. Allow, malformed
input and any exception all mean no output and exit 0.

An R1-R7 match (a "use the AIWorkHub MCP tool instead" redirect) is denied only
when the session can use the AIWorkHub MCP tools the deny names (NF-2026-01014,
see ``aiworkhub_mcp_loaded``). When the session's readable transcript shows no
such tool the call is allowed and the hook prints only ``additionalContext``
telling the model to restart/reload the session; an unknown signal keeps the
deny. R8 denies regardless; every deny reason carries the restart hint too.

Rules, first match wins:

* R1 raw search (grep, rg, findstr, Select-String, git grep, built-in Grep) of
  indexed source. A searcher with no file operand that reads a pipe or stdin
  searches no tree; built-in Grep without ``path`` searches the call's cwd.
* R2 recursive listing (find, fd, tree, ls -R, Get-ChildItem -Recurse, dir /s,
  built-in Glob) of an indexed directory. A Glob pattern is judged below its
  ``path`` (default: cwd), so ``out/**/*.js`` is judged at ``out``. A built-in
  Grep/Glob ``path`` that names no resolvable place is denied (NF-2026-02669).
* R3 raw read (cat, head, sed, Get-Content, ...) of an indexed file.
* R4 inline python/node code that reads an indexed file or lists an indexed
  directory.
* R5 Read of an indexed file, whatever its limit or offset.
* R6 Edit of an existing repository file.
* R7 Write over an existing repository file; Write only creates new files.
* R8 Read, Edit, or Write over an existing file, of any path inside the
  repo-local scratch root ``.scratch/``; checked before R5-R7. Write that
  creates a new scratch file is allowed, as R7 allows it elsewhere. A Read of
  a real PNG/JPEG/WEBP (suffix and magic bytes) under ``.scratch/<session_id>/``
  of the calling session is also allowed, and so is a bounded Read (``limit``
  up to ``READ_LIMIT_CEILING``) of a scratch file any Source Graph policy rule
  excludes (``policy_exclusion``; Source Graph answers excluded_by_policy with
  no preview), decided on the resolved target (NF-2026-02741). A glob-excluded
  one (``.scratch/<session_id>/<dir>/...``) is readable without a limit. Edit,
  Write over an existing file, any other unbounded Read, a symlink loop and a
  Read of a non-excluded file stay denied.
* R9 kill by name pattern (pkill, killall, taskkill /IM, Stop-Process -Name, a
  by-name Get-Process piped into Stop-Process) in any shell segment: it can stop
  processes the seat did not start. Kill by pid (kill, taskkill /PID,
  Stop-Process -Id) stays allowed (NF-2026-02675). Not a redirect: denies always.

"Indexed" is Source Graph's own membership when its canonical database
(``.aiworkhub/source_graph/source_graph.sqlite``) holds a readable generation:
a path that generation lists as not indexed, or omits, is unindexed. Without
one the repository ``IndexPolicy`` (suffix, excludes, include roots) decides.
A path that resolves outside the repository root is never an R1-R7 target.

R6 and R7 leave ``.git`` and ``.aiworkhub`` alone: VCS and runtime state is not
source the semantic editor can take over.

``--stop`` is the direct-chat manager's Stop hook (NF-2026-02110). It reads the
task queue read-only and blocks the stop -- one ``{"decision": "block"}``
object, exit 0 -- while a card this session dispatched (its
``origin_thread_id`` is the hook's ``session_id``) awaits a review decision, or
is processing with no live ``manager_callback_watch`` heartbeat for the
session. It fails open: ``stop_hook_active``, a missing or foreign database and
any error all allow the stop. Before deciding, ``--stop`` runs the Claude
passive Context Graph capture (``aiworkhub.claude_stop_capture``) as a bounded
child process; that child never touches this hook's output, and its failures
are logged once per session under ``.aiworkhub/runtime/context_capture/claude``.
``--reminder`` prints the post-compaction reminder.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol
from typing import Any

REASON_MAX_CHARS = 400
REMINDER_MAX_BYTES = 1200
# Largest ``limit`` that still makes a Read of a policy-excluded scratch file a
# bounded Read (R8); a larger one is denied exactly like an unbounded Read. It is
# the built-in Read's own default page, so a limit never buys more than a page.
READ_LIMIT_CEILING = 2000
# Exact registered manager tool names the host defers; manager_bootstrap hands
# them back as one ToolSearch select line, which this hook prints with --reminder.
# Short on purpose: only everyday tools that are not always loaded (the always-loaded
# set in mcp_tool_metadata needs no select), so one line costs little to print.
MANAGER_TOOLSEARCH_SELECT_NAMES: tuple[str, ...] = (
    "aiworkhub_task_list",
    "aiworkhub_manager_recipe_run",
    "aiworkhub_manager_recipe_list",
    "aiworkhub_quality_reviewer_launch",
    "aiworkhub_task_reject_review",
)
# Source Graph's non-bypassable directory excludes; ``source_graph`` imports
# them as ``DEFAULT_EXCLUDE_DIR_NAMES``. This module owns them because it can
# import nothing from ``aiworkhub``.
EXCLUDED_DIRS = frozenset({
    ".git", "__pycache__", ".venv", "venv", "env", "node_modules",
    ".aiworkhub", ".mypy_cache", ".pytest_cache", ".tox", ".ruff_cache",
    "dist", "build", "archive", "logs", ".tmp",
    # CMake writes non-source ``.ts`` timestamp/dependency-tracking files
    # here (e.g. ``compiler_depend.ts``) -- indexing them as file-level
    # "typescript" evidence would be a false language label, not truthful
    # evidence of real JS/TS source.
    "CMakeFiles",
    # Ephemeral nested worktrees and editor/agent state, not canonical
    # source: ``.claude/worktrees/<task>`` holds full nested checkouts of
    # this same repository (their own ``tools/``, ``scripts/`` trees would
    # otherwise be indexed a second time per active worktree).
    ".claude", ".hg", ".svn", ".cache",
})
# New repository policy files start with only high-confidence generated
# measurement artifacts excluded.  JSON/XML remain enabled languages and
# ordinary configuration/data files remain indexable; owners can remove any
# of these editable globs from ``.aiworkhub/config/source_graph.json``.
# ``source_graph`` imports them as ``DEFAULT_CONFIG_EXCLUDE_GLOBS``.
DEFAULT_EXCLUDE_GLOBS: tuple[str, ...] = (
    "eval/*.json",
    "eval/**/*.json",
    "eval/*.jsonl",
    "eval/**/*.jsonl",
)
_POLICY_PARTS = (".aiworkhub", "config", "source_graph.json")
_POLICY_MAX_BYTES = 64 * 1024
_WORKTREE_MIRROR_HEAD = (".aiworkhub", "runtime", "worktrees")
_WORKTREE_ID = re.compile(r"[0-9a-f]{32}")
# Language id -> extensions, mirroring ``source_graph_languages.LANGUAGE_SPECS``
# (a test asserts equality). Source Graph indexes the extensions of every
# language the repository policy does not list in ``disabled_languages``.
LANGUAGE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "python": (".py", ".pyi"),
    "php": (".php", ".phtml", ".php3", ".php4", ".php5", ".php7", ".php8"),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "typescript": (".ts", ".tsx", ".mts", ".cts"),
    "cpp": (
        ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".ipp", ".inl", ".inc",
        ".cu", ".cuh", ".cl", ".metal",
    ),
    "csharp": (".cs",),
    "java": (".java",),
    "kotlin": (".kt", ".kts"),
    "scala": (".scala", ".sc"),
    "go": (".go",),
    "rust": (".rs",),
    "swift": (".swift",),
    "objective_c": (".m", ".mm"),
    "ruby": (".rb", ".rake", ".gemspec"),
    "perl": (".pl", ".pm", ".t"),
    "lua": (".lua",),
    "r": (".r", ".rmd"),
    "julia": (".jl",),
    "dart": (".dart",),
    "elixir": (".ex", ".exs"),
    "erlang": (".erl", ".hrl"),
    "haskell": (".hs", ".lhs"),
    "clojure": (".clj", ".cljs", ".cljc", ".edn"),
    "fsharp": (".fs", ".fsi", ".fsx"),
    "visual_basic": (".vb",),
    "shell": (".sh", ".bash", ".zsh", ".fish"),
    "powershell": (".ps1", ".psm1", ".psd1"),
    "sql": (".sql",),
    "cmake": (".cmake",),
    "json": (".json", ".jsonc", ".json5", ".geojson", ".jsonl", ".ndjson"),
    "yaml": (".yaml", ".yml"),
    "toml": (
        ".toml", ".ini", ".cfg", ".conf", ".service", ".socket", ".timer", ".mount",
        ".path", ".target", ".rules", ".network", ".netdev", ".link", ".desktop",
    ),
    "xml": (
        ".xml", ".xsd", ".xsl", ".xslt", ".svg", ".vcxproj", ".filters", ".props",
        ".targets", ".csproj", ".vbproj", ".fsproj",
    ),
    "web": (".html", ".htm", ".css", ".scss", ".sass", ".less", ".vue", ".svelte"),
    "documentation": (".md", ".markdown", ".mdx"),
}
INDEXED_SUFFIXES = frozenset(
    extension for extensions in LANGUAGE_EXTENSIONS.values() for extension in extensions
)
# Language id -> exact, case-sensitive basenames indexed whatever their suffix,
# mirroring ``LanguageSpec.filenames`` (a test asserts equality). A basename
# match wins over the suffix rule: ``CMakeLists.txt`` is indexed, ``notes.txt``
# is not (NF-2026-02527).
LANGUAGE_FILENAMES: dict[str, tuple[str, ...]] = {
    "cmake": ("CMakeLists.txt",),
}
INDEXED_FILENAMES = frozenset(
    filename for filenames in LANGUAGE_FILENAMES.values() for filename in filenames
)
_EDIT_EXEMPT_DIRS = frozenset({".git", ".aiworkhub"})
# The one repo-local scratch root: seats keep scratch in ``.scratch/<session_id>/``.
# It is gitignored and a Source Graph include root, and ``storage_retention``
# prunes aged session dirs under it (NF-2026-01928).
SCRATCH_DIR = ".scratch"
# The manager's script exists only in the AIWorkHub repository itself; a deny
# reason names it only when the guarded root carries it (NF-2026-02088).
_MANAGER_SCRIPT_PARTS = ("scripts", "manager_semantic_edit.py")
# Source Graph's canonical database (``storage_registry``: source_graph) and
# the file-row statuses that list a path without indexing it. Any other status
# is a member: an unknown status keeps the path guarded.
SOURCE_GRAPH_DB_PARTS = (".aiworkhub", "source_graph", "source_graph.sqlite")
UNINDEXED_STATUSES = ("unindexed", "declared_input_unindexed", "skipped", "excluded")
_SOURCE_GRAPH_BUSY_SECONDS = 0.25

_DENIALS_PARTS = (".aiworkhub", "runtime", "tool_guard", "denials.jsonl")
_DENIALS_ROTATE_BYTES = 4 * 1024 * 1024
# NF-2026-02903 recipe gate: an allowed Bash/PowerShell command that does a job a
# registered operator recipe covers gets an advisory hint naming the recipe and
# appends one count-only row ``{ts, class, recipe_id}`` here -- never the command.
# ``manager_recipe_tools.usage`` reads it back as ``hand_command_matches``.
RECIPE_GATE_HAND_COMMANDS_PARTS = (".aiworkhub", "runtime", "recipe_gate", "hand_commands.jsonl")
# (class, recipe_id, regex) -- first match wins. The recipe ids are
# ``manager_operator_recipes.HAND_COMMAND_RECIPES``'s; this module can import
# nothing from ``aiworkhub``, so tests/test_recipe_gate.py asserts the two agree.
# Where a shell command word starts: a line start or after ``; & | ( {`` (which
# includes PowerShell's ``&`` call operator), then NAME=value assignments,
# ``uv run`` / ``poetry run``, and an opening quote and/or a path prefix. Every
# repeat stops at a separator, quote or newline, so a scan stays linear.
_COMMAND_POSITION = (
    r"(?:^|[;&|({])[ \t]*"
    r"(?:[A-Za-z_]\w*=(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|\"'])*[ \t]+)*"
    r"(?:(?:uv|poetry)[ \t]+run[ \t]+)?"
    r"(?:\"[^\"\n]*[\\/]|'[^'\n]*[\\/]|[^\s;&|(){}=\"']*[\\/]|[\"'])?"
)
_COMMAND_WORD_END = r"(?=$|[\s;&|<>)}\"'])"
HAND_COMMAND_CLASSES: tuple[tuple[str, str, str], ...] = (
    (
        "adhoc_pytest",
        "aiworkhub.operator.repo_test_subset",
        # Bare, or as ``<python> [-flags] -m pytest`` (-W/-X take a value).
        _COMMAND_POSITION
        + r"(?:(?:python[\d.]*w?|pypy[\d.]*|py)(?:\.exe)?[\"']?"
        r"(?:[ \t]+-(?:[WX][ \t]+[^\s;&|-][^\s;&|]*|(?!m[ \t])[^\s;&|]+))*[ \t]+-m[ \t]+)?"
        r"(?:py\.test|pytest)(?:\.exe)?" + _COMMAND_WORD_END,
    ),
    (
        "attempt_validation_read",
        "aiworkhub.operator.attempt_validation",
        r"\bvalidation\.json\b",
    ),
    (
        "task_queue_read",
        "aiworkhub.operator.task_events",
        r"\btask_queue\.sqlite\b|\btask_events\b",
    ),
    (
        "process_log_tail",
        "aiworkhub.operator.request_log_tail",
        r"\.aiworkhub[\\/]+runtime[\\/]+\S*\.log\b",
    ),
    (
        "worktree_file_read",
        "aiworkhub.operator.worktree_diff",
        r"\.aiworkhub[\\/]+runtime[\\/]+worktrees[\\/]",
    ),
    (
        "process_liveness",
        "aiworkhub.operator.process_liveness",
        _COMMAND_POSITION
        + r"(?:ps|pgrep|pidof|tasklist|Get-Process|gps)(?:\.exe)?" + _COMMAND_WORD_END
        + r"|\bkill\s+-0\b|\bWin32_Process\b",
    ),
    (
        "cost_rollup",
        "aiworkhub.operator.usage_rollup",
        r"\b(?:cost_usd|total_cost(?:_usd)?|usage_rollup)\b",
    ),
)
_HAND_COMMAND_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    # IGNORECASE: PowerShell names are case-insensitive. MULTILINE: ``^`` is any line.
    (class_id, recipe_id, re.compile(pattern, re.IGNORECASE | re.MULTILINE))
    for class_id, recipe_id, pattern in HAND_COMMAND_CLASSES
)
# Only this prefix of a command is matched, so the gate costs O(1) per call.
_RECIPE_GATE_SCAN_CHARS = 64 * 1024
_STDIN_MAX_BYTES = 32 * 1024 * 1024
_COMMAND_MAX_CHARS = 1024 * 1024
_LITERALS_MAX = 256
_NESTING_MAX = 3

_SOURCE_GRAPH = "aiworkhub_manager_source_graph_query / aiworkhub_worker_source_graph_query"
_UNINDEXED = " A bounded Read is allowed when Source Graph reports the target unindexed."
_READ_INSTEAD = (
    "Use " + _SOURCE_GRAPH + ' mode="body" for a symbol or mode="file" target=<exact path>'
    ' query="START-END" for exact lines; bodygrep gives line numbers.'
)
_EDIT_INSTEAD = (
    "Use aiworkhub_worker_semantic_edit_prepare then aiworkhub_worker_semantic_edit_apply,"
    " or aiworkhub_manager_semantic_edit_apply (1 call){script}."
)
# ``{ran}`` is filled by ``_ran``: only a Bash or PowerShell refusal says that nothing
# ran, right after its first sentence (NF-2026-03330). ``{script}`` is filled by
# ``_reason``: the manager script only where it exists.
_NOTHING_RAN = " Nothing in this command ran."
_REASONS = {
    "R1": (
        "AIWorkHub tool guard R1: raw search over indexed source ({target}) is denied.{ran} Use "
        + _SOURCE_GRAPH
        + ' mode="bodygrep" query={pattern}.'
    ),
    "R2": (
        "AIWorkHub tool guard R2: recursive listing of indexed directory {target} is denied.{ran}"
        " Use " + _SOURCE_GRAPH + ' mode="slice".'
    ),
    "R3": (
        "AIWorkHub tool guard R3: raw read of indexed file {target} is denied.{ran} " + _READ_INSTEAD
    ),
    "R4": (
        "AIWorkHub tool guard R4: inline code over indexed source {target} is denied.{ran} "
        + _READ_INSTEAD
    ),
    "R5": "AIWorkHub tool guard R5: Read of indexed file {target} is denied.{ran} " + _READ_INSTEAD,
    "R6": (
        "AIWorkHub tool guard R6: raw edit of an existing repository file {target} is denied.{ran} "
        + _EDIT_INSTEAD
    ),
    "R7": (
        "AIWorkHub tool guard R7: Write over existing repository file {target} is denied.{ran}"
        " Write only creates new files. " + _EDIT_INSTEAD
    ),
    "R8": (
        "AIWorkHub tool guard R8: Read (unless excluded), Edit or overwrite of scratch file {target}"
        " is denied.{ran} Read: " + _SOURCE_GRAPH + ' mode="body"/"file"/"bodygrep".'
        " Edit: aiworkhub_worker_semantic_edit_prepare/_apply"
        " or aiworkhub_manager_semantic_edit_apply (1 call){script}."
    ),
    "R9": (
        "AIWorkHub tool guard R9: kill by name pattern ({target}) is denied.{ran}"
        " It can stop processes you did not start. Stop only the process you started, by its"
        " pid or task id: kill <pid>, taskkill /PID <pid>, Stop-Process -Id <pid>."
    ),
}
REMINDER = (
    "AIWorkHub tool guard is active for indexed source:\n"
    "- Search: aiworkhub_manager_source_graph_query or aiworkhub_worker_source_graph_query"
    ' mode="bodygrep", not grep/rg/findstr/Select-String/git grep.\n'
    '- Listing: mode="slice", not find/fd/tree/ls -R/Get-ChildItem -Recurse/dir /s.\n'
    '- Reading: mode="body" for a symbol or mode="file" query="START-END" for a line'
    " window; Read is denied; not cat/head/sed/Get-Content or"
    " python/node file reads.\n"
    # NF-2026-03227: the manager edits by MCP tool (a hosted repository has no script).
    "- Editing: aiworkhub_worker_semantic_edit_prepare then"
    " aiworkhub_worker_semantic_edit_apply (worker); manager: one call of"
    " aiworkhub_manager_semantic_edit_apply with file_path/start_line/end_line and both"
    " anchor lines; Write only creates new files.\n"
    "- Send independent lookups together in one turn.\n"
    "- A bounded Read is allowed when Source Graph reports the target unindexed."
)

_GLOB = re.compile(r"[*?\[]")
_SUFFIX = re.compile(r"\.([A-Za-z0-9]+)\Z")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_PS_ASSIGNMENT = re.compile(r"[-+*/%]?=")
_VARIABLE = re.compile(r"\$\{?(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}?", re.IGNORECASE)
_INTERPRETER = re.compile(r"python(?:\d+(?:\.\d+)*)?w?|py|pypy\d*(?:\.\d+)?|node(?:js)?")
_READ_CALL = re.compile(
    r"\bopen\(|read_text\(|read_bytes\(|readFileSync\(|readFile\(|readlines\("
)
_LIST_CALL = re.compile(r"\bos\.walk\(|glob\(|listdir\(|scandir\(|readdir(?:Sync)?\(|iterdir\(")
_LITERAL = re.compile(r"'([^'\n]*)'|\"([^\"\n]*)\"|`([^`\n]*)`")
_CMD_SWITCH = re.compile(r"(?:/[A-Za-z?](?::\S*)?)+")
_FINDSTR_OPTION = re.compile(r"[/-]([A-Za-z]+)(?::(.*))?", re.DOTALL)
_MSYS_DRIVE = re.compile(r"/(?:cygdrive/)?([A-Za-z])(?=/|\Z)(.*)", re.DOTALL)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")

_SEARCHERS = frozenset(
    {"grep", "egrep", "fgrep", "rg", "ag", "ack", "ack-grep", "findstr", "select-string", "sls"}
)
_LISTERS = frozenset({"find", "fd", "fdfind", "tree", "ls", "dir", "get-childitem", "gci"})
_READERS = frozenset(
    {
        "cat", "type", "get-content", "gc", "head", "tail", "sed", "awk", "gawk", "mawk",
        "nawk", "less", "more", "nl", "bat", "batcat",
    }
)
_DIRECTORY_CHANGERS = frozenset({"cd", "chdir", "pushd", "set-location", "sl", "push-location"})
_POSIX_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_KEYWORDS = frozenset({"!", "{", "}", "do", "then", "else", "elif", "if", "while", "until", "time"})
_WRAPPERS = {
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U"}),
    "nohup": frozenset(),
    "command": frozenset(),
    "builtin": frozenset(),
    "exec": frozenset({"-a"}),
    "nice": frozenset({"-n"}),
    "env": frozenset({"-u", "-C", "-S"}),
    "stdbuf": frozenset(),
    "timeout": frozenset({"-s", "-k"}),
    "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-s", "-E", "-a"}),
}
_GREP_LONG = frozenset(
    {
        "regexp", "file", "max-count", "after-context", "before-context", "context",
        "directories", "devices", "include", "exclude", "exclude-dir", "exclude-from",
        "label", "binary-files",
    }
)
_RG_SHORT = "ABCEMTdefgjmrt"
_RG_LONG = frozenset(
    {
        "regexp", "file", "glob", "iglob", "type", "type-not", "type-add", "type-clear",
        "max-count", "after-context", "before-context", "context", "max-columns",
        "threads", "max-depth", "max-filesize", "encoding", "replace", "color", "colors",
        "context-separator", "field-context-separator", "field-match-separator",
        "path-separator", "pre", "pre-glob", "sort", "sortr", "ignore-file",
        "dfa-size-limit", "regex-size-limit", "engine", "hyperlink-format", "generate",
    }
)
_AG_LONG = frozenset(
    {
        "after", "before", "context", "file-search-regex", "ignore", "ignore-dir",
        "max-count", "depth", "path-to-ignore", "pager", "width", "type", "match",
        "output", "ignore-file",
    }
)
_GIT_GLOBAL_VALUED = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_GIT_GREP_LONG = frozenset(
    {
        "regexp", "file", "max-depth", "threads", "max-count", "after-context",
        "before-context", "context",
    }
)
_LS_LONG = frozenset(
    {
        "ignore", "hide", "block-size", "format", "indicator-style", "quoting-style",
        "sort", "time", "time-style", "tabsize", "width",
    }
)
_FD_LONG = frozenset(
    {
        "max-depth", "min-depth", "exact-depth", "exclude", "type", "extension", "size",
        "threads", "color", "owner", "changed-within", "changed-before",
        "change-newer-than", "change-older-than", "newer", "older", "search-path",
        "base-directory", "path-separator", "max-results", "ignore-file", "format",
        "batch-size", "and",
    }
)
_TREE_LONG = frozenset(
    {"charset", "filelimit", "timefmt", "sort", "gitfile", "infofile", "hintro", "houtro"}
)
_HEAD_LONG = frozenset({"lines", "bytes", "sleep-interval", "pid", "max-unchanged-stats"})
_SED_LONG = frozenset({"expression", "file", "line-length"})
_AWK_LONG = frozenset({"field-separator", "assign", "file", "include", "load", "exec", "source"})
_NL_LONG = frozenset(
    {
        "body-numbering", "section-delimiter", "footer-numbering", "header-numbering",
        "line-increment", "join-blank-lines", "number-format", "number-separator",
        "starting-line-number", "number-width",
    }
)
_BAT_LONG = frozenset(
    {
        "language", "highlight-line", "map-syntax", "line-range", "tabs", "wrap",
        "terminal-width", "color", "italic-text", "decorations", "paging", "pager",
        "theme", "style", "file-name", "ignored-suffix", "diff-context",
        "squeeze-limit", "nonprintable-notation", "binary",
    }
)
_NODE_VALUED = frozenset(
    {
        "-r", "--require", "--import", "--loader", "--experimental-loader", "-C",
        "--conditions", "--input-type", "--env-file", "--title", "--inspect-port",
    }
)
_PWSH_VALUED = frozenset(
    {
        "executionpolicy", "ep", "ex", "exec", "windowstyle", "w", "win", "inputformat",
        "if", "inp", "outputformat", "of", "o", "out", "workingdirectory", "wd",
        "configurationname", "config", "version", "v", "settingsfile", "psconsolefile",
    }
)
_PS_COMMON = (
    "erroraction", "warningaction", "informationaction", "errorvariable",
    "warningvariable", "informationvariable", "outvariable", "outbuffer",
    "pipelinevariable",
)
_PS_ALIASES = {
    "ea": "erroraction", "wa": "warningaction", "infa": "informationaction",
    "ev": "errorvariable", "wv": "warningvariable", "iv": "informationvariable",
    "ov": "outvariable", "ob": "outbuffer", "pv": "pipelinevariable",
    "lp": "literalpath", "pspath": "literalpath",
}
_SLS_PARAMS = (
    "pattern", "path", "literalpath", "inputobject", "encoding", "context", "include",
    "exclude", "culture",
) + _PS_COMMON
_SLS_SWITCHES = (
    "simplematch", "casesensitive", "notmatch", "allmatches", "raw", "quiet", "list",
    "noemphasis",
)
_GCI_PARAMS = (
    "path", "literalpath", "filter", "include", "exclude", "depth", "attributes",
) + _PS_COMMON
_GCI_SWITCHES = (
    "recurse", "name", "force", "file", "directory", "hidden", "readonly", "system",
    "followsymlink",
)
_GCI_ALIASES = dict(
    _PS_ALIASES,
    s="recurse", ad="directory", d="directory", af="file", ah="hidden", h="hidden",
    ar="readonly",
    **{"as": "system"},
)
_GC_PARAMS = (
    "path", "literalpath", "totalcount", "head", "first", "tail", "last", "readcount",
    "encoding", "delimiter", "filter", "include", "exclude", "stream",
) + _PS_COMMON
_GC_SWITCHES = ("raw", "wait", "force", "asbytestream")


class _Segment:
    """One simple command: its argv words plus what feeds its stdin."""

    __slots__ = (
        "words", "piped", "stdin", "inputs", "redirected", "outputs", "substitutions",
        "literal", "called",
    )

    def __init__(self, piped: bool) -> None:
        self.words: list[str] = []
        self.piped = piped
        self.stdin: str | None = None
        self.inputs: list[str] = []
        # Every "< file" operand, also kept in ``inputs``: stdin, never a FILE
        # argument. "grep -r x < a < b" redirects twice; neither is a FILE.
        self.redirected: list[str] = []
        # Every "> file", ">> file" and ">| file" operand: what the command writes over.
        self.outputs: list[str] = []
        # The program text of every command substitution in this command's words.
        self.substitutions: list[str] = []
        # The first word came from a quote or here-string, not a bare command name.
        self.literal = False
        # The PowerShell call operator "&" led this command.
        self.called = False

    def text(self) -> str:
        return " ".join(self.words) + "\n" + (self.stdin or "")


def _closing_paren(text: str, open_at: int) -> int:
    depth = 0
    quote = ""
    at = open_at
    while at < len(text):
        char = text[at]
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return at
        at += 1
    return len(text)


class _Lexer:
    """Split one command line into simple-command segments.

    Not a shell: it recovers argv words, pipes, redirections, heredoc bodies and
    command substitutions well enough to classify each simple command. The
    dialect picks the quoting rules: ``bash``, ``pwsh`` or ``cmd``.
    """

    def __init__(self, text: str, dialect: str) -> None:
        self.text = text
        self.end = len(text)
        self.at = 0
        self.dialect = dialect
        self.escape = {"bash": "\\", "pwsh": "`"}.get(dialect, "^")
        self.segments: list[_Segment] = []
        self.nested: list[str] = []
        self.heredocs: list[tuple[str, bool, _Segment]] = []
        # ``(start, stop)`` text offsets of every heredoc body read, delimiter line included.
        self.heredoc_spans: list[tuple[int, int]] = []
        self.segment = _Segment(False)
        self.redirect: str | None = None
        self.chars: list[str] = []
        self.started = False
        self.quoted = False  # the word being read holds a quoted part

    def run(self) -> tuple[list[_Segment], list[str]]:
        while self.at < self.end:
            self._step()
        self._close(False)
        return self.segments, self.nested

    def _step(self) -> None:
        text, at, dialect = self.text, self.at, self.dialect
        char = text[at]
        after = text[at + 1] if at + 1 < self.end else ""
        if char == self.escape:
            if after == "\n":
                self.at = at + 2
            elif after == "\r" and text.startswith("\n", at + 2):
                self.at = at + 3
            else:
                if after:
                    self._take(after)
                self.at = at + 2
        elif char in " \t\r":
            self._flush()
            self.at = at + 1
        elif char == "\n":
            self._close(False)
            self.at = at + 1
            if self.heredocs:
                self._heredoc_bodies()
        elif char == "#" and not self.started and dialect != "cmd":
            newline = text.find("\n", at)
            self.at = self.end if newline < 0 else newline
        elif char == "'" and dialect != "cmd":
            self._single_quoted()
        elif char == '"':
            self._double_quoted()
        elif (
            char == "@"
            and dialect == "pwsh"
            and not self.started
            and after in ("'", '"')
            and self._here_string()
        ):
            pass
        elif char == "@" and dialect == "pwsh" and not self.started and after in ("(", "{"):
            self.at = at + 1
        elif char == "$" and after == "'" and dialect == "bash":
            self._ansi_c_quoted()
        elif char == "$" and after == "{" and dialect != "cmd":
            close = text.find("}", at + 2)
            close = self.end - 1 if close < 0 else close
            self._take(text[at:close + 1])
            self.at = close + 1
        elif char == "$" and after == "(" and dialect != "cmd":
            self.segment.substitutions.append(text[at + 2:_closing_paren(text, at + 1)])
            self._close(False)
            self.at = at + 2
        elif char == "`" and dialect == "bash":
            close = text.find("`", at + 1)
            close = self.end if close < 0 else close
            self.nested.append(text[at + 1:close])
            self.segment.substitutions.append(text[at + 1:close])
            self.started = True
            self.at = close + 1
        elif char == "|":
            if after == "|":
                self._close(False)
                self.at = at + 2
            else:
                self._close(True)
                self.at = at + (2 if after == "&" and dialect == "bash" else 1)
        elif char == "&":
            self._ampersand(after)
        elif char in ";()" or (char in "{}" and dialect == "pwsh"):
            self._close(False)
            self.at = at + 1
        elif char in "<>":
            self._redirection()
        else:
            self._take(char)
            self.at = at + 1

    def _take(self, value: str) -> None:
        self.chars.append(value)
        self.started = True

    def _flush(self) -> None:
        if not self.started:
            return
        word = "".join(self.chars)
        literal, self.quoted = self.quoted, False
        self.chars = []
        self.started = False
        kind, self.redirect = self.redirect, None
        if kind is None:
            if not self.segment.words:
                self.segment.literal = literal and not self.segment.called
            self.segment.words.append(word)
        elif kind == "in":
            self.segment.inputs.append(word)
            self.segment.redirected.append(word)
        elif kind == "outfile" or (kind == "dup" and not (word.isdigit() or word == "-")):
            self.segment.outputs.append(word)
        elif kind == "herestring":
            self.segment.stdin = word
        elif kind.startswith("heredoc"):
            self.heredocs.append((word, kind == "heredoc-", self.segment))

    def _close(self, piped: bool) -> None:
        self._flush()
        self.redirect = None
        segment = self.segment
        if segment.words or segment.inputs or segment.stdin is not None:
            self.segments.append(segment)
            self.segment = _Segment(piped)
        else:
            # Nothing was read since the pipe: "a |\n  grep x" and "a | (grep x)"
            # still feed the next command from that pipe.
            self.segment = _Segment(piped or segment.piped)

    def _ampersand(self, after: str) -> None:
        at = self.at
        if after == "&":
            self._close(False)
            self.at = at + 2
        elif after == ">" and self.dialect == "bash":
            self._flush()
            self.redirect = "outfile"
            self.at = at + (3 if self.text.startswith(">", at + 2) else 2)
        elif self.dialect != "bash" and not self.started and not self.segment.words:
            self.segment.called = True
            self.at = at + 1  # the call operator: "& python ..."
        else:
            self._close(False)
            self.at = at + 1

    def _heredoc_bodies(self) -> None:
        text, at = self.text, self.at
        for delimiter, strip_tabs, segment in self.heredocs:
            lines: list[str] = []
            start = min(at, self.end)
            while at < self.end:
                newline = text.find("\n", at)
                stop = self.end if newline < 0 else newline
                line = text[at:stop].rstrip("\r")
                at = stop + 1
                if strip_tabs:
                    line = line.lstrip("\t")
                if line == delimiter:
                    break
                lines.append(line)
            segment.stdin = "\n".join(lines)
            self.heredoc_spans.append((start, min(at, self.end)))
        self.heredocs = []
        self.at = min(at, self.end)

    def _single_quoted(self) -> None:
        text, at = self.text, self.at + 1
        while at < self.end:
            char = text[at]
            if char == "'":
                if self.dialect == "pwsh" and text.startswith("'", at + 1):
                    self.chars.append("'")
                    at += 2
                    continue
                at += 1
                break
            self.chars.append(char)
            at += 1
        self.started = True
        self.quoted = True
        self.at = at

    def _double_quoted(self) -> None:
        text, at, dialect = self.text, self.at + 1, self.dialect
        while at < self.end:
            char = text[at]
            after = text[at + 1] if at + 1 < self.end else ""
            if char == '"':
                if dialect == "pwsh" and after == '"':
                    self.chars.append('"')
                    at += 2
                    continue
                at += 1
                break
            if dialect == "bash" and char == "\\" and after and after in '$`"\\\n':
                if after != "\n":
                    self.chars.append(after)
                at += 2
            elif dialect == "pwsh" and char == "`" and after:
                self.chars.append(after)
                at += 2
            elif dialect != "cmd" and char == "$" and after == "(":
                close = _closing_paren(text, at + 1)
                self.nested.append(text[at + 2:close])
                self.segment.substitutions.append(text[at + 2:close])
                self.chars.append(text[at:close + 1])
                at = close + 1
            elif dialect == "bash" and char == "`":
                close = text.find("`", at + 1)
                close = self.end if close < 0 else close
                self.nested.append(text[at + 1:close])
                self.segment.substitutions.append(text[at + 1:close])
                at = close + 1
            else:
                self.chars.append(char)
                at += 1
        self.started = True
        self.quoted = True
        self.at = at

    def _here_string(self) -> bool:
        text, at = self.text, self.at
        quote = text[at + 1]
        newline = text.find("\n", at + 2)
        if newline < 0 or text[at + 2:newline].strip():
            return False
        closing = text.find("\n" + quote + "@", newline)
        stop = self.end if closing < 0 else closing
        self._take(text[newline + 1:stop].rstrip("\r"))
        self.quoted = True
        self.at = self.end if closing < 0 else closing + 3
        return True

    def _ansi_c_quoted(self) -> None:
        text, at = self.text, self.at + 2
        while at < self.end:
            char = text[at]
            if char == "\\" and at + 1 < self.end:
                self.chars.append(text[at + 1])
                at += 2
                continue
            at += 1
            if char == "'":
                break
            self.chars.append(char)
        self.started = True
        self.quoted = True
        self.at = at

    def _redirection(self) -> None:
        text, at = self.text, self.at
        word = "".join(self.chars)
        if self.started and (word.isdigit() or (self.dialect == "pwsh" and word == "*")):
            self.chars = []  # a file-descriptor prefix such as 2> or *>
            self.started = False
            self.quoted = False
        else:
            self._flush()
        if self.dialect == "pwsh" and text.startswith("<#", at):
            close = text.find("#>", at + 2)
            self.at = self.end if close < 0 else close + 2
        elif text.startswith("<<<", at):
            self.redirect, self.at = "herestring", at + 3
        elif self.dialect == "bash" and text.startswith("<<-", at):
            self.redirect, self.at = "heredoc-", at + 3
        elif self.dialect == "bash" and text.startswith("<<", at):
            self.redirect, self.at = "heredoc", at + 2
        elif text.startswith(("<(", ">("), at):
            if text[at] == "<":
                # "rg foo <(git show X:p)" reads a pipe, not the tree: "-" is that stream.
                self.segment.inputs.append("-")
            self.at = at + 1  # process substitution: "(" opens its own segment
        elif text[at] == "<":
            self.redirect = "out" if text.startswith("<&", at) else "in"
            self.at = at + (2 if text.startswith(("<&", "<>"), at) else 1)
        else:
            stop = at + 1
            if stop < self.end and text[stop] in ">|":
                stop += 1
            # ">&1" duplicates a descriptor; any other ">" names a file it writes.
            duplicate = stop < self.end and text[stop] == "&"
            if duplicate:
                stop += 1
            self.redirect, self.at = ("dup" if duplicate else "outfile"), stop


def _expand(text: str) -> str:
    return _VARIABLE.sub(lambda match: os.environ.get(match.group(1), match.group(0)), text)


def _git_ignored(path: Path, root: Path) -> bool:
    try:
        # Only the guarded root's own repo answers; without the ceiling git walks above a non-repo root.
        result = subprocess.run(
            ["git", "-C", str(path.parent), "check-ignore", "-q", "--", path.name],
            capture_output=True,
            timeout=10,  # 2 s denied an ignored folder on a loaded host
            env={**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)},
        )
        return result.returncode == 0
    except Exception:
        return False


class IndexPolicy:
    """The Source Graph policy fields that decide whether a path is indexed."""

    __slots__ = (
        "exclude_dirs", "exclude_globs", "include_roots", "indexed_extensions", "indexed_filenames",
        "disabled_languages",
    )

    def __init__(
        self,
        exclude_dirs: frozenset[str],
        exclude_globs: tuple[str, ...],
        include_roots: tuple[str, ...],
        indexed_extensions: frozenset[str],
        indexed_filenames: frozenset[str] = frozenset(),
        disabled_languages: frozenset[str] = frozenset(),
    ) -> None:
        self.exclude_dirs = exclude_dirs
        self.exclude_globs = exclude_globs
        self.include_roots = include_roots
        self.indexed_extensions = indexed_extensions
        # Exact basenames indexed whatever their suffix; empty admits none.
        self.indexed_filenames = indexed_filenames
        # Only names the rule in ``policy_exclusion``; admission uses the sets above.
        self.disabled_languages = disabled_languages


class ExclusionPolicy(Protocol):
    """What ``policy_exclusion`` reads: ``IndexPolicy`` or Source Graph's policy."""

    @property
    def exclude_dirs(self) -> frozenset[str]: ...
    @property
    def exclude_globs(self) -> tuple[str, ...]: ...
    @property
    def disabled_languages(self) -> frozenset[str]: ...
    @property
    def indexed_extensions(self) -> frozenset[str]: ...
    @property
    def indexed_filenames(self) -> frozenset[str]: ...


def glob_ignored(relative_path: str, patterns: tuple[str, ...], *, is_dir: bool = False) -> bool:
    relative_path = relative_path.strip("/")
    for pattern in patterns:
        normalized = pattern.strip().strip("/")
        if not normalized:
            continue
        if fnmatch.fnmatchcase(relative_path, normalized):
            return True
        # ``foo/**`` must prune ``foo`` before os.walk descends into it.
        if is_dir and normalized.endswith("/**"):
            base = normalized[:-3].rstrip("/")
            if relative_path == base or relative_path.startswith(f"{base}/"):
                return True
    return False


def under_include_root(rel: str, roots: tuple[str, ...]) -> bool:
    """Component-wise prefix test: ``vendor/lib`` does not match ``vendor/library``."""
    return any(rel == root or rel.startswith(root + "/") for root in roots)


def index_admits(policy: IndexPolicy, rel: str, *, is_dir: bool, ignored: bool) -> bool:
    """The one indexed-path predicate Source Graph and this guard share.

    ``rel`` is repository-relative POSIX. Only its last component and the whole
    path are judged, so the caller admits every ancestor first: ``os.walk``
    pruning does that for ``source_graph.iter_source_files``. ``ignored`` says
    git ignores ``rel`` or an ancestor; an include root re-admits it, and a
    directory above an include root stays open so the walk can reach it.
    """

    name = rel.rpartition("/")[2]
    if is_dir:
        if name in policy.exclude_dirs or name.endswith(".egg-info"):
            return False
        if glob_ignored(rel, policy.exclude_globs, is_dir=True):
            return False
    else:
        # An exact indexed basename (``CMakeLists.txt``) wins over its suffix;
        # globs, excluded ancestors and gitignore below still apply to it.
        if name not in policy.indexed_filenames:
            # ``PurePath.suffix``, without building a path per walked file.
            dot = name.rfind(".")
            suffix = name[dot:] if 0 < dot < len(name) - 1 else ""
            if suffix.lower() not in policy.indexed_extensions:
                return False
        if glob_ignored(rel, policy.exclude_globs):
            return False
    if not ignored or under_include_root(rel, policy.include_roots):
        return True
    return is_dir and any(root.startswith(rel + "/") for root in policy.include_roots)


def is_nested_linked_worktree_dir(repo_root: Path, directory: Path) -> bool:
    """True when ``directory`` is a linked git worktree below ``repo_root``.

    A linked worktree checkout carries a ``.git`` FILE whose ``gitdir:`` line
    points at ``<main>/.git/worktrees/<name>``: only that shape is refused, so
    the repository root itself, a submodule whose gitdir lives under
    ``.git/modules/`` and a repository merely stored inside a folder named
    ``worktrees`` all stay indexed. A malformed or unreadable ``.git`` file
    never raises.
    """
    try:
        if directory == repo_root:
            return False
        directory.relative_to(repo_root)
    except ValueError:
        return False
    git_link = directory / ".git"
    try:
        if not git_link.is_file():
            return False
        text = git_link.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("gitdir:"):
            continue
        target = stripped[len("gitdir:") :].strip()
        segments = Path(target).parts
        if len(segments) >= 2 and segments[-2] == "worktrees":
            return True
    return False


def policy_exclusion(policy: ExclusionPolicy, relative: str, root: Path) -> tuple[str, str] | None:
    """``(rule_kind, rule)`` of the first discovery rule rejecting ``relative``, else None.

    The one exclusion decision: Source Graph answers ``excluded_by_policy``
    from it and this guard opens the bounded Read that answer sanctions.
    """

    name = relative.rpartition("/")[2]
    suffix = Path(relative).suffix.casefold()
    # An exact indexed basename (``CMakeLists.txt``) wins over its suffix; the
    # directory and glob rules below still apply to it.
    if name not in policy.indexed_filenames and suffix not in policy.indexed_extensions:
        for language in sorted(policy.disabled_languages):
            filenames = LANGUAGE_FILENAMES.get(language, ())
            if name in filenames or suffix in LANGUAGE_EXTENSIONS.get(language, ()):
                return ("language", language)
        return ("suffix", suffix or "<none>")
    parts = relative.split("/")
    for depth, name in enumerate(parts[:-1]):
        if name in policy.exclude_dirs or name.endswith(".egg-info"):
            return ("directory", name)
        if is_nested_linked_worktree_dir(root, root.joinpath(*parts[: depth + 1])):
            return ("directory", "nested_linked_worktree")
        prefix = "/".join(parts[: depth + 1])
        for pattern in policy.exclude_globs:
            if glob_ignored(prefix, (pattern,), is_dir=True):
                return ("glob", pattern)
    for pattern in policy.exclude_globs:
        if glob_ignored(relative, (pattern,)):
            return ("glob", pattern)
    return None


def load_index_policy(root: Path) -> IndexPolicy:
    """Read Source Graph's repository policy file for the guard.

    ``source_graph.load_ignore_policy`` validates the same file and refuses a
    malformed one, indexing nothing. The guard never refuses, so an absent or
    malformed file leaves the default policy guarded.
    """

    default = IndexPolicy(EXCLUDED_DIRS, DEFAULT_EXCLUDE_GLOBS, (), INDEXED_SUFFIXES, INDEXED_FILENAMES)
    try:
        path = root.joinpath(*_POLICY_PARTS)
        if not path.is_file() or path.stat().st_size > _POLICY_MAX_BYTES:
            return default
        payload = json.loads(path.read_text(encoding="utf-8"))
        fields = [
            payload.get(key, [])
            for key in ("exclude_dirs", "exclude_globs", "include_roots", "disabled_languages")
        ]
    except (OSError, ValueError, AttributeError):
        return default
    if not all(
        isinstance(field, list) and all(isinstance(item, str) and item.strip() for item in field)
        for field in fields
    ):
        return default
    dirs, globs, roots, disabled = ([item.strip().replace("\\", "/") for item in field] for field in fields)
    if not set(disabled) <= LANGUAGE_EXTENSIONS.keys():
        return default
    return IndexPolicy(
        EXCLUDED_DIRS | frozenset(dirs),
        tuple(dict.fromkeys(globs)),
        tuple(dict.fromkeys(item.rstrip("/") for item in roots)),
        frozenset(
            extension
            for language, extensions in LANGUAGE_EXTENSIONS.items()
            if language not in disabled
            for extension in extensions
        ),
        # A disabled language drops its basenames exactly like its suffixes.
        frozenset(
            filename
            for language, filenames in LANGUAGE_FILENAMES.items()
            if language not in disabled
            for filename in filenames
        ),
        frozenset(disabled),
    )


def _like_prefix(rel: str) -> str:
    """A LIKE pattern matching every path below directory ``rel``."""
    escaped = rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "/%"


def _connect_readonly_db(path: Path, timeout: float) -> sqlite3.Connection:
    """Open ``path`` read-only through an SQLite ``mode=ro`` URI.

    The one SQLite open in this hook: Source Graph membership and the Stop
    guard's task-queue read share it, so neither can write or create a file.
    """
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


class SourceGraphMembership:
    """Source Graph's own answer to "is this path indexed?", read-only.

    ``member`` returns True when the current generation indexes the path (a
    directory: anything below it), False when that generation lists it as not
    indexed or omits it, and None when no generation is readable: a missing,
    locked or malformed database, or one whose build never finished. None
    leaves the verdict to ``IndexPolicy``. The connection is opened lazily,
    once per evaluation, and ``close`` releases it.
    """

    __slots__ = ("path", "_conn", "_opened")

    def __init__(self, root: Path) -> None:
        self.path = root.joinpath(*SOURCE_GRAPH_DB_PARTS)
        self._conn: sqlite3.Connection | None = None
        self._opened = False

    def _connection(self) -> sqlite3.Connection | None:
        if self._opened:
            return self._conn
        self._opened = True
        try:
            if not self.path.is_file():
                return None
            conn = _connect_readonly_db(self.path, _SOURCE_GRAPH_BUSY_SECONDS)
        except (sqlite3.Error, OSError, ValueError):
            return None
        try:
            # A generation exists once a build has published ``meta.last_build``.
            if conn.execute("SELECT 1 FROM meta WHERE key = 'last_build'").fetchone() is None:
                conn.close()
                return None
        except sqlite3.Error:
            conn.close()
            return None
        self._conn = conn
        return conn

    def member(self, rel: str, is_dir: bool) -> bool | None:
        conn = self._connection()
        if conn is None:
            return None
        statuses = ",".join("?" * len(UNINDEXED_STATUSES))
        indexed = f" AND status NOT IN ({statuses}) LIMIT 1"
        if not is_dir:
            exact = ("SELECT 1 FROM files WHERE file_path = ?" + indexed, (rel,))
            # A case-insensitive file system hands over the caller's spelling.
            folded = ("SELECT 1 FROM files WHERE file_path = ? COLLATE NOCASE" + indexed, (rel,))
        elif rel == ".":
            exact = folded = ("SELECT 1 FROM files WHERE 1" + indexed, ())
        else:
            exact = (
                "SELECT 1 FROM files WHERE file_path >= ? AND file_path < ?" + indexed,
                (rel + "/", rel + "0"),  # "0" is the code point after "/"
            )
            folded = (
                "SELECT 1 FROM files WHERE file_path LIKE ? ESCAPE '\\'" + indexed,
                (_like_prefix(rel),),
            )
        try:
            for sql, params in (exact, folded):
                if conn.execute(sql, (*params, *UNINDEXED_STATUSES)).fetchone() is not None:
                    return True
        except sqlite3.Error:
            return None
        return False

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()


def _worktree_mirror(parts: tuple[str, ...]) -> tuple[tuple[str, ...], str] | None:
    """HEAD + 32 lowercase hex + ``worktree`` + rest, else None.

    ``rest`` is classified like the canonical path. The worktree path is taken
    from these parts so a deny reason never reads a shared cell.
    """
    head = _WORKTREE_MIRROR_HEAD
    if (
        len(parts) < len(head) + 2
        or parts[: len(head)] != head
        or parts[len(head) + 1] != "worktree"
        or _WORKTREE_ID.fullmatch(parts[len(head)]) is None
    ):
        return None
    return parts[len(head) + 2 :], "/".join(parts[: len(head) + 2])


class _Context:
    """Resolve operands against the repository root and the current directory."""

    def __init__(
        self,
        root: Path,
        cwd: Path | None,
        dialect: str,
        policy: IndexPolicy,
        membership: SourceGraphMembership | None = None,
    ) -> None:
        self.root = root
        self.cwd = cwd
        self.dialect = dialect
        self.policy = policy
        # Callers that omit it still consult Source Graph's own membership for
        # ``root``; its connection opens lazily, only when a verdict needs it.
        self.membership = SourceGraphMembership(root) if membership is None else membership

    def fork(self, dialect: str | None = None) -> _Context:
        return _Context(self.root, self.cwd, dialect or self.dialect, self.policy, self.membership)

    def moved(self, operand: str) -> _Context:
        scope = self.fork()
        # An unresolvable base keeps the retained cwd (fail closed).
        scope.cwd = self.path(operand) or self.cwd
        return scope

    def _text(self, operand: str) -> str:
        text = _expand(operand.strip())
        if os.sep == "\\" or self.dialect != "bash":
            text = text.replace("\\", "/")
        if os.sep == "\\" and self.dialect == "bash":
            match = _MSYS_DRIVE.fullmatch(text)
            if match is not None:
                text = match.group(1).upper() + ":" + (match.group(2) or "/")
        return text

    def path(self, operand: str, base: Path | None = None) -> Path | None:
        text = self._text(operand)
        # An unresolved leading variable or substitution names an unknown place.
        if not text or "\x00" in text or text.startswith("$"):
            return None
        if text == "~" or text.startswith("~/"):
            text = os.path.expanduser(text)
        candidate = Path(text)
        if not candidate.is_absolute():
            anchor = base if base is not None else self.cwd
            if anchor is None:
                return None
            candidate = anchor / candidate
        try:
            return Path(os.path.realpath(candidate))
        except (OSError, ValueError):
            return None

    def inside(self, path: Path | None) -> tuple[str, ...] | None:
        if path is None:
            return None
        try:
            return path.relative_to(self.root).parts
        except ValueError:
            return None

    def indexed_rel(self, path: Path | None, is_dir: bool = True) -> str | None:
        parts = self.inside(path)
        if path is None or parts is None:
            return None
        mirror = _worktree_mirror(parts)
        classified = mirror[0] if mirror is not None else parts
        if classified:
            policy = self.policy
            for depth in range(1, len(classified)):
                if not index_admits(policy, "/".join(classified[:depth]), is_dir=True, ignored=False):
                    return None
            rel = "/".join(classified)
            if not index_admits(policy, rel, is_dir=is_dir, ignored=False):
                return None
            # Source Graph's own generation outranks the policy: a declared but
            # not (yet) indexed path is unindexed, and a member needs no git.
            member = self.membership.member(rel, is_dir)
            if member is False:
                return None
            # git is asked only when its answer can change the verdict; it
            # reports a path below an ignored directory as ignored too.
            if (
                member is None
                and not index_admits(policy, rel, is_dir=is_dir, ignored=True)
                and _git_ignored(path, self.root)
            ):
                return None
        elif not is_dir or self.membership.member(".", True) is False:
            return None
        # Keep the denied path so the reason derives this worktree, not a cell.
        return "/".join(parts) or "."

    def indexed_file(self, operand: str, glob: bool = True) -> str | None:
        if glob and _GLOB.search(operand):
            return self.indexed_glob(operand)
        return self.indexed_rel(self.path(operand), is_dir=False)

    def indexed_dir(self, operand: str) -> str | None:
        if _GLOB.search(operand):
            return self.indexed_glob(operand)
        path = self.path(operand)
        if path is None or not path.is_dir():
            return None
        return self.indexed_rel(path)

    def indexed(self, operand: str) -> str | None:
        return self.indexed_file(operand) or self.indexed_dir(operand)

    def glob_split(self, operand: str) -> tuple[Path | None, list[str]]:
        """The resolved literal (glob-free) leading place of ``operand``, and its glob tail."""
        text = self._text(operand)
        parts = text.split("/")
        first = next((at for at, part in enumerate(parts) if _GLOB.search(part)), len(parts) - 1)
        base = self.path("/".join(parts[:first]) or ("/" if text.startswith("/") else "."))
        return base, parts[first:]

    def indexed_glob(self, operand: str) -> str | None:
        base, tail = self.glob_split(operand)
        rel = self.indexed_rel(base)
        excluded = self.policy.exclude_dirs
        if base is None or rel is None or any(part in excluded for part in tail):
            return None
        # An exact indexed basename (``*/CMakeLists.txt``) wins over its suffix,
        # exactly as in ``index_admits``.
        suffix = None if tail[-1] in self.policy.indexed_filenames else _SUFFIX.search(tail[-1])
        if suffix is not None:
            if "." + suffix.group(1).lower() not in self.policy.indexed_extensions:
                return None
        elif not base.is_dir():
            return None
        shown = "/".join(tail)
        return shown if rel == "." else rel + "/" + shown

    def editable(self, path: Path | None) -> str | None:
        parts = self.inside(path)
        if not parts or any(part.lower() in _EDIT_EXEMPT_DIRS for part in parts):
            return None
        return "/".join(parts) if path is not None and path.is_file() else None

    def scratch(self, path: Path | None) -> str | None:
        """The repository-relative path when ``path`` lies in ``SCRATCH_DIR``, existing or not."""
        parts = self.inside(path)
        if not parts or parts[0].lower() != SCRATCH_DIR:
            return None
        return "/".join(parts)

    def change_directory(self, args: list[str]) -> None:
        target = None
        at = 0
        while at < len(args):
            arg = args[at]
            at += 1
            if arg.lower() in ("-path", "-literalpath", "-lp") and at < len(args):
                target = args[at]
                at += 1
            elif arg.lower() != "/d" and not (arg.startswith("-") and len(arg) > 1):
                target = arg
        if target is None and self.dialect == "bash":
            target = "~"
        if target is None or target == "-":
            return
        # An unresolvable target ("$TMPDIR/x" with TMPDIR unset) is an unknown
        # place, not an outside one: every rule keeps the retained cwd.
        self.cwd = self.path(target) or self.cwd


def _gnu(
    args: list[str], short_values: str = "", long_values: frozenset[str] = frozenset()
) -> tuple[set[str], list[tuple[str, str]], list[str]]:
    """Split GNU-style argv into (flags seen, (option, value) pairs, operands)."""

    flags: set[str] = set()
    values: list[tuple[str, str]] = []
    operands: list[str] = []
    at = 0
    while at < len(args):
        arg = args[at]
        at += 1
        if arg == "--":
            operands.extend(args[at:])
            break
        if arg.startswith("--"):
            name, equals, value = arg[2:].partition("=")
            flags.add("--" + name)
            if equals:
                values.append(("--" + name, value))
            elif name in long_values and at < len(args):
                values.append(("--" + name, args[at]))
                at += 1
            continue
        if len(arg) < 2 or arg[0] != "-":
            operands.append(arg)
            continue
        for position in range(1, len(arg)):
            flags.add("-" + arg[position])
            if arg[position] in short_values:
                if position + 1 < len(arg):
                    values.append(("-" + arg[position], arg[position + 1:]))
                elif at < len(args):
                    values.append(("-" + arg[position], args[at]))
                    at += 1
                break
    return flags, values, operands


def _ps_bind(
    args: list[str], params: tuple[str, ...], switches: tuple[str, ...], aliases: dict[str, str]
) -> tuple[dict[str, list[str]], list[str]]:
    """Bind PowerShell ``-Name value`` arguments; a name matches by prefix."""

    named: dict[str, list[str]] = {}
    positionals: list[str] = []
    names = params + switches
    at = 0
    while at < len(args):
        arg = args[at]
        at += 1
        if len(arg) < 2 or arg[0] != "-" or not (arg[1].isalpha() or arg[1] == "_"):
            positionals.append(arg)
            continue
        raw, colon, value = arg[1:].partition(":")
        key = raw.lower()
        if key in aliases:
            key = aliases[key]
        elif key not in names:
            key = next((name for name in names if name.startswith(key)), key)
        if key in params and not colon:
            value = args[at] if at < len(args) else ""
            at += 1
        named.setdefault(key, []).append(value)
    return named, positionals


def _split_list(values: list[str]) -> list[str]:
    return [part for value in values for part in value.split(",") if part]


def _command_name(word: str) -> str:
    match = _VARIABLE.fullmatch(word)
    if match is not None:
        variable = match.group(1)
        if os.environ.get(variable):
            word = os.environ[variable]
        elif "PYTHON" in variable.upper():
            word = "python"
        elif "NODE" in variable.upper():
            word = "node"
    name = re.split(r"[\\/]", word.strip())[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def _command_words(words: list[str], dialect: str) -> list[str]:
    """Drop keywords, assignments and wrapper commands (sudo, env, xargs, ...)."""

    at = 0
    while at < len(words):
        word = words[at]
        if word.lower() in _KEYWORDS or (dialect == "bash" and _ASSIGNMENT.match(word)):
            at += 1
            continue
        if dialect == "pwsh" and word.startswith("$"):
            if at + 1 < len(words) and _PS_ASSIGNMENT.fullmatch(words[at + 1]):
                at += 2
                continue
            _, equals, rest = word.partition("=")
            if equals and rest:
                return [rest] + words[at + 1:]
            return words[at:]
        name = _command_name(word)
        if name not in _WRAPPERS:
            return words[at:]
        at += 1
        while at < len(words) and words[at].startswith("-") and words[at] != "-":
            option = words[at]
            at += 1
            if option == "--":
                break
            if option in _WRAPPERS[name]:
                at += 1
        if name == "timeout":
            at += 1
    return []


# GNU grep searches recursively only on request, and then never reads stdin.
_GREPS = frozenset({"grep", "egrep", "fgrep"})


def _search_terms(name: str, args: list[str]) -> tuple[str, list[str], bool] | None:
    """``(pattern, operands, recursive)`` of a search command, or None if it searches nothing."""

    if name == "findstr":
        return _findstr_terms(args)
    if name in ("select-string", "sls"):
        named, positionals = _ps_bind(args, _SLS_PARAMS, _SLS_SWITCHES, _PS_ALIASES)
        patterns = named.get("pattern", [])
        if not patterns:
            if not positionals:
                return None
            patterns = [positionals.pop(0)]
        paths = named.get("path", []) + named.get("literalpath", []) + positionals
        return patterns[0], _split_list(paths), False
    if name == "rg":
        flags, values, operands = _gnu(args, _RG_SHORT, _RG_LONG)
        named_patterns: tuple[str, ...] = ("-e", "--regexp")
    elif name in ("ag", "ack", "ack-grep"):
        flags, values, operands = _gnu(args, "ABCGgmpW", _AG_LONG)
        named_patterns = ("--match",)
    else:
        flags, values, operands = _gnu(args, "ABCDdefm", _GREP_LONG)
        named_patterns = ("-e", "--regexp")
    patterns = [value for option, value in values if option in named_patterns]
    if not patterns and not any(option in ("-f", "--file") for option, _ in values):
        if not operands:
            return None
        patterns.append(operands.pop(0))
    recursive = True
    if name in _GREPS:
        recursive = bool(flags & {"-r", "-R", "--recursive", "--dereference-recursive"}) or any(
            option in ("-d", "--directories") and value == "recurse" for option, value in values
        )
    return (patterns[0] if patterns else ""), operands, recursive


def _findstr_terms(args: list[str]) -> tuple[str, list[str], bool] | None:
    patterns: list[str] = []
    operands: list[str] = []
    directories: list[str] = []
    recursive = from_option = False
    for arg in args:
        match = _FINDSTR_OPTION.fullmatch(arg)
        if match is None:
            operands.append(arg)
            continue
        letters, value = match.group(1).lower(), match.group(2)
        head = letters if value is None else letters[:-1]
        if letters != "offline" and "s" in head:
            recursive = True
        if value is None:
            continue
        if letters.endswith("c"):
            patterns.append(value)
            from_option = True
        elif letters.endswith("g"):
            from_option = True
        elif letters.endswith("d"):
            directories.extend(part for part in value.split(";") if part)
    if not from_option:
        if not operands:
            return None
        patterns.append(operands.pop(0))
    return (patterns[0] if patterns else ""), operands + directories, recursive


def _search_verdict(
    ctx: _Context, segment: _Segment, name: str, terms: tuple[str, list[str], bool]
) -> tuple[str, str, str] | None:
    pattern, operands, recursive = terms
    explicit = [operand for operand in operands + segment.inputs if operand]
    for operand in explicit:
        target = ctx.indexed(operand) if operand != "-" else None
        if target:
            return ("R1", target, pattern)
    files = list(explicit)
    for redirected in segment.redirected:
        if redirected in files:
            files.remove(redirected)  # "< file" feeds stdin; it is no FILE operand
    if files or not recursive:
        return None
    # A pipe consumer with no file operand searches its stdin, not the tree;
    # a recursive grep with no FILE ignores stdin and searches the directory.
    stdin = segment.piped or segment.stdin is not None or bool(segment.redirected)
    if stdin and name not in _GREPS:
        return None
    target = ctx.indexed_rel(ctx.cwd)
    return ("R1", target, pattern) if target else None


def _git_verdict(ctx: _Context, args: list[str]) -> tuple[str, str, str] | None:
    where = ctx.cwd
    at = 0
    while at < len(args) and args[at].startswith("-"):
        option = args[at]
        at += 1
        if option in _GIT_GLOBAL_VALUED and at < len(args):
            if option == "-C":
                where = ctx.path(args[at], where) or where
            at += 1
    if at >= len(args) or args[at] != "grep":
        return None
    inside = ctx.inside(where)
    if inside is None:
        return None
    rest = args[at + 1:]
    separator = rest.index("--") if "--" in rest else len(rest)
    _, values, operands = _gnu(rest[:separator], "ABCefm", _GIT_GREP_LONG)
    patterns = [value for option, value in values if option in ("-e", "--regexp")]
    pattern = patterns[0] if patterns else (operands[0] if operands else "")
    # Pathspecs after "--" name what is searched; a magic one (":(exclude)...", ":!...")
    # or none at all keeps the search of the current folder.
    specs = [spec for spec in rest[separator + 1:] if spec]
    if specs and not any(spec.startswith(":") for spec in specs):
        scope = ctx.fork()
        scope.cwd = where
        for spec in specs:
            target = scope.indexed(spec)
            if target:
                return ("R1", target, pattern)
        return None
    return ("R1", "/".join(inside) or ".", pattern)


def _listing_verdict(ctx: _Context, targets: list[str]) -> tuple[str, str, str] | None:
    for target in targets or ["."]:
        rel = ctx.indexed_dir(target)
        if rel:
            return ("R2", rel, "")
    return None


def _listing_command(ctx: _Context, name: str, args: list[str]) -> tuple[str, str, str] | None:
    if name in ("get-childitem", "gci") or (ctx.dialect == "pwsh" and name in ("ls", "dir")):
        named, positionals = _ps_bind(args, _GCI_PARAMS, _GCI_SWITCHES, _GCI_ALIASES)
        if "recurse" not in named and "depth" not in named:
            return None
        paths = named.get("path", []) + named.get("literalpath", []) + positionals[:1]
        return _listing_verdict(ctx, _split_list(paths))
    if name == "find":
        at = 0
        while at < len(args) and (args[at] in ("-H", "-L", "-P") or args[at].startswith("-O")):
            at += 1
        if at < len(args) and args[at] == "-D":
            at += 2
        starts: list[str] = []
        for arg in args[at:]:
            if arg.startswith("-") or arg in ("!", "(", ")", ","):
                break
            starts.append(arg)
        depths = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-maxdepth"]
        if depths and all(_one_level(depth) for depth in depths):
            return None  # one folder level, listed like ls
        return _listing_verdict(ctx, starts)
    if name in ("fd", "fdfind"):
        stop = next(
            (at for at, arg in enumerate(args) if arg in ("-x", "-X", "--exec", "--exec-batch")),
            len(args),
        )
        _, values, operands = _gnu(args[:stop], "dEteSjco", _FD_LONG)
        depths = [value for option, value in values if option in ("--max-depth", "-d")]
        if depths and all(_one_level(depth) for depth in depths):
            return None  # one folder level, listed like ls
        base = next((value for option, value in values if option == "--base-directory"), None)
        scope = ctx if base is None else ctx.moved(base)
        searched = [value for option, value in values if option == "--search-path"]
        return _listing_verdict(scope, operands[1:] + searched)
    if name == "tree":
        kept = [arg for arg in args if not _CMD_SWITCH.fullmatch(arg)]
        _, values, operands = _gnu(kept, "LPIoHT", _TREE_LONG)
        depths = [value for option, value in values if option == "-L"]
        if depths and all(_one_level(depth) for depth in depths):
            return None  # one folder level, listed like ls
        return _listing_verdict(ctx, operands)
    switches = [arg for arg in args if _CMD_SWITCH.fullmatch(arg)] if name == "dir" else []
    flags, _, operands = _gnu([arg for arg in args if arg not in switches], "ITw", _LS_LONG)
    recursive = "-R" in flags or "--recursive" in flags or any(
        letter in "sS" for arg in switches for letter in re.findall(r"/([A-Za-z])", arg)
    )
    return _listing_verdict(ctx, operands) if recursive else None


def _read_verdict(
    ctx: _Context, segment: _Segment, files: list[str], rule: str
) -> tuple[str, str, str] | None:
    for operand in files:
        target = ctx.indexed_file(operand) if operand and operand != "-" else None
        if target:
            return (rule, target, "")
    for operand in segment.inputs:
        target = ctx.indexed(operand) if operand and operand != "-" else None
        if target:
            return (rule, target, "")
    return None


def _reader_command(
    ctx: _Context, segment: _Segment, name: str, args: list[str]
) -> tuple[str, str, str] | None:
    rule = "R3"
    if name in ("get-content", "gc") or (ctx.dialect == "pwsh" and name in ("cat", "type")):
        named, positionals = _ps_bind(args, _GC_PARAMS, _GC_SWITCHES, _PS_ALIASES)
        files = _split_list(named.get("path", []) + named.get("literalpath", []) + positionals)
    elif name == "type":
        files = [arg for arg in args if not arg.startswith(("-", "/"))]
    elif name == "cat":
        files = _gnu(args)[2]
    elif name in ("head", "tail"):
        files = [arg for arg in _gnu(args, "ncs", _HEAD_LONG)[2] if not re.fullmatch(r"\+\d+", arg)]
    elif name == "sed":
        flags, values, files = _gnu(args, "efl", _SED_LONG)
        if not any(option in ("-e", "--expression", "-f", "--file") for option, _ in values):
            files = files[1:]
        if "-i" in flags or "--in-place" in flags:
            rule = "R6"  # an in-place sed is an edit: point at the semantic editor
    elif name in ("awk", "gawk", "mawk", "nawk"):
        _, values, files = _gnu(args, "EFfilv", _AWK_LONG)
        if not any(option in ("-f", "--file", "-E", "--exec") for option, _ in values):
            files = files[1:]
        files = [arg for arg in files if not _ASSIGNMENT.match(arg)]
    elif name in ("less", "more"):
        files = _gnu([arg for arg in args if not arg.startswith("+")], "bhjkoOpPtTxyz#")[2]
    elif name == "nl":
        files = _gnu(args, "bdfhilnsvw", _NL_LONG)[2]
    else:
        files = _gnu(args, "lHmr", _BAT_LONG)[2]
    return _read_verdict(ctx, segment, files, rule)


def _python_program(args: list[str]) -> str | None:
    """The inline program of a python argv: "" means stdin, None means a file or module."""

    at = 0
    while at < len(args):
        arg = args[at]
        at += 1
        if arg == "-":
            return ""
        if arg.startswith("--"):
            if arg == "--check-hash-based-pycs":
                at += 1
            continue
        if not arg.startswith("-") or len(arg) < 2:
            return None
        for position in range(1, len(arg)):
            letter = arg[position]
            if letter == "c":
                if position + 1 < len(arg):
                    return arg[position + 1:]
                return args[at] if at < len(args) else None
            if letter == "m":
                return None
            if letter in "WX":
                if position == len(arg) - 1:
                    at += 1
                break
    return ""


def _node_program(args: list[str]) -> str | None:
    at = 0
    while at < len(args):
        arg = args[at]
        at += 1
        if arg in ("-e", "--eval", "-p", "--print", "-pe"):
            return args[at] if at < len(args) else None
        if arg.startswith(("--eval=", "--print=")):
            return arg.partition("=")[2]
        if arg == "-":
            return ""
        if arg in _NODE_VALUED:
            at += 1
        elif not arg.startswith("-"):
            return None
    return ""


def _program_verdict(ctx: _Context, program: str) -> tuple[str, str, str] | None:
    reads = _READ_CALL.search(program) is not None
    lists = _LIST_CALL.search(program) is not None
    globs = "glob(" in program
    if not (reads or lists):
        return None
    seen: set[str] = set()
    for match in _LITERAL.finditer(program):
        literal = match.group(1) or match.group(2) or match.group(3) or ""
        if (
            not literal
            or literal in seen
            or len(literal) > 512
            or "://" in literal
            or any(char.isspace() for char in literal)
        ):
            continue
        seen.add(literal)
        if len(seen) > _LITERALS_MAX:
            break
        text = literal.replace("\\\\", "/").replace("\\", "/")
        if reads:
            path = ctx.path(text)
            if path is not None and path.is_file():
                target = ctx.indexed_rel(path, is_dir=False)
                if target:
                    return ("R4", target, "")
        # Only glob() expands a wildcard: listdir, scandir, walk, iterdir and readdir
        # take a literal directory, so without glob() a wildcard literal lists nothing.
        if lists and (globs or not _GLOB.search(text)):
            target = ctx.indexed_dir(text)
            if target:
                return ("R4", target, "")
    return None


def _interpreter_verdict(
    ctx: _Context, segment: _Segment, name: str, args: list[str], previous: _Segment | None
) -> tuple[str, str, str] | None:
    program = _node_program(args) if name.startswith("node") else _python_program(args)
    if program == "":
        if segment.stdin is not None:
            program = segment.stdin
        elif segment.piped and previous is not None:
            program = previous.text()
    return _program_verdict(ctx, program) if program else None


def _decode_command(value: str) -> str:
    try:
        return base64.b64decode(value).decode("utf-16-le")
    except ValueError:
        return ""


def _nested_program(name: str, args: list[str]) -> tuple[str, str] | None:
    """``(dialect, program)`` of a shell launched with an inline command."""

    if name in _POSIX_SHELLS:
        at = 0
        while at < len(args):
            arg = args[at]
            at += 1
            if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                at += 1
            elif arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                return ("bash", args[at]) if at < len(args) else None
            elif not arg.startswith(("-", "+")):
                return None
        return None
    if name in ("powershell", "pwsh"):
        at = 0
        while at < len(args):
            arg = args[at]
            at += 1
            if arg[:1] not in ("-", "/"):
                return ("pwsh", " ".join(args[at - 1:])) if name == "powershell" else None
            key = arg.lstrip("-/").lower()
            if key and "command".startswith(key):
                return ("pwsh", " ".join(args[at:])) if at < len(args) else None
            if key in ("e", "ec") or (len(key) > 1 and "encodedcommand".startswith(key)):
                return ("pwsh", _decode_command(args[at])) if at < len(args) else None
            if key and "file".startswith(key):
                return None
            if key in _PWSH_VALUED:
                at += 1
        return None
    if name == "cmd":
        for at, arg in enumerate(args):
            if arg.lower() in ("/c", "/k", "/r"):
                return ("cmd", " ".join(args[at + 1:])) if at + 1 < len(args) else None
            if not arg.startswith("/"):
                return None
        return None
    if name in ("invoke-expression", "iex"):
        named, positionals = _ps_bind(args, ("command",), (), {})
        program = named.get("command", []) + positionals
        return ("pwsh", " ".join(program)) if program else None
    return None


def _command_verdict(
    ctx: _Context,
    name: str,
    args: list[str],
    segment: _Segment,
    previous: _Segment | None,
    depth: int,
) -> tuple[str, str, str] | None:
    if name in _SEARCHERS:
        if name == "rg" and "--files" in args:
            return _listing_verdict(ctx, _gnu(args, _RG_SHORT, _RG_LONG)[2])
        terms = _search_terms(name, args)
        return None if terms is None else _search_verdict(ctx, segment, name, terms)
    if name == "git":
        return _git_verdict(ctx, args)
    if name in _LISTERS:
        return _listing_command(ctx, name, args)
    if name in _READERS:
        return _reader_command(ctx, segment, name, args)
    if _INTERPRETER.fullmatch(name):
        return _interpreter_verdict(ctx, segment, name, args, previous)
    nested = _nested_program(name, args)
    if nested is None:
        return None
    return _shell_verdict(ctx.fork(nested[0]), nested[1], depth + 1)


def _xargs_operands(ctx: _Context, producer: _Segment) -> list[str]:
    """The file operands ``producer | xargs consumer`` hands to the consumer."""

    words = _command_words(producer.words, ctx.dialect)
    if not words:
        return []
    if _command_name(words[0]) == "git" and "ls-files" in words:
        rest = words[words.index("ls-files") + 1:]
        return [word for word in rest if not word.startswith("-")] or ["."]
    return [word for word in words[1:] if not word.startswith("-")]


def _piped_search(
    ctx: _Context, consumer: _Segment, verdict: tuple[str, str, str]
) -> tuple[str, str, str]:
    """A recursive listing piped into a search is a search: name bodygrep instead."""

    words = _command_words(consumer.words, ctx.dialect) if consumer.piped else []
    name = _command_name(words[0]) if words else ""
    terms = _search_terms(name, words[1:]) if name in _SEARCHERS else None
    return verdict if terms is None else ("R1", verdict[1], terms[0])


_PATTERN_KILLERS = frozenset({"pkill", "killall"})
_STOP_PROCESS = frozenset({"stop-process", "spps"})
_LIST_PROCESS = frozenset({"get-process", "gps"})
_STOP_PARAMS = ("id", "name", "inputobject") + _PS_COMMON
_STOP_SWITCHES = ("passthru", "force", "confirm", "whatif")
_GPS_PARAMS = ("name", "id", "inputobject", "computername") + _PS_COMMON
_GPS_SWITCHES = ("includeusername", "module", "fileversioninfo")


def _taskkill_by_image(args: list[str]) -> bool:
    """True when a taskkill selects by image name (``/IM``) or by any filter but ``PID eq``."""

    for at, arg in enumerate(args):
        if arg[:1] not in ("-", "/"):
            continue
        key = arg.lstrip("-/").lower()
        if key == "im" or key.startswith("im:"):
            return True
        if key == "fi":
            words = args[at + 1].strip().lower().split() if at + 1 < len(args) else []
            if words[:2] != ["pid", "eq"]:
                return True
    return False


def _lists_processes(name: str, args: list[str], dialect: str) -> bool:
    """True for a ``Get-Process`` that picks processes by name (or all of them)."""

    if name not in _LIST_PROCESS and not (name == "ps" and dialect == "pwsh"):
        return False
    named, positionals = _ps_bind(args, _GPS_PARAMS, _GPS_SWITCHES, _PS_ALIASES)
    return "name" in named or bool(positionals) or not ("id" in named or "inputobject" in named)


def _one_level(value: str) -> bool:
    """True for a depth limit of 0 or 1: one folder level, which ``ls`` lists too."""

    return value.isascii() and value.isdigit() and int(value) <= 1


_PID_FINDERS = frozenset({"pgrep", "pidof"})


def _own_children(args: list[str]) -> bool:
    """True for ``pgrep -P $$``: the processes whose parent is this shell."""

    parents = [
        args[at + 1] if arg in ("-P", "--parent") and at + 1 < len(args) else arg
        for at, arg in enumerate(args)
        if arg.startswith(("-P", "--parent"))
    ]
    # Every one must be this shell: a repeated ``-P`` replaces the earlier one.
    return bool(parents) and all(value in ("$$", "-P$$", "--parent=$$") for value in parents)


def _names_pids(dialect: str, words: list[str]) -> bool:
    """True when ``words`` run pgrep/pidof, which pick processes by name, not this shell's children."""

    command = _command_words(words, dialect)
    name = _command_name(command[0]) if command else ""
    return name in _PID_FINDERS and not (name == "pgrep" and _own_children(command[1:]))


def _substituted_pids(dialect: str, programs: list[str]) -> bool:
    """True when a command substitution runs pgrep/pidof (``kill $(pgrep -f x)``)."""

    for program in programs:
        inner, nested = _Lexer(program, dialect).run()
        if any(_names_pids(dialect, segment.words) for segment in inner):
            return True
        if _substituted_pids(dialect, nested):
            return True
    return False


def _pids_by_name(dialect: str, segments: list[_Segment], index: int) -> bool:
    """True when pgrep/pidof earlier in the pipeline of ``segments[index]`` feeds it."""

    at = index
    while at > 0 and segments[at].piped:
        at -= 1
        if _names_pids(dialect, segments[at].words):
            return True
    return False


def _pattern_kill(
    ctx: _Context,
    name: str,
    args: list[str],
    listed_by_name: bool,
    substitutions: list[str] | None = None,
    fed_pids: bool = False,
) -> str | None:
    """The by-name kill form this command is (pkill, taskkill /IM, ...), else None.

    ``listed_by_name``: an earlier segment of this pipeline is a by-name
    ``Get-Process`` whose output this command receives (NF-2026-02675).
    ``substitutions``: the command substitutions inside this command's words;
    ``fed_pids``: pgrep/pidof output reaches it through ``xargs``. A ``kill``
    that takes pids from either is a kill by name.
    """

    if name in _PATTERN_KILLERS:
        return name
    if name == "kill" and (fed_pids or _substituted_pids(ctx.dialect, substitutions or [])):
        return "kill by pgrep"
    if name == "taskkill":
        return "taskkill /IM" if _taskkill_by_image(args) else None
    if name in _STOP_PROCESS or (name == "kill" and ctx.dialect == "pwsh"):
        named, _ = _ps_bind(args, _STOP_PARAMS, _STOP_SWITCHES, _PS_ALIASES)
        if "name" in named:
            return "Stop-Process -Name"
        if listed_by_name and "id" not in named:
            return "Get-Process by name | Stop-Process"
    return None


# Text written by hand over a file (NF-2026-03360): echo, printf and cat, a heredoc or
# here-string, and in PowerShell Write-Output/Write-Host or a quoted string. The output
# of any other command (a generator, ``pip freeze``) is not hand-written text.
_HAND_WRITERS = frozenset({"echo", "printf", "cat"})
_PS_HAND_WRITERS = frozenset({"write-output", "write-host"})
_PS_FILE_SINKS = frozenset({"tee", "tee-object", "out-file", "set-content", "add-content"})
_SINK_PARAMS = (
    "filepath", "path", "literalpath", "variable", "encoding", "width", "value", "stream",
    "inputobject",
) + _PS_COMMON
_SINK_SWITCHES = (
    "append", "force", "noclobber", "nonewline", "passthru", "whatif", "confirm", "noemphasis",
)


def _hand_written(dialect: str, segment: _Segment) -> bool:
    words = _command_words(segment.words, dialect)
    name = _command_name(words[0]) if words else ""
    if segment.stdin is not None or name in _HAND_WRITERS:
        return True
    if dialect == "pwsh":
        return name in _PS_HAND_WRITERS or (segment.literal and len(segment.words) == 1)
    return False


def _overwritten(ctx: _Context, operand: str) -> str | None:
    """The repository-relative path when ``operand`` is an existing indexed file R7 guards."""

    if not operand or operand == "-":
        return None
    path = ctx.path(operand)
    # Cheap tests first: a missing target must not open Source Graph's database or git.
    if path is None or not path.is_file() or ctx.scratch(path) is not None:
        return None
    if ctx.editable(path) is None:
        return None
    return ctx.indexed_rel(path, is_dir=False)


def _sink_files(dialect: str, args: list[str]) -> list[str]:
    if dialect != "pwsh":
        return _gnu(args)[2]
    named, positionals = _ps_bind(args, _SINK_PARAMS, _SINK_SWITCHES, _PS_ALIASES)
    files = named.get("filepath", []) + named.get("path", []) + named.get("literalpath", [])
    return _split_list(files) + positionals[:1]


def _written_verdict(
    ctx: _Context, segment: _Segment, previous: _Segment | None, name: str, args: list[str]
) -> tuple[str, str, str] | None:
    """R7 for hand-written text redirected or piped over an existing indexed file."""

    targets: list[str] = []
    if segment.outputs and _hand_written(ctx.dialect, segment):
        targets.extend(segment.outputs)
    if name == "tee" or (ctx.dialect == "pwsh" and name in _PS_FILE_SINKS):
        fed = segment.stdin is not None or (
            segment.piped and previous is not None and _hand_written(ctx.dialect, previous)
        )
        if fed:
            targets.extend(_sink_files(ctx.dialect, args))
    for operand in targets:
        target = _overwritten(ctx, operand)
        if target:
            return ("R7", target, "")
    return None


def _shell_verdict(ctx: _Context, command: str, depth: int = 0) -> tuple[str, str, str] | None:
    if depth > _NESTING_MAX or len(command) > _COMMAND_MAX_CHARS:
        return None
    segments, nested = _Lexer(command, ctx.dialect).run()
    previous: _Segment | None = None
    listing = awaiting_input = False
    for index, segment in enumerate(segments):
        words = _command_words(segment.words, ctx.dialect)
        wrappers = segment.words[: len(segment.words) - len(words)]
        name = _command_name(words[0]) if words else ""
        # A by-name process listing taints every later segment of its pipeline.
        inherited = listing and segment.piped
        # pgrep/pidof earlier in this pipeline hand their pids to ``xargs kill``.
        fed_pids = (
            segment.piped
            and "xargs" in map(_command_name, wrappers)
            and _pids_by_name(ctx.dialect, segments, index)
        )
        by_name = _lists_processes(name, words[1:], ctx.dialect)
        # ``Stop-Process -InputObject (Get-Process x)``: the lexer splits the
        # parenthesised listing into the next segment.
        if by_name and awaiting_input:
            return "R9", "Stop-Process -InputObject by name", ""
        awaiting_input = name in _STOP_PROCESS and _ps_bind(
            words[1:], _STOP_PARAMS, _STOP_SWITCHES, _PS_ALIASES
        )[0].get("inputobject") == [""]
        listing = inherited or by_name
        if previous is not None and segment.piped and "xargs" in map(_command_name, wrappers):
            # xargs turns the producer's output into operands: they are files, not text.
            segment.inputs.extend(_xargs_operands(ctx, previous))
            segment.piped = False
        if name in _DIRECTORY_CHANGERS:
            ctx.change_directory(words[1:])
        elif name:
            kill = _pattern_kill(
                ctx, name, words[1:], inherited, segment.substitutions, fed_pids
            )
            if kill is not None:
                return "R9", kill, ""
            verdict = _command_verdict(ctx, name, words[1:], segment, previous, depth)
            if verdict is not None:
                if verdict[0] == "R2" and index + 1 < len(segments):
                    verdict = _piped_search(ctx, segments[index + 1], verdict)
                return verdict
            written = _written_verdict(ctx, segment, previous, name, words[1:])
            if written is not None:
                return written
        previous = segment
    for program in nested:
        verdict = _shell_verdict(ctx.fork(), program, depth + 1)
        if verdict is not None:
            return verdict
    return None


def _write_verdict(ctx: _Context, file_path: str) -> tuple[str, str, str] | None:
    target = ctx.editable(ctx.path(file_path))
    return None if target is None else ("R7", target, "")


_IMAGE_SIGNATURES: dict[str, tuple[tuple[int, bytes], ...]] = {
    ".png": ((0, b"\x89PNG\r\n\x1a\n"),),
    ".jpg": ((0, b"\xff\xd8\xff"),),
    ".jpeg": ((0, b"\xff\xd8\xff"),),
    ".webp": ((0, b"RIFF"), (8, b"WEBP")),
}


def _own_scratch_image(scratch: str, path: Path, session_id: object) -> bool:
    """True for a real PNG/JPEG/WEBP file under ``.scratch/<session_id>/`` (R8 exception)."""
    if not isinstance(session_id, str) or not session_id:
        return False
    parts = scratch.split("/")
    if len(parts) < 3 or parts[1] != session_id:
        return False
    signature = _IMAGE_SIGNATURES.get(os.path.splitext(parts[-1])[1].lower())
    if signature is None:
        return False
    try:
        with open(path, "rb") as handle:
            head = handle.read(12)
    except OSError:
        return False
    return all(head[start : start + len(magic)] == magic for start, magic in signature)


_BRACE = re.compile(r"\{([^{}]*)\}")
_GLOB_ALTERNATIVES_MAX = 64
# ripgrep file types a Grep ``type`` names, as the suffixes they select (every indexed
# suffix of ``rg --type-list``). A type missing here limits nothing the guard can read,
# so that Grep keeps its path verdict.
_GREP_TYPE_SUFFIXES: dict[str, tuple[str, ...]] = {
    "py": ("py", "pyi"), "python": ("py", "pyi"),
    "js": ("js", "mjs", "cjs", "jsx", "vue"), "ts": ("ts", "tsx", "mts", "cts"),
    "rust": ("rs",), "go": ("go",), "java": ("java",), "c": ("c", "h"),
    "cpp": ("cpp", "cc", "cxx", "hpp", "hh", "hxx", "h", "inl"), "cs": ("cs",),
    "md": ("md", "markdown", "mdx"), "markdown": ("md", "markdown", "mdx"), "json": ("json",),
    "yaml": ("yaml", "yml"), "toml": ("toml",), "sh": ("sh", "bash", "zsh"), "txt": ("txt",),
    "html": ("html", "htm"), "css": ("css", "scss"), "sql": ("sql",),
    "ruby": ("rb", "rake", "gemspec"),
    "php": ("php", "phtml", "php3", "php4", "php5", "php7", "php8"),
    "kotlin": ("kt", "kts"), "swift": ("swift",),
}


def _grep_glob_limit(value: object) -> list[str] | None:
    """The positive glob alternatives of a Grep ``glob``, else None (no usable limit)."""

    if not isinstance(value, str):
        return None
    patterns: list[str] = []
    for token in value.split():
        parts = [token] if "{" in token else token.split(",")
        patterns.extend(part for part in parts if part and not part.startswith("!"))
    for _ in range(4):
        expanded: list[str] = []
        for item in patterns:
            match = _BRACE.search(item)
            if match is None:
                expanded.append(item)
                continue
            head, tail = item[: match.start()], item[match.end():]
            expanded.extend(head + option + tail for option in match.group(1).split(","))
        if len(expanded) > _GLOB_ALTERNATIVES_MAX:
            return None
        if expanded == patterns:
            break
        patterns = expanded
    if not patterns or any("{" in item or "}" in item for item in patterns):
        return None
    return patterns


def _grep_type_limit(value: object) -> list[str] | None:
    suffixes = _GREP_TYPE_SUFFIXES.get(value.strip().lower()) if isinstance(value, str) else None
    return None if suffixes is None else ["*." + suffix for suffix in suffixes]


def _anywhere(pattern: str, name_only: bool) -> str:
    """A Grep glob as a Glob pattern: one without a folder part matches at any depth."""

    text = pattern.replace("\\", "/").lstrip("/")
    if text.startswith("./"):
        text = text[2:]
    if name_only:
        text = text.rsplit("/", 1)[-1]
    return text if "/" in text else "**/" + text


def _limited_search_verdict(
    ctx: _Context, base: Path, limits: list[list[str]], detail: str
) -> tuple[str, str, str] | None:
    """A Grep over folder ``base`` limited by ``glob``/``type``: R1 only when an indexed file can match.

    Each limit is a list of alternatives; a file must satisfy every limit, so one
    limit that no indexed file can match allows the search. Above the repository
    root only the file-name part of a pattern is judged, at the root.
    """

    ancestor = _strictly_contains(base, ctx.root)
    scope = ctx.fork()
    scope.cwd = ctx.root if ancestor else base
    first: str | None = None
    for patterns in limits:
        hit = None
        for pattern in patterns:
            hit = scope.indexed(_anywhere(pattern, ancestor))
            if hit:
                break
        if not hit:
            return None
        first = first or hit
    return None if first is None else ("R1", first, detail)


def _discovery_tool_verdict(
    ctx: _Context, tool_name: str, tool_input: dict[str, object]
) -> tuple[str, str, str] | None:
    """Built-in ``Grep`` (R1) and ``Glob`` (R2), judged by the place they search.

    The place is ``path``, or the call's cwd without one, and it goes through
    the same index membership, policy and gitignore test the Read and shell
    rules use: outside the repository, gitignored or unindexed is allowed, so
    a vendored ``out/`` tree stays searchable (NF-2026-02669). A Glob
    ``pattern`` is read below that place, so ``out/**/*.js`` is judged at
    ``out`` and ``**/*.txt`` (no indexed suffix) is allowed. A ``path`` that
    names no resolvable place is an unknown target and is denied, and so is a
    Grep ``path`` inside the repository that does not exist.

    A search root ABOVE the repository root (Grep ``path=".."``, Glob
    ``../**/*.py``) recursively covers all of it, so it is judged as a search
    of the repository root itself (target ``.``), not as an outside place.
    """

    rule = "R1" if tool_name == "Grep" else "R2"
    pattern = tool_input.get("pattern")
    detail = pattern if rule == "R1" and isinstance(pattern, str) else ""
    raw = tool_input.get("path")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        base = ctx.cwd
    else:
        base = ctx.path(raw) if isinstance(raw, str) else None
    if base is None:
        return rule, str(raw) if raw is not None else ".", detail
    scope = ctx.fork()
    scope.cwd = base
    if rule == "R1" and base.is_dir():
        limits = [
            limit
            for limit in (
                _grep_glob_limit(tool_input.get("glob")),
                _grep_type_limit(tool_input.get("type")),
            )
            if limit
        ]
        if limits:
            return _limited_search_verdict(ctx, base, limits, detail)
    operand = pattern if isinstance(pattern, str) and pattern.strip() else "."
    if rule == "R1":
        search_root: Path | None = base
    elif _GLOB.search(operand):
        search_root = scope.glob_split(operand)[0]
    else:
        # A glob-free pattern names one place, not a tree below its parent.
        search_root = scope.path(operand)
    if search_root is not None and _strictly_contains(search_root, ctx.root):
        return None if ctx.indexed_rel(ctx.root) is None else (rule, ".", detail)
    if rule == "R1":
        if base.is_dir():
            target = ctx.indexed_rel(base)
        elif base.exists():
            target = ctx.indexed_rel(base, is_dir=False)
        else:
            # Fail closed: a missing place inside the repository is unknown.
            target = None if ctx.inside(base) is None else str(raw)
        return None if target is None else (rule, target, detail)
    target = scope.indexed(operand)
    return None if target is None else (rule, target, detail)


def _strictly_contains(ancestor: Path, root: Path) -> bool:
    """True when ``root`` lies strictly below ``ancestor`` (both resolved)."""

    try:
        outer = Path(os.path.realpath(ancestor))
        inner = Path(os.path.realpath(root))
    except (OSError, ValueError):
        return False
    return outer != inner and inner.is_relative_to(outer)


def _excluded_scratch_read(ctx: _Context, path: Path, limit: object) -> bool:
    """True when this Read is the one Source Graph sanctions for an excluded file.

    Decided on the RESOLVED target, never on the name the call gave: a symlink
    named like an excluded file that resolves to an indexed file, a
    non-excluded scratch file or a place outside the repository is not opened
    here and falls through to R8/R5. A symlink loop or an unresolvable path is
    denied. A ``limit`` above ``READ_LIMIT_CEILING`` is no bound.
    """

    try:
        resolved = path.resolve(strict=False)
        rel = ctx.scratch(resolved)
        if rel is None or not resolved.is_file():
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    if policy_exclusion(ctx.policy, rel, ctx.root) is None:
        return False
    bounded = type(limit) is int and 0 < limit <= READ_LIMIT_CEILING
    return bounded or glob_ignored(rel, ctx.policy.exclude_globs)


def _tool_verdict(
    ctx: _Context, tool_name: str, tool_input: dict[str, object], session_id: object = None
) -> tuple[str, str, str] | None:
    if tool_name in ("Bash", "PowerShell"):
        command = tool_input.get("command")
        return _shell_verdict(ctx, command) if isinstance(command, str) else None
    if tool_name in _DISCOVERY_TOOLS:
        return _discovery_tool_verdict(ctx, tool_name, tool_input)
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    if tool_name in ("Read", "Edit", "MultiEdit", "Write"):
        path = ctx.path(file_path)
        scratch = ctx.scratch(path)
        # Write that creates a new scratch file is the create path R7 allows
        # everywhere; reading, editing and overwriting stay with the tools.
        creates = tool_name == "Write" and path is not None and not os.path.lexists(path)
        # A Read of the session's own rendered image is the one built-in Read
        # Source Graph cannot answer (it previews 8 bytes of an unindexed file).
        own_image = (
            tool_name == "Read"
            and scratch is not None
            and path is not None
            and _own_scratch_image(scratch, path, session_id)
        )
        # Source Graph answers excluded_by_policy, with no preview, for a file its
        # policy excludes and sanctions a bounded Read of it: the same decision
        # opens that Read here. A glob-excluded scratch file (a throwaway repo
        # copy) needs no limit: it was always readable whole.
        excluded_read = False
        if tool_name == "Read" and scratch is not None and path is not None:
            excluded_read = _excluded_scratch_read(ctx, path, tool_input.get("limit"))
        if excluded_read:
            # Not on to R5: its index test knows no nested linked worktree.
            return None
        if scratch is not None and not creates and not own_image:
            return "R8", scratch, ""
    if tool_name == "Read":
        target = ctx.indexed_file(file_path, glob=False)
        return None if target is None else ("R5", target, "")
    if tool_name in ("Edit", "MultiEdit"):
        target = ctx.editable(ctx.path(file_path))
        return None if target is None else ("R6", target, "")
    if tool_name == "Write":
        return _write_verdict(ctx, file_path)
    return None


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: max(0, limit - 3)] + "..."


def _quoted(value: str, limit: int) -> str:
    body = json.dumps(value, ensure_ascii=False)[1:-1]
    return '"' + _clip(body, max(3, limit - 2)) + '"'


def _ran(tool_name: str) -> str:
    """The ``{ran}`` sentence: a Bash or PowerShell refusal says that nothing ran."""
    return _NOTHING_RAN if tool_name in ("Bash", "PowerShell") else ""


def _mirror_reason(rule: str, rest: str, worktree: str, tool_name: str) -> str:
    route = "git --no-optional-locks -C " + worktree + " diff"
    template = (
        "AIWorkHub tool guard "
        + rule
        + ": worktree mirror of indexed source {target} is denied.{ran} Use "
        + route
        + " and Source Graph mode=\"body\" or mode=\"file\" query=\"START-END\" on {target}."
        + _UNINDEXED
    ).replace('{ran}', _ran(tool_name))
    slots = template.count("{target}")
    share = max(16, (REASON_MAX_CHARS - len(template.format(target=""))) // max(1, slots))
    text = template.format(target=_clip(_CONTROL.sub(" ", rest).strip() or ".", share))
    return _clip(text, REASON_MAX_CHARS)


def _reason(rule: str, target: str, detail: str, manager_script: bool = False, tool_name: str = "") -> str:
    mirror = _worktree_mirror(tuple(target.split("/")))
    if mirror is not None:
        rest, worktree = mirror
        return _mirror_reason(rule, "/".join(rest) or ".", worktree, tool_name)
    # R8 offers no unindexed fallback: a scratch file Source Graph can answer is
    # read through it, and one it excludes never reaches R8 for a Read. R9 is
    # about processes, not files, so it has no unindexed fallback either.
    template = _REASONS[rule] + ("" if rule in ("R8", "R9") else _UNINDEXED)
    template = template.replace(
        "{script}", " or " + "/".join(_MANAGER_SCRIPT_PARTS) if manager_script else ""
    ).replace('{ran}', _ran(tool_name))
    pattern = _CONTROL.sub(" ", detail).strip() if rule == "R1" else ""
    fixed = len(template.format(target="", pattern='""'))
    slots = template.count("{target}") + template.count("{pattern}")
    share = max(16, (REASON_MAX_CHARS - fixed) // max(1, slots))
    text = template.format(
        target=_clip(_CONTROL.sub(" ", target).strip() or ".", share),
        pattern=_quoted(pattern, share),
    )
    return _clip(text, REASON_MAX_CHARS)


def _evaluate(
    tool_name: object,
    tool_input: object,
    root: str | os.PathLike[str],
    cwd: object = None,
    session_id: object = None,
    held: list[_Context] | None = None,
) -> tuple[str, str, str] | None:
    """``(rule_id, reason, target)`` of the first rule the call breaks, else None.

    ``held``: when a list is given, the context built here is appended to it and its
    membership stays open, so the caller can reuse the one policy and membership;
    the caller then closes ``membership``. Without it the membership is closed here.
    """

    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return None
    base = Path(os.path.realpath(os.fspath(root)))
    if not (base / ".aiworkhub").is_dir():
        return None
    where = base
    if isinstance(cwd, (str, Path)) and str(cwd).strip():
        where = Path(os.path.realpath(base / cwd))
    dialect = "pwsh" if tool_name == "PowerShell" else "bash"
    membership = SourceGraphMembership(base)
    try:
        ctx = _Context(base, where, dialect, load_index_policy(base), membership)
        if held is not None:
            held.append(ctx)
        verdict = _tool_verdict(ctx, tool_name, tool_input, session_id)
    finally:
        if not held:  # not handed over: no list given, or the context was never built
            membership.close()
    if verdict is None:
        return None
    rule, target, detail = verdict
    script = rule in ("R6", "R7", "R8") and base.joinpath(*_MANAGER_SCRIPT_PARTS).is_file()
    return rule, _reason(rule, target, detail, script, tool_name), target


def decide(
    tool_name: object,
    tool_input: object,
    root: str | os.PathLike[str],
    cwd: object = None,
    session_id: object = None,
) -> tuple[str, str] | None:
    """Return ``(rule_id, reason)`` when the tool call must be denied, else None.

    Pure: it reads the tree under ``root`` but writes nothing. ``root`` is the
    project directory, and a root without ``.aiworkhub/`` allows everything.
    ``cwd`` (default ``root``) anchors relative shell operands. ``session_id``
    only lets R8 pass a Read of the session's own scratch image; a Read of a
    scratch file the Source Graph policy excludes passes R8 without it.
    """

    verdict = _evaluate(tool_name, tool_input, root, cwd, session_id=session_id)
    return None if verdict is None else (verdict[0], verdict[1])


def _read_payload() -> object:
    stream = getattr(sys.stdin, "buffer", None)
    raw = stream.read(_STDIN_MAX_BYTES + 1) if stream is not None else sys.stdin.read().encode()
    if not raw or len(raw) > _STDIN_MAX_BYTES:
        return None
    return json.loads(raw.decode("utf-8-sig"))


def _append_runtime_row(root: str, parts: tuple[str, ...], row: dict[str, object]) -> None:
    """Best-effort append of one JSON row under ``root``, rotated past the size cap."""

    try:
        path = Path(root).joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > _DENIALS_ROTATE_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            pass
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception:
        pass


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_denial(root: str, rule: str, tool: object, target: str, session_id: object) -> None:
    """Best-effort append of one denial row; the command text is never recorded."""

    try:
        row = {
            "ts": _utc_stamp(),
            "rule": rule,
            "tool": str(tool)[:64],
            "target": target[:512],
            "session_id": None if session_id is None else str(session_id)[:128],
        }
    except Exception:
        return
    _append_runtime_row(root, _DENIALS_PARTS, row)


def _without_heredoc_bodies(text: str) -> str:
    """``text`` minus the body of every bash heredoc, split by ``_Lexer``.

    A body is data fed to a program, not a command, so words in it never make a
    hand command. A body starts after the newline that ends its ``<<WORD`` line;
    that newline stays, so the line after the delimiter still starts a command.
    """

    lexer = _Lexer(text, "bash")
    lexer.run()
    kept: list[str] = []
    at = 0
    for start, stop in lexer.heredoc_spans:
        kept.append(text[at:start])
        at = stop
    kept.append(text[at:])
    return "".join(kept)


def hand_command_match(tool_name: object, tool_input: object) -> tuple[str, str] | None:
    """``(class, recipe_id)`` of the first ``HAND_COMMAND_CLASSES`` row a shell call matches.

    Pure and bounded: only a Bash/PowerShell ``command`` string is read, and only
    its first ``_RECIPE_GATE_SCAN_CHARS`` characters, without heredoc bodies
    (NF-2026-03270). Anything else is no match.
    """

    if tool_name not in ("Bash", "PowerShell") or not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    text = command[:_RECIPE_GATE_SCAN_CHARS]
    if tool_name == "Bash" and "<<" in text:
        text = _without_heredoc_bodies(text)
    for class_id, recipe_id, pattern in _HAND_COMMAND_PATTERNS:
        if pattern.search(text):
            return class_id, recipe_id
    return None


# NF-2026-03269: a seat's own script under ``.scratch/`` that prints line ranges or
# searches files by pattern does what Source Graph ``lines`` / ``bodygrep`` do.
# Not a ``HAND_COMMAND_CLASSES`` row (those are pinned to registered operator
# recipes), so it has its own class; the log's recipe_id column names the modes.
SCRATCH_READER_CLASS = "scratch_code_reader"
SCRATCH_READER_RECIPE_ID = "source_graph.lines_bodygrep"
_PYTHON_VALUED_FLAGS = ("-W", "-X")


def _script_operand(name: str, args: list[str]) -> int | None:
    """Index in ``args`` of the script file a python/node command runs, else None.

    An inline program (``-c``, ``-e``) or stdin has no script. ``-m`` names a
    module, which never lies under ``.scratch/``.
    """

    node = name.startswith("node")
    if (_node_program(args) if node else _python_program(args)) is not None:
        return None
    valued = _NODE_VALUED if node else _PYTHON_VALUED_FLAGS
    at = 0
    while at < len(args):
        arg = args[at]
        if not arg.startswith("-") or arg == "-":
            return at
        at += 2 if arg in valued else 1
    return None


def _indexed_operand(ctx: _Context, arg: str, script: Path | None) -> bool:
    """True when ``arg`` names an existing indexed file, or a glob below an indexed folder."""

    if not arg or arg.startswith("-"):
        return False
    if _GLOB.search(arg):
        # A bare pattern such as ``def.*foo`` is no path: a glob needs a folder part.
        return ("/" in arg or "\\" in arg) and ctx.indexed_glob(arg) is not None
    path = ctx.path(arg)
    return (
        path is not None
        and path != script
        and path.is_file()
        and ctx.indexed_rel(path, is_dir=False) is not None
    )


def scratch_reader_match(
    tool_name: object,
    tool_input: object,
    root: str | os.PathLike[str],
    cwd: object = None,
    *,
    policy: IndexPolicy | None = None,
    membership: SourceGraphMembership | None = None,
) -> tuple[str, str] | None:
    """``(class, recipe_id)`` when a python/node command runs a ``.scratch/`` script on an indexed path.

    Advice only. Silent when the script is not under ``.scratch/`` of ``root``,
    when no other argument is an existing indexed file or a glob below an indexed
    folder, and while Source Graph's database is missing or unreadable (the
    membership is then unknown, never "indexed"). The script is never opened.

    ``policy`` and ``membership`` (both, or neither) are the ones the caller's
    ``_evaluate`` already built: they are reused, and the membership stays open
    for its owner. Without them this builds and closes its own.
    """

    if tool_name not in ("Bash", "PowerShell") or not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or SCRATCH_DIR not in command[:_RECIPE_GATE_SCAN_CHARS].lower():
        return None
    text = command[:_RECIPE_GATE_SCAN_CHARS]
    base = Path(os.path.realpath(os.fspath(root)))
    where = base
    if isinstance(cwd, (str, Path)) and str(cwd).strip():
        where = Path(os.path.realpath(base / cwd))
    dialect = "pwsh" if tool_name == "PowerShell" else "bash"
    reuse = policy is not None and membership is not None
    active = membership if reuse and membership is not None else SourceGraphMembership(base)
    try:
        ctx = _Context(
            base,
            where,
            dialect,
            policy if reuse and policy is not None else load_index_policy(base),
            active,
        )
        segments, _ = _Lexer(text, dialect).run()
        for segment in segments:
            words = _command_words(segment.words, dialect)
            if not words or _INTERPRETER.fullmatch(_command_name(words[0])) is None:
                continue
            args = words[1:]
            at = _script_operand(_command_name(words[0]), args)
            if at is None:
                continue
            script = ctx.path(args[at])
            if script is None or ctx.scratch(script) is None or not script.is_file():
                continue
            if active.member(".", True) is None:
                return None
            if any(_indexed_operand(ctx, arg, script) for i, arg in enumerate(args) if i != at):
                return SCRATCH_READER_CLASS, SCRATCH_READER_RECIPE_ID
    finally:
        if not reuse:
            active.close()
    return None


def recipe_gate_hint(match: tuple[str, str]) -> str:
    """The advisory ``additionalContext`` for one matched hand command; never a deny."""

    class_id, recipe_id = match
    if class_id == SCRATCH_READER_CLASS:
        return (
            "AIWorkHub recipe gate: this scratch script reads an indexed file or glob by hand. "
            'Source Graph does that bounded and receipted: mode="lines" reads several line '
            'ranges of a file in one call and mode="bodygrep" searches indexed files by pattern. '
            "Advisory only: this call is allowed."
        )
    return (
        f"AIWorkHub recipe gate: this is a '{class_id}' hand command. The registered "
        f"recipe {recipe_id} does this job bounded and receipted; run it with "
        f'aiworkhub_manager_recipe_run(recipe_id="{recipe_id}"). Advisory only: this '
        "call is allowed."
    )


def _record_hand_command(root: str, match: tuple[str, str]) -> None:
    """Best-effort count-only row ``{ts, class, recipe_id}``; the command text is never recorded."""

    _append_runtime_row(
        root,
        RECIPE_GATE_HAND_COMMANDS_PARTS,
        {"ts": _utc_stamp(), "class": match[0], "recipe_id": match[1]},
    )


# --- Stop guard: the direct-chat manager's mechanical wake (NF-2026-02110) ---

TASK_QUEUE_DB_PARTS = (".aiworkhub", "tasking", "task_queue.sqlite")
MANAGER_WATCH_PARTS = (".aiworkhub", "runtime", "manager_watch")
# One small marker per running accept (process_launcher_accept_review); a review
# card whose marker names a live, recent process is being accepted, not waiting.
ACCEPT_IN_FLIGHT_PARTS = (
    ".aiworkhub",
    "runtime",
    "process_logs",
    "processes",
    ".accept-in-flight",
)
# NF-2026-03401: between two host-stage polls of a detached accept the marker is
# absent, but its job directory holds ``running.lock`` and a ``job.json`` whose
# owner pid is alive and whose heartbeat (``updated_at``) is recent. The hook stays
# stdlib-light, so these restate accept_job.JOB_ROOT / JOB_FILE / ACCEPT_JOB_STALL_S
# and hvs.RUNNING_FILE; tests/test_accept_job_host_wait_visible_nf03401.py pins them.
ACCEPT_JOB_ROOT_PARTS = (".aiworkhub", "runtime", "accept_jobs")
ACCEPT_JOB_FILE = "job.json"
ACCEPT_JOB_RUNNING_FILE = "running.lock"
ACCEPT_JOB_STALL_SECONDS = 120.0
# Claude passive Context Graph capture: ``--stop`` runs CLAUDE_CAPTURE_MODULE as a
# bounded child before its decision. The child stops itself after
# CLAUDE_CAPTURE_RUN_SECONDS; CLAUDE_CAPTURE_TIMEOUT_SECONDS is the kill
# backstop. Both, plus the task-queue busy wait, stay well under the 10 s hook
# budget. Cursors and once-per-session failure logs live in CLAUDE_CAPTURE_PARTS.
CLAUDE_CAPTURE_PARTS = (".aiworkhub", "runtime", "context_capture", "claude")
CLAUDE_CAPTURE_MODULE = "aiworkhub.claude_stop_capture"
CLAUDE_CAPTURE_RUN_SECONDS = 3.0
CLAUDE_CAPTURE_TIMEOUT_SECONDS = 6.0
# Once-per-session refusal logs (reason + record offset) live in this subdirectory.
CLAUDE_CAPTURE_REFUSAL_DIR = "refusals"
# NF-2026-02898: SessionStart (sources in CLAUDE_RECONCILE_SOURCES) runs the
# transcript-directory reconciler so the previous session's uncaptured tail is
# stored. Its run bound plus kill backstop, added to REHYDRATE_TIMEOUT_SECONDS,
# stays under the 10 s hook budget.
CLAUDE_RECONCILE_MODULE = "aiworkhub.claude_capture_reconciler"
CLAUDE_RECONCILE_SOURCES = frozenset({"compact", "clear", "resume"})
CLAUDE_RECONCILE_RUN_SECONDS = 2.0
CLAUDE_RECONCILE_TIMEOUT_SECONDS = 4.0
STOP_REVIEW_STATUSES = ("review", "review_ready")
STOP_PROCESSING_STATUSES = ("processing",)
STOP_REASON_MAX_CHARS = 1200
STOP_LISTED_TASKS_MAX = 10
HEARTBEAT_STALE_FACTOR = 3.0
_TASK_QUEUE_BUSY_SECONDS = 0.25
_HEARTBEAT_MAX_BYTES = 4096
# PermissionError retry for a heartbeat open racing the watcher's os.replace
# (Windows sharing violation): at most 20 attempts, 10 ms apart (< 0.2 s).
_HEARTBEAT_OPEN_ATTEMPTS = 20
_HEARTBEAT_OPEN_RETRY_SECONDS = 0.01
_HEARTBEAT_MAX_INTERVAL = 86400.0
# An accept marker older than this never counts, whatever its pid says (a reused
# pid must not hide a card); at most _ACCEPT_MARKERS_MAX files are read per stop.
_ACCEPT_IN_FLIGHT_MAX_AGE_SECONDS = 6 * 3600.0
_ACCEPT_IN_FLIGHT_CLOCK_SKEW_SECONDS = 300.0
_ACCEPT_MARKERS_MAX = 1024
_CARD_JSON_MAX_CHARS = 1024 * 1024
_SESSION_ID_MAX_CHARS = 128
_SESSION_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_PLAIN_SHELL_ARG = re.compile(r"^[A-Za-z0-9._:/=-]+$")
_TASK_COLUMNS_REQUIRED = frozenset({"task_id", "status", "card_json"})
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_INVALID_PARAMETER = 87


def manager_watch_heartbeat_path(root: str | Path, session_id: object) -> Path | None:
    """The heartbeat file ``manager_callback_watch`` keeps for ``session_id``.

    The single owner of the path: the watcher writes it and the Stop guard
    reads it. ``session_id`` is reduced to ``[A-Za-z0-9._-]``; an empty or
    all-dot result has no heartbeat path.
    """

    if not isinstance(session_id, str):
        return None
    name = _SESSION_ID_UNSAFE.sub("_", session_id.strip())[:_SESSION_ID_MAX_CHARS]
    if not name.strip("."):
        return None
    return Path(root).joinpath(*MANAGER_WATCH_PARTS, name + ".json")


def write_manager_watch_heartbeat(
    path: Path | None, poll_interval: float, provider: str = ""
) -> None:
    """Replace the heartbeat in one step; a reader never sees half a file.

    The single writer of the record ``_heartbeat_live`` reads, shared by
    ``manager_callback_watch`` and the ``--watch-wake`` Stop hook. ``provider``
    makes the heartbeat this route's watcher lease (NF-2026-00805):
    ``manager_mailbox`` reports a route ``subscribed`` only while a live
    heartbeat names that route's provider. Best-effort: an OS error is dropped.
    """

    if path is None:
        return
    record = {
        "pid": os.getpid(),
        "poll_interval": poll_interval,
        "provider": provider,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    scratch = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        os.replace(scratch, path)
    except OSError:
        try:
            scratch.unlink()
        except OSError:
            pass


def remove_manager_watch_heartbeat(path: Path | None) -> None:
    """Remove the heartbeat if this process still owns it."""

    if path is None:
        return
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(record, dict) and record.get("pid") == os.getpid():
        try:
            path.unlink()
        except OSError:
            pass


def _windows_pid_alive(ctypes_module: object, windll: object, pid: int) -> bool:
    kernel32 = windll("kernel32", use_last_error=True)  # type: ignore[operator]
    c_void_p = getattr(ctypes_module, "c_void_p")
    c_uint32 = getattr(ctypes_module, "c_uint32")
    kernel32.OpenProcess.restype = c_void_p
    kernel32.OpenProcess.argtypes = (c_uint32, getattr(ctypes_module, "c_int"), c_uint32)
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        get_last_error = getattr(ctypes_module, "get_last_error", None)
        error = get_last_error() if callable(get_last_error) else 0
        # Access denied (5) means the process exists; only "no such process"
        # (87) is dead. Anything unknown is alive: the guard fails open.
        return error != _ERROR_INVALID_PARAMETER
    try:
        code = c_uint32()
        kernel32.GetExitCodeProcess.argtypes = (
            c_void_p,
            getattr(ctypes_module, "POINTER")(c_uint32),
        )
        if not kernel32.GetExitCodeProcess(handle, getattr(ctypes_module, "byref")(code)):
            return True
        return bool(code.value == _STILL_ACTIVE)
    finally:
        kernel32.CloseHandle.argtypes = (c_void_p,)
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    """Whether ``pid`` names a running process; unknown means alive (fail open).

    Windows is detected by capability, ``ctypes.WinDLL``, and probed with
    OpenProcess/GetExitCodeProcess: there ``os.kill(pid, 0)`` would terminate
    the process. Elsewhere signal 0 only checks existence.
    """

    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        import ctypes
    except Exception:
        return True
    windll = getattr(ctypes, "WinDLL", None)
    try:
        if windll is not None:
            return _windows_pid_alive(ctypes, windll, pid)
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True
    return True


def _heartbeat_live(path: Path | None, now: datetime) -> bool:
    """A heartbeat is live when it parses, is younger than 3x its poll interval
    and names a running process. Anything else counts as no watcher."""

    if path is None:
        return False
    try:
        raw = b""
        for attempt in range(_HEARTBEAT_OPEN_ATTEMPTS):
            try:
                with open(path, "rb") as handle:
                    raw = handle.read(_HEARTBEAT_MAX_BYTES + 1)
                break
            except PermissionError:
                # Windows: an open racing the watcher's os.replace swap is a
                # transient sharing violation, not a dead watcher. Only this
                # error is retried; once the bound is spent it falls through
                # to the OSError handler below.
                if attempt + 1 >= _HEARTBEAT_OPEN_ATTEMPTS:
                    raise
                time.sleep(_HEARTBEAT_OPEN_RETRY_SECONDS)
        if len(raw) > _HEARTBEAT_MAX_BYTES:
            return False
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    pid = data.get("pid")
    interval = data.get("poll_interval")
    updated_at = data.get("updated_at")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        return False
    if not 0 < float(interval) <= _HEARTBEAT_MAX_INTERVAL:
        return False
    if not isinstance(updated_at, str):
        return False
    try:
        stamp = datetime.fromisoformat(updated_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if (now - stamp).total_seconds() > HEARTBEAT_STALE_FACTOR * float(interval):
        return False
    return _pid_alive(pid)


def _accept_marker_task_id(path: Path, now: datetime) -> str | None:
    """The task id of one live accept marker, or None for anything else."""

    try:
        with open(path, "rb") as handle:
            raw = handle.read(_HEARTBEAT_MAX_BYTES + 1)
        if len(raw) > _HEARTBEAT_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    task_id = data.get("task_id")
    pid = data.get("pid")
    started_at = data.get("started_at")
    if not isinstance(task_id, str) or not task_id:
        return None
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if not isinstance(started_at, str):
        return None
    age = _stamp_age_seconds(started_at, now)
    if age is None or not -_ACCEPT_IN_FLIGHT_CLOCK_SKEW_SECONDS <= age < _ACCEPT_IN_FLIGHT_MAX_AGE_SECONDS:
        return None
    return task_id if _pid_alive(pid) else None


def _stamp_age_seconds(text: str, now: datetime) -> float | None:
    """Seconds since an ISO stamp with a UTC offset; None for anything else."""

    try:
        stamp = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return (now - stamp).total_seconds()


def _accept_job_task_id(directory: Path, now: datetime) -> str | None:
    """The task id of one live detached accept job, or None for anything else.

    NF-2026-03401: live is ``running.lock`` present, a parseable ``job.json`` (byte
    cap as the markers) naming a task id, an alive owner pid and a recent
    ``updated_at``. ``running.lock`` is tested before any file is opened: a real
    repository holds hundreds of finished job directories.
    """

    if not os.path.exists(directory / ACCEPT_JOB_RUNNING_FILE):
        return None
    try:
        with open(directory / ACCEPT_JOB_FILE, "rb") as handle:
            raw = handle.read(_HEARTBEAT_MAX_BYTES + 1)
        if len(raw) > _HEARTBEAT_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    task_id = data.get("task_id")
    owner = data.get("owner")
    updated_at = data.get("updated_at")
    if not isinstance(task_id, str) or not task_id:
        return None
    pid = owner.get("pid") if isinstance(owner, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if not isinstance(updated_at, str):
        return None
    age = _stamp_age_seconds(updated_at, now)
    if age is None or not -_ACCEPT_IN_FLIGHT_CLOCK_SKEW_SECONDS <= age <= ACCEPT_JOB_STALL_SECONDS:
        return None
    return task_id if _pid_alive(pid) else None


def _accept_in_flight_task_ids(root: str | Path, now: datetime) -> set[str]:
    """Task ids whose accept is running now: a parseable, recent marker whose
    process is alive, or a live detached accept job (NF-2026-03401: between two
    host-stage polls no marker stands). A missing directory or a bad file
    contributes nothing."""

    live: set[str] = set()
    try:
        names = sorted(os.listdir(Path(root).joinpath(*ACCEPT_IN_FLIGHT_PARTS)))
    except OSError:
        names = []
    directory = Path(root).joinpath(*ACCEPT_IN_FLIGHT_PARTS)
    for name in names[:_ACCEPT_MARKERS_MAX]:
        if not name.endswith(".json"):
            continue
        task_id = _accept_marker_task_id(directory / name, now)
        if task_id is not None:
            live.add(task_id)
    jobs = Path(root).joinpath(*ACCEPT_JOB_ROOT_PARTS)
    try:
        job_names = sorted(os.listdir(jobs))
    except OSError:
        return live
    opened = 0
    for name in job_names:
        # Every name is checked for running.lock (one stat); the cap bounds only the
        # job.json files opened, so finished directories cannot hide a live job.
        if not os.path.exists(jobs / name / ACCEPT_JOB_RUNNING_FILE):
            continue
        if opened >= _ACCEPT_MARKERS_MAX:
            break
        opened += 1
        task_id = _accept_job_task_id(jobs / name, now)
        if task_id is not None:
            live.add(task_id)
    return live


def _card_origin(card_json: object) -> str | None:
    if not isinstance(card_json, str) or len(card_json) > _CARD_JSON_MAX_CHARS:
        return None
    try:
        card = json.loads(card_json)
    except ValueError:
        return None
    origin = card.get("origin_thread_id") if isinstance(card, dict) else None
    return origin if isinstance(origin, str) else None


def _session_tasks(
    conn: sqlite3.Connection, session_id: str
) -> tuple[list[str], list[str]] | None:
    """(review task ids, processing task ids) this session dispatched.

    Reads only rows the ``status`` index selects; ``card_json`` is parsed only
    for a row whose ``origin_thread_id`` column is empty. None: not a task
    queue this guard understands.
    """

    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(tasks)")}
    if not _TASK_COLUMNS_REQUIRED <= columns:
        return None
    statuses = STOP_REVIEW_STATUSES + STOP_PROCESSING_STATUSES
    params: list[str] = list(statuses)
    if "origin_thread_id" in columns:
        select = (
            "origin_thread_id, CASE WHEN COALESCE(origin_thread_id, '') = '' "
            "THEN card_json END"
        )
        session_filter = " AND (origin_thread_id = ? OR COALESCE(origin_thread_id, '') = '')"
        params.append(session_id)
    else:
        select = "NULL, card_json"
        session_filter = ""
    archived = " AND COALESCE(archived_at, '') = ''" if "archived_at" in columns else ""
    sql = (
        f"SELECT task_id, status, {select} FROM tasks "
        f"WHERE status IN ({','.join('?' * len(statuses))}){session_filter}{archived} "
        "ORDER BY task_id"
    )
    review: list[str] = []
    processing: list[str] = []
    for task_id, status, origin, card_json in conn.execute(sql, params):
        owner = origin if isinstance(origin, str) and origin else _card_origin(card_json)
        if owner != session_id:
            continue
        bucket = review if str(status) in STOP_REVIEW_STATUSES else processing
        bucket.append(str(task_id))
    return review, processing


def _shell_arg(value: str) -> str:
    if _PLAIN_SHELL_ARG.match(value):
        return value
    return shlex.quote(value)


def _listed(task_ids: list[str]) -> str:
    shown = ", ".join(_clip(task_id, 80) for task_id in task_ids[:STOP_LISTED_TASKS_MAX])
    extra = len(task_ids) - STOP_LISTED_TASKS_MAX
    return shown + (f" (+{extra} more)" if extra > 0 else "")


WATCHER_MODULE = "aiworkhub.manager_callback_watch"


def _aiworkhub_package_parent(root: str | Path | None) -> str:
    """The directory that must be on PYTHONPATH for ``import aiworkhub`` to work.

    The running interpreter's own imported package wins (``dirname`` of the
    package directory).  This module is also copied byte-for-byte into
    ``.claude/hooks`` where ``aiworkhub`` may not import; there the target
    repository's ``src`` is the parent when it holds the package, else ``""``.
    """

    package = sys.modules.get("aiworkhub")
    paths = list(getattr(package, "__path__", None) or [])
    if not paths:
        try:
            import importlib.util

            spec = importlib.util.find_spec("aiworkhub")
        except (ImportError, ValueError):
            spec = None
        paths = list(getattr(spec, "submodule_search_locations", None) or [])
    if paths:
        return Path(paths[0]).resolve().parent.as_posix()
    if root is not None:
        source = Path(root) / "src"
        if (source / "aiworkhub" / "__init__.py").is_file():
            return source.as_posix()
    # The extension-launched hook process carries the bundled runtime on its own
    # PYTHONPATH; a directory there that holds ``aiworkhub/`` is the parent.
    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if entry and (Path(entry) / "aiworkhub" / "__init__.py").is_file():
            return Path(entry).resolve().as_posix()
    return ""


def module_launcher(
    module: str, root: str | Path | None = None
) -> tuple[list[str], dict[str, str]]:
    """``(argv_prefix, env)`` that run ``python -m <module>`` of the aiworkhub package.

    Always the running server's interpreter plus a PYTHONPATH naming the
    package parent: a bare ``python`` is not guaranteed to see ``aiworkhub``.
    """

    python = Path(sys.executable).as_posix() if sys.executable else "python"
    parent = _aiworkhub_package_parent(root)
    return [python, "-m", module], ({"PYTHONPATH": parent} if parent else {})


def _stable_module_launcher(module: str) -> tuple[list[str], dict[str, str]] | None:
    """NF-2026-02592: ``(argv_prefix, {})`` through the generation-independent entry.

    The entry is ``runtime_generation.ensure_stable_entry()`` -- a copy of the
    one pointer reader that lives beside ``runtime/current.json``, outside every
    generation directory -- so the command resolves the current generation
    when it starts and survives a hot swap.  None for a source checkout (no
    pointer) or where ``aiworkhub`` is not importable (the byte-pinned
    ``.claude/hooks`` copy): the caller keeps the generation-bound launcher.
    """

    try:
        import importlib

        runtime_generation = importlib.import_module("aiworkhub.runtime_generation")
    except ImportError:
        return None
    entry = runtime_generation.ensure_stable_entry()
    if entry is None:
        return None
    python = Path(sys.executable).as_posix() if sys.executable else "python"
    return [python, entry.as_posix(), module], {}


# NF-2026-03359: the server writes its runtime into this marker at every guard
# refresh; a hosted project's hook cannot import ``aiworkhub`` and reads it here.
RUNTIME_MARKER_PARTS = (".aiworkhub", "runtime", "managed_guards.json")
RUNTIME_ENTRY_NAME = "aiworkhub-runtime-entry.py"
_RUNTIME_MARKER_MAX_BYTES = 64 * 1024
_RUNTIME_MARKER_TEXT_MAX = 4096


def _launcher_usable(argv: list[str], env: dict[str, str]) -> bool:
    """Whether ``(argv, env)`` can start an aiworkhub module (not a bare ``-m`` without PYTHONPATH)."""

    return "PYTHONPATH" in env or argv[1:2] != ["-m"]


def _runtime_marker(root: str | Path) -> dict[str, Any] | None:
    """The marker object of ``root``; None when missing, oversized, malformed or not an object."""

    try:
        with open(Path(root).joinpath(*RUNTIME_MARKER_PARTS), "rb") as handle:
            raw = handle.read(_RUNTIME_MARKER_MAX_BYTES + 1)
        if len(raw) > _RUNTIME_MARKER_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _marker_path(value: object, *, file_name: str = "") -> str:
    """``value`` when it is a bounded absolute path to an existing file; else "".

    ``file_name`` additionally pins the file's own name.
    """

    if not isinstance(value, str) or not 0 < len(value) <= _RUNTIME_MARKER_TEXT_MAX:
        return ""
    try:
        path = Path(value)
        if not os.path.isabs(value) or (file_name and path.name != file_name):
            return ""
        return value if path.is_file() else ""
    except (OSError, ValueError):
        return ""


def _marker_launcher(
    module: str, root: str | Path | None
) -> tuple[list[str], dict[str, str]] | None:
    """``(argv_prefix, env)`` through the runtime the managed marker names, or None.

    The runtime entry first (``[python, entry, module]``, no ``-m``, no
    PYTHONPATH), then the package parent (``-m`` with PYTHONPATH). The marker's
    python is used when that file exists, else this interpreter.
    """

    if root is None:
        return None
    data = _runtime_marker(root)
    if data is None:
        return None
    interpreter = _marker_path(data.get("python")) or sys.executable
    python = Path(interpreter).as_posix() if interpreter else "python"
    entry = _marker_path(data.get("runtime_entry"), file_name=RUNTIME_ENTRY_NAME)
    if entry:
        return [python, Path(entry).as_posix(), module], {}
    parent = data.get("package_parent")
    if isinstance(parent, str) and _marker_path(
        str(Path(parent, "aiworkhub", "__init__.py")) if parent else ""
    ):
        return [python, "-m", module], {"PYTHONPATH": Path(parent).as_posix()}
    return None


def runtime_launcher(
    module: str, root: str | Path | None = None
) -> tuple[list[str], dict[str, str]]:
    """``(argv_prefix, env)`` that start ``module``: the importable package, else the marker's runtime.

    Order: the generation-independent entry, ``-m`` with the package parent,
    then the managed marker's entry and package parent. When none applies the
    bare ``-m`` form comes back, which ``_launcher_usable`` reports as unusable.
    """

    stable = _stable_module_launcher(module)
    if stable is not None:
        return stable
    found = module_launcher(module, root)
    if _launcher_usable(*found):
        return found
    return _marker_launcher(module, root) or found


def hook_launcher(
    module: str,
    root: str | Path | None = None,
    launcher: tuple[list[str], dict[str, str]] | None = None,
) -> tuple[list[str], dict[str, str]] | None:
    """``(argv_prefix, child_env)`` of an aiworkhub module child of this hook, or None.

    ``launcher`` is a ``(argv_prefix, env)`` already chosen by the caller (the
    watcher's); without it ``runtime_launcher`` answers. None when no runtime can
    start the module: the caller fails open.
    """

    argv, extra = launcher if launcher is not None else runtime_launcher(module, root)
    if not _launcher_usable(argv, extra):
        return None
    return list(argv), _module_child_env(extra.get("PYTHONPATH", ""))


def watcher_launcher(root: str | Path | None = None) -> tuple[list[str], dict[str, str]]:
    """``(argv_prefix, env)`` that start the callback watcher module."""

    return runtime_launcher(WATCHER_MODULE, root)


def manager_watch_command(
    root: str | Path | None,
    session_id: str | None,
    *,
    provider: str | None = "claude",
    timeout: int | None = 86400,
    follow: bool = True,
) -> str:
    """The one rendering of every published watcher command.

    ``root``/``session_id``/``provider`` of ``None`` render the unquoted
    placeholders ``<repo>``, ``<manager session id>`` and ``<provider>``;
    ``timeout=None`` omits ``--timeout``.  ``follow`` (the default,
    NF-2026-01197) renders ``--follow``: the watcher stays alive and prints one
    ``callback_pending`` line per new batch instead of exiting on each one;
    ``follow=False`` renders the one-shot form.  The environment is an
    ``NAME=value`` prefix, which POSIX shells and Git Bash (the Claude Bash
    tool) both accept.
    """

    argv, env = watcher_launcher(root)
    if not _launcher_usable(argv, env):
        # Never publish a command already known to fail with ModuleNotFoundError.
        return (
            f"{WATCHER_MODULE} cannot start: aiworkhub is not importable here; set "
            "PYTHONPATH to the directory that contains the aiworkhub package "
            "(the extension's bundled runtime) and start the watcher with that environment"
        )
    words = [f"{name}={_shell_arg(value)}" for name, value in env.items()]
    words.extend(_shell_arg(part) for part in argv)
    words.extend(
        (
            "--repo",
            "<repo>" if root is None else _shell_arg(Path(root).as_posix()),
            "--provider",
            "<provider>" if provider is None else _shell_arg(provider),
            "--origin-thread-id",
            "<manager session id>" if session_id is None else _shell_arg(session_id),
        )
    )
    if follow:
        words.append("--follow")
    if timeout is not None:
        words.extend(("--timeout", str(int(timeout))))
    return " ".join(words)


def claude_callback_contract() -> str:
    """NF-2026-02438: the bootstrap callback line.

    NF-2026-02706: it names no command for the model to run. The managed
    asyncRewake Stop row (``--watch-wake``) arms the wake itself whenever the
    session stops with a card processing, so the model only answers the wake.
    """

    return (
        "call aiworkhub_dispatcher_ensure_started; the managed Stop hook arms the callback "
        "wake itself (an asyncRewake row) whenever you stop while a card you dispatched "
        "is processing, so never start a watcher yourself. When it wakes you with a "
        "pending callback, call aiworkhub_claude_callback_wait, decide each card and "
        "immediately ack"
    )


def _read_session_tasks(
    root: str | Path, session_id: str
) -> tuple[list[str], list[str]] | None:
    """``_session_tasks`` read through a short-lived read-only connection, or None.

    None: no task database, a schema this guard does not know, or any SQLite or
    OS error. Nothing is created when the database is missing.
    """

    db_path = Path(root).joinpath(*TASK_QUEUE_DB_PARTS)
    try:
        if not db_path.is_file():
            return None
        conn = _connect_readonly_db(db_path, _TASK_QUEUE_BUSY_SECONDS)
        try:
            return _session_tasks(conn, session_id)
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return None


def stop_decision(payload: object, root: str | Path) -> str | None:
    """The block reason for a manager Stop, or None to allow it.

    Fails open: ``stop_hook_active``, no session id, a missing database, a
    schema this guard does not know and any SQLite or OS error allow the stop.
    A processing card never blocks when the tree's settings install the
    asyncRewake ``--watch-wake`` row (``watch_wake_armed``) and its wake child can
    start: that row, started by this same Stop, is the wake (NF-2026-02706).
    With no launcher the reason says to wait with ``aiworkhub_claude_callback_wait``
    and carries no command (NF-2026-03359).
    """

    if not isinstance(payload, dict) or payload.get("stop_hook_active"):
        return None
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    tasks = _read_session_tasks(root, session_id)
    if tasks is None:
        return None
    review, processing = tasks
    if review:
        # A card whose accept is running needs no decision; a second accept
        # would answer accept_in_progress (the wake itself stays armed).
        accepting = _accept_in_flight_task_ids(root, datetime.now(timezone.utc))
        review = [task_id for task_id in review if task_id not in accepting]
    if review:
        reason = (
            f"AIWorkHub: {len(review)} card(s) this session dispatched await your review "
            f"decision: {_listed(review)}. Claim them with aiworkhub_claude_callback_wait, "
            "decide each card, then ack the callback before stopping."
        )
        return _clip(reason, STOP_REASON_MAX_CHARS)
    if not processing:
        return None
    launcher = hook_launcher(WATCHER_MODULE, root, watcher_launcher(root))
    if launcher is not None and watch_wake_armed(root):
        return None
    heartbeat = manager_watch_heartbeat_path(root, session_id)
    if _heartbeat_live(heartbeat, datetime.now(timezone.utc)):
        return None
    if launcher is None:
        # No watcher can start from this hook: name no command known to fail.
        reason = (
            f"AIWorkHub: card(s) this session dispatched are processing ({_listed(processing)}) "
            "and no callback watcher can start from this hook. Wait for them with "
            "aiworkhub_claude_callback_wait, decide each card and ack it, then stop."
        )
        return _clip(reason, STOP_REASON_MAX_CHARS)
    reason = (
        f"AIWorkHub: card(s) this session dispatched are processing ({_listed(processing)}) "
        "and no live callback watcher wakes you when they finish. Start it once in the "
        "background under your line monitor (it stays alive across callbacks), then stop: "
        f"{manager_watch_command(root, session_id)}"
    )
    return _clip(reason, STOP_REASON_MAX_CHARS)


def claude_capture_dir(root: str | Path) -> Path:
    """The one directory holding Claude capture cursors and fail-open logs."""

    return Path(root).joinpath(*CLAUDE_CAPTURE_PARTS)


def claude_capture_session_name(session_id: object) -> str:
    """``session_id`` as a cursor/log file stem, or ``""`` when it is malformed.

    Unlike the heartbeat path this never rewrites the id: one that would need
    sanitising is malformed for capture and refused, so two sessions can never
    share a cursor.
    """

    if not isinstance(session_id, str) or len(session_id) > _SESSION_ID_MAX_CHARS:
        return ""
    if _SESSION_ID_UNSAFE.search(session_id) or not session_id.strip("."):
        return ""
    return session_id


def _create_capture_log(path: Path, row: dict[str, object]) -> bool:
    """Write ``row`` as the one line of ``path``; exclusive create makes a rerun a no-op."""

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        return False
    return True


def record_claude_capture_failure(root: str | Path, session_id: object, cause: str) -> bool:
    """Log one fail-open capture failure, at most once per session.

    Written only beneath an already existing ``<root>/.aiworkhub`` (never user
    temp, never a fresh runtime root); exclusive create makes every later
    failure of the same session a no-op. Returns whether a line was written.
    """

    name = claude_capture_session_name(session_id)
    if not name or not Path(root, ".aiworkhub").is_dir():
        return False
    row: dict[str, object] = {
        "cause": str(cause)[:200],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "session_id": name,
    }
    return _create_capture_log(claude_capture_dir(root) / f"{name}.log", row)


def claude_capture_refusal_path(root: str | Path, session_id: object) -> Path | None:
    """The once-per-session refusal log of ``session_id``; None for a malformed id."""

    name = claude_capture_session_name(session_id)
    return claude_capture_dir(root) / CLAUDE_CAPTURE_REFUSAL_DIR / f"{name}.log" if name else None


def _logged_refusal_offset(path: Path) -> int | None:
    """The ``offset`` of the refusal row at ``path``; None when absent or unreadable."""

    try:
        with open(path, "rb") as handle:
            row = json.loads(handle.read(4096))
    except (OSError, ValueError, RecursionError):
        return None
    offset = row.get("offset") if isinstance(row, dict) else None
    return offset if isinstance(offset, int) and not isinstance(offset, bool) else None


def record_claude_capture_refusal(
    root: str | Path, session_id: object, reason: str, offset: int, transcript_bytes: int
) -> bool:
    """Log one capture refusal (NF-2026-02898): one line per session, latest offset.

    The line names the ``reason`` (foreign_repository / missing_cwd /
    malformed_record), the byte ``offset`` of the refusing record and the
    transcript size at refusal, so a refused session is never indistinguishable
    from a captured one. A refusal at the logged offset is a no-op; one at a new
    offset replaces the line atomically (temp file and ``os.replace``), so the
    log never names a stale record. Same placement rule as
    ``record_claude_capture_failure``. Returns whether a line was written.
    """

    path = claude_capture_refusal_path(root, session_id)
    if path is None or not Path(root, ".aiworkhub").is_dir():
        return False
    if _logged_refusal_offset(path) == int(offset):
        return False
    row: dict[str, object] = {
        "offset": int(offset),
        "reason": str(reason)[:200],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "session_id": path.stem,
        "transcript_bytes": int(transcript_bytes),
    }
    temp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
        os.replace(temp, path)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        return False
    return True


# The hook's one window flag, shared by its run and Popen spawns; the hook
# imports nothing from aiworkhub, so it cannot reach platform_io for it.
_HOOK_CHILD_NO_WINDOW: dict[str, int] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _run_hook_child(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    """The hook's one run-to-completion spawn: stdin closed, no console window, never raises on exit code.

    ``subprocess.run`` owns the child: on timeout it kills and reaps it before
    ``TimeoutExpired`` propagates. Every caller passes its own timeout, env and
    output disposition.
    """

    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        check=False,
        **_HOOK_CHILD_NO_WINDOW,
        **kwargs,
    )


def _module_child_env(package_parent: str) -> dict[str, str]:
    """The environment of an ``-m aiworkhub...`` child of this hook."""

    # The package parent goes first; an inherited PYTHONPATH (the host's own
    # site hooks) is kept after it rather than dropped.
    inherited = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        # Under ``-m`` the cwd (the hosted project) would be sys.path[0], ahead
        # of PYTHONPATH, so a project with its own top-level ``aiworkhub``
        # package would shadow ours. 3.11+ drops that entry; older ignore it.
        "PYTHONSAFEPATH": "1",
    }
    # The runtime entry sets its own path: with it ``package_parent`` is "" and
    # only an inherited value is kept, never an empty variable.
    joined = os.pathsep.join(part for part in (package_parent, inherited) if part)
    if joined:
        env["PYTHONPATH"] = joined
    else:
        env.pop("PYTHONPATH", None)
    return env


def run_claude_stop_capture(payload: object, root: str | Path) -> str:
    """Run the bounded Claude Context Graph capture child; return its outcome name.

    Runs before the Stop decision and never raises or writes to stdout, so the
    hook's own output is byte-identical whatever the child does. Nothing runs
    without a string ``transcript_path``, a well-formed ``session_id`` and an
    existing ``<root>/.aiworkhub``. An unimportable package, a timeout and a
    nonzero exit are logged once per session (``record_claude_capture_failure``).
    The child bounds itself at ``CLAUDE_CAPTURE_RUN_SECONDS``; the timeout here
    is only the backstop that kills and reaps it.
    """

    try:
        if not isinstance(payload, dict):
            return "skipped"
        session_id = payload.get("session_id")
        transcript = payload.get("transcript_path")
        if not isinstance(transcript, str) or not transcript.strip():
            return "skipped"
        if not claude_capture_session_name(session_id) or not Path(root, ".aiworkhub").is_dir():
            return "skipped"
        launch = hook_launcher(CLAUDE_CAPTURE_MODULE, root)
        if launch is None:
            record_claude_capture_failure(root, session_id, "package_not_importable")
            return "package_not_importable"
        argv, child_env = launch
        # ``--x=value``: a value that starts with a dash stays a value.
        argv = [
            *argv,
            f"--repo={Path(root).as_posix()}",
            f"--transcript={transcript}",
            f"--session-id={session_id}",
        ]
        try:
            completed = _run_hook_child(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=child_env,
                timeout=CLAUDE_CAPTURE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            record_claude_capture_failure(root, session_id, "timeout")
            return "timeout"
        except OSError as exc:
            record_claude_capture_failure(root, session_id, f"spawn_failed:{type(exc).__name__}")
            return "spawn_failed"
        if completed.returncode != 0:
            record_claude_capture_failure(root, session_id, f"exit_{completed.returncode}")
            return "failed"
        return "ran"
    except Exception:
        return "error"


def _stop_main() -> int:
    """``--stop``: print one Stop-hook block decision or nothing; always 0."""

    try:
        payload = _read_payload()
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
        root = os.environ.get("CLAUDE_PROJECT_DIR") or (cwd if isinstance(cwd, str) else "")
        run_claude_stop_capture(payload, root or os.getcwd())
        reason = stop_decision(payload, root or os.getcwd())
        if reason is None:
            return 0
        sys.stdout.write(json.dumps({"decision": "block", "reason": reason}) + "\n")
        sys.stdout.flush()
    except Exception:
        return 0
    return 0


# --- The asyncRewake callback wake: the second managed Stop row (NF-2026-02706) ---
#
# Claude Code runs an ``async`` + ``asyncRewake`` Stop hook without waiting for
# it, and its exit 2 wakes the idle session with its stderr. Every Stop starts
# a fresh process, so ``--watch-wake`` self-dedupes on the session's watcher
# heartbeat and holds that heartbeat while it waits. The callback predicate
# stays in its owner (``callback_store.peek_claimable_callback``): the wait is
# one ``manager_callback_watch --no-heartbeat`` child, never callback SQL here.

WATCH_WAKE_FLAG = "--watch-wake"
# The settings row's ``timeout``: Claude Code kills the hook after it.
WATCH_WAKE_TIMEOUT_SECONDS = 3600
# The hook's own deadline is the timeout less this margin, so the near-timeout
# decision runs before the kill; the child is told to stop one margin earlier.
WATCH_WAKE_MARGIN_SECONDS = 30.0
# Heartbeat refresh and session re-check cadence while the child waits.
WATCH_WAKE_POLL_SECONDS = 5.0
WATCH_WAKE_PROVIDER = "claude"
WATCH_WAKE_EXIT = 2
# manager_callback_watch exit codes the wait understands; anything else is an error.
_WATCH_CHILD_OUTCOMES = {0: "pending", 3: "timeout"}
_SETTINGS_MAX_BYTES = 1 << 20


def watch_wake_armed(root: str | Path) -> bool:
    """Whether ``<root>/.claude/settings.json`` installs the asyncRewake ``--watch-wake`` Stop row.

    Missing, unreadable, oversized or malformed settings are not armed, so the
    Stop guard keeps its older remediation rather than assuming a wake exists.
    """

    try:
        with open(Path(root, ".claude", "settings.json"), "rb") as handle:
            raw = handle.read(_SETTINGS_MAX_BYTES + 1)
        if len(raw) > _SETTINGS_MAX_BYTES:
            return False
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    rows = hooks.get("Stop") if isinstance(hooks, dict) else None
    for row in rows if isinstance(rows, list) else ():
        nested = row.get("hooks") if isinstance(row, dict) else None
        for item in nested if isinstance(nested, list) else ():
            if (
                isinstance(item, dict)
                and item.get("asyncRewake") is True
                and WATCH_WAKE_FLAG in str(item.get("command") or "")
            ):
                return True
    return False


def watch_wake_child(
    root: str | Path, session_id: str, timeout_seconds: float
) -> tuple[list[str], dict[str, str]] | None:
    """``(argv, env)`` of the one-shot peek child for this Claude session, or None.

    None when the aiworkhub package is not importable here (fail open). The
    child peeks this session's route only (``WATCH_WAKE_PROVIDER`` plus the
    session id), so another session's or provider's callback never wakes it.
    ``--x=value``: a value that starts with a dash stays a value.
    """

    launch = hook_launcher(WATCHER_MODULE, root, watcher_launcher(root))
    if launch is None:
        return None
    argv, env = launch
    return [
        *argv,
        f"--repo={Path(root).as_posix()}",
        f"--provider={WATCH_WAKE_PROVIDER}",
        f"--origin-thread-id={session_id}",
        f"--timeout={max(1.0, float(timeout_seconds)):g}",
        "--no-heartbeat",
    ], env


def _wait_watch_child(
    child: tuple[list[str], dict[str, str]],
    heartbeat: Path,
    deadline: float,
    root: str | Path,
    session_id: str,
) -> str:
    """Run the peek child to an outcome: pending, timeout, idle or error.

    The child is owned by this frame: it is killed and reaped on every exit.
    Between waits the heartbeat is refreshed and the session re-read; a session
    with no processing or review card left is ``idle``. An unreadable task
    queue is no observation, never idle.
    """

    argv, env = child
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        **_HOOK_CHILD_NO_WINDOW,
    ) as proc:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout"
                try:
                    code = proc.wait(timeout=min(WATCH_WAKE_POLL_SECONDS, remaining))
                except subprocess.TimeoutExpired:
                    write_manager_watch_heartbeat(
                        heartbeat, WATCH_WAKE_POLL_SECONDS, WATCH_WAKE_PROVIDER
                    )
                    tasks = _read_session_tasks(root, session_id)
                    if tasks is not None and not (tasks[0] or tasks[1]):
                        return "idle"
                    continue
                return _WATCH_CHILD_OUTCOMES.get(code, "error")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def watch_wake(payload: object, root: str | Path) -> str | None:
    """The one stderr line that wakes this session (exit 2), or None (exit 0).

    Exits at once, holding nothing, when the payload has no session id, the
    session dispatched no processing or review card, or a live watcher
    heartbeat already exists for it. Otherwise it holds the session heartbeat
    while the peek child waits and releases it on every path. A pending callback
    wakes; at the deadline it wakes only while cards are still processing.
    """

    if not isinstance(payload, dict):
        return None
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    tasks = _read_session_tasks(root, session_id)
    if tasks is None or not (tasks[0] or tasks[1]):
        return None
    heartbeat = manager_watch_heartbeat_path(root, session_id)
    if heartbeat is None or _heartbeat_live(heartbeat, datetime.now(timezone.utc)):
        return None
    child = watch_wake_child(
        root, session_id, WATCH_WAKE_TIMEOUT_SECONDS - 2 * WATCH_WAKE_MARGIN_SECONDS
    )
    if child is None:
        return None
    deadline = time.monotonic() + WATCH_WAKE_TIMEOUT_SECONDS - WATCH_WAKE_MARGIN_SECONDS
    try:
        write_manager_watch_heartbeat(heartbeat, WATCH_WAKE_POLL_SECONDS, WATCH_WAKE_PROVIDER)
        outcome = _wait_watch_child(child, heartbeat, deadline, root, session_id)
    finally:
        remove_manager_watch_heartbeat(heartbeat)
    if outcome == "pending":
        return (
            "AIWorkHub: a callback for a card this session dispatched is pending; call "
            "aiworkhub_claude_callback_wait, decide each card, then ack the callback."
        )
    if outcome != "timeout":
        return None
    tasks = _read_session_tasks(root, session_id)
    if tasks is None or not tasks[1]:
        return None
    return _clip(
        f"AIWorkHub: card(s) this session dispatched are still processing "
        f"({_listed(tasks[1])}); stop again and the Stop hook re-arms the callback wake.",
        STOP_REASON_MAX_CHARS,
    )


def _watch_wake_main() -> int:
    """``--watch-wake``: exit 2 with one stderr line to wake the session, else 0 silently."""

    try:
        payload = _read_payload()
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
        root = os.environ.get("CLAUDE_PROJECT_DIR") or (cwd if isinstance(cwd, str) else "")
        line = watch_wake(payload, root or os.getcwd())
        if line is None:
            return 0
        sys.stderr.write(" ".join(line.split()) + "\n")
        sys.stderr.flush()
    except Exception:
        return 0
    return WATCH_WAKE_EXIT


# --- Compaction rehydration: the SessionStart(compact) reminder plus the manager brief ---

REHYDRATE_MODULE = "aiworkhub.compact_rehydrate"
# The whole additionalContext one compaction reminder may carry, in UTF-8 bytes.
REHYDRATE_MAX_BYTES = 8 * 1024
# Well under Claude Code's 10 s hook budget, so a slow brief still leaves the
# hook time to print the plain reminder.
REHYDRATE_TIMEOUT_SECONDS = 5.0
_REHYDRATE_HEAD = "## handoff\n"


def reminder_text() -> str:
    """The plain post-compaction reminder: ``REMINDER``, the deferral advice, the select line."""

    # Advice, not a step: these everyday tools are deferred; the line stays copyable.
    return (
        REMINDER
        + "\nThese everyday manager tools are deferred: load one only when about to call it,"
        " several in one ToolSearch.\n"
        + "ToolSearch select:" + ",".join(MANAGER_TOOLSEARCH_SELECT_NAMES) + "\n"
    )


def rehydrate_budget() -> int:
    """UTF-8 bytes left for the brief once the reminder and its separator line are in."""

    return REHYDRATE_MAX_BYTES - len(reminder_text().encode("utf-8")) - 1


def rehydrate_brief(root: str | Path, session_id: str = "") -> str | None:
    """The brief ``python -m aiworkhub.compact_rehydrate`` prints for ``root``, or None.

    ``session_id`` is the compacted session's own id: the only session whose
    handoff the brief may carry; without it the brief carries none (NF-2026-02730).
    The launcher is ``hook_launcher``'s: the importable package, else the managed marker's runtime.
    Fails open to None: no task database, an unimportable package, a timeout, a
    nonzero exit, and output that is empty, not UTF-8, not a brief or over budget.
    """

    budget = rehydrate_budget()
    if not Path(root).joinpath(*TASK_QUEUE_DB_PARTS).is_file():
        return None
    launch = hook_launcher(REHYDRATE_MODULE, root)
    if launch is None:
        return None
    prefix, child_env = launch
    argv = [*prefix, "--repo", str(root), "--max-bytes", str(budget)]
    if session_id:
        # One ``=`` token: an id starting with "-" is never read as an option.
        argv.append(f"--origin-session={session_id}")
    try:
        # _run_hook_child (subprocess.run) owns the child: on timeout it kills and reaps it.
        proc = _run_hook_child(
            argv,
            capture_output=True,
            timeout=REHYDRATE_TIMEOUT_SECONDS,
            env=child_env,
            cwd=str(root),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        brief = proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not brief.startswith(_REHYDRATE_HEAD) or len(proc.stdout) > budget:
        return None
    return brief


def _session_start_payload() -> dict[str, Any]:
    """The SessionStart payload, or {} when the input carries none."""

    try:
        # A hand-run ``--reminder`` on a terminal has no payload to wait for.
        if sys.stdin.isatty():
            return {}
        payload = _read_payload()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _payload_session_id(payload: dict[str, Any] | None = None) -> str:
    """The SessionStart payload's ``session_id``, or "" when the input names none."""

    if payload is None:
        payload = _session_start_payload()
    session_id = payload.get("session_id")
    return session_id if isinstance(session_id, str) else ""


def run_claude_capture_reconcile(payload: object, root: str | Path) -> str:
    """Run the bounded transcript-directory reconciler child; return its outcome name.

    NF-2026-02898: a session that ended by /clear, compaction, resume or a
    timed-out last Stop never had its tail captured by the Stop hook. On a
    SessionStart whose ``source`` is in ``CLAUDE_RECONCILE_SOURCES`` this runs
    ``python -m aiworkhub.claude_capture_reconciler`` over the directory that
    holds the payload's ``transcript_path``, newest transcript first, so the
    previous session's tail is stored. Never raises or writes to stdout; the
    child bounds itself at ``CLAUDE_RECONCILE_RUN_SECONDS`` and the timeout is
    the backstop that kills and reaps it.
    """

    try:
        if not isinstance(payload, dict) or payload.get("source") not in CLAUDE_RECONCILE_SOURCES:
            return "skipped"
        transcript = payload.get("transcript_path")
        if not isinstance(transcript, str) or not transcript.strip() or "\x00" in transcript:
            return "skipped"
        if not Path(root, ".aiworkhub").is_dir():
            return "skipped"
        launch = hook_launcher(CLAUDE_RECONCILE_MODULE, root)
        if launch is None:
            return "package_not_importable"
        argv, child_env = launch
        directory = Path(os.path.expanduser(transcript)).parent
        # ``--x=value``: a value that starts with a dash stays a value.
        argv = [
            *argv,
            f"--repo={Path(root).as_posix()}",
            f"--transcript-dir={directory}",
            "--order=newest",
            f"--max-seconds={CLAUDE_RECONCILE_RUN_SECONDS:g}",
        ]
        try:
            completed = _run_hook_child(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=child_env,
                timeout=CLAUDE_RECONCILE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return "timeout"
        except OSError:
            return "spawn_failed"
        return "ran" if completed.returncode == 0 else "failed"
    except Exception:
        return "error"


def _reminder_main() -> int:
    """``--reminder``: one SessionStart object carrying reminder + brief, else the plain text.

    Before the brief, a compact/clear/resume SessionStart reconciles the
    transcript directory (``run_claude_capture_reconcile``).
    """

    plain = reminder_text()
    payload = _session_start_payload()
    session_id = _payload_session_id(payload)
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    run_claude_capture_reconcile(payload, root)
    try:
        brief = rehydrate_brief(root, session_id)
    except Exception:
        brief = None
    if brief is None:
        sys.stdout.write(plain)
        sys.stdout.flush()
        return 0
    _emit({"hookEventName": "SessionStart", "additionalContext": plain + "\n" + brief})
    return 0


# --- The manager's PreCompact hook: a short, bounded compaction summary (NF-2026-03175) ---
#
# Claude Code adds this hook's plain stdout to the compaction instructions
# (keep it well under 10 000 characters); its exit 2 would BLOCK compaction, so
# ``--precompact`` never returns anything but 0. The previous summary is kept in
# a repo file and only its path travels forward, so a summary never grows by
# copying the one before it. Standalone and stdlib-only like the rest of this
# file, so the transcript record shape is read here, not imported from
# ``context_capture``.

# The one limit the new summary is told to respect.
PRECOMPACT_SUMMARY_MAX_CHARS = 20_000
PRECOMPACT_SUMMARY_KEEP = 3
PRECOMPACT_SUMMARY_DIR_PARTS = (".aiworkhub", "runtime", "compact_summaries")
_PRECOMPACT_TAIL_MAX_BYTES = 8 << 20
_PRECOMPACT_SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _precompact_instructions(previous: str) -> str:
    """The plain-text compaction instructions; ``previous`` is a repo-relative path or ""."""

    lines = [
        "AIWorkHub manager compaction rules:",
        f"- The new summary has at most {PRECOMPACT_SUMMARY_MAX_CHARS} characters.",
        "- Keep running work with its ids, open decisions, unanswered owner messages,"
        " standing owner constraints and the next step.",
        "- Drop tool output, reasoning and finished threads.",
        "- Never copy the previous summary forward.",
    ]
    if previous:
        lines.append(
            f"- The full previous summary is in {previous}; the new summary must name that path."
        )
    return "\n".join(lines) + "\n"


def _precompact_message_text(record: dict[str, Any]) -> str:
    """The completed text blocks of one transcript record's message, joined."""

    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"].strip()
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "\n\n".join(part for part in parts if part)


def _precompact_last_summary(transcript_path: object) -> str:
    """The text of the LAST ``isCompactSummary`` record in the transcript's final 8 MiB, or "".

    Read from the end, so a long manager transcript costs one bounded read; a
    record that starts before that window is not seen. A line that is not JSON
    is skipped.
    """

    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return ""
    with open(os.path.expanduser(transcript_path), "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - _PRECOMPACT_TAIL_MAX_BYTES)
        handle.seek(start)
        data = handle.read(_PRECOMPACT_TAIL_MAX_BYTES)
    lines = data.split(b"\n")
    if start > 0:
        del lines[0]  # cut by the window: not a whole record
    for line in reversed(lines):
        if b"isCompactSummary" not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("isCompactSummary") is not True:
            continue
        text = _precompact_message_text(record)
        if text:
            return text
    return ""


def _precompact_store(root: str, session_id: object, text: str) -> str:
    """Write ``text`` as the session's newest summary file; return its repo-relative path.

    "" when ``session_id`` is not a plain token. The newest file with the same
    bytes is reused, a new one goes through a temp file and ``os.replace``, and
    only the newest ``PRECOMPACT_SUMMARY_KEEP`` files stay.
    """

    if not isinstance(session_id, str) or _PRECOMPACT_SESSION_TOKEN.fullmatch(session_id) is None:
        return ""
    data = text.encode("utf-8")
    parts = (*PRECOMPACT_SUMMARY_DIR_PARTS, session_id)
    folder = Path(root, *parts)
    folder.mkdir(parents=True, exist_ok=True)
    # Fixed-width UTC stamps: name order is time order.
    known = sorted(p.name for p in folder.glob("*.md") if p.is_file())
    if known and (folder / known[-1]).read_bytes() == data:
        return "/".join((*parts, known[-1]))
    moment = datetime.now(timezone.utc)
    name = ""
    for _ in range(1000):
        name = moment.strftime("%Y%m%dT%H%M%S%fZ") + ".md"
        if not known or name > known[-1]:
            break
        moment += timedelta(microseconds=1)
    else:
        return ""
    tmp = folder / f".{name}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, folder / name)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    for old in [*known, name][:-PRECOMPACT_SUMMARY_KEEP]:
        try:
            (folder / old).unlink()
        except OSError:
            pass
    return "/".join((*parts, name))


def _precompact_main() -> int:
    """``--precompact``: print the manager's compaction instructions; always exit 0."""

    try:
        payload = _session_start_payload()
        transcript = payload.get("transcript_path")
        if _in_request_worktree(
            os.environ.get("CLAUDE_PROJECT_DIR"), payload.get("cwd"), transcript
        ):
            return 0
        if _session_mcp_seat(transcript) != "manager":
            return 0
    except Exception:
        return 0
    previous = ""
    try:
        cwd = payload.get("cwd")
        root = os.environ.get("CLAUDE_PROJECT_DIR") or (cwd if isinstance(cwd, str) else "")
        summary = _precompact_last_summary(transcript)
        if summary:
            previous = _precompact_store(root or os.getcwd(), payload.get("session_id"), summary)
    except Exception:
        previous = ""
    for text in (_precompact_instructions(previous), _precompact_instructions("")):
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
            break
        except Exception:
            continue
    return 0


MCP_ABSENT_HINT = (
    "AIWorkHub MCP tools are not loaded in this session; "
    "restart/reload the session to load them."
)
DENY_RESTART_HINT = (
    "If the AIWorkHub MCP tools are not loaded in this session, "
    "restart/reload the session to load them."
)
# Built-in raw discovery tools judged by the place they search: Grep by R1,
# Glob by R2 (``_discovery_tool_verdict``, NF-2026-02669).
_DISCOVERY_TOOLS = frozenset({"Grep", "Glob"})
# Rules whose deny is a "use the AIWorkHub MCP tool instead" redirect (Source
# Graph for R1-R5, the semantic editor for R6/R7). Only these relax when the
# session has no AIWorkHub MCP; R8 (another session's scratch) is not a
# redirect and denies regardless.
_MCP_REDIRECT_RULES = frozenset({"R1", "R2", "R3", "R4", "R5", "R6", "R7"})
# Any MCP tool name of an AIWorkHub server: ``mcp__AIWorkHub__aiworkhub_*`` for
# the manager, ``mcp__aiworkhub_worker_ai_tools__*`` for a worker (the group).
_AIWORKHUB_MCP_NAME = re.compile(
    rb"mcp__[A-Za-z0-9_-]{0,64}?aiworkhub(_worker_)?", re.IGNORECASE
)
# The first AIWorkHub tool name in a transcript names the seat; a manager that
# later quotes a worker tool name stays a manager. A launched worker is told
# apart by where it runs (``_in_request_worktree``), not by its transcript.
_TRANSCRIPT_CHUNK_BYTES = 1 << 20
_TRANSCRIPT_SCAN_MAX_BYTES = 64 << 20
_TRANSCRIPT_OVERLAP_BYTES = 128
_REQUEST_WORKTREE_PARTS = (".aiworkhub", "runtime", "worktrees")


def _in_request_worktree(*paths: object) -> bool:
    """True when any path has the parts ``.aiworkhub/runtime/worktrees`` in a row.

    Parts are compared case-insensitively with ``/`` and ``\\`` both accepted;
    no file system access. A non-string or empty value is ignored.
    """

    width = len(_REQUEST_WORKTREE_PARTS)
    for value in paths:
        if not isinstance(value, str) or not value.strip():
            continue
        parts = [part.lower() for part in re.split(r"[\\/]+", value) if part]
        for start in range(len(parts) - width + 1):
            if tuple(parts[start : start + width]) == _REQUEST_WORKTREE_PARTS:
                return True
    return False


def _session_mcp_seat(transcript_path: object) -> str:
    """Which AIWorkHub MCP this session has: ``manager``, ``worker``, ``absent`` or ``unknown``.

    The signal is the session's own Claude Code transcript (``transcript_path``
    from the hook input): once the host has offered the session an AIWorkHub
    MCP tool (a deferred-tool listing, a ToolSearch result) or the session has
    called one, its ``mcp__<server>__`` name is in that file. It is bound to the
    session by construction, needs no marker anyone must remember to write, and
    a guard installed mid-session (NF-2026-01014) sees exactly what the session
    can use. The first hit decides and the scan stops there, so a manager that
    later quotes a worker tool name stays a manager and at most the chunk of the
    first hit is read; the scan reads at most ``_TRANSCRIPT_SCAN_MAX_BYTES``.
    A worker prompt may quote a manager tool name first, so the hooks that must
    stay silent for workers decide by ``_in_request_worktree`` before this scan.

    ``unknown``: a missing, empty or non-string ``transcript_path``, a path that
    does not exist, any ``OSError`` while reading, and a scan that hits its byte
    cap without an answer. ``absent`` needs a transcript read to its end.
    """

    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return "unknown"
    try:
        with open(os.path.expanduser(transcript_path), "rb") as handle:
            tail = b""
            scanned = 0
            while scanned < _TRANSCRIPT_SCAN_MAX_BYTES:
                chunk = handle.read(_TRANSCRIPT_CHUNK_BYTES)
                if not chunk:
                    return "absent"
                scanned += len(chunk)
                window = tail + chunk
                hit = _AIWORKHUB_MCP_NAME.search(window)
                if hit is not None:
                    if len(window) - hit.end() < len(b"_worker_"):
                        # The chunk may end inside the server name: finish it.
                        window += handle.read(len(b"_worker_"))
                        hit = _AIWORKHUB_MCP_NAME.search(window) or hit
                    return "worker" if hit.group(1) else "manager"
                tail = window[-_TRANSCRIPT_OVERLAP_BYTES:]
    except OSError:
        return "unknown"
    return "unknown"  # the byte cap was reached without a hit


def aiworkhub_mcp_loaded(transcript_path: object) -> bool:
    """False only when this session's readable transcript names no AIWorkHub MCP tool.

    Unknown is never "absent" (``_session_mcp_seat``): it counts as loaded, so
    the guard keeps its old deny behaviour. Only a transcript read to its end
    without an AIWorkHub MCP reference relaxes the redirect rules.
    """

    return _session_mcp_seat(transcript_path) != "absent"


def _emit(output: dict[str, object]) -> None:
    sys.stdout.write(json.dumps({"hookSpecificOutput": output}) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    """Hook entry point. Returns 0 so a guard failure never blocks a tool call.

    The one exception is ``--watch-wake`` (NF-2026-02706), an asyncRewake Stop
    hook that is never in a tool call's path: its exit 2 is the wake.

    The single decision point: a match of a rule whose deny redirects to an
    AIWorkHub MCP tool (``_MCP_REDIRECT_RULES``) is denied only when this session
    can use those tools (``aiworkhub_mcp_loaded``); otherwise the call is allowed
    with ``additionalContext`` carrying ``MCP_ABSENT_HINT``. Any other rule (R8)
    denies regardless. Every deny reason ends with ``DENY_RESTART_HINT``.
    """

    args = sys.argv[1:] if argv is None else list(argv)
    held: list[_Context] = []  # this run's one policy and membership, closed in ``finally``
    try:
        if "--reminder" in args:
            return _reminder_main()
        if "--precompact" in args:
            return _precompact_main()
        if WATCH_WAKE_FLAG in args:
            return _watch_wake_main()
        if "--stop" in args:
            return _stop_main()
        payload = _read_payload()
        if not isinstance(payload, dict):
            return 0
        root = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        tool_name = payload.get("tool_name")
        verdict = _evaluate(
            tool_name,
            payload.get("tool_input"),
            root,
            payload.get("cwd"),
            session_id=payload.get("session_id"),
            held=held,
        )
        # Built-in Grep/Glob are judged by path (R1/R2), so an allowed one --
        # an unindexed, gitignored or outside target -- needs no restart hint.
        redirect = verdict is not None and verdict[0] in _MCP_REDIRECT_RULES
        if redirect and not aiworkhub_mcp_loaded(payload.get("transcript_path")):
            _emit({"hookEventName": "PreToolUse", "additionalContext": MCP_ABSENT_HINT})
            return 0
        if verdict is None:
            # NF-2026-02903: an allowed shell command a recipe covers stays
            # allowed; it only gains an advisory hint and one count-only row.
            # The hint names a manager-only tool and the log counts manager hand
            # commands, so a worker or MCP-less session gets neither.
            match = hand_command_match(tool_name, payload.get("tool_input")) or scratch_reader_match(
                tool_name,
                payload.get("tool_input"),
                root,
                payload.get("cwd"),
                policy=held[0].policy if held else None,
                membership=held[0].membership if held else None,
            )
            if (
                match is not None
                and Path(root, ".aiworkhub").is_dir()
                and (
                    "worker"
                    if _in_request_worktree(
                        root, payload.get("cwd"), payload.get("transcript_path")
                    )
                    else _session_mcp_seat(payload.get("transcript_path"))
                )
                not in ("worker", "absent")
            ):
                _record_hand_command(root, match)
                _emit({"hookEventName": "PreToolUse", "additionalContext": recipe_gate_hint(match)})
            return 0
        rule, reason, target = verdict
        _record_denial(root, rule, tool_name, target, payload.get("session_id"))
        _emit({
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason + " " + DENY_RESTART_HINT,
        })
    except Exception:
        return 0
    finally:
        for context in held:
            context.membership.close()
    return 0


__all__ = [
    "DEFAULT_EXCLUDE_GLOBS",
    "EXCLUDED_DIRS",
    "HAND_COMMAND_CLASSES",
    "SCRATCH_READER_CLASS",
    "SCRATCH_READER_RECIPE_ID",
    "scratch_reader_match",
    "HEARTBEAT_STALE_FACTOR",
    "RECIPE_GATE_HAND_COMMANDS_PARTS",
    "hand_command_match",
    "recipe_gate_hint",
    "INDEXED_FILENAMES",
    "INDEXED_SUFFIXES",
    "IndexPolicy",
    "MANAGER_WATCH_PARTS",
    "READ_LIMIT_CEILING",
    "REASON_MAX_CHARS",
    "REMINDER",
    "REMINDER_MAX_BYTES",
    "SCRATCH_DIR",
    "SOURCE_GRAPH_DB_PARTS",
    "STOP_LISTED_TASKS_MAX",
    "STOP_PROCESSING_STATUSES",
    "STOP_REASON_MAX_CHARS",
    "STOP_REVIEW_STATUSES",
    "SourceGraphMembership",
    "TASK_QUEUE_DB_PARTS",
    "UNINDEXED_STATUSES",
    "WATCH_WAKE_FLAG",
    "WATCH_WAKE_TIMEOUT_SECONDS",
    "decide",
    "remove_manager_watch_heartbeat",
    "watch_wake",
    "watch_wake_armed",
    "watch_wake_child",
    "write_manager_watch_heartbeat",
    "glob_ignored",
    "index_admits",
    "is_nested_linked_worktree_dir",
    "load_index_policy",
    "policy_exclusion",
    "main",
    "manager_watch_command",
    "manager_watch_heartbeat_path",
    "stop_decision",
    "under_include_root",
]


if __name__ == "__main__":
    raise SystemExit(main())
