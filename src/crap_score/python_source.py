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

# A fully tested function may have complexity up to 6, an untested one up to 2.
PYTHON_DEFAULT_THRESHOLD = 6.0

PYTHON_INPUTS = (
    "Statement and branch coverage from <code>coverage json</code> (coverage.py); cyclomatic "
    "complexity from each function's <code>ast</code>, nested functions scored separately."
)
PYTHON_INPUTS_NO_BRANCHES = (
    "Statement coverage only from <code>coverage json</code> (coverage.py): the run had no "
    "<code>--branch</code>, so untaken branches are not counted and coverage reads high. Cyclomatic "
    "complexity from each function's <code>ast</code>, nested functions scored separately."
)

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def is_coverage_py_report(data) -> bool:
    """coverage.py JSON has top-level "files" (and "meta"); llvm-cov export has "data"."""
    return isinstance(data, dict) and isinstance(data.get("files"), dict) and "data" not in data


def has_branch_data(report) -> bool:
    """Whether coverage.py ran with --branch: meta says so, or (older reports) a file lists branches."""
    meta = report.get("meta") or {}
    if "branch_coverage" in meta:
        return bool(meta["branch_coverage"])
    return any(map(_lists_branches, report["files"].values()))


def _lists_branches(file_cov) -> bool:
    return "executed_branches" in file_cov or "missing_branches" in file_cov


# ---------------------------------------------------------------------------------------------------
# Complexity
# ---------------------------------------------------------------------------------------------------

def _is_wildcard(case) -> bool:
    """`case _:` (or `case name:`) without a guard matches everything, like Swift's `default`."""
    p = case.pattern
    return case.guard is None and isinstance(p, ast.MatchAs) and p.pattern is None


def _decisions(node) -> int:
    rule = _DECISION_RULES.get(type(node))
    return rule(node) if rule else 0


def _one(_node) -> int:
    return 1


def _bool_op(node) -> int:
    return len(node.values) - 1  # `a and b and c`: two decisions


def _comprehension(node) -> int:
    return 1 + len(node.ifs)


def _match_case(node) -> int:
    return int(not _is_wildcard(node))


_DECISION_RULES = {
    ast.If: _one,
    ast.IfExp: _one,
    ast.While: _one,
    ast.For: _one,
    ast.AsyncFor: _one,
    ast.ExceptHandler: _one,
    ast.BoolOp: _bool_op,
    ast.comprehension: _comprehension,
    ast.match_case: _match_case,
}


def _walk_own(nodes):
    """Every node under `nodes`, not descending into nested function bodies (their decorators and
    default arguments do belong to the enclosing code)."""
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        stack.extend(_own_children(node))


def _own_children(node):
    if isinstance(node, _FUNCTIONS):
        return [*node.decorator_list, *_defaults(node.args)]
    return ast.iter_child_nodes(node)


def _defaults(args):
    return [d for d in args.defaults + args.kw_defaults if d is not None]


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


def _parse(path, rel_path):
    """The module's `ast`, or None (with a warning) when it cannot be read or parsed."""
    try:
        with open(path, "rb") as f:
            return ast.parse(f.read(), filename=path)
    except (OSError, SyntaxError, ValueError) as e:
        print(f"crap: warning: skipping {rel_path}: {e}", file=sys.stderr)
        return None


def _measured_lines(file_cov, lines_key, branches_key):
    """One line number per statement, plus the source line of each branch arc, of one outcome."""
    return [*set(file_cov.get(lines_key, ())), *_arc_sources(file_cov.get(branches_key, ()))]


def _arc_sources(arcs):
    return [a[0] for a in arcs if a]


def _score_function(name, func, holes, ran_lines, missed_lines, rel_path, threshold):
    start, end = _body_range(func)
    ran = sum(_in(n, start, end, holes) for n in ran_lines)
    not_ran = sum(_in(n, start, end, holes) for n in missed_lines)
    total = ran + not_ran
    cov_fraction = ran / total if total else 0.0
    complexity = complexity_of_node(func)
    crap_score = calculate_crap(complexity, cov_fraction)
    return {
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


def _score_file(path, rel_path, file_cov, threshold):
    tree = _parse(path, rel_path)
    if tree is None:
        return []
    ran_lines = _measured_lines(file_cov, "executed_lines", "executed_branches")
    missed_lines = _measured_lines(file_cov, "missing_lines", "missing_branches")
    return [
        _score_function(name, func, holes, ran_lines, missed_lines, rel_path, threshold)
        for name, func, holes in _collect_functions(tree)
    ]


def extract_function_data(
    report_json_path: str,
    project_dir: str,
    threshold: float = PYTHON_DEFAULT_THRESHOLD,
    source_roots: tuple = (),
    project_name: str = "",
    report: dict = None,
) -> dict:
    """Scores every function in the files of a coverage.py JSON report that lie under one of
    `source_roots`. Relative paths in the report are taken relative to `project_dir`, where
    `coverage run` is expected to have run."""
    report = _load_report(report_json_path, report)
    root = os.path.abspath(project_dir) + "/"
    roots = normalize_roots(source_roots)
    records = [
        record
        for path, file_cov in _measured_files(report, root, roots)
        for record in _score_file(path, path[len(root):], file_cov, threshold)
    ]
    inputs = PYTHON_INPUTS if has_branch_data(report) else PYTHON_INPUTS_NO_BRANCHES
    return build_report(records, root, roots, threshold, project_name, 0, inputs)


def _load_report(path, report):
    if report is not None:
        return report
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _measured_files(report, root, roots):
    """(absolute path, coverage) of the Python files in the report under the source roots."""
    for name, file_cov in sorted(report.get("files", {}).items()):
        path = os.path.normpath(os.path.join(root, name))
        if path.endswith(".py") and in_source_roots(path, root, roots):
            yield path, file_cov
