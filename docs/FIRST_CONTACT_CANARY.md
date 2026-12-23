# First-contact canary

`scripts/first_contact_canary.py` measures how AIWorkHub enters a repository
it has never seen. It uses no tokens and no network, and writes one JSON
artifact.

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
