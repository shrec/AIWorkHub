# Getting Started

This walks through installing AIWorkHub, initializing a repository, and
running your first task, both through the VS Code extension (recommended)
and headless (CLI-only MCP client).

## 1. Install

### VS Code (recommended)

Install
[AIWorkHub from the VS Code Marketplace](https://marketplace.visualstudio.com/items?itemName=IvaneChkheidze.aiworkhub)
or download a versioned VSIX from the
[GitHub Releases page](https://github.com/shrec/AIWorkHub/releases) when those
channels list a current build. The version of the source in this repository is
in `pyproject.toml`; the Marketplace and GitHub Releases are separate channels
and can list an older build.
To build a development VSIX locally:

```bash
npm --prefix vscode-extension install
npm --prefix vscode-extension test
npm --prefix vscode-extension run package
code --install-extension vscode-extension/dist/aiworkhub-<version>.vsix
```

The extension kind is `workspace`: under Remote-SSH it installs and runs on
the remote host, not locally, so no port forwarding or local Python install
is needed on the client machine. On plain Linux/WSL/Windows the same VSIX
runs unmodified -- there is no host-specific path anywhere in the extension
or the Python runtime. Packaged assets resolve from extension/global storage,
while repository authority always resolves from the active workspace.

### Headless (any MCP-capable client)

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

Point any MCP-capable client (Claude Code, Codex, etc.) at
`python3 -m aiworkhub.server` with `AIWORKHUB_REPO=/path/to/checkout` in its
environment (see the `README.md` "MCP Client Config" example).

## 2. Init Repo

AIWorkHub never assumes a repository is already provisioned. The first time
you open the dashboard against a repository, `aiworkhub_dashboard_health`
reports `storage.ready=false` with `not_initialized=true`, and the Webview
shows a single **Initialize AIWorkHub** action. In a headless MCP client,
call the `aiworkhub_dashboard_initialize` tool instead.

Either path calls the same bounded, idempotent bootstrap
(`repository_bootstrap.initialize_repository_full`), which creates/repairs
in the target repository:

- `.aiworkhub/project.json` -- the repository manifest (identity, schema
  version)
- `.aiworkhub/config/storage.json` -- the storage registry
- `.aiworkhub/tasking/task_queue.sqlite` -- a fresh, schema-only canonical
  task queue (never imports or deletes a legacy database)
- `.aiworkhub/sessions/`, `.aiworkhub/memory/`, `.aiworkhub/kb/` -- durable
  Session Manager / AI Memory / KB directories
- the Source Graph database directory

Running Init Repo again on an already-initialized repository is a no-op
that reports what already exists; it never overwrites a manifest with a
mismatched `repo_id`.

### Linked dependency directories

Card trees hold tracked files only, so an installed dependency directory is
absent from them. `node_modules` and `vendor` are linked in automatically;
to link others (ESP-IDF `managed_components`, `vcpkg_installed`, a local SDK
checkout), name them in the canonical repository's
`.aiworkhub/config/project.json`:

```json
{
  "linked_dirs": ["managed_components", "third_party/sdk"]
}
```

At most 32 repo-relative POSIX directories: no absolute path, no `..`, no
`.git`, no `.aiworkhub`, no glob. A directory is linked only when it is a real,
git-ignored, untracked directory in the repository and absent from the tree;
a bad value makes the link step skip with
`dependency_tree_config_invalid:<reason>`. Without the setting nothing
changes. The setting is always read from the canonical repository, never from
a card tree.

Limit: sandboxed commands can only read the directory. A command run on the
host lane that installs into it writes into the repository's own copy.

### Validation inputs and the native build seed

A tracked `.aiworkhub/validation_inputs.json` (schema
`aiworkhub.validation_inputs.v1`) tells AIWorkHub what a card tree needs
beyond the files the card names. `include` is required and lists repo-relative
globs of git-ignored files every card tree needs (test fixtures, for example).
`native_exclude` is optional and lists repo-relative globs of tracked files
that a native build never reads.

A card whose validation runs a native build driver (`cmake`, `ctest`, `make`,
`cargo`, ...) is seeded with every tracked file of its build root. A large
tracked data folder no build reads makes every card tree that big, so name it:

```json
{
  "schema_id": "aiworkhub.validation_inputs.v1",
  "include": [],
  "native_exclude": ["eval/**", "docs/media/*.mp4"]
}
```

A project that needs only the exclusion writes `"include": []`. At most 256
`native_exclude` entries, each a repo-relative POSIX glob: no absolute path or
drive, no `..`, no private (dot-prefixed) path. Matching is per path segment:
`*` stays inside one segment, `**` spans any number of segments. Without the
file, or without the key, nothing changes, and a card with no native build row
never reads the key.

The exclusion applies only to that whole-tree seed. A file the card itself
names (`allowed_writes`, `read_first`, an input a validation row names, an
`include` match) is still seeded even when a pattern matches it.

Do not exclude a folder the build does read: the build row then fails in the
card tree because the files are missing.

A git-ignored file that a failed validation row names (`cannot open
data/lex.jsonl`) and that the canonical repository has but the tree lacks is
found and remembered automatically: it is copied into the tree, the row repeats
once and the file is carried from the start by later trees (the record shows
`validation_inputs_hydrated`). Tracked, secret and private files are never
copied this way, and neither is a file in a build directory (a CMake build
tree, a tagged cache, `bin`, `build`, `debug`, `obj`, `out`, `release`,
`target`): the build writes it. Naming such files in `include` makes this
permanent and shared.

### Toolchain registry

Validation commands run inside the worker sandbox, which only reaches
compilers in system trees. To let validation use a compiler installed
anywhere else (an SDK, a vendored LLVM, a CUDA toolkit), register it in the
canonical repository's `.aiworkhub/config/toolchains.json` with schema
`aiworkhub.toolchains.v1`. Init Repo does not create this file, because
AIWorkHub cannot know which SDKs a project needs or where a machine keeps
them: writing it is part of setting up the project, and the project's
manager does it before the first card. While no registry exists the manager
bootstrap says so; a project that needs no extra toolchain records that with
an empty `"toolchains": {}`. An entry is also the sandbox permission: its
directories become readable to validation at launch. Each entry names
the bare `executables` it provides and the absolute `roots` they live
under (outside the repository); `path_prepend` (absolute directories put
in front of `PATH` for that command only) and `env` (extra variables;
`{request_temp}` expands to the request's temp directory) are optional.
A minimal valid document:

```json
{
  "schema_id": "aiworkhub.toolchains.v1",
  "toolchains": {
    "llvm": {
      "executables": ["clang", "clang++"],
      "roots": ["C:/Tools/LLVM"],
      "path_prepend": ["C:/Tools/LLVM/bin"],
      "env": {"LLVM_HOME": "C:/Tools/LLVM"}
    }
  }
}
```

`aiworkhub_manager_bootstrap` (`repository_rules.toolchain_registry`) and
`aiworkhub_environment_preflight` (`toolchain_registry`) report whether the
file is absent, valid (with per-toolchain reachability from a stat-only
probe) or invalid (with the refusal reason, e.g.
`toolchain_registry_invalid:schema_id_mismatch`). A row whose reason starts with
`skipped_for_other_commands:` names a folder that only the toolchain's own
commands can use, for example one inside a `.git` or `.aiworkhub` folder.

This file is not the root `aiworkhub.toolchain.json`: that one is a
toolchain *requirements* declaration, and it is the file recipe seeding's
`declares_toolchain` reads, so `declares_toolchain` can be false while
`.aiworkhub/config/toolchains.json` exists and is valid.

The machine file registers an SDK once for every repository, on any OS and
under any user profile. It is `~/.config/aiworkhub/toolchains.json` (the
directory of the coordinator token file), or the file named by the
environment variable `AIWORKHUB_TOOLCHAINS_FILE`. It has the same schema
`aiworkhub.toolchains.v1`, the same limits and the same checks as the
repository file. AIWorkHub only reads it; it never creates or writes it, and
a worker process never reads it (a worker has another `HOME`), so the
coordinator merges it before the registry is sealed for the worker.

Merge order: the repository file wins. Entries are united by toolchain id;
when both files use the same id the repository entry is used, and an
executable the repository registers is dropped from the machine entries (an
entry left with no executable disappears), so the same executable in two
ids across the two files never refuses. Inside one file it still does.
An invalid machine file refuses like an invalid repository file and names
its own path, so you know which one to fix.

Two tokens are expanded by the coordinator in `roots`, `path_prepend` and
`env` values of either file, before the registry is sealed:

- `{home}` is the coordinator user's home directory.
- `{env:NAME}` is the value of the coordinator's environment variable
  `NAME`. An unset or empty variable refuses with
  `toolchain_registry_invalid:env_variable_unset:NAME:<file>`.

`{request_temp}` is not expanded here: it stays late-bound to each request's
temp directory. A path is validated after expansion: absolute, outside the
repository, never writable by the container.

Every registered entry reaches every sandboxed validation row, on Windows
(AppContainer) and on Linux (Landlock, bubblewrap), not only rows whose first
word is a registered executable. When a row's first word is registered, its
own entry comes first (its `path_prepend`, then its roots), then the other
entries' directories, then the ambient `PATH`, so a tool it spawns by bare
name comes from its registered root. When it is not (python, pytest, npm, a
system tool), the ambient `PATH` comes first and the registered directories
follow, so a registered `python` or `git` never shadows the row's own. Another
entry's variables are set only when the row does not set them already, and a
variable two entries disagree on is set by neither. An entry other than the
row's own never fails a row: a directory that is missing, writable by the
container, a volume root, the home directory or a secret directory is left
out and named under `toolchain_skipped` in the row's evidence.

Qt:

```json
{
  "schema_id": "aiworkhub.toolchains.v1",
  "toolchains": {
    "qt": {
      "executables": ["qmake", "windeployqt"],
      "roots": ["{home}/Qt/6.7.0/msvc2019_64"],
      "path_prepend": ["{home}/Qt/6.7.0/msvc2019_64/bin"],
      "env": {"QTDIR": "{home}/Qt/6.7.0/msvc2019_64"}
    }
  }
}
```

Android / Gradle (a read-only dependency cache, a writable Gradle home under
the request's temp directory):

```json
{
  "schema_id": "aiworkhub.toolchains.v1",
  "toolchains": {
    "android": {
      "executables": ["gradle", "adb"],
      "roots": ["{env:ANDROID_HOME}", "{home}/.gradle/caches"],
      "path_prepend": ["{env:ANDROID_HOME}/platform-tools"],
      "env": {
        "ANDROID_HOME": "{env:ANDROID_HOME}",
        "GRADLE_RO_DEP_CACHE": "{home}/.gradle/caches",
        "GRADLE_USER_HOME": "{request_temp}/gradle"
      }
    }
  }
}
```

PlatformIO:

```json
{
  "schema_id": "aiworkhub.toolchains.v1",
  "toolchains": {
    "platformio": {
      "executables": ["pio", "platformio"],
      "roots": ["{home}/.platformio"],
      "path_prepend": ["{home}/.platformio/penv/bin"],
      "env": {"PLATFORMIO_CORE_DIR": "{home}/.platformio"}
    }
  }
}
```

Cargo:

```json
{
  "schema_id": "aiworkhub.toolchains.v1",
  "toolchains": {
    "rust": {
      "executables": ["cargo", "rustc"],
      "roots": ["{home}/.cargo", "{home}/.rustup"],
      "path_prepend": ["{home}/.cargo/bin"],
      "env": {"CARGO_HOME": "{home}/.cargo", "RUSTUP_HOME": "{home}/.rustup"}
    }
  }
}
```

`registry_status` names each entry's `source` (`repository` or `machine`).

## 3. Multi-repository isolation

Every opened repository gets its own `.aiworkhub/` state and its own MCP
stdio child process. Nothing is shared across repositories: switching the
active repository (`AIWorkHub: Select Repository`) stops the previous
child and starts a fresh one bound to the newly selected repository's
`AIWORKHUB_REPO_ROOT`. There is no cross-repository database, cache, or
task queue.

## 4. Source Graph, Session Manager, AI Memory, KB

These four context surfaces live inside each repository's own
`.aiworkhub/` directory and are what a launched worker reads before
touching code:

- **Source Graph** -- repository-local code index queried by
  `aiworkhub_task_show`/worker context bundles instead of ad hoc `grep`.
  Python is AST-indexed. PHP, C/C++/CUDA/OpenCL/Metal, JavaScript/TypeScript,
  Rust, Go, Java, C#, Dart, SQL and CMake have conservative semantic adapters;
  other registered families have truthful file-level evidence. An empty source
  set reports `empty`, not `ready`. See [Source Graph](SOURCE_GRAPH.md).
- **Session Manager** -- a running ledger of the current session so a
  worker (or the next one) can reconstruct exactly what happened.
- **AI Memory** -- durable cross-session knowledge (decisions,
  observations, fixes).
- **KB** -- structured project facts (architecture decisions, invariants,
  known bugs) with FTS5 search.

A code task's worker context bundle reports honest hit counts, bytes, and
hashes for each of these sections rather than claiming injected context was
consumed.

## 5. Attach and verify a manager chat

Open a **new** model chat after repository initialization or an AIWorkHub
upgrade. MCP tools are discovered when the chat runtime starts; an already
open chat can legitimately retain an older tool schema and server version.

Paste this first:

```text
Use AIWorkHub as the manager for the currently bound repository.
First call aiworkhub_manager_bootstrap, then verify repository identity,
manager route, callback health, Source Graph readiness and model preflight.
Recover relevant Session Manager state and make one bounded AI Memory query.
Do not edit files, create tasks or launch workers yet. Report what is ready,
what is degraded, and which repository you are authorized to manage.
```

The manager must report:

- the exact repository path and repository ID shown by the dashboard;
- `role=manager` and a verified manager route;
- callback health for that repository;
- Source Graph freshness/coverage, including any unsupported or disabled
  language family;
- visible editor models and ready execution routes as separate populations;
- any real blocker, without treating optional route absence as a global block.

Stop if the chat has no AIWorkHub tools, is bound to another repository, or
reports `worker_or_unverified_client`. Use **AIWorkHub: Restart MCP
Connection**, reselect the repository if necessary, then open a new chat. A
manager must never repair this by directly editing `.aiworkhub` SQLite files,
fabricating a route/thread ID, or copying a task into another repository.

The MCP initialize response carries the mandatory Manager Contract even before
the bootstrap tool is called. `aiworkhub_manager_bootstrap` returns the same
contract as structured data so the model can reason over its startup order,
task state machine, parallelism, callback ownership and recovery rules.

### Claude Code direct-chat behavior

Repository initialization installs a managed `CLAUDE.md` block specifically
for Claude Code. In a new direct Claude chat, no copy/pasted ritual should be
needed for normal code work: Claude is instructed to call
`aiworkhub_manager_bootstrap` before built-in filesystem discovery, verify the
repository/manager route, then begin with
`aiworkhub_manager_source_graph_query` in `focus` or `slice` mode. It must
re-query at implementation, validation, review or rework when the active
boundary changes.

The same short discovery contract is also carried in the MCP initialize
response and manager tool descriptions. This provides a second instruction
surface if a repository's `CLAUDE.md` is stale. Re-running **Initialize
AIWorkHub** is idempotent and refreshes only AIWorkHub's managed block while
preserving owner-authored text outside the markers. Open a new Claude chat
afterward because an existing chat may retain its old instructions and tool
schema.

Built-in `Read` and `Write` are denied on indexed files for every seat,
including the manager. Claude reads through Source Graph instead: `body` for a
symbol, or `file` with an exact `target` and a `START-END` line window
(`bodygrep` returns line numbers). It edits with semantic edit, and `Write`
only creates new files. A bounded `Read` is allowed only after Source Graph
reports that target unsupported/unindexed. If required MCP tools are
unavailable, it must report the connection problem rather than silently
falling back to broad `Grep`/`Glob`/shell discovery.

## 6. Run the first task

Tell the verified manager what outcome you want; you do not need to translate
it into tool calls. This prompt gives the manager an explicit operating mode:

```text
Plan this outcome with AIWorkHub: <describe the change and constraints>.
Inspect the repository with Source Graph, create bounded dependency-aware
task cards with exact acceptance criteria, allowed writes and validation,
then launch every independent non-colliding ready task in parallel on the
best available models. Keep dependent or overlapping work pending. When a
callback arrives, independently review evidence and accept or reject it.
Give me a short progress report after each accepted wave.
```

A normal manager loop is:

1. Read repository/preflight state and query Source Graph for the requested
   work boundary.
2. Create one task card with a stable `task_id`, exact objective, acceptance
   criteria, allowed writes, forbidden paths, required outputs, validation and
   optional dependencies.
3. Choose a ready adapter/model from Workforce and launch that exact card.
4. Monitor bounded Live Output or continue other work until the durable
   callback reports a terminal outcome.
5. Review the task's diff, tests, logs, artifacts and authenticated tool-use
   receipts. Accept only verified evidence; otherwise reject with a precise
   residual disposition.

The canonical state machine is deliberately strict:

| Transition | Contract |
| --- | --- |
| create | Creates or idempotently reconciles one `pending` card. It does not run a model. |
| claim | Selects one dependency-ready card whose write scope does not collide with active work. |
| launch | Starts the exact claimed worker. Only a successful runtime launch may establish `processing`. |
| worker finish | Submits evidence and stops at `review_ready`, or records another truthful terminal substatus such as validation/launch/scope failure. |
| callback | Notifies the repository's current verified manager for every review/terminal category. It does not approve the task. |
| manager finish | Independently verifies and accepts, or rejects with bounded residual work. |

Parallel work is encouraged when cards have satisfied dependencies and
non-overlapping `allowed_writes`. The manager must use the plan/collision and
preflight receipts rather than guessing availability. A pending card never
starts itself, and a worker never accepts its own review.

For an evidence-only inspection that intentionally writes no repository
artifact, set `read_only: true`, `allowed_writes: []` and
`required_outputs: []`. AIWorkHub does not infer read-only intent from empty
lists: omitting the flag fails before provider launch, preventing an accidental
code card from spending tokens on an unpromotable result.

Identical `task_create` retries are safe after an interrupted connection: the
server returns the existing canonical receipt with `created=false`. Reusing a
task id with different content remains an explicit conflict and never
overwrites the first card. After `Transport closed`, query the same task ID
before retrying; a commit may have succeeded even when its response was lost.

## 7. Review, accept and continue

When callbacks arrive, use:

```text
Inspect the completion inbox. For every review-ready task, verify its scoped
diff, declared validation, logs, artifacts and authenticated tool-use receipt.
Accept only evidence that satisfies the card; otherwise reject with an exact
residual. Recompute the dependency DAG and launch the next independent ready
wave. Report accepted, residual, blocked and still-running counts.
```

The originating thread is immutable audit provenance, but callbacks route to
the repository's **current verified manager**. This permits an owner to move
management between chats without sending another repository's results to the
wrong manager.

## 8. Task workers and Live Output

`aiworkhub_task_auto_pickup` claims the next pending task for an exact
runner/topic; `aiworkhub_agent_launch_task` starts the configured local
adapter (Claude Code CLI, Codex CLI, or `deepseek_copilot_cli`) against it,
gated behind both `AIWORKHUB_ALLOW_WRITES=1` and `AIWORKHUB_ALLOW_LAUNCH=1`.
The dashboard's task detail view for a selected, currently-running task
shows **Live Output**: a bounded, incremental read of that one task's
stdout/stderr, never a repository-wide log stream.

## 9. Callback delivery per client

When a claimed task reaches a terminal state (`review_ready`, `blocked`,
`launch_failed`, `validation_failed`, `scope_rejected`, `timed_out`,
`cancelled`), the callback bridge records a durable callback for the
repository's verified manager. Whether a chat is then woken automatically
depends on the client (see [Callback delivery](CALLBACKS.md) for the full
transport/lease/batching contract):

- **Built-in Manager (dashboard Manager chat)**: automatic for every backend,
  Codex models included. Readiness check: bootstrap inside the seat reports
  `provider=manager_chat`, `route_state=ready` and `callback_supported=true`.
- **Claude Code chat**: automatic through the manager mailbox loop below
  (`aiworkhub_claude_callback_wait` / `aiworkhub_claude_callback_ack` remain
  aliases of the provider-neutral tools). Once per session, after bootstrap,
  start
  `python -m aiworkhub.manager_callback_watch --repo <repo> --provider claude --origin-thread-id <manager session id> --follow`
  in the background under the host's line monitor (in Claude Code, the Monitor
  tool streams each stdout line). It stays alive; on each `callback_pending`
  line call `aiworkhub_claude_callback_wait`, then immediately
  `aiworkhub_claude_callback_ack`, with no restart (wake -> wait -> ack). Hosts
  without a line monitor run the one-shot form bootstrap returns as
  `mailbox.watch_argv` (no `--follow`); it exits on each callback and is
  restarted after the ack.
- **Codex VS Code sidebar chat**: inbox only since the Codex mux was retired in
  0.12.85. A `route_pending` route with `codex_thread_id_not_observed` is the
  expected state when Codex does not pass its thread id to the MCP server. The
  chat polls `aiworkhub_task_review_queue` or `aiworkhub_completion_inbox`; use
  the built-in Manager when you want callbacks to drive the loop.
- **OpenCode chat**: the same mailbox loop once its route is verified (see
  [Callback delivery](CALLBACKS.md#opencode-manager-route)); bootstrap then
  reports `provider=opencode` and a `mailbox` block for that session.

The manager mailbox loop (Claude Code and OpenCode) is one bootstrap and one
repeated call:

1. `aiworkhub_manager_bootstrap` returns `mailbox` for the verified route:
   `delivery_mode`, the exact watcher `watch_argv` (plus `watch_env`) for this
   repository, provider and session, and the `wait_tool` / `ack_tool` names.
2. Start `watch_argv` in the background, unchanged. While it runs,
   `aiworkhub_dispatcher_health` reports `mailbox_subscription=subscribed`;
   once it exits it reports `passive_mailbox`.
3. When the watcher exits, call `aiworkhub_manager_callback_wait` with the
   previous reply's `batch_id` / `lease_id` as `ack_batch_id` /
   `ack_lease_id` (empty the first time), handle the batch, and start the
   watcher again.

## 10. Operations and troubleshooting

The dashboard's **Operations** dialog contains KPIs, Tool Use, Storage,
workforce and reliability evidence. Use the bounded last-log row and Logs
viewer before reading host logs directly.

The KPI tab also shows focused semantic-edit evidence when a worker used the
hash-bound replacement protocol. `Replacement / file bytes` and `whole-file
bytes not re-emitted` are deterministic byte-shape measurements. They do not
claim provider-token, monetary, latency or quality savings; those require a
controlled paired baseline with provider usage and validation outcomes.

- **Connecting:** run **AIWorkHub: Restart MCP Connection** once. It replaces
  only AIWorkHub's selected repository child.
- **Chat has no tools:** create a new chat after install/upgrade so MCP
  discovery runs against the current server.
- **Windows has an old `PYTHONPATH`:** current releases migrate AIWorkHub-owned
  Codex config from source/version paths to the packaged host-stable launcher
  automatically. Tool approval subsections are preserved.
- **Model unavailable:** inspect Preflight, authenticate that provider and
  grant VS Code's one-time model consent if requested.
- **Source Graph empty:** verify the repository was initialized, enable the
  relevant language family in Settings and refresh the index.

## 11. Running the tests

```bash
python -m pytest tests/ -v
npm --prefix vscode-extension test
npm --prefix vscode-extension run package
```

See [Publishing](PUBLISHING.md) for the full release preflight and
[Architecture](ARCHITECTURE.md) for how these pieces fit together.
