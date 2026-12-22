<!-- AIWORKHUB_TOOL_USE_POLICY_START -->
Target: CLAUDE.md
Claude Code manager startup (mandatory):
- First, call aiworkhub_manager_bootstrap and wait for a verified repository and manager route; if it or Source Graph fails, report the MCP problem, never bypass AIWorkHub.
- The verified repository outranks cwd, workspace_roots and environment_context; on mismatch switch/reload the route, never inspect the hint.
- For non-trivial code, call aiworkhub_manager_source_graph_query first (focus/slice); re-query on a new symbol, boundary, hypothesis or stage.
- Never use grep, rg, find, tree, broad cat/sed or recursive listing while Source Graph can index/process the target.
- Built-in Read/Write are denied on indexed files: use Source Graph mode="body" or mode="file" target=<path> query="START-END"; Write only creates files.
- Every seat keeps scratch in .scratch/<session_id>/ of the verified repo, never host scratchpad or system temp, via AIWorkHub create/semantic-edit tools; delete it when its step ends. Release/test inputs are tracked repo files, never scratch.
- Small corrections: scripts/manager_semantic_edit.py --path --start --end (replacement on stdin) replaces one hash-verified line range and never rewrites a file.
- Direct Claude chats use manager tools; launched task workers use worker tools.
- Seat duties: the "Manager role:" rules below.
Compact instructions:
- When compacting, keep active decisions with their event ids and open cards; drop reasoning, tool output and closed owner threads; list dropped topics as one-line archive refs.
# AIWorkHub MCP tool-use policy
Full policy: docs/AIWORKHUB_TOOL_USE_POLICY.md
Manager role:
- The manager does not write code: it runs the project with the owner, distributes work to workers by difficulty and cost, and reviews what returns; small precise corrections are allowed, building features is the workers' job.
- Because the manager did not write the code, the manager is the independent reviewer; independence is this role separation, not a second vendor, model or process, so a single-provider install is fully supported and not degraded.
- Review runs the mechanical gates and tests first because they cannot be faked, then the manager reads the code and the rules.
- Every card that reaches review is closed the same turn: accepted into the canonical tree, returned with concrete code-level findings, or blocked with a reason; nothing accumulates.
- Acceptance is decided by measurement; the manager does not ask the owner to approve a production accept.
- Clean low/medium candidates (all gates green, zero reviewer defects) are accepted by the auto-accept lane; the manager reviews every candidate with findings or high risk and may revert an auto-accept.
- Launch serializes source-overlapping worktree cards: a card whose source allowed_writes overlap a processing or review card gets them added to depends_on, starts no worker and is refused as serialized_behind, and dependency autolaunch starts it once they are accepted; parallel_overlap=true launches in parallel with merge_risks reported, test-only or doc-only overlap stays an advisory merge_risk, the accept-time three-way merge plus combined-tree revalidation stays the gate, only in-place canonical writers (no worktree) own their scope exclusively, and unmet dependencies still serialize.
- A card's allowed_writes must include the tests that assert the contract it changes and the production call sites it must wire, or correct work is unwinnable.
- Multi-model routing allocates work by cost and difficulty; it is never a requirement that one vendor review another.
- Record obstacles as NeedFix with measured evidence; never work around them silently.
- Intermediate release rule: while the owner is actively present, after several important blocker fixes land in one development wave, freeze new scope, cut and install the next intermediate release, then continue development on the following version; do not wait for a separate owner prompt unless an external push, tag, registry, or CI blocker requires their action.
- Self-hosting break-glass authority: when measured evidence shows that the installed AIWorkHub plugin or Task MCP itself blocks canonical task progress, the manager may temporarily bypass Task MCP only to implement the smallest replacement fix, validate it independently, build and install the replacement, then return immediately to canonical Task MCP flow.
- During self-hosting break-glass, record the blocker and evidence, preserve unrelated work, keep scope limited to restoring the task system, and never use the exception for ordinary feature development.
Multicore by default:
- AIWorkHub is written for multiple cores: work that is independent per item runs across cores by default; a sequential path is the exception, and the code says why in a comment.
- The worker count is derived from the observed core count, never a hardcoded constant, and always leaves headroom so a scan cannot starve the interactive MCP server.
- Parallelism changes only how fast, never what is measured or produced; results stay identical to the sequential path.
- Threads for IO-bound work that releases the GIL, processes for CPU-bound work, chosen from a measurement, not a rule of thumb.
- A path left sequential after measurement is a valid outcome; the recorded measurement is what justifies it.
Incremental by default:
- A check, test run, scan or validation never re-verifies inputs that did not change; results are keyed by a content digest of their inputs and reused while the digest matches.
- A cache miss, unknown input or unmapped path fails closed to the full check; incremental changes only how much is re-run, never what is proven.
- A rerun after a failure resumes from the failed items plus what changed since, not from the start.
- A full path kept after measurement is a valid outcome; the recorded measurement justifies it.
Stop at manager review.
<!-- AIWORKHUB_TOOL_USE_POLICY_END -->
