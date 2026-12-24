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
| `card` | the card the run sent: the card file's own fields, without `task_id`, `runner` and `topic` (`null` when the card was refused); `--replay --with-card` starts exactly this card |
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

## Replay: measure a stored artifact again (`--replay`)

A tracked artifact is a baseline. `--replay` measures the same repository
revision again and compares the result with it.

```
python scripts/first_contact_canary.py --source <local clone> --replay scripts/first_contact_baselines/py-airflow.json [--out <artifact.json>]
```

- `corpus_id` and `repository_revision` come from the artifact. `--corpus-id`, `--revision` and `--launch-card` beside `--replay` are refused.
- By default a replay runs only the token-free steps: no server starts, nothing is spent, and `outcome_*` steps never run.
- `--with-card` also runs the card the artifact stored in `outcome.card`, with the artifact's `outcome.runner`, `adapter_id`, `model` and `deadline_seconds`. A matching option (`--runner`, `--adapter-id`, `--model`, `--deadline-seconds`) replaces that one value. **This spends provider tokens.**
- The source must still be a clone that holds the artifact's revision. A corpus id is checked against the fixed corpus pin as for `--corpus-id`.

Every refusal is named, exits 2 and happens before a room or an artifact is written:

- `replay_unreadable:<error type>`: the file is absent, too large, not UTF-8 or not JSON
- `replay_not_a_first_contact_artifact`: not schema `aiworkhub.first_contact.v1`, or its steps are not a non-empty list of `{name, state, facts}` with a valid state
- `replay_lacks_revision`
- `replay_lacks_card:<reason>`: only with `--with-card`; `outcome.card` is absent or is not a valid card (the card file rules above apply)
- `replay_conflicts_with:<options>`: `--corpus-id`, `--revision` or `--launch-card` was given
- `with_card_requires_replay`

The baseline's own `exit_code` and `room.cleanup_error` are not a reason to refuse it.
`--runner` and the other launch options without `--with-card` are refused as
`launch_options_without_launch_card`.

### What counts as a regression

The new artifact carries `replay`: `baseline_run_id`, `baseline_aiworkhub_revision`,
`regressions`, `improvements`, and for every compared step `elapsed_seconds`
`{baseline, new}`. Only steps the replay ran are compared. A step state ranks
`pass` > `unknown` > `fail`. A regression is one of these:

| rule | regression when |
|---|---|
| step state | the state ranks lower than in the baseline |
| `index_cold` `files_seen` | lower than in the baseline |
| `index_cold` `entities_written` | lower by more than 1 percent of the baseline |
| `index_cold` `error_count` | higher than in the baseline |

A fact the baseline holds and the new `index_cold` lacks is also a regression. The
mirror image of each rule is listed as an improvement. **Times are reported and
never judged**: hosts and their load differ, so a slower run alone is never a
regression.

Each regression prints one line (`regression: index_cold: files_seen 5746 -> 5700`)
and the exit code is 1. The exit codes are otherwise those above.

### How to add or refresh a baseline

1. Clone the corpus repository to `.aiworkhub/runtime/first_contact/sources/<corpus_id>` and check out nothing special: the canary reads the pinned revision itself.
2. Run the canary once with the corpus pin and, to record a card, with a card file:
   `python scripts/first_contact_canary.py --source .aiworkhub/runtime/first_contact/sources/<corpus_id> --corpus-id <corpus_id> --launch-card CARD.json --runner <runner> --adapter-id <adapter> --out scripts/first_contact_baselines/<corpus_id>.json`.
   The file name is the corpus id. The artifact stores the card it sent as `outcome.card`: the card file's own fields, without `task_id`, `runner` and `topic`.
3. Read the artifact. A baseline that records a failed step bakes that failure in, so refresh it only from a run you accept.
4. Replay it once (`--replay`) and commit the file. `tests/test_first_contact_replay_nf03112.py` parses every tracked baseline through the replay parser, so a broken file fails a test without a clone.

## The release gate: `release_cut.py` steps `first_contact` and `first_contact_replay`

`scripts/release_cut.py` checks the baselines in the preflight step `first_contact`, directly
after `wsl` and before `store_snapshot`: each baseline parses and its clone exists, so a
missing clone or an unreadable baseline stops the cut before the bump changes anything. That
step replays nothing, in a real cut as in `--dry-run`.

The replays run once, in the cut step `first_contact_replay`, directly after `wsl_tests` and
before `receipt`, so they start only after the host and the WSL suite passed, and a cut whose
suite fails runs none (NF-2026-03138). For every `scripts/first_contact_baselines/*.json`,
sorted, it runs

```
python scripts/first_contact_canary.py --replay <baseline> --source .aiworkhub/runtime/first_contact/sources/<corpus_id> --out .scratch/release/<version>/first_contact_<corpus_id>.json
```

- The replays run one after another: each run's index already uses every core but the headroom.
- The gate is token-free and never passes `--with-card`.
- No baseline files: both steps are skipped, with that reason.
- A baseline that cannot be replayed, or names no usable `corpus_id`, fails `first_contact`.
- A missing clone fails `first_contact` and names the corpus id, the clone URL the baseline recorded and the directory. Clone the repository there, or pass `--skip-first-contact`.
- A replay that exits non-zero fails `first_contact_replay` and names its regressions, or its failed steps, or what it printed last. The step lies after the release commit, so the recovery line restores that commit (`git reset HEAD~1` and the release files) before the receipt, the tag and the push, and the resume record already holds both suites' verdicts: the rerun runs only their failed and impacted tests.
- `--dry-run` only checks that the baselines parse and the clones exist.
- `--skip-first-contact` skips both steps, as `--skip-wsl` does, and the JSON summary reports `skip_first_contact`.
