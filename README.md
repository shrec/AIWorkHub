# AIWorkHub

<div align="center">
  <img src="docs/assets/aiworkhub-hero.svg" alt="AIWorkHub — an AI manager for coding agents" width="100%">
</div>

<p align="center">
  <strong>An AI manager that runs Claude Code, Codex and Copilot as its workers.</strong><br>
  An open-source control plane for multi-model AI coding agents: it splits a large project into work cards, sends each card to the cheapest model that can do it, reviews every change against tests before it lands in your tree — and it is building AIWorkHub itself.
</p>

**Proof, from this repository's own history** (December 2026):

- more than 4,000 commits since 2026-07-20
- more than 2,000 work cards accepted into its own tree
- more than 2,000 times a worker's change was sent back instead of accepted
- more than 3,500 independent reviewer passes
- more than 1,800 test files

**What makes it different:**

- Semantic edit: workers change hash-verified line ranges, never rewrite whole files.
- Review loop: mechanical gates and tests run first, then an independent reviewer reads the code; the manager accepts, returns with findings, or blocks — the same turn.

<p align="center">
  <a href="https://github.com/shrec/AIWorkHub/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/shrec/AIWorkHub/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://shrec.github.io/AIWorkHub/"><img alt="Website" src="https://img.shields.io/badge/website-AIWorkHub-1687e8.svg"></a>
  <a href="https://github.com/shrec/AIWorkHub/releases"><img alt="Release" src="https://img.shields.io/github/v/release/shrec/AIWorkHub?include_prereleases&sort=semver"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-2dd4bf.svg"></a>
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-38bdf8.svg">
  <img alt="VS Code 1.93+" src="https://img.shields.io/badge/VS%20Code-1.93%2B-0ea5e9.svg">
  <a href="https://glama.ai/mcp/servers/shrec/AIWorkHub"><img alt="AIWorkhub MCP server – quality and maintenance score on Glama" src="https://glama.ai/mcp/servers/shrec/AIWorkHub/badges/score.svg"></a>
  <a href="https://lobehub.com/mcp/shrec-aiworkhub"><img alt="AIWorkHub MCP server rating on LobeHub" src="https://lobehub.com/badge/mcp/shrec-aiworkhub"></a>
</p>

<p align="center">
  <a href="https://glama.ai/mcp/servers/shrec/AIWorkHub"><img alt="AIWorkhub MCP server – quality and maintenance score on Glama" src="https://glama.ai/mcp/servers/shrec/AIWorkHub/badges/card.svg"></a>
  <a href="https://lobehub.com/mcp/shrec-aiworkhub"><img alt="AIWorkHub MCP server on LobeHub" src="https://lobehub.com/badge/mcp-full/shrec-aiworkhub"></a>
</p>

<!-- mcp-name: io.github.shrec/aiworkhub -->

![AIWorkHub task and review loop](docs/assets/demo/aiworkhub-task-review-loop.gif)

## What AIWorkHub is

AIWorkHub is a VS Code extension and an MCP server. You talk to one **manager**
AI. It splits your goal into **task cards** and hands each card to a **worker**
AI (Codex, Claude, Copilot-hosted models, DeepSeek, GLM and others). Nothing
lands in your tree until independent review and measured validation accept it.

Every repository owns its own `.aiworkhub/` state. There is no AIWorkHub cloud
account, and the MCP server speaks stdio only.

## How it works

```mermaid
flowchart LR
    A[Task card] --> B[Isolated worker worktree]
    B --> C[Validation gates]
    C --> D[Reviewer lenses]
    D --> E{Accept or reject}
    E -->|accept| F[Promoted into your tree]
    E -->|reject| G[NeedFix ledger]
    G --> A
```

1. **Card.** The manager writes a bounded card: objective, acceptance criteria,
   dependencies, allowed writes and validation.
2. **Isolated worker.** A worker runs the exact card in its own worktree, with
   Source Graph and repository context. It never finalizes its own work.
3. **Validation gates.** Mechanical checks and the card's declared tests run
   first.
4. **Reviewer lenses.** Independent correctness, security and code-quality
   reviewers read the candidate. One aggregate decision packet reaches the
   manager.
5. **Accept or reject.** The manager promotes verified work, or rejects it with
   exact residual work.
6. **NeedFix ledger.** Findings are tracked as NeedFix records until a verified
   fix resolves them.

### Architecture at a glance

<div align="center">
  <img src="docs/assets/aiworkhub-block-diagram.png" alt="AIWorkHub system architecture block diagram" width="100%">
  <br>
  <em>The complete AIWorkHub control plane, execution, evidence and improvement loop.</em>
</div>

<div align="center">
  <img src="docs/assets/aiworkhub-source-graph-architecture.png" alt="AIWorkHub Source Graph architecture" width="100%">
  <br>
  <em>Incremental Source Graph refresh, index, query, semantic-edit and review-overlay paths.</em>
</div>

## Key features

- **Multi-provider workforce routing.** Cards are routed to models by cost and
  observed outcome: premium models for hard judgment and review, cheaper capable
  models for bounded work.
- **Source Graph.** A repository-local, incrementally refreshed code index
  (including Dart) that gives managers and workers bounded symbol, call, test and
  impact queries instead of broad file scans, across exactly 38 Source Graph
  query modes. The exact-target modes are `file`, `function`, `class`, `body`,
  `bodygrep` and `deps`. Workers change hash-verified line ranges through
  semantic edit, not whole-file rewrites. See the full-resolution
  <a href="site/assets/aiworkhub-source-graph-architecture.svg">Source Graph architecture diagram</a>
  for the complete index and query pipeline.
- **Sandboxed workers.** Worker processes run inside a Windows AppContainer or a
  Linux Landlock sandbox with explicit write scopes.
- **NeedFix on the dashboard.** The dashboard groups NeedFix records by work
  state, so open, in-progress and finished work are visible at a glance.
- **Callback loop.** When a worker reaches review, a durable callback wakes the
  verified manager chat. A callback is a wake-up, not an approval.
- **Release cut.** `scripts/release_cut.py` runs a release as one ordered run
  (version, changelog and README checks, host suite, VSIX package, release commit,
  receipt, tag) and stops at the first failing step.
- **Context that persists.** Session Manager, AI Memory and KB are
  repository-scoped and available to managers and workers.

## Everything AIWorkHub does today

### Manager & task loop
- ✅ **Task cards** — bounded cards with objective, acceptance criteria, dependencies, allowed writes and validation.
- ✅ **Task templates and plans** — ready card shapes for common kinds of work, and a whole plan of linked cards in one call.
- ✅ **Task DAG** — a card runs only after the cards it depends on are finished, then starts on its own.
- ✅ **Isolated worktrees** — each worker runs in its own worktree under `.aiworkhub/runtime/`, never in your checkout.
- ✅ **Parallel waves** — independent cards run at once; cards that write the same source files wait for each other.
- ✅ **Concurrency cap** — `AIWORKHUB_MAX_PROCESSES` caps how many workers run at the same time.
- ✅ **Live steering** — the manager can send a correction to a running worker without restarting it.
- ✅ **Rework from retained work** — a returned card resumes from its hash-pinned predecessor workspace with bounded feedback.
- ✅ **Automatic return of red checks** — a candidate that fails its declared validation goes back to the same worker once, without a manager decision.
- ✅ **Recovery after a restart** — workers and reviewers killed by an editor reload or a power cut are found by process identity and relaunched once.
- ✅ **Host jobs** — ordered command steps run detached on one pinned commit, for work that does not fit a worker card.

### Workers & routing
- ✅ **Claude Code and Codex CLI workers** — logged-in Claude Code and Codex CLIs run cards as shell-free, cancellable processes.
- ✅ **VS Code Language Model bridge** — Copilot-hosted and other models authorized in VS Code work credential-free, also over Remote-SSH.
- ✅ **OpenCode workers** — OpenCode runs cards with only the AIWorkHub worker MCP tools permitted.
- ✅ **DeepSeek, GLM and Grok routes** — dedicated adapters route cards to DeepSeek, GLM and Grok models.
- ✅ **Cost-aware routing** — cards go to models by cost and observed outcome; premium models get hard judgment and review.
- ✅ **Workforce catalog** — every model has a repository-owned row: allowed risk, enabled or disabled, price and measured results.
- ✅ **Claude advisor setting** — `aiworkhub.claudeAdvisorModel` (off, opus, sonnet) lets Claude workers consult a stronger model mid-task.
- ✅ **Cost ledger** — tokens and cost per card, model and manager session, with unknown values shown as unknown.

### Review & acceptance
- ✅ **Gates first** — mechanical quality gates and the card's declared tests run before any reviewer reads the change.
- ✅ **Reviewer lenses** — independent correctness, security and code-quality reviewers feed one decision packet.
- ✅ **No blind passes** — a reviewer report without inspection evidence leaves its lens blind, never verified.
- ✅ **Auto-accept lane** — clean low/medium-risk candidates with green gates and zero findings are accepted automatically; a repository can opt in for high risk.
- ✅ **Combined-tree check** — an accept merges into the current tree and validates the combined result before it lands.
- ✅ **Manager correction** — the manager can land a small exact fix while accepting; a receipt mismatch restores the tree.
- ✅ **Reject with findings** — a candidate goes back to its worker with concrete code-level findings and exact residual work.
- ✅ **Blame the right side** — a failing check is also run on the commit the card started from, so an old failure is not charged to the worker.
- ✅ **Incremental validation reuse** — an accept retry reruns only failed or changed validation rows, keyed by input digest.
- ✅ **Neighbour-test reruns** — tests near the change run at finalization; a red result is compared against the base.
- ✅ **Diff scanners** — known bug patterns (with SARIF output), hidden or bidirectional Unicode in added lines, destructive diffs and protected paths.

### Sandbox & security
- ✅ **Windows AppContainer** — Windows workers run inside an AppContainer sandbox with explicit write scopes.
- ✅ **Linux Landlock** — Linux workers run under a Landlock sandbox with explicit write scopes.
- ✅ **Real builds inside the Windows sandbox** — pytest, Node test runners, CMake, Ninja, CTest and `dotnet` run there; Flutter and Dart checks go to the host lane.
- ✅ **Toolchain registry** — name your compilers and SDKs once per machine or per repository (Qt, Android and Gradle, PlatformIO, Cargo and others); workers get read access and the right environment, with no paths in product code.
- ✅ **Linked dependency folders** — `linked_dirs` gives every worktree your installed dependencies without a copy.
- ✅ **Large local inputs** — model weights and datasets outside Git are stored by content hash and mounted read-only into worktrees.
- ✅ **read_roots and deny_read** — `read_roots` turns the sandbox into a read allow-list; `deny_read` globs hide matching files.
- ✅ **Write scopes** — a worker may change only its card's `allowed_writes`; other paths are refused.
- ✅ **No network, no free shell** — workers get neither; checks run as shell-free argument lists.
- ✅ **Gated mutations** — writes and launches stay off until `AIWORKHUB_ALLOW_WRITES=1` / `AIWORKHUB_ALLOW_LAUNCH=1`.

### Source Graph & semantic edit
- ✅ **Source Graph index** — a repository-local, incrementally refreshed code index, including Dart and plain-text config files.
- ✅ **35 language and file families** — symbols and calls for Python, C/C++, JavaScript/TypeScript, Rust, Go, Java, C#, PHP, Dart, SQL and CMake; exact file-level evidence for the others.
- ✅ **38 query modes** — bounded focus, slice, context, calls, trace and more, plus exact `file`, `function`, `class`, `body`, `deps`.
- ✅ **bodygrep** — exact literal or bounded regular-expression search over indexed file bodies, with line numbers.
- ✅ **Change-aware modes** — `diff`, `impact` and `testmap` relate a change to the symbols and tests it touches.
- ✅ **Cross-language links** — configured rules connect call literals and SQL inside JSON templates to the files and tables they name.
- ✅ **Files that are not UTF-8** — older encodings are indexed, searched and edited without being converted.
- ✅ **Semantic edit** — workers replace one hash-verified line range at a time instead of rewriting whole files.
- ✅ **Discovery guards** — raw search and whole-file reads of indexed code are refused and pointed to the Source Graph call that answers them.

### Context & learning
- ✅ **Session Manager, AI Memory and KB** — repository-scoped current state, durable lessons and project docs for every seat.
- ✅ **Write intents** — workers propose context changes; a verified manager accepts or rejects each one.
- ✅ **Manager Context Graph** — opt-in search over prior manager conversations, with range and related lookups.
- ✅ **Restart brief** — a compacted manager chat gets its open cards, last decisions and rules back automatically.
- ✅ **Lessons reach the next worker** — a card's prompt carries the recorded lessons about the files it is going to change.
- ✅ **Skills mined from corrections** — repeated corrections become skill proposals; a verified manager activates them, and unused ones are reported.
- ✅ **Defect origin** — an accepted fix is traced through Git blame to the card that introduced the defect.
- ✅ **Outcome metrics** — acceptance, rework, time and cost compared only between similar tasks.
- ✅ **Two-machine sync** — KB and AI Memory journals merge between machines and converge on identical rows, deletes included.

### NeedFix & roadmap ledgers
- ✅ **NeedFix ledger** — bugs, ideas and risks are tracked as NeedFix records until a verified fix resolves them.
- ✅ **One step from problem to card** — a NeedFix record becomes a task card, and the accepted fix closes the record.
- ✅ **Roadmap registry** — manager-approved outcomes, milestones and dependencies with an append-only event history.
- ✅ **Wave mini-roadmaps** — open a wave per milestone, attach goals and tasks, and read its completion verdict.

### Callbacks & manager mailbox
- ✅ **Durable callbacks** — a deduplicated outbox wakes the verified manager when a worker reaches review.
- ✅ **Claude Code wake-up** — `aiworkhub_claude_callback_wait` / `_ack` long-poll; `manager_callback_watch --follow` streams callbacks.
- ✅ **Manager mailbox** — an inbox-only manager, such as a Codex sidebar chat, reads its callbacks from a manager inbox.
- ✅ **WorkHub Mail** — hubs exchange reports and threaded receipts, with an opt-in LAN transport and pairing.
- ✅ **AIWorkHub Exchange** — a small self-hosted server in this repository where several hubs share problems and confirmed fixes, ranked by measured cost.

### VS Code dashboard
- ✅ **Dashboard** — Activity Bar launcher and editor-tab dashboard over the repository's own MCP stdio session; no HTTP port. A modern full-width view is one click away from the classic one.
- ✅ **Initialize and Preflight** — one idempotent action creates `.aiworkhub/`; Preflight shows which model routes are ready.
- ✅ **First checks for a new repository** — common project types are recognized and get suggested validation commands.
- ✅ **Built-in Manager chat** — a dashboard Manager seat, on any enabled model, that is woken automatically when a worker finishes.
- ✅ **Worker transcripts** — choose a task and read what its worker did.
- ✅ **Review, NeedFix and Roadmap views** — inspect evidence, see NeedFix by work state and dependencies in a read-only Roadmap.

### Operations
- ✅ **Doctor** — one read-only call reports server, storage and process health.
- ✅ **Operator recipes** — named, shell-free recipes for logs, events, diffs, costs and failed CI runs replace hand-typed commands.
- ✅ **Automatic cleanup** — finished worktrees, caches and old card bodies are reclaimed; live work is never touched.
- ✅ **Many repositories, one machine** — every repository keeps its own state, index, workers and manager.

### Release tooling
- ✅ **release_cut.py** — version, changelog and README checks, host suite, VSIX, commit, receipt and tag in one ordered run.
- ✅ **WSL suite** — on Windows, the cut also runs the tests in WSL on a git archive of HEAD.
- ✅ **Foreign-code gate** — a release replays a first task on Airflow, gRPC, VS Code and LLVM checkouts before it is tagged.
- ✅ **Resumable cuts** — a rerun resumes from the failed test nodes plus what changed since.

### MCP server
- ✅ **stdio MCP server** — stdio only, with separate manager and worker tool surfaces and no cloud account.
- ✅ **uvx and Docker** — run it with `uvx` from the release wheel or from the Docker image, with writes and launches off by default.

## Install and quick start

### VS Code

1. Install **AIWorkHub** from the
   [VS Code Marketplace](https://marketplace.visualstudio.com/search?term=AIWorkHub&target=VSCode),
   or download the VSIX from the latest
   [GitHub release](https://github.com/shrec/AIWorkHub/releases) and run
   `code --install-extension ./aiworkhub-<version>.vsix`.
2. Open a Git repository and run **AIWorkHub: Open Dashboard**.
3. Choose **Initialize AIWorkHub** once. It is explicit and idempotent: it
   creates `.aiworkhub/` and starts the first Source Graph index.
4. Open a **new** Codex, Claude or other MCP-capable chat after initializing, so
   the chat discovers the repository's MCP tools.
5. Describe the outcome you want. The manager creates cards and launches
   workers; you inspect the evidence in **Review** and accept or reject.

The built-in dashboard **Manager** chat and Claude Code are woken automatically
when a worker finishes. A Codex sidebar chat is inbox-only and polls the review
queue itself; see [Callback delivery](docs/CALLBACKS.md#manager-transports).

### Any MCP client

AIWorkHub speaks MCP over stdio, so any MCP client can run it against a
repository.

**Option A: uvx.** Add the server to your client's MCP configuration. This runs
the wheel of a [GitHub release](https://github.com/shrec/AIWorkHub/releases);
take the newest version from there:

```json
{
  "mcpServers": {
    "aiworkhub": {
      "command": "uvx",
      "args": [
        "--from",
        "https://github.com/shrec/AIWorkHub/releases/download/v0.13.57/aiworkhub-0.13.57-py3-none-any.whl",
        "aiworkhub"
      ],
      "env": {
        "AIWORKHUB_REPO_ROOT": "/path/to/your/repo"
      }
    }
  }
}
```

The package is not on PyPI yet, so a plain `uvx aiworkhub` does not work.

**Option B: Docker.** Build the image from an AIWorkHub checkout, then run it
from the repository you want managed:

```bash
docker build -t aiworkhub-mcp .
docker run -i --rm -v "$PWD:/workspace/repo" aiworkhub-mcp
```

The image defaults to `AIWORKHUB_REPO_ROOT=/workspace/repo` with writes and
launches off.

Writes and worker launches are off by default. Enable them only in a trusted
manager process with `AIWORKHUB_ALLOW_WRITES=1` and `AIWORKHUB_ALLOW_LAUNCH=1`.
`AIWORKHUB_MAX_PROCESSES` caps concurrent workers. Launched workers never
inherit the manager's launch capability.

## Requirements

- VS Code 1.93 or newer for the extension.
- Python 3.12 or newer for the MCP runtime (the extension packages its own).
- At least one authenticated model route: an editor Language Model provider or a
  logged-in Codex or Claude Code CLI. AIWorkHub never uploads or proxies
  credentials; an isolated worker gets a private copy of its CLI's login, which
  is deleted when the run ends. The Dashboard's Preflight shows which routes
  are ready.
- Linux, macOS, native Windows, WSL and Remote-SSH are supported; Linux is the
  canonical development and validation host.

## Measured claims and limits

- **semantic-edit-historical-cap-boundary**: historical capped a/b observation at 20k/200k ops shows a 29.329% reduction; this is a capped historical sample, not eligible as a live guarantee.
- **context-bundle-v2-structural-only**: structural-only validation; live fleet remeasurement pending.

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

## Documentation

| Guide | Covers |
| --- | --- |
| [Getting Started](docs/GETTING_STARTED.md) | First run, manager prompts, Remote-SSH, recovery |
| [Architecture](docs/ARCHITECTURE.md) | The whole system and its control loop |
| [Source Graph](docs/SOURCE_GRAPH.md) | Index, query modes and semantic edit |
| [Manager Context Graph](docs/CONTEXT_GRAPH.md) | Opt-in manager conversation evidence |
| [Callbacks](docs/CALLBACKS.md) | Callback delivery per client |
| [Review and accept](docs/REVIEW_AND_ACCEPT.md) | How a worker candidate becomes canonical code |
| [Benchmarks](docs/BENCHMARKS.md) | Measured benefits and their limits |
| [Publishing](docs/PUBLISHING.md) | Release channels and owner setup |
| [Roadmap](docs/PRODUCT_ROADMAP.md) | Where the product is going |

Also: [Security policy](SECURITY.md), [Contributing](CONTRIBUTING.md),
[Product site](https://shrec.github.io/AIWorkHub/).

## Development

```bash
python -m pip install -e ".[dev]"
ruff check src/aiworkhub scripts tests
mypy
python -m pytest -q
npm --prefix vscode-extension install
npm --prefix vscode-extension test
```

AIWorkHub is open source under the [MIT License](LICENSE).
