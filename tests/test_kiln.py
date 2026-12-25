"""Tests for kiln. Run: python3 -m unittest discover -s tests -v"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kiln import Engine, KilnError  # noqa: E402

COPY = 'import shutil,sys; shutil.copyfile(sys.argv[1], sys.argv[2])'
UPPER = 'import sys; open(sys.argv[2],"w").write(open(sys.argv[1]).read().upper())'
STRIP_COMMENTS = (
    'import sys; lines=[l for l in open(sys.argv[1]) if not l.startswith("#")];'
    ' open(sys.argv[2],"w").write("".join(lines))'
)


def write_project(root: Path, config: str, files: dict[str, str]) -> Path:
    (root / "kiln.toml").write_text(config)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


PIPELINE = f"""
[[target]]
name = "a"
cmd = ["python3", "-c", '{STRIP_COMMENTS}', "{{input}}", "{{output}}"]
inputs = ["src.txt"]
outputs = ["build/a.txt"]

[[target]]
name = "b"
cmd = ["python3", "-c", '{UPPER}', "{{input}}", "{{output}}"]
inputs = ["build/a.txt"]
outputs = ["build/b.txt"]
deps = ["a"]
"""


class KilnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, config=PIPELINE, files=None):
        write_project(self.root, config, files or {"src.txt": "hello\n"})
        return Engine(self.root)

    def test_first_build_then_noop(self):
        engine = self.engine()
        report = engine.build()
        self.assertEqual(report.names("built"), ["a", "b"])
        self.assertEqual((self.root / "build/b.txt").read_text(), "HELLO\n")
        # A fresh Engine (new process equivalent) sees everything clean,
        # even though file mtimes are whatever they are.
        report = Engine(self.root).build()
        self.assertEqual(report.names("skipped"), ["a", "b"])

    def test_touch_without_content_change_is_clean(self):
        engine = self.engine()
        engine.build()
        os.utime(self.root / "src.txt", (2_000_000_000, 2_000_000_000))
        report = Engine(self.root).build()
        self.assertEqual(report.names("built"), [])

    def test_early_cutoff(self):
        engine = self.engine()
        engine.build()
        # Comment-only edit: a rebuilds, produces identical output,
        # so b must not rebuild.
        (self.root / "src.txt").write_text("# note\nhello\n")
        report = Engine(self.root).build()
        self.assertEqual(report.names("built"), ["a"])
        self.assertEqual(report.names("skipped"), ["b"])

    def test_real_change_propagates(self):
        engine = self.engine()
        engine.build()
        (self.root / "src.txt").write_text("goodbye\n")
        report = Engine(self.root).build()
        self.assertEqual(report.names("built"), ["a", "b"])
        self.assertEqual((self.root / "build/b.txt").read_text(), "GOODBYE\n")

    def test_tampered_output_is_detected(self):
        engine = self.engine()
        engine.build()
        (self.root / "build/b.txt").write_text("tampered\n")
        reasons = Engine(self.root).dirty_reasons(Engine(self.root).targets["b"])
        self.assertTrue(any("modified outside kiln" in r for r in reasons))
        report = Engine(self.root).build()
        self.assertEqual(report.names("built"), ["b"])

    def test_missing_output_rebuilds_only_owner(self):
        engine = self.engine()
        engine.build()
        (self.root / "build/a.txt").unlink()
        report = Engine(self.root).build()
        # a rebuilds byte-identically, so early cutoff saves b.
        self.assertEqual(report.names("built"), ["a"])

    def test_failure_is_not_cached_and_blocks_dependents(self):
        config = """
[[target]]
name = "bad"
cmd = ["python3", "-c", "import sys; sys.exit(3)"]
inputs = ["src.txt"]
outputs = ["build/bad.txt"]

[[target]]
name = "down"
cmd = ["python3", "-c", "pass"]
deps = ["bad"]
outputs = ["build/down.txt"]
"""
        engine = self.engine(config)
        report = engine.build()
        self.assertFalse(report.ok)
        self.assertEqual(report.names("failed"), ["bad"])
        self.assertEqual(report.names("blocked"), ["down"])
        self.assertNotIn("bad", Engine(self.root).state)

    def test_missing_executable_fails_target_not_build(self):
        config = """
[[target]]
name = "bad"
cmd = ["definitely-not-a-real-binary-xyz"]
outputs = ["build/bad.txt"]

[[target]]
name = "down"
cmd = ["python3", "-c", "pass"]
deps = ["bad"]
outputs = ["build/down.txt"]
"""
        engine = self.engine(config)
        report = engine.build()
        self.assertFalse(report.ok)
        self.assertEqual(report.names("failed"), ["bad"])
        self.assertEqual(report.names("blocked"), ["down"])
        self.assertIn("could not run", report.results["bad"].stderr)
        self.assertNotIn("bad", Engine(self.root).state)

    def test_missing_input_fails_target_not_build(self):
        config = """
[[target]]
name = "a"
cmd = ["true"]
inputs = ["nope.txt"]
outputs = ["build/a.txt"]

[[target]]
name = "down"
cmd = ["true"]
deps = ["a"]
outputs = ["build/down.txt"]

[[target]]
name = "free"
cmd = ["python3", "-c", "open('build/free.txt','w').write('ok')"]
outputs = ["build/free.txt"]
"""
        engine = self.engine(config)
        report = engine.build(keep_going=True)
        self.assertFalse(report.ok)
        self.assertEqual(report.names("failed"), ["a"])
        self.assertEqual(report.names("blocked"), ["down"])
        self.assertEqual(report.names("built"), ["free"])
        self.assertIn("does not exist", report.results["a"].stderr)

    def test_cycle_is_reported_with_path(self):
        config = """
[[target]]
name = "x"
cmd = ["true"]
deps = ["y"]

[[target]]
name = "y"
cmd = ["true"]
deps = ["x"]
"""
        with self.assertRaises(KilnError) as ctx:
            self.engine(config)
        self.assertIn("x -> y -> x", str(ctx.exception))

    def test_undeclared_producer_dependency_is_an_error(self):
        config = f"""
[[target]]
name = "a"
cmd = ["python3", "-c", '{COPY}', "{{input}}", "{{output}}"]
inputs = ["src.txt"]
outputs = ["build/a.txt"]

[[target]]
name = "b"
cmd = ["python3", "-c", '{COPY}', "{{input}}", "{{output}}"]
inputs = ["build/a.txt"]
outputs = ["build/b.txt"]
"""
        with self.assertRaises(KilnError) as ctx:
            self.engine(config)
        self.assertIn("does not declare it in deps", str(ctx.exception))

    def test_unknown_config_key_is_an_error(self):
        # `input` instead of `inputs` used to be ignored, so the target
        # built once and never noticed its input changing.
        config = """
[[target]]
name = "a"
cmd = ["true"]
input = ["src.txt"]
outputs = ["build/a.txt"]
"""
        with self.assertRaises(KilnError) as ctx:
            self.engine(config)
        self.assertIn("unknown key(s) input", str(ctx.exception))

    def test_string_instead_of_list_is_an_error(self):
        config = """
[[target]]
name = "a"
cmd = ["true"]
inputs = "src.txt"
outputs = ["build/a.txt"]
"""
        with self.assertRaises(KilnError) as ctx:
            self.engine(config)
        self.assertIn("inputs must be a list of strings", str(ctx.exception))

    def test_paths_escaping_the_project_are_an_error(self):
        # clean() deletes declared outputs, so "../outside.txt" used to
        # delete a file outside the project. Absolute paths had the
        # same problem.
        for outputs in ('["../outside.txt"]', '["/tmp/outside.txt"]',
                        '["build/../../outside.txt"]'):
            config = f"""
[[target]]
name = "a"
cmd = ["true"]
outputs = {outputs}
"""
            with self.assertRaises(KilnError):
                self.engine(config)
        config = """
[[target]]
name = "a"
cmd = ["true"]
inputs = ["../src.txt"]
outputs = ["build/a.txt"]
"""
        with self.assertRaises(KilnError) as ctx:
            self.engine(config)
        self.assertIn("escapes the project root", str(ctx.exception))

    def test_reading_own_output_is_an_error(self):
        config = """
[[target]]
name = "a"
cmd = ["true"]
inputs = ["build/a.txt"]
outputs = ["build/a.txt"]
"""
        with self.assertRaises(KilnError) as ctx:
            self.engine(config)
        self.assertIn("reads its own output", str(ctx.exception))

    def test_env_var_change_rebuilds(self):
        config = """
[[target]]
name = "a"
cmd = ["python3", "-c", "import os,sys; open(sys.argv[1],'w').write(os.environ.get('MODE',''))", "{output}"]
outputs = ["build/a.txt"]
env = ["MODE"]
"""
        engine = self.engine(config)
        os.environ["MODE"] = "fast"
        try:
            engine.build()
            os.environ["MODE"] = "slow"
            report = Engine(self.root).build()
            self.assertEqual(report.names("built"), ["a"])
            reasons = report.results["a"].reasons
            self.assertTrue(any("env MODE changed" in r for r in reasons))
        finally:
            os.environ.pop("MODE", None)

    def test_subset_build_only_builds_what_is_needed(self):
        engine = self.engine()
        report = engine.build(roots=["a"])
        self.assertEqual(sorted(report.results), ["a"])
        self.assertFalse((self.root / "build/b.txt").exists())

    def test_glob_inputs_and_new_file_detection(self):
        config = """
[[target]]
name = "cat"
cmd = ["python3", "-c", "import sys; open(sys.argv[-1],'w').write(''.join(open(f).read() for f in sys.argv[1:-1]))", "{inputs}", "{output}"]
inputs = ["parts/*.txt"]
outputs = ["build/all.txt"]
"""
        engine = self.engine(config, {"parts/one.txt": "1", "parts/two.txt": "2"})
        engine.build()
        self.assertEqual((self.root / "build/all.txt").read_text(), "12")
        (self.root / "parts/three.txt").write_text("3")
        reasons = Engine(self.root).dirty_reasons(Engine(self.root).targets["cat"])
        self.assertTrue(any("input added: parts/three.txt" in r for r in reasons))

    def test_dry_run_marks_downstream_as_may_build(self):
        engine = self.engine()
        engine.build()
        (self.root / "src.txt").write_text("changed\n")
        report = Engine(self.root).build(dry_run=True)
        self.assertEqual(report.results["a"].status, "would-build")
        self.assertEqual(report.results["b"].status, "may-build")

    def test_malformed_state_costs_a_rebuild_not_a_crash(self):
        engine = self.engine()
        engine.build()
        state = self.root / ".kiln" / "state.json"
        for bad in ('{"a": {"fingerprint": "x"}}', '["a"]', '{"a": 3}'):
            state.write_text(bad)
            report = Engine(self.root).build()
            self.assertEqual(report.names("built"), ["a", "b"])
        # Right keys, wrong types: env and inputs as lists used to
        # crash dirty_reasons with AttributeError / TypeError.
        state.write_text(
            '{"a": {"components": {"cmd": [], "env": ["MODE"],'
            ' "inputs": ["src.txt"], "dep_outputs": {}},'
            ' "output_hashes": {}}}'
        )
        report = Engine(self.root).build()
        self.assertEqual(report.names("built"), ["a", "b"])

    def test_clean_removes_outputs_and_state(self):
        engine = self.engine()
        engine.build()
        removed = engine.clean()
        self.assertIn("build/a.txt", removed)
        self.assertFalse((self.root / ".kiln/state.json").exists())


if __name__ == "__main__":
    unittest.main()
