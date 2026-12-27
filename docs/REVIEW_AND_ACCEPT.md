# Review and accept

A worker never changes your tree. It produces a **candidate** in an isolated
worktree. This guide covers how that candidate becomes canonical code.

## From review_ready to a decision

A finished candidate is `review_ready`. Mechanical gates and the card's declared
validation run first, then reviewer lenses (correctness, security, code quality)
read the change. The manager then takes one decision:

- **Accept.** `aiworkhub_agent_accept_review` re-runs the scope, required-output
  and validation gates, checks that the changed files still match their recorded
  hashes, and only then promotes. If a check fails, the canonical tree is
  untouched and the card stays in review. By default the promoted paths are also
  committed (`auto_commit`); nothing is pushed.
- **Reject.** `aiworkhub_task_reject_review` returns the card with exact feedback
  in `reason`. `to` is `pending` (rework, the default).
- **Block.** The same tool with `to="blocked"`. `archived` and `superseded` are
  also available.

Every card that reaches review is closed the same turn. Nothing piles up.

```python
aiworkhub_task_reject_review(
    task_id="<task_id>",
    reason="parse() accepts an empty input; add the refusal and a test.",
    to="pending",
)
```

## Auto-accept lane and earned autonomy

The lane accepts clean candidates without a manager turn. It is **off by
default**; enable it with `{"enabled": true}` in
`.aiworkhub/config/auto_accept.json`.

A candidate qualifies only when the quality gate and the worker tool-use gate
passed, every required reviewer lens is usable, no defect was reported, the
accept preview is not blocked and the risk tier is low or medium. It runs the
same accept path as the manager, and any other case goes to the manager.

Autonomy is earned per class: runner, work kind and risk tier.

- **Narrowing (always on).** If more than 10% of the auto-accepts among a
  low/medium class's last 20 accepted outcomes were reverted or caused defects,
  the class goes back to manager review. Later clean accepts age the bad ones
  out.
- **Widening (opt-in).** With `AIWORKHUB_AUTO_ACCEPT_WIDEN_HIGH=1`, a high-risk
  class qualifies only with at least 10 accepted outcomes among its last 50 and
  no revert, caused defect or manager reject. Critical is never widened.

## Detached accept

With `detach=true` the call returns at once with `accept_job_id` and a `state` of
`validating` or `done`, and the outcome also arrives as a callback. The default
is `detach=false`.

- **Read it** with `aiworkhub_agent_task_status` (by request or task id; see the
  `accept_job` key), or repeat the identical call.
- **By job id**, pass `restart_accept_job_id` with only `request_id` and
  `task_id`. A refused job starts again from its stored parameters; a job that is
  still validating or already succeeded is only reported, never re-run.
- **Server restart.** Interrupted jobs are restarted at the next manager
  bootstrap.
- **High and critical** tiers need `confirm_high_risk=true`, detached or not.

```python
aiworkhub_agent_accept_review(
    request_id="<request_id>",
    task_id="<task_id>",
    detach=True,
)
```

## Manager correction

For a small, confirmed, correctable finding, the manager can accept the sealed
candidate **plus a patch** instead of paying for a rework round.
`manager_correction` takes `patch`, `finding_ids` and `reason`. The declared
validation and the mechanical gate run on the corrected bytes, and those bytes
are promoted. Critical findings are never correctable.

Build the patch with `aiworkhub_manager_correction_prepare`, without retyping it.
The short round has five steps:

1. `workspace="open"` makes an editable copy of the candidate at
   `.aiworkhub/runtime/corrections/<request_id>/tree` and returns `copy_path`.
   A second open returns the same copy with `reused=true` and keeps your edits;
   copies older than 3 days are removed.
2. Edit the files in the copy with your own editor tools. New files are fine;
   caches and `.gitignore`d files are not part of the patch. Deleting a file is
   refused (`deletion_not_supported:<path>`).
3. `workspace="patch"` compares the copy with its baseline, builds one patch,
   checks it with accept's own applier and stores it at
   `.aiworkhub/runtime/corrections/<request_id>/<patch_sha256>.patch`. To try it
   on an isolated copy first, add `run_validation=true` and `confirm=true`. The
   reply carries `patch_path`, `patch_sha256`, `hunks`, `paths` and a ready
   `manager_correction` object; the text only comes back with `include_patch=true`.
   Refusals: `workspace_not_open`, `workspace_unchanged`.
4. Pass that `manager_correction` object to `aiworkhub_agent_accept_review` (or
   `aiworkhub_agent_accept_preview`) as it is. `patch_path` stands in for `patch`
   and must point under `.scratch/` or `.aiworkhub/runtime/`; accept reads the
   file as UTF-8 without newline translation. Limits: 1 MiB, 16 files, 256 hunks;
   hunks without context lines are accepted. Refusals: `patch_path_not_allowed`,
   `patch_path_not_found`, `patch_path_too_large:max_bytes=<limit>`,
   `patch_path_not_utf8`, `patch_and_patch_path` (both given),
   `patch_path_changed` (`patch_sha256` differs from the file).
5. `workspace="discard"` removes the copy of that request id.

Without `workspace`, `edits` (line ranges against the sealed candidate) still
return the patch text as before.

A repository can also keep a confirmed LOW finding as technical debt. Set
`"low_confirmed_is_debt": true` in `.aiworkhub/quality.json` (default off), then
call `aiworkhub_manager_review_finding_dispose` with `disposition="debt"` and a
`reason`. The accept files one NeedFix record for it.

```python
aiworkhub_manager_correction_prepare(
    request_id="<request_id>",
    edits=[{"path": "src/app.py", "start": 12, "end": 12,
            "replacement": "    limit = 100\n"}],
)
```

## Incremental validation

Unchanged inputs are not verified again. Results are keyed by a digest of their
inputs, and anything unknown or unreadable runs.

- A neighbour test that already passed with the same inputs is skipped.
- A repository-declared quality check reuses its result while its digest matches.
- Accept carries declared validation rows over when none of their inputs changed
  since the candidate was finalized.

When a row turns red at finalization, only its failing tests are rerun once, in
isolation. If they pass alone, it is treated as a host-load flake and the
candidate gets one validation-only replay. If they still fail, or nothing could
be proven, the hold stands.

## Host jobs

Long host commands run as durable jobs: ordered steps on one pinned commit, in a
scratch tree. Only a `promote` step copies declared outputs back to your checkout.

- Start with `aiworkhub_manager_host_job_start`.
- Follow with `aiworkhub_manager_host_job_status`; an empty `job_id` lists jobs.
- Stop with `aiworkhub_manager_host_job_cancel`.

After a restart, the server resumes a lost job from its first unfinished step. If
it cannot, the job list shows why in `needs_manual_resume`; resume by hand with
`resume_job_id` and `resume_from`.

```python
aiworkhub_manager_host_job_start(
    steps=[{"name": "build", "kind": "run",
            "argv": ["python", "-m", "build"]}],
)
```

## Related

- [Callback delivery](CALLBACKS.md)
- [Architecture](ARCHITECTURE.md)
