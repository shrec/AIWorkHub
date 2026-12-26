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
   manager.
5. **Accept or reject.** Clean low/medium-risk candidates are accepted
   automatically; the manager decides the rest: it promotes verified work, or
   rejects it with exact residual work.
6. **NeedFix ledger.** Findings are tracked as NeedFix records until a verified
   fix resolves them.

### Review automation

Automatic quality-review launch moves worker completion through a
system-owned correctness, security, and code-quality chain without
prematurely waking the manager. After every required lens passes, one
authenticated aggregate binds the candidate and reviewer evidence and emits
exactly one manager callback. A clean candidate (green gates, zero findings)
of low or medium risk is accepted automatically, and a repository can opt in
for high risk; the verified manager decides every other candidate from the
completed decision packet. Legacy review receipts remain compatible without
blocking later chains.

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
  exactly 38 currently exposed bounded Source Graph query modes.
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

## What's new in 0.13.57

Highlights since the last published release (0.13.38):

- **Manager Chat can carry the whole manager role.** It shows what a turn, a session and a day cost. A context, turn or money limit never stops it: the chat hands over to a fresh session that continues the work. Your messages and worker callbacks reach a turn that is already running. You can search in the chat, add a file or a selection with `@`, and click a file reference to open it at its line.
- **Manager sessions cost less.** A Claude session in Manager Chat starts with only the tools it may use, replies of the manager tools are shorter, and an automatic hook keeps the summary of a long session short.
- **Fewer stops during acceptance.** An automatic reviewer waits for a free worker slot instead of failing for good. Running accepts finish when the editor closes. Two additions at the end of the same file merge, also without a final newline. A check that was already red before a worker's change is not returned to that worker.
- **Less waiting.** Worker and accept trees copy only what differs, a check stage reserves only the cores it uses, cards that share only an ignored build folder run in parallel, and dependent cards no longer get stuck behind a finished or replaced card.
- **An index refresh reads far less from the disk.** Each changed or removed file touches only its own rows of the search table. Before, each one read the whole table: 218 GB in one measured refresh of a large repository.
- **Read folders outside the repository.** Folders that a project's configuration names, such as a shared SDK, are readable inside the Windows sandbox without a change to the access rights on your disk.
- **A new dashboard view.** The **New view** button opens a modern layout at full window width and without pop-up windows; the transcript of the worker opens with the chosen task. The classic view stays the default, and nothing was removed from it.
- **The dashboard no longer freezes.** The storage scan that blocked it for 100–130 s at a time now runs separately. On large repositories usage, returns and statistics are filled in again.
- **Correct cost figures.** Model prices are current, one-hour cache writes have their own price, and sessions that used two models are priced.
- **More project types build and test inside the Windows sandbox.** Ninja and CTest builds, Node test runners that start child processes, and pytest itself now run there. Flutter and Dart checks, which the sandbox cannot run, go to the host lane instead of hanging. OpenCode and Kilo workers start on Windows again.
- **SDKs and dependency folders are configuration, not code.** A machine can register its toolchains once for all its repositories, and a repository can name the installed dependency folders (`node_modules`, `vendor` or its own) that its checks may read. The manager is asked to declare a project's SDKs when it sets the project up.
- **New repositories get useful first suggestions.** PHP, Dart/Flutter, .NET, Ruby and PlatformIO projects are recognized. Source files that are not UTF-8 are indexed and can be edited.
- **The first index of a large repository is much faster.** Measured: VS Code 1354 → 109 s, Airflow 825 → 154 s, gRPC 673 → 373 s.
- **Lower idle load and a smaller task database.** The background reconciler and the dashboard no longer redo unchanged work every few seconds: on our development machine this dropped from about 80% to 17% of one CPU core. A finished card stores a digest instead of its full file lists, and cleaning up a 1.29 GB task database takes 25 s instead of 148 s.
- **Simpler acceptance.** Neighbour tests now use one selection and one run. The background sweep, the test-impact map in the accept path and partial result reuse are gone: in our measurements they cost hours and almost never gave a usable result. A repository can choose to auto-accept clean high-risk candidates too.
- **Recorded lessons reach the workers.** Lessons and collected knowledge have their own space in the worker prompt, and a bad skill can be retired.
- **Release gate on foreign code.** Every release replays a small task on four pinned open-source projects: Airflow, gRPC, VS Code and LLVM.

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
