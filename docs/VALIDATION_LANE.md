# Validation lane: what a validation command may write

A card's `validation` rows run **inside the sandbox** (on Windows, the
request's own AppContainer, offline, no capability SIDs). This page lists
exactly which paths such a row can write, and when a build has to move to the
host lane instead.

## The writable set

| Path | Access | Notes |
| --- | --- | --- |
| Worktree root (the request directory) | `read_execute` | Never writable, whatever `allowed_writes` says. |
| Request `HOME` (`HOME`, `USERPROFILE`) | `modify` | Revoked when the launch closes. |
| Request temp (`TMP`, `TEMP`) | `modify` | Revoked when the launch closes. Only request-scoped paths inside a sandbox root are granted (`windows_appcontainer.request_scoped_grants`). |
| dotnet `obj`/`bin` | via `HOME` | `dotnet build/test/restore/publish/run` is rewritten to `--artifacts-path <HOME>/dotnet-artifacts`, and NuGet/APPDATA state goes to `HOME` too (`worker_workspace_appcontainer_dotnet`). |
| One CMake/Ninja build dir | `modify`, revocable | Only when every condition below holds (NF-2026-02516). |

Nothing else gains write access. In particular, **`allowed_writes` alone does
not grant validation-time writes.** `allowed_writes` is the scope the *worker*
may change and promote. It does not grant the validation command anything.

## The CMake build-dir grant

For a validation row of the form

- `cmake -B <dir> ...` / `cmake -S <src> -B <dir> ...`
- `cmake --build <dir> ...`
- `cmake --preset <name>`, `cmake --build --preset <name>`,
  `cmake --workflow --preset <name>` (the configure preset's `binaryDir`,
  read from `CMakePresets.json` / `CMakeUserPresets.json` and their
  `include`s, with `inherits` followed and `${sourceDir}` / `${presetName}`
  expanded)
- `ninja -C <dir> ...`
- `ctest --preset <name>` (or `--preset=<name>`): the test preset's
  `configurePreset` `binaryDir` gets the same grant as `cmake --build --preset`
  (an unresolvable test preset grants nothing);
- `ctest --test-dir <dir>` (or `--test-dir=<dir>`): `<dir>` gets the same grant,
  under the same conditions, as `cmake --build <dir>`; `--test-dir` wins over
  `--preset` when both are given;
- a plain `ctest` (neither option) whose working directory holds a
  `CMakeCache.txt` or `CTestTestfile.cmake`: that directory, unless it is the
  worktree root (which gets nothing and no receipt);

the lane resolves that row's build output directory
(`worker_workspace_appcontainer_cmake.resolve_build_output_dir`) and grants it
`modify` **only when all of these hold**:

1. it resolves **strictly under the worktree**. The worktree root itself is
   refused, and so is any path that escapes the tree. `.git` is refused under
   every name Windows reads as `.git`: `.git.`, `.git `, `.GIT`,
   `.git::$INDEX_ALLOCATION` and an 8.3 `GIT~1`;
2. an `allowed_writes` **glob covers what lands beneath it** (e.g. `out/**`).
   A bare directory entry such as `out/gnu` covers nothing beneath it, and the
   grant is refused;
3. it is **gitignored** in the worktree (`git check-ignore` from the host,
   with system/global config and fsmonitor off), **and git tracks nothing at
   or beneath it** (`git ls-files` with a literal, case-folded pathspec is
   empty). An ignore rule says nothing about files already tracked there;
4. **no component** between the worktree and the dir is a symlink, junction or
   other reparse point.

Preset files are read by the host, so they are confined too. Each `include`
resolves against the including file's directory. An include that is absolute
or drive-qualified (`/x.json`, `C:x.json`, `\\server\share\x.json`), any
preset file whose symlink-resolved path leaves the source tree (e.g.
`../outside.json`), an include cycle, and nesting more than 8 includes deep
are all refused as `preset_include_refused`. They are never skipped.

The host then pre-creates the directory and checks every component again
before granting it. The grant is revoked when the launch closes, like `HOME`
and temp. Because the directory is gitignored and holds no tracked file,
nothing written there is part of the candidate's changed-file set or its
promotion.

If any condition fails, or the build dir cannot be resolved (a missing or
malformed preset file, an unknown macro such as `$env{...}`, an in-source
configure, a missing `binaryDir`), **no grant is added**. The row's validation
record then carries
`validation_output_dir: {"path": ..., "granted": false, "reason":
"validation_output_dir_not_granted:<reason>"}`. Here `<reason>` is one of:

| `<reason>` | Meaning | `path` |
| --- | --- | --- |
| `unresolved` | no build dir could be pinned down | `null` |
| `preset_include_refused` | a preset include broke the confinement above | `null` |
| `outside_worktree` | the dir escapes the worktree (or is on another drive) | `null` |
| `worktree_root` | the dir is the worktree root itself | `null` |
| `git_metadata` | the dir is `.git` or beneath it, under any alias | `null` |
| `link_component` | a component is a symlink, junction or reparse point | the dir |
| `not_in_allowed_writes` | no `allowed_writes` glob covers beneath it | the dir |
| `not_gitignored` | git does not ignore it | the dir |
| `tracked_files` | git tracks a file at or beneath it | the dir |
| `gitignore_unverifiable` | host git could not answer | the dir |
| `create_failed` | the host could not pre-create it (lane only) | the dir |

A granted dir is recorded with `"granted": true` and `"reason": null`.

Commands other than these cmake/ninja/ctest forms (`cmake -E`,
`cmake -P`, `cmake --version`, `ninja` without `-C`, a plain `ctest` whose
working directory is not a CMake build tree or is the worktree root, every
other command) are unchanged: they get no extra grant and no receipt field.
`ninja` keeps only its **last** `-C`, relative to the command's working directory, so
`ninja -C out -C n` builds in `n`.

## Preflight

`python -m aiworkhub.recipes.preflight_card_winnability --task-id ID` asks the
same owner, against the canonical tree. A cmake or `ninja -C` row whose output
dir fails a condition above becomes exactly one blocker
(`OutputDirDecision.blocker()`):

- `validation_output_denied:<path>` (e.g. `validation_output_denied:out/gnu`)
  when the dir was pinned inside the tree. This covers `link_component`,
  `not_in_allowed_writes`, `not_gitignored`, `tracked_files` and
  `gitignore_unverifiable`;
- `validation_output_denied:<reason>` when it was not:
  `validation_output_denied:unresolved`,
  `validation_output_denied:preset_include_refused`,
  `validation_output_denied:outside_worktree`,
  `validation_output_denied:worktree_root` or
  `validation_output_denied:git_metadata`.

A crash of the check itself is `validation_outputs_unverifiable:<ExceptionName>`.
Each denied row's entry in `validation_outputs_denied` carries `path`, `reason`
and a hint naming this page and the host lane. To make such a card winnable,
either

- put the build dir under a covering `allowed_writes` glob **and** in
  `.gitignore` (for the hosted case: `out/**` and `out/`), with nothing tracked
  beneath it, or
- move the build to the host lane (below).

## Ninja inside the sandbox

A stock `ninja.exe` creates its subprocess pipe as `\\.\pipe\ninja_pid<pid>_sp<p>`,
and an AppContainer may only create `\\.\pipe\LOCAL\*`, so it used to die with
`ninja: fatal: CreateNamedPipe: Access is denied` (NF-2026-03064). Ninja rows
now run inside the AppContainer:

- For a row that builds with Ninja (`-G Ninja...`, a cached or preset Ninja
  generator, `CMAKE_GENERATOR=Ninja`, or a `ninja` head), the lane takes the
  ninja the row resolves on its own `PATH` (links such as WinGet `Links`
  resolved) and makes a private copy in which that one format string is
  replaced by the same-length, NUL-padded `\\.\pipe\LOCAL\nj%lu_%p`. Nothing
  else in the file changes.
- The copy lives at
  `<repo>/.aiworkhub/runtime/ninja-local-pipe/<sha256 of the source>/ninja.exe`.
  It is written once per source digest (temporary name in that directory,
  then an atomic rename), reused by every later row, and the installed
  `ninja.exe` is only ever read. Its path never changes, so the
  `CMAKE_MAKE_PROGRAM` a configure caches stays valid for `cmake --build`.
- That directory, which holds nothing but the copy, is put **first on the
  row's `PATH`** and granted `read_execute` for the launch. The row's argv is
  never edited. Rows that do not use Ninja keep exactly the `PATH`, grants and
  argv they had.
- A ninja that already uses a `\\.\pipe\LOCAL\` name is used as is.

A Ninja row is still refused before spawn as `ninja_named_pipe_appcontainer`
(the refusal names `ninja_from=<cause>` and the remedy) when the ninja it
would really run is not a LOCAL-pipe one:

| `ninja_from` | Cause | Remedy |
| --- | --- | --- |
| `path` | no ninja on `PATH`, or its format string does not occur exactly once (so no copy could be made) | put a stock ninja 1.12/1.13 first on `PATH`, or use the host lane |
| `define` | `-DCMAKE_MAKE_PROGRAM` names another ninja | drop the `-D` |
| `preset` | the configure preset's `cacheVariables.CMAKE_MAKE_PROGRAM` names another ninja (or the preset cannot be resolved) | drop it from the preset |
| `cmake_cache` | an existing `CMakeCache.txt` caches another ninja | delete the build directory and configure again |
| `argv` | the row runs a ninja by path | run bare `ninja` |

The other ways out still work: a Makefiles generator (`-G "MinGW Makefiles"`
with `mingw32-make`, or `-G "NMake Makefiles"`), or the host lane.

## Build width

A Makefiles generator compiles one file at a time unless a width is named. Every
validation row therefore gets `CMAKE_BUILD_PARALLEL_LEVEL`, in every sandbox:

- A `cmake --build` row gets the cores that are idle when it starts, less a
  headroom, within the host's memory bound. On a busy host that is one heavy
  slot's share.
- Any other row, such as a script that starts CMake itself, gets the fixed share.
- `-j`/`--parallel` on the command, `jobs` in the build preset, and a value set
  by the row or by the row's registered toolchain win over it.

`CTEST_PARALLEL_LEVEL` is not set, because a project's tests may share files.
MinGW Make's job server works inside an AppContainer: 48 C++ files took 92 s at
the old width of one and 19 s at eight.

## Compiler cache

Every validation run starts from a fresh worktree, so a native project is
compiled again at finalization, after each rework and at accept. With a
registered [ccache](https://ccache.dev) the later runs take the objects of the
earlier ones (NF-2026-02097). On a hosted C++ project with 540 compilations the
build took 106 s cold and 50 s from the cache of another worktree.

ccache is not shipped with AIWorkHub. Register it once: in the repository's
`.aiworkhub/config/toolchains.json`, or for every repository on the machine in
`~/.config/aiworkhub/toolchains.json` (see [Getting started](GETTING_STARTED.md)):

```json
{
  "schema_id": "aiworkhub.toolchains.v1",
  "toolchains": {
    "ccache": {
      "executables": ["ccache"],
      "roots": ["D:/tools/ccache"],
      "path_prepend": ["D:/tools/ccache"],
      "env": {}
    }
  }
}
```

- Rows need no change: CMake reads `CMAKE_C_COMPILER_LAUNCHER` and
  `CMAKE_CXX_COMPILER_LAUNCHER` from the environment when it configures.
- A row that ran compilations reports `compiler_cache: {hits, misses}`. A
  `cmake --build` row without a cache reports
  `{status: off, reason: ccache_not_registered}`.
- A command never writes a shared store. It reads the accepted entries and
  writes to its own scratch. What a sealed candidate compiled is kept for that
  request only, and its accept makes the entries readable for every later run.
  An unreviewed candidate therefore cannot plant an object in another card's
  build.
- The accepted store is `.aiworkhub/runtime/compiler-cache/accepted`, trimmed to
  5 GB at an accept. Entries of a candidate that no accept took are deleted
  after seven days. The directory can be deleted at any time.
- `CCACHE_BASEDIR` makes the paths of the worktree relative, so two worktrees
  share entries. `__FILE__` is then relative too: a test that finds its data
  through `__FILE__` should use a path from the build system instead.
- A row that sets a `CCACHE_*` variable or a compiler launcher itself is left
  alone. To switch the cache off for one repository, register `ccache` there
  with `"env": {"CCACHE_DISABLE": "1"}`.
- Only a registered ccache works in an AppContainer, which may not start
  programs from other directories. sccache is not supported: its server outlives
  the run.

## LLVM compilers inside the sandbox

An LLVM driver (`clang`, `clang++`, or llvm-mingw's `gcc.exe`/`g++.exe`
wrappers around `clang-<N>.exe`) expands its own path at startup. Each
8.3-shaped component in that path, such as `Users`, has to be listed in its
parent directory. An AppContainer may not list `C:\` or a profile ancestor, so
the driver prints `<path>: Permission denied` and exits 1. A row that would
start such a driver is refused before spawn as `llvm_long_path_appcontainer`,
and the refusal names the tool and the parent it cannot list (NF-2026-02670).

The first default-named compiler on `PATH` is not always the one CMake picks
(NF-2026-03066). For a `cmake` configure that names no compiler, the lane
starts from what CMake would find: no `-DCMAKE_C_COMPILER`/`-DCMAKE_CXX_COMPILER`,
no `CC`/`CXX`, no preset value and no `CMakeCache.txt`, so CMake falls back to
its default names (`gcc`, `cc`, `clang`; `g++`, `c++`, `clang++`) on `PATH`.
If that compiler is an LLVM driver the container cannot start, the lane:

- removes the `PATH` entry where that compiler was found, for this row only,
  so CMake finds the next one. It repeats this at most once per `PATH` entry.
  The row's argv is never edited;
- records the removed directories in the row result as
  `llvm_path_skipped: [<dir>, ...]`. A row with nothing removed has no such
  field.

The row is still refused by name as `llvm_long_path_appcontainer` before
spawn, with `PATH` unchanged, when:

| Case | Why |
| --- | --- |
| the unstartable compiler was selected explicitly: a `-D` define, `CC`/`CXX`, a configure preset that sets a compiler (or a preset that cannot be resolved), an existing `CMakeCache.txt`, or the row's own command head | the row asked for that compiler, so no other one is substituted |
| no startable compiler is left on `PATH` for C or C++ | removing more entries would only turn the refusal into CMake's "no compiler found" |
| the entry also holds `cmake`, `ctest` or `ninja` | the row needs that directory |
| removing the entry would change what an explicitly named tool resolves to (e.g. `CC=gcc` with no `CXX`) | an explicit choice is never redirected |

Remedies: run the build in the host lane (`host_commands`), drop the explicit
selection so a startable compiler on `PATH` is used, or install the toolchain
under `Program Files` or in a directory whose own name is not 8.3-shaped.

## A refused row is final

Every refusal before spawn (`ninja_named_pipe_appcontainer`,
`llvm_long_path_appcontainer`, `flutter_dart_appcontainer_unsupported`, and
every other `AppContainerError`) ends the row at once as
`windows_appcontainer_validation_launch_failed:<reason>: <detail>`. No other
sandbox launches the row a second time, and no switch enables a fallback.
Every row that does run records `sandbox_rung: "appcontainer"`.

## When to use `host_commands`

Use the host lane (the card's `host_commands`: argv lists run by the host
validation stage, outside the AppContainer) for build-heavy cards, e.g.
C++/Qt (CMake configure + build of a large tree, toolchains that need named
pipes or system-wide state) or C# solutions beyond what the dotnet rewrite
covers. Also use it whenever the build writes somewhere other than one
gitignored build dir: the source tree, an in-source configure, a
`$env{}`-based `binaryDir`. Keep the sandboxed `validation` rows for checks
that only read the tree and write to `HOME`/temp.

## Flutter and Dart rows are refused

A sandboxed `validation` row whose command head is `flutter` or `dart` is
refused before anything is granted or spawned, with reason
`flutter_dart_appcontainer_unsupported` (NF-2026-03067). The head is
`argv[0]`, or what a `cmd /c` or the lane's `python -c` TEMP trampoline runs.
It matches bare, with `.bat`/`.cmd`/`.exe`, or as an absolute path,
case-insensitively. A path or argument that merely contains the word (e.g.
`python tools/dart_check.py`) is not refused.

Why: inside any AppContainer, `GetFinalPathNameByHandle` and `GetLongPathName`
fail with error 5 for every path, and Dart canonicalises paths through them.
No file grant can fix that, so the lane plans no SDK grant, no `PUB_CACHE` and
no `FLUTTER_ALREADY_LOCKED`. Before this refusal, such a row hung on the SDK
lockfile until the row backstop. Put `flutter analyze`, `flutter test`,
`dart analyze` and similar rows in the card's `host_commands` instead.

## The changed-file list

A row cannot ask git which files the candidate changed: inside the sandbox the
worktree's `.git` file names a host admin directory that is not exposed. So the
host asks once per validation call and tells every row through one variable,
`AWH_CHANGED_PATHS_FILE`: the path of a text file in the request's private
scratch (UTF-8, LF, one repo-relative POSIX path per line). Each row gets its
own file. A project whose test runner can select the affected tests reads it.

The list is **everything that differs from the base commit** the worktree is
pinned to: modified, added, deleted and untracked (not ignored) paths. It is a
superset on purpose: a predecessor's retained files on a rework and a dirty
seeded file are in it, because a list that is too short makes a project skip
tests.

An **absent variable means: run everything.** It is absent when nothing differs
from the base, when the base commit is unknown, when git fails or times out,
when a path contains a line break, or when the file cannot be created
exclusively (an existing file or link at that path is never written through).
A value the row declares itself (`AWH_CHANGED_PATHS_FILE=x cmd`) is kept, and
an inherited value from the worker's own process environment never reaches a
row. `lane:` rows are unchanged.

## The whole suite in idle time

A card runs the tests selected for it, so a test that nobody selected can stay
red on the main branch. A project can let AIWorkHub run its whole suite on the
latest commit while nothing else runs. Create
`.aiworkhub/config/post_land_suite.json`:

```json
{
  "commands": [
    {
      "name": "tests",
      "argv": ["python", "-m", "pytest", "-q", "-n", "4"],
      "files": ["tests/test_*.py"]
    }
  ],
  "settle_seconds": 300,
  "chunk_files": 40
}
```

- The command runs without a shell, in a separate tree that holds only the
  tracked files of the commit. Give an interpreter from an untracked folder
  such as `.venv` by its absolute path.
- With `files` the matching tracked files are appended to the command in groups
  of `chunk_files`. Without it the command runs once.
- The run starts when no card and no accept is running and the last commit is
  older than `settle_seconds`. It stops before the next group when work arrives
  and continues later.
- The result is in `.aiworkhub/runtime/post_land_suite/last.json`. For a pytest
  command with `files`, every test that was not red in the previous run is
  traced to the commit that broke it, and each such commit gets one NeedFix. The
  first run has nothing to compare with.
