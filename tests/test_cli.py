"""Tests for the `crap` command line. Run: make test"""

import contextlib
import re
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from crap_score import cli  # noqa: E402

SWIFT = """func simple() -> Int {
    return 1
}
func branchy(a: Bool, b: Bool) -> Int {
    if a { return 1 }
    if b { return 2 }
    return a && b ? 3 : 4
}
"""


def region(l1, c1, l2, c2, count):
    return [l1, c1, l2, c2, count, 0, 0, 0]


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.realpath(self._tmp.name)
        os.makedirs(os.path.join(self.root, "Sources", "App"))
        os.makedirs(os.path.join(self.root, "Sources", "Other"))
        self.src = os.path.join(self.root, "Sources", "App", "A.swift")
        with open(self.src, "w") as f:
            f.write(SWIFT)
        other = os.path.join(self.root, "Sources", "Other", "B.swift")
        with open(other, "w") as f:
            f.write(SWIFT)
        self.other = other
        self.write_export(branchy_covered=True)

    def write_export(self, branchy_covered):
        hit = 1 if branchy_covered else 0
        functions = [
            {"name": "simple", "count": 1, "filenames": [self.src], "regions": [region(1, 22, 3, 2, 1)]},
            {"name": "branchy", "count": hit, "filenames": [self.src], "regions": [region(4, 38, 8, 2, hit)]},
            {"name": "other", "count": 0, "filenames": [self.other], "regions": [region(4, 38, 8, 2, 0)]},
        ]
        os.makedirs(os.path.join(self.root, ".crap"), exist_ok=True)
        with open(os.path.join(self.root, ".crap", "coverage.json"), "w") as f:
            json.dump({"data": [{"functions": functions}]}, f)

    def write_config(self, text):
        with open(os.path.join(self.root, ".crap.toml"), "w") as f:
            f.write(text)

    def crap(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def read(self, *parts):
        with open(os.path.join(self.root, *parts)) as f:
            return f.read()

    def test_baseline_then_check_passes_and_regression_fails(self):
        self.write_config('name = "Demo"\nsource_roots = ["Sources/App"]\nthreshold = 6\n')
        sub = os.path.join(self.root, "Sources", "App")  # config is found from a subdirectory
        code, out, _ = self.crap("baseline", "-C", sub, "--silent")
        self.assertEqual(code, 0, out)
        base = json.loads(self.read(".crap", "baseline.json"))
        self.assertEqual(base["project"], "Demo")
        self.assertEqual(sorted(f["name"] for f in base["functions"]), ["branchy", "simple"])
        html = self.read(".crap", "baseline.html")
        self.assertIn("<title>CRAP report · Demo</title>", html)
        self.assertIn("Sources/App · generated", html)
        self.assertEqual(re.findall(r"%%\w+%%", html), [])

        self.assertEqual(self.crap("check", "-C", sub, "--silent")[0], 0)
        self.assertTrue(os.path.exists(os.path.join(self.root, ".crap", "report.html")))

        self.write_export(branchy_covered=False)  # branchy: cx 5, 0% -> 30 > 6, worse than baseline
        code, out, _ = self.crap("check", "-C", sub)
        self.assertEqual(code, 1)
        self.assertIn("WORSE", out)
        self.assertEqual(self.crap("report", "-C", sub, "--silent")[0], 0)

    def test_crap_dir_ignores_everything_but_the_baseline(self):
        self.assertEqual(self.crap("baseline", "-C", self.root, "--silent")[0], 0)
        ignore = self.read(".crap", ".gitignore").splitlines()
        self.assertEqual(ignore[1:], ["*", "!.gitignore", "!baseline.json"])
        with open(os.path.join(self.root, ".crap", ".gitignore"), "w") as f:
            f.write("mine\n")
        self.assertEqual(self.crap("report", "-C", self.root, "--silent")[0], 0)
        self.assertEqual(self.read(".crap", ".gitignore"), "mine\n")  # never overwritten
        out = os.path.join(self.root, "out")
        self.assertEqual(self.crap("report", "-C", self.root, "--silent", "--report-dir", out)[0], 0)
        self.assertFalse(os.path.exists(os.path.join(out, ".gitignore")))  # not ours to manage

    def test_command_line_overrides_config(self):
        self.write_config('source_roots = ["Sources/App"]\nthreshold = 6\n')
        code, _, _ = self.crap("report", "-C", self.root, "--silent", "--source-root", "Sources",
                               "--report-dir", "out", "--threshold", "100")
        self.assertEqual(code, 0)
        data = json.loads(self.read("out", "report.json"))
        self.assertEqual(data["threshold"], 100.0)
        self.assertEqual(len(data["functions"]), 3)
        self.assertEqual(data["project"], os.path.basename(self.root))

    def test_check_without_baseline_is_a_usage_error(self):
        code, _, err = self.crap("check", "-C", self.root, "--silent")
        self.assertEqual(code, 2)
        self.assertIn("crap baseline", err)

    def test_missing_export_runs_the_coverage_command(self):
        os.remove(os.path.join(self.root, ".crap", "coverage.json"))
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 2)
        self.assertIn("coverage_command", err)
        code, _, err = self.crap("report", "-C", self.root, "--silent", "--recompute")
        self.assertEqual(code, 2)
        self.assertIn("--recompute needs", err)

        export = os.path.join(self.root, ".crap", "coverage.json")
        command = f"{sys.executable} -c \"import json; json.dump({{'data': [{{'functions': []}}]}}, open('{export}', 'w'))\""
        code, out, _ = self.crap("report", "-C", self.root, "--silent", "--coverage-command", command)
        self.assertEqual(code, 0, out)
        self.assertIn("Gathering coverage", out)

        code, _, err = self.crap("report", "-C", self.root, "--silent", "--recompute", "--coverage-command", "true")
        self.assertEqual(code, 0)  # export still present from the previous run
        os.remove(export)
        code, _, err = self.crap("report", "-C", self.root, "--silent", "--coverage-command", "false")
        self.assertEqual(code, 2)
        self.assertIn("left no", err)

    def test_bad_config(self):
        self.write_config("treshold = 6\n")
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 2)
        self.assertIn("unknown setting(s): treshold", err)
        self.write_config("threshold = [\n")
        self.assertEqual(self.crap("report", "-C", self.root, "--silent")[0], 2)
        self.write_config('threshold = "x"\n')
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 2)
        self.assertIn("threshold must be a number", err)

    def test_explicit_config_and_string_source_root(self):
        cfg = os.path.join(self.root, "custom.toml")
        with open(cfg, "w") as f:
            f.write('source_roots = "Sources/Other"\n')
        self.assertEqual(self.crap("report", "--config", cfg, "--silent")[0], 0)
        data = json.loads(self.read(".crap", "report.json"))
        self.assertEqual([f["name"] for f in data["functions"]], ["other"])

    def test_coverage_py_report_is_detected(self):
        os.makedirs(os.path.join(self.root, "src"))
        with open(os.path.join(self.root, "src", "m.py"), "w") as f:
            f.write("def f(a):\n    if a:\n        return 1\n    return 2\n")
        report = {"meta": {"format": 3}, "files": {"src/m.py": {
            "executed_lines": [1, 2, 3], "missing_lines": [4],
        }}}
        with open(os.path.join(self.root, "cov.json"), "w") as f:
            json.dump(report, f)
        self.write_config('source_roots = ["src"]\nexport_json = "cov.json"\n')
        code, out, _ = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 0, out)
        data = json.loads(self.read(".crap", "report.json"))
        self.assertEqual([(f["name"], f["complexity"], f["coverage"]) for f in data["functions"]],
                         [("f", 2, 66.7)])
        self.assertIn("coverage.py", self.read(".crap", "report.html"))

    def test_unreadable_export_is_a_usage_error(self):
        with open(os.path.join(self.root, ".crap", "coverage.json"), "w") as f:
            f.write("{")
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 2)
        self.assertIn("cannot read coverage export", err)

    def test_init_writes_a_loadable_template_once(self):
        code, out, _ = self.crap("init", "-C", self.root)
        self.assertEqual(code, 0)
        with open(os.path.join(self.root, ".crap.toml"), "rb") as f:
            loaded = cli.tomllib.load(f)
        self.assertTrue(set(loaded) <= set(cli.DEFAULTS))
        self.assertEqual(self.crap("init", "-C", self.root)[0], 2)

    def test_baseline_prints_the_summary_unless_silent(self):
        code, out, _ = self.crap("baseline", "-C", self.root)
        self.assertEqual(code, 0)
        self.assertIn("CRAP SCORE RISK ANALYSIS", out)
        self.assertNotIn("BASELINE:", out)
        self.assertEqual(out.splitlines()[-1], "Saved CRAP HTML: " + os.path.join(self.root, ".crap", "baseline.html"))

    def test_help_points_to_command_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["--help"])
        self.assertIn("crap check --help", out.getvalue())

    def test_saved_paths_are_printed_last(self):
        self.crap("baseline", "-C", self.root, "--silent")
        for command in ("check", "report"):
            code, out, _ = self.crap(command, "-C", self.root)
            self.assertEqual(code, 0)
            lines = out.splitlines()
            self.assertTrue(lines[-2].startswith("Saved CRAP JSON: "), out)
            self.assertTrue(lines[-1].startswith("Saved CRAP HTML: "), out)
            self.assertLess(out.index("CRAP SCORE RISK ANALYSIS"), out.index("Saved CRAP JSON"))

    def test_report_is_announced_even_without_a_baseline(self):
        code, out, err = self.crap("check", "-C", self.root, "--silent")
        self.assertEqual(code, 2)
        self.assertIn("Saved CRAP JSON: ", out)
        self.assertIn("baseline not found", err)


if __name__ == "__main__":
    unittest.main()
