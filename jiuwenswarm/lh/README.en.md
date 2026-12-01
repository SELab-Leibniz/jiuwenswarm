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
When a mandatory public review is closed, the same event adds a
`public_review` block that has fixed baseline keys (schema, phase, stop class,
original 1-based ordinal, completed/required counts and supplement counters)
and may carry optional diagnostics. No criterion ID is projected. If the
review was not closed, the same `lh.finished` event omits `public_review` but
may still report `runtime_error_category`.

`lh.finished` may also carry three optional diagnostics with closed values,
each omitted when it does not apply. At the top level, `runtime_error_category`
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
