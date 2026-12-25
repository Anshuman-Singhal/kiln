# kiln

A content-addressed incremental build engine in pure Python. Dirtiness is
decided by file contents, never timestamps: touch a file and nothing
rebuilds, edit a comment and only the first target in the chain rebuilds,
tamper with an output by hand and kiln notices. Zero dependencies, zero
API keys, Python 3.11+ standard library only.

Make got the incrementality model wrong in 1976 (timestamps lie: clock
skew, `git checkout`, touched-but-unchanged files) and every serious
build system since (Bazel, Buck, Shake, Nix) has moved to content
hashing. kiln is that idea at readable scale: one engine file, a TOML
config, and the three behaviors that make content addressing worth it.

- **Early cutoff.** A target's fingerprint includes its dependencies'
  *output hashes*, not whether they ran. If a dependency rebuilds but
  produces byte-identical output (a comment-only edit, a reformat),
  everything downstream stays clean.
- **Explainable rebuilds.** `kiln explain <target>` diffs the recorded
  fingerprint against the current one and names the exact cause: which
  input changed, which env var moved, which output was modified outside
  kiln. No more "why did CI rebuild the world?"
- **Parallel DAG scheduling.** Independent targets run concurrently
  (`-j N`), failures block only their dependents, and `--keep-going`
  finishes everything that can still finish. Failed targets are never
  cached and their partial outputs are deleted.

## Run it (2 minutes)

```bash
cd kiln
./demo.sh
```

The demo copies `examples/report` (a five-target data pipeline: raw CSV
to cleaned CSV to stats to report to bundle, plus an independent banner
target) to a temp directory and walks through a cold build, a no-op
rebuild, a comment-only edit saved by early cutoff, a real data change,
an env-var change, and output tampering.

Or drive it yourself:

```bash
cp -r examples/report /tmp/report
python3 -m kiln -C /tmp/report build          # cold build, 5 targets
python3 -m kiln -C /tmp/report build          # 0 built, 5 clean
echo "# a comment" >> /tmp/report/data/raw.csv
python3 -m kiln -C /tmp/report build          # 1 built (clean), 4 clean: early cutoff
python3 -m kiln -C /tmp/report explain clean  # why would clean rebuild?
python3 -m kiln -C /tmp/report graph          # the DAG, deps first
python3 -m kiln -C /tmp/report status         # clean/dirty per target, with reasons
```

## Config

A project is a `kiln.toml` next to your files:

```toml
[[target]]
name = "stats"
cmd = ["python3", "scripts/stats.py", "{input}", "{output}"]
inputs = ["build/cleaned.csv", "scripts/stats.py"]  # paths or globs
outputs = ["build/stats.json"]
deps = ["clean"]        # targets that must finish first
env = ["REPORT_TITLE"]  # env vars whose values affect the result
```

`{input}` / `{output}` expand to the first input/output, `{inputs}` /
`{outputs}` expand to all of them as separate arguments. Scripts that
produce the output are listed as inputs, so editing a build script
rebuilds exactly what it feeds. Reading a file another target produces
without declaring the dependency is a config error, caught before
anything runs.

Commands: `build [targets...] [-j N] [--keep-going] [--dry-run] [-v]`,
`explain <target>`, `graph [--dot]`, `status`, `clean`. Building a named
target builds only it and its transitive dependencies.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

21 tests covering no-op rebuilds, touch-without-change, early cutoff,
change propagation, tamper detection, failure non-caching, cycle paths,
env tracking, glob inputs, subset builds, and dry-run semantics.

## How it works

For the full internals (fingerprint composition, why dirtiness is judged
after dependencies finish, the scheduler loop, state file format, what
the tests do and do not prove, and known limits), see
[ARCHITECTURE.md](ARCHITECTURE.md).

## What a recruiter should notice

This is the core correctness idea of Bazel and Nix (content addressing
plus early cutoff) implemented end to end, not a wrapper around one:
fingerprinting, lazy glob expansion after dependencies run, atomic state
persistence, parallel scheduling with failure isolation, and a
diff-based explainer. The design choices are the point, and each one is
documented with the failure it prevents. It is also genuinely usable:
point it at any file pipeline and it will rebuild exactly what changed.
