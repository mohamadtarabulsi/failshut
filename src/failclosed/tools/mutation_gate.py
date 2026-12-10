"""Diff-scoped mutation gate: the tests must notice when a changed guard is broken.

For every line a change adds under the source paths, the gate breaks guards the way
bugs usually do and runs the tests that execute that line:

* flipped comparisons (``<`` becomes ``>=``, ``==`` becomes ``!=``, ``in`` becomes ``not in``);
* boundary shifts (``<`` becomes ``<=``) and integer constants in comparisons moved by one;
* deleted guard branches (an ``if`` with no ``else`` whose body ends in ``raise`` or
  ``return`` is removed).

A mutant the covering tests still pass on is a SURVIVOR. A changed guard that no test
executes is UNTESTED. Either fails the gate (exit 1). When the answer cannot be trusted
(the diff cannot be read, the unmutated tests fail, a run errors or times out) the gate
exits 2: an undecidable result is never reported as green.

Covering tests are found per test file: each test file runs once under coverage, and a
mutant is checked against every test file that executed its line. Mutants run in a
scratch copy of the repository, so the working tree is never modified. A line can opt
out with ``# mutation: skip <reason>`` (for an equivalent mutant).

Settings live in ``[tool.failclosed.mutation]`` in the repository's pyproject.toml:
``src_paths``, ``test_paths``, ``exclude_tests``, ``test_command``, ``mutant_timeout_s``
and ``runner_image`` (empty to run on the host; an image name to run each command in
``docker run`` on the host network, with the repository mounted at ``/work`` and the
``FAILCLOSED_*`` variables of the gate's own environment passed through). Build one from
this repository's Dockerfile with ``docker build --target test -t failclosed-test:local .``;
host networking needs Docker Engine on Linux.

Usage: ``failclosed-mutation-gate [--repo .] [--base origin/main] [--head HEAD]`` (needs the
``gate`` extra, which adds ``coverage``).
Exit codes: 0 every mutant killed, 1 survivor or untested guard, 2 undecidable.
"""

from __future__ import annotations

import argparse
import ast
import copy
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SKIP = re.compile(r"#\s*mutation:\s*skip\b")
_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "*.pyc",
    ".coverage*",
)

_NEGATE: Mapping[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}
_BOUNDARY: Mapping[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
}


class Undecidable(Exception):
    """The gate cannot give a trustworthy answer."""


class Status(StrEnum):
    """What happened to one mutant."""

    KILLED = "killed"
    SURVIVED = "SURVIVED"
    UNTESTED = "UNTESTED"
    UNDECIDABLE = "undecidable"


@dataclass(frozen=True)
class Settings:
    """``[tool.failclosed.mutation]``."""

    src_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    test_command: tuple[str, ...]
    mutant_timeout_s: float
    runner_image: str = ""
    exclude_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class Mutant:
    """One broken copy of one file."""

    path: str
    line: int
    lines: frozenset[int]
    description: str
    source: str


@dataclass
class Report:
    """Per-mutant outcomes."""

    results: list[tuple[Mutant, Status, str]] = field(default_factory=list)

    def exit_code(self) -> int:
        """0 all killed, 1 any survivor or untested, 2 otherwise undecidable.

        Returns:
            The process exit code.
        """
        statuses = {status for _, status, _ in self.results}
        if statuses & {Status.SURVIVED, Status.UNTESTED}:
            return 1
        return 2 if Status.UNDECIDABLE in statuses else 0


# --------------------------------------------------------------------------- settings


def load_settings(repo: Path) -> Settings:
    """Read the gate's settings.

    Args:
        repo: Repository root.

    Returns:
        Settings.

    Raises:
        Undecidable: The section is missing or malformed.
    """
    try:
        data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
        section = data["tool"]["failclosed"]["mutation"]
        return Settings(
            src_paths=tuple(section["src_paths"]),
            test_paths=tuple(section["test_paths"]),
            test_command=tuple(section["test_command"]),
            mutant_timeout_s=float(section["mutant_timeout_s"]),
            runner_image=str(section.get("runner_image", "")),
            exclude_tests=tuple(section.get("exclude_tests", ())),
        )
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError) as exc:
        raise Undecidable(f"cannot read [tool.failclosed.mutation]: {exc!r}") from exc


# --------------------------------------------------------------------------- diff


def parse_diff(diff: str) -> dict[str, set[int]]:
    """Added line numbers per Python file from ``git diff --unified=0`` output.

    Args:
        diff: Diff text.

    Returns:
        ``{path: {line, ...}}`` for ``.py`` files.
    """
    changed: dict[str, set[int]] = {}
    current: str | None = None
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:]
            current = target[2:] if target.startswith("b/") and target.endswith(".py") else None
        elif current is not None and (hunk := _HUNK.match(raw)):
            start, count = int(hunk.group(1)), int(hunk.group(2) or "1")
            changed.setdefault(current, set()).update(range(start, start + count))
    return {path: lines for path, lines in changed.items() if lines}


def changed_lines(repo: Path, base: str, head: str, src_paths: Sequence[str]) -> dict[str, set[int]]:
    """Lines added between the merge base of ``base`` and ``head``.

    Args:
        repo: Repository root.
        base: Base revision.
        head: Head revision.
        src_paths: Only these paths are considered.

    Returns:
        ``{path: {line, ...}}``.

    Raises:
        Undecidable: git failed (unknown revision, not a repository).
    """
    command = ["git", "-C", str(repo), "diff", "--unified=0", "--no-color", "--no-ext-diff"]
    command += ["--diff-filter=AMR", f"{base}...{head}", "--", *src_paths]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Undecidable(f"git diff failed: {exc}") from exc
    if done.returncode != 0:
        raise Undecidable(f"git diff failed: {done.stderr.strip()}")
    return parse_diff(done.stdout)


# --------------------------------------------------------------------------- mutants


def _span(node: ast.AST) -> frozenset[int]:
    first = getattr(node, "lineno", 0)
    last = getattr(node, "end_lineno", None) or first
    return frozenset(range(first, last + 1))


def _is_guard(node: ast.If) -> bool:
    return not node.orelse and isinstance(node.body[-1], ast.Raise | ast.Return)


def _int_constant(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is int


def _compare_edits(node: ast.Compare) -> Iterator[tuple[str, int, object]]:
    """Yield ``(kind, position, replacement)`` edits for one comparison."""
    for position, op in enumerate(node.ops):
        for table in (_NEGATE, _BOUNDARY):
            if (replacement := table.get(type(op))) is not None:
                yield "op", position, replacement
    for position, operand in enumerate([node.left, *node.comparators]):
        if _int_constant(operand):
            yield "const", position, 1
            yield "const", position, -1


def _apply_compare(node: ast.Compare, kind: str, position: int, change: object) -> None:
    if kind == "op" and isinstance(change, type):
        node.ops[position] = change()
        return
    operands = [node.left, *node.comparators]
    target = operands[position]
    if isinstance(target, ast.Constant) and isinstance(target.value, int) and isinstance(change, int):
        target.value = target.value + change


def _nodes(tree: ast.AST) -> list[ast.AST]:
    return list(ast.walk(tree))


def _replace_statement(tree: ast.AST, target: ast.stmt) -> None:
    for parent in ast.walk(tree):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(parent, name, None)
            if isinstance(block, list) and target in block:
                block[block.index(target)] = ast.copy_location(ast.Pass(), target)
                return


def _skipped(source_lines: Sequence[str], lines: frozenset[int]) -> bool:
    return any(_SKIP.search(source_lines[n - 1]) for n in lines if 0 < n <= len(source_lines))


def mutants_for(path: str, source: str, changed: set[int]) -> list[Mutant]:
    """Every mutant of ``source`` that touches a changed line.

    Args:
        path: Repository-relative path (for reporting).
        source: File text.
        changed: Changed line numbers.

    Returns:
        Mutants, in source order.

    Raises:
        Undecidable: The file does not parse.
    """
    try:
        original = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise Undecidable(f"{path} does not parse: {exc}") from exc
    source_lines = source.splitlines()
    found: list[Mutant] = []
    for index, node in enumerate(_nodes(original)):
        if (
            isinstance(node, ast.Compare)
            and (span := _span(node)) & changed
            and not _skipped(source_lines, span)
        ):
            for edit in _compare_edits(node):
                mutated = copy.deepcopy(original)
                target = _nodes(mutated)[index]
                assert isinstance(target, ast.Compare)  # noqa: S101 - same walk order on a deep copy
                before = ast.unparse(target)
                _apply_compare(target, *edit)
                after = ast.unparse(target)
                found.append(
                    Mutant(path, node.lineno, span, f"`{before}` -> `{after}`", ast.unparse(mutated))
                )
        elif isinstance(node, ast.If) and _is_guard(node):
            test_span = _span(node.test)
            if test_span & changed and not _skipped(source_lines, test_span):
                mutated = copy.deepcopy(original)
                target = _nodes(mutated)[index]
                assert isinstance(target, ast.If)  # noqa: S101 - same walk order on a deep copy
                _replace_statement(mutated, target)
                description = f"guard `if {ast.unparse(node.test)}:` deleted"
                found.append(Mutant(path, node.lineno, test_span, description, ast.unparse(mutated)))
    return sorted(found, key=lambda m: (m.line, m.description))


# --------------------------------------------------------------------------- running

# Environment variables passed into ``runner_image`` containers.
PASSED_ENV_PREFIX = "FAILCLOSED_"


def build_command(settings: Settings, workspace: Path, args: Sequence[str]) -> list[str]:
    """The argv for one run, on the host or inside ``runner_image``.

    Args:
        settings: Gate settings.
        workspace: Directory the run happens in.
        args: Command after the interpreter (e.g. ``-m pytest ...``).

    Returns:
        The argv.
    """
    if settings.runner_image:
        mount = f"{workspace}:/work"
        docker = ["docker", "run", "--rm", "--network", "host", "-v", mount, "-w", "/work"]
        # Names only: docker copies each value from this process's environment, so the
        # tests in the container reach the same databases as the gate's caller.
        for name in sorted(n for n in os.environ if n.startswith(PASSED_ENV_PREFIX)):
            docker += ["-e", name]
        return [*docker, settings.runner_image, "python", *args]
    return [sys.executable, *args]


def _test_args(settings: Settings) -> list[str]:
    command = list(settings.test_command)
    if command[:1] == ["python"]:
        command = command[1:]
    return command


def test_files(workspace: Path, settings: Settings) -> list[str]:
    """Test files to map coverage for.

    Args:
        workspace: Repository copy.
        settings: Gate settings.

    Returns:
        Repository-relative test file paths.
    """
    found: list[str] = []
    for root in settings.test_paths:
        for path in sorted((workspace / root).rglob("test_*.py")):
            relative = path.relative_to(workspace).as_posix()
            if not any(fnmatch.fnmatch(relative, pattern) for pattern in settings.exclude_tests):
                found.append(relative)
    return found


def _run(command: Sequence[str], cwd: Path, timeout_s: float) -> tuple[int | None, str]:
    """Run once; return the exit code (``None`` on timeout) and the output's tail.

    Bytecode caching is off: a mutant the same size as the original, written within
    the same second, would otherwise be served from the original's cached bytecode.
    """
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        done = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout_s, check=False
        )
    except subprocess.TimeoutExpired:
        return None, "timed out"
    tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-15:])
    return done.returncode, tail


def coverage_map(
    workspace: Path, settings: Settings, wanted: Mapping[str, set[int]]
) -> dict[tuple[str, int], set[str]]:
    """Which test files execute each changed line. Doubles as the unmutated baseline.

    Args:
        workspace: Repository copy.
        settings: Gate settings.
        wanted: Changed lines per file.

    Returns:
        ``{(path, line): {test_file, ...}}``.

    Raises:
        Undecidable: A test file fails, errors or times out before any mutation.
    """
    import coverage  # noqa: PLC0415 - only needed when there is something to map

    rcfile = workspace / ".mutation-coveragerc"
    rcfile.write_text(
        "[run]\nsource =\n" + "".join(f"    {p}\n" for p in settings.src_paths), encoding="utf-8"
    )
    hits: dict[tuple[str, int], set[str]] = {}
    for number, test_file in enumerate(test_files(workspace, settings)):
        data_file = workspace / f".coverage.mutation.{number}"
        args = [
            "-m",
            "coverage",
            "run",
            f"--rcfile={rcfile}",
            f"--data-file={data_file}",
            *_test_args(settings),
        ]
        code, tail = _run(
            build_command(settings, workspace, [*args, test_file]), workspace, settings.mutant_timeout_s
        )
        if code == 5:  # no tests collected
            continue
        if code != 0:
            raise Undecidable(
                f"baseline run of {test_file} did not pass (exit {code}); fix the suite first\n{tail}"
            )
        data = coverage.CoverageData(basename=str(data_file))
        data.read()
        for path, lines in wanted.items():
            executed = set(data.lines(str((workspace / path).resolve())) or ())
            for line in lines & executed:
                hits.setdefault((path, line), set()).add(test_file)
    return hits


def judge(mutant: Mutant, covering: set[str], workspace: Path, settings: Settings) -> tuple[Status, str]:
    """Run one mutant against its covering tests.

    Args:
        mutant: The mutant.
        covering: Test files that execute its line.
        workspace: Repository copy (restored afterwards).
        settings: Gate settings.

    Returns:
        Status and a short note.
    """
    if not covering:
        return Status.UNTESTED, "no test executes this line"
    target = workspace / mutant.path
    original = target.read_text(encoding="utf-8")
    target.write_text(mutant.source, encoding="utf-8")
    try:
        command = build_command(settings, workspace, [*_test_args(settings), *sorted(covering)])
        code, tail = _run(command, workspace, settings.mutant_timeout_s)
    finally:
        target.write_text(original, encoding="utf-8")
    if code == 1:
        return Status.KILLED, f"{len(covering)} test file(s)"
    if code == 0:
        return Status.SURVIVED, f"{len(covering)} test file(s) still pass: {', '.join(sorted(covering))}"
    return Status.UNDECIDABLE, "timed out" if code is None else f"test run exited {code}: {tail}"


def gate(repo: Path, base: str, head: str) -> Report:
    """Run the whole gate.

    Args:
        repo: Repository root.
        base: Base revision.
        head: Head revision (must be checked out in ``repo``).

    Returns:
        The report.

    Raises:
        Undecidable: The diff, the sources or the baseline cannot be trusted.
    """
    settings = load_settings(repo)
    changed = changed_lines(repo, base, head, settings.src_paths)
    mutants = [
        mutant
        for path, lines in sorted(changed.items())
        for mutant in mutants_for(path, (repo / path).read_text(encoding="utf-8"), lines)
    ]
    report = Report()
    if not mutants:
        return report
    wanted: dict[str, set[int]] = {}
    for mutant in mutants:
        wanted.setdefault(mutant.path, set()).update(mutant.lines)
    with tempfile.TemporaryDirectory(prefix="mutation-") as scratch:
        workspace = Path(scratch) / "repo"
        shutil.copytree(repo, workspace, ignore=_COPY_IGNORE, symlinks=True)
        hits = coverage_map(workspace, settings, wanted)
        for mutant in mutants:
            covering = set().union(*(hits.get((mutant.path, line), set()) for line in mutant.lines))
            report.results.append((mutant, *judge(mutant, covering, workspace, settings)))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry.

    Args:
        argv: Arguments.

    Returns:
        0, 1 or 2 (see the module docstring).
    """
    parser = argparse.ArgumentParser(prog="failclosed-mutation-gate", description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=Path())
    parser.add_argument("--base", default=os.environ.get("MUTATION_BASE", "origin/main"))
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)
    try:
        report = gate(args.repo.resolve(), args.base, args.head)
    except Undecidable as exc:
        print(f"mutation gate: UNDECIDABLE: {exc}", file=sys.stderr)
        return 2
    for mutant, status, note in report.results:
        print(f"{status.value:<11} {mutant.path}:{mutant.line} {mutant.description} ({note})")
    code = report.exit_code()
    verdict = {0: "green", 1: "RED", 2: "UNDECIDABLE"}[code]
    print(f"mutation gate: {verdict}: {len(report.results)} mutant(s) on changed lines", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
