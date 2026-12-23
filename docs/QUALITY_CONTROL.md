# AIWorkHub Quality Control

AIWorkHub treats a worker result as a candidate, never as proof that the work
is correct. Acceptance belongs to a verified manager and is based on bounded,
reproducible evidence from the exact repository, task, claim episode, inputs,
workspace and changed-path identities.

## Quality objective

The system optimizes for two error rates, not for the number of green checks:

- **False green:** incorrect or unsafe work is accepted.
- **False red:** correct work is rejected or repeatedly reworked.

The first is the primary safety risk. The second is a real cost and throughput
risk. Every new gate therefore needs both a positive fixture that remains green
and a targeted negative fixture that the gate must reject.

## Acceptance pipeline

Quality is controlled by five independent layers. A later layer may strengthen
an earlier one, but it may not turn missing or failed evidence into a pass.

1. **Frozen task contract**
   - Exact repository/task/runner/topic/claim identity.
   - Explicit success criteria, allowed writes, required outputs, validation,
     immutable inputs and dependencies.
   - Source Graph and context receipts when policy requires them.

2. **Worker isolation and self-validation**
   - Work is produced in an isolated, scope-constrained worktree.
   - The worker runs the card's exact validations and records artifacts, tool
     use and terminal truth.
   - Worker self-reports are evidence only; they never own PASS/FAIL.

3. **Deterministic quality floor**
   - Syntax/static parsing, exact scope and output checks, input/output hashes,
     repository-declared test/build/lint/type/security checks and destructive
     diff detection.
   - Required unavailable checks fail closed. `not_available` is never
     converted to `passed`.
   - Mechanical checks use argv arrays with `shell=False`; configuration is
     non-executable repository data.

### Change-sensitive Known Bug Scanner

The dependency-free Known Bug Scanner runs only against declared changed
paths. Its initial rule packs cover C/C++/CUDA, Python, JavaScript/TypeScript,
Go, Java/Kotlin, C#, PHP and crypto-sensitive code. High-confidence defects
such as disabled TLS verification, literal divide-by-zero, unsafe shell mode,
weak cryptographic RNG use and exact CUDA rotation-claim mismatch block the
deterministic floor. Lower-confidence lifetime, raw-pointer, unsafe-copy,
dynamic-code and shell-boundary findings remain warnings for manager review.

Every finding includes rule identity, severity, category, exact path/line,
bounded snippet and stable fingerprint. Source Graph risk modes are broader
candidate discovery; they never silently promote a heuristic into this
blocking gate.

4. **Independent judgment lenses**
   - A read-only reviewer, preferably a different provider for high-risk work,
     examines correctness, code quality and security without seeing the
     worker's rationale or being allowed to mutate the repository.
   - Findings must name a lens, severity, path/evidence and a falsifiable
     reason. Reviewer prose never directly computes the final verdict.

5. **Manager acceptance and integration proof**
   - The verified manager re-reads current canonical inputs, re-runs required
     checks, verifies changed-path hashes and promotes only the exact approved
     delta.
   - A combined-tree differential must validate the candidate together with
     every accepted dependency and concurrent change before final acceptance.
   - Acceptance records the deterministic verdict, reviewer disposition,
     rollback identity and complete bounded evidence bundle.

## Six canonical lenses

Each lens is a yes/no claim with a concrete way to falsify it. A numeric score
may summarize history, but may not replace the blocking verdict.

| Lens | Claim | Deterministic floor | Judgment residual |
| --- | --- | --- | --- |
| Correctness | Every success criterion and important boundary behaves correctly. | Exact validations, test collection, regression/differential checks. | Subtle logic and domain errors. |
| Does it run | The changed system builds and executes in the supported environment. | Exit status, timeout, collection and platform qualification. | None for the observed environment. |
| Test adequacy | Tests exercise the changed behavior and at least one relevant failure/boundary path. | Changed-test collection, change-sensitive coverage and risk-based mutation/revert-to-red probes. | Whether assertions truly capture intent. |
| Security | No unsafe input-to-sink flow, secret, traversal, injection or authority bypass is introduced. | Declared SAST/secret/dependency/memory-safety checks plus exact authority guards. | Novel or semantic vulnerabilities. |
| Code quality | The change is maintainable, cohesive and introduces no unjustified abstraction or dead path. | Lint, type checks, API-loss and repository hygiene checks. | Architectural clarity and long-term design cost. |
| Requirements and scope | Every frozen criterion is addressed and no undeclared path/behavior is changed. | Allowed-write enforcement, required outputs, immutable inputs and criteria evidence. | Semantic completeness of the implementation. |

## Risk-proportional profiles

The quality floor is universal; expensive checks are proportional to risk.

- **Low:** deterministic floor, focused tests, exact manager revalidation.
- **Medium:** low profile plus independent correctness review, change-sensitive
  coverage and combined-tree differential.
- **High:** medium profile plus cross-provider correctness/security review,
  required SAST/secret/dependency gates, mutation or revert-to-red probes where
  supported, full dependency-union validation and explicit human approval.
- **Critical/release:** high profile plus supported-platform matrix,
  reproducible artifacts/checksums, fresh-install E2E and rollback rehearsal.

Risk is derived from touched authority boundaries, destructive change,
security-sensitive sinks, public API/schema/storage migrations, concurrency,
release scope and task declarations. A worker cannot lower its own risk.

## Gate trustworthiness

AIWorkHub must test its gates, not only the code behind them:

- A committed negative-fixture matrix contains one known-good candidate and
  deliberately broken candidates for every blocking predicate.
- The reference implementation must pass; every targeted broken variant must
  fail for the expected reason.
- Benchmarks track false-green rate, false-red rate, unavailable-evidence rate,
  reviewer disagreement, rework yield and post-accept regression escapes.
- A new predicate is not blocking until its positive and negative fixtures are
  stable on Linux, Windows, macOS and the Remote-SSH contract where relevant.
- Historical calibration may tune reviewer/model selection, but never rewrite
  old evidence or silently weaken a repository policy.

The shipped `aiworkhub_quality_calibration_report` runs this fold-only matrix
without repository or model side effects. Its current baseline is 26 cases
(3 positive, 23 targeted negative), with reviewer overflow treated as a
blocking schema error rather than silently truncated. Cross-platform CI runs
the same matrix so a platform-specific false green or false red blocks release.

## Normalized command reports

A repository-declared exact command may attach one bounded report artifact.
The command still owns execution truth; the report adapter adds mechanical
evidence to the same completion verdict and cannot override a failed command.
Supported formats are `sarif`, `junit_xml`, `coverage_json`,
`benchmark_json`, and `ai_reviewer_findings`.

```json
{
  "id": "python-coverage",
  "kind": "coverage",
  "command": ["{python}", "-m", "pytest", "--cov", "--cov-report=json"],
  "report": {
    "format": "coverage_json",
    "path": "coverage.json",
    "min_percent": 80
  }
}
```

Report paths are exact repository-relative paths: parent traversal, absolute
paths, globs, symlinks, missing files, malformed content and artifacts over
8 MiB never silently pass. A configured missing report is `not_available`; a
malformed or below-threshold report is blocking. Coverage percentages are
imported evidence, not a claim of changed-line coverage or test adequacy by
themselves.

## Repository quality-check configuration

A repository declares its own mechanical quality checks in
`.aiworkhub/quality.json` (`CONFIG_RELATIVE_PATH` in
`src/aiworkhub/quality_evidence.py`). The file is non-executable data: it is
loaded by `load_repo_config` and fails closed, so invalid JSON, a non-object
root, a non-array `checks`, a non-regular path or any invalid entry is reported
as a malformed config rather than ignored. A missing file means "no quality
checks declared" (`quality_config_missing`), never a pass.

The root is a JSON object with a `checks` array. Each entry is an object:

| Key | Required | Meaning |
| --- | --- | --- |
| `id` | yes | Non-empty string naming the check. |
| `kind` | yes | One of `build`, `test`, `lint`, `typecheck`, `static_analysis`, `security`, `dependency`, `secret_scan`, `coverage`, `benchmark`, `memory_safety`, `robustness`. |
| `command` | yes | Non-empty array of strings, an argv executed with `shell=False`. |
| `paths` | no | Bounded non-empty array of repository-relative path patterns that scope the check to changed paths; a `!` prefix negates, at least one pattern must be non-negated, and absolute or `..` patterns are refused. |
| `minimum_risk` | no | Lowest risk tier (`low`, `medium`, `high`, `critical`) at which the check is required. |
| `report` | no | One bounded report artifact, see "Normalized command reports" above. |
| `timeout_seconds` | no | Integer deadline for this check, 1 to 3600 seconds; the default is 300 s. |

The top level may also carry `explicit_human_approval_required` (boolean) to
require an owner-authenticated approval for high-risk work.

Minimal valid example:

```json
{
  "checks": [
    {
      "id": "unit-tests",
      "kind": "test",
      "command": ["python", "-m", "pytest", "-q"]
    }
  ]
}
```

Per-check timeout: every check runs under a 300 s deadline unless the entry
sets `timeout_seconds`, an integer from 1 to 3600 (a non-integer, boolean or
out-of-range value makes the whole config malformed). A check that hits its
deadline is `failed` and typed: `timed_out` is `true`, `failure_class` is
`timeout`, `error` is `timeout after <s>s (limit <n>s)`, and the first line of
`summary` is that same timeout line, so truncation can never cut it away.

```json
{
  "checks": [
    {
      "id": "slow-integration",
      "kind": "test",
      "command": ["python", "-m", "pytest", "-q", "tests/integration"],
      "timeout_seconds": 900
    }
  ]
}
```

Bootstrap discovery: `aiworkhub_manager_bootstrap` replies with a
`repository_rules` block whose `quality_checks` entry comes from
`repo_config_status`. It reports `config_present`, `declared_check_count` and a
`status`: `configured` when at least one check is declared, `unverified` when
the file is missing (`quality_config_missing`) or declares no checks
(`quality_checks_empty`), and `invalid` when the file is malformed. The block
carries a `hint` unless both valid development rules and at least one quality
check are declared. The hint names only what is missing: when valid development
rules exist but no quality checks do, it states the rule count and points at
this page; when neither is declared it keeps the generic text.

## Fitted versus held-out data provenance

An experiment run JSON says what every fitted component read
(`fit_provenance`, every row is FIT) and what was held out (`held_out`, role
`CALIB` or `TEST`). The built-in check `builtin:fit_provenance:<path>`
(`src/aiworkhub/fit_provenance_gate.py`) runs for every changed run JSON:

```json
{
  "fit_provenance": [{"component": "scaler", "source": "data/x.csv", "ranges": [[0, 8000]], "c": 64, "v": 10}],
  "held_out": [{"role": "TEST", "source": "data/x.csv", "ranges": [[8100, 9000]], "c": 64, "v": 10}]
}
```

A range is half-open `[start, end)` in the source's own units; `c` is the
context read before a sample and `v` the value span read after it. The check
compares TOUCH SPANS `[start - c, end + v)` per normalized `source`, never the
bare ranges, and refuses FIT/CALIB, FIT/TEST and CALIB/TEST overlap; spans that
only meet end-to-start are disjoint. The example is disjoint: `[-64, 8010)`
ends before `[8036, 9010)` starts. The verdict is `disjoint` (passed), `overlap`
(failed, `fit_provenance_overlap`, naming both rows, the source and the
interval) or `unproven` (failed, `fit_provenance_unproven`): any missing,
empty, non-finite, boolean or negative field, an unknown role, `start >= end`,
an absent list, invalid JSON or a file over the size limit. A run that states
top-level `"held_out_verdict": "unproven"` turns an unproven verdict into a
skipped row that says so; it can never waive an overlap. A changed `*.json` is
a run when it carries `fit_provenance` or a `held_out` list of objects; the
optional `run_json_paths` array in `quality.json` (read from the policy
repository) adds globs whose changed files are always checked, unproven when
they carry neither key. A malformed `run_json_paths` is a config error.

## Development rules manifest

A repository declares the rules workers and reviewers receive in
`.aiworkhub/config/development_rules.json`. Like `quality.json` it is
non-executable data and fails closed: unknown keys, wrong types and malformed
identifiers are refused with a typed reason rather than ignored. The manager
reads it, and an absent-manifest example, through `aiworkhub_manager_development_rules`
(`src/aiworkhub/development_rules.py` owns the parser).

The root is a JSON object: `schema` (`aiworkhub.development_rules_manifest`),
`schema_version` (`1.0.0`), `languages` (identifiers that `applicability.languages`
may reference) and `rules` (array). Minimal valid example:

```json
{
  "schema": "aiworkhub.development_rules_manifest",
  "schema_version": "1.0.0",
  "languages": ["python"],
  "rules": [
    {
      "id": "example_rule",
      "kind": "coding_convention",
      "payload": {"guideline_ids": ["example_guideline"], "severity": "error"}
    }
  ]
}
```

Each entry of `rules` is an object with these keys:

| Key | Required | Meaning |
| --- | --- | --- |
| `id` | yes | Identifier of the rule, unique in the manifest. |
| `topic` | no | Identifier grouping the rule; defaults to `id`. |
| `kind` | yes | One of the rule kinds below; it selects the `payload` shape. |
| `applicability` | no | Object with optional `languages` (declared language identifiers), `paths` (path selectors), `tasks` (identifiers) and `risk_levels` (`low`, `medium`, `high`, `critical`). |
| `allow` | no | Array of identifiers the rule allows. |
| `forbid` | no | Array of identifiers the rule forbids; an identifier may not be in both `allow` and `forbid`. |
| `payload` | yes | Object with exactly the fields of the rule's kind; every field listed is required and no other key is accepted. |

Identifiers (`id`, `topic`, every entry of `allow`, `forbid`, `tasks` and every
`*_id`/`*_ids` payload field) match the pattern `^[a-z][a-z0-9]*(_[a-z0-9]+)*$`
(lowercase words joined by single underscores, starting with a letter) and are
at most 64 characters long. A refusal names the field path, the pattern and the
limit, for example `rules[0].id: malformed identifier ... (pattern ..., max 64 chars)`,
with reason code `malformed_identifier`. Identifier arrays hold no duplicates.

### Rule kinds

#### `coding_convention`

- `guideline_ids`: non-empty array of identifiers.
- `severity`: `warning` or `error`.

#### `forbidden_pattern`

- `severity`: `warning` or `error`.
- `rationale_id`: identifier.

#### `performance`

- `max_allocations_per_iteration`: integer from 0 to 1000000.
- `max_time_complexity`: one of `o_1`, `o_log_n`, `o_n`, `o_n_log_n`, `o_n2`, `o_n3`.
- `max_space_complexity`: one of the same complexity values.
- `min_concurrency_headroom_fraction`: number greater than 0 and at most 1.
- `measurement_required`: boolean.
- `measurement_evidence_id`: identifier.

#### `ownership_lifetime`

- `requires_raii`: boolean.
- `requires_context_manager`: boolean.
- `requires_explicit_cleanup`: boolean.
- `forbidden_raw_ownership_patterns`: array of identifiers, which may be empty.

#### `concurrency`

- `model`: `threads_io_bound`, `processes_cpu_bound` or `sequential`.
- `min_headroom_fraction`: number greater than 0 and at most 1.

#### `evidence`

- `required_evidence_types`: non-empty array of identifiers.
- `min_count`: integer from 1 to 1000.

## What we adopt from kimi-atlas

The useful transferable mechanisms are its falsifiable named lenses, pure
deterministic final gate, isolated adversarial critics, negative-gate fixture
matrix, combined-tree differential, bounded refinement and explicit honest
limits. AIWorkHub adapts these ideas to its repository-native multi-provider
authority model; it does not copy Kimi-specific skills, prompts or runtime
state machinery.

Sources:

- [kimi-atlas quality overview](https://github.com/null0xxx/kimi-atlas#how-atlas-guarantees-quality)
- [kimi-atlas six-lens rubric](https://github.com/null0xxx/kimi-atlas/blob/main/references/rubric.md)
- [kimi-atlas developing gate](https://github.com/null0xxx/kimi-atlas#developing)

## Honest limits

No gate proves semantic correctness in the general case. Tests can omit an
interaction, static analysis can miss a novel vulnerability, and model critics
can share blind spots. AIWorkHub therefore reports exactly which layers ran,
which were unavailable, and what remains judgment-based. A green verdict means
the declared and observed evidence passed; it is never described as a proof of
all possible behavior.
