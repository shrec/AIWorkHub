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
