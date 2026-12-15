"""Tests for Python scoring from coverage.py JSON reports. Run: make test"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from crap_score import python_source as py  # noqa: E402

cx = py.calculate_cyclomatic_complexity

SOURCE = '''\
import functools


@functools.cache
def simple(x=1):
    """Docstring."""
    return x


def branchy(a, b):
    if a:
        return 1
    elif b:
        return 2
    return 3 if a and b else 4


def outer(items):
    def inner(v):
        if v:
            return v
        return 0
    for item in items:
        inner(item)


class Box:
    def method(self, flag):
        while flag:
            flag = False
        return [i for i in range(3) if i]
'''


class ComplexityTests(unittest.TestCase):
    def test_straight_line_code_is_one(self):
        self.assertEqual(cx("x = 1\ny = x + 2\n"), 1)

    def test_branches_and_loops(self):
        self.assertEqual(cx("if a:\n  pass\nelif b:\n  pass\nelse:\n  pass\n"), 3)
        self.assertEqual(cx("for x in y:\n  pass\nelse:\n  pass\nwhile z:\n  pass\n"), 3)
        self.assertEqual(cx("try:\n  pass\nexcept A:\n  pass\nexcept B:\n  pass\nfinally:\n  pass\n"), 3)

    def test_boolean_operators_and_conditional_expressions(self):
        self.assertEqual(cx("x = a and b and c or d\n"), 4)
        self.assertEqual(cx("x = 1 if a else 2\n"), 2)

    def test_comprehensions_count_loops_and_filters(self):
        self.assertEqual(cx("x = [i for i in a if i if i > 1 for j in b]\n"), 5)

    def test_match_counts_cases_but_not_a_catch_all(self):
        src = "match x:\n  case 1:\n    pass\n  case [a, b]:\n    pass\n  case _:\n    pass\n"
        self.assertEqual(cx(src), 3)
        self.assertEqual(cx("match x:\n  case y if y:\n    pass\n"), 2)

    def test_nested_functions_are_not_counted_but_lambdas_are(self):
        self.assertEqual(cx("def f():\n  if a:\n    pass\n"), 1)
        self.assertEqual(cx("g = lambda v: v if v else 0\n"), 2)
        self.assertEqual(cx("def f(x=a or b):\n  pass\n"), 2)  # defaults run in the enclosing code


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        os.makedirs(os.path.join(self.root, "pkg"))
        with open(os.path.join(self.root, "pkg", "mod.py"), "w") as f:
            f.write(SOURCE)
        with open(os.path.join(self.root, "pkg", "broken.py"), "w") as f:
            f.write("def (:\n")

    def run_extract(self, files, **kwargs):
        report = {"meta": {"format": 3}, "files": files}
        self.assertTrue(py.is_coverage_py_report(report))
        path = os.path.join(self.root, "coverage.json")
        with open(path, "w") as f:
            json.dump(report, f)
        return py.extract_function_data(path, self.root, threshold=30.0, **kwargs)

    def test_functions_complexity_and_coverage(self):
        # Lines 1, 4, 5, 10, 18, 27, 28 are module level: they run on import.
        executed = [1, 4, 5, 7, 10, 11, 12, 13, 15, 18, 19, 23, 24, 27, 28, 29, 30, 31, 32]
        missing = [14, 20, 21, 22]
        data = self.run_extract({
            "pkg/mod.py": {
                "executed_lines": executed,
                "missing_lines": missing,
                "executed_branches": [[11, 12], [11, 13], [13, 15], [23, 24], [23, -18]],
                "missing_branches": [[13, 14], [20, 21], [20, 22]],
            },
        })
        by = {r["name"]: r for r in data["functions"]}
        self.assertEqual(sorted(by), ["Box.method", "branchy", "outer", "outer.inner", "simple"])

        self.assertEqual(by["simple"]["complexity"], 1)
        self.assertEqual(by["simple"]["line"], 5)
        self.assertEqual((by["simple"]["covered_regions"], by["simple"]["total_regions"]), (1, 1))

        # if + elif + `and` + conditional expression
        self.assertEqual(by["branchy"]["complexity"], 5)
        # lines 11, 12, 13, 15 ran, 14 did not; arcs: 3 of 4 ran
        self.assertEqual((by["branchy"]["covered_regions"], by["branchy"]["total_regions"]), (7, 9))

        # outer keeps its `def inner` line (19) and its loop; inner's body is cut out
        self.assertEqual(by["outer"]["complexity"], 2)
        self.assertEqual(by["outer"]["coverage"], 100.0)
        self.assertEqual(by["outer.inner"]["complexity"], 2)
        self.assertEqual(by["outer.inner"]["coverage"], 0.0)
        self.assertGreater(by["outer.inner"]["crap"], by["outer.inner"]["complexity"])

        # while + comprehension `for` + its `if`
        self.assertEqual(by["Box.method"]["complexity"], 4)
        self.assertEqual(data["functions"][0]["name"], "outer.inner")  # worst first
        self.assertEqual(data["inputs"], py.PYTHON_INPUTS)
        self.assertTrue(all(r["key"] for r in data["functions"]))

    def test_unmeasured_function_has_zero_coverage(self):
        data = self.run_extract({"pkg/mod.py": {"executed_lines": [], "missing_lines": [7]}})
        simple = next(r for r in data["functions"] if r["name"] == "simple")
        self.assertEqual(simple["coverage"], 0.0)
        self.assertEqual(simple["crap"], 2.0)

    def test_source_roots_paths_and_unparsable_files(self):
        absolute = os.path.join(self.root, "pkg", "mod.py")
        files = {
            absolute: {"executed_lines": [7], "missing_lines": []},
            "pkg/broken.py": {"executed_lines": [], "missing_lines": [1]},
            "../outside.py": {"executed_lines": [], "missing_lines": [1]},
            "pkg/data.txt": {"executed_lines": [], "missing_lines": [1]},
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            data = self.run_extract(files, source_roots=["pkg"], project_name="Demo")
        self.assertIn("skipping pkg/broken.py", err.getvalue())
        self.assertEqual({r["file"] for r in data["functions"]}, {"pkg/mod.py"})
        self.assertEqual(data["source_roots"], ["pkg/"])
        self.assertEqual(data["project"], "Demo")
        self.assertEqual(self.run_extract(files, source_roots=["other"])["functions"], [])

    def test_llvm_export_is_not_a_coverage_py_report(self):
        self.assertFalse(py.is_coverage_py_report({"data": [{"functions": []}]}))
        self.assertFalse(py.is_coverage_py_report([]))


class BranchDataTests(unittest.TestCase):
    def test_meta_flag_decides(self):
        self.assertTrue(py.has_branch_data({"meta": {"branch_coverage": True}, "files": {}}))
        self.assertFalse(py.has_branch_data({"meta": {"branch_coverage": False}, "files": {"a.py": {}}}))

    def test_without_the_flag_branch_lists_decide(self):
        self.assertTrue(py.has_branch_data({"files": {"a.py": {"missing_branches": []}}}))
        self.assertFalse(py.has_branch_data({"meta": {}, "files": {"a.py": {"executed_lines": [1]}}}))


if __name__ == "__main__":
    unittest.main()
