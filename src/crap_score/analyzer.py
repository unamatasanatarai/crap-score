"""
CRAP (Change Risk Anti-Patterns) score analyzer for Swift code covered by llvm-cov.
Python code covered by coverage.py is handled in `python_source` and shares the report code here.

  CRAP(m) = comp(m)^2 * (1 - cov(m))^3 + comp(m)

comp(m): cyclomatic complexity of m, counted from Swift tokens (see `complexity_of_tokens`).
cov(m):  region coverage of m from `llvm-cov export` (0.0 to 1.0).

Every function, method, accessor and explicit closure is scored on its own. The source range of each
comes from the llvm-cov record itself (line and column), and the ranges of the closures and local
functions nested inside it are cut out, so complexity and coverage always describe the same code.

Pass: CRAP <= threshold. SWIFT_DEFAULT_THRESHOLD is 8 (Python's is 6, see `python_source`): Swift counts
more decision points for the same logic (`guard`, `??`, each clause of `if let a, let b`) and llvm-cov
regions such as `fatalError` or `default:` are rarely all covered. (The original article's limit, 30,
lets untested complexity-5 code through.)
Gate: compared against a baseline, the run fails (exit 1) when a function is over the threshold and
is new, or scores worse than it did in the baseline.
Reference: https://testing.googleblog.com/2011/02/this-code-is-crap.html
"""

import argparse
import bisect
import datetime
import html
import itertools
import json
import os
import re
import subprocess

SWIFT_DEFAULT_THRESHOLD = 8.0

# Private Swift symbols demangle with a "path/to/File.swift:" prefix.
_FILE_PREFIX = re.compile(r"^[^\s:]+\.swift:")

# llvm-cov region array: [line_start, col_start, line_end, col_end, count, file_id, expanded_file_id, kind]
REGION_CODE = 0
REGION_SKIPPED = 2

# ---------------------------------------------------------------------------------------------------
# Swift lexer
# ---------------------------------------------------------------------------------------------------

KEYWORDS = {
    "if", "guard", "for", "while", "repeat", "catch", "case", "default", "switch", "where", "do",
    "else", "in", "let", "var", "func", "return", "try", "throw",
}
OPERATOR_CHARS = set("/=-+!*%<>&|^~?.")
DIRECTIVES = {"#if", "#elseif", "#else", "#endif", "#sourceLocation", "#warning", "#error"}
_PAREN_DEPTH = {"(": 1, ")": -1}
_COMMENT_NESTING = {"/*": 1, "*/": -1}
_HASHES = re.compile("#*")


class Token:
    __slots__ = ("line", "col", "kind", "text", "space_before")

    def __init__(self, line, col, kind, text, space_before):
        self.line = line  # 1-based
        self.col = col  # 1-based character column
        self.kind = kind  # "kw", "id", "op", "punct", "lit"
        self.text = text
        self.space_before = space_before

    @property
    def pos(self):
        return (self.line, self.col)

    def __repr__(self):
        return f"Token({self.line}:{self.col} {self.kind} {self.text!r})"


def _is_ident_start(c):
    return c == "_" or c == "$" or c.isalpha()


def _is_ident_char(c):
    return c == "_" or c == "$" or c.isalnum()


class _Lexer:
    """Single-pass Swift lexer. Comments and literal text never produce tokens; code inside string
    interpolations does. Lines of `#if`-style directives are dropped entirely."""

    def __init__(self, text):
        self.s = text
        self.n = len(text)
        self.i = 0
        self.line = 1
        self.col = 1
        self.tokens = []
        self.space = True
        # Characters that pick their lexer on their own; the rest go through `_classified`.
        self._dispatch = {c: self.skip_space for c in " \t\r\n"}
        self._dispatch.update({
            '"': self.lex_string, "`": self.lex_backtick, "#": self.lex_hash, "/": self.lex_slash,
        })

    # -- cursor -------------------------------------------------------------------------------------
    def peek(self, k=0):
        j = self.i + k
        return self.s[j] if j < self.n else ""

    def startswith(self, lit):
        return self.s.startswith(lit, self.i)

    def advance(self, k=1):
        for _ in range(k):
            if self.i >= self.n:
                return
            if self.s[self.i] == "\n":
                self.line += 1
                self.col = 1
            else:
                self.col += 1
            self.i += 1

    def emit(self, kind, text, line, col):
        self.tokens.append(Token(line, col, kind, text, self.space))
        self.space = False

    # -- code ---------------------------------------------------------------------------------------
    def lex_code(self, interpolation=False):
        """Lexes code. In an interpolation, returns after the `)` that closes it."""
        depth = 0
        while self.i < self.n:
            handler = self._handler(self.peek())
            if handler is not None:
                handler()
            else:
                depth = self.lex_punct(interpolation, depth)
                if depth < 0:
                    return

    def _handler(self, c):
        """The method that lexes the token starting with `c`, or None for punctuation."""
        return self._dispatch.get(c) or self._classified(c)

    def _classified(self, c):
        if _is_ident_start(c):
            return self.lex_ident
        if c.isdigit():
            return self.lex_number
        return self.lex_operator if c in OPERATOR_CHARS else None

    def lex_punct(self, interpolation, depth):
        """Emits one punctuation character. Returns the paren depth inside an interpolation, which
        drops below zero (with the character consumed but not emitted) at the `)` that closes it."""
        c = self.peek()
        if interpolation:
            depth += _PAREN_DEPTH.get(c, 0)
            if depth < 0:
                self.advance()
                return depth
        self.emit("punct", c, self.line, self.col)
        self.advance()
        return depth

    def skip_space(self):
        self.space = True
        self.advance()

    def lex_slash(self):
        if self.startswith("//"):
            self.skip_line_comment()
        elif self.startswith("/*"):
            self.skip_block_comment()
        else:
            self.lex_operator()

    def lex_hash(self):
        if self._string_start(self.i) is not None:
            self.lex_string()
        else:
            self.lex_pound()

    def skip_line_comment(self):
        while self.i < self.n and self.peek() != "\n":
            self.advance()
        self.space = True

    def skip_block_comment(self):
        """Skips a comment starting at the cursor, nested comments included."""
        nest = 0
        while self.i < self.n:
            step = _COMMENT_NESTING.get(self.s[self.i:self.i + 2], 0)
            nest += step
            self.advance(2 if step else 1)
            if nest == 0:
                break
        self.space = True

    def _skip_ident_chars(self):
        while self.i < self.n and _is_ident_char(self.peek()):
            self.advance()

    def lex_ident(self):
        line, col, start = self.line, self.col, self.i
        self._skip_ident_chars()
        word = self.s[start:self.i]
        self.emit("kw" if word in KEYWORDS else "id", word, line, col)

    def lex_backtick(self):
        line, col, start = self.line, self.col, self.i
        self.advance()
        while self.i < self.n and self.peek() not in "`\n":
            self.advance()
        self.advance()
        self.emit("id", self.s[start:self.i], line, col)

    def lex_number(self):
        line, col, start = self.line, self.col, self.i
        exponent = "pP" if self.s.startswith(("0x", "0X"), start) else "eE"
        while self.i < self.n and self._number_continues(exponent):
            self.advance()
        self.emit("lit", self.s[start:self.i], line, col)

    def _number_continues(self, exponent):
        """`1_000`, `0xFF`, the `.` of `1.5`, the sign of `1e-3` or `0x1p+4`."""
        c = self.peek()
        return _is_ident_char(c) or self._fraction_dot(c) or self._exponent_sign(c, exponent)

    def _fraction_dot(self, c):
        return c == "." and self.peek(1).isdigit()

    def _exponent_sign(self, c, exponent):
        return c in "+-" and self.s[self.i - 1] in exponent

    def lex_operator(self):
        line, col, start = self.line, self.col, self.i
        dot_operator = self.peek() == "."
        while self.i < self.n and self._operator_continues(dot_operator):
            self.advance()
        self.emit("op", self.s[start:self.i], line, col)

    def _operator_continues(self, dot_operator):
        """Operator characters up to a comment; a `.` only in an operator that starts with one."""
        c = self.peek()
        if c not in OPERATOR_CHARS or self.startswith(("//", "/*")):
            return False
        return dot_operator or c != "."

    def lex_pound(self):
        line, col, start = self.line, self.col, self.i
        self.advance()
        self._skip_ident_chars()
        word = self.s[start:self.i]
        if word in DIRECTIVES:
            self.skip_directive()
        else:
            self.emit("id", word, line, col)

    def skip_directive(self):
        """A compile-time condition is not a runtime branch: drop the rest of the line."""
        while not self._at_line_end():
            if self.startswith("/*"):
                self.skip_block_comment()
            else:
                self.advance()
        self.space = True

    def _at_line_end(self):
        """At the end of the text, a line break, or a line comment."""
        return self.i >= self.n or self.peek() == "\n" or self.startswith("//")

    # -- strings ------------------------------------------------------------------------------------
    def _string_start(self, j):
        """Returns (hashes, quote) when a string literal starts at j, else None."""
        q = _HASHES.match(self.s, j).end()
        if self.s.startswith('"', q):
            return q - j, '"""' if self.s.startswith('"""', q) else '"'
        return None

    def lex_string(self):
        line, col = self.line, self.col
        hashes, quote = self._string_start(self.i)
        self.advance(hashes + len(quote))
        closer = quote + "#" * hashes
        escape = "\\" + "#" * hashes
        self.emit("lit", "<string>", line, col)
        while self.i < self.n and not self._string_ends(closer, quote):
            self._string_char(escape)
        self.space = False

    def _string_ends(self, closer, quote):
        """At the closing delimiter (consumed), or at the line break of an unterminated
        single-line string (left in place)."""
        if self.startswith(closer):
            self.advance(len(closer))
            return True
        return quote == '"' and self.peek() == "\n"

    def _string_char(self, escape):
        """One character of literal text, an escaped character, or an interpolation `\\(...)`."""
        if not self.startswith(escape):
            self.advance()
            return
        self.advance(len(escape))
        if self.peek() == "(":
            self.advance()
            self.space = True
            self.lex_code(interpolation=True)
        else:
            self.advance()  # escaped character


def lex_swift(text):
    lexer = _Lexer(text)
    lexer.lex_code()
    return lexer.tokens


# ---------------------------------------------------------------------------------------------------
# Complexity
# ---------------------------------------------------------------------------------------------------

CONDITION_KEYWORDS = {"if", "guard", "while"}


def complexity_of_tokens(tokens):
    """
    Cyclomatic complexity: 1 + one per decision point.
      if, guard, while (repeat-while counts once, on its `while`), for-in, catch    +1 each
      switch `case` label (one per label, however many patterns it lists)          +1 each
      each extra condition in an if/guard/while condition list (`if a, let b`)     +1 each
      &&, ||, ??                                                                    +1 each
      ternary `?:`                                                                  +1 each
    Not counted: `default`, `else`, `where`, `#if` directives, `case` inside a condition
    (`if case`, `for case`), keywords used as member names (`.default`, `x.for`) or as argument
    labels (`f(x, for: y)`, `func f(for x: T)`).
    """
    return 1 + sum(_decisions_at(tokens, i) for i in range(len(tokens)))


def _decisions_at(tokens, i):
    """Decision points the token at i adds."""
    t = tokens[i]
    if t.kind == "op":
        return _operator_decisions(t)
    if _is_branch_keyword(tokens, i):
        return _keyword_decisions(tokens, i)
    return 0


def _operator_decisions(t):
    if t.text == "?":
        return int(t.space_before)  # ternary; `a?.b`, `try?` and `Int?` have no space before
    return int(t.text in ("&&", "||", "??"))


def _is_branch_keyword(tokens, i):
    """A keyword, and not one used as a member name or an argument label."""
    return tokens[i].kind == "kw" and not _is_member(tokens, i) and not _is_argument_label(tokens, i)


def _keyword_decisions(tokens, i):
    text = tokens[i].text
    if text in CONDITION_KEYWORDS:
        return 1 + _extra_conditions(tokens, i + 1)
    if text == "case":
        return int(not _is_pattern_condition(tokens, i))
    return int(text in ("for", "catch"))


def _is_pattern_condition(tokens, i):
    """`case` inside a condition (`if case`, `for case`, `guard x, case`) is not a switch label."""
    return i > 0 and tokens[i - 1].text in ("if", "guard", "while", "for", ",")


def _is_member(tokens, i):
    """`.default`, `x.for`: the token follows a `.` (alone, or ending an operator such as `?.`)."""
    return i > 0 and tokens[i - 1].kind == "op" and tokens[i - 1].text.endswith(".")


_NO_TOKEN = Token(0, 0, "", "", False)


def _token_at(tokens, j):
    return tokens[j] if j < len(tokens) else _NO_TOKEN


def _is_argument_label(tokens, i):
    """A keyword used as an argument label: `f(x, for: y)`, or `func f(for x: T)` in a declaration."""
    nxt = _token_at(tokens, i + 1)
    if nxt.text == ":":
        return True
    return tokens[i].text == "for" and nxt.kind == "id" and _token_at(tokens, i + 2).text == ":"


def _extra_conditions(tokens, i):
    """Counts the top-level commas of the condition list that starts at i (up to its `{`, or the
    `else` of a guard)."""
    depth = 0
    extra = 0
    for t in itertools.islice(tokens, i, None):
        if depth == 0:
            if (t.kind, t.text) in _CONDITION_ENDS:
                break
            extra += (t.kind, t.text) == ("punct", ",")
        depth += _NESTING.get((t.kind, t.text), 0)
    return extra


_CONDITION_ENDS = {("punct", "{"), ("kw", "else")}
_NESTING = {("punct", "("): 1, ("punct", "["): 1, ("punct", ")"): -1, ("punct", "]"): -1}


def calculate_cyclomatic_complexity(source_code: str) -> int:
    """Complexity of a snippet of Swift source."""
    return complexity_of_tokens(lex_swift(source_code))


def calculate_crap(complexity: int, coverage_fraction: float) -> float:
    cov = max(0.0, min(1.0, coverage_fraction))
    comp = float(complexity)
    return round((comp ** 2) * ((1.0 - cov) ** 3) + comp, 2)


# ---------------------------------------------------------------------------------------------------
# Coverage records
# ---------------------------------------------------------------------------------------------------

def demangle_symbols(symbols: list) -> list:
    """Batch-demangles Swift symbols with `xcrun swift-demangle`; returns them unchanged when that fails."""
    if not symbols:
        return []
    results = _run_demangler(symbols)
    if len(results) != len(symbols):
        return symbols
    return [_FILE_PREFIX.sub("", item, count=1).strip() for item in results]


def _run_demangler(symbols):
    """Demangled lines, or none when the tool is missing or fails."""
    try:
        proc = subprocess.run(
            ["xcrun", "swift-demangle", "--simplified", "--compact"],
            input="\n".join(symbols),
            capture_output=True,
            text=True,
            check=True,
        )
    except Exception:
        return []
    return proc.stdout.splitlines()


class _SourceFile:
    def __init__(self, path):
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            raw = b""
        self.byte_lines = raw.split(b"\n")
        self.tokens = lex_swift(raw.decode("utf-8", errors="replace"))
        self.positions = [t.pos for t in self.tokens]

    def char_pos(self, line, byte_col):
        """llvm-cov columns count bytes; tokens count characters."""
        if 1 <= line <= len(self.byte_lines):
            prefix = self.byte_lines[line - 1][: max(0, byte_col - 1)]
            return (line, len(prefix.decode("utf-8", errors="replace")) + 1)
        return (line, byte_col)

    def tokens_in(self, start, end, holes):
        """Tokens starting in [start, end) and in none of the hole ranges."""
        lo = bisect.bisect_left(self.positions, start)
        hi = bisect.bisect_left(self.positions, end)
        out = []
        for t in self.tokens[lo:hi]:
            p = t.pos
            if not any(hs <= p < he for hs, he in holes):
                out.append(t)
        return out


def _merge_duplicates(functions):
    """One record per source location; execution counts of identical region layouts are summed."""
    merged = {}  # insertion ordered: a replaced record keeps the place of the first one
    for fn in functions:
        regions = fn.get("regions")
        if regions:
            key = (fn["filenames"][0], regions[0][0], regions[0][1])
            kept = merged.get(key)
            merged[key] = _copy_record(fn) if kept is None else _merge_record(kept, fn)
    return list(merged.values())


def _copy_record(fn):
    return {**fn, "regions": [list(r) for r in fn["regions"]]}


def _merge_record(kept, fn):
    """Sums `fn` into `kept` when their regions line up; otherwise keeps the one with more regions hit."""
    if _same_layout(kept["regions"], fn["regions"]):
        for a, b in zip(kept["regions"], fn["regions"]):
            a[4] += b[4]
        kept["count"] = kept.get("count", 0) + fn.get("count", 0)
        return kept
    if _regions_hit(fn) > _regions_hit(kept):
        return _copy_record(fn)
    return kept


def _same_layout(a, b):
    return len(a) == len(b) and all(x[:4] == y[:4] for x, y in zip(a, b))


def _regions_hit(fn):
    return sum(r[4] > 0 for r in fn["regions"])


def _region_kind(r):
    return r[7] if len(r) > 7 else REGION_CODE


class _Sources(dict):
    """Source files by path, read and lexed on first use."""

    def __missing__(self, path):
        src = self[path] = _SourceFile(path)
        return src


class _Entry:
    """One coverage record located in its source file, in character positions."""

    def __init__(self, fn, name, sources):
        self.fn = fn
        self.name = name
        self.path = fn["filenames"][0]
        self.src = sources[self.path]
        regions = fn["regions"]
        self.start = self.src.char_pos(regions[0][0], regions[0][1])
        self.end = max(self.src.char_pos(r[2], r[3]) for r in regions)
        self.skipped = [
            (self.src.char_pos(r[0], r[1]), self.src.char_pos(r[2], r[3]))
            for r in regions
            if _region_kind(r) == REGION_SKIPPED
        ]
        self.implicit = "implicit closure" in name

    def holes(self, ranges):
        """Ranges of other records (closures, local functions) that lie inside this one."""
        return [r for r in ranges.get(self.path, ()) if self._strictly_contains(*r)]

    def _strictly_contains(self, s, e):
        return self.start <= s and e <= self.end and (s, e) != (self.start, self.end)


def _load_export(path, cov_data):
    if cov_data is not None:
        return cov_data
    if not os.path.exists(path):
        raise FileNotFoundError(f"Export file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _app_functions(cov_data, root, roots):
    """The records of files under the source roots, duplicates merged."""
    all_functions = cov_data.get("data", [{}])[0].get("functions", [])
    return _merge_duplicates(
        fn for fn in all_functions
        if fn.get("filenames") and in_source_roots(fn["filenames"][0], root, roots)
    )


def _explicit_ranges(entries):
    """Source ranges by file of every record except implicit closures. Explicit closures and local
    functions are scored on their own and cut out of their parents; implicit closures (the right side
    of &&, ||, ??, autoclosure arguments) stay in their parent."""
    by_file = {}
    for e in entries:
        if not e.implicit:
            by_file.setdefault(e.path, []).append((e.start, e.end))
    return by_file


def _scored_entries(entries, include_implicit):
    return [e for e in entries if include_implicit or not e.implicit]


def _region_coverage(fn):
    """(covered, total, fraction) of the code regions; a record without any counts by its call count."""
    code = _code_regions(fn)
    covered = sum(r[4] > 0 for r in code)
    if code:
        return covered, len(code), covered / len(code)
    return 0, 0, float(fn.get("count", 0) > 0)


def _code_regions(fn):
    return [r for r in fn["regions"] if _region_kind(r) == REGION_CODE]


def _score_entry(e, ranges, root, threshold):
    tokens = e.src.tokens_in(e.start, e.end, e.holes(ranges) + e.skipped)
    complexity = complexity_of_tokens(tokens)
    covered, total, cov_fraction = _region_coverage(e.fn)
    crap_score = calculate_crap(complexity, cov_fraction)
    rel_path = e.path[len(root):] if e.path.startswith(root) else e.path
    return {
        "id": f"{rel_path}:{e.start[0]}:{e.name}",
        "file": rel_path,
        "line": e.start[0],
        "end_line": e.end[0],
        "name": e.name,
        "raw_symbol": e.fn["name"],
        "call_count": e.fn.get("count", 0),
        "complexity": complexity,
        "coverage": round(cov_fraction * 100, 1),
        "covered_regions": covered,
        "total_regions": total,
        "crap": crap_score,
        "is_crap": crap_score > threshold,
    }


def extract_function_data(
    export_json_path: str,
    project_dir: str,
    include_implicit: bool = False,
    threshold: float = SWIFT_DEFAULT_THRESHOLD,
    source_roots: tuple = (),
    project_name: str = "",
    cov_data: dict = None,
) -> dict:
    """Parses llvm-cov export.json (or its already loaded `cov_data`) and computes CRAP scores for every
    function in a file under one of `source_roots` (paths relative to `project_dir`; empty means every
    file inside `project_dir`)."""
    cov_data = _load_export(export_json_path, cov_data)
    root = os.path.abspath(project_dir) + "/"
    roots = normalize_roots(source_roots)
    app_funcs = _app_functions(cov_data, root, roots)
    names = demangle_symbols([fn["name"] for fn in app_funcs])
    sources = _Sources()
    entries = [_Entry(fn, name, sources) for fn, name in zip(app_funcs, names)]
    ranges = _explicit_ranges(entries)
    scored = _scored_entries(entries, include_implicit)
    records = [_score_entry(e, ranges, root, threshold) for e in scored]
    skipped_implicit = len(entries) - len(scored)
    return build_report(records, root, roots, threshold, project_name, skipped_implicit, SWIFT_INPUTS)


SWIFT_INPUTS = (
    "Region coverage from <code>llvm-cov export</code>; cyclomatic complexity from lexed Swift tokens "
    "over each function's exact source range, nested closures scored separately. "
    "%%SKIPPED%% implicit closures are counted in their parents."
)


def build_report(records, root, roots, threshold, project_name, skipped_implicit=0, inputs="") -> dict:
    """Sorts and keys scored function records and wraps them with their summary.
    `inputs` is the HTML note that says where coverage and complexity came from."""
    records.sort(key=lambda r: (-r["crap"], -r["complexity"], r["file"], r["line"]))
    _assign_keys(records)
    return {
        "project": project_name or os.path.basename(root.rstrip("/")),
        "source_roots": list(roots),
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "threshold": threshold,
        "inputs": inputs,
        "summary": _summary(records, skipped_implicit),
        "functions": records,
    }


def _summary(records, skipped_implicit):
    total = len(records)
    crap = _count(records, lambda r: r["is_crap"])
    return {
        "total_functions": total,
        "crap_functions": crap,
        "crap_percentage": _percent(crap, total),
        "pass_functions": total - crap,
        "zero_coverage_functions": _count(records, lambda r: r["covered_regions"] == 0),
        "average_crap": _average(records, "crap", 2),
        "max_crap": max((r["crap"] for r in records), default=0.0),
        "average_complexity": _average(records, "complexity", 2),
        "average_coverage": _average(records, "coverage", 1),
        "skipped_implicit_closures": skipped_implicit,
    }


def _count(records, predicate):
    return sum(1 for r in records if predicate(r))


def _percent(part, whole):
    return round(part / whole * 100, 2) if whole else 0.0


def _average(records, field, digits):
    return round(sum(r[field] for r in records) / len(records), digits) if records else 0.0


def normalize_roots(source_roots) -> tuple:
    """'Sources/App', './Sources/App/' -> 'Sources/App/'; '' and '.' mean the whole project."""
    out = []
    for r in source_roots or ():
        r = os.path.normpath(r.strip()).lstrip("/")
        if r in ("", "."):
            return ()
        out.append(r + "/")
    return tuple(out)


def in_source_roots(path: str, project_root: str, roots: tuple) -> bool:
    """`path` (absolute) is inside the project and, if roots are given, under one."""
    if not path.startswith(project_root):
        return False
    rel = path[len(project_root):]
    return not roots or rel.startswith(roots)


def display_path(path: str, roots) -> str:
    """Path as shown in reports: without its source root when there is exactly one."""
    if len(roots) == 1 and path.startswith(roots[0]):
        return path[len(roots[0]):]
    return path


def _assign_keys(records):
    """A key that survives line shifts: file + name, with an ordinal for same-named functions
    (e.g. two `closure #1 in` of overloads) in source order."""
    seen = {}
    for r in sorted(records, key=lambda r: (r["file"], r["line"])):
        base = f"{r['file']}::{r['name']}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        r["key"] = base if n == 0 else f"{base}#{n}"


def compare_with_baseline(data: dict, baseline: dict) -> dict:
    """Failing functions that are new, or that score worse than in the baseline."""
    before = _keyed(baseline.get("functions", []))
    rows = data["functions"]
    return {
        "new": _new_failing(rows, before),
        "worse": [{**r, "baseline_crap": before[r["key"]]["crap"]} for r in rows if _is_worse(r, before)],
        "fixed": _fixed_count(rows, before),
        "usable": bool(before),
    }


def _keyed(rows):
    """Rows by key; rows from a baseline written before keys existed are left out."""
    return {r["key"]: r for r in rows if "key" in r}


def _new_failing(rows, before):
    return [r for r in rows if r["is_crap"] and r["key"] not in before]


def _is_worse(r, before):
    """Failing, and scoring more than in the baseline (beyond rounding)."""
    old = before.get(r["key"])
    return r["is_crap"] and old is not None and r["crap"] > old["crap"] + 0.005


def _fixed_count(rows, before):
    """Functions that failed in the baseline and pass now."""
    return sum(1 for r in rows if not r["is_crap"] and before.get(r["key"], {}).get("is_crap"))




def _risk_hotspots(functions: list, limit: int = 8) -> list:
    """Groups over-limit functions by file, worst files first."""
    by_file = {}
    for fn in functions:
        entry = by_file.setdefault(fn["file"], {"file": fn["file"], "crap": 0, "total": 0, "worst": 0.0})
        _tally(entry, fn)
    ranked = [e for e in by_file.values() if e["crap"] > 0]
    ranked.sort(key=lambda e: (e["crap"], e["worst"]), reverse=True)
    return ranked[:limit]


def _tally(entry, fn):
    entry["total"] += 1
    entry["worst"] = max(entry["worst"], fn["crap"])
    entry["crap"] += int(fn["is_crap"])


def _format_generated_at(stamp: str) -> str:
    """Formats an ISO timestamp as '28 Nov 2026, 09:29 UTC'."""
    try:
        moment = datetime.datetime.fromisoformat(stamp).astimezone(
            datetime.timezone.utc
        )
    except ValueError:
        return stamp
    return f"{moment.day} {moment:%b %Y, %H:%M} UTC"


def _hotspots_html(hotspots: list, roots=()) -> str:
    """Renders the hotspot list items; each one filters the table to its file."""
    if not hotspots:
        return '<li class="hs-empty">No function is fail (CRAP > %%T%%).</li>'
    top = hotspots[0]["crap"]
    items = []
    for spot in hotspots:
        path = spot["file"]
        directory, _, name = path.rpartition("/")
        width = round(spot["crap"] / top * 100, 1)
        items.append(
            f'<li><button type="button" class="hs" data-file="{html.escape(path)}" '
            f'title="Show functions in {html.escape(path)}">'
            f'<span class="hs-name">{html.escape(name)}</span>'
            f'<span class="hs-dir">{html.escape(_dir_label(directory, roots))}</span>'
            f'<span class="hs-bar"><span style="width:{width}%"></span></span>'
            f'<span class="hs-n">{spot["crap"]}<span class="hs-of">/{spot["total"]}</span></span>'
            f"</button></li>"
        )
    return "\n".join(items)


def generate_html_report(data: dict) -> str:
    """Generates a self-contained, offline HTML report with live filtering, sorting, and stats."""
    roots = tuple(data.get("source_roots") or ())
    # Replaced in this order: some values contain later tokens (see _lead_fields), and the
    # function data, which is user text, comes last so nothing in it is ever replaced.
    replacements = {**_lead_fields(data, roots), **_summary_fields(data["summary"]), **_context_fields(data, roots)}
    page = HTML_TEMPLATE
    for token, value in replacements.items():
        page = page.replace(token, value)
    return page


def _lead_fields(data, roots):
    return {
        # First: the hotspot list itself contains %%T%%.
        "%%HOTSPOTS%%": _hotspots_html(_risk_hotspots(data["functions"]), roots),
        # Before %%SKIPPED%%: the Swift note contains it.
        "%%INPUTS%%": data.get("inputs") or SWIFT_INPUTS,
        "%%GENERATED%%": html.escape(_format_generated_at(data["generated_at"])),
    }


def _summary_fields(summary):
    total = summary["total_functions"] or 1
    return {
        "%%TOTAL%%": f"{summary['total_functions']:,}",
        "%%CRAP_N%%": f"{summary['crap_functions']:,}",
        "%%CRAP_PCT%%": f"{summary['crap_percentage']:.1f}",
        "%%OK_N%%": f"{summary['pass_functions']:,}",
        "%%ZERO_N%%": f"{summary['zero_coverage_functions']:,}",
        "%%CRAP_W%%": f"{summary['crap_functions'] / total * 100:.4g}",
        "%%OK_W%%": f"{summary['pass_functions'] / total * 100:.4g}",
        "%%MAX%%": f"{summary['max_crap']:.1f}",
        "%%AVG_CX%%": f"{summary['average_complexity']:.1f}",
        "%%AVG_COV%%": f"{summary['average_coverage']:.1f}",
        "%%SKIPPED%%": f"{summary.get('skipped_implicit_closures', 0):,}",
    }


def _context_fields(data, roots):
    threshold = data["threshold"]
    return {
        "%%T%%": f"{threshold:g}",
        "%%DIR_OPTIONS%%": _dir_options(data["functions"], roots),
        "%%PROJECT%%": html.escape(data.get("project") or "Project"),
        "%%SCOPE%%": html.escape(_scope(roots)),
        "%%STRIP_JS%%": json.dumps(roots[0] if len(roots) == 1 else ""),
        "%%T_JS%%": json.dumps(threshold),
        # Escape "</" so no identifier can ever close the <script> element.
        "%%DATA%%": json.dumps(data["functions"], separators=(",", ":")).replace("</", "<\\/"),
    }


def _scope(roots):
    return ", ".join(r.rstrip("/") for r in roots) or "all sources"


def _dir_options(functions, roots):
    directories = sorted({os.path.dirname(fn["file"]) for fn in functions})
    return "\n".join(
        f'<option value="{html.escape(d)}/">{html.escape(_dir_label(d, roots))}</option>'
        for d in directories
    )


def _dir_label(directory, roots):
    """A directory as shown in the report: without the source root, "/" for the root itself."""
    return display_path(directory + "/", roots).rstrip("/") or "/"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>CRAP report · %%PROJECT%%</title>
<style>
  :root {
    --paper: #f5f4f0;
    --surface: #ffffff;
    --ink: #1a1c1e;
    --ink-2: #53575c;
    --ink-3: #868a8f;
    --rule: #e2e0d9;
    --rule-2: #cdc9bf;
    --track: #ebe9e3;
    --crap: #b3261e;
    --crap-tint: #fbe8e5;
        --ok: #2e6b4c;
    --ok-tint: #e3f0e8;
    --ok-bar: #8fb9a1;
    --focus: #2357d9;
    --mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Helvetica, Arial, sans-serif;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --paper: #131416;
      --surface: #1b1c1f;
      --ink: #ecebe7;
      --ink-2: #a8aaad;
      --ink-3: #74777b;
      --rule: #2a2c30;
      --rule-2: #3a3d42;
      --track: #2a2c30;
      --crap: #ff8a7a;
      --crap-tint: #3a1d1a;
      --ok: #79c99e;
      --ok-tint: #17301f;
      --ok-bar: #3f7a5b;
      --focus: #7ea2ff;
    }
  }

  * { box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; }
  body {
    margin: 0;
    background: var(--paper);
    color: var(--ink);
    font: 14px/1.45 var(--sans);
    font-variant-numeric: tabular-nums;
  }
  .page { max-width: 1240px; margin: 0 auto; padding: 28px 32px 48px; }
  :focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; border-radius: 4px; }
  button, input, select { font: inherit; color: inherit; }
  .num { font-variant-numeric: tabular-nums; }

  /* Masthead */
  .mast {
    display: flex; align-items: baseline; justify-content: space-between;
    gap: 8px 24px; flex-wrap: wrap;
    padding-bottom: 14px; border-bottom: 1px solid var(--rule);
  }
  .mast h1 { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: -0.005em; }
  .mast h1 span { color: var(--ink-3); font-weight: 400; margin: 0 6px; }
  .mast p { margin: 0; color: var(--ink-3); font-size: 13px; }

  /* Overview */
  .overview {
    display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
    gap: 48px; padding: 32px 0 36px;
  }
  .eyebrow { margin: 0 0 10px; font-size: 13px; color: var(--ink-2); }
  .verdict-n { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
  .verdict-n strong {
    font-size: 64px; line-height: 0.95; font-weight: 600; letter-spacing: -0.035em; color: var(--crap);
  }
  .verdict-n span { font-size: 17px; color: var(--ink-2); }
  .verdict-n span b { color: var(--ink); font-weight: 600; }

  .dist { display: flex; height: 10px; margin: 26px 0 10px; border-radius: 2px; overflow: hidden; gap: 2px; }
  .dist i { display: block; min-width: 2px; }
  .dist .d-ok { background: var(--ok-bar); }
  .dist .d-crap { background: var(--crap); }
  .legend { display: flex; gap: 6px 22px; flex-wrap: wrap; margin: 0; padding: 0; list-style: none; font-size: 13px; color: var(--ink-2); }
  .legend li { display: flex; align-items: center; gap: 7px; }
  .legend b { color: var(--ink); font-weight: 600; }
  .sw { width: 8px; height: 8px; border-radius: 1px; display: inline-block; }

  .facts {
    display: grid; grid-template-columns: repeat(4, auto); justify-content: start;
    gap: 0 36px; margin: 30px 0 0; padding-top: 18px; border-top: 1px solid var(--rule);
  }
  .facts div { display: flex; flex-direction: column-reverse; gap: 2px; }
  .facts dt { font-size: 12px; color: var(--ink-3); }
  .facts dd { margin: 0; font-size: 20px; font-weight: 600; letter-spacing: -0.01em; }
  .facts dd small { font-size: 13px; font-weight: 400; color: var(--ink-3); margin-left: 1px; }

  .hotspots h2, .list-head h2 { margin: 0; font-size: 13px; font-weight: 600; }
  .hotspots header { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 8px; }
  .hotspots header p { margin: 0; font-size: 12px; color: var(--ink-3); }
  .hotspots ol { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--rule); }
  .hotspots li { border-bottom: 1px solid var(--rule); }
  .hs-empty { padding: 12px 0; color: var(--ink-3); }
  .hs {
    width: 100%; display: grid; grid-template-columns: minmax(0, 1fr) 72px 44px;
    grid-template-rows: auto auto; column-gap: 14px; align-items: center;
    padding: 8px 6px; margin: 0; border: 0; background: none; text-align: left; cursor: pointer;
    border-radius: 3px;
  }
  .hs:hover { background: var(--surface); }
  .hs[aria-pressed="true"] { background: var(--surface); box-shadow: inset 2px 0 0 var(--ink); }
  .hs-name { font-family: var(--mono); font-size: 12.5px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .hs-dir { grid-row: 2; font-size: 11.5px; color: var(--ink-3); }
  .hs-bar { grid-column: 2; grid-row: 1 / span 2; height: 4px; background: var(--track); border-radius: 2px; overflow: hidden; }
  .hs-bar span { display: block; height: 100%; background: var(--crap); opacity: .85; }
  .hs-n { grid-column: 3; grid-row: 1 / span 2; text-align: right; font-weight: 600; }
  .hs-of { color: var(--ink-3); font-weight: 400; font-size: 12px; }

  /* Function list */
  .list { background: var(--surface); border: 1px solid var(--rule); border-radius: 6px; }
  .list-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 16px 18px 0; flex-wrap: wrap; }
  .kbd { font-family: var(--mono); font-size: 11px; color: var(--ink-3); border: 1px solid var(--rule-2); border-radius: 3px; padding: 0 4px; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 10px 12px; align-items: center; padding: 12px 18px 14px; border-bottom: 1px solid var(--rule); }
  .search { flex: 1 1 260px; position: relative; }
  .search input {
    width: 100%; height: 32px; padding: 0 10px 0 30px;
    border: 1px solid var(--rule-2); border-radius: 5px; background: var(--paper);
  }
  .search input::placeholder { color: var(--ink-3); }
  .search svg { position: absolute; left: 9px; top: 9px; width: 14px; height: 14px; color: var(--ink-3); }

  .seg { display: inline-flex; border: 1px solid var(--rule-2); border-radius: 5px; padding: 2px; background: var(--paper); flex-wrap: wrap; }
  .seg button {
    border: 0; background: none; height: 26px; padding: 0 10px; border-radius: 3px; cursor: pointer;
    color: var(--ink-2); font-size: 13px; display: inline-flex; align-items: center; gap: 6px; white-space: nowrap;
  }
  .seg button:hover { color: var(--ink); }
  .seg button[aria-pressed="true"] { background: var(--surface); color: var(--ink); box-shadow: 0 0 0 1px var(--rule-2); }
  .seg .c { color: var(--ink-3); font-size: 12px; }
  .field { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-2); }
  .field select, .field input {
    height: 32px; border: 1px solid var(--rule-2); border-radius: 5px; background: var(--paper); padding: 0 8px;
  }
  .field input { width: 64px; }
  .chip {
    display: none; align-items: center; gap: 6px; height: 28px; padding: 0 4px 0 10px;
    border-radius: 14px; background: var(--ink); color: var(--paper); font-family: var(--mono); font-size: 12px;
  }
  .chip.on { display: inline-flex; }
  .chip button { border: 0; background: none; color: inherit; width: 20px; height: 20px; border-radius: 10px; cursor: pointer; font-size: 14px; line-height: 1; }
  .chip button:hover { background: rgba(127,127,127,.35); }

  table { width: 100%; border-collapse: collapse; }
  thead th {
    position: sticky; top: 0; z-index: 1; background: var(--surface);
    text-align: left; font-weight: 500; font-size: 12px; color: var(--ink-3);
    padding: 0; border-bottom: 1px solid var(--rule);
  }
  thead th button {
    border: 0; background: none; width: 100%; text-align: inherit; padding: 10px 12px; cursor: pointer;
    color: inherit; font-size: inherit; display: flex; gap: 4px; align-items: center; justify-content: inherit;
  }
  thead th:first-child button { padding-left: 18px; }
  thead th button:hover { color: var(--ink); }
  thead th[aria-sort] button { color: var(--ink); }
  thead th[aria-sort="ascending"] button::after { content: "↑"; }
  thead th[aria-sort="descending"] button::after { content: "↓"; }
  th.r, td.r { text-align: right; }
  th.r button { justify-content: flex-end; }
  tbody td { padding: 9px 12px; border-bottom: 1px solid var(--rule); vertical-align: top; }
  tbody td:first-child { padding-left: 18px; }
  tbody td:last-child { padding-right: 18px; }
  tbody tr:last-child td { border-bottom: 0; }
  tbody tr:hover td { background: color-mix(in srgb, var(--paper) 60%, transparent); }

  .score { display: flex; align-items: center; gap: 10px; }
  .score b { width: 34px; text-align: right; font-weight: 600; font-size: 14px; }
  .lvl-crap b { color: var(--crap); }
  .lvl-ok b { color: var(--ink-2); font-weight: 500; }
  .meter { position: relative; width: 72px; height: 4px; background: var(--track); border-radius: 2px; }
  .meter span { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 2px; }
  .meter i { position: absolute; top: -3px; bottom: -3px; width: 2px; margin-left: -1px; background: var(--surface); box-shadow: inset 0 0 0 1px var(--rule-2); z-index: 1; }
  .lvl-crap .meter span { background: var(--crap); }
  .lvl-ok .meter span { background: var(--ok-bar); }

  .cov-low { color: var(--crap); }
  .cov-zero { color: var(--crap); font-weight: 600; }
  .muted { color: var(--ink-3); }

  .fn, .loc { overflow-wrap: anywhere; }
  .fn { font-family: var(--mono); font-size: 12.5px; line-height: 1.5; }
  .fn .ctx { color: var(--ink-3); }
  .fn .typ { color: var(--ink-2); }
  .fn .mem { color: var(--ink); font-weight: 600; }
  .loc { margin-top: 2px; font-family: var(--mono); font-size: 11.5px; color: var(--ink-3); }
  .loc .m-only { display: none; }

  .empty td { padding: 48px 18px; text-align: center; color: var(--ink-2); }
  .empty button { margin-left: 8px; border: 1px solid var(--rule-2); background: var(--paper); border-radius: 5px; padding: 4px 10px; cursor: pointer; }

  .pager { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; padding: 12px 18px; border-top: 1px solid var(--rule); font-size: 13px; color: var(--ink-2); }
  .pager-nav { display: flex; align-items: center; gap: 6px; }
  .pager-nav button { height: 30px; min-width: 30px; border: 1px solid var(--rule-2); background: var(--surface); border-radius: 5px; cursor: pointer; padding: 0 10px; }
  .pager-nav button:disabled { opacity: .4; cursor: default; }

  .notes { margin-top: 28px; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 28px; font-size: 12.5px; color: var(--ink-2); }
  .notes h3 { margin: 0 0 4px; font-size: 12px; font-weight: 600; color: var(--ink); }
  .notes p { margin: 0; }
  .notes code { font-family: var(--mono); font-size: 12px; color: var(--ink); }

  @media (max-width: 900px) {
    .overview { grid-template-columns: 1fr; gap: 36px; }
    .notes { grid-template-columns: 1fr; gap: 16px; }
  }
  @media (max-width: 640px) {
    .page { padding: 20px 16px 36px; }
    .overview { padding-top: 24px; }
    .verdict-n strong { font-size: 52px; }
    .facts { grid-template-columns: repeat(2, auto); gap: 14px 36px; }
    .list { border-radius: 0; border-left: 0; border-right: 0; margin: 0 -16px; }
    .list-head, .toolbar, .pager { padding-left: 16px; padding-right: 16px; }
    .kbd-hint { display: none; }
    table { table-layout: fixed; }
    thead th[data-col="crap"] { width: 64px !important; }
    thead th[data-col="coverage"] { width: 72px !important; }
    .col-cx { display: none; }
    .loc .m-only { display: inline; }
    .meter { display: none; }
    .score b { width: auto; }
    tbody td, thead th button { padding-left: 8px; padding-right: 8px; }
    tbody td:first-child, thead th:first-child button { padding-left: 16px; }
    tbody td:last-child { padding-right: 16px; }
  }
</style>
</head>
<body>
<div class="page">
  <header class="mast">
    <h1>%%PROJECT%%<span>/</span>CRAP report</h1>
    <p>%%SCOPE%% · generated %%GENERATED%%</p>
  </header>

  <section class="overview" aria-label="Summary">
    <div>
      <p class="eyebrow">Pass / fail against CRAP threshold %%T%%</p>
      <div class="verdict-n">
        <strong>%%CRAP_N%%</strong>
        <span>of <b>%%TOTAL%%</b> functions · %%CRAP_PCT%%%</span>
      </div>
      <div class="dist" aria-hidden="true">
        <i class="d-ok" style="flex-basis:%%OK_W%%%"></i>
        <i class="d-crap" style="flex-basis:%%CRAP_W%%%"></i>
      </div>
      <ul class="legend">
        <li><span class="sw" style="background:var(--ok-bar)"></span><b>%%OK_N%%</b> pass (CRAP ≤ %%T%%)</li>
        <li><span class="sw" style="background:var(--crap)"></span><b>%%CRAP_N%%</b> fail (CRAP > %%T%%)</li>
      </ul>
      <dl class="facts">
        <div><dt>Worst score</dt><dd>%%MAX%%</dd></div>
        <div><dt>Average coverage</dt><dd>%%AVG_COV%%<small>%</small></dd></div>
        <div><dt>Average complexity</dt><dd>%%AVG_CX%%</dd></div>
        <div><dt>Never executed</dt><dd>%%ZERO_N%%</dd></div>
      </dl>
    </div>

    <aside class="hotspots" aria-labelledby="hs-title">
      <header>
        <h2 id="hs-title">Where the risk concentrates</h2>
        <p>over limit / all functions</p>
      </header>
      <ol>
%%HOTSPOTS%%
      </ol>
    </aside>
  </section>

  <section class="list" id="list" aria-labelledby="list-title">
    <div class="list-head">
      <h2 id="list-title">Functions</h2>
      <span class="kbd-hint muted" style="font-size:12px">Press <span class="kbd">/</span> to search</span>
    </div>
    <div class="toolbar">
      <label class="search">
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="7" cy="7" r="5"/><path d="m11 11 3.5 3.5"/></svg>
        <input type="search" id="q" placeholder="Function, type or file" aria-label="Search functions, types or files" autocomplete="off" spellcheck="false">
      </label>
      <div class="seg" role="group" aria-label="Risk level">
        <button type="button" data-risk="all" aria-pressed="true">All <span class="c">%%TOTAL%%</span></button>
        <button type="button" data-risk="crap" aria-pressed="false">Fail <span class="c">%%CRAP_N%%</span></button>
        <button type="button" data-risk="pass" aria-pressed="false">Pass <span class="c">%%OK_N%%</span></button>
        <button type="button" data-risk="uncovered" aria-pressed="false">Untested <span class="c">%%ZERO_N%%</span></button>
      </div>
      <label class="field">Area
        <select id="dir">
          <option value="">All</option>
%%DIR_OPTIONS%%
        </select>
      </label>
      <label class="field">Score ≥
        <input type="number" id="min" min="0" step="1" value="0" inputmode="decimal">
      </label>
      <span class="chip" id="fileChip"><span id="fileChipText"></span><button type="button" id="fileClear" aria-label="Clear file filter">×</button></span>
    </div>

    <table>
      <thead>
        <tr>
          <th data-col="crap" style="width:150px"><button type="button">CRAP</button></th>
          <th data-col="complexity" class="r col-cx" style="width:96px"><button type="button">Complexity</button></th>
          <th data-col="coverage" class="r" style="width:96px"><button type="button">Coverage</button></th>
          <th data-col="name"><button type="button">Function</button></th>
        </tr>
      </thead>
      <tbody id="rows"></tbody>
    </table>

    <div class="pager">
      <span id="range" aria-live="polite"></span>
      <div class="pager-nav">
        <label class="field">Rows
          <select id="size">
            <option value="50" selected>50</option>
            <option value="100">100</option>
            <option value="250">250</option>
            <option value="all">All</option>
          </select>
        </label>
        <button type="button" id="prev" aria-label="Previous page">‹</button>
        <span id="pageNo" class="num"></span>
        <button type="button" id="next" aria-label="Next page">›</button>
      </div>
    </div>
  </section>

  <section class="notes" aria-label="Method">
    <div>
      <h3>Score</h3>
      <p><code>CRAP = cx² × (1 − cov)³ + cx</code>. Complexity that tests never reach grows the score fast; a fully covered function scores exactly its complexity.</p>
    </div>
    <div>
      <h3>Threshold</h3>
      <p>Pass when CRAP ≤ %%T%%; fail when CRAP > %%T%%. The default is 8 for Swift and 6 for Python (the original article used 30); this project uses %%T%%.</p>
    </div>
    <div>
      <h3>Inputs</h3>
      <p>%%INPUTS%%</p>
    </div>
  </section>
</div>

<script>
const DATA = %%DATA%%;
const LIMIT = %%T_JS%%;
const STRIP = %%STRIP_JS%%;
const SCALE = Math.max(LIMIT * 2, ...DATA.map(f => f.crap));

const $ = id => document.getElementById(id);
const state = { q: '', risk: 'all', dir: '', file: '', min: 0, col: 'crap', asc: false, size: 50, page: 1, rows: DATA };

const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function level(f) {
  return f.is_crap ? 'crap' : 'ok';
}

// "closure #1 in static Foo.bar(_:)" -> context, type, member
function splitName(name) {
  const cut = Math.max(name.lastIndexOf(' in '), name.lastIndexOf(' of '));
  let ctx = cut >= 0 ? name.slice(0, cut + 4) : '';
  let main = cut >= 0 ? name.slice(cut + 4) : name;
  const mod = main.match(/^(static |class )/);
  if (mod) { ctx += mod[1]; main = main.slice(mod[1].length); }
  const paren = main.indexOf('(');
  const head = paren >= 0 ? main.slice(0, paren) : main;
  const dot = paren >= 0 ? head.lastIndexOf('.') : head.indexOf('.');
  return { ctx, typ: dot >= 0 ? main.slice(0, dot + 1) : '', mem: dot >= 0 ? main.slice(dot + 1) : main };
}

function matches(f) {
  if (state.risk === 'crap' && !f.is_crap) return false;
  if (state.risk === 'pass' && f.is_crap) return false;
  if (state.risk === 'uncovered' && f.coverage > 0) return false;
  if (f.crap < state.min) return false;
  if (state.file && f.file !== state.file) return false;
  if (state.dir && !(f.file.startsWith(state.dir) && f.file.indexOf('/', state.dir.length) < 0)) return false;
  if (state.q) {
    const q = state.q;
    return f.name.toLowerCase().includes(q) || f.file.toLowerCase().includes(q) || String(f.line) === q;
  }
  return true;
}

function update() {
  const { col, asc } = state;
  state.rows = DATA.filter(matches).sort((a, b) => {
    const d = typeof a[col] === 'string' ? a[col].localeCompare(b[col]) : a[col] - b[col];
    return (asc ? d : -d) || b.crap - a.crap;
  });
  state.page = 1;
  render();
}

function row(f) {
  const lvl = level(f);
  const n = splitName(f.name);
  const fill = Math.min(100, f.crap / SCALE * 100);
  const covCls = f.coverage === 0 ? 'cov-zero' : f.coverage < 50 ? 'cov-low' : '';
  const label = lvl === 'crap' ? 'fail' : 'pass';
  return `<tr>
    <td><div class="score lvl-${lvl}" title="${label}"><b>${f.crap.toFixed(1)}</b><span class="meter"><span style="width:${fill}%"></span><i style="left:${LIMIT / SCALE * 100}%"></i></span></div></td>
    <td class="r col-cx">${f.complexity}</td>
    <td class="r ${covCls}">${f.coverage.toFixed(f.coverage % 1 ? 1 : 0)}<span class="muted">%</span></td>
    <td><div class="fn"><span class="ctx">${esc(n.ctx)}</span><span class="typ">${esc(n.typ)}</span><span class="mem">${esc(n.mem)}</span></div>
      <div class="loc">${esc(STRIP && f.file.startsWith(STRIP) ? f.file.slice(STRIP.length) : f.file)}:${f.line}<span class="m-only"> · cx ${f.complexity}</span></div></td>
  </tr>`;
}

function render() {
  const total = state.rows.length;
  const size = state.size === 'all' ? Math.max(total, 1) : state.size;
  const pages = Math.max(1, Math.ceil(total / size));
  state.page = Math.min(state.page, pages);
  const start = (state.page - 1) * size;
  const end = Math.min(start + size, total);

  $('rows').innerHTML = total
    ? state.rows.slice(start, end).map(row).join('')
    : '<tr class="empty"><td colspan="4">No functions match these filters.<button type="button" id="reset">Clear filters</button></td></tr>';
  if (!total) $('reset').addEventListener('click', resetFilters);

  $('range').textContent = total ? `${(start + 1).toLocaleString()}–${end.toLocaleString()} of ${total.toLocaleString()}` : '0 results';
  $('pageNo').textContent = `${state.page} / ${pages}`;
  $('prev').disabled = state.page <= 1;
  $('next').disabled = state.page >= pages;

  document.querySelectorAll('thead th').forEach(th => {
    if (th.dataset.col === state.col) th.setAttribute('aria-sort', state.asc ? 'ascending' : 'descending');
    else th.removeAttribute('aria-sort');
  });
  document.querySelectorAll('[data-risk]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.risk === state.risk)));
  document.querySelectorAll('.hs').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.file === state.file)));
  $('fileChip').classList.toggle('on', !!state.file);
  $('fileChipText').textContent = state.file.split('/').pop();
}

function resetFilters() {
  Object.assign(state, { q: '', risk: 'all', dir: '', file: '', min: 0 });
  $('q').value = ''; $('dir').value = ''; $('min').value = 0;
  update();
}

$('q').addEventListener('input', e => { state.q = e.target.value.trim().toLowerCase(); update(); });
$('q').addEventListener('keydown', e => { if (e.key === 'Escape' && e.target.value) { e.target.value = ''; state.q = ''; update(); } });
$('dir').addEventListener('change', e => { state.dir = e.target.value; update(); });
$('min').addEventListener('input', e => { state.min = parseFloat(e.target.value) || 0; update(); });
$('size').addEventListener('change', e => { state.size = e.target.value === 'all' ? 'all' : +e.target.value; update(); });
$('prev').addEventListener('click', () => { state.page--; render(); });
$('next').addEventListener('click', () => { state.page++; render(); });
$('fileClear').addEventListener('click', () => { state.file = ''; update(); });
document.querySelectorAll('[data-risk]').forEach(b => b.addEventListener('click', () => { state.risk = b.dataset.risk; update(); }));
document.querySelectorAll('.hs').forEach(b => b.addEventListener('click', () => {
  state.file = state.file === b.dataset.file ? '' : b.dataset.file;
  update();
  if (state.file) $('list').scrollIntoView({ behavior: 'smooth', block: 'start' });
}));
document.querySelectorAll('thead th').forEach(th => th.querySelector('button').addEventListener('click', () => {
  const col = th.dataset.col;
  state.asc = state.col === col ? !state.asc : col === 'name' || col === 'coverage';
  state.col = col;
  update();
}));
document.addEventListener('keydown', e => {
  if (e.key === '/' && !/^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) {
    e.preventDefault();
    $('q').focus();
  }
});

update();
</script>
</body>
</html>
"""


def print_terminal_summary(data: dict, comparison: dict = None) -> None:
    """Prints a styled terminal summary of CRAP scores and comparison against baseline."""
    thresh = data["threshold"]
    _print_totals(data["summary"], thresh)
    _print_failing([f for f in data["functions"] if f["is_crap"]], thresh)
    if comparison is not None:
        _print_comparison(comparison)
    print("=" * 70 + "\n")


def _print_totals(s, thresh):
    print("\n" + "=" * 70)
    print("                    CRAP SCORE RISK ANALYSIS")
    print("=" * 70)
    print(f"Evaluated Functions : {s['total_functions']:,}")
    print(
        f"Fail (> {thresh:g})  : \033[1;31m{s['crap_functions']:,} ({s['crap_percentage']}%)\033[0m"
    )
    print(
        f"Passing Functions   : \033[1;32m{s['pass_functions']:,}\033[0m (CRAP ≤ {thresh:g})"
    )
    print(f"Zero Coverage Count : {s['zero_coverage_functions']:,}")
    print(
        f"Max CRAP Score      : \033[1;31m{s['max_crap']:.1f}\033[0m (Comp² × (1-cov)³ + Comp)"
    )
    print(f"Average CRAP Score  : {s['average_crap']:.2f}")
    print(f"Average Complexity  : {s['average_complexity']:.1f}")
    print(f"Average Coverage    : {s['average_coverage']:.1f}%")


_SHOWN_FAILING = 15


def _print_failing(crap_list, thresh):
    print("-" * 70)
    print(f"FAILING FUNCTIONS (CRAP > {thresh:g}):")
    print("  CRAP   COMP    COV%  LOCATION & FUNCTION")
    print("-" * 70)
    for item in crap_list[:_SHOWN_FAILING]:
        print(
            f" \033[1;31m{item['crap']:6.1f}\033[0m  {item['complexity']:4d}  {item['coverage']:5.1f}%  "
            f"{item['file']}:{item['line']} ({_shorten(item['name'], 42)})"
        )
    if len(crap_list) > _SHOWN_FAILING:
        print(f"  ... and {len(crap_list) - _SHOWN_FAILING} more high-risk functions.")


def _shorten(name, width):
    return name if len(name) <= width else name[:width - 3] + "..."


def _print_comparison(comparison):
    print("-" * 70)
    if not comparison["usable"]:
        print("\033[1;33mBaseline has no per-function keys; regenerate it with `crap baseline`.\033[0m")
        return
    print(f"BASELINE: {len(comparison['new'])} new failing, "
          f"{len(comparison['worse'])} worse, {comparison['fixed']} fixed")
    for item in comparison["new"]:
        print(f" \033[1;31mNEW  \033[0m {item['crap']:6.1f}  {item['file']}:{item['line']} ({item['name']})")
    for item in comparison["worse"]:
        print(f" \033[1;31mWORSE\033[0m {item['baseline_crap']:6.1f} → {item['crap']:.1f}  "
              f"{item['file']}:{item['line']} ({item['name']})")
