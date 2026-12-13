"""CRAP scores for Python code from a coverage.py JSON report (`coverage json`).

comp(m): cyclomatic complexity of m's body, counted on its `ast` (see `complexity_of_node`).
cov(m):  statements and branch arcs of m's body that ran, over all of them (coverage.py is line
         based, so this is the Python counterpart of llvm-cov region coverage).

Every function, method and nested function is scored on its own: the bodies of the functions nested
in it are cut out of its complexity and coverage. Lambdas and comprehensions stay in their parent.
The `def` line and its default arguments run at import time, so only the body counts.
"""

import ast
import json
import os
import sys

from .analyzer import build_report, calculate_crap, in_source_roots, normalize_roots

PYTHON_INPUTS = (
    "Statement and branch coverage from <code>coverage json</code> (coverage.py); cyclomatic "
    "complexity from each function's <code>ast</code>, nested functions scored separately."
)

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def is_coverage_py_report(data) -> bool:
    """coverage.py JSON has top-level "files" (and "meta"); llvm-cov export has "data"."""
    return isinstance(data, dict) and isinstance(data.get("files"), dict) and "data" not in data


# ---------------------------------------------------------------------------------------------------
# Complexity
# ---------------------------------------------------------------------------------------------------

def _is_wildcard(case) -> bool:
    """`case _:` (or `case name:`) without a guard matches everything, like Swift's `default`."""
    p = case.pattern
    return case.guard is None and isinstance(p, ast.MatchAs) and p.pattern is None


def _decisions(node) -> int:
    if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler)):
        return 1
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    if isinstance(node, ast.match_case):
        return 0 if _is_wildcard(node) else 1
    return 0


def _walk_own(nodes):
    """Every node under `nodes`, not descending into nested function bodies (their decorators and
    default arguments do belong to the enclosing code)."""
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _FUNCTIONS):
            stack.extend(node.decorator_list)
            stack.extend(d for d in node.args.defaults + node.args.kw_defaults if d is not None)
        else:
            stack.extend(ast.iter_child_nodes(node))


def complexity_of_node(func) -> int:
    """
    Cyclomatic complexity of a function body: 1 + one per decision point.
      if / elif, while, for, except clause, conditional expression `a if c else b`    +1 each
      each extra operand of `and` / `or`                                              +1 each
      each `for` and each `if` of a comprehension                                     +1 each
      each `case` of a `match`, except a final catch-all `case _:`                    +1 each
    Not counted: `else`, `finally`, `with`, `assert`, nested function bodies.
    """
    return 1 + sum(_decisions(n) for n in _walk_own(func.body))


def calculate_cyclomatic_complexity(source_code: str) -> int:
    """Complexity of a snippet of Python source, as if it were one function body."""
    return 1 + sum(_decisions(n) for n in _walk_own(ast.parse(source_code).body))


# ---------------------------------------------------------------------------------------------------
# Functions and coverage
# ---------------------------------------------------------------------------------------------------

def _body_range(func):
    """First and last line of a function's body (the `def` line itself runs at import)."""
    return func.body[0].lineno, func.end_lineno


def _collect_functions(tree):
    """(qualified name, node, [body ranges of directly nested functions]) for every function."""
    out = []

    def visit(node, prefix):
        nested = []
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTIONS):
                name = f"{prefix}{child.name}"
                nested.append(_body_range(child))
                out.append((name, child, visit(child, name + ".")))
            elif isinstance(child, ast.ClassDef):
                nested.extend(visit(child, f"{prefix}{child.name}."))
            else:
                nested.extend(visit(child, prefix))
        return nested

    visit(tree, "")
    return out


def _in(line, start, end, holes):
    return start <= line <= end and not any(hs <= line <= he for hs, he in holes)


def _score_file(path, rel_path, file_cov, threshold):
    try:
        with open(path, "rb") as f:
            tree = ast.parse(f.read(), filename=path)
    except (OSError, SyntaxError, ValueError) as e:
        print(f"crap: warning: skipping {rel_path}: {e}", file=sys.stderr)
        return []

    executed = set(file_cov.get("executed_lines", ()))
    missing = set(file_cov.get("missing_lines", ()))
    hit_arcs = [a for a in file_cov.get("executed_branches", ()) if a]
    missed_arcs = [a for a in file_cov.get("missing_branches", ()) if a]

    records = []
    for name, func, holes in _collect_functions(tree):
        start, end = _body_range(func)
        ran = sum(1 for n in executed if _in(n, start, end, holes))
        not_ran = sum(1 for n in missing if _in(n, start, end, holes))
        ran += sum(1 for a in hit_arcs if _in(a[0], start, end, holes))
        not_ran += sum(1 for a in missed_arcs if _in(a[0], start, end, holes))
        total = ran + not_ran
        cov_fraction = ran / total if total else 0.0
        complexity = complexity_of_node(func)
        crap_score = calculate_crap(complexity, cov_fraction)
        records.append(
            {
                "id": f"{rel_path}:{func.lineno}:{name}",
                "file": rel_path,
                "line": func.lineno,
                "end_line": end,
                "name": name,
                "raw_symbol": name,
                "complexity": complexity,
                "coverage": round(cov_fraction * 100, 1),
                "covered_regions": ran,
                "total_regions": total,
                "crap": crap_score,
                "is_crap": crap_score > threshold,
            }
        )
    return records


def extract_function_data(
    report_json_path: str,
    project_dir: str,
    threshold: float,
    source_roots: tuple = (),
    project_name: str = "",
    report: dict = None,
) -> dict:
    """Scores every function in the files of a coverage.py JSON report that lie under one of
    `source_roots`. Relative paths in the report are taken relative to `project_dir`, where
    `coverage run` is expected to have run."""
    if report is None:
        with open(report_json_path, "r", encoding="utf-8") as f:
            report = json.load(f)

    root = os.path.abspath(project_dir) + "/"
    roots = normalize_roots(source_roots)
    records = []
    for name, file_cov in sorted(report.get("files", {}).items()):
        path = os.path.normpath(os.path.join(root, name))
        if not path.endswith(".py") or not in_source_roots(path, root, roots):
            continue
        records.extend(_score_file(path, path[len(root):], file_cov, threshold))
    return build_report(records, root, roots, threshold, project_name, 0, PYTHON_INPUTS)
