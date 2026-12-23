# First-contact canary

`scripts/first_contact_canary.py` measures how AIWorkHub enters a repository
it has never seen. By default it uses no tokens and no network, and writes one
JSON artifact. The opt-in `--launch-card` stage (see below) runs one real card
and spends provider tokens.

```
python scripts/first_contact_canary.py --source <local clone> [--corpus-id <id>] [--revision <commit>] [--out <artifact.json>] [--keep]
```

## What it does

The script never writes to the source clone. Every run works in a clean room at
`.aiworkhub/runtime/first_contact/<run id>/repo` inside this checkout.

| step | product call | pass means |
|---|---|---|
| `clean_room` | `git clone --no-hardlinks --no-checkout` (adds `core.longpaths=true` on Windows), then a detached checkout | the exact revision is checked out and carries no `.aiworkhub` |
| `bootstrap` | `repository_state.bootstrap_repository` | the manifest and durable directories exist in the room |
| `index_cold` / `index_warm` | `source_graph.build_index`, called twice | files were indexed with no errors, and the warm build changed nothing |
| `exclusions` | reads the `files` table and checks it against `source_graph.load_ignore_policy(...).exclude_dirs`, plus `.aiworkhub` and `.git` | no indexed path lies under a skipped directory |
| `toolchain` | `quality_evidence.detect_languages`, `detect_declared_tools` and `detect_installed_tools`, plus `toolchain_registry.registry_status` | every declared tool is installed |
| `validation` | `quality_evidence.repo_config_status` and `load_repo_config` | the repository declares validation checks |
| `card` | `task_templates.expand_template`, then `classify_task_card`; the card is never stored or launched | the first card is accepted |

- `--revision` defaults to the source HEAD.
- `--corpus-id` takes the revision from `external_qualification.fixed_corpus_manifest()`.
- Submodules are never fetched. If a `.gitmodules` file exists, `clean_room` records that the submodules are absent.

## Artifact

The artifact has schema `aiworkhub.first_contact.v1` and records:

- the run id, OS and Python version
- the AIWorkHub revision
- the repository URL, when known
- the exact repository revision
- `provider_tokens: 0`

Each step is recorded as `{name, state, reason, elapsed_seconds, facts}`, where
`state` is `pass`, `fail` or `unknown`. How states are assigned:

- A step that raises is recorded as `fail`, with the error type and message.
- Steps that depend on a failed step are recorded as `unknown` with the reason `skipped:<step>_failed`. Independent steps still run.
- A step the product cannot decide, such as a repository with no declared checks, is `unknown` with a reason. It is never `pass`.

The artifact contains no absolute host paths and no user name. Paths are
written relative to the room, or replaced by labels such as `<room>`,
`<source>` and `<home>`. The `index_*` facts carry the published index size as
`index_db_bytes`. `source_bytes` is `null`, because `BuildReport` records no
source byte count.

## Exit codes and cleanup

| code | meaning |
|---|---|
| `0` | no step failed; `unknown` states are allowed and printed |
| `1` | a step failed, or the room could not be removed |
| `2` | bad arguments, or a refused source |

A refusal is printed by name. The refusal names are:

- `source_not_local_path`
- `source_not_a_directory`
- `source_not_a_git_clone`
- `source_carries_aiworkhub`
- `revision_carries_aiworkhub`
- `source_lacks_revision`
- `source_lacks_corpus_revision:<id>`
- `unknown_corpus_id`
- `revision_conflicts_with_corpus_pin`

The room is deleted at the end of every run unless you pass `--keep`. On
Windows, read-only git objects are made writable and the delete is retried.
While the script runs, temporary files go under the run directory. Nothing is
written outside `.aiworkhub/runtime/first_contact/` and the `--out` path.

## Opt-in: one real card to the product's decision (`--launch-card`)

Without `--launch-card` nothing above changes: same steps, `provider_tokens: 0`,
`network_used: false`, and no `outcome` key.

```
python scripts/first_contact_canary.py --source <local clone> --launch-card CARD.json --runner <runner> --adapter-id <adapter> [--model <model>] [--deadline-seconds 5400]
```

**This spends provider tokens.** A real worker runs one card in the clean room,
and the product's own auto-accept lane decides it. The canary only observes. It
never calls `aiworkhub_agent_accept_review`, never disposes a finding and never
relaxes a gate. The only tools it calls are listed in `OUTCOME_TOOLS`:
`aiworkhub_task_create`, `aiworkhub_agent_launch_task`,
`aiworkhub_agent_task_status`, `aiworkhub_agent_cancel_task` and
`aiworkhub_task_cost_ledger`. Anything else is refused before it is sent.

`--runner` and `--adapter-id` are required with `--launch-card`. Any of the
launch options without `--launch-card` is refused (exit 2) as
`launch_options_without_launch_card`. A missing runner or adapter is refused as
`launch_card_requires_runner` or `launch_card_requires_adapter_id`, and a
`--deadline-seconds` of 0 or less as `deadline_seconds_invalid`.

### The card file

`CARD.json` is one JSON object of `aiworkhub_task_create` fields, at most 64 KiB.

- **Required:** `title`, `objective`, `acceptance`, `allowed_writes`, `required_outputs`, `validation`.
- **Optional:** `validation_roles`, `work_kind`, `read_first`. `aiworkhub_task_create` matches a card to a registered template, and an ordinary card matches only when `read_first` lists the same paths as `allowed_writes`.
- **Set by the canary:** `task_id` (`first_contact_<run id>`), `runner` (from `--runner`) and `topic` (`first_contact_outcome`). The card must not contain them.

The canary refuses any other card by name:

- `card_key_set_by_canary:<keys>`
- `card_unknown_keys:<keys>`
- `card_missing_keys:<keys>`
- `card_field_invalid:<key>`
- `card_not_object`
- `card_not_json`
- `card_too_large`
- `card_unreadable`

Example:

```json
{
  "title": "Add a subtract helper",
  "objective": "Add sub(a, b) to pkg/mod.py and a test for it.",
  "acceptance": ["sub(3, 1) == 2"],
  "allowed_writes": ["pkg/mod.py", "tests/test_mod.py"],
  "read_first": ["pkg/mod.py", "tests/test_mod.py"],
  "required_outputs": ["pkg/mod.py", "tests/test_mod.py"],
  "validation": ["python -m pytest -q tests/test_mod.py"]
}
```

### The extra steps

These steps run after `card`. Each one is recorded like the steps above.

| step | what happens | pass means |
|---|---|---|
| `outcome_card` | Validates the card. Writes `.aiworkhub/config/auto_accept.json` `{"enabled": true}` inside the room only. Initializes the room's task database. Starts this checkout's stdio MCP server (`python -m aiworkhub.server`) and calls `aiworkhub_task_create`. | the card is stored |
| `outcome_worker` | Calls `aiworkhub_agent_launch_task`, then reads `aiworkhub_agent_task_status` by task id until the card leaves `pending`/`processing`. If the product relaunches the card by itself (validation auto-rework, provider retry), the canary follows the newest request and records each attempt with its terminal state. | a candidate reached `review_ready`, or the card is finished; a failed attempt is `unknown` (`worker_terminal:<substatus>`), because the product may still rework it |
| `outcome_decision` | Waits for the auto-accept lane's `auto_accepted` / `auto_accept_declined` task event in the room's task database, read-only. | the card is accepted and the promoted commit exists in the room |

How `outcome_decision` is recorded:

- **Accepted:** the card is accepted and the commit exists in the room. The step is `pass`. A card that is accepted but whose commit is missing from the room is `fail` (`accepted_commit_absent_in_room`).
- **Declined:** the step is `unknown` with `auto_accept_declined:<reasons>`. A manager decision is still owed.
- **Failed:** a card that is `blocked` or `archived` is `fail`. So is a card that stays in review with a failure substatus for `FAILED_SETTLE_SECONDS` (120 s) without being relaunched (`card_failed:<substatus>`).

The server runs with `AIWORKHUB_MCP_STDIO_BACKEND=stdlib`. `AIWORKHUB_REPO` and
`AIWORKHUB_REPO_ROOT` point at the room, and `AIWORKHUB_ALLOW_WRITES` and
`AIWORKHUB_ALLOW_LAUNCH` are set to 1. Every other inherited `AIWORKHUB_*`
variable is dropped, along with the manager and session route variables in
`MANAGER_ROUTE_ENV_VARS`. This way the room can never bind to the calling
manager's session or repository, and the calling checkout's own config is never
written.

Before the server starts, the canary runs the product's own repository
initialization (`task_store.initialize_repository`) on the room, because the
earlier steps create only the manifest and the index. A refusal is recorded as
`initialize_refused:<reason>`.

`aiworkhub_task_create` needs a verified manager, so before the server starts the
canary opens a Manager Chat seat inside the room: a session record and a `0600`
token under the room's `.aiworkhub/runtime`. Only the room's server receives
that seat's environment. No provider turn is started for the seat, and it is
removed with the room.

### Deadline, Ctrl-C and shutdown

`--deadline-seconds` (default 5400) is a wall-clock stop for the measurement.
It is not a verdict on the model. When the deadline is reached, the running
worker is cancelled through `aiworkhub_agent_cancel_task`, with the reason
`owner_cancelled:first_contact_measurement_deadline`. The step is then
`unknown` with the reason `measurement_deadline_reached`, never `fail`.

Ctrl-C during the stage is recorded as `fail` (`interrupted`) and goes through
the same shutdown, in this order:

1. Cancel the live worker.
2. Close the server through its stdin.
3. Confirm the server process has exited (its process tree is killed if it does not exit after the grace period).
4. Remove the room.

A room that cannot be removed is reported as above.

### Outcome fields

When the stage ran, the artifact also carries:

- `network_used: true`
- `provider_tokens`, taken from the ledger (`null` when the ledger has none)
- an `outcome` object with these fields:

| field | meaning |
|---|---|
| `runner`, `adapter_id`, `model`, `deadline_seconds`, `task_id` | the route that was measured |
| `request_ids` | every request of the card, oldest first |
| `attempts` | `[{request_id, state, failure_kind, failure_class, cause, reason}]`; `failure_class`/`cause` come from `terminal_failure_classification.failure_disposition_from_substatus`, so mechanical delays and retries stay separate from model-quality failures without a second taxonomy |
| `reviewers` | the number of required reviewer lenses the status reply named (`null` plus `reviewers_reason` otherwise) |
| `decision` | `accepted`, `declined`, `failed`, `blocked`, `archived`, `deadline` or `null` |
| `decline_reasons` | the lane's own named reasons |
| `accepted_commit`, `changed_paths` | the promoted commit in the room and the paths it changed |
| `elapsed_seconds` | `create_launch`, `worker`, `review` (until the lane's decision is observed) and `accept` (verifying the commit) |
| `cost_usd`, `tokens` | from `aiworkhub_task_cost_ledger`; `null` plus `cost_reason`/`tokens_reason` when the ledger has no value, never a guessed 0 |
| `events_reason` | why the lane's task events could not be read, if they could not |
| `cancelled` | each cancel the canary issued, and whether the product accepted it |
| `server` | the tools called, the server's `exit_code`, `server_exited`, and `tree_gone` with its `tree_reason`: probed through the server's process group on POSIX, `null` with `tree_unprobed_on_windows` on Windows (the tree is still killed there if the server does not exit by itself), plus any `close_error` |

Every recorded string goes through the same scrubber as the rest of the artifact.
