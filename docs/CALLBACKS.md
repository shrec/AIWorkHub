# Callback delivery

AIWorkHub sends every claimed task that reaches review to the verified manager
for the repository that owns it. The task's terminal substatus does not filter
delivery: successful, blocked, failed, timed-out, cancelled and rejected worker
outcomes all enter the same review inbox with their truthful disposition.

## Durable lifecycle

Terminal transitions enter a repository-local outbox. Events are deduplicated
by task, transition, manager route and claim episode, then leased in bounded
per-manager batches. Temporary busy-manager conditions are parked with backoff;
transport failures use an independent retry budget. Expired leases are
reclaimed after restart, and activation reconciles review rows with missing
outbox entries.

Callbacks never contain worker output, prompts, credentials or source. The wake
message carries only validated task identifiers and terminal transitions; the
manager reads the full evidence through MCP.

## Manager transports

Which manager chat is woken automatically depends on the client:

- **Built-in Manager (dashboard Manager chat):** the supported fully automatic
  path for every backend (`codex_cli`, `claude_cli`, `opencode_cli`). The seat
  bootstraps as `provider=manager_chat` with `route_state=ready` and
  `callback_supported=true`. Its wake consumer claims each callback batch and
  runs it as a manager turn, so reviews continue without an owner prompt. Use
  it to run Codex models with automatic callbacks, including on Windows.
- **Claude Code chat:** runs the manager mailbox loop below. The
  provider-neutral `aiworkhub_manager_callback_wait` /
  `aiworkhub_manager_callback_ack` and their Claude-named aliases
  `aiworkhub_claude_callback_wait` / `aiworkhub_claude_callback_ack` (a
  two-phase MCP long-poll) return the same batch, lease and ack results on a
  Claude route. Once per session, after bootstrap, start the watcher in the
  background under the host's line monitor (in Claude Code, the Monitor tool
  streams each stdout line):
  `python -m aiworkhub.manager_callback_watch --repo <repo> --provider claude --origin-thread-id <manager session id> --follow`.
  It stays alive and prints one `callback_pending` JSON line per pending batch
  (without claiming it), which re-invokes the model. Each line means
  `aiworkhub_claude_callback_wait` -> immediate `aiworkhub_claude_callback_ack`,
  with no restart. Hosts without a line monitor run the one-shot form (without
  `--follow`, as bootstrap's `mailbox.watch_argv` renders it); it exits on each
  callback and is restarted after the ack. Without the watcher
  the chat only polls and `aiworkhub_dispatcher_health` reports
  `manager_inbox_no_live_delivery` with a `remediation` naming it.
- **Codex VS Code sidebar chat:** manager inbox only. The App Server mux that
  used to push-wake a Codex thread was retired in 0.12.85 and Codex has no
  callback-wait tool, so the sidebar chat receives no push. It can still manage
  the repository; it polls `aiworkhub_task_review_queue` or
  `aiworkhub_completion_inbox` itself.
- **OpenCode chat:** the same mailbox loop, on the `opencode` lane, once its
  route is verified (see [OpenCode manager route](#opencode-manager-route)).
- **Other MCP clients:** the repository review inbox remains authoritative even
  when a client has no push-wake API.

Dashboard route status is evidence, not optimism: `available`, `pending` and
`degraded` describe the live manager tuple, transport, backlog, retry state and
last delivery.

## Manager mailbox loop

A direct-chat manager (Claude Code or OpenCode) never assembles the watch
command by hand. The loop is:

1. **Bootstrap.** `aiworkhub_manager_bootstrap` returns a `mailbox` block for
   the verified route: `delivery_mode`, `watch_argv` (the exact watcher argv
   for this repository, provider and origin session) with `watch_env`, and the
   `wait_tool` / `ack_tool` names (`aiworkhub_manager_callback_wait` /
   `aiworkhub_manager_callback_ack`). A route that is not a mailbox route
   (Codex, Manager Chat, unverified) gets `available=false` with a `reason`.
2. **Start the returned watcher.** Run `watch_argv` in the background,
   unchanged, with `watch_env`. It only peeks, never claims.
3. **On wake, wait with the previous ack ids.** When the watcher exits, call
   `aiworkhub_manager_callback_wait` passing the previous `callback_ready`
   reply's `batch_id` / `lease_id` as `ack_batch_id` / `ack_lease_id` (empty
   on the first call). The acknowledgement and the next claim happen in one
   identity-checked transaction, so the loop is a single repeated call; then
   start the watcher again. `aiworkhub_manager_callback_ack` remains the
   explicit fallback.

The provider is always resolved from the verified route, never from an
argument or an environment toggle. Lease/ack two-phase semantics and
idempotence are unchanged: an unacknowledged lease is reclaimed and
redelivered, and a second acknowledgement of the same batch is rejected
without side effects.

**Honest wake subscription.** While it runs, the watcher keeps a heartbeat
lease naming its provider and origin session. `aiworkhub_dispatcher_health`
reports `mailbox_subscription=subscribed` only while a live lease exists for
the verified route, and `passive_mailbox` (with `mailbox_subscription_reason`)
otherwise -- including after the watcher exits. A stale, foreign-provider or
unreadable lease is never read as subscribed.

## OpenCode manager route

OpenCode is a mailbox-only manager: its callbacks use the `opencode` lane of
the callback store. The route is fail-closed and bound to the exact repository
and OpenCode session, like the Claude and Codex identities. The OpenCode
session owner (its AIWorkHub plugin) publishes
`.aiworkhub/runtime/manager_routes/opencode/<pid>.json` with `provider`,
`pid`, `session_id` (`ses_...`), `repo_id`, `repo_root` and `start_ticks` (the
owner pid's process start ticks). The MCP server
accepts it only when exactly one well-formed descriptor names this repository
(`repo_id` and resolved `repo_root`), the file name is its `pid`, that pid is
a same-user ancestor of the MCP server whose current start ticks equal the
recorded `start_ticks`, and no Claude Code ancestry is present. A verified
Codex route always outranks an OpenCode descriptor.
Anything else -- a descriptor for another repository, a pid that is not an
ancestor, a missing or mismatched `start_ticks` (a stale descriptor whose pid
was reused), two candidate descriptors, a bare environment variable -- is an
unverified claim and is refused; `aiworkhub_manager_callback_wait` then names
the refusing step in `opencode_route_probe`.

## Codex sidebar route states

A Codex sidebar chat bootstraps as a verified manager. Its callback route is a
separate question:

- When Codex passes `CODEX_THREAD_ID` (with
  `CODEX_INTERNAL_ORIGINATOR_OVERRIDE=codex_vscode`) into the MCP server
  environment, the route binds to that thread and callbacks land in its inbox.
- Otherwise bootstrap reports `route_pending` with wake reason
  `codex_thread_id_not_observed`. Since 0.12.85 this is the expected state, not
  a broken install. `aiworkhub_task_create` then refuses callback-required
  cards with `callback_route_pending:codex_thread_id_not_observed`, unless a
  built-in Manager seat is active for the same repository; that seat then owns
  the callbacks.
- `callback_adoption` with reason `callback_capable_manager_route_required` in
  the bootstrap reply is informational: this chat did not take over another
  provider's pending wakes. It does not gate launches.

## Retired Codex sideband

Up to 0.12.84 an optional adapter wrapped the Codex executable selected by VS
Code and proxied its stdio App Server stream to wake the exact visible thread.
The App Server protocol and the `chatgpt.cliExecutable` setting are owned by the
Codex extension and are not a stable public contract, so 0.12.85 retired it:
activation no longer installs the launcher and restores a
`chatgpt.cliExecutable` that still points at it. Task state and callback events
never depended on the adapter. The original decision is recorded in
[ADR 0004](adr/0004-codex-callback-compatibility-boundary.md); a documented
editor callback API could add a push path for the sidebar again.
