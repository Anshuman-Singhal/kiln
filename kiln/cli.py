"""Command line interface for kiln."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .engine import Engine, KilnError

MARKS = {
    "built": "built  ",
    "skipped": "clean  ",
    "failed": "FAILED ",
    "blocked": "blocked",
    "would-build": "would  ",
    "may-build": "maybe  ",
}


def _print_report(engine: Engine, report, order: list[str], verbose: bool) -> None:
    for name in order:
        result = report.results[name]
        line = f"[{MARKS[result.status]}] {name}"
        if result.reasons and result.status in ("built", "would-build", "may-build", "blocked"):
            line += f"  ({'; '.join(result.reasons)})"
        print(line)
        if verbose and result.stdout.strip():
            print("    " + result.stdout.strip().replace("\n", "\n    "))
        if result.status == "failed":
            detail = (result.stderr or result.stdout).strip()
            if detail:
                print("    " + detail.replace("\n", "\n    "))
    built = len(report.names("built")) + len(report.names("would-build"))
    clean = len(report.names("skipped"))
    failed = len(report.names("failed")) + len(report.names("blocked"))
    print(f"\n{built} built, {clean} clean, {failed} failed/blocked")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kiln",
        description="Content-addressed incremental builds. Dirtiness is decided "
                    "by file contents, never timestamps.",
    )
    parser.add_argument("-C", "--directory", default=".",
                        help="project directory containing kiln.toml (default: .)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="build targets (default: all)")
    p_build.add_argument("targets", nargs="*")
    p_build.add_argument("-j", "--jobs", type=int, default=4,
                         help="parallel workers (default: 4)")
    p_build.add_argument("--keep-going", action="store_true",
                         help="keep building independent targets after a failure")
    p_build.add_argument("--dry-run", action="store_true",
                         help="show what would rebuild, and why, without running anything")
    p_build.add_argument("-v", "--verbose", action="store_true",
                         help="show command output for built targets")

    p_explain = sub.add_parser("explain", help="why would this target rebuild?")
    p_explain.add_argument("target")

    p_graph = sub.add_parser("graph", help="print the dependency graph")
    p_graph.add_argument("--dot", action="store_true", help="emit Graphviz DOT")

    sub.add_parser("status", help="one line per target: clean or dirty, and why")
    sub.add_parser("clean", help="delete all declared outputs and build state")

    args = parser.parse_args(argv)
    try:
        engine = Engine(Path(args.directory))

        if args.command == "build":
            roots = args.targets or None
            order = engine.topo_order(roots)
            report = engine.build(roots, jobs=args.jobs,
                                  keep_going=args.keep_going, dry_run=args.dry_run)
            _print_report(engine, report, order, args.verbose)
            return 0 if report.ok else 1

        if args.command == "explain":
            if args.target not in engine.targets:
                raise KilnError(f"unknown target: {args.target!r}")
            target = engine.targets[args.target]
            print(f"target:  {target.name}")
            print(f"cmd:     {' '.join(target.cmd)}")
            print(f"deps:    {', '.join(target.deps) or '(none)'}")
            print(f"outputs: {', '.join(target.outputs) or '(none)'}")
            reasons = engine.dirty_reasons(target)
            if not reasons:
                print("status:  clean (fingerprint matches, outputs untouched)")
            else:
                print("status:  dirty")
                for reason in reasons:
                    print(f"  - {reason}")
            return 0

        if args.command == "graph":
            if args.dot:
                print("digraph kiln {")
                for target in engine.targets.values():
                    for dep in target.deps:
                        print(f'  "{dep}" -> "{target.name}";')
                print("}")
            else:
                for name in engine.topo_order():
                    deps = engine.targets[name].deps
                    print(f"{name}" + (f"  <-  {', '.join(deps)}" if deps else ""))
            return 0

        if args.command == "status":
            for name in engine.topo_order():
                try:
                    reasons = engine.dirty_reasons(engine.targets[name])
                except KilnError as exc:
                    reasons = [str(exc)]
                if reasons:
                    print(f"[dirty] {name}: {'; '.join(reasons)}")
                else:
                    print(f"[clean] {name}")
            return 0

        if args.command == "clean":
            removed = engine.clean()
            for path in removed:
                print(f"removed {path}")
            print(f"{len(removed)} file(s) removed")
            return 0

    except KilnError as exc:
        print(f"kiln: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
