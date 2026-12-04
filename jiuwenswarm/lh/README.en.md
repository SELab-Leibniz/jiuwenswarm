# Native JiuwenSwarm long-horizon suite

This package embeds the shared controller from
[`long-horizon-controller@193a464`](https://github.com/SELab-Leibniz/long-horizon-controller/tree/193a46487966b6a1c0ef52f86c7b24dca2d7bbe9).
`SOURCE.json` records the full revision, file hashes and integration adaptations.
The native bridge remains in `jiuwenswarm.long_horizon`.

```bash
jiuwenswarm --lh "Fix issue #123" --cwd /path/to/repo
jiuwenswarm-process --lh --task task.md --cwd /path/to/repo --verify "pytest -q"
jiuwenswarm-process --run-json /path/to/run.json --lh
python -m jiuwenswarm.lh --task task.md --workdir /path/to/repo --output /tmp/lh-output
```

Both ordinary CLI entrypoints retain their existing behavior without `--lh`.
The run-JSON adapter works in a private workspace and applies the published
candidate patch back to the caller's workspace. Its stdout remains JSONL,
including `lh.enabled`, `lh.finished` and the terminal `result` record.
For a Core-accepted candidate, publication requires the caller workspace to match
S0 or the candidate before applying. It then checks the Git-visible file bytes,
executable bits and symlink targets against the candidate tree and records it in
the `lh.finished` payload as `verified_workspace_tree`. A caller already at that
tree needs no second patch. Partial exports retain a null verified tree.
A submodule checkout is compared as the files the private copy recorded for it;
the gitlink in the caller's index is not itself a difference.
A file that Git converts on checkout, such as one that `.gitattributes` checks
out with `eol=crlf`, is also accepted when its bytes are exactly what Git checks
the blob out as. Any other change to it, including one of line endings alone,
remains a difference.

### Host deadline and run-JSON budget

The run JSON `timeout_seconds` is the controller/model clock: without an
explicit `--budget-seconds` it sets the model budget and the accepted
publication deadline, but by itself it is not a hard ceiling, so a sealed
partial export may still be applied after a late controller return. The
run-json-only `--host-timeout-seconds` and the optional absolute
`JIUWENSWARM_HOST_DEADLINE_UNIX` are the hard ceilings. All are measured from
the one-shot entry; when a host ceiling is active, an earlier JSON timeout also
becomes an authoritative hard ceiling for both accepted and partial work, and
the hard deadline is the earliest active limit. It does not move with
`--budget-started-at-unix`, and arena/resource setup time counts against it.

A host without an absolute timer should pass its relative budget as an extra
CLI string, for example when its wall-clock allowance is 10200 seconds:

```bash
jiuwenswarm-process --run-json /tmp/run.json --lh --host-timeout-seconds 10200
```

A host that owns the real wall clock may instead provide the absolute epoch:

```bash
JIUWENSWARM_HOST_DEADLINE_UNIX=1767225600 \
  jiuwenswarm-process --run-json /tmp/run.json --lh
```

The controller/model budget is separate. It is the explicit
`--budget-seconds`, otherwise the run-JSON `timeout_seconds` when that is the
only supplied duration (including values longer than benchmark's implicit
default), otherwise the established workflow default. Without a host, the JSON
timeout only bounds the controller and the accepted-publication clock; it is
not a hard bound, and an explicit CLI model budget still takes priority. When a
host ceiling is active, an earlier JSON timeout is authoritative for both
accepted and partial work. The real limits still constrain each other: a
CLI/model budget may be stricter than the hard ceiling but never extends it,
and a JSON/host hard ceiling is not relaxed by a longer CLI budget. When an
explicit host ceiling is present, the controller stops one bounded
`finish_grace_seconds(hard_duration)` before the hard deadline so the export
still has real time; an explicitly shorter model budget that already ends
before that reserved cutoff is left unchanged. Without an explicit host
ceiling, the unhosted JSON-only and default budgets keep their prior exact
values. The flag is accepted only on the run-JSON entry, not on direct `--lh`.

With `--deadline-only-turns`, an explicit `--turn-timeout` must equal the
original untrimmed task duration (the explicit `--budget-seconds`, otherwise
the JSON-only `timeout_seconds`). Only when it matches and a host tightens the
effective budget does the entry synchronize the turn timeout to that tightened
model budget; a mismatch returns `INVALID_ARGUMENTS` before the arena is
created, and an omitted turn timeout keeps its prior derivation.

Invalid, non-finite, non-representable or already expired values produce an
`INVALID_ARGUMENTS` result before the arena is prepared. An explicitly present
but empty `JIUWENSWARM_HOST_DEADLINE_UNIX` is invalid (fail closed) rather than
"unset"; invalid or out-of-range host data is never replaced by another budget
source. A millisecond epoch is rejected as outside the standard representable
range. Expiry is checked again after arena/resource setup and before the
controller starts.

Only an explicit host ceiling adds clock fields. `lh.enabled` and
`lh.finished` then report the concrete effective controller `budget_seconds`,
`budget_source`, the model cutoff `deadline_unix`, the earliest
`hard_deadline_unix` and its source, the explicit `host_deadline_unix`, and
`publish_reserve_seconds`. When the controller cutoff is the host reserve in
`min(model, hard - reserve)`, publication receives the full end-to-end hard
window for both accepted and partial work; only a genuinely earlier explicit
model cutoff is retained, and an accepted clock is never extended. Partial
publication is bounded only by an explicit hard deadline (a host, or an earlier
JSON timeout while a host is active). Without a host ceiling the machine
records keep their prior shape and an explicit CLI budget takes priority; the
run-JSON timeout remains the controller budget and accepted-publication clock,
and a late sealed partial export may still be applied.

Deadline checks are cooperative: publication samples the clock around each Git
or file operation and does not preempt an operation already blocked in the
kernel. Once such an operation returns, a result that is past the applicable
deadline is rejected, so it cannot complete publication or acceptance; an
apply that already started may leave only partial bytes. Publication evidence
is recorded only after successful verification, and a failed, timed-out or
cancelled verification omits it.

After the publication helper has actually verified the caller workspace,
`lh.finished` may add a `publication` diagnostic block: `selected_tree` is the
verified selected tree and `has_task_changes` says whether it differs from S0.
The block appears only after successful verification and is never inferred from
`applied_files`, which can be empty for an idempotent candidate that is already
present. Partial candidates keep a null `verified_workspace_tree` and are not
marked accepted; a failed, timed-out or cancelled verification omits the block.

When the controller ends with an internal failure and the only sealed candidate
it can export is the unchanged S0, there is nothing to deliver:
`outcome.candidate_available` is false, publication is not attempted and
`publication` is omitted, the exit code stays 3, and `export_status` in
`selection.json` is `exported_without_task_changes`. A sealed candidate that
differs from S0 is still published on a failed stop, and stops that are not
failures are unchanged.

When a mandatory public review is closed, the same event adds a
`public_review` block that has fixed baseline keys (schema, phase, stop class,
original 1-based ordinal, completed/required counts and supplement counters)
and may carry optional diagnostics. No criterion ID is projected. If the
review was not closed, the same `lh.finished` event omits `public_review` but
may still report `runtime_error_category`.

`lh.finished` may also carry three other optional diagnostics with closed
values, each omitted when it does not apply. At the top level, `runtime_error_category`
appears only when `internal_failure` is true and the first caught exception
still determines the final `runtime_error`. Its six fixed labels are
`pact_state`, `pact_contract`, `timeout`, `os_error`, `subprocess` and
`unknown`. `public_review.cause` gives the reason for the selected review
failure. `public_review.supplement_decision` records the supplement decision
for the selected original criterion and its generation or review phase, and is
omitted when no criterion and phase are uniquely selected, even if aggregate
`supplement_attempts` is nonzero. `supplement_attempts` and
`supplement_new_files` total all participating lanes. These three optional
diagnostics disclose only fixed labels, with no raw errors, exception text,
model text, addresses or paths.

Before a candidate is saved, the controller admits the save against the memory
headroom of the task container's cgroup. When that admission is refused for
memory pressure, nothing has been captured for the save yet and the controller
still holds the role worktree exclusively. It waits for at most 10 seconds, and
never beyond the remaining model window, reading only the cgroup files and
starting no process. The wait also ends where the normal finish reserve of the
original budget (the default of `--finish-reserve-seconds`) begins before the
hard deadline, even when a smaller reserve was chosen: a refusal still has to
be torn down and reported before the hard deadline. Once the same budget is
below the same threshold again, the original admission runs one more time.
Memory being back is not permission to save. After the sample that ends the
wait, and again after the admission has run once more, the controller re-reads
the stop request, the deadlines and the ownership of the operation, and hands
the candidate to Core only if all of them still allow it. That last check is
the boundary: a stop request that arrives after it meets a save already in
progress, as it does for a save that never waited. Cancellation, a closed
model window, a sample that cannot be assessed, a changed limit, or pressure
that lasts to the limit still end the run with `memory_pressure`, as before.
The role is not called again and the candidate is never saved twice. If the
Work's operation marker passed to another owner while the save waited, the
refusal releases its own handle and leaves that marker untouched.

The default `suite` workflow freezes S0, runs P0, investigates the original
requirements on S0, constructs a Goal Contract and Initial Plan, runs P1, and
enters PACT's review, repair, acceptance and delivery loop. The `benchmark`
workflow remains available as an explicit alternative.

The suite supports Work-bound planning checkpoints, parallel independent
criterion review, isolated executable reviewers, check-method diagnosis,
time-based review admission, candidate archives and finishing reserves. Early
acceptance can trigger a bounded full-requirement audit. Public reference tools
can be compared at several checkpoints, with candidate differences and reference
availability recorded separately. Native transport keeps bounded in-memory
events and complete safe event records, and isolates read-only stage state,
logs and caches from the frozen source view.

Native public verification may make one targeted evidence supplement per
criterion phase. It can read only public files already discovered by a
successful grep in that same phase, still present in the frozen snapshot and
not yet read. It reuses the existing investigation session, tool-free synthesis
session, original deadline and admission; only the new evidence delta is
appended to the existing tool-free synthesis session. Consumption is recorded
before the call in the stable Work session namespace, so a fresh native attempt
UUID cannot replay the same immutable criterion phase. A wrong binding or unsafe
store fails closed. Ordinary JSON/schema/coverage repairs do not trigger it, and
unknown exceptions are not retried.

On a hosted run-JSON legacy suite using the implicit default clarification ratio,
native mandatory public review may continue past the clarification soft deadline
on the same in-flight task only when a new validated, public-source-bound
criterion checkpoint makes the completed set a strict superset under the same
frozen binding. Each productive window grants at most one further slice. The
absolute ceiling remains the earliest of the original clarification
purpose/window bound, the original cutoff, the finish reserve, downstream check
and publication time, and the original half-budget anchor; controller stage
deadlines never move. An explicit `--clarification-budget-ratio` opts out and
keeps the original soft bound.

Chrys/ACP backends, external SDK drivers, benchmark launchers, C7 and public-CA
overlays remain in the controller repository. The embedded package includes the
archive, check-receipt and delivery helpers used by the shared controller.

Resume a saved native suite Work with `--work-id` and `--expected-revision`.
If the current candidate has a qualifying failure from a public check, the
controller supplies its case, checkpoint and replay method to the next Worker,
Planner and independent Reviewer as applicable. The recorded Goal Contract and
criterion IDs remain authoritative. A fresh Work starts with its own evidence.

The shared recovery code also supports a caller that has confirmed the previous
executor stopped and rotated the native session. It verifies the sealed P0 and
the interrupted P1 operation before retrying under the original deadline and persisted stall count.
Only the upstream external driver owns persistent session rotation. Ordinary
native resumption reports an interrupted, unsealed P1 for inspection.

### Hosted pnpm dependency materialization

The approved native hosted suite (`--run-json` with a real host ceiling and
`--workflow suite`) keeps offline pnpm tools available to P0 and P1 without
letting ignored dependency trees enter Core. Before Core starts, the disposable
arena is scanned for every outer `node_modules` directory without following
symlinks. The set is accepted only when each root has a tracked package
manifest, is a declared importer in the tracked root `pnpm-lock.yaml`, matches
the installed pnpm lock and metadata, and is ignored by the repository rules;
otherwise the whole set is rejected and no writer receives tools. The accepted
roots are moved into controller-private storage, then copied privately into one
writer checkout for the duration of that P0/P1 call and removed before Core
captures the candidate. Skipped capture preserves the caller's tracked files;
only the role-local dependency copies are optional, and the caller's original
checkout is never changed.

Package-manager and environment configuration (for example `.npmrc` and `.env`
files) is excluded by name and is never read, hashed or copied. No network
access, package installation, lifecycle script or private credential is used.
`--no-dependency-materialization` disables the whole feature for the hosted
suite, including capture and the per-stage report. `benchmark`, unhosted
run-json and ordinary direct `--lh` runs are unchanged.

## Configuration

- Suite defaults to 48 hours and benchmark to one hour. Both run without a default lifetime Worker or role-call limit.
- `--max-stalled-turns N` (also spelled `--max-turns N`) stops new Workers after N consecutive ineffective rounds.
  A previously failing public check passing or an independent review narrowing the outstanding gaps resets the streak and reopens review.
  Repeated observations and process restarts preserve the same streak. The Work ledger retains lifetime usage.
- The explicit `--max-role-calls` spending cap and the original deadline still apply across resumes.
- `--finish-reserve-seconds` and `--cutoff-at-unix` configure the finishing boundary.
- `--review-diagnosis-limit` and `--review-acceptance-limit` set review fuses.
- `--clarification-max-rounds` counts consecutive unattended rounds with unresolved questions. A smaller outstanding set or a verified fix resets this count. The original clarification time share still applies.
- `--early-audit-max-rounds` counts consecutive ineffective coverage repairs after early acceptance. Progress reopens repairs. A replacement must pass the public checks and receive fresh acceptance.
- `--allow-user-interaction` preserves waiting for human answers; unattended runs
  use the suite's unresolved-question policy.
- `--reviewer-uid` and `--reviewer-gid` select a dedicated reviewer identity for
  Linux root execution.
- `--no-dependency-materialization` opts the hosted native suite out of the
  offline pnpm capture and per-role materialization described above; it does not
  change benchmark, unhosted or direct `--lh` runs.

MemGraph remains disabled by default. Controller retrieval requires both
`--memgraph-command` and `--memgraph-receipt`. Native MCP retrieval requires
`JIUWENSWARM_MEMGRAPH_ENABLED=1`, `MEMGRAPH_HTTP_URL`,
`MEMGRAPH_EXPECTED_RECEIPT_SHA256`, `MEMGRAPH_EXPECTED_CORPUS`, and
`MEMGRAPH_CALL_AUDIT_PATH`. The native transport retry rail and opt-in public-test
write guard are retained.

## Install from the PR

Use Python 3.11–3.13 in this checkout. Both the default `suite` and the original-task `benchmark` use the [PACT Core WorkRuntime source](../pact_core/) included in WorkSwarm. Snapshot filtering requires `pathspec`, which is now a default runtime dependency. No extra is needed; the `lh` extra remains as a compatibility alias. See the [runtime dependency audit](DEPENDENCIES.md) for scope and conditional integrations.

```bash
uv sync --frozen --no-dev --no-editable
uv run --no-sync jiuwenswarm-process --lh --help
uv run --no-sync python -I -m jiuwenswarm.lh.initialization_smoke --check-native-imports
```

The initialization smoke creates a temporary Git repository with a nonempty `.gitignore`. It exercises the real controller, WorkRuntime and native snapshot implementation through S0, then stops before P0 and forbids model worker execution. It needs no pytest or development dependencies. Pass `--output /path/to/fresh-directory` to retain its report and `selection.json`. This checks initialization, not model execution, a complete workflow or an external benchmark.

`--check-native-imports` also runs native preflight in an isolated subprocess using the complete packaged config. It prepares a separate data directory following Beacon seed rules and calls the real `JiuwenWorker.run()` for writable, read-only and tool-free roles, checking configuration isolation and request schema validation. A hard stop at the native startup boundary prevents model processes from launching; environment-variable selectors retain their names. It also checks native logging/state bootstrap and Process CLI runtime imports. Network access is blocked, and config snapshots, requests and JSON diagnostics are retained. Any failure or timeout fails the whole smoke.

CI uses a clean Linux/Python 3.11 environment with the default production installation above. It runs the smoke outside the checkout in a network-disabled container, so development dependencies and source imports cannot hide packaging omissions.

The default config stores an environment variable name in `browser.decision.api_key_env`. Use `OPENROUTER_API_KEY` for OpenRouter, `TYPESAFE_API_KEY` for TypeSafe, or `API_KEY` when sharing the main model's key. Supply the credential through the runtime environment.

For offline deployments that manage dependencies manually with `--no-deps`, this command installs the bundled `pathspec` and verifies its SHA-256 digest. A normal default installation does not need this additional step.

```bash
python -m pip install -r jiuwenswarm/lh/requirements.txt
```

## Install from a single WorkSwarm wheel

The WorkSwarm wheel and source distribution produced by `uv build` include the Python modules, role profiles and dashboard assets for WorkRuntime. To install offline in an environment with the JiuwenSwarm base dependencies, run these commands in the wheel's directory. The extraction step gives pip access to the bundled `pathspec` dependency.

```bash
python -m zipfile -e workswarm-0.2.5b1-py3-none-any.whl unpacked
python -m pip install -r unpacked/jiuwenswarm/lh/requirements.txt
python -m pip install --no-index --no-deps --force-reinstall ./workswarm-0.2.5b1-py3-none-any.whl
jiuwenswarm-process --lh --help
```

To migrate from `python -m jiuwenswarm.long_horizon`, start a new Work with `jiuwenswarm-process --lh --workflow suite --task task.md --cwd /path/to/repo`. Select `--workflow benchmark` for the original-task workflow. [Core version, origin and per-file hashes](SOURCE.json)

## Unchanged-draft retry (opt-in)

`--retry-unchanged-draft` is off by default and applies only to the `Code`
profile. When enabled, a completed and sealed first P0 whose candidate tree is
exactly the frozen S0 tree may receive one extra pre-clarification draft,
provided no public check has passed or been selected and clarification, review,
acceptance or delivery has not started. The limit is one additional draft:
whether or not the second draft changes the tree, it does not trigger another
retry, and any entered clarification attempt (including partial, exhausted or
failed public evidence) blocks it.

The retry never buys a new window. It reuses the original absolute purpose
deadline recorded when the first P0 was admitted, covering setup, sealing and
the public check; it does not use the bounded phase's Worker-deadline fallback
after the original allotment elapsed. If that boundary has passed, or less than
`min(60, max(1, turn_timeout_seconds))` remains, the retry is skipped. The
original P0 receipt, snapshot and progress stay under the retry marker. If the
second draft was saved but not yet sealed, resume seals it and closes the marker
without replaying the external call. With the default off, frozen input bytes
are unchanged, including for old Works.
