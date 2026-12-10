"""Diff-scoped mutation gate: the tests must notice when a changed guard is broken.

Breaks comparisons, guards and raises on added lines and runs the tests that cover them.
"""

from __future__ import annotations

import argparse
import ast
import bisect
import contextlib
import copy
import dataclasses
import fnmatch
import io
import itertools
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
import traceback
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_SKIP = re.compile(r"#\s*mutation:\s*skip\b")
_INTERPRETER = re.compile(r"python(?:3(?:\.\d+)?)?")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
_OCTAL = re.compile(r"[0-3][0-7]{2}")
_C_ESCAPES: Mapping[str, int] = {
    "a": 7,
    "b": 8,
    "t": 9,
    "n": 10,
    "v": 11,
    "f": 12,
    "r": 13,
    '"': 34,
    "\\": 92,
}

SECTION = "[tool.agentfuse.mutation]"
DEFAULT_TEST_GLOBS = ("test_*.py", "*_test.py")
_REQUIRED_KEYS = ("src_paths", "test_paths", "test_command", "mutant_timeout_s")
_OPTIONAL_KEYS = ("test_globs", "exclude_tests", "import_roots", "runner_image")
# Where ``runner_image`` containers see the scratch copy.
CONTAINER_ROOT = "/work"
# Prefix of variables passed into ``runner_image`` containers.
PASSED_ENV_PREFIX = "AGENTFUSE_"
_RCFILE = ".mutation-coveragerc"
_NO_TESTS_COLLECTED = 5  # pytest's exit code when a file holds no tests
_TAIL_LINES = 15
# Signs of pytest-cov and pytest-xdist in ``pytest --help``.
_PYTEST_COV_LOADED = re.compile(r"^\s*--no-cov\b", re.MULTILINE)
_XDIST_LOADED = re.compile(r"--numprocesses\b")
# Lines as Python splits them: only CR, LF and CRLF end a line.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_OPERATOR_WORD = re.compile(r"[<>=!]+|[A-Za-z]+")
# The ``=`` after a self-documenting f-string field (``{a > b=}``).
_SELF_DOCUMENTING = re.compile(r"[ \t\f\r\n)]*=")
# A t-string field (Python 3.14+); its ``str`` holds the expression's text.
_TEMPLATE_FIELD: type[ast.AST] | None = getattr(ast, "Interpolation", None)
# Raises that are not refusals: stubs and iteration ends.
_NOT_REFUSALS = frozenset({"NotImplementedError", "StopIteration", "StopAsyncIteration"})
_BOM = "\ufeff"
# Variables that change git diff's output despite its options.
_GIT_DIFF_ENV = frozenset({"GIT_DIFF_OPTS", "GIT_EXTERNAL_DIFF"})

_OPERATOR_TEXT: Mapping[type[ast.cmpop], str] = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.In: "in",
    ast.NotIn: "not in",
    ast.Is: "is",
    ast.IsNot: "is not",
}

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
    """``[tool.agentfuse.mutation]``, validated by :func:`load_settings`."""

    src_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    test_command: tuple[str, ...]
    mutant_timeout_s: float
    runner_image: str = ""
    exclude_tests: tuple[str, ...] = ()
    test_globs: tuple[str, ...] = DEFAULT_TEST_GLOBS
    import_roots: tuple[str, ...] = ()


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
    """Read and validate the gate's settings.

    Args:
        repo: Directory holding pyproject.toml.

    Returns:
        Settings, with ``test_command`` starting with ``python``.

    Raises:
        Undecidable: The section is missing or malformed.
    """
    try:
        data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise Undecidable(f"cannot read pyproject.toml: {exc}") from exc
    section = _section(data)
    unknown = sorted(set(section) - {*_REQUIRED_KEYS, *_OPTIONAL_KEYS})
    if unknown:
        known = ", ".join((*_REQUIRED_KEYS, *_OPTIONAL_KEYS))
        raise Undecidable(f"{SECTION}: unknown key(s) {', '.join(unknown)} (known keys: {known})")
    missing = [key for key in _REQUIRED_KEYS if key not in section]
    if missing:
        raise Undecidable(f"{SECTION}: {', '.join(missing)} missing")
    settings = Settings(
        src_paths=_repo_dirs(repo, "src_paths", _strings(section, "src_paths")),
        test_paths=_repo_dirs(repo, "test_paths", _strings(section, "test_paths")),
        test_command=_test_command(_strings(section, "test_command")),
        mutant_timeout_s=_timeout(section["mutant_timeout_s"]),
        runner_image=_image(section.get("runner_image", "")),
        exclude_tests=_strings(section, "exclude_tests", default=(), allow_empty=True),
        test_globs=_strings(section, "test_globs", default=DEFAULT_TEST_GLOBS),
        import_roots=_repo_dirs(repo, "import_roots", _strings(section, "import_roots", default=())),
    )
    if not test_files(repo, settings):
        raise Undecidable(
            f"{SECTION}: no file under test_paths {list(settings.test_paths)} matches test_globs "
            f"{list(settings.test_globs)} (after exclude_tests)"
        )
    return settings


def _section(data: Mapping[str, object]) -> Mapping[str, object]:
    node: object = data
    for key in ("tool", "agentfuse", "mutation"):
        if not isinstance(node, dict) or key not in node:
            raise Undecidable(f"pyproject.toml has no {SECTION} table")
        node = node[key]
    if not isinstance(node, dict):
        raise Undecidable(f"{SECTION} must be a table")
    return node


def _strings(
    section: Mapping[str, object],
    key: str,
    *,
    default: tuple[str, ...] | None = None,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if key not in section:
        if default is None:
            raise Undecidable(f"{SECTION}: {key} missing")
        return default
    value = section[key]
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise Undecidable(f"{SECTION}: {key} must be a list of non-empty strings, not {value!r}")
    if not value and not allow_empty:
        raise Undecidable(f"{SECTION}: {key} must not be empty")
    return tuple(value)


def _repo_dirs(repo: Path, key: str, paths: Sequence[str]) -> tuple[str, ...]:
    found: list[str] = []
    for raw in paths:
        relative = PurePosixPath(raw)
        if relative.is_absolute() or ".." in relative.parts:
            raise Undecidable(f"{SECTION}: {key} entry {raw!r} must be relative to the repository root")
        if not _is_dir_exactly(repo, relative):
            raise Undecidable(
                f"{SECTION}: {key} entry {raw!r} is not a directory in the commit under test "
                "(names are case-sensitive)"
            )
        found.append(relative.as_posix())
    return tuple(found)


def _is_dir_exactly(repo: Path, relative: PurePosixPath) -> bool:
    """Whether ``relative`` is a directory in ``repo``, case-sensitively."""
    current = repo
    for part in relative.parts:
        try:
            names = os.listdir(current)
        except OSError:
            return False
        if part not in names:
            return False
        current = current / part
    return current.is_dir() and current.resolve().is_relative_to(repo.resolve())


def _test_command(command: Sequence[str]) -> tuple[str, ...]:
    head, rest = command[0], tuple(command[1:])
    if head == "pytest":
        return ("python", "-m", "pytest", *rest)
    if _INTERPRETER.fullmatch(head) and len(rest) >= 2 and rest[0] == "-m" and not rest[1].startswith("-"):
        return ("python", *rest)
    raise Undecidable(
        f"{SECTION}: test_command must be ['python', '-m', '<module>', ...] (python3 and pythonX.Y "
        f"are accepted, and a bare 'pytest' means python -m pytest), not {list(command)!r}. The command "
        f"runs under the gate's interpreter ({sys.executable}), or python inside runner_image, never "
        "through a shell, a launcher or another interpreter's path: run the gate itself in the "
        "project's test environment"
    )


def _timeout(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise Undecidable(f"{SECTION}: mutant_timeout_s must be a positive number of seconds, not {value!r}")
    return float(value)


def _image(value: object) -> str:
    if not isinstance(value, str) or (value and not _IMAGE.fullmatch(value)):
        raise Undecidable(f"{SECTION}: runner_image must be empty or a docker image name, not {value!r}")
    return value


def test_files(workspace: Path, settings: Settings) -> list[str]:
    """Test files to map coverage for.

    Args:
        workspace: Repository copy.
        settings: Gate settings.

    Returns:
        Repository-relative test file paths, sorted, each once.
    """
    found: set[str] = set()
    for root in settings.test_paths:
        for path in (workspace / root).rglob("*.py"):
            if not path.is_file() or not any(fnmatch.fnmatchcase(path.name, g) for g in settings.test_globs):
                continue
            relative = path.relative_to(workspace).as_posix()
            if not any(fnmatch.fnmatch(relative, pattern) for pattern in settings.exclude_tests):
                found.add(relative)
    return sorted(found)


def default_import_roots(workspace: Path, src_paths: Sequence[str]) -> tuple[str, ...]:
    """The directory that holds the top-level package of each source path.

    ``src/agentfuse`` gives ``src``; a top-level package gives ``.``.

    Args:
        workspace: Repository copy.
        src_paths: Repository-relative source directories.

    Returns:
        Repository-relative directories, each once, in order.
    """
    roots: list[str] = []
    for src in src_paths:
        directory = PurePosixPath(src)
        while directory.parts and (workspace / directory / "__init__.py").is_file():
            directory = directory.parent
        if (root := directory.as_posix()) not in roots:
            roots.append(root)
    return tuple(roots)


# --------------------------------------------------------------------------- git and the diff


def _git(repo: Path, *args: str, config: Sequence[str] = (), env: Mapping[str, str] | None = None) -> str:
    command = ["git", "-C", str(repo)]
    for item in config:
        command += ["-c", item]
    try:
        done = subprocess.run(
            [*command, *args],
            capture_output=True,
            timeout=300,
            check=False,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Undecidable(f"git {args[0]} failed: {exc}") from exc
    if done.returncode != 0:
        raise Undecidable(f"git {args[0]} failed: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout.decode("utf-8", "surrogateescape")


def _check_revision(option: str, revision: str) -> None:
    if not revision or revision.startswith("-"):
        raise Undecidable(f"{option} {revision!r} is not a revision")


def resolve_commit(repo: Path, head: str) -> str:
    """The commit ``head`` names.

    Args:
        repo: Repository root.
        head: Any revision.

    Returns:
        The full commit id.

    Raises:
        Undecidable: ``repo`` is not a repository top level, or ``head`` is not a commit.
    """
    _check_revision("--head", head)
    top = _git(repo, "rev-parse", "--show-toplevel").strip()
    if Path(top).resolve() != repo.resolve():
        raise Undecidable(f"--repo must be the top level of the repository ({top}), not {repo}")
    try:
        return _git(repo, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}").strip()
    except Undecidable as exc:
        raise Undecidable(f"--head {head!r} is not a commit in {repo}") from exc


def materialize(repo: Path, commit: str, workspace: Path) -> None:
    """Write the files tracked in ``commit`` to ``workspace``.

    Uses a throwaway index with hooks off, so the repository is untouched.

    Args:
        repo: Repository root.
        commit: Commit id.
        workspace: Empty or missing directory to fill.

    Raises:
        Undecidable: git failed.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_INDEX_FILE": str(workspace.parent / f"{workspace.name}.index")}
    quiet = ("core.hooksPath=/dev/null", "core.fsmonitor=false")
    _git(repo, "read-tree", commit, env=env, config=quiet)
    _git(repo, "checkout-index", "--all", "--force", f"--prefix={workspace}{os.sep}", env=env, config=quiet)


def _unquote(quoted: str) -> str:
    r"""Undo git's C-style quoting of a path (``"b/caf\303\251.py"``)."""
    if len(quoted) < 2 or not quoted.endswith('"'):
        raise Undecidable(f"cannot read the quoted path {quoted!r} in the diff")
    body, out, index = quoted[1:-1], bytearray(), 0
    while index < len(body):
        char = body[index]
        if char == '"':
            raise Undecidable(f"cannot read the quoted path {quoted!r} in the diff")
        if char != "\\":
            out += char.encode("utf-8", "surrogateescape")
            index += 1
        elif (escape := body[index + 1 : index + 2]) in _C_ESCAPES:
            out.append(_C_ESCAPES[escape])
            index += 2
        elif _OCTAL.fullmatch(body[index + 1 : index + 4]):
            out.append(int(body[index + 1 : index + 4], 8))
            index += 4
        else:
            raise Undecidable(f"cannot read the quoted path {quoted!r} in the diff")
    return out.decode("utf-8", "surrogateescape")


def _diff_target(line: str) -> str | None:
    """The new path of a ``+++`` line; ``None`` for a deleted file."""
    # git appends a tab to a name that contains a space.
    target = line[4:].removesuffix("\t")
    if target.startswith('"'):
        target = _unquote(target)
    if target == "/dev/null":
        return None
    if not target.startswith("b/") or len(target) == 2:
        raise Undecidable(f"cannot read the changed path in the diff line {line!r}")
    return target[2:]


def parse_diff(diff: str) -> dict[str, set[int]]:
    """Added line numbers per Python file from ``git diff`` output.

    Only ``+`` lines count; hunk bodies are read by their line counts.

    Args:
        diff: Diff text, with ``a/`` and ``b/`` prefixes.

    Returns:
        ``{path: {line, ...}}`` for ``.py`` files.

    Raises:
        Undecidable: A ``+++`` line or a hunk cannot be read.
    """
    changed: dict[str, set[int]] = {}
    current: str | None = None
    old_left = new_left = 0  # lines of the current hunk body still to read
    new_line = 0  # new-file line number of the next line
    for line in diff.split("\n"):
        if old_left or new_left:
            old_left, new_left, added = _hunk_line(line, old_left, new_left)
            if added and current is not None:
                changed.setdefault(current, set()).add(new_line)
            new_line += int(line.startswith(("+", " ")))
        elif line.startswith("+++ "):
            target = _diff_target(line)
            current = target if target is not None and target.endswith(".py") else None
        elif line.startswith("@@"):
            if not (hunk := _HUNK.fullmatch(line)):
                raise Undecidable(f"cannot read the diff hunk header {line!r}")
            old_left, new_line, new_left = (
                int(hunk.group(1) or "1"),
                int(hunk.group(2)),
                int(hunk.group(3) or "1"),
            )
    if old_left or new_left:
        raise Undecidable("the diff ends inside a hunk")
    return changed


def _hunk_line(line: str, old_left: int, new_left: int) -> tuple[int, int, bool]:
    """Count one hunk body line against its header.

    Returns:
        Old and new lines still to read, and whether the line was added.
    """
    if line.startswith("\\"):  # "\ No newline at end of file"
        return old_left, new_left, False
    old_left -= int(line.startswith(("-", " ")))
    new_left -= int(line.startswith(("+", " ")))
    if not line.startswith(("+", "-", " ")) or old_left < 0 or new_left < 0:
        raise Undecidable(f"the diff does not match its hunk header at {line!r}")
    return old_left, new_left, line.startswith("+")


def changed_lines(repo: Path, base: str, head: str, src_paths: Sequence[str]) -> dict[str, set[int]]:
    """Lines added between the merge base of ``base`` and ``head``, and ``head``.

    Args:
        repo: Repository root.
        base: Base revision.
        head: Head revision.
        src_paths: Only these paths are considered.

    Returns:
        ``{path: {line, ...}}``.

    Raises:
        Undecidable: git failed or its output cannot be read.
    """
    _check_revision("--base", base)
    _check_revision("--head", head)
    # Pin every option that user config or the environment could change.
    args = ["diff", "--unified=0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff"]
    args += [
        "--no-textconv",
        "--text",
        "--diff-algorithm=myers",
        "--indent-heuristic",
        "--find-renames",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--diff-filter=ACMRT",
        f"{base}...{head}",
        "--",
        *src_paths,
    ]
    config = ("core.quotePath=false", "diff.relative=false", "diff.suppressBlankEmpty=false")
    env = {name: value for name, value in os.environ.items() if name not in _GIT_DIFF_ENV}
    return parse_diff(_git(repo, *args, config=config, env=env))


# --------------------------------------------------------------------------- mutants


def _span(node: ast.AST) -> frozenset[int]:
    first = getattr(node, "lineno", 0)
    last = getattr(node, "end_lineno", None) or first
    return frozenset(range(first, last + 1))


def _is_guard(node: ast.If) -> bool:
    return not node.orelse and isinstance(node.body[-1], ast.Raise | ast.Return)


def _is_main_check(node: ast.expr) -> bool:
    """Whether ``node`` is ``__name__ == "__main__"``, either way round.

    Its mutants say nothing about the code.
    """
    if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)):
        return False
    pair = (node.left, node.comparators[0])
    names = [o for o in pair if isinstance(o, ast.Name) and o.id == "__name__"]
    mains = [o for o in pair if isinstance(o, ast.Constant) and o.value == "__main__"]
    return len(names) == len(mains) == 1


def _raises_no_refusal(node: ast.Raise) -> bool:
    """Whether ``node`` raises a stub or iteration-end exception, not a refusal."""
    raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    return isinstance(raised, ast.Name) and raised.id in _NOT_REFUSALS


def _raise_text(node: ast.Raise) -> str:
    """The ``raise`` statement, with call arguments and the cause left out."""
    if node.exc is None:
        return "raise"
    if isinstance(node.exc, ast.Call):
        return f"raise {ast.unparse(node.exc.func)}(...)"
    return f"raise {ast.unparse(node.exc)}"


def _int_constant(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is int


# A new operator class, or a step added to an int constant.
_Change = type[ast.cmpop] | int
# A text edit: replace ``text[start:end]`` with the string.
_Edit = tuple[int, int, str]


class _Text:
    """A file's text, addressed by the (line, UTF-8 byte column) positions the AST uses."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.lines: list[str] = _LINE.findall(text)
        self._starts = list(itertools.accumulate(map(len, self.lines), initial=0))

    def offset(self, line: int | None, column: int | None) -> int:
        """The index in :attr:`text` of a (1-based line, UTF-8 byte column) position.

        Raises:
            Undecidable: The position is missing or outside the text.
        """
        if line is None or column is None or not 0 < line <= len(self.lines):
            raise Undecidable(f"the source position {line}:{column} is outside the file")
        encoded = self.lines[line - 1].encode("utf-8", "surrogateescape")
        if not 0 <= column <= len(encoded):
            raise Undecidable(f"the source position {line}:{column} is outside the file")
        return self._starts[line - 1] + len(encoded[:column].decode("utf-8", "surrogateescape"))

    def start(self, node: ast.expr | ast.stmt) -> int:
        """Where ``node`` starts in :attr:`text`."""
        return self.offset(node.lineno, node.col_offset)

    def end(self, node: ast.expr | ast.stmt) -> int:
        """Where ``node`` ends in :attr:`text` (exclusive)."""
        return self.offset(node.end_lineno, node.end_col_offset)

    def python_lines(self, git_lines: Collection[int]) -> set[int]:
        r"""Python's numbers for the lines that git numbers ``git_lines``.

        git ends a line at ``\n`` only; Python also at a lone ``\r``.
        """
        found: set[int] = set()
        start = 0
        for number, line in enumerate(self.text.split("\n"), start=1):
            if number in git_lines:
                first = bisect.bisect_right(self._starts, start)
                last = bisect.bisect_right(self._starts, start + max(len(line) - 1, 0))
                found.update(n for n in range(first, last + 1) if n <= len(self.lines))
            start += len(line) + 1
        return found


def _compare_edits(node: ast.Compare) -> Iterator[tuple[int, _Change]]:
    """Yield ``(position, change)`` for each mutant of one comparison."""
    for position, op in enumerate(node.ops):
        for table in (_NEGATE, _BOUNDARY):
            if (replacement := table.get(type(op))) is not None:
                yield position, replacement
    for position, operand in enumerate([node.left, *node.comparators]):
        if _int_constant(operand):
            yield position, 1
            yield position, -1


def _operator_edits(text: _Text, node: ast.Compare, position: int, new: type[ast.cmpop]) -> list[_Edit]:
    """Text edits that turn the operator at ``position`` into ``new``.

    Skips brackets, spaces and comments between the operands.
    """
    operands = [node.left, *node.comparators]
    index, end = text.end(operands[position]), text.start(operands[position + 1])
    spans: list[tuple[int, int]] = []
    while index < end:
        if text.text[index] == "#":
            line_break = _LINE_BREAK.search(text.text, index, end)
            index = end if line_break is None else line_break.start()
        elif text.text[index] in " \t\f\\()\r\n":
            index += 1
        elif word := _OPERATOR_WORD.match(text.text, index, end):
            spans.append(word.span())
            index = word.end()
        else:
            spans.append((index, index + 1))  # cannot be part of an operator: refused below
            index += 1
    if [text.text[a:b] for a, b in spans] != _OPERATOR_TEXT[type(node.ops[position])].split():
        raise Undecidable(f"cannot find the operator of `{ast.unparse(node)}` on line {node.lineno}")
    (first, first_end), *rest = spans
    return [(first, first_end, _OPERATOR_TEXT[new]), *((a, b, "") for a, b in rest)]


def _apply_compare(
    text: _Text, node: ast.Compare, target: ast.Compare, position: int, change: _Change
) -> list[_Edit]:
    """Make one change to ``target`` (a copy of ``node``) and return it as text edits."""
    if not isinstance(change, int):
        target.ops[position] = change()
        return _operator_edits(text, node, position, change)
    operand = [node.left, *node.comparators][position]
    value = getattr(operand, "value", None)
    if type(value) is not int:
        raise Undecidable(f"`{ast.unparse(node)}` on line {node.lineno} has no int constant to change")
    value += change
    # A negative literal is a unary minus on a constant.
    new: ast.expr = ast.Constant(value) if value >= 0 else ast.UnaryOp(ast.USub(), ast.Constant(-value))
    if position == 0:
        target.left = new
    else:
        target.comparators[position - 1] = new
    return [(text.start(operand), text.end(operand), str(value))]


def _pass_edits(text: _Text, node: ast.stmt) -> list[_Edit]:
    """Text edits that replace a statement with ``pass`` and keep every line break.

    An ``elif`` guard becomes ``else: pass``.
    """
    start, end = text.start(node), text.end(node)
    statement = "else: pass" if text.text.startswith("elif", start) else "pass"
    return [(start, end, statement + "".join(_LINE_BREAK.findall(text.text, start, end)))]


def _replace_statement(tree: ast.AST, target: ast.AST) -> None:
    for parent in ast.walk(tree):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(parent, name, None)
            if isinstance(block, list) and target in block:
                block[block.index(target)] = ast.copy_location(ast.Pass(), target)
                return


def _mutant_text(text: _Text, edits: Sequence[_Edit], mutated: ast.Module, *, label: str) -> str:
    """Apply ``edits`` and check the result parses to exactly ``mutated``.

    Raises:
        Undecidable: The text does not match ``mutated`` or changes the line count.
    """
    edited = text.text
    for start, end, replacement in sorted(edits, reverse=True):
        edited = edited[:start] + replacement + edited[end:]
    try:
        same = ast.dump(ast.parse(edited)) == ast.dump(mutated)
    except SyntaxError:
        same = False
    if not same or len(_LINE.findall(edited)) != len(text.lines):
        raise Undecidable(
            f"cannot write the mutant {label} into the source exactly; "
            "mark the line with '# mutation: skip <reason>'"
        )
    return edited


@dataclass(frozen=True)
class _Source:
    """One file to mutate: its text, its tree and the lines the change touches."""

    path: str
    text: _Text
    tree: ast.Module
    bom: str
    # Added lines, and added lines plus the conditions of new exits.
    added: frozenset[int]
    touched: frozenset[int]

    def skipped(self, lines: frozenset[int]) -> bool:
        """Whether any of ``lines`` carries the skip pragma."""
        return any(_SKIP.search(self.text.lines[n - 1]) for n in lines)

    def mutant(
        self,
        node: ast.stmt | ast.expr,
        lines: frozenset[int],
        description: str,
        edits: Sequence[_Edit],
        mutated: ast.Module,
    ) -> Mutant:
        """Write one mutant, checking that its text parses to exactly ``mutated``.

        ``lines`` are the lines whose covering tests judge it.
        """
        label = f"{self.path}:{node.lineno} {description}"
        edited = _mutant_text(self.text, edits, mutated, label=label)
        return Mutant(self.path, node.lineno, lines, description, self.bom + edited)

    def without(self, index: int, node: ast.stmt, lines: frozenset[int], description: str) -> Mutant:
        """The mutant that replaces the statement ``node`` with ``pass``."""
        mutated = copy.deepcopy(self.tree)
        _replace_statement(mutated, _nodes(mutated)[index])
        return self.mutant(node, lines, description, _pass_edits(self.text, node), mutated)


def _compare_mutants(file: _Source, index: int, node: ast.Compare) -> list[Mutant]:
    span = _span(node)
    if not span & file.touched or file.skipped(span) or _is_main_check(node):
        return []
    found: list[Mutant] = []
    for position, change in _compare_edits(node):
        mutated = copy.deepcopy(file.tree)
        target = _nodes(mutated)[index]
        assert isinstance(target, ast.Compare)  # noqa: S101 - same walk order on a deep copy
        before = ast.unparse(target)
        edits = _apply_compare(file.text, node, target, position, change)
        found.append(file.mutant(node, span, f"`{before}` -> `{ast.unparse(target)}`", edits, mutated))
    return found


def _guard_mutants(file: _Source, index: int, node: ast.If) -> list[Mutant]:
    test_span = _span(node.test)
    if not _is_guard(node) or not test_span & file.touched or file.skipped(test_span):
        return []
    if _is_main_check(node.test):
        return []
    return [file.without(index, node, test_span, f"guard `if {ast.unparse(node.test)}:` deleted")]


def _raise_mutants(file: _Source, index: int, node: ast.Raise, guard_exits: set[int]) -> list[Mutant]:
    span = _span(node)
    if not span & file.added or file.skipped(span) or id(node) in guard_exits:
        return []
    if _raises_no_refusal(node):
        return []
    return [file.without(index, node, span, f"`{_raise_text(node)}` -> `pass`")]


_RAISE = "raise"
_RETURN = "return"


class _NewExits:
    """Finds the conditions that decide an exit the change adds."""

    def __init__(self, added: frozenset[int]) -> None:
        self.added = added
        self.lines: set[int] = set()
        self._ends: dict[int, str | None] = {}

    def block(self, block: Sequence[ast.stmt]) -> str | None:
        """How ``block`` ends: ``"raise"`` or ``"return"`` at an added exit, else ``None``."""
        return self.statement(block[-1]) if block else None

    def statement(self, node: ast.stmt) -> str | None:
        """How ``node`` ends, as :meth:`block` says; memoised."""
        if id(node) not in self._ends:
            self._ends[id(node)] = self._end(node)
        return self._ends[id(node)]

    def _end(self, node: ast.stmt) -> str | None:
        if isinstance(node, ast.Raise | ast.Return):
            kind = _RAISE if isinstance(node, ast.Raise) else _RETURN
            return kind if _span(node) & self.added else None
        if isinstance(node, ast.If):
            return self._if(node)
        if isinstance(node, ast.With | ast.AsyncWith):
            return self.block(node.body)
        if isinstance(node, ast.Try | ast.TryStar):
            # A raise at the end of a try body can be caught by its own handlers.
            blocks = [*(handler.body for handler in node.handlers), node.orelse, node.finalbody]
            ends = {self.block(block) for block in [*blocks, *([] if node.handlers else [node.body])]}
            return _RAISE if _RAISE in ends else _RETURN if _RETURN in ends else None
        if isinstance(node, ast.Match):
            return self._match(node)
        return None

    def _if(self, node: ast.If) -> str | None:
        body, orelse = self.block(node.body), self.block(node.orelse)
        if _RAISE in (body, orelse):
            self.lines |= _span(node.test)
            return _RAISE
        # A return only counts in a guard (an if with no else).
        if body == _RETURN and not node.orelse:
            self.lines |= _span(node.test)
            return _RETURN
        return None

    def _match(self, node: ast.Match) -> str | None:
        found = None
        for case in node.cases:
            if self.block(case.body) == _RAISE:
                found = _RAISE
                if case.guard is not None:
                    self.lines |= _span(case.guard)
        return found


def _conditions_of_new_exits(nodes: Sequence[ast.AST], added: frozenset[int]) -> set[int]:
    """Lines of each ``if`` condition and ``case`` guard that decides an exit the change adds.

    The exit is an added ``raise``, or an added ``return`` that ends a guard.
    """
    finder = _NewExits(added)
    for node in nodes:
        if isinstance(node, ast.If | ast.Match):
            finder.statement(node)
    return finder.lines


def _self_documented(text: _Text, nodes: Sequence[ast.AST], touched: frozenset[int]) -> set[int]:
    """Ids of the nodes inside a self-documenting f-string field or a t-string field.

    Python copies their source text into a string, so a text edit cannot mutate them.
    """
    hidden: set[int] = set()
    for node in nodes:
        if _TEMPLATE_FIELD is not None and isinstance(node, _TEMPLATE_FIELD):
            hidden.update(id(inner) for inner in ast.walk(node))
        elif (
            isinstance(node, ast.FormattedValue)
            and _span(node) & touched
            and _SELF_DOCUMENTING.match(text.text, text.end(node.value))
        ):
            hidden.update(id(inner) for inner in ast.walk(node.value))
    return hidden


def mutants_for(path: str, source: str, changed: set[int]) -> list[Mutant]:
    """Every mutant of ``source`` that touches a changed line.

    Args:
        path: Repository-relative path (for reporting).
        source: File text.
        changed: Changed line numbers, as ``git diff`` numbers them.

    Returns:
        Mutants, in source order.

    Raises:
        Undecidable: The file does not parse, or a mutant cannot be written exactly.
    """
    bom = _BOM if source.startswith(_BOM) else ""
    text = _Text(source.removeprefix(bom))
    try:
        original = ast.parse(text.text, filename=path)
    except SyntaxError as exc:
        raise Undecidable(f"{path} does not parse: {exc}") from exc
    nodes = _nodes(original)
    added = frozenset(text.python_lines(changed))
    touched = added | _conditions_of_new_exits(nodes, added)
    file = _Source(path, text, original, bom, added, touched)
    hidden = _self_documented(text, nodes, touched)
    guard_exits = {id(node.body[-1]) for node in nodes if isinstance(node, ast.If) and _is_guard(node)}
    found: list[Mutant] = []
    for index, node in enumerate(nodes):
        if id(node) in hidden:
            continue
        if isinstance(node, ast.Compare):
            found += _compare_mutants(file, index, node)
        elif isinstance(node, ast.If):
            found += _guard_mutants(file, index, node)
        elif isinstance(node, ast.Raise):
            found += _raise_mutants(file, index, node, guard_exits)
    return sorted(found, key=lambda m: (m.line, m.description))


def _nodes(tree: ast.AST) -> list[ast.AST]:
    return list(ast.walk(tree))


def _read_source(workspace: Path, path: str) -> str:
    try:
        return (workspace / path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Undecidable(f"cannot read {path} in the commit under test: {exc}") from exc


# --------------------------------------------------------------------------- running


def build_command(
    settings: Settings,
    workspace: Path,
    args: Sequence[str],
    *,
    import_roots: Sequence[str] = (),
    name: str | None = None,
) -> list[str]:
    """The argv for one run, on the host or inside ``runner_image``.

    In a container, ``args`` must hold no host paths.

    Args:
        settings: Gate settings.
        workspace: Directory the run happens in.
        args: Command after the interpreter (e.g. ``-m pytest ...``).
        import_roots: Repository-relative directories to put first on ``PYTHONPATH``.
        name: Container name, so that a run that times out can be stopped.

    Returns:
        The argv.
    """
    if not settings.runner_image:
        return [sys.executable, *args]
    docker = ["docker", "run", "--rm", "--network", "host", "-v", f"{workspace}:{CONTAINER_ROOT}"]
    docker += ["-w", CONTAINER_ROOT]
    if name is not None:
        docker += ["--name", name]
    if sys.platform != "win32":
        # Files the run writes into the copy stay removable by the gate.
        docker += ["--user", f"{os.getuid()}:{os.getgid()}"]
    docker += ["-e", "PYTHONDONTWRITEBYTECODE=1"]
    if import_roots:
        roots = ":".join(str(PurePosixPath(CONTAINER_ROOT, root)) for root in import_roots)
        docker += ["-e", f"PYTHONPATH={roots}"]
    # Pass names only; docker copies the values from this environment.
    for variable in sorted(n for n in os.environ if n.startswith(PASSED_ENV_PREFIX)):
        docker += ["-e", variable]
    return [*docker, settings.runner_image, "python", *args]


def _test_args(settings: Settings) -> list[str]:
    command = list(settings.test_command)
    if command and _INTERPRETER.fullmatch(command[0]):
        return command[1:]
    if command[:1] == ["pytest"]:
        return ["-m", "pytest", *command[1:]]
    return command


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    """Kill every process left in the group that ``process`` leads."""
    if sys.platform == "win32":
        with contextlib.suppress(OSError):
            process.kill()
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def _run(
    command: Sequence[str],
    cwd: Path,
    timeout_s: float,
    env: Mapping[str, str],
    on_stop: Callable[[], None] | None = None,
) -> tuple[int | None, str]:
    """Run once; return the exit code (``None`` on timeout) and the whole output.

    Kills the run's process group at the end; ``on_stop`` runs first if it is cut short.
    """
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            raise Undecidable(f"cannot start {command[0]}: {exc}") from exc
        code: int | None = None
        try:
            code = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            if on_stop is not None:
                on_stop()
        except BaseException:
            if on_stop is not None:
                on_stop()
            raise
        finally:
            _kill_group(process)
            process.wait()
        output.seek(0)
        text = output.read().decode("utf-8", "replace")
    return code, text


def _tail(output: str) -> str:
    return "\n".join(output.strip().splitlines()[-_TAIL_LINES:])


def _docker_kill(name: str) -> None:
    # Killing the docker client does not stop its container.
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=60, check=False)


@dataclass(frozen=True)
class Runner:
    """Starts the test interpreter in one scratch copy, on the host or in ``runner_image``."""

    settings: Settings
    workspace: Path
    import_roots: tuple[str, ...]
    test_options: tuple[str, ...] = ()

    def environment(self) -> dict[str, str]:
        """The run's environment: the gate's own, without bytecode caching, copy first on the path.

        No bytecode cache, so a same-size mutant is never served stale bytecode.

        Returns:
            Environment variables.
        """
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        if not self.settings.runner_image:
            roots = [str(self.workspace / root) for root in self.import_roots]
            env["PYTHONPATH"] = os.pathsep.join([*roots, *filter(None, [os.environ.get("PYTHONPATH")])])
        return env

    def run(self, args: Sequence[str]) -> tuple[int | None, str]:
        """Run the interpreter once with ``args``.

        Args:
            args: Arguments after the interpreter, with paths relative to the copy.

        Returns:
            Exit code (``None`` on timeout) and the whole output.
        """
        name = f"agentfuse-mutation-{uuid.uuid4().hex[:12]}" if self.settings.runner_image else None
        command = build_command(
            self.settings, self.workspace, args, import_roots=self.import_roots, name=name
        )
        on_stop = (lambda: _docker_kill(name)) if name is not None else None
        return _run(command, self.workspace, self.settings.mutant_timeout_s, self.environment(), on_stop)

    def test_args(self, files: Sequence[str]) -> list[str]:
        """Arguments that run ``files`` with the configured test command.

        Args:
            files: Repository-relative test files.

        Returns:
            Arguments after the interpreter.
        """
        return [*_test_args(self.settings), *self.test_options, *files]

    def repo_path(self, measured: str) -> str | None:
        """Map a file name that coverage recorded back to a repository-relative path.

        Args:
            measured: Absolute path as the run saw it.

        Returns:
            The path relative to the copy, or ``None`` for a file outside it.
        """
        try:
            if self.settings.runner_image:
                return PurePosixPath(measured).relative_to(CONTAINER_ROOT).as_posix()
            return Path(measured).relative_to(self.workspace.resolve()).as_posix()
        except ValueError:
            return None


def prepare_runner(settings: Settings, workspace: Path) -> Runner:
    """A runner for ``workspace``, with plugins that hide tests from coverage switched off.

    Adds ``--no-cov`` or ``-n 0`` when ``pytest --help`` shows pytest-cov or pytest-xdist.

    Args:
        settings: Gate settings.
        workspace: Repository copy.

    Returns:
        The runner.

    Raises:
        Undecidable: The test command cannot be started.
    """
    roots = settings.import_roots or default_import_roots(workspace, settings.src_paths)
    runner = Runner(settings, workspace, roots)
    args = _test_args(settings)
    if args[:2] != ["-m", "pytest"]:
        return runner
    # Pass the test paths so pytest loads their conftest files.
    code, output = runner.run([*args, "--help", *settings.test_paths])
    if code != 0:
        why = "timed out" if code is None else f"exit {code}"
        shown = " ".join(["python", *args, "--help"])
        raise Undecidable(f"cannot start the test command: `{shown}` failed ({why})\n{_tail(output)}")
    options: list[str] = []
    if _PYTEST_COV_LOADED.search(output):
        options.append("--no-cov")
    if _XDIST_LOADED.search(output):
        options += ["-n", "0"]
    return dataclasses.replace(runner, test_options=tuple(options))


def _under(path: str, roots: Sequence[str]) -> bool:
    return any(root in (".", path) or path.startswith(f"{root}/") for root in roots)


def coverage_map(runner: Runner, wanted: Mapping[str, set[int]]) -> dict[tuple[str, int], set[str]]:
    """Which test files execute each changed line. Doubles as the unmutated baseline.

    Args:
        runner: Runner for the copy.
        wanted: Changed lines per file.

    Returns:
        ``{(path, line): {test_file, ...}}``.

    Raises:
        Undecidable: A baseline run does not pass, or nothing under ``src_paths`` ran.
    """
    import coverage  # noqa: PLC0415 - only needed when there is something to map

    settings = runner.settings
    (runner.workspace / _RCFILE).write_text(
        "[run]\nsource =\n" + "".join(f"    {p}\n" for p in settings.src_paths), encoding="utf-8"
    )
    hits: dict[tuple[str, int], set[str]] = {}
    measured_any = False
    for number, test_file in enumerate(test_files(runner.workspace, settings)):
        data_file = f".coverage.mutation.{number}"
        args = ["-m", "coverage", "run", f"--rcfile={_RCFILE}", f"--data-file={data_file}"]
        command = [*args, *runner.test_args([test_file])]
        code, output = runner.run(command)
        if code == _NO_TESTS_COLLECTED:
            continue
        if code != 0:
            why = "timed out" if code is None else f"exit {code}"
            raise Undecidable(
                f"baseline run of {test_file} did not pass ({why}) on the unmutated commit. The gate "
                f"ran `{' '.join(['python', *command])}` in a copy that holds only the files tracked in "
                "that commit (no generated, git-ignored or submodule files); the tests must pass "
                "there before any mutant can be judged. The file is passed by name, so pytest's "
                "collect_ignore and norecursedirs do not apply: list a file the project's own run "
                f"never collects in exclude_tests\n{_tail(output)}"
            )
        data = coverage.CoverageData(basename=str(runner.workspace / data_file))
        data.read()
        for measured in data.measured_files():
            path = runner.repo_path(measured)
            executed = set(data.lines(measured) or ())
            if path is None or not executed or not _under(path, settings.src_paths):
                continue
            measured_any = True
            for line in executed & wanted.get(path, set()):
                hits.setdefault((path, line), set()).add(test_file)
    if not measured_any:
        raise Undecidable(
            f"coverage recorded no executed line under src_paths {list(settings.src_paths)} for any test "
            "file. Either the tests import an installed copy of the package instead of the scratch "
            "copy (set import_roots), or the code under test runs only in processes the gate does "
            "not measure, such as subprocesses the tests start (pytest-xdist workers are avoided: "
            "the gate passes -n 0 when that plugin is loaded)"
        )
    return hits


def judge(mutant: Mutant, covering: set[str], runner: Runner) -> tuple[Status, str]:
    """Run one mutant against its covering tests.

    A failing run is repeated; both must fail for a candidate kill.

    Args:
        mutant: The mutant.
        covering: Test files that execute its line.
        runner: Runner for the copy; the file is restored afterwards.

    Returns:
        Status and a short note.
    """
    if not covering:
        return Status.UNTESTED, "no test executes this line"
    target = runner.workspace / mutant.path
    original = target.read_bytes()
    args = runner.test_args(sorted(covering))
    target.write_bytes(mutant.source.encode("utf-8"))
    try:
        code, output = runner.run(args)
        again = runner.run(args) if code == 1 else None
    finally:
        target.write_bytes(original)
    if code == 0:
        return Status.SURVIVED, f"{len(covering)} test file(s) still pass: {', '.join(sorted(covering))}"
    if code != 1 or again is None:
        return Status.UNDECIDABLE, "timed out" if code is None else f"test run exited {code}: {_tail(output)}"
    code, output = again
    if code == 1:
        return Status.KILLED, f"{len(covering)} test file(s)"
    if code == 0:
        return Status.UNDECIDABLE, (
            "the covering tests failed on this mutant, then passed on it when run again; "
            "the tests must give the same result every time they run"
        )
    second = "timed out" if code is None else f"exited {code}: {_tail(output)}"
    return Status.UNDECIDABLE, f"the covering tests failed on this mutant, then the second run {second}"


def confirm_kills(
    outcomes: Sequence[tuple[Mutant, frozenset[str], Status, str]], runner: Runner
) -> list[tuple[Mutant, Status, str]]:
    """Re-run, on the unmutated source, each set of test files that killed a mutant.

    If they fail again, the kills that relied on them become undecidable.

    Args:
        outcomes: ``(mutant, covering test files, status, note)`` per mutant.
        runner: Runner for the copy, now holding the unmutated source.

    Returns:
        ``(mutant, status, note)`` per mutant.
    """
    groups = sorted({covering for _, covering, status, _ in outcomes if status is Status.KILLED}, key=sorted)
    failed: dict[frozenset[str], str] = {}
    for group in groups:
        code, _ = runner.run(runner.test_args(sorted(group)))
        if code != 0:
            failed[group] = "timed out" if code is None else f"exit {code}"
    confirmed: list[tuple[Mutant, Status, str]] = []
    for mutant, covering, status, note in outcomes:
        if status is Status.KILLED and covering in failed:
            why = (
                f"the covering tests also failed on the unmutated source when run again afterwards "
                f"({failed[covering]}: {', '.join(sorted(covering))}); the tests must pass repeatably"
            )
            confirmed.append((mutant, Status.UNDECIDABLE, why))
        else:
            confirmed.append((mutant, status, note))
    return confirmed


def _require_coverage() -> None:
    try:
        import coverage  # noqa: F401, PLC0415 - fail before any work, with a clear message
    except ImportError as exc:
        # Not 'agentfuse[gate]': a PyPI project of that name is not this one.
        raise Undecidable(
            f"coverage is not importable by {sys.executable}: install it in the project's test "
            "environment (pip install 'coverage[toml]>=7.5')"
        ) from exc


def _check(mutants: Sequence[Mutant], runner: Runner) -> list[tuple[Mutant, Status, str]]:
    wanted: dict[str, set[int]] = {}
    for mutant in mutants:
        wanted.setdefault(mutant.path, set()).update(mutant.lines)
    hits = coverage_map(runner, wanted)
    outcomes: list[tuple[Mutant, frozenset[str], Status, str]] = []
    for mutant in mutants:
        covering = frozenset().union(*(hits.get((mutant.path, line), set()) for line in mutant.lines))
        outcomes.append((mutant, covering, *judge(mutant, set(covering), runner)))
    return confirm_kills(outcomes, runner)


class _Stopped(BaseException):
    """SIGTERM reached the gate. A BaseException, so that ``except Exception`` lets it pass."""


def _uninterrupted(action: Callable[[], None]) -> BaseException | None:
    """Run ``action`` to the end even if SIGTERM or Ctrl-C lands while it runs.

    An interrupted ``action`` is run again, so it must be safe to repeat.

    Returns:
        The first interruption, for the caller to raise, or ``None``.
    """
    interrupted: BaseException | None = None
    while True:
        try:
            action()
        except (_Stopped, KeyboardInterrupt) as exc:
            interrupted = interrupted or exc
            continue
        return interrupted


@contextlib.contextmanager
def _scratch_directory() -> Iterator[Path]:
    """A temporary directory that is removed on every way out.

    Its path is printed if it cannot be removed.
    """
    scratch = tempfile.TemporaryDirectory(prefix="mutation-", ignore_cleanup_errors=True)
    try:
        yield Path(scratch.name)
    finally:
        # A second cleanup() picks up where an interrupted one stopped.
        interrupted = _uninterrupted(scratch.cleanup)
        if os.path.lexists(scratch.name):
            print(f"mutation gate: could not remove the scratch copy {scratch.name}", file=sys.stderr)
        if interrupted is not None:
            raise interrupted


def gate(repo: Path, base: str, head: str) -> Report:
    """Run the whole gate on the commit ``head``.

    Args:
        repo: Repository root; its working tree is not touched.
        base: Base revision.
        head: Head revision; it need not be checked out.

    Returns:
        The report.

    Raises:
        Undecidable: The settings, the diff, the sources or the baseline cannot be trusted.
    """
    _require_coverage()
    commit = resolve_commit(repo, head)
    print(f"mutation gate: checking commit {commit[:12]} (uncommitted changes are ignored)", file=sys.stderr)
    with _scratch_directory() as scratch:
        workspace = scratch / "repo"
        materialize(repo, commit, workspace)
        settings = load_settings(workspace)
        changed = changed_lines(repo, base, commit, settings.src_paths)
        mutants = [
            mutant
            for path, lines in sorted(changed.items())
            for mutant in mutants_for(path, _read_source(workspace, path), lines)
        ]
        if not mutants:
            if changed:
                count = sum(map(len, changed.values()))
                print(
                    f"mutation gate: note: the change adds {count} Python line(s) under src_paths and "
                    "none holds a comparison, a guard or a raise the gate mutates; nothing was checked",
                    file=sys.stderr,
                )
            return Report()
        return Report(_check(mutants, prepare_runner(settings, workspace)))


@contextlib.contextmanager
def _stop_on_sigterm() -> Iterator[None]:
    """Turn the first SIGTERM into :class:`_Stopped` while the block runs.

    Clean-up then still kills the tests and removes the scratch copy.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    fired = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal fired
        if not fired:
            fired = True
            raise _Stopped

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


def _escape_unencodable_output() -> None:
    """Escape what the output encoding cannot show, rather than fail after a full run."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def _discard_stdout() -> None:
    """Point standard output at the null device, so that the flush at exit cannot fail again."""
    try:
        target = sys.stdout.fileno()
    except (OSError, ValueError):
        return
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, target)
    finally:
        os.close(null)


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry.

    Args:
        argv: Arguments.

    Returns:
        0 all killed, 1 survivor or untested guard, 2 undecidable.
    """
    parser = argparse.ArgumentParser(prog="agentfuse-mutation-gate", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--repo", type=Path, default=Path(), help="the repository's top level (default: current directory)"
    )
    parser.add_argument(
        "--base",
        default=os.environ.get("MUTATION_BASE", "origin/main"),
        help="the commit to diff against, through its merge base with --head "
        "(default: $MUTATION_BASE, then origin/main)",
    )
    parser.add_argument(
        "--head", default="HEAD", help="the commit to check; it need not be checked out (default: HEAD)"
    )
    args = parser.parse_args(argv)
    _escape_unencodable_output()
    try:
        with _stop_on_sigterm():
            return _run_and_report(args.repo.resolve(), args.base, args.head)
    except _Stopped:
        # The scratch copy is gone too, or a line above names it.
        print(
            "mutation gate: UNDECIDABLE: stopped by SIGTERM; the running tests were killed", file=sys.stderr
        )
        return 2


def _run_and_report(repo: Path, base: str, head: str) -> int:
    try:
        report = gate(repo, base, head)
    except Undecidable as exc:
        print(f"mutation gate: UNDECIDABLE: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - a failure the gate did not foresee is never green or red
        traceback.print_exc(file=sys.stderr)
        print(f"mutation gate: UNDECIDABLE: internal error: {exc!r}", file=sys.stderr)
        return 2
    try:
        for mutant, status, note in report.results:
            print(f"{status.value:<11} {mutant.path}:{mutant.line} {mutant.description} ({note})")
        sys.stdout.flush()
    except OSError as exc:
        # A closed pipe (``| head``) must not turn the result red.
        _discard_stdout()
        print(
            f"mutation gate: UNDECIDABLE: cannot write the report to standard output: {exc}", file=sys.stderr
        )
        return 2
    code = report.exit_code()
    verdict = {0: "green", 1: "RED", 2: "UNDECIDABLE"}[code]
    print(f"mutation gate: {verdict}: {len(report.results)} mutant(s) on changed lines", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
