<div align="center">
  <img src="https://raw.githubusercontent.com/shrec/AIWorkHub/main/vscode-extension/media/aiworkhub-hero.png" alt="AIWorkHub" width="100%">
</div>

# AIWorkHub for VS Code

**One manager AI routes work to worker AIs through task cards, independent review and measured acceptance.**

<div align="center">
  <img src="https://raw.githubusercontent.com/shrec/AIWorkHub/main/docs/assets/demo/aiworkhub-task-review-loop.gif" alt="AIWorkHub task, worker, evidence and review loop" width="100%">
  <br>
  <em>Create a bounded task, launch a model worker, inspect its evidence and accept or rework it.</em>
</div>

## What AIWorkHub is

AIWorkHub is a VS Code extension and MCP server. You talk to one **manager** AI.
It splits your goal into **task cards** and hands each card to a **worker** AI
(Codex, Claude, Copilot-hosted models, DeepSeek, GLM and others). Nothing lands
in your tree until independent review and measured validation accept it.

The extension opens as a retained editor tab and runs one repository-scoped MCP
stdio runtime on the workspace host. It needs no AIWorkHub cloud account, binds
no port and exposes no LAN service unless you start the opt-in WorkHub Mail
listener on a host and port you name.

## How it works

1. **Card.** The manager writes a bounded card: objective, acceptance criteria,
   dependencies, allowed writes and validation.
2. **Isolated worker worktree.** A worker runs the exact card in its own
   worktree with repository-scoped Source Graph, Session, Memory and KB context.
3. **Validation gates.** Mechanical checks and the card's declared tests run
   first.
4. **Reviewer lenses.** Independent correctness, security and code-quality
   reviewers read the candidate; one aggregate decision packet reaches the
   manager. Review automation never accepts or rejects on its own.
5. **Accept or reject.** The manager promotes verified work, or rejects it with
   exact residual work.
6. **NeedFix ledger.** Findings are tracked as NeedFix records until a verified
   fix resolves them.

### Review automation

Automatic quality-review launch moves worker completion through a
system-owned correctness, security, and code-quality chain without
prematurely waking the manager. After every required lens passes, one
authenticated aggregate binds the candidate and reviewer evidence and emits
exactly one manager callback. Review automation never accepts or rejects the
implementation target; the verified manager receives only the completed
decision packet. Legacy review receipts remain compatible without blocking
later chains.

### Architecture at a glance

<div align="center">
  <img src="https://raw.githubusercontent.com/shrec/AIWorkHub/main/docs/assets/aiworkhub-block-diagram.png" alt="AIWorkHub system architecture block diagram" width="100%">
  <br>
  <em>The complete AIWorkHub control plane, execution, evidence and improvement loop.</em>
</div>

<div align="center">
  <img src="https://raw.githubusercontent.com/shrec/AIWorkHub/main/docs/assets/aiworkhub-source-graph-architecture.png" alt="AIWorkHub Source Graph architecture" width="100%">
  <br>
  <em>Incremental Source Graph refresh, index, query, semantic-edit and review-overlay paths.</em>
</div>

## Highlights

- **Multi-provider workforce routing.** Cards go to models by cost and observed
  outcome, not by habit.
- **Source Graph.** A repository-local code index (including Dart) covering
  exactly 35 language/file families, with
  exactly 37 currently exposed bounded Source Graph query modes.
  Workers change hash-verified line ranges through semantic edit instead of
  rewriting whole files.
- **Sandboxed workers.** Worker processes run in a Windows AppContainer or a
  Linux Landlock sandbox with explicit write scopes.
- **NeedFix on the dashboard.** Records are grouped by work state.
- **Callback loop.** A durable callback wakes the verified manager chat when a
  worker reaches review. A callback is a wake-up, not an approval.
- **Release cut.** One ordered, fail-fast run takes a release from checks to a
  tagged build.

### Operational dashboard

The retained dashboard combines the task DAG, live worker output, Review
Inbox, callback health, model readiness, NeedFix records grouped by work state,
Source Graph coverage and bounded viewers for logs, sessions, AI Memory and KB.

<div align="center">
  <img src="https://raw.githubusercontent.com/shrec/AIWorkHub/main/docs/assets/screenshots/aiworkhub-self-hosted-dashboard.png" alt="AIWorkHub repository dashboard" width="100%">
  <br>
  <em>Tasks, callback health, source coverage, context stores, preflight and evidence in one retained editor tab.</em>
</div>

## What's new in 0.13.48

**Fixed**

- AppContainer SID is per repo and adapter, not per request: concurrent same-repo same-adapter workers can reach each other's worktrees (NF-2026-00041)
- Fresh current-head validation_replay template launches provider and cannot recover deterministic mode (NF-2026-00463)
- Cancellation loses initiator and exact mechanical cause across worker routes (NF-2026-00744)
- task_status returns not_found for the 8-character request-id prefix that every other reply displays (NF-2026-01000)
- AppContainer denies lstat on drive root D:\ to node realpathSync: crashes the OpenCode reviewer AND fails pytest neighbour rows that spawn node in the validation sandbox (NF-2026-01171)
- manager_correction cannot rescue a gate false positive: it validates, but the reviewer could_not_inspect blocker from the corrected gate stays (NF-2026-01189)
- GLM/vscode_lm reviewer can hang at request_accepted with no stall detection (NF-2026-02866)
- rework_no_delta deadlocks a card whose only red row is red on base: validation_only_replay is refused with predecessor_gate_missing (NF-2026-03000)
- Sparse validation tree lacks pyproject.toml, so the python-critical-lint gate runs ruff with no project config and fails every such card (NF-2026-03055)
- A platform skipif next to AppContainer env-skips makes a role row "unmeasured": routed_env_skip_explains requires every skipped test to be an environment skip (NF-2026-03056)
- Review chain reports manager_ready with fewer reviewer lenses than accept requires (tier medium at review_ready, high at accept) (NF-2026-03057)
- A manager-launched lens reviewer finishes without waking the manager; the target card waits up to 30 min in review (NF-2026-03058)
- Windows sandbox refuses every Ninja build although ninja runs there from a copy with a LOCAL pipe name (NF-2026-03064)
- ctest --test-dir and plain ctest get no build-dir write grant in the Windows sandbox and fail with rc 8 (NF-2026-03065)
- LLVM refusal is a false positive when an unstartable compiler is only first on PATH, and the restricted-token rung it falls back to never works (NF-2026-03066)
- Flutter and Dart validation rows hang in the Windows sandbox instead of being refused by name and sent to the host lane (NF-2026-03067)
- A Flutter/Dart card cannot be created with its checks only in host_commands, and its sandbox rows are not refused at create time on Windows (NF-2026-03068)
- Host-lane pytest failure reaches the rework worker without its cause: failed_tests is empty and only the last ~1 KB of output is kept (NF-2026-03071)
- Task templates always derive `node --test` for JS/TS tests, which fails in a jest, vitest or mocha repository (NF-2026-03075)
- Cold Source Graph merge commits (with fsync) once per file because `with conn` opens no transaction (NF-2026-03076)
- Recovery grants a validation-only replay for a worker_failed candidate that launch then always refuses, and the card is stranded in pending (NF-2026-03078)
- bodygrep over a sparse candidate/worker worktree answers "complete, 0 hits" while most of the repository was never opened (NF-2026-03080)
- A card that deletes files leaves both reviewers "could_not_inspect" even when they read every other changed file (NF-2026-03081)
- Reconciler idle CPU: accept receipts with optional fields are refused by the NeedFix store, so attribution retries the same ids every 30 s forever (NF-2026-03082)
- Worker supervisor started as a plain script cannot resolve relative imports: every Windows AppContainer launch dies at spawn on current main (NF-2026-03085)
- Worker-lane validation runs at a path so deep that Windows hangs in CreateProcess, and returns only after the client gave up (NF-2026-03086)
- Node test runners that start child processes hang in the Windows sandbox: run a LOCAL-pipe copy of node with a realpath fallback (NF-2026-03087)
- First-contact canary: the room's server has no manager identity and no task database, so --launch-card is refused before any worker (NF-2026-03090)
- Node validation rows fail in the Windows sandbox when a repository has no root package.json and an ancestor directory holds an unreadable one (NF-2026-03092)
- Brief task status drops a card's substatus, so a review_ready card reads as review with no substatus (NF-2026-03093)
- Registered toolchains reach only a validation row whose first word is that tool; python, cmake, ctest and npm rows that spawn it get no PATH, env or read grant, and Linux rows get none at all (NF-2026-03105)
- A source file that is not UTF-8 is invisible to the Source Graph: decode_error_fail_closed drops every symbol of a legacy-encoded PHP, C++, SQL or CMake file (NF-2026-03107)
- Semantic edit refuses every file that is not UTF-8, so a legacy-encoded source can be read but never changed (NF-2026-03108)
- OpenCode and Kilo workers die at start inside the AppContainer: Bun realpath walks to the refused drive root (NF-2026-03115)
- C++ indexing hangs on files with long comment blocks; other languages report the comment as the function's start line and signature (NF-2026-03116)

**Changed**

- Reasoning outcome evidence excludes native CLI routes and currently has no matched effort cohort (NF-2026-00949)
- A read-only worker cannot run pytest (NF-2026-01203)
- Launch pre-claim still costs ~52 s per card on any project: toolchain_authority, workspace_creation, project_context and collision_guard recompute unchanged inputs on every launch (NF-2026-02603)
- A failed CI "Run Python tests" job does not name the failing test outside its raw log; release_ci_watch drafts a NeedFix with only the step name (NF-2026-02657)
- No test-impact selection for CMake/CTest repositories (non-pytest rows always run in full) (NF-2026-02797)
- Reviewer lenses of one candidate never share the prompt cache: each pays a full cold cache write (NF-2026-02816)
- Post-worker chain is serial: required reviewers start only after host validation, and accept re-runs the same tests on unchanged bytes (NF-2026-02833)
- No provider-free replay for an auto-rejected card whose candidate is sealed: only a paid relaunch is possible (NF-2026-03028)
- Host-stage result and row reuse does not see canonical changes to source a test imports (NF-2026-03059)
- Contained Windows worker has no way to run one build target or one test: validation_run accepts only the card's whole declared commands (NF-2026-03061)
- Concurrency risk signal is path-only, so most escalations to high touch no concurrency primitive (NF-2026-03062)
- No runner measures first contact with an unfamiliar repository; the pinned external corpus was never executed (NF-2026-03069)
- A bugfix Flutter/Dart card on a Windows host is refused: host_commands cannot carry validation roles (NF-2026-03072)
- A new repository gets no language match and no suggested check for PHP, Dart/Flutter, .NET, Ruby or PlatformIO (NF-2026-03073)
- First-contact canary stops before a worker runs: no accepted outcome, cost or route is measured on a foreign repository (NF-2026-03074)
- Cold index: cross-file resolution scans every module once per import (grpc 218 s, airflow 601 s, vscode 230 s) (NF-2026-03079)
- Reconciler idle CPU: every 30 s scan re-reads and re-hashes every review chain although no action is pending (NF-2026-03083)
- Dashboard idle CPU: each poll serializes the whole snapshot several times even when nothing changed (NF-2026-03084)
- Repositories with installed npm or Composer dependencies cannot run their own tests: expose node_modules/vendor read-only in every validation tree (NF-2026-03088)
- Source Graph per-file queries walk a whole-repository index because the database has no planner statistics (NF-2026-03089)
- Task creation refuses a card whose read_first is not exactly allowed_writes and does not say which list it expects (NF-2026-03091)
- A whole plan of task cards cannot be created in one call; the decomposition tool only previews and needs an existing code base (NF-2026-03096)
- Recorded lessons and collected knowledge never reach the worker's prompt: the development rules use up the context budget (NF-2026-03098)
- Automatic skill mining on every recorded lesson produces nameless repo-wide skills with harmful one-off rules (NF-2026-03099)
- A bad skill cannot be retired: the retirement report recommends it, but no manager tool performs it (NF-2026-03101)
- Report first-pass, review rounds and cost for cards whose worker got recorded lessons versus held-out cards (NF-2026-03102)
- Toolchain registry is per repository only: a machine's SDKs must be registered again in every repository, with hardcoded absolute paths (NF-2026-03104)
- Only node_modules and vendor reach a card's tree; a repository cannot name its own installed dependency directories (NF-2026-03106)
- An accept refused by a failed test does not say which test failed (NF-2026-03109)
- Held-out provenance ledger: a run JSON whose fitted and held-out data overlap must not pass the quality gate (NF-2026-03110)
- A red CI run on the pushed branch is invisible to the manager and has to be read by hand from the GitHub log (NF-2026-03111)
- The first-contact canary cannot be replayed from a stored artifact and no release runs it (NF-2026-03112)
- Remove the rework session-resume path: it never resumed a session once in 506 rework launches (NF-2026-03117)

## Get started

1. Install from the Marketplace (or install a release VSIX) and open a Git
   repository in VS Code.
2. Run **AIWorkHub: Open Dashboard**. In a multi-root workspace, select the
   repository first.
3. Choose **Initialize AIWorkHub** once. Initialization is explicit and
   idempotent; it creates state only under `.aiworkhub/` and starts the first
   Source Graph index in the background.
4. Open a **new** Codex, Claude or MCP-capable chat afterwards so it discovers
   the runtime tools. For Claude Code, initialization also maintains the
   repository-local `.mcp.json` registration and the AIWorkHub block in
   `CLAUDE.md`.
5. For automatic callbacks use the built-in Manager chat (any backend) or
   Claude Code. A Codex sidebar chat is inbox-only and polls the review queue
   itself; see
   [Callback delivery](https://github.com/shrec/AIWorkHub/blob/main/docs/CALLBACKS.md#manager-transports).
6. Describe the outcome you want. The manager creates cards and launches
   independent, dependency-ready work; inspect the result in **Review** and
   accept or reject it.

### Run your first task

Start a new chat after initialization or upgrade and paste:

```text
Use AIWorkHub as manager for the currently bound repository. Call
aiworkhub_manager_bootstrap first; verify repository identity, manager route,
callback, Source Graph and preflight. Do not edit or launch yet. Report what is
ready and what is degraded.
```

Then describe the outcome normally. Creating a task leaves it `pending`; exact
claim plus launch makes it `processing`; workers stop at `review_ready`;
callbacks wake the current verified manager; and only that manager accepts or
rejects verified evidence.

### Commands

- **AIWorkHub: Open Dashboard** — open or reveal the retained editor tab.
- **AIWorkHub: Select Repository** — bind the dashboard in a multi-root window.
- **AIWorkHub: Refresh Dashboard** — refresh the current repository snapshot.
- **AIWorkHub: Restart MCP Connection** — replace only AIWorkHub's selected
  repository MCP child.

## Models and authentication

AIWorkHub does not proxy credentials. It uses models already authenticated in
the editor or CLI; Preflight reports which routes are ready in this window.

| Runner | Typical adapter | Requirement |
| --- | --- | --- |
| Codex | Codex CLI or VS Code Language Model | Existing Codex login or one-time VS Code consent |
| Claude | Claude Code CLI or VS Code Language Model | Existing Claude login or one-time VS Code consent |
| Copilot-hosted models | VS Code Language Model | GitHub sign-in and one-time model consent |
| DeepSeek | VS Code Language Model or Copilot CLI fallback | Provider visible in VS Code, or its own stored credential |
| GLM 5.3 | VS Code Language Model or Copilot CLI fallback | Provider visible in VS Code, or its own stored credential |
| Grok | Observed Kilo/Grok worker route | Existing provider login |

## Source Graph and context

Source Graph is an incrementally refreshed structural repository index, not a
remote Sourcegraph service. Managers and workers start with low-token `focus`
and `slice` queries and widen to calls, impact or test mapping only when the
task needs it.

Session Manager stores current state and handoffs; AI Memory stores durable
lessons; KB stores curated project facts. All are repository-local and have
bounded viewers in the dashboard.

## Requirements

- VS Code 1.93 or newer; the Python runtime is packaged with the extension.
- At least one authenticated model route (see above).
- Linux, macOS, native Windows, WSL and Remote-SSH.
- **Remote development:** AIWorkHub is a workspace extension. In Remote-SSH,
  install it on the remote extension host; its packaged Python runtime, MCP
  child and repository state run beside the remote checkout. No port
  forwarding is required.

## If the dashboard is not ready

- **Connecting:** run **AIWorkHub: Restart MCP Connection** once and check the
  last-log row.
- **A model is unavailable:** open Preflight and grant the one-time model
  consent when prompted.
- **Source Graph is empty:** initialize the repository and run a refresh.
- **A chat cannot see tools:** open a new chat after installation or upgrade.

## Trust and privacy

- Local stdio transport; no AIWorkHub network listener.
- Read-only and launch-disabled by default.
- Repository-specific state, route identity and audit trail.
- No AIWorkHub telemetry upload of prompts, source, credentials or memories.

## Documentation

[Getting Started](https://github.com/shrec/AIWorkHub/blob/main/docs/GETTING_STARTED.md) ·
[Architecture](https://github.com/shrec/AIWorkHub/blob/main/docs/ARCHITECTURE.md) ·
[Source Graph](https://github.com/shrec/AIWorkHub/blob/main/docs/SOURCE_GRAPH.md) ·
[Security Policy](https://github.com/shrec/AIWorkHub/blob/main/SECURITY.md) ·
[Changelog](https://github.com/shrec/AIWorkHub/blob/main/vscode-extension/CHANGELOG.md)

AIWorkHub is open source under the
[MIT License](https://github.com/shrec/AIWorkHub/blob/main/LICENSE).
