"""`crap` command line: CRAP scores for a Swift project (llvm-cov export) or a Python project
(coverage.py JSON report), gated against a baseline. The format of export_json is detected.

  crap check      score, write the report, exit 1 when a failing function is new or worse than the baseline
  crap baseline   accept the current scores as the new baseline
  crap report     score and write the report, never fail
  crap init       write a commented .crap.toml for the Swift or Python project in the current directory

Settings come from the nearest .crap.toml (searched upward from the current directory, or -C DIR);
command-line options override it. Paths in the file are relative to the directory that holds it.

Everything crap reads and writes lives in .crap/ by default. It writes a .gitignore there that keeps
only the baseline in git; the coverage export and the reports are throwaway.
"""

import argparse
import json
import os
import subprocess
import sys
import tomllib

from . import __version__, python_source
from .analyzer import (
    SWIFT_DEFAULT_THRESHOLD,
    compare_with_baseline,
    extract_function_data,
    generate_html_report,
    print_terminal_summary,
)

CONFIG_NAME = ".crap.toml"
WORK_DIR = ".crap"

DEFAULTS = {
    "name": "",
    "source_roots": [],
    "export_json": ".crap/coverage.json",
    "coverage_command": "",
    "threshold": None,  # unset: SWIFT_DEFAULT_THRESHOLD or PYTHON_DEFAULT_THRESHOLD, by export format
    "baseline": ".crap/baseline.json",
    "report_dir": ".crap",
    "include_implicit": False,
}

INIT_TEMPLATE = """\
# CRAP score settings for `crap` (https://testing.googleblog.com/2011/02/this-code-is-crap.html).
# Paths are relative to this file.{detected}

# Everything crap reads and writes goes in .crap/; only .crap/baseline.json belongs in git
# (crap writes a .crap/.gitignore that says so).

# Shown in the report title; defaults to this directory's name.
# name = "MyApp"

# Only functions in files under these directories are scored; empty = every file in the project.
source_roots = {source_roots}

# Coverage data; the format is detected:
#   Swift:  llvm-cov export (`xcrun llvm-cov export -format=text ... > .crap/coverage.json`)
#   Python: coverage.py JSON (`coverage run --branch -m pytest; coverage json -o .crap/coverage.json`)
export_json = ".crap/coverage.json"

# Shell command that (re)creates export_json, run in this directory when it is missing, older than a
# .swift or .py file in the project, or with --recompute.
{coverage_command}

# A function fails when its CRAP score is above this. Unset, it is 8 for Swift and 6 for Python
# (Swift counts more decision points: guard, ??, each clause of `if let a, let b`).
# The original article used 30.
{threshold}

# Baseline that `crap check` compares against (`crap baseline` writes it, plus an .html next to it).
# Commit this file.
baseline = ".crap/baseline.json"

# Where `crap check` and `crap report` write report.json and report.html.
report_dir = ".crap"
{swift_only}"""

SWIFT_ONLY_TEMPLATE = """
# Swift only: also score compiler-generated implicit closures (&&, ||, ??, autoclosures) on their own.
include_implicit = false
"""

SWIFTPM_COVERAGE = (
    'swift test --enable-code-coverage; mkdir -p .crap && cp "$(swift test --show-codecov-path)" '
    ".crap/coverage.json"
)
# For packages whose tests are a plain executable (a @main runner, no XCTest), which `swift test` can't run
# without Xcode: compile Sources (minus the app's @main) with Tests, run it, and export its coverage.
SWIFTC_COVERAGE = (
    "mkdir -p .crap && rm -f .crap/tests.profraw .crap/coverage.json && "
    "{ find Sources -name '*.swift' -exec grep -L '@main' {} +; find Tests -name '*.swift'; } | tr '\\n' '\\0' | "
    'xargs -0 swiftc -sdk "$(xcrun --show-sdk-path)" -profile-generate -profile-coverage-mapping -o .crap/tests && '
    "LLVM_PROFILE_FILE=.crap/tests.profraw .crap/tests; "
    "xcrun llvm-profdata merge -sparse .crap/tests.profraw -o .crap/tests.profdata && "
    "xcrun llvm-cov export -format=text -instr-profile .crap/tests.profdata .crap/tests > .crap/coverage.json"
)
PYTHON_COVERAGE = (
    "mkdir -p .crap; coverage run --data-file=.crap/.coverage --branch -m {runner}; "
    "coverage json --data-file=.crap/.coverage -o .crap/coverage.json"
)
_NOT_SOURCES = {"build", "dist", "DerivedData", "node_modules", "venv", "__pycache__"}
_NOT_PACKAGES = {"tests", "test", "docs", "doc", "examples", "scripts", "build", "dist", "venv"}


class UsageError(Exception):
    pass


def find_config(start: str):
    """Nearest .crap.toml in `start` or one of its parents, or None."""
    d = os.path.abspath(start)
    while True:
        candidate = os.path.join(d, CONFIG_NAME)
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def load_settings(args) -> dict:
    """Defaults < .crap.toml < command-line options. Adds `project_dir` and `config_path`."""
    start = os.path.abspath(args.directory or os.getcwd())
    config_path = os.path.abspath(args.config) if args.config else find_config(start)
    settings = {**DEFAULTS, **read_config(config_path), **command_line_overrides(args)}
    project_dir = os.path.dirname(config_path) if config_path else start
    return resolve_settings(settings, project_dir, config_path)


def read_config(config_path) -> dict:
    """The settings in a .crap.toml (none without one); unknown keys are an error."""
    if not config_path:
        return {}
    try:
        with open(config_path, "rb") as f:
            loaded = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise UsageError(f"cannot read {config_path}: {e}") from e
    unknown = sorted(set(loaded) - set(DEFAULTS))
    if unknown:
        raise UsageError(f"{config_path}: unknown setting(s): {', '.join(unknown)}")
    return loaded


def command_line_overrides(args) -> dict:
    """The settings given on the command line; options left out are not included."""
    overrides = {
        "name": args.name,
        "source_roots": args.source_root,
        "export_json": args.export_json,
        "coverage_command": args.coverage_command,
        "threshold": args.threshold,
        "baseline": args.baseline,
        "report_dir": args.report_dir,
        "include_implicit": args.include_implicit or None,
    }
    return {k: v for k, v in overrides.items() if v is not None}


def resolve_settings(settings: dict, project_dir: str, config_path) -> dict:
    """Normalizes types and makes the paths absolute (relative to `project_dir`)."""
    if isinstance(settings["source_roots"], str):
        settings["source_roots"] = [settings["source_roots"]]
    if settings["threshold"] is not None:
        settings["threshold"] = parse_threshold(settings["threshold"])
    settings["project_dir"] = project_dir
    settings["config_path"] = config_path
    for key in ("export_json", "baseline", "report_dir"):
        settings[key] = os.path.normpath(os.path.join(project_dir, settings[key]))
    return settings


def parse_threshold(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as e:
        raise UsageError(f"threshold must be a number, got {value!r}") from e


def ensure_coverage(settings: dict, recompute: bool) -> None:
    export = settings["export_json"]
    if not recompute and coverage_is_current(settings):
        return
    command = coverage_command(settings, recompute)
    print(f"==> Gathering coverage: {command}", flush=True)
    result = subprocess.run(command, shell=True, cwd=settings["project_dir"])
    # A failing test run still leaves usable coverage; only a missing export is fatal.
    if not os.path.exists(export):
        raise UsageError(f"coverage command exited {result.returncode} and left no {export}")


def coverage_is_current(settings: dict) -> bool:
    """True when export_json exists and no source file changed after it was written. A stale export
    is still used, with a warning, when there is no coverage_command to recreate it."""
    export = settings["export_json"]
    if not os.path.exists(export):
        return False
    changed = newer_source(settings["project_dir"], os.path.getmtime(export))
    if changed is None:
        return True
    if not settings["coverage_command"]:
        print(f"crap: warning: {changed} changed after {export} was written; scoring the old coverage",
              file=sys.stderr)
        return True
    print(f"==> {os.path.relpath(changed, settings['project_dir'])} changed since the last coverage run",
          flush=True)
    return False


def newer_source(project_dir: str, since: float):
    """The first .swift or .py file in the project modified after `since`, or None."""
    for path in _source_files(project_dir):
        if os.path.getmtime(path) > since:
            return path
    return None


def _source_files(project_dir: str):
    """.swift and .py files under project_dir, skipping hidden directories (.git, .build, .crap, .venv)
    and build output."""
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = filter(_is_scanned_dir, dirs)
        yield from (os.path.join(root, name) for name in filter(_is_source_file, files))


def _is_scanned_dir(name: str) -> bool:
    return not name.startswith(".") and name not in _NOT_SOURCES


def _is_source_file(name: str) -> bool:
    return name.endswith((".swift", ".py"))


def score(settings: dict) -> dict:
    """Scores the coverage file at export_json, as coverage.py JSON or as an llvm-cov export."""
    path = settings["export_json"]
    try:
        with open(path, "r", encoding="utf-8") as f:
            cov_data = json.load(f)
    except (OSError, ValueError) as e:
        raise UsageError(f"cannot read coverage export {path}: {e}") from e
    if python_source.is_coverage_py_report(cov_data):
        warn_without_branches(path, cov_data)
        return python_source.extract_function_data(
            path,
            project_dir=settings["project_dir"],
            threshold=threshold_for(settings, python_source.PYTHON_DEFAULT_THRESHOLD),
            source_roots=settings["source_roots"],
            project_name=settings["name"],
            report=cov_data,
        )
    return extract_function_data(
        export_json_path=path,
        project_dir=settings["project_dir"],
        include_implicit=settings["include_implicit"],
        threshold=threshold_for(settings, SWIFT_DEFAULT_THRESHOLD),
        source_roots=settings["source_roots"],
        project_name=settings["name"],
        cov_data=cov_data,
    )


def threshold_for(settings: dict, language_default: float) -> float:
    """The configured threshold, or the language's default when none is set."""
    return language_default if settings["threshold"] is None else settings["threshold"]


def warn_without_branches(path: str, report: dict) -> None:
    if python_source.has_branch_data(report):
        return
    print(f"crap: warning: {path} has no branch coverage, so untaken branches don't count and CRAP "
          "scores read low; run coverage with --branch", file=sys.stderr)


def coverage_command(settings: dict, recompute: bool) -> str:
    """The configured coverage command; without one, an error that says how to get an export."""
    command = settings["coverage_command"]
    if command:
        return command
    if recompute:
        raise UsageError("--recompute needs coverage_command in .crap.toml or --coverage-command")
    raise UsageError(
        f"coverage export not found at {settings['export_json']}; create it with llvm-cov export or "
        "`coverage json`, or set coverage_command in .crap.toml"
    )


def ensure_gitignore(directory: str, baseline: str) -> None:
    """In a directory named .crap, ignore everything but the baseline (and this file).
    An existing .gitignore is left alone; other directories are the user's to manage."""
    if os.path.basename(os.path.normpath(directory)) != WORK_DIR:
        return
    path = os.path.join(directory, ".gitignore")
    if os.path.exists(path):
        return
    lines = ["# Written by crap: only the baseline belongs in git.", "*", "!.gitignore"]
    if os.path.dirname(baseline) == os.path.normpath(directory):
        lines.append("!" + os.path.basename(baseline))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def write_outputs(data: dict, json_path: str, html_path: str, baseline: str) -> tuple:
    """Writes the JSON and HTML report and returns their paths (announced with `print_saved`)."""
    for path in (json_path, html_path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        ensure_gitignore(os.path.dirname(path), baseline)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(generate_html_report(data))
    return json_path, html_path


def print_saved(paths: tuple) -> None:
    """Printed last, after the summary, so the paths are what is left on screen."""
    json_path, html_path = paths
    print(f"Saved CRAP JSON: {json_path}")
    print(f"Saved CRAP HTML: {html_path}")


def load_comparison(command: str, data: dict, base_json: str):
    """The baseline comparison for `check`; None for `report`."""
    if command != "check":
        return None
    if not os.path.exists(base_json):
        raise UsageError(f"baseline not found at {base_json}; create it with `crap baseline`")
    with open(base_json, "r", encoding="utf-8") as f:
        return compare_with_baseline(data, json.load(f))


def run(args) -> int:
    if args.command == "init":
        return write_config_template(args.directory)
    settings = load_settings(args)
    ensure_coverage(settings, args.recompute)
    data = score(settings)
    if args.command == "baseline":
        return write_baseline(data, settings, args.silent)
    return write_report(args.command, data, settings, args.silent)


def write_config_template(directory) -> int:
    directory = os.path.abspath(directory or os.getcwd())
    target = os.path.join(directory, CONFIG_NAME)
    if os.path.exists(target):
        raise UsageError(f"{target} already exists")
    project = detect_project(directory)
    with open(target, "w", encoding="utf-8") as f:
        f.write(render_config_template(project))
    print(f"Wrote {target}")
    print(f"Detected: {project['kind']}" if project["language"] else
          "No Package.swift, .xcodeproj or pyproject.toml found; set source_roots and coverage_command.")
    return 0


def detect_project(directory: str) -> dict:
    """What `init` can tell from the files in `directory`: language, kind, source roots, coverage command."""
    entries = sorted(os.listdir(directory))
    return _swift_project(directory, entries) or _python_project(directory, entries) or _project(None, "", [], "")


def _project(language, kind, source_roots, coverage) -> dict:
    return {"language": language, "kind": kind, "source_roots": source_roots, "coverage_command": coverage}


def _swift_project(directory: str, entries: list):
    if "Package.swift" not in entries:
        return _xcode_project(directory, entries)
    roots = _existing_dirs(directory, ["Sources"])
    if _tests_without_xctest(os.path.join(directory, "Tests")):
        return _project("swift", "Swift package (SwiftPM, tests without XCTest)", roots, SWIFTC_COVERAGE)
    return _project("swift", "Swift package (SwiftPM)", roots, SWIFTPM_COVERAGE)


def _tests_without_xctest(tests_dir: str) -> bool:
    """True when Tests/ has Swift files and none of them imports XCTest."""
    texts = [_read_text(path) for path in _source_files(tests_dir) if path.endswith(".swift")]
    return bool(texts) and "import XCTest" not in "\n".join(texts)


def _xcode_project(directory: str, entries: list):
    """An Xcode project's sources usually sit in a folder named after it. Its coverage command needs a
    scheme and a derived-data path, so it is left to the user."""
    xcode = [e for e in entries if e.endswith((".xcodeproj", ".xcworkspace"))]
    if not xcode:
        return None
    app = os.path.splitext(xcode[0])[0]
    return _project("swift", f"Xcode project ({xcode[0]})", _existing_dirs(directory, [app]), "")


def _python_project(directory: str, entries: list):
    if not {"pyproject.toml", "setup.py", "setup.cfg"} & set(entries):
        return None
    command = PYTHON_COVERAGE.format(runner=_python_runner(directory, entries))
    return _project("python", "Python project", _python_roots(directory, entries), command)


def _existing_dirs(directory: str, names: list) -> list:
    return [n for n in names if os.path.isdir(os.path.join(directory, n))]


def _python_roots(directory: str, entries: list) -> list:
    """src/ when there is one, else the top-level packages that are not tests or docs."""
    return _existing_dirs(directory, ["src"]) or [e for e in entries if _is_package(directory, e)]


def _is_package(directory: str, name: str) -> bool:
    return name.lower() not in _NOT_PACKAGES and os.path.isfile(os.path.join(directory, name, "__init__.py"))


def _python_runner(directory: str, entries: list) -> str:
    """pytest when the project shows signs of it, else unittest."""
    if {"pytest.ini", "conftest.py"} & set(entries) or _mentions(directory, entries, "pytest"):
        return "pytest"
    return "unittest discover -s tests" if "tests" in entries else "unittest discover"


def _mentions(directory: str, entries: list, word: str) -> bool:
    files = sorted(set(entries) & {"pyproject.toml", "setup.cfg", "tox.ini", "requirements-dev.txt"})
    return any(word in _read_text(os.path.join(directory, name)) for name in files)


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


_INIT_THRESHOLDS = {"swift": int(SWIFT_DEFAULT_THRESHOLD), "python": int(python_source.PYTHON_DEFAULT_THRESHOLD)}


def render_config_template(project: dict) -> str:
    language = project["language"]
    return INIT_TEMPLATE.format(
        detected=f"\n# Written by `crap init` for a {project['kind']}." if language else "",
        source_roots=json.dumps(project["source_roots"]),  # a JSON string array is a valid TOML array
        coverage_command=_setting_line("coverage_command", project["coverage_command"], '"./scripts/coverage.sh"'),
        threshold=_setting_line("threshold", _INIT_THRESHOLDS.get(language), "6"),
        swift_only="" if language == "python" else SWIFT_ONLY_TEMPLATE,
    )


def _setting_line(key: str, value, example: str) -> str:
    """`key = value` in TOML (JSON strings and numbers are valid TOML), or a commented-out example."""
    return f"{key} = {json.dumps(value)}" if value else f"# {key} = {example}"


def write_baseline(data: dict, settings: dict, silent: bool) -> int:
    base_json = settings["baseline"]
    saved = write_outputs(data, base_json, os.path.splitext(base_json)[0] + ".html", base_json)
    if not silent:
        print_terminal_summary(data)
    print_saved(saved)
    return 0


def write_report(command: str, data: dict, settings: dict, silent: bool) -> int:
    """`check` and `report`: writes the report, then gates (`check` only). Returns the exit code."""
    report_dir = settings["report_dir"]
    # The report is written even when `check` then finds no baseline; it is announced either way.
    saved = write_outputs(data, os.path.join(report_dir, "report.json"), os.path.join(report_dir, "report.html"),
                          settings["baseline"])
    try:
        comparison = load_comparison(command, data, settings["baseline"])
        if not silent:
            print_terminal_summary(data, comparison)
    finally:
        print_saved(saved)
    return 1 if gate_fails(comparison) else 0


def gate_fails(comparison) -> bool:
    """A usable baseline is required, and no failing function may be new or worse."""
    return comparison is not None and (not comparison["usable"] or comparison["new"] or comparison["worse"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crap",
        description="CRAP scores for Swift (llvm-cov) or Python (coverage.py) code,\ngated against a baseline.",
        epilog="Each command has its own options; to see them:\n  crap COMMAND --help    e.g. crap check --help",
        formatter_class=argparse.RawDescriptionHelpFormatter,  # keeps the line breaks above
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-C", "--directory", help="start here instead of the current directory")
    common.add_argument("--config", help=f"settings file (default: nearest {CONFIG_NAME})")
    common.add_argument("--name", help="project name in the report title")
    common.add_argument("--source-root", action="append",
                        help="score only files under this directory (repeatable)")
    common.add_argument("--export-json", help="llvm-cov export or coverage.py JSON report")
    common.add_argument("--coverage-command", help="shell command that creates the export JSON")
    common.add_argument("--recompute", action="store_true",
                        help="run the coverage command first, even when no source changed")
    common.add_argument("--threshold", help="fail above this CRAP score (default 8 for Swift, 6 for Python)")
    common.add_argument("--baseline", help="baseline JSON")
    common.add_argument("--report-dir", help="where report.json and report.html go")
    common.add_argument("--include-implicit", action="store_true",
                        help="Swift: score implicit closures on their own")
    common.add_argument("--silent", action="store_true", help="no terminal summary")

    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub.add_parser("check", parents=[common],
                   help="score and fail on failing functions that are new or worse than the baseline")
    sub.add_parser("baseline", parents=[common], help="accept the current scores as the baseline")
    sub.add_parser("report", parents=[common], help="score and write the report without gating")
    init = sub.add_parser("init", help=f"write a commented {CONFIG_NAME} here")
    init.add_argument("-C", "--directory", help="write it in this directory")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (UsageError, FileNotFoundError) as e:
        print(f"crap: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
