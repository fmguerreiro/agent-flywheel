<div align="center">
  <a href="https://github.com/fmguerreiro/agent-flywheel">
    <img src="icon.webp" alt="agent-flywheel" width="96" height="96" />
  </a>
  <h1>agent-flywheel</h1>
  <p><em>Turn repeated coding-agent corrections into eval cases and autonomous rule patches.</em></p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-4c1.svg" alt="MIT License" /></a>
</div>

It runs unattended. There is no pull request or approval step.

## Features

- Finds repeated user corrections in local coding-agent transcripts.
- Requires an eval case and negative fixture before a rule patch.
- Compares each runnable eval on base and candidate revisions.
- Publishes only when its own case changes from fail to pass and no earlier case regresses.
- Uses a normal, non-forced push, so a moved `main` rejects the attempt.

## Architecture

```mermaid
flowchart LR
    transcripts[Session transcripts] --> ingest[Ingest]
    ingest --> signals[(Signal store)]
    signals --> adjudicate[Adjudicate]
    adjudicate --> cases[Eval cases]
    cases --> draft[Sandboxed draft]
    draft --> candidate[Candidate rule patch]
    candidate --> gate[Base/candidate eval gate]
    gate -->|leased case fails then passes<br/>no regressions| publish[Push to main]
    gate -->|otherwise| reject[Discard attempt]
    publish --> signals
```

### Adjudication

```mermaid
flowchart TD
    open[Open signals] --> threshold{Five signals<br/>or oldest is 24 hours?}
    threshold -->|no| wait[Wait]
    threshold -->|yes| classify[Classify signal]
    classify --> result{Classification result}
    result -->|merge, confidence at least 0.6| verifyMerge[Verify merge<br/>with reversed case catalog]
    result -->|unmatched, confidence at least 0.6| group[Group by fingerprint]
    result -->|otherwise| pending[Keep signal open]
    verifyMerge -->|same case, confidence at least 0.6| attach[Attach signal to case]
    verifyMerge -->|otherwise| pending
    group --> sessions{Three distinct sessions<br/>and one component?}
    sessions -->|no| pending
    sessions -->|yes| verifyGroup[Verify group]
    verifyGroup -->|same fingerprint and component,<br/>confidence at least 0.6| candidate[Create candidate case]
    verifyGroup -->|otherwise| pending
```

### Draft gate

```mermaid
flowchart LR
    candidate[Candidate case] --> writeCase[Write eval case<br/>and negative fixture]
    writeCase --> fix[Write rule patch]
    fix --> compare[Run suite on base<br/>and candidate]
    compare --> own{Leased case<br/>fails then passes?}
    own -->|no| discard[Discard attempt]
    own -->|yes| regressions{Any other case<br/>passes then fails?}
    regressions -->|yes| discard
    regressions -->|no| push[Push candidate to main]
```

## The loop

1. **Ingest.** Read session transcripts. Extract candidate corrections: user
   turns that push back and the assistant text they answer.
2. **Adjudicate.** A model without tools either merges each open signal into an
   existing case or proposes a new case. A merge needs two independent passes
   that name the same case. A new case needs matching signals from three
   distinct sessions. Ambiguous results remain open for human triage.
3. **Draft.** For each candidate case, two sandboxed model calls run in a
   leased git worktree:
   - First, one writes and commits the eval case: `case.toml`, a verifier, and
     a negative fixture with the same trigger but the wrong action.
   - Second, one writes the fix. It can read the case but cannot change it.

   This order matters. Both calls share a worktree, and the drafter can read
   files. If it wrote the fix first, the case-writing call could find it on
   disk. Writing the case first makes their independence causal, not a prompt
   promise.
4. **Gate.** Run the full accumulated suite at the base commit and candidate.
   Publish only when the leased case changes from fail to pass *and* no other
   case changes from pass to fail. A case that already fails at base is known
   open, not damage caused by this draft.
5. **Publish.** Run a plain, non-forced `git push <sha>:main`. If `main` has
   moved, git rejects the push and the attempt is discarded.

The gate is separate from the drafter because an agent that proposes and
accepts its own changes can greedily accept a better score. That is
uncontrolled adaptive multiple testing: it p-hacks itself. [PACE](https://arxiv.org/abs/2606.08106)
measures 30-42% false commits under a naive "keep it if the score went up"
rule. [RSEA](https://arxiv.org/abs/2606.28374) covers held-out selection.

### Analyze one correction for human confirmation

```sh
agent-flywheel signals --json
agent-flywheel triage-propose SIGNAL_ID --json
```

`triage-propose` sends the selected open signal's full stored evidence to the
configured model runner. It returns exactly one JSON line with `schema_version`
(`1`), `signal_id`, a stable `fingerprint` (up to 160 characters), `severity`
(`low`, `medium`, or `high`), and a concise `diagnosis` (up to 2000 characters).
Evidence is treated as data; the diagnosis must not claim unverified root causes
or invent target files.

Analysis opens the database read-only and closes it before calling the model.
Missing or closed signals, signals changed during analysis, model failures, and
invalid or incomplete responses return a nonzero exit code with an explanation
on stderr and no proposal on stdout. Analysis does not resolve signals, create
cases, draft edits, or publish files.

After a human reviews the generated analysis, one dashboard confirmation
authorizes an isolated edit, evaluation, and automatic commit/push to
`origin/main` only if checks pass. The dashboard passes the generated fields to
`triage-promote SIGNAL_ID --json --fingerprint ... --severity ... --diagnosis ...`.
Promotion returns one JSON line with `schema_version: 1`, `signal_id`, and the
created `case_id`. Without `--json`, it retains its human-readable output.
The dashboard immediately drafts that exact case, with live progress and no
second confirmation. Cancellation or analysis failure does not promote or draft;
promotion failure does not draft. Failed drafts remain saved candidates for an
explicitly confirmed retry. Unattended adjudication thresholds are unchanged.

### Review saved candidates

```sh
agent-flywheel candidates --json
agent-flywheel candidates --json --limit 50
```

Returns one JSON line with `schema_version: 1` and `candidates`, oldest first
(creation time, then ID), limited to 20 by default. Each candidate includes its
ID, component, severity, diagnosis (up to 2000 characters), creation time, and
latest draft status/error (up to 500 characters), or `null` if never drafted.
Active cases, transcripts, and fingerprints are excluded. The command opens the
database read-only; missing or incompatible databases fail without creating or
migrating files.

In the OMP dashboard, select a candidate with `j`/`k`, then press `d` to review
the draft confirmation. No case ID entry is needed. A running draft cannot be
started again. Confirmation authorizes drafting, evaluation, and an automatic
push to `origin/main` if checks pass, with no second approval.

For a live stage/activity snapshot, pass an existing private directory's file:

```sh
agent-flywheel draft --case CASE_ID --repo /path/to/repo --progress-file /private/run/progress.json
```

The optional file is atomically replaced with `{"stage":"…","activity":"…"}`,
mode `0600`. Stage changes cover checkout, case writing, instruction drafting,
evaluations, publication, and completion or failure. Activity comes from model
text, tool names, or stderr; thinking and tool arguments/results are excluded.
Snapshots strip terminal controls, redact recognizable credentials, and cap stage
at 100 characters and activity at 240. Poll this file while the command runs;
stdout and exit behavior stay unchanged. Raw subprocess logs are written as bytes
arrive under `$AGENT_FLYWHEEL_STATE/drafts/<attempt>/` (default
`~/.local/state/agent-flywheel/drafts/`); OMP stdout logs contain JSON events,
while the final assistant text remains the drafter's result.

Each call also writes `<label>.diagnostics.json` with its command, duration, exit
code, and last 4000 characters of stdout and stderr. Failed-call errors point
to that file.

### Use reviewed examples in repair drafts

Repair memory is off by default. To enable it, add this to `$AGENT_FLYWHEEL_HOME/flywheel.toml`:

```toml
[repair_memory]
enabled = true
```

With repair memory enabled, `agent-flywheel draft` saves each proposed repair patch and the drafter's prediction before evaluation, then records observed verdicts in the same attempt. Rejected patches remain available for review and do not activate the case.

To collect the same evidence without publishing the repair, run:

```sh
agent-flywheel draft --case CASE_ID --evaluate-only
```

This runs the normal evaluation checks but never pushes the repair, activates a case, or updates the shared evaluation history. A passing attempt is listed as `evaluated`; a rejected one is listed as `needs_revision`. The command prints the attempt ID. Its `result_json` in `flywheel.sqlite` links to `fix.patch` under `$AGENT_FLYWHEEL_STATE/drafts/` for repair patches. Evidence is saved even when example reuse is disabled.

Both passing repair and coverage-only attempts save a `case.patch` with the evaluation case. To replay a repair after its checkout is removed, apply both `case.patch` and `fix.patch` to the recorded base. For coverage-only attempts, use the case from `case.patch` to evaluate the recorded pair of historical revisions.

Once an evaluate-only attempt starts, unattended drafting skips that case, even if the attempt is interrupted. Run the same command to evaluate it again. To explicitly authorize a fresh draft that can publish, run `agent-flywheel draft --case CASE_ID` without `--evaluate-only`.

To reuse an observation, check it against a reviewed fixture or behavioral replay. Save that evidence under `repair-evidence/<evidence_case>/` beside the target repository's `suites.toml`. In the same directory as `suites.toml`, add a labeled example to `repair-memory.toml`. Use the attempt ID returned by `draft` and the evidence file's path relative to `suites.toml`:

```toml
[[examples]]
id = "short-heading"
attempt_id = "<source attempt ID>"
target_case = "heading-summary"
evidence_case = "short-heading-review"
evidence = "repair-evidence/short-heading-review/replay.txt"
input = "A heading with a single short word"
expected = "Include the heading in the summary"
```

Commit the examples and evidence to the target repository's `main`. Drafts cannot edit the catalog, evidence, or `suites.toml`, even with memory disabled. Flywheel checks that the evidence file is tracked at the revision it reads and the source attempt completed evaluation in the same checkout. The human review, not a structural verdict, establishes the behavior label. You can name a related `target_case` to reuse an example; Flywheel prefers examples from the same case and adds at most three to the fix prompt. It does not add them to the verifier prompt. The existing acceptance verdict and publication checks still apply.

When recording repair evidence, the catalog, evidence directory, and listed holdout case directories are omitted from the draft checkout. Examples tied to holdout cases are excluded from the fix prompt. The local sandbox does not isolate reads elsewhere on the host. For an independent evaluation, keep hidden fixtures and results on a separate evaluator the drafter cannot read; do not commit them to its repository or enter them in the catalog.

## The four seams

A host implements each protocol in `host.py`. These are the only places where
the library knows about its environment. The store, adjudication thresholds,
verdict algebra, and publish step do not.

| Seam | What it decides | Shipped |
|---|---|---|
| `TranscriptSource` | where sessions live and how to parse them | `OmpTranscripts`, `ClaudeTranscripts` |
| `ModelRunner` | how to call a model | `OmpRunner` |
| `Sandbox` | how to confine the drafting subprocess | `MacSandbox`, `NullSandbox` |
| `HostProject` | where agent configuration lives in the repo | `DotfilesHost`, `SimpleHost` |

`Sandbox` applies only to the drafting subprocess. It confines writes but
leaves reads open because agent CLI lookup paths changed across releases. Eval
cases have separate, stricter confinement.

On macOS, online evals that find Apple's `/usr/bin/git` expose the selected
developer Git through a private `$HOME/.eval-bin/git` symlink. This avoids
launcher cache writes outside the private `TMPDIR`; sandbox permissions stay
unchanged.

`DotfilesHost` also stages canonical `roles/claude_code/files/.agents/skills`
into `$HOME/.agents/skills`, preserving symlinks alongside the legacy agent
configuration.

The OMP runner gives each drafting call a private SQLite backup of
`~/.omp/agent/agent.db`, including committed WAL data, so the isolated home can
use the configured model's credentials. The copy is owner-readable/writable
only and removed with the temporary runtime home after the call. Credential
updates stay in that copy; the source database is never shared for writes.

## Configuration

Set `$AGENT_FLYWHEEL_HOME/flywheel.toml` beside its database:

```toml
[host]
kind = "simple"
repo = "~/projects/my-repo"
evals_root = "specs/agent-evals"
description = "The repository holding this agent's instructions."

[host.stage]
"AGENTS.md" = "AGENTS.md"
".claude" = ".claude"

[sandbox]
kind = "macos"          # or "none", when something coarser already isolates

[[sources]]
kind = "omp"
root = "~/.omp/agent/sessions"
```

Without this file, agent-flywheel uses the dotfiles layout and reports that on
stderr. `AGENT_FLYWHEEL_HOME` and `AGENT_FLYWHEEL_STATE` override state
directories.

The built-in `OmpRunner` uses OMP's configured default model for classification
and drafting; Flywheel does not choose a provider. Set `model = "provider/model"`
under `[runner]` to override it, or pass `--model` to `adjudicate` or
`triage-propose` for one run. Audit records for the built-in runner use the
explicit model when set, otherwise `omp-configured`.


### External adapters

Use an importable factory for another coding-agent harness:

```toml
[runner]
factory = "my_agent.flywheel:make_runner"
kwargs = { command = "my-agent" }

[[sources]]
factory = "my_agent.flywheel:make_source"
kwargs = { root = "~/.my-agent/sessions" }
```

The runner factory must return `classify()` and `draft_argv()`. The source
factory must return an object with a non-empty `name`, plus the methods in
`TranscriptSource`: `sessions()`, `owns()`, `meta()`, `corrections()`,
`skills_used()`, and `is_subagent()`. Factories run in the
`agent-flywheel` process, so their Python module must be installed or on
`PYTHONPATH`.

### Online evaluation harnesses

Add an external online harness with `[[online_harnesses]]`:

```toml
[[online_harnesses]]
factory = "my_agent.flywheel:make_online_harness"
kwargs = { command = "my-agent" }
```

The factory must return an object with a non-empty `name` and
`run(prompt: str, *, cwd: Path, home: Path) -> OnlineEvaluation`. `home`
contains staged base or candidate configuration; `cwd` contains task tree or
behavioural fixture directory. Its name must not be `omp`, `claude`, or `any`.

`OnlineEvaluation.succeeded` says whether the agent run succeeded.
`detail` is optional failure text. When `succeeded` is false, the evaluator
returns its existing skipped infrastructure result. `dispatch_evidence` is an
optional tuple of strings. Dispatch evals match those strings against
`expect_skill` and `reject_skill`. Behavioural evals ignore the evidence and
run their existing verifier.

Built-in OMP and Claude Code harnesses still work. `any` still tries OMP first,
then Claude Code. Autonomous drafting still accepts structural evals only;
online evals do not enter its patch gate.

An OMP behavioral case can add `adapter = "pr_operation"` under
`[behavioral]`. The case must set `harness = "omp"`. The harness then exposes
a `pr_operation` tool that records one pending pull request operation in the
scratch directory's `operations.json`. The tool accepts the operation names and
statuses used by the pull request readiness eval, and requires `test_targets`
only for `run_checks`. It never contacts GitHub. The harness removes forwarded
GitHub tokens for these cases, copies the adapter into the isolated home, and
loads only that extension. It also disables the advisor and prewalk for these
cases, so another model cannot steer or switch the run. Before `verify.sh`
runs, `operations.json` must match the successful `pr_operation` results in
the OMP transcript, so a direct file write does not count as an adapter
operation.

If the invoking shell sets `NODE_EXTRA_CA_CERTS` or `SSL_CERT_FILE`, online
cases copy the certificate bundle into their isolated home and use that copy.
Host certificate paths remain unreadable in the sandbox.

Run online cases with `agent-flywheel eval --repo /path/to/repo --base BASE --candidate CANDIDATE --online`.

## When this does not fit you

**Your agent's rules must be statically checkable.** A structural case runs
`python3 check.py .` against a materialised checkout. It uses no agent, model,
or network. That makes the gate cheap and trustworthy. Autonomous mode refuses
cases that need a real agent run. In a recent live run, 3 of 19 cases returned
`skipped` for that reason. If you cannot express your conventions as a
file-inspecting assertion, you still get mining and adjudication, but use a
much weaker acceptor. The acceptor decides whether self-evolution helps or
drifts.

**Your agent's configuration must be a git repository.** Publishing pushes a
commit. If your rules live in a hosted dashboard, half the system is inert.

**Sandbox support differs by operation.** Autonomous drafting uses macOS
`sandbox-exec`; `NullSandbox` does not confine anything. Built-in online OMP
evaluations also support Linux with `bwrap` (bubblewrap) installed on `PATH`
and working user and PID namespaces. Install bubblewrap using your Linux
distribution's package manager. A missing or unusable sandbox produces an
infrastructure skip; the evaluator never runs OMP unconfined as a fallback.
Linux accepts a standalone ELF OMP executable or a simple `sh`/`bash` launcher
containing only `exec /absolute/path/to/omp "$@"`; other launchers fail closed.
Linux online evaluations make the revision and case read-only, give the
isolated home and behavioral scratch directory write access, and hide the
real home and host temporary directories. Network access and explicitly
forwarded GitHub credentials remain available to online cases. This support
does not extend the autonomous drafting sandbox or external harness adapters.

## Prior art

Related work takes different paths from feedback to change.

| Project | Learns from | Changes | Accepts change | Applies change |
|---|---|---|---|---|
| **agent-flywheel** | Repeated user corrections in coding-agent transcripts | Agent rules and eval cases | Eval first; own case must fail then pass; no existing case may regress | Pushes to `main` unattended |
| [TRACE](https://arxiv.org/html/2606.13174#S4) | User correction signals | Runtime enforcement rules | Rule lifecycle resolver | Compiles enforcement artifacts |
| [Microsoft closed-loop framework](https://arxiv.org/html/2607.13091#S2) | Accepted review comments | Instruction rules | Engineer decides; pull request for shared changes | Human pull request |
| [claude-reflect](https://github.com/BayramAnnakov/claude-reflect#how-it-works) | Direct user corrections | `CLAUDE.md` rules | User applies, edits, or skips | User saves rule |
| [Darwin Gödel Machine](https://arxiv.org/html/2505.22954#S3) | Benchmark evaluation logs | Agent source code | Automatic archive selection | Adds agent to experiment archive |
| [Huxley-Gödel Machine](https://arxiv.org/html/2510.21614#S2) | Benchmark task results | Agent tree nodes | Automatic tree-search selection | Selects agent after budget |

agent-flywheel combines transcript mining with an eval-first patch and an unattended regression gate. It needs a repository where checks can run.
