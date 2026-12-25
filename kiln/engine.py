"""kiln: a content-addressed incremental build engine.

The core idea, borrowed from Bazel and Shake and shrunk to fit in one
readable file: a target is dirty when the *contents* of everything it
depends on changed, never when a timestamp moved. Each target gets a
fingerprint over its command line, its declared environment variables,
the hashes of its input files, and the hashes of its dependencies'
outputs. If the fingerprint matches the last successful build and the
outputs on disk still hash to what that build produced, the target is
skipped.

Because dependency *output* hashes (not "did the dependency run") feed
the fingerprint, kiln gets early cutoff for free: if a dependency
rebuilds but produces byte-identical output (a comment-only edit, a
reformatted source file), everything downstream stays clean.

Standard library only. No daemon, no network, no API keys.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tomllib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

STATE_DIR = ".kiln"
STATE_FILE = "state.json"
CONFIG_FILE = "kiln.toml"


class KilnError(Exception):
    """A user-facing error: bad config, cycle, missing input, and so on."""


@dataclass
class Target:
    name: str
    cmd: list[str]
    inputs: list[str] = field(default_factory=list)   # paths or globs, relative to root
    outputs: list[str] = field(default_factory=list)  # paths relative to root
    deps: list[str] = field(default_factory=list)     # other target names
    env: list[str] = field(default_factory=list)      # env vars that affect the build


@dataclass
class TargetResult:
    name: str
    status: str  # built | skipped | failed | blocked | would-build | may-build
    reasons: list[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None


@dataclass
class BuildReport:
    results: dict[str, TargetResult]

    @property
    def ok(self) -> bool:
        return all(r.status not in ("failed", "blocked") for r in self.results.values())

    def names(self, status: str) -> list[str]:
        return sorted(n for n, r in self.results.items() if r.status == status)


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_json(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Engine:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.targets: dict[str, Target] = {}
        self._load_config()
        self._validate_graph()
        self.state: dict = self._load_state()

    # ------------------------------------------------------------------
    # Config and graph validation
    # ------------------------------------------------------------------

    def _load_config(self) -> None:
        config_path = self.root / CONFIG_FILE
        if not config_path.exists():
            raise KilnError(f"no {CONFIG_FILE} found in {self.root}")
        with open(config_path, "rb") as fh:
            try:
                raw = tomllib.load(fh)
            except tomllib.TOMLDecodeError as exc:
                raise KilnError(f"{CONFIG_FILE} is not valid TOML: {exc}") from exc
        entries = raw.get("target", [])
        if not isinstance(entries, list):
            raise KilnError("[[target]] must be a list of tables")
        known = {"name", "cmd", "inputs", "outputs", "deps", "env"}
        for entry in entries:
            if not isinstance(entry, dict):
                raise KilnError(f"every [[target]] must be a table: {entry!r}")
            # A typo like `input = [...]` would otherwise be ignored and
            # the target would never rebuild when its inputs change.
            unknown = sorted(set(entry) - known)
            if unknown:
                raise KilnError(
                    f"target {entry.get('name')!r} has unknown key(s) "
                    f"{', '.join(unknown)}; known keys are {', '.join(sorted(known))}"
                )
            name = entry.get("name")
            cmd = entry.get("cmd")
            if not isinstance(name, str) or not name:
                raise KilnError(f"every [[target]] needs a name: {entry!r}")
            if (
                not isinstance(cmd, list)
                or not cmd
                or not all(isinstance(part, str) for part in cmd)
            ):
                raise KilnError(
                    f"target {name!r} needs a non-empty cmd list of strings"
                )
            if name in self.targets:
                raise KilnError(f"duplicate target name: {name}")
            fields = {}
            for key in ("inputs", "outputs", "deps", "env"):
                value = entry.get(key, [])
                if not isinstance(value, list) or not all(
                    isinstance(item, str) for item in value
                ):
                    raise KilnError(f"target {name!r}: {key} must be a list of strings")
                fields[key] = list(value)
            for key in ("inputs", "outputs"):
                for value in fields[key]:
                    self._check_project_path(name, key, value)
            self.targets[name] = Target(name=name, cmd=list(cmd), **fields)
        if not self.targets:
            raise KilnError(f"{CONFIG_FILE} declares no [[target]] entries")

    @staticmethod
    def _check_project_path(name: str, key: str, value: str) -> None:
        # Inputs and outputs are documented as relative to the project
        # root. An absolute path or one that climbs out with ".." would
        # let build overwrite, and clean delete, files outside the
        # project, so reject both at config load instead of trusting
        # every later path join to stay inside.
        if not value or Path(value).is_absolute():
            raise KilnError(
                f"target {name!r}: {key} path {value!r} must be relative "
                "to the project root"
            )
        depth = 0
        for part in Path(value).parts:
            if part == "..":
                depth -= 1
                if depth < 0:
                    raise KilnError(
                        f"target {name!r}: {key} path {value!r} escapes "
                        "the project root"
                    )
            elif part != ".":
                depth += 1
        if depth == 0:
            raise KilnError(
                f"target {name!r}: {key} path {value!r} must name a file "
                "inside the project root"
            )

    def _validate_graph(self) -> None:
        # Every dep must exist, every output must have exactly one producer,
        # and a literal input produced by another target must be a declared
        # dep (otherwise the scheduler could read it before it is built).
        producer: dict[str, str] = {}
        for target in self.targets.values():
            for dep in target.deps:
                if dep not in self.targets:
                    raise KilnError(f"target {target.name!r} depends on unknown target {dep!r}")
            for out in target.outputs:
                if out in producer:
                    raise KilnError(
                        f"output {out!r} is produced by both {producer[out]!r} and {target.name!r}"
                    )
                producer[out] = target.name
        for target in self.targets.values():
            for inp in target.inputs:
                owner = producer.get(inp)
                if owner == target.name:
                    # The fingerprint would hash the output as an input,
                    # so the target could never be clean, and a failed
                    # run would delete its own input.
                    raise KilnError(
                        f"target {target.name!r} reads its own output {inp!r}"
                    )
                if owner and owner != target.name and owner not in target.deps:
                    raise KilnError(
                        f"target {target.name!r} reads {inp!r}, which is produced by "
                        f"{owner!r}, but does not declare it in deps"
                    )
        cycle = self._find_cycle()
        if cycle:
            raise KilnError("dependency cycle: " + " -> ".join(cycle))

    def _find_cycle(self) -> list[str] | None:
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {name: WHITE for name in self.targets}
        stack: list[str] = []

        def visit(name: str) -> list[str] | None:
            color[name] = GRAY
            stack.append(name)
            for dep in self.targets[name].deps:
                if color[dep] == GRAY:
                    return stack[stack.index(dep):] + [dep]
                if color[dep] == WHITE:
                    found = visit(dep)
                    if found:
                        return found
            stack.pop()
            color[name] = BLACK
            return None

        for name in self.targets:
            if color[name] == WHITE:
                found = visit(name)
                if found:
                    return found
        return None

    def topo_order(self, roots: list[str] | None = None) -> list[str]:
        """Dependencies before dependents, restricted to roots + their deps."""
        wanted: set[str] = set()

        def collect(name: str) -> None:
            if name not in self.targets:
                raise KilnError(f"unknown target: {name!r}")
            if name in wanted:
                return
            wanted.add(name)
            for dep in self.targets[name].deps:
                collect(dep)

        for name in roots or list(self.targets):
            collect(name)

        order: list[str] = []
        done: set[str] = set()

        def emit(name: str) -> None:
            if name in done:
                return
            done.add(name)
            for dep in sorted(self.targets[name].deps):
                emit(dep)
            order.append(name)

        for name in sorted(wanted):
            emit(name)
        return order

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def _state_path(self) -> Path:
        return self.root / STATE_DIR / STATE_FILE

    def _load_state(self) -> dict:
        path = self._state_path()
        if not path.exists():
            return {}
        try:
            state = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            # A corrupt state file should cost one full rebuild, not a crash.
            return {}
        # Valid JSON with the wrong shape (hand-edited, or written by an
        # older kiln) is just as corrupt: drop entries dirty_reasons
        # could not read instead of crashing on a missing key.
        if not isinstance(state, dict):
            return {}
        return {
            name: saved
            for name, saved in state.items()
            if self._state_entry_is_usable(saved)
        }

    @staticmethod
    def _state_entry_is_usable(saved) -> bool:
        # dirty_reasons indexes into every component, so an entry with
        # the right keys but wrong types (env as a list, inputs as a
        # list) crashes there. Check the shapes components() writes.
        if not isinstance(saved, dict):
            return False
        comps = saved.get("components")
        hashes = saved.get("output_hashes")
        if not isinstance(comps, dict) or not isinstance(hashes, dict):
            return False
        if not {"cmd", "env", "inputs", "dep_outputs"} <= set(comps):
            return False

        def str_map(value, allow_none=False):
            return isinstance(value, dict) and all(
                isinstance(k, str)
                and (isinstance(v, str) or (allow_none and v is None))
                for k, v in value.items()
            )

        return (
            isinstance(comps["cmd"], list)
            and all(isinstance(part, str) for part in comps["cmd"])
            and str_map(comps["env"], allow_none=True)
            and str_map(comps["inputs"])
            and isinstance(comps["dep_outputs"], dict)
            and all(
                isinstance(dep, str) and str_map(outputs, allow_none=True)
                for dep, outputs in comps["dep_outputs"].items()
            )
            and str_map(hashes)
        )

    def _save_state(self) -> None:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        os.replace(tmp, path)  # atomic: a killed build never corrupts state

    # ------------------------------------------------------------------
    # Fingerprints and dirtiness
    # ------------------------------------------------------------------

    def expand_inputs(self, target: Target) -> list[str]:
        """Resolve input globs against the current filesystem.

        Called lazily, after dependencies have run, so a glob can match
        files a dependency just produced.
        """
        resolved: list[str] = []
        for pattern in target.inputs:
            if any(ch in pattern for ch in "*?["):
                matches = sorted(
                    str(p.relative_to(self.root))
                    for p in self.root.glob(pattern)
                    if p.is_file()
                )
                if not matches:
                    raise KilnError(
                        f"target {target.name!r}: input glob {pattern!r} matched no files"
                    )
                resolved.extend(matches)
            else:
                if not (self.root / pattern).is_file():
                    raise KilnError(
                        f"target {target.name!r}: input {pattern!r} does not exist"
                    )
                resolved.append(pattern)
        # Dedupe, keep sorted order so fingerprints are stable.
        return sorted(set(resolved))

    def components(self, target: Target) -> dict:
        """Everything that determines whether a target must rebuild."""
        inputs = {rel: hash_file(self.root / rel) for rel in self.expand_inputs(target)}
        dep_outputs = {}
        for dep in target.deps:
            dep_outputs[dep] = {
                out: hash_file(self.root / out) if (self.root / out).is_file() else None
                for out in self.targets[dep].outputs
            }
        return {
            "cmd": target.cmd,
            "env": {key: os.environ.get(key) for key in target.env},
            "inputs": inputs,
            "dep_outputs": dep_outputs,
        }

    def dirty_reasons(self, target: Target, comps: dict | None = None) -> list[str]:
        """Human-readable reasons this target would rebuild. Empty = clean."""
        comps = comps if comps is not None else self.components(target)
        saved = self.state.get(target.name)
        if saved is None:
            return ["never built (no recorded state)"]
        reasons: list[str] = []
        old = saved["components"]
        if old["cmd"] != comps["cmd"]:
            reasons.append(f"command changed: {old['cmd']} -> {comps['cmd']}")
        for key in sorted(set(old["env"]) | set(comps["env"])):
            if old["env"].get(key) != comps["env"].get(key):
                reasons.append(f"env {key} changed: {old['env'].get(key)!r} -> {comps['env'].get(key)!r}")
        for rel in sorted(set(old["inputs"]) | set(comps["inputs"])):
            if rel not in old["inputs"]:
                reasons.append(f"input added: {rel}")
            elif rel not in comps["inputs"]:
                reasons.append(f"input removed: {rel}")
            elif old["inputs"][rel] != comps["inputs"][rel]:
                reasons.append(f"input changed: {rel}")
        for dep in sorted(set(old["dep_outputs"]) | set(comps["dep_outputs"])):
            if old["dep_outputs"].get(dep) != comps["dep_outputs"].get(dep):
                reasons.append(f"dependency output changed: {dep}")
        for out in target.outputs:
            path = self.root / out
            if not path.is_file():
                reasons.append(f"output missing: {out}")
            elif saved["output_hashes"].get(out) != hash_file(path):
                reasons.append(f"output modified outside kiln: {out}")
        return reasons

    # ------------------------------------------------------------------
    # Building
    # ------------------------------------------------------------------

    def _expand_cmd(self, target: Target, inputs: list[str]) -> list[str]:
        argv: list[str] = []
        for part in target.cmd:
            if part == "{inputs}":
                argv.extend(inputs)
            elif part == "{outputs}":
                argv.extend(target.outputs)
            else:
                argv.append(
                    part.replace("{input}", inputs[0] if inputs else "")
                        .replace("{output}", target.outputs[0] if target.outputs else "")
                )
        return argv

    def _run_target(self, target: Target, comps: dict) -> TargetResult:
        inputs = sorted(comps["inputs"])
        for out in target.outputs:
            (self.root / out).parent.mkdir(parents=True, exist_ok=True)
        argv = self._expand_cmd(target, inputs)
        try:
            proc = subprocess.run(
                argv, cwd=self.root, capture_output=True, text=True,
                env=os.environ.copy(),
            )
        except OSError as exc:
            # A missing or non-executable command is a failed target, not
            # a crash that takes the whole build (and its report) down.
            for out in target.outputs:
                (self.root / out).unlink(missing_ok=True)
            self.state.pop(target.name, None)
            return TargetResult(
                target.name, "failed",
                stderr=f"could not run {argv[0]!r}: {exc.strerror or exc}",
            )
        if proc.returncode != 0:
            # Never cache a failure, and never leave half-written outputs
            # behind for a later run to mistake for real artifacts.
            for out in target.outputs:
                (self.root / out).unlink(missing_ok=True)
            self.state.pop(target.name, None)
            return TargetResult(
                target.name, "failed", stdout=proc.stdout,
                stderr=proc.stderr, returncode=proc.returncode,
            )
        missing = [out for out in target.outputs if not (self.root / out).is_file()]
        if missing:
            self.state.pop(target.name, None)
            return TargetResult(
                target.name, "failed", stdout=proc.stdout,
                stderr=f"command succeeded but did not produce: {', '.join(missing)}",
                returncode=proc.returncode,
            )
        self.state[target.name] = {
            "fingerprint": hash_json(comps),
            "components": comps,
            "output_hashes": {out: hash_file(self.root / out) for out in target.outputs},
        }
        return TargetResult(
            target.name, "built", stdout=proc.stdout,
            stderr=proc.stderr, returncode=proc.returncode,
        )

    def build(
        self,
        roots: list[str] | None = None,
        jobs: int = 4,
        keep_going: bool = False,
        dry_run: bool = False,
    ) -> BuildReport:
        order = self.topo_order(roots)
        if dry_run:
            return self._dry_run(order)

        results: dict[str, TargetResult] = {}
        pending = set(order)
        running: dict = {}  # future -> name
        failed = False

        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            while pending or running:
                # Start everything whose deps finished successfully.
                # Dirtiness is judged here, after deps ran, which is what
                # makes early cutoff work.
                progressed = True
                while progressed and not (failed and not keep_going):
                    progressed = False
                    for name in sorted(pending):
                        target = self.targets[name]
                        if not all(
                            d in results and results[d].status in ("built", "skipped")
                            for d in target.deps
                        ):
                            continue
                        pending.discard(name)
                        progressed = True
                        try:
                            comps = self.components(target)
                        except KilnError as exc:
                            # A missing input or an empty glob is this
                            # target failing, with dependents blocked.
                            # Letting it escape would crash the whole
                            # build and lose the report for targets
                            # that already finished.
                            results[name] = TargetResult(
                                name, "failed", reasons=[str(exc)],
                                stderr=str(exc),
                            )
                            failed = True
                            continue
                        reasons = self.dirty_reasons(target, comps)
                        if not reasons:
                            results[name] = TargetResult(name, "skipped")
                        else:
                            future = pool.submit(self._run_target, target, comps)
                            running[future] = (name, reasons)
                if not running:
                    break
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    name, reasons = running.pop(future)
                    result = future.result()
                    result.reasons = reasons
                    results[name] = result
                    if result.status == "failed":
                        failed = True
                    self._save_state()  # persist progress even if a later target fails

        for name in pending:
            results[name] = TargetResult(name, "blocked", reasons=["a dependency failed"])
        self._save_state()
        return BuildReport(results)

    def _dry_run(self, order: list[str]) -> BuildReport:
        results: dict[str, TargetResult] = {}
        dirty: set[str] = set()
        for name in order:
            target = self.targets[name]
            try:
                reasons = self.dirty_reasons(target)
            except KilnError:
                # Inputs may not exist yet because a dep has not run.
                reasons = ["inputs not present yet (dependency has not run)"]
            if reasons:
                dirty.add(name)
                results[name] = TargetResult(name, "would-build", reasons=reasons)
            elif any(dep in dirty for dep in target.deps):
                # Clean on current disk state, but a dep rebuild could
                # change its outputs. Early cutoff may still save it.
                dirty.add(name)
                results[name] = TargetResult(
                    name, "may-build",
                    reasons=["clean now, but a dependency will rebuild"],
                )
            else:
                results[name] = TargetResult(name, "skipped")
        return BuildReport(results)

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------

    def clean(self) -> list[str]:
        removed = []
        for target in self.targets.values():
            for out in target.outputs:
                path = self.root / out
                if path.exists():
                    path.unlink()
                    removed.append(out)
        state = self._state_path()
        if state.exists():
            state.unlink()
            removed.append(f"{STATE_DIR}/{STATE_FILE}")
        self.state = {}
        return removed
