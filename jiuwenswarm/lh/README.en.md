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
If a patch adds a file already present in the caller's checkout, publication
compares its contents, type and executable bit. An identical file can stay in
place. Symlinks are compared by target. Publication checks the remaining patch
with Git and compares the complete workspace with the selected tree before recording a receipt.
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

Both bounded and legacy P1 requests include reproducible public commands.
Methods prepared by public review include their check ID and target criteria.
P1 omits a method when Core has suspended it or its current command differs
from the one reviewed for that criterion. An ordinary caller-provided
`--verify` command is marked `supplied` and can appear even without generated
checks. A host-specific check is marked `host_only` and runs in Core. Bounded
P1 receives the public failure diagnostics with host transport addresses and
receipt pointers filtered out. Both
sources share a size limit. Multiline commands stay together and omitted entries
are counted. P1 can rerun public commands in a disposable checkout. A verification
result requires Core to run the check on the candidate.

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

In a mandatory public review, a criterion whose own review proves its public
evidence unavailable (a structured `unavailable` result and a stage receipt of
the same frozen snapshot) is parked alone; every other criterion keeps its
generation, review and checkpoint. When its supplement path is closed, the
parked record, with the original requirement and reason, is kept in this
Work's planning checkpoint, so a later invocation does not dispatch the same
input again; a changed input is dispatched again. A criterion whose own native
call fails to execute (its evidence directory lies in that criterion's own
native root, and it is no timeout, budget, configuration or protocol failure)
is parked alone too, without a durable record, so a later invocation asks it
again. A later such failure in the same review is parked as well only if
another original criterion has completed a new reviewed check since the
previous one; cache hits and the same failure asked again are not new progress.
Otherwise it is not local and ends the whole group at once, as a timeout, an
exhausted budget, a stop, an integrity or a storage failure still do. Every
original execution failure then takes part in selecting the terminal one, so
the outcome does not depend on which of them happened first. While any
criterion lacks a reviewed check the full contract stays incomplete, and once
the lanes have joined the review closes with the original failure.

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

### Hosted pnpm and npm dependency materialization

The approved native hosted suite (`--run-json` with a real host ceiling and
`--workflow suite`) keeps offline pnpm and npm tools available to P0, P1 and
the public checks without letting ignored dependency trees enter Core. Before
Core starts, the disposable arena is scanned for every outer `node_modules`
directory without following symlinks. A pnpm set is accepted only when each
root has a tracked package manifest, is a declared importer in the tracked root
`pnpm-lock.yaml`, matches the installed pnpm lock and metadata, and is ignored
by the repository rules. An npm project is accepted with exactly one root
`node_modules`: one tracked root `package-lock.json` or `npm-shrinkwrap.json`
(lock file version 2 or later), every package in npm's install record
`node_modules/.package-lock.json` locked by it at the same version (and the
same source and integrity, where both record them), no lock file or marker of
another package manager, and the root ignored by the repository rules.
Two more layouts are accepted, and for them the tracked lock alone decides the
expected tree. Rule B, an npm workspace whose lock installs anything below a
workspace package (`<P>/node_modules/...`), also keeps those roots: every lock
location, every dependency edge of every installed package (resolved in Node's
lookup order inside the lock, required versus optional, peers with their
`peerDependenciesMeta.optional`), every workspace link and every `.bin` link
must be what the disk holds -- a required edge's target installed at a version
that satisfies its declared range, the root and workspace declarations equal to
their lock source entries, disk / install record / lock agreeing by location,
nothing on disk the lock does not name, no stray file next to a package, and
each `.bin` entry linking exactly to the bin file of the one direct child
package that provides it, executable (a package's own bins are normalised as
npm does before they are compared with the lock: a string `bin` is named after
the package name without its scope, and without `bin` (or with one npm drops,
such as `{}` or `null`) every regular file below `directories.bin`, walked recursively as npm does, is a command; a link on
that directory's path or two files claiming one command is refused, a missing
directory has no command, and a side that cannot be normalised never agrees).
Rule D, a pnpm 10 isolated workspace
without a tracked root `package.json` (lockfile v9, `pnpm-workspace.yaml`
tracked), keeps a root `node_modules` that is a pure virtual store
(`.modules.yaml`, `.pnpm`, `.pnpm-workspace-state-v1.json` only) and every
importer root: importer links, store packages and their dependency links, the
private hoisted links `.modules.yaml` records and every `.bin` shim are derived
from the lock and pnpm 10's store naming and compared with the disk. Package
names are bound per incoming edge: an ordinary specifier needs the real name
the location holds, and only an explicit npm alias (`npm:<name>@<range>`)
binds another real name, checked by that name and range; the same name in
several fields of one source is one edge per field, each of which must hold;
a peer edge npm itself tolerates (no lock location, or outside its range) is
only recorded, while a lock location that is missing is still refused (Node
would go on to an ancestor's other version); the install record's version and
type must match the lock, every workspace needs its root link, and a
`node_modules` at any depth inside a package is a shadow; every `node_modules`
level with direct children is checked against the commands its providers
offer, a missing `.bin` directory included, and only an unbuilt workspace
package's command that nothing higher on npm's script PATH offers may lack its
entry; where several direct children offer one command, the link must name
exactly one of their files, its final file must really lie inside the chosen
provider, and never a deeper package's; links must also really resolve to
their expected targets; a dot-directory at a
`node_modules` level (a runner's cache: no package name starts with a dot) is
copied and guarded, while a dot-file is still a shadow. A store name pnpm
shortens with a hash, an npm alias the lock cannot derive, a range outside the
fixed grammar (exact, `^`, `~`, comparisons, intersections, `||`, `x`/`*`,
hyphen ranges; never a project's own `semver`; every branch of a union is
parsed first) and a pnpm 10 shim that exports an absolute `NODE_PATH`
(`pnpm_shim_absolute_node_path`: it names the caller's original tree, outside
the checkout and unguarded) are outside the supported range; a relative
`NODE_PATH` or an interpreter other than `node` is refused, and every problem
of a shim is recorded so that a safety finding comes first. In the layouts supported before, these resolution findings are only
recorded (`resolution_warnings`, where peer warnings of every layout go too),
and only the workspace links the lock declares carry the new link contract. Every path the copy will materialize must
be ignored by a tracked `.gitignore` (one batch `check-ignore --stdin -z -v -n`;
a negation decides "not ignored", and `info/exclude` or a user-level excludes
file is no legitimate source). Otherwise the whole set is rejected and no role
receives tools. The accepted
roots are moved into controller-private storage, then copied privately into one
writer checkout for the duration of that P0/P1 call and removed before Core
captures the candidate. Skipped capture preserves the caller's tracked files;
only the role-local dependency copies are optional, and the caller's original
checkout is never changed. The dependency manifest is written as compact JSON
and checked against its read bound (16 MiB) before it is sealed; a capture
beyond the bound is skipped and the roots go back into the arena, so a capture
never succeeds for a manifest no role can read. The manifest is made read-only
like every captured file; every chmod that fails is recorded in the capture
record's `seal` (`complete`, `failures`, `failure_count`) instead of being
ignored. Permission bits are not a hard boundary against a candidate that runs
arbitrary project code as the same user; the boundary is the process identity
and the file system. So the capture record also carries `manifest_sha256`, the
sha256 of the exact manifest bytes written (plus `basis: "tracked-lock"`, and a
closed `reason_code` on failure). The controller holds that digest in memory;
writer copies, the check wrapper of every verification (on its command line)
and the baseline observation all authenticate against the same value and never
trust a re-read of the file. The manifest (`long-horizon/dependency-manifest/v2`)
also carries the `expected` entries, the dependency `edges`, `bundled` packages
and `layout`, and records each identity file as `"<mode> <blob>"`, so a file
whose Git mode changed is a changed identity; a v1 manifest stays readable.

Every public verification makes a fresh disposable checkout of the candidate
commit, which carries none of the ignored dependencies. When the candidate's
tracked manifests, lock files and workspace files are, blob for blob, the ones
the dependencies were installed for, the check wrapper copies the private
dependencies into that checkout before the first check: each destination must
be free, below real directories and ignored by the candidate's own rules, and
every file is checked against the manifest's size and digest; a failure removes
each copied root and confirms it is gone. A candidate that changed a manifest or
lock file gets nothing, because the installed tools would not be the locked
ones. The wrapper reads the manifest once: the bytes are checked against the
controller's digest, then parsed, and the parsed object is what the copy and the
guard use; the manifest is never read again. Every derived check result carries
`dependency_handoff`: the existing `status` (`materialized` or `skipped`) and
reason are unchanged, and the new `state` names one of the states below. The
copied dependencies are ignored files: they never enter a candidate commit, and
they go when Core removes the checkout.

| `state` | Meaning | Later checks |
| --- | --- | --- |
| (no `dependency_handoff`) | nothing was captured for this run | run, without dependencies |
| `identity_changed` | the candidate changed a manifest or lock file | run, without dependencies |
| `occupied` | candidate content occupies a destination or its parent | run, without dependencies |
| `candidate_resolution_root` | a `node_modules` the candidate committed lies on the lookup path of a captured dependency edge (or the manifest has no complete edge set) | run, without dependencies |
| `unsealed` | the checkout is not a sealed checkout of the candidate | run, no hand-over |
| `copy_failed_clean` | nothing copied (destination not ignored by the candidate) or the copy failed and its removal was confirmed | run, without dependencies |
| `capture_invalid` | digest mismatch, manifest unreadable or malformed | **all refused** |
| `copy_failed_dirty` | the copy failed and its removal was not confirmed | **all refused** |
| `materialized_watched` | copied, every materialized path ignored by the candidate's tracked rules, every expected entry checked, guard in place | run, guarded |
| `materialized_unwatched` | copied, but the post-copy check failed or no guard could be set up | **all refused** |

After the copy, and before any command gets it, the wrapper asks the candidate's
rules about every materialized path on the real copied directories; a path that
is not ignored, or whose rule does not come from a tracked `.gitignore`, removes
the copy (`copy_failed_clean`, reason `not_ignored_by_candidate`, or
`copy_failed_dirty` when the removal is not confirmed). It then checks the copy
against the manifest's expected entries -- each install location's
`package.json`, each declared link's exact target, each `.bin` entry resolving to
its provider's executable file -- and the guard repeats that check after every
restore; the writer copy makes the same check.

The checkout's own outer `node_modules` (what the candidate committed) are
recorded after the checkout is sealed and before the copy. Each command's
changes to them, or to roots that appear later, are recorded on its result as
`outer_root_residue`; before the first derived check, between derived checks
and after the last command, the checkout is put back and every added entry that
Git does not track and ignores is removed, after which these roots must equal
their initial state (directories by inode and mode only; files by size, mode,
inode and times, so a same-length rewrite shows). Supplied commands keep
sharing the checkout among themselves. Any scan, removal, restore or
confirmation that fails enters one irreversible integrity-failure state: every
later command, supplied or derived, is refused with `dependency_integrity`. Each derived row with a
hand-over carries `acceptance_eligible` and a fixed `acceptance_reason`: only a
check started from a watched copy, that changed nothing an install put in place,
left the outer roots alone and whose own output names a test summary with at
least one executed test (Jest, Vitest, TAP / node:test, Mocha; only passed and
failed count, never skipped, todo or pending) is eligible evidence that
handed dependencies reached a real assertion.

"All refused" applies to the whole check collection of the observation: the
task owner's supplied commands share the checkout with the derived checks, so
they do not start either, and every row fails with `dependency_prerequisite`
(`dependency_integrity`, `value` `not run`).

After the copy the wrapper records the lstat identity of every copied entry
(changing content or metadata gives a file a new ctime, replacing an entry
gives it a new inode, adding or removing an entry gives its directory a new
mtime). When a derived check ends, and again before the next derived check
starts, every entry is compared and only directories whose times moved are
listed. What the check changed, removed or added is recorded on its result as
`dependency_residue`; changed and removed entries are copied again from the
private capture against the manifest's size and digest, and added entries (a
cache, for example) are removed. Restoring never follows a link and writes
nothing outside the dependency roots, so every derived check starts on the
captured dependencies and its verdict does not depend on the check order. The
task owner's own commands keep their shared sequence and are restored from
only before the first derived check. When the copy cannot be restored (for
example because the capture no longer matches its manifest), later derived
checks are not run: each fails with `dependency_prerequisite`
(`dependency_integrity`). A derived check that changed or removed what an
install put in place (a file inside the install location of a declared
package, or a `.bin` entry) and then failed carries the same mark. Other
entries under the dependency roots, such as the results cache a test runner
rewrites on every run, are recorded and restored the same way but do not
decide the check: the same assertion failure goes back to the author whether
that file was captured or not and whatever bytes the run wrote into it. A
check that changed its dependencies and then passed keeps its result, recorded
only by `dependency_residue`, for the review to judge the method.

When a derived check fails and its command names, directly or through the
package script it runs, an executable the project's dependencies provide (a
`node_modules/.bin` entry of the captured manifest, or a `bin` of a dependency
in the npm lock file) that no `node_modules/.bin` of the checkout provided when
the check started nor when it ended (a dangling link provides nothing), its
result carries `dependency_prerequisite` (`project_tool`), whether the shell
exited with 127 or a wrapper turned that into 1. The same holds when the command
names a file by its path inside the install location of a package the project
declares (a location in the npm lock file, a dependency of the root
`package.json`, or a package of the captured manifest), for example
`node node_modules/<package>/bin/cli.js`, and that file was missing when the
check started and when it ended, where the candidate's ignore rules keep it out
of the candidate's commits. The same file written under a directory the shell
supplies (`"$PWD/node_modules/..."`, `"$(pwd)/..."`, `"$dir/..."`) is decided by
what the failed run printed, not by how the directory was spelled: when its
output names the checkout's own copy of the file as an absolute path, the run
looked for the program where it is missing, and the result carries the same
witness. When the output names a copy that exists (a stack frame of a tool that
ran from elsewhere), nothing is recorded. When it names neither (the check
discarded its output, for example, or the only copy it names is elsewhere and not
there either), the witness carries `"launch": "unconfirmed"`: whether the tool
started is undecided, so the failure is no evidence about the candidate either.
A failure with
`project_tool` or `dependency_integrity` belongs to the environment: the
feedback stage after an incomplete review, the P1 routing after a complete
review (`method_routing.method_diagnosis`) and the regression record handed to
later Workers (`regression_handoff`) decide it with the same function
(`method_routing.recorded_environment`, which accepts only a failed row with an
integer exit code and a well-formed mark; each of them still checks that the
row belongs to the current candidate and the registered definition), and none
of them hands it to the author as a candidate defect. The P1 routing treats it as a
failed method prerequisite: the review may correct the method and the same
candidate is verified again; when only such failures remain, the run stops
with `public_check_method_unresolved`. A check that put the tool in place
itself, and an executable the project's own root package has to provide, are
not covered and stay candidate defects, as do an assertion failure of an
installed tool that ran the candidate, source the candidate failed to
deliver, a file of an undeclared package, a dependency location the project
tracks, and a path that resolves through an installed link into the project's
own files. A tool that does run from a copy outside the checkout, reached
through a directory the shell supplies, and prints no path of its own while the
checkout lacks the package, is left undecided rather than reported as the
candidate's failure.

Package-manager and environment configuration (for example `.npmrc` and `.env`
files) is excluded by name and is never read, hashed or copied. No network
access, package installation, lifecycle script or private credential is used.
`--no-dependency-materialization` disables the whole feature for the hosted
suite, including capture and the per-stage report. `benchmark`, unhosted
run-json and ordinary direct `--lh` runs are unchanged.

`lh.finished` carries a closed `dependency_capture` block: `preflight_status`,
`preflight_reason_code`, `capture_status`, `basis`, `layout`, `roots_count` and
`reason_code`. Every case has a `capture_status`: `disabled` when the run never
captures, `not_applicable` without a host ceiling, `empty` without any
`node_modules`, otherwise the capture's own `ready`, `skipped` or `rejected`.
No path, reason text or Git output is included.

### Dependency preflight and routing to an ordinary run

`--run-json … --lh` has one outer entry. It records one start time, parses the
run JSON once (fixing the request ID, the input's own when it has one, before
any record is written), builds the one budget, and owns stdout, the signal
handlers, logging and the single terminal `result`. The preflight then
dispatches to LH or to the ordinary one-shot run; both use the same writer and
the same budget.

The preflight returns a decision object `{status, reason_code, layout}`;
routing reads only this table:

| `status` | Examples | Routes |
| --- | --- | --- |
| `supported` | root pnpm, root npm with a tracked lock, rule B (npm workspace roots), rule D (pnpm without a root manifest) | no, runs LH |
| `unsupported_layout` | `npm_untracked_lock`, `foreign_lock`, `npm_multi_root_independent`, `pnpm_no_root_manifest` (rule D outside the supported pnpm range), `range_unsupported`, `npm_alias_unsupported`, `package_manager_mismatch`, `npm_lock_v1` | **yes** |
| `unsafe` | only `install_drift`, `nested_install_record`, `root_not_ignored` | **yes** |
| `unsafe` | anything else (ambiguous markers, tracked files under a root, a root that is a link, ...) | no; the capture rejects and LH records it |
| `resource` | any bound | no |
| `inspection_failed` | Git or read failure, deadline, `worktree_diverges` | no |
| `invalid_arguments` | the controller's option contract fails | no; LH reports the error |
| `not_applicable` | no `node_modules`, not a suite, opted out, unsupported platform, no host ceiling, stdin, `--control-profile bounded`, explicit `--work-id`, any explicit `--verify`, `JIUWENSWARM_LH_ROUTING=off` | no |

All checks run before the findings are summarised by a fixed priority:
`not_applicable` > argument validation > `inspection_failed` > `resource` >
non-routing `unsafe` > routing `unsafe` (`install_drift` >
`nested_install_record` > `root_not_ignored`) > `unsupported_layout` >
`supported`. `install_drift` and `nested_install_record` are judged only in
the npm workspace domain. Where a layout has a routing finding (an install
difference, or a layout limit such as `pnpm_shim_absolute_node_path`), the
`.bin`, shadow and link findings derived from the install are judged with it,
while safety checks outside the plan, bounds and read failures keep their own
rank. A fixture `node_modules` inside a package's published test directory (`test`,
`tests`, `__tests__`, `spec`, `fixtures`, ...), with no lock location below it,
itself and its scopes real directories, no package name the lock knows inside
it (file forms such as `runner.js`, pnpm snapshot aliases and a locked package
named like a Node built-in included), no entry (wildcard exports, links and a subdirectory's own
`package.json` included) reaching that directory and no relative path to it in
the package's other sources, is only a warning,
`nested_fixture_node_modules` (a `node_modules` link inside a package counts
even when it leads nowhere yet, a linked subdirectory manifest makes it no
fixture, and every deeper `node_modules` inside a fixture meets the same
conditions); handed workspace command files are checked by provider, real location
and content at every boundary and before every derived start, and the
`node_modules` between a command and its package count among the candidate roots
checked before the hand-over (command paths resolved as they will be once the
copy is placed: the copy's components from the manifest, the rest from the
candidate's checkout; a path follows at most 40 links, and past that, or where
Node and the system resolve it to different files, any candidate root blocks
the hand-over); a workspace declaration error the lock and the
tracked manifests decide alone is `workspace_declaration_mismatch`, never
folded; a pnpm package's own bins may sit in
its own `node_modules/.bin`. Independent npm subprojects (beside, at most, a root npm
lock that names none of them) get only the common safety checks. The capture
gives the same set of findings the same reason, by the same priority.

Before the layout is inspected, the controller's full `BenchmarkArguments` /
`BenchConfig` contract runs on a copy of the options (no directory created, no
task file written). The preflight reads the caller's HEAD while LH starts from
an S0 built from a copy of the workspace, so a decision that could route must
also prove the two agree, or it becomes `inspection_failed`
(`worktree_diverges`): the workspace is the repository root; in one listing of
every Git configuration record `core.autocrlf` is only ever `false` and there
is no `core.eol`, `core.attributesFile`, `attr.tree`, `init.templateDir`,
`include.*` or `includeIf.*`, and the user-level attributes file and the
repository's `info/attributes` have no rules; manifests, lock files,
`.gitignore` and `.gitattributes` are the same on disk (blob without clean
filters), in the index and in HEAD; no index entry lies below a dependency
root; untracked manifests and lock files and every file below a dependency
root are ignored; under the excludes file a fresh repository inherits (system
and global scopes only, else the XDG default) no tracked relevant file is
ignored unless the caller force-adds it; every link inside every root is
relative and stays inside the workspace; the files a fresh repository's
`git add -A` would take in
because only `info/exclude` or a user-level excludes file hides them (the
untracked files under the tracked `.gitignore` rules alone, less the caller's
own view) lie below no dependency root and are no manifest, npm or pnpm lock,
workspace file or rule file (another package manager's lock is allowed: it can
only make the capture reject); ignore and attribute answers are the same with
`core.ignoreCase` true and false; those tracked files carry no `filter`,
`ident` or `working-tree-encoding`, and one with `text`, `eol` or `crlf` holds
no CR byte (adding a file only turns CRLF into LF, so without a CR it is
stored as it is).

The preflight's time counts against the same budget. A routed request first
writes one `lh.routed` event (closed fields `decision`, `stage`, `status`,
`reason_code`, `layout`, `roots_count`, `controller_rev`), leaves one line on
stderr, and runs the ordinary one-shot run in the same JSONL stream. Its main
deadline is `min(model deadline, hard deadline - 35 s)` (the model deadline
keeps the time the caller used before the process started), and each cleanup
step is bounded by the time left to the hard deadline. A budget used up by the
preflight ends in `timed_out` without starting a model. A startup that fails
before `lh.enabled` adds the closed `preflight_status` and
`startup_failed: true` to its `result.error.details`, next to the existing
details. A broken output is never retried or written again, and the process
exits nonzero.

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
  offline pnpm/npm capture and the per-role and per-verification materialization
  described above; it does not change benchmark, unhosted or direct `--lh` runs.
- `--lh-diagnostics-dir <dir>` atomically writes `lh-public-review.json` (at
  most 1 MB) into that directory when the run finishes: the Goal Contract
  criteria, how the public review ended and the model's unavailable reason, each
  criterion's outcome and public check count, and the relative paths a supplement
  read. No prompt, evidence, file content, command output or patch is included. A
  failed write never affects the run and shows only in `lh.finished.diagnostics`;
  without the option nothing changes.
- Hosted LH accepts `--debug` or `--lh-debug` with `--run-json` to enable the
  incremental research archive. Append `--lh-diagnostics-dir /logs/agent --debug`
  to Jenkins `JIUWENSWARM_EXTRA_ARGS`. The directory option alone still writes
  just the lightweight summary. Debug alone defaults to `/logs/agent`. Ordinary
  terminal debugging keeps its existing behavior.
  Use a fresh log directory outside the caller workspace. Download
  `lh-research/manifest.json` from each child build, then verify the listed file
  sizes and SHA-256 digests. Each file is replaced atomically before publishing
  the next manifest. An interrupted run can still show `running`.
  `candidates/index.json` maps each saved stage, tree and checkpoint to a patch.
  Identical patches share a file. Check results stay bound to their checkpoint
  and link to `verification/check-outputs.jsonl.gz` by run number. Unexecuted
  checks show `not_run`. Reviews, feedback, routing refusals, counterexamples,
  selection, exceptions and role costs reflect the available records.
  Check results use the same `command_sha256` as failure routing. Check
  `command_redacted` and `command_truncated` before replay. Each output stream
  reports `redacted` separately from `truncated`.
  `review/role-costs.jsonl` contains the controller ledger. Each native usage
  receipt adds a record to `review/native-usage.jsonl` with the stage, timing,
  exit status and reported token counts. Missing counts remain unknown.
  Compare these counts with the timeline total without adding the ledger again.
  External verifier scores come from the benchmark.
  The archive is limited to 50 MiB, each patch to 8 MiB. Streams over 64 KiB
  fall back to the receipt tail. The manifest tracks truncation, redactions and
  write failures. Private sessions, environment maps and source snapshots are
  excluded. Sensitive or binary patches are skipped. Keep these artifacts private
  because patches and check commands may contain project code. Export errors
  have no authority over selection or acceptance.
- `--dependency-parity verifier` (hosted suite only) hands the checks the
  dependency tree the task image installed, byte for byte and in place, as the
  verifier runs the delivered patch against it: whatever the layout or lock, each
  outer `node_modules` must only be a real directory holding no tracked file whose
  every file and link is ignored by the tracked rules (the directory itself need
  not be, as `git status` never lists it: `**/node_modules/**`); an absolute link into the workspace (or into the
  caller's workspace the arena was copied from) becomes the relative link to the
  same place in the checkout, one outside it (or into the caller's `.git` or
  `.pact`) is kept with a warning, and the candidate's own `node_modules` does not stop the
  hand-over. The default, `lock`, still first proves the tree is the one the
  tracked lock describes.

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

## Choosing a runtime for public checks

Hosted native suites that generate their own checks share one lookup of selected
tool names on the launch PATH across all criteria and independent reviews.
Relative and empty PATH entries are skipped and the lookup marked partial. The lookup runs no
programs and contacts no services. Reviewers trace startup through the first
assertion and check for optional missing runners and service dependencies.
An explicit user command, a project-local tool or a guarded fallback can still
be valid. The review must preserve the required API behavior and provider
semantics. A setup failure never counts as a pass.

With research logging enabled, `verification/runtime.json` records lookup status
and the tool names found and missing. Each executed check's `runtime_mentions`
lists missing names mentioned in the command and flags possible service
references. Guarded branches and literal test data can also trigger these hints.
The prompt and public checkpoint identity include the same observations with
or without debug logging.

## Public checks the shell cannot read

Every registered public check is a command line. Core's check runner starts it
with `/bin/sh -c`; the suite runs a command that declares Bash with a shebang or
a `pipefail` prologue under `/bin/bash`. A script written for another runtime
and handed to the shell as it is (JavaScript or Python source, for example)
stops at the shell's syntax error on every candidate, before anything it
asserts. Such a check is used neither for repair nor for choosing a draft:

- Generation: every public verification synthesis (the generation and the
  independent review of each criterion) has the shells a registration can
  select read each command without running it (`-n`). A command that none of
  them can read goes back to the same synthesis session as a validation error,
  with the shell's own first diagnostic and the reminder to start the program
  that runs such a script on the command line (for example from a
  here-document). The ordinary repair turns are used; once they are spent the
  criterion is not reviewed (`native_repair_exhausted`), the checks of the
  criteria reviewed before it stay, and the criterion stays unverified.
- Execution: before a derived check starts, the wrapper of Core's check runner
  has the shell that runs it read the same text (`-n`). When the shell refuses
  it and the check then fails with that status and that diagnostic, the result
  records `method_prerequisite` `{"kind": "shell_syntax", "value": <shell>,
  "diagnostic": ...}`. This covers a method registered by any path: a P1 or
  benchmark role's `<pact-checks>`, or a checkpoint reviewed before this
  version. Like the other method prerequisites the row is no evidence about the
  candidate: the feedback stage classes it `environment` and neither hands it to
  the author nor uses it to choose a draft; on the Worker route it goes to the
  diagnostic review, which can revise or suspend the method, the unchanged
  candidate is verified again under the revised method before the next Worker,
  and when only such failures remain the run stops with
  `public_check_method_unresolved`; the regression handoff leaves it out.
- A command the shell reads keeps its own result, however the process it starts
  ends: an assertion process that exits with status 2, the candidate's own
  syntax error reported by an interpreter, an ordinary shell assertion and a
  shell script that wraps an interpreter are judged as before. Nothing guesses a
  language from output text or wraps a command in an interpreter. A script whose
  every line happens to read as a shell command (only `import` and `assert`
  statements, for example) fails with a command lookup, which the shell cannot
  tell from a program the candidate was supposed to deliver: it stays a
  candidate failure.

## Check feedback after an incomplete public review

The legacy suite of a hosted run-json has its native plugin run a mandatory,
complete public review. When one criterion cannot be reviewed the review
closes, the Work returns to `p0_saved` and the invocation delivers the saved
first draft. The criteria that were strictly reviewed before that point each
left executable checks, and much of the original budget is usually unused. By
default the controller then runs a feedback stage:

- It uses only the reviewed criterion checkpoints of this Work and this input
  that still prove themselves. The checks are registered as pending Core checks
  under the names a complete review publishes (`suite-ac<ordinal>-check<n>`)
  and Core executes them in its own checkout of the candidate checkpoint. No
  check is generated, repaired or inferred, and no model is called. A criterion
  that was not reviewed stays unverified; the Goal Contract and the task stay
  as they are.
- One candidate is observed at most twice. Two passing runs are `passed`; two
  failing runs with the same symptom are `reproduced`; two failing runs with
  different symptoms are `inconsistent`; one passing and one failing run are
  `unreliable`; a missing prerequisite recorded by the check runner (a runtime
  tool, a shell option, a temporary directory, a command its shell cannot
  read, a project dependency tool the checkout lacks) or a command that never
  started is `environment`; a check
  that did not get its runs before the deadline is `not_run`. A symptom is the
  exit code and both output streams, compared after exactly the text that is
  known to differ between runs of one failure is masked: the directory name of
  that run's checkout and directory names below a temporary root on every
  line, and the times in a line that, as a whole, is a test runner's report of
  how long a run or a test took (pytest's `=== 1 failed in 0.12s ===`,
  unittest's `Ran 1 test in 0.001s`, Node's `duration_ms`, Jest's `Time:`,
  Vitest's `Duration` and `Start at`, a test or file line with its status mark
  and `(12 ms)`, the go test and cargo test summaries). Everything else is
  compared as it is, quoted or not: a duration, a time of day or a hexadecimal
  value anywhere else, a line of a multi-line diff included
  (`+   color: 0xff2200,`), may be what was asserted, and the product cannot
  tell it from text a check prints itself, so two runs that differ there are
  `inconsistent` and the author is shown both. Output the runner cut at 12,000
  characters is compared from its first complete line when it has one; a cut
  single line is compared as it is. Raw output bytes need not be equal, and two
  different assertions that both exit with 1 are not the same failure.
- Every run also records, in the private receipt, the command itself (as a safe
  digest), its workspace-relative cwd semantics, whether a process started,
  whether the framework started, whether collection completed, how many tests
  and assertions actually executed, the exit code, a redacted first cause and
  final summary, and a verified reference with locators for the bounded full
  private logs. The public projection and the model see counts and closed labels
  only. A stage is recorded only when the output names it, a prerequisite
  witness proves the command did not start, or the command is an inline
  assertion program whose exit status is the assertion result; everything else
  is `unknown`. A test runner that exits zero after collecting no tests,
  skipping every test or executing no assertion is `unknown`, never `passed`;
  starting a shell is not starting the tests. A runner is recognized by the
  words of the command or by the report the run itself printed (`Ran N tests`,
  `collected N items`, TAP counts), so a runner an inline program started is
  read by the counts it reported too: all-skipped and no tests are `unknown`
  there as well, and so is a report of tests whose bodies the program leaves
  empty.
- The record keeps three different facts apart: that the command ran and with
  which status, that a framework reported on tests, and that this check measured
  a behavior at all (`verification_observed`). A zero status is `passed` only
  where the third one holds. When the command carries its whole program (a
  heredoc, `-c`, `-e`), that program is read as the program it is: an `assert`
  among the statements it runs through, or a comparison it makes its own exit
  status (`sys.exit(0 if ... else 1)`, `if ...: sys.exit(2)`), is a check this
  run had to execute, while the word in a comment, in a string it prints, in a
  function nobody called or under a condition that only guards an assertion is
  not. A program this module cannot read -- another runtime's, one whose
  `assert` the interpreter compiles out, text the shell rewrites first -- counts
  only where its own status is a comparison it computes. A command that just
  ran a program of the checkout, or that only wrote output, measured nothing
  that can be pointed at and is `unknown`. A `test -f`, a comparison, a compile
  or build, and a tool asked for nothing but its own identity still prove by
  their own exit status the operation they were written to check. Which of
  those a command is, is read from the words the step whose status the shell
  returns actually runs -- its program and the sub-commands and flags that
  program needs -- and never from text a word carries: `printf "gcc --version"`
  runs no compiler. A comparison the shell itself made answers with zero when
  its condition holds and with one when it does not, and that one is this
  check's failure; any other status is that program not making the comparison
  at all, which is no assertion result. Such a command prints its operands only
  if it was written to, and none are invented here: the record states that the
  comparison returned one and that nothing was shown. A row recorded without
  its command is read as it always was. Receipts written before these fields
  existed are still read with their original classes.
- A check that did not pass (`failed`, `environment`, `unknown`) has the *same*
  registered command run once more on the frozen baseline: this Work's sealed
  initialization checkpoint, checked out by Core's own `verification_worktree`
  in the original workspace repository -- after Git itself confirms that
  commit's tree is the one the stage record froze -- and executed by
  `pact_core.verification.run_verification`. That is the same entry, the same
  kind of disposable detached checkout and the same controlled `PACT_*`
  artifacts the candidate had. The manifest reuses the candidate manifest's own
  `checks` array, byte for byte and in its order, so every upstream supplied
  check and every other registered method stays ahead of the compared one on
  both sides; the command line reuses the candidate's own observed `command`
  with only the private manifest path and its digest replaced, so interpreter,
  wrapper, runner and captured dependency argument are the same words.
- Whether the two are comparable is read from their own receipts, never
  asserted: the digests of the registered definitions and of the command words,
  the receipt the shared runner entry writes as it launches each check (that
  check's own start directory, the witness that it is a clean checkout detached
  at its manifest's commit, the digest of the delivered variable names and of
  the delivered configuration, the counts of credential-named variables and Git
  redirects withheld by name, and the per-run `PACT_*` artifacts after each side
  checked them against what it uses), and each side's own captured dependency
  binding and hand-over state. A check whose program never started has no
  receipt, and neither another check's receipt nor the state the run began in
  stands in for it; two sides that could not read the capture are not
  equivalent. Any difference is recorded as `not_comparable` and `unknown`, and
  no attribution is made. The shared runner entry delivers one restricted
  configuration to the check subprocesses of both sides (credential-named
  variables and the variables that would point a check's Git at another
  repository are withheld by name, and `GIT_CONFIG_*` is delivered whole); it
  changes nothing in its own process, so other workers of the same controller
  are unaffected.
- The comparison answers one question: did this version change a behaviour? A
  baseline that reaches real tests while the candidate fails before them
  (import, compile, framework startup) is an empirically proven startup
  regression, and its evidence is handed to the author. A baseline that passes
  while the candidate reaches and fails its own assertion is a witnessed change
  of behaviour -- which may be exactly what the task asked for, so a reading
  decides where it goes. Both sides stopping before the tests with the same
  symptom, or both showing the same existing assertion failure, are the method
  or the environment.
- The facts a run collects do not say whether the assertion that failed is an
  obligation of the public requirement. So between Core's result rows and the
  author's turn, the stage asks the Work's own read-only review role -- through
  the existing side call, its admission and its budget -- one batched question
  about every real assertion failure of this candidate. The reading sees the
  original task and the explicit constraints, the wording of each failing
  check's own criterion, the exact command, a bounded redacted excerpt of the
  failure (including the expected and actual values as the run printed them),
  and the existing comparison with its comparability. A reply may only pick a
  route from a closed set (`author_defect`, `check_beyond_requirement`,
  `insufficient_evidence`, `not_observed`), must quote the obligation as a whole
  clause of the public text (the original task or an explicit constraint; a
  criterion derived from the requirement is a clue to it and on its own
  authorizes no change of the product), and must quote the observation from that
  check's own recorded output. No judgement, a timeout, a quote no run produced,
  a route of another shape, a reply about another check and a failure beyond the
  batch are refused row by row: the recorded red light is kept as it is,
  attributed to no one -- never a pass, and never a reason to send a draft back.
  A reply can neither invent a run fact, nor rewrite the requirement, nor
  declare acceptance. One question is cached against its evidence, so a
  re-entry and the passage of time ask nothing again.
- `author_defect` hands the failure to the author with the exact reproduction
  command and the recorded expected and actual output, also when the frozen
  baseline fails the same way, is missing, or could not be related.
  `check_beyond_requirement` takes it off that route and records the method as
  pending a fix (public count `method_pending`): the command stays registered,
  the draft stays unverified, and the author is never asked to accommodate a
  check. A failure where nothing was tested at all -- a missing Chromium, a
  missing project tool -- is not sent to a reading, and no model's guess makes
  the author change business code for it.
- When every check is blocked without executable test or assertion evidence, the
  stage stops with `verification_blocked` and the public counts keep
  `environment`/`unknown`/`method_pending`/`not_run`; the candidate is never
  called verified. A subset of passing checks keeps its partial coverage and the
  blocked checks are still reported. A real `reproduced`/`inconsistent` failure
  takes priority and is handed to the author, while the blocked checks stay
  listed as inconclusive. The same candidate, commands and environment/evidence
  are not diagnosed again merely because time passed or the Work was re-entered.
- Only when a check's own runs show that the condition it lacked was put back --
  the same check recording, in that run or a later one, that the controller's
  captured dependency copy was restored -- are the same reviewed commands
  observed once more, and then they are executed exactly once. Another check's
  restoration is not evidence about this one. The attempt is recorded as
  consumed before it runs, so an interruption, a re-entry and another look never
  repeat it; an attempt refused for budget or a stop consumes nothing and stays
  available to a later invocation. The new observation is kept only when it
  decided a check the first one could not; otherwise it is recorded as
  `unchanged` and the stage reports that verification is blocked.
- A restoration has to be of the same thing. A witness that names a path of the
  capture is repaired by that same path being put back. A witness that names a
  tool is repaired by what the restoring run itself resolved in the checkout:
  after putting the copy back it looks the project's declared tools up the way
  the shell does -- the entry of a `.bin` directory, through whatever it links
  to, ending at a file that exists and can be executed -- and records the names
  it can start (`tools`). No path is read as that fact: `alpha-helper`, an
  `alpha.txt` kept elsewhere, another file of the tool's own package (its
  `package.json`, its `README.md`, its sources), another package's
  `bin/alpha.js` and a restored link whose target is still gone all leave the
  name as unstartable as it was. A record without the paths it put back, or
  without that measurement, is not a restoration of the condition at all.
  A file a check added is no entry of the capture: deleting it at cleanup put
  nothing back, so those are only counted and are never evidence of a repair.
- The first observation in which every registered check passes on the draft
  this invocation would deliver is the decision point of the subset, whether
  that draft is the saved one or one a feedback turn repaired. There the side
  that wrote those commands is asked once -- from the public contract and the
  frozen baseline, never from the candidate -- whether a reviewed criterion
  states an obligation none of its registered commands enters. A criterion can
  name two conditions and promise what holds when they meet; a command that
  enters the interface with one of them unsatisfied asserts the other case
  instead and passes both on an implementation that honors the promise and on
  one that ignores it. A proposal for a single reviewed criterion must quote
  its own obligation. When the original task or an explicit constraint promises
  behavior across criteria, the proposal quotes the whole clause, names the
  consumer as its owner and lists the reviewed producers in `uses_criterion_ids`.
  The independent reviewer sees the original requirement and both sides' public
  checks, and verifies that the new command feeds the producer's actual output
  or state into the public consumer. For example, a read/write round trip can
  require recovery of the original fields while leaving the escaping scheme
  open. A check that prescribes one such scheme cannot send the draft back. The command
  must be eligible for registration, stand on its own and check behavior
  beyond the commands already registered for that criterion. Commands that run
  a project test file are rejected. The review admits at most one proposal per
  criterion and four in all. A registered command
  is known in both of its forms -- as its review returned it and as the
  registration path runs it, which differ when a script declares Bash and is
  handed to `/bin/bash` -- so repeating it in either form is refused before an
  audit is paid for.
- The same question lists criteria for which this review found no public
  check and gives the recorded reason. A proposed check for one of these
  criteria must quote a whole obligation from the original task or an explicit
  constraint. An independent reviewer must approve the exact command before
  it runs. A reproducible failure against the requirement can then go back to
  the author. Strict review counts come from the original review records.
  The remaining gaps are listed in `uncovered_criteria`.
- Quoting the requirement and running are not what admit such a command: a
  command can cite the wording of a real obligation and assert the opposite of
  what it promises, and then it fails on every implementation that honors the
  promise. So each admitted proposal is audited by a side that did not propose
  it -- its own stage, its own session, the frozen baseline, no candidate --
  against the original requirement, under the instructions the independent
  review of a generated public method is held to, and that audit returns the
  command it stands behind. Only bytes it returned unchanged, as the
  registration path reads them, are approved, and the approval is recorded
  bound to exactly those bytes. An audit that corrects the command, finds the
  obligation unobservable, answers unusably or cannot be made leaves the
  registered subset, the delivered draft and the evidence already observed
  exactly as they were, and nothing reaches the author.
- An approved proposal becomes an ordinary derived check of its criterion and
  is observed like every other one: it reaches the author only by failing in
  every run, and a later draft still has to repair it without breaking a check
  that passes. It is registered under a name no generated method can carry:
  one generated reply holds at most 100 checks, so a review publishes `check1`
  to `check100` for a criterion, and an added observation is named
  `suite-ac<ordinal>-check101` and up. A review that carries or publishes one
  more method for that criterion later therefore registers it under its own
  name with its own command, next to the observation. A refused proposal, a
  reply that proposes nothing, and an observation that passes also leave the
  delivered draft and the stop as they were. The question is asked once per
  Work -- a recorded answer, a repeated recovery, an exhausted admission and a
  reply without new public evidence all end the stage instead of asking again.
  An approved observation is carried into a later invocation of the same Work
  and registered there again, and only while the carried approval still binds
  its own command bytes. Restoring a composed check also requires the same
  original requirement, quoted clause and reviewed methods on both sides.
  If a producer's method changes, or Core now registers a different command
  under the composed check's name, the feedback stage excludes the old check.
  Core retains its existing registration. A later complete review can admit
  or suspend the method on the evidence available then.
- Only `reproduced` and `inconsistent` checks are handed to the original
  author, for one turn. The prompt keeps the whole original requirement and
  says that the checks cover only part of the criteria. When the subset holds
  an observation the coverage question added, the prompt names that check and
  says of it only what was done: the side that wrote the other checks proposed
  it after the review closed, and a side that did not propose it audited that
  one command against the original requirement and returned it unchanged. A
  `reproduced` failure quotes the output of one run; an `inconsistent` one
  quotes every run and says that none of them is known to be the cause.
  `unreliable` and `environment` checks are named only and are no ground for a
  change.
- The author's turn uses the ordinary implementation admission, the original
  absolute deadline and the ordinary candidate save, and ends early enough for
  its draft to be observed twice before that deadline. The admission marker is
  persisted before the external call.
- A later draft is selected only when a check that failed in every run now
  passes twice and every check that passed still passes; the stage then
  continues with the failures that are left and the consecutive-stall count
  goes back to zero. Progress is counted per check (command): two independent
  checks of one criterion can be repaired in two rounds and count twice, while
  a single command that asserts two behaviors still exits with a failure after
  one of them is repaired, and another failing assertion of that command is
  neither progress nor a repair (the check runner records a command's exit code
  and output, not per-assertion results). When nothing was repaired,
  something regressed, the tree did not change, the draft cannot be judged
  before the deadline or the observations are not comparable, the earlier draft
  stays what is delivered. Whether another turn follows is decided on its own:
  a rejected draft that repaired a check its turn was handed, still has a
  check that fails in every run, and was observed completely as the exact
  candidate Core holds, gets one more turn from that draft. The turn is handed
  that draft's own failures, the checks it repaired and the checks that pass on
  the delivered draft and not on it; its draft is again judged against the
  delivered draft. A turn that repaired nothing it was handed, failures that a
  turn was already handed, remaining failures no turn can act on (unreliable,
  environment, not run), an unchanged tree, a draft that cannot be judged and
  a stop, deadline or refused admission end the stage, and the delivered draft
  must still export (it is exported again from Core's own checkpoint when its
  sealed export no longer verifies). The same failures of the same tree are
  handed to the author once, and the consecutive-stall count goes back to zero
  after a turn that repaired something it was handed.
- Core cannot make an earlier draft its current candidate again, so a later
  draft that was not selected stays Core's candidate and the stage's record in
  the Work decides what is delivered (`export_status` in `selection.json` is
  `exported_from_partial_review_feedback`). A later invocation of the same Work
  reads that record before it starts a review: a turn that was admitted and
  never saved is not replayed (`not_auto_resumable`); a draft that was saved
  and never judged is judged first, without another author turn; a Work that
  kept an earlier draft delivers it and is neither reviewed again nor bound or
  continued into P1.
- The stage is not a public verification. `public_verification` in
  `selection.json` stays empty, the review stays incomplete, nothing is
  admitted to P1, accepted or delivered by it, and `stop_reason` remains the
  reason the review closed. A timeout of the author's own turn is recorded with
  that turn only; a drifted native configuration alone sets `stop_reason` to
  `configuration_drift`, as it does after any other turn.

The full record of the stage is written to `partial-review-feedback.json` in
the private output directory and to `long_horizon.partial_review_feedback` in
`selection.json`. When the stage ran, `lh.finished` gains a
`partial_review_feedback` block of counts and closed labels only: `status`,
`stop`, `reviewed_checks`, `rounds`, `rounds_selected`, `selected`
(`first_draft` or `later_draft`), the six class counts of the first and of the
selected draft -- each over the subset that was registered when that draft was
observed -- and `coverage_checks`: how many approved observations the coverage
question added, present only when it added one. It carries no check name,
command, output, path or model text, and is omitted when the stage did not run.

`--no-partial-review-feedback` switches the stage off and keeps the earlier
behavior. The opt-out is bound to the frozen input; with the default on, frozen
input bytes are unchanged, including for old Works. The benchmark workflow, a
suite with `--verify`, the bounded profile and non-hosted entries have no
mandatory complete public review and never run the stage.
