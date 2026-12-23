# kiln architecture

This document explains the whole system: what each part does, how a
build flows through it, why the design choices were made, what the
tests establish, and where the limits are. Reading this plus
`kiln/engine.py` should be enough to understand, debug, or extend kiln
without reverse-engineering anything.

## The problem

An incremental build system answers one question per target: "is the
output on disk still the output this command would produce from the
current inputs?" Make answers it with timestamps, which fail in both
directions: a touched-but-unchanged file triggers useless rebuilds, and
clock skew or a fast edit within the same second skips a needed one.
kiln answers it with content hashes, the approach Bazel, Buck, Shake,
and Nix converged on.

## Components

- `kiln/engine.py`: everything substantive. Config loading and graph
  validation, fingerprinting, dirtiness checks with reasons, the
  parallel scheduler, state persistence, clean.
- `kiln/cli.py`: argument parsing and report formatting only. All
  behavior lives in the engine, so the library API (`Engine`,
  `BuildReport`) and the CLI can never disagree.
- `examples/report/`: a five-target data pipeline used by the demo.
- `tests/test_kiln.py`: 14 unittest cases, each building real temp
  projects and running real subprocesses.

## Config and graph validation

`kiln.toml` declares `[[target]]` entries: `name`, `cmd` (argv list,
never a shell string, so there is no quoting or injection surface),
`inputs` (paths or globs relative to the project root), `outputs`,
`deps` (target names), and `env` (environment variables whose values
affect the result).

Validation runs before anything executes and rejects:

- duplicate target names, unknown deps;
- two targets producing the same output (the scheduler could not know
  whose bytes are authoritative);
- a target reading a literal input that another target produces
  without declaring that target in `deps` (otherwise it could read the
  file before, or halfway through, its production);
- dependency cycles, reported as the actual path (`x -> y -> x`), found
  by a three-color DFS that keeps the gray stack.

## Fingerprints

A target's fingerprint is a SHA-256 over a canonical JSON encoding of
its *components*:

```text
{
  "cmd":         the argv list, placeholders unexpanded,
  "env":         {declared var: current value or null},
  "inputs":      {relative path: sha256 of contents},
  "dep_outputs": {dep name: {output path: sha256 of contents}}
}
```

The components themselves, not just the hash, are stored in
`.kiln/state.json` alongside the hashes of the outputs the build
produced. Storing components is what makes `explain` possible: it
diffs stored vs current components field by field and reports
`input changed: data/raw.csv`, `env REPORT_TITLE changed: None ->
'Q4 report'`, `output modified outside kiln: build/stats.json`, and so
on. A bare hash could only say "dirty".

A target is clean only when all of these hold: state exists, every
component matches, every declared output exists, and every output still
hashes to what the recorded build produced. That last check is tamper
detection: hand-editing a generated file makes its owner dirty, so the
next build regenerates it instead of trusting it.

## Why dirtiness is judged after dependencies finish

This is the load-bearing scheduling decision. The scheduler only
evaluates a target's fingerprint once all its deps have completed
(built or skipped). Two consequences:

1. **Early cutoff.** `dep_outputs` hashes what the dependency actually
   produced this run. If a dependency rebuilt but its output bytes are
   identical to last time (comment-only source edit, code formatter),
   the dependent's fingerprint is unchanged and it is skipped. Systems
   that propagate a boolean "dirty" flag down the graph cannot do this;
   they rebuild the whole downstream cone.
2. **Lazy glob expansion.** Input globs are expanded at evaluation
   time, so a glob can match files a dependency just created, and a
   newly added file matching a glob shows up as `input added: ...`.

The cost is that `--dry-run` cannot know whether a downstream target
will rebuild, only that it *may*: it reports `would-build` for targets
dirty on current disk state and `may-build` for clean targets with a
dirty ancestor, since early cutoff may still save them. That honesty is
deliberate; a dry run that guessed would be wrong exactly in the
comment-only-edit case kiln exists to handle.

## Scheduler

`Engine.build` runs a ready-queue loop over a `ThreadPoolExecutor`
(subprocesses release the GIL, so threads are enough; no process pool
needed):

- A target becomes ready when every dep finished as `built` or
  `skipped`. Ready targets are fingerprint-checked in the main thread;
  clean ones resolve immediately, dirty ones are submitted to the pool.
- On the first failure, no new targets start (running ones finish),
  unless `--keep-going` is set. Targets that never became ready are
  reported `blocked`, distinct from `failed`, so the report separates
  "this broke" from "this never got a chance".
- State is saved after every completed target, so a failure late in a
  long build does not throw away the progress before it. Saves are
  atomic (write temp file, `os.replace`), so killing kiln mid-save
  cannot corrupt the state; a corrupt or missing state file degrades
  to one full rebuild, never a crash.

## Failure handling

A target whose command exits non-zero, or exits zero without producing
a declared output, is `failed`: its state entry is dropped (failures
are never cached, so the next run retries it) and its declared outputs
are deleted, so a half-written artifact cannot be mistaken for a real
one later. Command stdout/stderr are captured and shown for failures,
or for all built targets under `-v`.

## Command expansion

`{input}` and `{output}` expand to the first input/output inside an
argument; an argument that is exactly `{inputs}` or `{outputs}` expands
to all of them as separate argv entries. Inputs are sorted before
expansion, so argv order (and therefore output bytes for order-sensitive
tools) is deterministic across machines and filesystems.

## What the tests prove, and what they do not

The 14 tests build real projects in temp directories and assert on
report statuses and file contents: cold build then no-op, touch
without content change stays clean, comment-only edit rebuilds one
target (early cutoff), real change propagates, tampered and missing
outputs are detected, failures are not cached and block dependents,
cycles report their path, undeclared producer deps are rejected, env
changes rebuild with the right reason, glob inputs notice added files,
subset builds build only the needed cone, dry-run marks downstream
`may-build`, and clean removes outputs and state.

They do not prove performance at scale (hashing is linear in input
size, with no stat cache), behavior under concurrent kiln invocations
on the same project (last state writer wins), or correctness for
commands that read undeclared files: like every build system without
sandboxing, kiln trusts the declared inputs. A command that secretly
reads an undeclared file will go stale when that file changes. Bazel
solves this with hermetic sandboxes; kiln documents it instead.

## Known limits and natural extensions

- No remote cache or content-addressed artifact store. The fingerprint
  is already the right cache key; storing outputs by fingerprint (the
  Nix/Bazel move) is the obvious next step and would let a clean
  checkout skip work another machine already did.
- No file-watching daemon; each run re-hashes inputs. Fine for
  pipelines, wasteful for monorepos.
- No dynamic dependencies (a command discovering new inputs mid-run,
  Shake-style). Declared deps only.
- Environment is hashed only for declared vars, but the full
  environment is passed to commands. Declaring is the contract.

## Extending

Add a subcommand in `cli.py` (formatting only) backed by an `Engine`
method. Add a fingerprint component by extending `Engine.components`
and the diff in `dirty_reasons`; old state files will simply report
the new component as changed once and rebuild. That migration behavior
falls out of storing components instead of only a hash.
