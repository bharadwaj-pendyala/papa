"""papa command-line entry point."""

from __future__ import annotations

import argparse
import difflib
import math
import os
import shutil
import sys
from pathlib import Path

from . import __version__, analyze, baseline, config, inputs
from .models import Run
from .reporters import REPORTERS

EXAMPLES = """\
Examples:
  papa post.md                         check one file
  papa docs/ --max-grade 10            check a folder, fail above grade 10
  papa docs/ --baseline origin/main    fail only files that got harder
  papa 'docs/**/*.md' --exclude 'docs/generated/**'
  cat post.md | papa --stdin-filename post.md
  papa post.md --report concise        file:line:col lines for editors
  papa post.md --report json           findings for scripts and LLMs
  papa post.md --report html -o report.html
  papa docs/ --report sarif -o papa.sarif
  papa docs/ --report github           annotations in GitHub Actions
  papa docs/ --report markdown         a job summary or PR comment
  papa docs/ --max-grade 8 --report junit -o papa.xml

Config:
  papa reads [papa] from the nearest papa.toml, or [tool.papa] from
  pyproject.toml. Keys: max-grade, exclude. Flags override config.

Exit codes:
  0  no file failed a gate (findings alone never fail a run)
  1  at least one file is harder than --max-grade, or rose more than
     --max-regression above its --baseline grade
  2  usage, config, or input error, or no input had prose to check
     (files with no prose are skipped with a note on stderr; --allow-empty
     makes that case exit 0, as pre-commit needs)
"""


# Machine formats always write a document, even when no file had prose.
_ALWAYS_EMIT = ("json", "html", "sarif", "markdown", "github", "junit")


class _HelpFormatter(argparse.RawDescriptionHelpFormatter):
    # Python 3.13 prints "-o, --output FILE"; older versions print "-o FILE, --output FILE".
    # Use the short form everywhere so help reads the same on every supported Python.
    def _format_action_invocation(self, action: argparse.Action) -> str:
        if not action.option_strings or action.nargs == 0:
            return super()._format_action_invocation(action)
        metavar = self._format_args(action, self._get_default_metavar_for_optional(action))
        return f"{', '.join(action.option_strings)} {metavar}"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        if message.startswith("unrecognized arguments:"):
            message += _suggest(self, message.split(":", 1)[1].split())
        self.exit(2, f"papa: error: {message}\nRun 'papa --help' for examples.\n")


def _suggest(parser: argparse.ArgumentParser, unknown: list[str]) -> str:
    options = [o for action in parser._actions for o in action.option_strings if o.startswith("--")]
    for arg in unknown:
        close = difflib.get_close_matches(arg.split("=")[0], options, n=1)
        if close:
            return f"; did you mean '{close[0]}'?"
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="papa",
        description="Hemingway-style readability linting for Markdown and plain text.",
        epilog=EXAMPLES,
        formatter_class=_HelpFormatter,
    )
    if hasattr(parser, "color"):
        # Python 3.14 colors help by default; keep it plain so it reads the same everywhere.
        parser.color = False
    parser.add_argument("files", nargs="*", metavar="PATH",
                        help="files, folders, or quoted globs; '-' or a pipe reads stdin")
    parser.add_argument("--report", choices=list(REPORTERS), default="cli",
                        help="output format (default: cli)")
    parser.add_argument("-o", "--output", metavar="FILE", help="write the report to FILE")
    parser.add_argument("--max-grade", type=_grade, metavar="N",
                        help="exit 1 if a file's consensus grade is above N")
    parser.add_argument("--baseline", metavar="REF",
                        help="gate each file on its grade at git REF instead; "
                             "files new since REF use --max-grade")
    parser.add_argument("--max-regression", type=_grade, metavar="N",
                        help="with --baseline, exit 1 if a grade rose more than N (default: 1)")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="skip paths that match GLOB (repeatable)")
    parser.add_argument("--format", choices=["md", "mdx", "txt"], help="override format detection")
    parser.add_argument("--stdin-filename", metavar="NAME",
                        help="name to show for stdin; its suffix picks the format")
    parser.add_argument("--all", action="store_true", dest="show_all",
                        help="show every finding; by default long output is capped")
    parser.add_argument("--allow-empty", action="store_true",
                        help="exit 0, not 2, when no input has prose to check")
    parser.add_argument("--summary", action="store_true",
                        help="show grades and counts only, without each finding")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="print nothing to stdout; -o files are still written")
    parser.add_argument("--color", choices=["auto", "always", "never"], default="auto",
                        help="color terminal output (default: auto)")
    parser.add_argument("--config", metavar="FILE", help="read settings from FILE")
    parser.add_argument("--no-config", action="store_true", help="ignore papa.toml and pyproject.toml")
    parser.add_argument("--version", action="version", version=f"papa {__version__}")
    return parser


def _grade(value: str) -> float:
    try:
        grade = float(value)
    except ValueError:
        grade = math.nan
    if not math.isfinite(grade) or grade < 0:
        raise argparse.ArgumentTypeError(f"must be a finite number >= 0, got '{value}'")
    return grade


def main(argv: list[str] | None = None) -> int:
    _write_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.summary and args.report != "cli":
        parser.error(f"--summary only works with --report cli, not --report {args.report}")
    if args.max_regression is not None and not args.baseline:
        parser.error("--max-regression needs --baseline REF")
    if args.baseline is not None and (not args.baseline or args.baseline.startswith("-")):
        parser.error(f"--baseline needs a git ref, such as origin/main, not '{args.baseline}'")

    if not args.files and sys.stdin.isatty():
        parser.print_help()
        return 0

    try:
        settings = _settings(args)
        paths, input_errors = _expand(args, settings)
        commit = baseline.resolve(args.baseline) if args.baseline else None
    except (config.ConfigError, inputs.InputError, baseline.BaselineError) as error:
        return _fail(str(error))

    run = Run(analyses=[], skipped=[], errors=input_errors, max_grade=settings.max_grade,
              config=_display_path(settings.path) if settings.path else None,
              baseline=baseline.short(args.baseline) if args.baseline else None,
              max_regression=1.0 if args.max_regression is None else args.max_regression)
    for path in paths:
        _check_one(path, args, run, commit)

    for path, message in run.errors:
        print(f"papa: {path}: {message}", file=sys.stderr)
    for path, reason in run.skipped:
        print(f"papa: skipped {path}: {reason}", file=sys.stderr)

    if (not args.quiet or args.output) and (run.analyses or args.report in _ALWAYS_EMIT):
        try:
            _emit(args, run)
        except OSError as error:
            return _fail(f"cannot write {args.output}: {(error.strerror or str(error)).lower()}")

    if run.errors or not (run.analyses or args.allow_empty):
        return 2
    return 1 if any(a.score.verdict == "fail" for a in run.analyses) else 0


def _expand(args: argparse.Namespace, settings: config.Config) -> tuple[list[str], list[tuple[str, str]]]:
    try:
        return inputs.expand(args.files or [inputs.STDIN], settings.exclude)
    except inputs.AllExcluded as error:
        if not args.allow_empty:
            raise
        print(f"papa: {error}", file=sys.stderr)
        return [], []


def _write_utf8() -> None:
    # On Windows, pipes and redirects use the ANSI code page, which cannot encode most non-Latin text.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def _settings(args: argparse.Namespace) -> config.Config:
    cwd = Path.cwd()
    if args.no_config:
        settings = config.Config()
    else:
        path = Path(args.config) if args.config else config.find(cwd)
        if args.config and not path.is_file():
            raise config.ConfigError(f"config file not found: {args.config}")
        settings = config.load(path) if path else config.Config()

    base = settings.path.parent if settings.path else cwd
    settings.exclude = [inputs.anchor(p, base) for p in settings.exclude]
    settings.exclude += [inputs.anchor(p, cwd) for p in args.exclude]
    if args.max_grade is not None:
        settings.max_grade = args.max_grade
    return settings


def _check_one(path: str, args: argparse.Namespace, run: Run, commit: str | None) -> None:
    label = (args.stdin_filename or "<stdin>") if path == inputs.STDIN else path
    try:
        source = _read(path)
    except OSError as error:
        run.errors.append((label, (error.strerror or str(error)).lower()))
        return
    except UnicodeDecodeError as error:
        run.errors.append((label, f"invalid UTF-8 at byte {error.start}; re-save it as UTF-8"))
        return

    if not source.strip():
        reason = "no prose on stdin; pass a file or pipe text" if path == inputs.STDIN else "no prose found"
        run.skipped.append((label, reason))
        return
    fmt = _detect_format(label, args.format)
    analysis = analyze(source, path=label, fmt=fmt, max_grade=run.max_grade,
                       baseline=_baseline_grade(path, fmt, commit), max_regression=run.max_regression)
    if not analysis.clean.strip():
        run.skipped.append((label, "no prose found (only code or markup)"))
        return
    run.analyses.append(analysis)


def _baseline_grade(path: str, fmt: str, commit: str | None) -> float | None:
    """The file's grade at the baseline commit, or None for a new file, which --max-grade gates."""
    if commit is None or path == inputs.STDIN:
        return None
    old = baseline.source_at(commit, path)
    if not old or not old.strip():
        return None
    before = analyze(old, path=path, fmt=fmt)
    return before.score.consensus if before.clean.strip() else None


def _read(path: str) -> str:
    if path == inputs.STDIN:
        return sys.stdin.buffer.read().decode("utf-8")
    return Path(path).read_bytes().decode("utf-8")


def _detect_format(path: str, override: str | None) -> str:
    if override:
        return override
    suffix = Path(path).suffix.lower()
    return {".txt": "txt", ".mdx": "mdx"}.get(suffix, "md")


def _emit(args: argparse.Namespace, run: Run) -> None:
    to_file = bool(args.output)
    color = args.report == "cli" and not to_file and _color_enabled(args.color)
    width = shutil.get_terminal_size((80, 24)).columns if sys.stdout.isatty() else 80
    rendered = REPORTERS[args.report](run, color=color, width=width, details=not args.summary,
                                      show_all=args.show_all)
    if to_file:
        Path(args.output).write_text(rendered, encoding="utf-8")
        if not args.quiet:
            print(f"papa: wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(rendered)


def _color_enabled(choice: str) -> bool:
    if choice != "auto":
        return choice == "always"
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _fail(message: str) -> int:
    print(f"papa: {message}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
