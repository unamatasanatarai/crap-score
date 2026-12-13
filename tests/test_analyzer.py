"""Tests for the CRAP analyzer. Run: make test"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from crap_score import analyzer as crap  # noqa: E402

cx = crap.calculate_cyclomatic_complexity


class ComplexityTests(unittest.TestCase):
    def test_straight_line_code_is_one(self):
        self.assertEqual(cx("let a = 1\nprint(a)"), 1)

    def test_each_branch_keyword(self):
        self.assertEqual(cx("if a {}"), 2)
        self.assertEqual(cx("guard a else { return }"), 2)
        self.assertEqual(cx("for x in xs {}"), 2)
        self.assertEqual(cx("while a {}"), 2)
        self.assertEqual(cx("do { try f() } catch {}"), 2)

    def test_repeat_while_counts_once(self):
        self.assertEqual(cx("repeat { } while a"), 2)

    def test_pattern_conditions_count_once(self):
        self.assertEqual(cx("if case .some(let x) = y {}"), 2)
        self.assertEqual(cx("guard case .a = y else { return }"), 2)
        self.assertEqual(cx("for case let x? in xs {}"), 2)

    def test_condition_lists_count_each_clause(self):
        self.assertEqual(cx("if let a = b, a > 1 {}"), 3)
        self.assertEqual(cx("guard let a = b, case .x = a, f(1, 2) else { return }"), 4)
        self.assertEqual(cx("if f([1, 2], (3, 4)) {}"), 2)

    def test_switch_counts_labels_not_default(self):
        self.assertEqual(cx("switch v { case 1, 2: break\n case 3: break\n default: break }"), 3)

    def test_logical_operators(self):
        self.assertEqual(cx("let x = a && b || c ?? d"), 4)

    def test_ternary_but_not_optionals(self):
        self.assertEqual(cx("let x = a ? 1 : 2"), 2)
        self.assertEqual(cx("let x = a?.b ?? c\nlet y = try? f()\nlet z = v as? Int\nlet w: Int? = nil"), 2)
        self.assertEqual(cx("let x = a ? -1 : 2"), 2)

    def test_strings_hide_code_but_interpolations_do_not(self):
        self.assertEqual(cx('let u = "ftp://host"\nif a {}\nlet v = "x"'), 2)
        self.assertEqual(cx('let s = "if a && b { } /* x"'), 1)
        self.assertEqual(cx('let s = "n: \\(a ? 1 : 2)"'), 2)
        self.assertEqual(cx('let s = "n: \\(f("x)", a && b))"'), 2)
        self.assertEqual(cx('let s = """\nif a && b\n"""\nif c {}'), 2)
        self.assertEqual(cx('let s = #"raw " if && \\(x) "#\nif c {}'), 2)
        self.assertEqual(cx('let s = #"raw \\#(a ? 1 : 2)"#'), 2)

    def test_comments(self):
        self.assertEqual(cx("// if a && b\n/* if /* nested */ if */ let x = 1"), 1)

    def test_directives_are_not_branches(self):
        self.assertEqual(cx("#if DEBUG || os(macOS)\nprint(1)\n#elseif X\n#else\n#endif"), 1)
        self.assertEqual(cx('if #available(macOS 12, *) {}\nlet s = #selector(f)'), 2)

    def test_keywords_as_member_names(self):
        self.assertEqual(cx("let a = Style.default\nlet b = x.`for`\nlet c = `if`"), 1)

    def test_keywords_as_argument_labels(self):
        self.assertEqual(cx("v.setContentHuggingPriority(.low, for: .horizontal)\nd.set(1, forKey: k)"), 1)
        self.assertEqual(cx("func f(for event: NSEvent, in view: V) {}"), 1)
        self.assertEqual(cx("for x in xs {}\nfor (a, b) in ps {}"), 3)

    def test_directive_lines_end_at_comments(self):
        self.assertEqual(cx("#if A /* x */ || B // if a\nif a {}\n#endif"), 2)

    def test_lexer_edge_cases(self):
        self.assertEqual(cx('let s = "a \\" if a && b"\nif c {}'), 2)  # escaped quote
        self.assertEqual(cx('let s = "unterminated\nif a {}'), 2)
        self.assertEqual(cx('if a {}\nlet s = "open at the end'), 2)
        self.assertEqual(cx("/* unterminated if a"), 1)
        self.assertEqual(cx("let x = a ?? b +"), 2)  # operator at the end of the text

    def test_number_literals(self):
        texts = [t.text for t in crap.lex_swift("1.5e-3 + 0x1p+4 - x.0")]
        self.assertEqual(texts, ["1.5e-3", "+", "0x1p+4", "-", "x", ".", "0"])

    def test_token_repr(self):
        self.assertEqual(repr(crap.lex_swift("if")[0]), "Token(1:1 kw 'if')")

    def test_advance_stops_at_the_end(self):
        lexer = crap._Lexer("ab")
        lexer.advance(5)
        self.assertEqual((lexer.i, lexer.col), (2, 3))

    def test_crap_formula(self):
        self.assertEqual(crap.calculate_crap(5, 1.0), 5.0)
        self.assertEqual(crap.calculate_crap(5, 0.0), 30.0)
        self.assertEqual(crap.calculate_crap(4, 0.5), 6.0)


SWIFT = """func outer(a: Bool) -> Int {
    let xs = [1].map { v in v > 0 ? 1 : 2 }
    if a { return 1 }
    return xs.count
}
func ünïcode() -> String { let s = "żółć"; return s.isEmpty ? "a" : s }
"""


def region(l1, c1, l2, c2, count, kind=0):
    return [l1, c1, l2, c2, count, 0, 0, kind]


class ExtractionTests(unittest.TestCase):
    def run_extract(self, functions, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "Sources", "App")
            os.makedirs(src_dir)
            path = os.path.join(src_dir, "A.swift")
            with open(path, "w", encoding="utf-8") as f:
                f.write(SWIFT)
            for fn in functions:
                fn["filenames"] = [path]
            export = os.path.join(tmp, "export.json")
            with open(export, "w") as f:
                json.dump({"data": [{"functions": functions}]}, f)
            return crap.extract_function_data(export, tmp, **kwargs)

    def test_closures_are_cut_out_of_their_parent(self):
        data = self.run_extract([
            {"name": "outer", "count": 1, "regions": [region(1, 28, 5, 2, 1), region(3, 10, 3, 22, 0)]},
            {"name": "closure #1 in outer", "count": 1, "regions": [region(2, 20, 2, 44, 1)]},
        ])
        by = {r["name"]: r for r in data["functions"]}
        # outer: 1 + if (the closure's ternary belongs to the closure)
        self.assertEqual(by["outer"]["complexity"], 2)
        self.assertEqual(by["outer"]["coverage"], 50.0)
        self.assertEqual(by["closure #1 in outer"]["complexity"], 2)

    def test_utf8_byte_columns(self):
        # Line 6: the body starts at char col 26; "żółć" is 4 chars but 8 bytes.
        line = SWIFT.splitlines()[5]
        start_b = len(line[: line.index("{")].encode()) + 1
        end_b = len(line.encode()) + 1
        data = self.run_extract([
            {"name": "u", "count": 1, "regions": [region(6, start_b, 6, end_b, 1)]},
        ])
        self.assertEqual(data["functions"][0]["complexity"], 2)

    def test_duplicate_records_are_merged(self):
        regions = [region(1, 28, 5, 2, 0), region(3, 10, 3, 22, 0)]
        hit = [region(1, 28, 5, 2, 1), region(3, 10, 3, 22, 0)]
        data = self.run_extract([
            {"name": "outer", "count": 0, "regions": regions},
            {"name": "outer", "count": 1, "regions": hit},
        ])
        self.assertEqual(len(data["functions"]), 1)
        self.assertEqual(data["functions"][0]["coverage"], 50.0)

    def test_duplicates_with_different_layouts_keep_the_most_hit(self):
        one = [region(1, 28, 5, 2, 1)]
        two = [region(1, 28, 5, 2, 1), region(3, 10, 3, 22, 1)]
        none = [region(1, 28, 5, 2, 0), region(3, 10, 3, 22, 0), region(4, 5, 4, 20, 0)]
        data = self.run_extract([
            {"name": "outer", "count": 1, "regions": one},
            {"name": "outer", "count": 1, "regions": two},
            {"name": "outer", "count": 0, "regions": none},
            {"name": "empty", "count": 0, "regions": []},
        ])
        self.assertEqual(len(data["functions"]), 1)
        self.assertEqual(data["functions"][0]["total_regions"], 2)
        self.assertEqual(data["functions"][0]["coverage"], 100.0)

    def test_missing_export_file(self):
        with self.assertRaises(FileNotFoundError):
            crap.extract_function_data("/nonexistent/export.json", "/nonexistent")

    def test_implicit_closures_stay_in_parent(self):
        data = self.run_extract([
            {"name": "outer", "count": 1, "regions": [region(1, 28, 5, 2, 1)]},
            {"name": "implicit closure #1 in outer", "count": 1, "regions": [region(3, 8, 3, 9, 1)]},
        ])
        self.assertEqual([r["name"] for r in data["functions"]], ["outer"])
        self.assertEqual(data["summary"]["skipped_implicit_closures"], 1)


    def test_source_roots_filter_and_paths_are_relative(self):
        fns = [{"name": "outer", "count": 1, "regions": [region(1, 28, 5, 2, 1)]}]
        everything = self.run_extract([dict(f) for f in fns])
        self.assertEqual(everything["functions"][0]["file"], "Sources/App/A.swift")
        self.assertEqual(everything["source_roots"], [])
        scoped = self.run_extract([dict(f) for f in fns], source_roots=["./Sources/App/"], project_name="Demo")
        self.assertEqual(len(scoped["functions"]), 1)
        self.assertEqual(scoped["source_roots"], ["Sources/App/"])
        self.assertEqual(scoped["project"], "Demo")
        other = self.run_extract([dict(f) for f in fns], source_roots=["Sources/Lib"])
        self.assertEqual(other["functions"], [])


class PathTests(unittest.TestCase):
    def test_normalize_roots(self):
        self.assertEqual(crap.normalize_roots(["Sources/App", "/Tools/"]), ("Sources/App/", "Tools/"))
        self.assertEqual(crap.normalize_roots(["Sources", "."]), ())
        self.assertEqual(crap.normalize_roots(None), ())

    def test_in_source_roots(self):
        self.assertTrue(crap.in_source_roots("/p/Sources/A.swift", "/p/", ()))
        self.assertFalse(crap.in_source_roots("/q/Sources/A.swift", "/p/", ()))
        self.assertTrue(crap.in_source_roots("/p/Sources/App/A.swift", "/p/", ("Sources/App/",)))
        self.assertFalse(crap.in_source_roots("/p/Sources/AppKit/A.swift", "/p/", ("Sources/App/",)))

    def test_display_path(self):
        self.assertEqual(crap.display_path("Sources/App/A.swift", ("Sources/App/",)), "A.swift")
        self.assertEqual(crap.display_path("Sources/App/A.swift", ("Sources/App/", "Lib/")), "Sources/App/A.swift")

    def test_demangle_strips_file_prefix(self):
        self.assertEqual(crap._FILE_PREFIX.sub("", "Sources/App/Foo.swift:Foo.bar(a: Int)"), "Foo.bar(a: Int)")
        self.assertEqual(crap._FILE_PREFIX.sub("", "closure #1 in Foo.bar(a: Int)"), "closure #1 in Foo.bar(a: Int)")

    def test_demangle_falls_back_to_the_raw_symbols(self):
        def fake_run(stdout=None, error=None):
            def run(*args, **kwargs):
                if error:
                    raise error
                return subprocess.CompletedProcess(args, 0, stdout=stdout)
            return run

        symbols = ["$s1A3fooyyF", "$s1A3baryyF"]
        with mock.patch.object(crap.subprocess, "run", fake_run("A.swift:A.foo()\nA.bar()\n")):
            self.assertEqual(crap.demangle_symbols(symbols), ["A.foo()", "A.bar()"])
        with mock.patch.object(crap.subprocess, "run", fake_run("only one\n")):
            self.assertEqual(crap.demangle_symbols(symbols), symbols)
        with mock.patch.object(crap.subprocess, "run", fake_run(error=FileNotFoundError("xcrun"))):
            self.assertEqual(crap.demangle_symbols(symbols), symbols)
        self.assertEqual(crap.demangle_symbols([]), [])


class BaselineTests(unittest.TestCase):
    def fn(self, name, score, line=1):
        return {"file": "A.swift", "line": line, "name": name, "crap": score, "is_crap": score > 6}

    def test_gate(self):
        base = [self.fn("a", 10), self.fn("b", 8), self.fn("c", 9)]
        now = [self.fn("a", 10, line=40), self.fn("b", 9), self.fn("c", 2), self.fn("d", 7)]
        crap._assign_keys(base)
        crap._assign_keys(now)
        result = crap.compare_with_baseline({"functions": now}, {"functions": base})
        self.assertEqual([r["name"] for r in result["new"]], ["d"])
        self.assertEqual([r["name"] for r in result["worse"]], ["b"])
        self.assertEqual(result["fixed"], 1)

    def test_baseline_without_keys_is_not_usable(self):
        now = [self.fn("a", 10)]
        crap._assign_keys(now)
        result = crap.compare_with_baseline({"functions": now}, {"functions": [self.fn("a", 10)]})
        self.assertFalse(result["usable"])
        self.assertEqual([r["name"] for r in result["new"]], ["a"])

    def summary(self, functions, comparison=None):
        crap._assign_keys(functions)
        data = crap.build_report(functions, "/p/", (), 6, "Demo")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            crap.print_terminal_summary(data, comparison)
        return out.getvalue()

    def scored(self, name, score):
        return {**self.fn(name, score), "complexity": 7, "coverage": 50.0, "covered_regions": 1}

    def test_terminal_summary_truncates_names_and_lists(self):
        rows = [self.scored(f"f{i:02d}" + "x" * 50, 30 - i) for i in range(17)]
        text = self.summary(rows)
        self.assertIn("f00" + "x" * 36 + "...", text)
        self.assertIn("... and 2 more high-risk functions.", text)
        self.assertNotIn("BASELINE", text)

    def test_terminal_summary_reports_the_gate(self):
        new, worse = self.scored("new", 9), self.scored("worse", 12)
        comparison = {"usable": True, "new": [new], "worse": [{**worse, "baseline_crap": 8}], "fixed": 2}
        text = self.summary([new, worse], comparison)
        self.assertIn("BASELINE: 1 new failing, 1 worse, 2 fixed", text)
        self.assertIn("NEW", text)
        self.assertIn("8.0 → 12.0", text)
        unusable = self.summary([self.scored("a", 9)], {"usable": False})
        self.assertIn("Baseline has no per-function keys", unusable)

    def test_same_names_get_ordinals(self):
        rows = [self.fn("closure #1 in f", 1, line=9), self.fn("closure #1 in f", 1, line=3)]
        crap._assign_keys(rows)
        self.assertEqual(rows[1]["key"], "A.swift::closure #1 in f")
        self.assertEqual(rows[0]["key"], "A.swift::closure #1 in f#1")


if __name__ == "__main__":
    unittest.main()
