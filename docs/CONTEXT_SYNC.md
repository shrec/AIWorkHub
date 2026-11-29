# KB + AI Memory sync between machines

The KB (`.aiworkhub/kb/knowledge.sqlite`) and AI Memory
(`.aiworkhub/memory/memory.sqlite`) are binary sqlite files that git cannot
merge. `src/aiworkhub/context_sync.py` keeps them in step across machines
through a text journal that git *can* merge. The sqlite files themselves are
never committed or rewritten by git for this sync.

## Journal

* `.aiworkhub/shared/context/memory.jsonl` and `.aiworkhub/shared/context/kb.jsonl`
  are tracked and append-only. `.gitattributes` marks them
  `text eol=lf merge=union`, so a pull concatenates both machines' lines with
  no conflicts.
* One JSON line per committed row version:
  `{kind, key, fields, updated_at, deleted, origin, sha256}`. `sha256` covers
  the canonical body (kind, key, fields, updated_at, deleted) but not `origin`,
  so the same version exported by both machines counts once. `origin` is a
  random per-machine id kept in `.aiworkhub/runtime/context_sync/origin`.
* Tombstones (`deleted: true`) carry only `fields.status` (`archived` or
  `superseded`). Applying one soft-deletes the row, the same way the local
  write path does.
* **Only project-scope memories are journaled.** Every other memory scope stays
  on the machine where it was written, because the repository is public.

## Export

`memory_write` and `kb_write` (`context_writes.py`) append the committed row
version once their own transaction has committed. If the append fails, the
canonical write is not undone and does not fail. The write receipt reports the
failure under `journal` (`ok: false`, `error: journal_append_failed`).

Seed the journal once from existing databases (versions the journal already
holds are skipped, so running it again is a no-op):

    python -m aiworkhub.context_sync export --full

## Import

Lines are applied by natural key (`key`). The winner is deterministic: newest
`updated_at`, ties broken by the larger `sha256`. The local current row also
takes part, so an older line never overwrites a newer unjournaled local edit.
Both machines therefore converge on the same rows whatever the line or import
order. Imports are idempotent.

Malformed lines are skipped and counted (`malformed`, `malformed_samples`).
They never crash an import and never delete anything.

Imports are incremental. The size, mtime and sha256 of the journal last
imported are kept in `.aiworkhub/runtime/context_sync/<kind>.state.json`:

* if size and mtime are unchanged, the journal is not read at all;
* if the bytes hash to the stored digest, nothing is applied;
* if the state is missing or unknown, a full import runs.

Import runs automatically before the manager's KB and AI Memory reads
(`kb_search`, `kb_get`, `kb_related`, `ai_memory_search`, `ai_memory_get`,
`ai_memory_related`) and before every `memory_write` and `kb_write`. When the
manager write gate is closed, a pending import is deferred and the read
reports it under `context_sync`.

    python -m aiworkhub.context_sync status
    python -m aiworkhub.context_sync import [--full] [--kind memory|kb]

## Two-machine workflow

1. On each machine: `python -m aiworkhub.context_sync export --full` (once).
2. Commit `.aiworkhub/shared/context/*.jsonl` and push.
3. On the other machine: pull. The next manager read or write imports the
   merged lines (or run `python -m aiworkhub.context_sync import`).

`.gitignore` un-ignores `.aiworkhub/shared/context/`, so the journal is tracked
and merged by git with `merge=union` from `.gitattributes`.
