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

    def test_stale_export_reruns_the_coverage_command(self):
        export = os.path.join(self.root, ".crap", "coverage.json")
        marker = os.path.join(self.root, "ran")
        command = f"{sys.executable} -c \"open('{marker}', 'w')\""
        os.utime(export, (1000, 1000))
        for path in (self.src, self.other):
            os.utime(path, (500, 500))
        code, out, _ = self.crap("report", "-C", self.root, "--silent", "--coverage-command", command)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(marker))  # sources older than the export: reused

        os.utime(self.src, (2000, 2000))
        code, out, _ = self.crap("report", "-C", self.root, "--silent", "--coverage-command", command)
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.exists(marker))
        self.assertIn("A.swift changed since the last coverage run", out)

    def test_stale_export_without_a_command_warns_and_scores(self):
        os.utime(os.path.join(self.root, ".crap", "coverage.json"), (1000, 1000))
        os.utime(self.src, (2000, 2000))
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 0)
        self.assertIn("scoring the old coverage", err)

    def test_files_in_hidden_and_build_dirs_do_not_make_the_export_stale(self):
        os.utime(os.path.join(self.root, ".crap", "coverage.json"), (1000, 1000))
        for path in (self.src, self.other):
            os.utime(path, (500, 500))
        for folder in (".build", "build"):
            os.makedirs(os.path.join(self.root, folder))
            with open(os.path.join(self.root, folder, "Gen.swift"), "w") as f:
                f.write(SWIFT)
        self.assertIsNone(cli.newer_source(self.root, 1000))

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

    def init_in(self, *files, dirs=()):
        """Runs `crap init` in a fresh directory holding `files` (name or (name, text)) and `dirs`;
        returns the loaded .crap.toml, its text and the output."""
        d = tempfile.mkdtemp(dir=self.root)
        for sub in dirs:
            os.makedirs(os.path.join(d, sub))
        for entry in files:
            name, text = entry if isinstance(entry, tuple) else (entry, "")
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        code, out, _ = self.crap("init", "-C", d)
        self.assertEqual(code, 0)
        with open(os.path.join(d, ".crap.toml"), "rb") as f:
            loaded = cli.tomllib.load(f)
        with open(os.path.join(d, ".crap.toml")) as f:
            return loaded, f.read(), out

    def test_init_detects_a_swift_package(self):
        cfg, _, out = self.init_in("Package.swift", dirs=["Sources/App"])
        self.assertEqual(cfg["source_roots"], ["Sources"])
        self.assertEqual(cfg["threshold"], 8)
        self.assertIn("swift test --enable-code-coverage", cfg["coverage_command"])
        self.assertIn("--show-codecov-path", cfg["coverage_command"])
        self.assertFalse(cfg["include_implicit"])
        self.assertIn("Swift package", out)

    def test_init_detects_a_swift_package_with_xctest_tests(self):
        cfg, _, _ = self.init_in("Package.swift", ("Tests/T/T.swift", "import XCTest\n"),
                                 dirs=["Sources/App", "Tests/T"])
        self.assertIn("swift test --enable-code-coverage", cfg["coverage_command"])

    def test_init_compiles_tests_without_xctest_with_swiftc(self):
        cfg, _, out = self.init_in("Package.swift", ("Tests/T/TestMain.swift", "@main struct TestMain {}\n"),
                                   dirs=["Sources/App", "Tests/T"])
        self.assertNotIn("swift test", cfg["coverage_command"])
        self.assertIn("-profile-generate -profile-coverage-mapping", cfg["coverage_command"])
        self.assertIn("llvm-cov export -format=text", cfg["coverage_command"])
        self.assertIn("tests without XCTest", out)

    def test_init_detects_an_xcode_project(self):
        cfg, text, _ = self.init_in(dirs=["MyApp.xcodeproj", "MyApp", "MyAppTests"])
        self.assertEqual(cfg["source_roots"], ["MyApp"])
        self.assertEqual(cfg["threshold"], 8)
        self.assertNotIn("coverage_command", cfg)  # needs a scheme; left for the user
        self.assertIn("MyApp.xcodeproj", text)

    def test_init_detects_a_python_src_layout_with_pytest(self):
        cfg, text, _ = self.init_in(("pyproject.toml", '[tool.pytest.ini_options]\n'), dirs=["src/pkg"])
        self.assertEqual(cfg["source_roots"], ["src"])
        self.assertEqual(cfg["threshold"], 6)
        self.assertIn("--branch -m pytest", cfg["coverage_command"])
        self.assertIn("coverage json --data-file=.crap/.coverage -o .crap/coverage.json", cfg["coverage_command"])
        self.assertNotIn("include_implicit", text)

    def test_init_detects_flat_python_packages_with_unittest(self):
        cfg, _, _ = self.init_in("setup.py", "pkg/__init__.py", "tests/__init__.py", dirs=["pkg", "tests"])
        self.assertEqual(cfg["source_roots"], ["pkg"])
        self.assertIn("--branch -m unittest discover -s tests", cfg["coverage_command"])

    def test_init_without_a_known_project_writes_the_generic_template(self):
        cfg, text, out = self.init_in("README.md")
        self.assertEqual(cfg["source_roots"], [])
        self.assertNotIn("threshold", cfg)
        self.assertNotIn("coverage_command", cfg)
        self.assertIn("include_implicit", text)
        self.assertIn("set source_roots and coverage_command", out)

    def test_threshold_defaults_to_8_for_swift(self):
        self.assertEqual(self.crap("report", "-C", self.root, "--silent")[0], 0)
        self.assertEqual(json.loads(self.read(".crap", "report.json"))["threshold"], 8.0)

    def write_python_report(self, **meta):
        os.makedirs(os.path.join(self.root, "src"), exist_ok=True)
        with open(os.path.join(self.root, "src", "m.py"), "w") as f:
            f.write("def f(a):\n    if a:\n        return 1\n    return 2\n")
        file_cov = {"executed_lines": [1, 2, 3], "missing_lines": [4]}
        if meta.get("branch_coverage"):
            file_cov.update(executed_branches=[[2, 3]], missing_branches=[[2, 4]])
        with open(os.path.join(self.root, "cov.json"), "w") as f:
            json.dump({"meta": {"format": 3, **meta}, "files": {"src/m.py": file_cov}}, f)
        self.write_config('source_roots = ["src"]\nexport_json = "cov.json"\n')

    def test_python_threshold_defaults_to_6_and_warns_without_branches(self):
        self.write_python_report(branch_coverage=False)
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.read(".crap", "report.json"))["threshold"], 6.0)
        self.assertIn("warning", err)
        self.assertIn("--branch", err)
        self.assertIn("Statement coverage only", self.read(".crap", "report.html"))

    def test_python_with_branches_does_not_warn(self):
        self.write_python_report(branch_coverage=True)
        code, _, err = self.crap("report", "-C", self.root, "--silent")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertNotIn("Statement coverage only", self.read(".crap", "report.html"))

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
