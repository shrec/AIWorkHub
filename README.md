# AIWorkHub

<div align="center">
  <img src="docs/assets/aiworkhub-hero.svg" alt="AIWorkHub — an AI manager for coding agents" width="100%">
</div>

<p align="center">
  <strong>An AI manager that runs Claude Code, Codex and Copilot as its workers.</strong><br>
  An open-source control plane for multi-model AI coding agents: it splits a large project into work cards, sends each card to the cheapest model that can do it, reviews every change against tests before it lands in your tree — and it is building AIWorkHub itself.
</p>

**Proof, from this repository's own history:**

- 1,984 commits since 2026-07-20, written through its own task loop
- 347 work cards accepted into its own tree
- 651 times a worker's change was sent back with code-level findings
- 621 independent reviewer passes
- 620 test files, about 262k lines of Python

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
- ✅ **Task DAG** — a card runs only after the cards it depends on are finished.
- ✅ **Isolated worktrees** — each worker runs in its own worktree under `.aiworkhub/runtime/`, never in your checkout.
- ✅ **Rework from retained work** — a returned card resumes from its hash-pinned predecessor workspace with bounded feedback.
- ✅ **Concurrency cap** — several workers run at once; `AIWORKHUB_MAX_PROCESSES` caps how many.

### Workers & routing
- ✅ **Claude Code and Codex CLI workers** — logged-in Claude Code and Codex CLIs run cards as shell-free, cancellable processes.
- ✅ **VS Code Language Model bridge** — Copilot-hosted and other models authorized in VS Code work credential-free, also over Remote-SSH.
- ✅ **OpenCode workers** — OpenCode runs cards with only the AIWorkHub worker MCP tools permitted.
- ✅ **DeepSeek and GLM routes** — dedicated adapters route cards to DeepSeek and GLM models.
- ✅ **Cost-aware routing** — cards go to models by cost and observed outcome; premium models get hard judgment and review.
- ✅ **Claude advisor setting** — `aiworkhub.claudeAdvisorModel` (off, opus, sonnet) lets Claude workers consult a stronger model mid-task.

### Review & acceptance
- ✅ **Gates first** — mechanical quality gates and the card's declared tests run before any reviewer reads the change.
- ✅ **Reviewer lenses** — independent correctness, security and code-quality reviewers feed one decision packet.
- ✅ **No blind passes** — a reviewer report without inspection evidence leaves its lens blind, never verified.
- ✅ **Auto-accept lane** — clean low/medium-risk candidates with green gates and zero findings are accepted automatically.
- ✅ **Manager correction** — the manager can land a small exact fix while accepting; a receipt mismatch restores the tree.
- ✅ **Reject with findings** — a candidate goes back to its worker with concrete code-level findings and exact residual work.
- ✅ **Incremental validation reuse** — an accept retry reruns only failed or changed validation rows, keyed by input digest.
- ✅ **Neighbour-test reruns** — tests near the change run at finalization; a red result is compared against the base.

### Sandbox & security
- ✅ **Windows AppContainer** — Windows workers run inside an AppContainer sandbox with explicit write scopes.
- ✅ **Linux Landlock** — Linux workers run under a Landlock sandbox with explicit write scopes.
- ✅ **read_roots and deny_read** — `read_roots` turns the sandbox into a read allow-list; `deny_read` globs hide matching files.
- ✅ **Write scopes** — a worker may change only its card's `allowed_writes`; other paths are refused.
- ✅ **Gated mutations** — writes and launches stay off until `AIWORKHUB_ALLOW_WRITES=1` / `AIWORKHUB_ALLOW_LAUNCH=1`.

### Source Graph & semantic edit
- ✅ **Source Graph index** — a repository-local, incrementally refreshed code index, including Dart and plain-text config files.
- ✅ **38 query modes** — bounded focus, slice, context, calls, trace and more, plus exact `file`, `function`, `class`, `body`, `deps`.
- ✅ **bodygrep** — exact literal search over indexed file bodies, with line numbers.
- ✅ **Change-aware modes** — `diff`, `impact` and `testmap` relate a change to the symbols and tests it touches.
- ✅ **Semantic edit** — workers replace one hash-verified line range at a time instead of rewriting whole files.

### Context
- ✅ **Session Manager, AI Memory and KB** — repository-scoped current state, durable lessons and project docs for every seat.
- ✅ **Write intents** — workers propose context changes; a verified manager accepts or rejects each one.
- ✅ **Manager Context Graph** — opt-in search over prior manager conversations, with range and related lookups.
- ✅ **Two-machine sync** — KB and AI Memory journals merge between machines and converge on identical rows, deletes included.

### NeedFix & roadmap ledgers
- ✅ **NeedFix ledger** — bugs, ideas and risks are tracked as NeedFix records until a verified fix resolves them.
- ✅ **Roadmap registry** — manager-approved outcomes, milestones and dependencies with an append-only event history.
- ✅ **Wave mini-roadmaps** — open a wave per milestone, attach goals and tasks, and read its completion verdict.

### Callbacks & manager mailbox
- ✅ **Durable callbacks** — a deduplicated outbox wakes the verified manager when a worker reaches review.
- ✅ **Claude Code wake-up** — `aiworkhub_claude_callback_wait` / `_ack` long-poll; `manager_callback_watch --follow` streams callbacks.
- ✅ **Manager mailbox** — an inbox-only manager, such as a Codex sidebar chat, reads its callbacks from a manager inbox.
- ✅ **WorkHub Mail** — hubs exchange reports and threaded receipts, with an opt-in LAN transport and pairing.

### VS Code dashboard
- ✅ **Dashboard** — Activity Bar launcher and editor-tab dashboard over the repository's own MCP stdio session; no HTTP port.
- ✅ **Initialize and Preflight** — one idempotent action creates `.aiworkhub/`; Preflight shows which model routes are ready.
- ✅ **Built-in Manager chat** — a dashboard Manager seat that is woken automatically when a worker finishes.
- ✅ **Review, NeedFix and Roadmap views** — inspect evidence, see NeedFix by work state and dependencies in a read-only Roadmap.

### Release tooling
- ✅ **release_cut.py** — version, changelog and README checks, host suite, VSIX, commit, receipt and tag in one ordered run.
- ✅ **WSL suite** — on Windows, the cut also runs the tests in WSL on a git archive of HEAD.
- ✅ **Resumable cuts** — a rerun resumes from the failed test nodes plus what changed since.

### MCP server
- ✅ **stdio MCP server** — stdio only, with separate manager and worker tool surfaces and no cloud account.
- ✅ **uvx and Docker** — run it with `uvx aiworkhub` or from the Docker image, with writes and launches off by default.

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

**Option A: uvx.** Add the server to your client's MCP configuration (until the PyPI package is published, use the release wheel: `"args": ["--from", "/path/to/aiworkhub-<version>-py3-none-any.whl", "aiworkhub"]`):

```json
{
  "mcpServers": {
    "aiworkhub": {
      "command": "uvx",
      "args": ["aiworkhub"],
      "env": {
        "AIWORKHUB_REPO_ROOT": "/path/to/your/repo"
      }
    }
  }
}
```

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
  logged-in Codex or Claude Code CLI. AIWorkHub does not copy or proxy
  credentials. The Dashboard's Preflight shows which routes are ready.
- Linux, macOS, native Windows, WSL and Remote-SSH are supported; Linux is the
  canonical development and validation host.

## Measured claims and limits

- **semantic-edit-historical-cap-boundary**: historical capped a/b observation at 20k/200k ops shows a 29.329% reduction; this is a capped historical sample, not eligible as a live guarantee.
- **context-bundle-v2-structural-only**: structural-only validation; live fleet remeasurement pending.

## What's new in 0.13.47

**Fixed**

- A reviewer finding blocks acceptance and the worker required to fix it cannot read the finding (NF-2026-00338)
- VS Code LM semantic edit line-count authority disagrees on Unicode/control separators (NF-2026-00408)
- VS Code LM network transport failures are misclassified as candidate worker_failed (NF-2026-00427)
- Directory required-output finalization with recursive sealed manifests (NF-2026-00432)
- Repository Settings modal wastes viewport height and compresses model list (NF-2026-00518)
- Template immutable_inputs treats provenance markers as workspace paths (NF-2026-00529)
- Dead worker workspaces keep provider credentials — 323 auth files retained across live and quarantined worktrees (NF-2026-00576)
- Planned new output files are materialized as empty read_first inputs, making Source Graph-required tasks unwinnable (NF-2026-00647)
- Dashboard Live Output can pin a stale prior attempt during active rework (NF-2026-00734)
- Task validation may declare nonexistent package scripts (NF-2026-00735)
- Required-output mismatch suppresses validation and hides broken Python (NF-2026-00783)
- Validation contract rejects POSIX shell builtin `test` as a missing executable before provider launch (NF-2026-00850)
- Launch topic accepts hidden-invalid characters then fails to record its own mechanical blocker (NF-2026-00851)
- Retained candidate hash reopens a mutable path with unbounded read under DB writer lease (NF-2026-00943)
- LSP integration CI fails TS/JS enrichment on all supported Python versions (NF-2026-00952)
- Quality reviewer lane launches glm_5.3 without credentials (worker_failed, 0 tokens) (NF-2026-00974)
- Manager console send queue misbehaves: messages typed during a running turn are not reliably queued, ordered and delivered (NF-2026-00981)
- SDLC outcome metrics cannot locate bottlenecks: reviewer child tasks counted as cards, recent accepts unverified, attempt ledger scan hits its byte bound (NF-2026-00985)
- deny_read limits are checked only at launch, and amend cannot change deny_read, so the card is blocked forever (NF-2026-00998)
- Write lock held for 37 s makes a manager reject fail with write_lease_timeout (NF-2026-01005)
- Blind cards still receive injected project context; workers learned the scorer's admission rule from it (NF-2026-01010)
- deny_read glob under an in-repo symlink passes task create, then launch blocks deny_read_unenforceable_link (NF-2026-01072)
- Accept combined-tree extension-regression gate times out (300s) under concurrent worker load although every test passes (NF-2026-01077)
- contradictory_task_path_contract refuses a card when a forbidden path is only named in the objective text (NF-2026-02459)
- Reused NeedFix ids can be auto-resolved by historical Resolves: trailers from the pre-reset store (NF-2026-02463)
- Source Graph content caches trust a (mtime_ns, size) stat key: a same-size rewrite inside the mtime granularity serves stale text and can yield a complete false zero (NF-2026-02555)
- Callback watcher command is bound to one runtime generation: after a mid-session hot swap the manager had to rewrite the monitor path by hand (NF-2026-02592)
- Six-process write-lease test fails with WriteLeaseTimeout under host saturation and blocks unrelated cards as a finalization neighbour (write hold 3.4 s vs 120 ms nominal) (NF-2026-02609)
- accept_review keeps validating for minutes after a concurrent reject took the card, then fails with an empty reason (NF-2026-02634)
- The VS Code LM bridge refuses Source Graph mode "lines" that the MCP worker tool accepts (NF-2026-02646)
- A failed rework attempt deletes the previous candidate tree, so the last reviewable candidate is lost (NF-2026-02673)
- Worker can kill its own process tree with a broad `pkill -f` / `killall` / `taskkill /IM`; the worker shell guard should refuse pattern-based kills (NF-2026-02675)
- Finalization base-red check skips file-level collection errors (node_outside_selection), so a pre-existing red file fails every candidate (NF-2026-02729)
- Card creation accepts a role-bearing validation row whose tests all skip on this host; the behavioral gate then fails the candidate only after the paid worker run (NF-2026-02798)
- Repo-declared quality checks run candidate code unsandboxed on the host with write access to the shared toolchain and canonical runtime (NF-2026-02804)
- xdist worker start hangs in platform.platform() WMI query inside the Windows AppContainer validation lane (NF-2026-02808)
- Public repo: a downstream hosted project's name appears in tracked source comments and test fixtures (NF-2026-02813)
- Release cut does not freeze accept promotion: an accept that lands between the release commit and `git tag` ships under the tag untested by the cut and absent from its notes (NF-2026-02865)
- aiworkhub_agent_cancel_task returns [WinError 87] although the cancel took effect (NF-2026-02867)
- Reject relaunch at the depth cap leaves the capped successor unlaunched (NF-2026-02871)
- Accept refuses a stale-base candidate with PromotionVersionRegression although the candidate never changed the version line (NF-2026-02919)
- Reviewer submit: a corrected resubmission after a rejected finding is refused as quality_review_empty_after_rejected_intent, so the review never seals (NF-2026-02920)
- Validation lane at BELOW_NORMAL is starved ~57x by an external Normal-priority CPU job: rows take 50+ min and wall-clock tests fail spuriously (NF-2026-02931)
- Sparse worker tree misses files that validation tests open through path segments (path.join / spec_from_file_location) (NF-2026-02936)
- Validation-tree reclaim keeps a union tree with unknown or unparseable source forever (lost the old 24h fallback) (NF-2026-02955)
- Wave goals stay "open" and completion never resolves when goal tasks were accepted then archived or superseded by a finished successor (NF-2026-02957)
- Exchange client never moves a problem past "new": no pulled/converted/rejected status transitions (NF-2026-02958)
- Exchange sync runs once per MCP process and the bootstrap inbox reads the ambient repo root (NF-2026-02961)
- Dashboard freeze: every snapshot attempt rewrites three route records synchronously on the extension host (NF-2026-02962)
- Dashboard freeze: repository manifest and realpath re-resolved synchronously on every 400 ms manager-loop poll (NF-2026-02963)
- Dashboard freeze: system-log pipeline prunes 1200 entries per line and rewrites a 263 KB file synchronously every ~0.5 s (NF-2026-02964)
- Validation-only replay launch refuses on cache_identity drift instead of re-minting the toolchain receipt (NF-2026-02970)
- Accept neighbour selection missed a direct importer: 57bc99c6 landed with 12 red tests in test_process_launcher_appcontainer_spec.py (NF-2026-02971)
- Workers have no file-delete tool, so deletion refactors block with worker_blocker_reported:environment (NF-2026-02972)
- needfix_convert derives the card topic from a spaced or uppercase NF scope and fails with invalid_runner_or_topic (NF-2026-02973)
- Canonical base red: 31 tests in 15 files fail on main and hold auto-accept (NF-2026-02975)
- Accept neighbour selection omits a changed module's line-cap ratchet test, so a combined tree lands over the cap (NF-2026-02976)
- Janitor never releases union2 validation trees of accepted sources (source_not_terminal:accepted) (NF-2026-02977)
- Terminal log retention never prunes <rid>.worker-mcp.stderr.log, .cancel.json, .pre_provider_failure.json (NF-2026-02978)
- test_impact shards linger: session gw*.json never deleted after merge, request shards of decided tasks kept until the 64 cap (NF-2026-02979)
- Dashboard Live Output fails closed when the card lookup raises StorageNotReadyError (base-red since the current-request binding) (NF-2026-02980)
- Flaky extension test: system-log-prune-cost reads the log file before the debounced async write lands (NF-2026-02982)
- vscode_lm activity journal disables itself in the AppContainer validation lane: ancestor walk lstat/realpath of the drive root is EPERM (NF-2026-02983)
- stable-mcp-launcher hot-swap test f:drain reads one heartbeat at eof+15.5 s and goes red under load while the retired child is alive (NF-2026-02984)
- validation_failed packet lists failing: [] when only a blocking quality-gate check failed (NF-2026-02985)
- Auto-rework returns a correct candidate to its worker for an unrelated quality-gate flake; the worker then regresses correct code (NF-2026-02986)
- Node test scratch: mkdtemp under an existing node-test-scratch has no EPERM fallback (accept-time combined-tree validation fails intermittently) (NF-2026-02987)
- Pinned-base validation trees created with --no-checkout miss import dependencies outside allowed_writes/read_first (NF-2026-02988)
- Host env-skip stage fails a green routed command on pre-existing multi-line skipif marks and never runs the next routed command (NF-2026-02989)
- Background auto-rework relaunch and quality-reviewer launch blocked by dual_gate_closed: the process that runs them lacks AIWORKHUB_ALLOW_LAUNCH/ALLOW_WRITES (NF-2026-02990)
- Launch tests are not hermetic against the host's free disk: 24 neighbour tests go red when the tmp volume is under the 5% launch floor (NF-2026-02991)
- One wedged task-queue write-lease holder stops every MCP tool until the server restarts (NF-2026-02992)
- Claude manager callbacks wait for hours when its watcher is not running: wake_path_missing is visible only in health, never in the manager's own replies (NF-2026-02993)
- Detached accept shows no progress for 15-25 minutes: the job's stage and updated_at do not move while combined-tree validation runs (NF-2026-02994)
- Post-accept neighbour sweep holds auto-accept on stale or infrastructure failures (git timeout, 46-commit-old HEAD) that do not reproduce on canonical HEAD (NF-2026-02995)
- One provider 429 parks a working CLI lane for days: the quota park trusts a far reset time without probing the lane (NF-2026-02996)
- A Source Graph query with request_id writes spill files into the sealed candidate tree; the accept then refuses with scope_violation (NF-2026-02997)
- An accept that overlaps a running worker's allowed_writes does not notify that worker (NF-2026-02998)
- task_create accepts a read_first path that does not exist, and task_amend_pending cannot remove a read_first entry (NF-2026-02999)
- Reviewer submit is refused on a candidate that renames files (git mv): deleted paths carry sha null (NF-2026-03001)
- task_retry_terminal relaunch of a quality-reviewer card fails with quality_review_binding_required (NF-2026-03002)
- A required reviewer lost on MCP server restart is never relaunched; the card stays at required_reviewer_missing (NF-2026-03003)
- Context Graph read-only readers fail with OperationalError while a hot rollback journal is left by a crashed capture writer (NF-2026-03007)
- Context Graph stores a resumed/forked Claude session's copied history again under the new thread, so search returns every hit twice (NF-2026-03008)
- Accept-job heartbeat beat lost on Windows: host_validation_stage._write_json os.replace fails with PermissionError while a reader holds job.json (NF-2026-03009)
- Quality gate checks fail on Windows: the validation sandbox is launched with an empty worker identity (NF-2026-03010)
- Auto-rework treats a sandbox launcher refusal in a quality-gate check as a candidate defect (NF-2026-03011)
- Re-sent accept after a killed correction job does not restore the orphaned correction: scope_violation forever (NF-2026-03012)
- Post-accept neighbour sweep does not converge: 56 of 64 red, 1.2-8 h each, hold keeps auto-accept at zero (NF-2026-03013)
- test_test_impact_refresh_nf02560: 5 tests are red on a clean HEAD (shard plugin=no_report) (NF-2026-03017)
- Accept job restart re-runs a deterministic refusal and the earlier refusal reason is lost from the reply (NF-2026-03021)
- Validation-only replay ended finalize_failed:receipt_refresh_required and waited for a manual retry_finalization (NF-2026-03023)
- Deleted required output is counted as missing: an all-green candidate that deletes a file is auto-rejected (NF-2026-03024)
- A timed-out quality-gate command is classified candidate_code and auto-launches a paid provider rework (NF-2026-03025)
- Validation-only replay auto-recovery never fires: launch prefixes blocked_reason with claim_start_failed: (NF-2026-03026)
- Validation-only replay of a candidate that deletes a file is refused at claim (claim_binding_invalid) (NF-2026-03027)
- Host env-skip gate falsely fails a sound candidate: concatenated skipif reason is never exempt, and the persisted 1024-byte tail is re-scanned as unreadable (NF-2026-03030)
- Validation auto-rework leaves the card pending: its relaunch is orphaned and a second after_finalize records reject_failed (NF-2026-03031)
- Reviewer binding treats a deleted path (sealed hash None) as never inspected: every deletion candidate is reviewer_could_not_inspect (NF-2026-03032)
- Launch-serialization depends_on edge holds a card forever behind a blocker that stops writing without being accepted (NF-2026-03033)
- Janitor deletes a union validation tree while a finalization retry is building in it (stale liveness snapshot) (NF-2026-03034)
- Accept refuses a candidate whose required output is a sealed deletion (required_output_invalid:artifact_missing) (NF-2026-03035)
- Preflight spawn diagnostics cut the error code off when the path is long, failing extension tests in replay worktrees (NF-2026-03036)
- serialized_behind override parallel_overlap=true is refused as dependency_not_done once the serialized launch has added depends_on (NF-2026-03038)
- Operational auto-retry launched during a VS Code window reload fails on Claude auth refresh and leaves the card blocked (NF-2026-03039)
- Windows fchmod skip in test_worker_workspace.py claims a sandbox cause, so every host-lane run of the file fails (NF-2026-03040)
- Exclusive benchmark resource class is unreachable from a card and invisible while it holds the slots (NF-2026-03041)
- Auto-accept lane ignores the card's declared high risk tier (NF-2026-03042)
- quality-gate-regression intermittently hangs after pytest reaches 100% in the validation sandbox (NF-2026-03043)
- Recipe runner Windows env drops PROGRAMDATA, so every Win32-OpenSSH recipe (ssh/scp) exits 255 (NF-2026-03044)
- Windows claude_cli workers cannot read card read_roots: every read-only verification card fed that way produced nothing (NF-2026-03047)
- Read-only workers cannot file a blocker report, so unreadable input ends review_ready with an empty result (NF-2026-03048)
- Dependency autolaunch does not start a serialized_behind card after its dependency is accepted (NF-2026-03049)
- AppContainer lane: a denied temp directory loops tempfile forever; sandboxed pytest hangs at session finish (NF-2026-03050)
- project_context.blind is enforced but cannot be set through any MCP task surface (NF-2026-03051)
- Accept refuses post_promotion_candidate_mismatch when sealed changed paths include a no-op path (NF-2026-03052)
- release_cut: an accept landing between host_tests and the release commit still ships untested bytes (NF-2026-03054)

**Changed**

- Context cache is dormant and does not reduce project-context construction cost (NF-2026-00406)
- P4: One protocol-alert schema and atomic writer (NF-2026-00682)
- P5: One canonical JSON output implementation for manager and worker (NF-2026-00683)
- The first validation-only replay launch after recover_blocked_rework fails with validation_toolchain_authority_receipt_card_identity_mismatch; a second recover+launch succeeds (NF-2026-01047)
- No per-MCP-tool call meter: manager tool-surface reduction cannot be measured (NF-2026-01074)
- review_packet omits the result of a read-only (research) card (NF-2026-01200)
- Idle AIWorkHub MCP servers burn CPU and memory: 76% CPU / 2.6 GB and 39% / 360 MB, dashboard_reader 17% / 140 MB (NF-2026-02455)
- Refusals that do not teach: session_write, callback_ack and needfix_transition errors omit the valid arguments, actions or reason (NF-2026-02460)
- Reviewers do not receive the card's read_first files and flag code a cited domain rule mandates (NF-2026-02461)
- A task_created NeedFix whose unlaunched card is already covered by a landed fix has no direct close path: duplicate and resolve_verified both refuse task_created (NF-2026-02600)
- vscode_lm_activity redactor has no PEM private-key rule and leaves part of a quoted secret that contains a backslash-newline (NF-2026-02644)
- Exchange hub: problem detail page/API, evidence-based closure rule and "fixed in a newer version" view (NF-2026-02959)
- Exchange hub hardening: connection cap, schema user_version migrations, paginated problem list (NF-2026-02960)
- Dashboard reader: single-threaded snapshot build blocks small requests (p90 11 s, max 137 s) and three reader processes run at once (NF-2026-02965)
- Dashboard freeze: every snapshot is re-sanitized and all ~20 panels re-rendered even when nothing changed (NF-2026-02966)
- Dashboard refactor C1: tests read extension.js/app.js/app.css source text directly, so any module move breaks them (NF-2026-02967)
- Dashboard refactor C2: dead code in the extension (DashboardViewProvider, sidebar branch, runtime-events.js) (NF-2026-02968)
- Declared validation fails on the base commit: node vscode-extension/test/run-all.js [cmd 8c47f8e92e97] (NF-2026-02969)
- Declared validation fails on the base commit: .venv/Scripts/python.exe -m pytest tests/test_dashboard_mcp_app.py -q [cmd 679bc1edebcc] (NF-2026-02974)
- Fixed 300/600 s reviewer and validation timeouts kill work under IO load; they are not load-aware and not a dashboard setting (NF-2026-03005)
- bodygrep over a large folder returns result_state incomplete after one page; callers stop instead of following next_cursor (NF-2026-03006)
- Accept spends 42% of its time unattributed and repeats declared validation without accept slot priority (NF-2026-03014)
- Launch and validation run on an installed runtime that lags canonical, and nothing tells the manager (NF-2026-03015)
- Owner switch: turn all neighbour-test stages off for this repository (temporary, until the neighbour refactor) (NF-2026-03016)
- Launch must serialize cards whose source write scopes overlap (auto depends_on, explicit override) (NF-2026-03019)
- Accept: check parent_changed_since_launch before the combined-tree validation, not after it (NF-2026-03020)
- Exclusive "benchmark" resource class so timing runs do not share the CPU with accept validations and worker builds (NF-2026-03022)
- Bootstrap mailbox.loop tells a Claude manager to start a watcher even when the Stop hook already arms the wake (NF-2026-03029)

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
