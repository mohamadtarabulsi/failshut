"""Fail the build when code reads a point-in-time table without bounding both time axes.

Scans Python files and ``.sql`` files under the configured paths. In Python it checks
string expressions that are SQL: plain, implicitly or explicitly concatenated (``+``),
f-strings, ``.format`` and ``%`` templates, ``sep.join([...])`` of literals (directly or
through a local name), and a ``sql = "..."`` followed directly by ``sql += "..."``
statements. Interpolated parts become holes; a module-level string constant that is
bound nowhere else in the module is substituted. What counts as SQL is decided by
:func:`failclosed.tools.pit_sql.looks_like_sql`: a string that starts like a statement
(``SELECT``, ``WITH name AS (``, ``UPDATE name SET`` and so on), like a fragment of one
(``FROM``, ``JOIN``, or an interpolation followed later by ``FROM``, ``JOIN`` or
``USING``), or that has ``SELECT`` before ``FROM``. Docstrings are skipped. A ``.sql``
file is checked whole.

Every query block that reads a configured table (see :mod:`failclosed.tools.pit_sql` for
what that means) must bound both its time columns in a ``WHERE`` or ``ON`` condition.
A table name interpolated into the SQL is treated as a point-in-time table. Two ways
to exempt a read that really must see every version, each with a reason:

* a comment starting ``-- pit: exempt <reason>`` in the SQL: the statement or subquery
  it is attached to;
* ``# pit: exempt <reason>`` in a Python comment (it must start a ``#`` segment, so
  ``# noqa: S608 # pit: exempt <reason>`` works): every statement of every string that
  has a line on that physical line.

Settings, in ``[tool.failclosed.pit]`` of ``pyproject.toml``:

* ``tables`` (required): the point-in-time tables;
* ``paths`` (required): files or directories to scan, relative to the repository;
* ``exclude``: glob patterns (``fnmatch``, ``*`` also matches ``/``) against paths
  relative to the repository. Below a configured path, ``.git``, ``.venv``,
  ``site-packages``, ``node_modules``, ``__pycache__`` and any directory holding a
  ``pyvenv.cfg`` are always skipped, and so are ``venv``, ``build`` and ``dist`` unless
  they hold an ``__init__.py`` (a package of that name is scanned);
* ``event_column`` and ``knowledge_column``: the default time columns
  (``event_time``, ``knowledge_time``);
* ``[tool.failclosed.pit.columns]``: per-table overrides, ``table = [event, knowledge]``.

This is a lint, not a proof: it reads SQL that is visible in one string or file. A
query assembled elsewhere, or by a query builder, is not seen. The runtime guards
(:func:`failclosed.pit.require_asof`, :class:`failclosed.pit.PitStore`) and their tests
are the real check.

Usage: ``failclosed-pit-check [--repo .] [PATH ...]``.
Exit codes: 0 clean, 1 violations, 2 configuration error (including a file that cannot
be read or parsed or is too deeply nested to check, and nothing at all to scan).
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import io
import os
import re
import sys
import tokenize
import tomllib
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from failclosed.tools.pit_sql import Columns, Rules, check_sql, looks_like_sql, pragma_reason

_ALWAYS_SKIPPED = frozenset({".git", ".venv", "site-packages", "node_modules", "__pycache__"})
# Build output and environments, unless the directory is a package of that name.
_SKIPPED_UNLESS_PACKAGE = frozenset({"venv", "build", "dist"})
_SUFFIXES = frozenset({".py", ".sql"})
_KEYS = frozenset({"tables", "paths", "exclude", "event_column", "knowledge_column", "columns"})
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_HOLE = "{}"


class ConfigError(Exception):
    """The ``[tool.failclosed.pit]`` settings are missing or malformed, or a file cannot be read."""


@dataclass(frozen=True)
class Finding:
    """One problem at one line."""

    path: Path
    line: int
    message: str

    def render(self, root: Path) -> str:
        """Format for the terminal.

        Args:
            root: Paths are shown relative to this.

        Returns:
            ``path:line: message``.
        """
        shown = self.path.relative_to(root) if self.path.is_relative_to(root) else self.path
        return f"{shown}:{self.line}: {self.message}"


@dataclass(frozen=True)
class Config:
    """Tables to guard, their time columns, and where to look."""

    tables: tuple[str, ...]
    paths: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    event_column: str = "event_time"
    knowledge_column: str = "knowledge_time"
    columns: Mapping[str, tuple[str, str]] = field(default_factory=dict)

    def rules(self) -> Rules:
        """The tables (lowercased) with their time columns.

        Returns:
            Rules for :func:`failclosed.tools.pit_sql.check_sql`.
        """
        overrides = {name.lower(): pair for name, pair in self.columns.items()}
        tables: dict[str, Columns] = {}
        for table in self.tables:
            event, knowledge = overrides.get(table.lower(), (self.event_column, self.knowledge_column))
            tables[table.lower()] = Columns(event.lower(), knowledge.lower())
        return Rules(tables)


@dataclass(frozen=True)
class PyString:
    """A string expression from Python source, folded to its text.

    ``exact_lines`` is set when the text's newlines are the source's line breaks, so an
    offset into the text maps to a source line.
    """

    line: int
    end_line: int
    text: str
    exact_lines: bool = False


def _identifier(value: object, key: str) -> str:
    """Validate a SQL identifier setting."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ConfigError(f"[tool.failclosed.pit] {key} must be an identifier, got {value!r}")
    return value


def _string_list(section: Mapping[str, object], key: str, *, required: bool) -> tuple[str, ...]:
    """Validate a list-of-strings setting."""
    value = section.get(key, None if required else [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"[tool.failclosed.pit] {key} must be a list of non-empty strings")
    if required and not value:
        raise ConfigError(f"[tool.failclosed.pit] {key} must not be empty")
    return tuple(value)


def _column_overrides(raw: object, tables: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Validate ``[tool.failclosed.pit.columns]``."""
    if not isinstance(raw, dict):
        raise ConfigError("[tool.failclosed.pit.columns] must be a table of table = [event, knowledge]")
    known = {table.lower() for table in tables}
    overrides: dict[str, tuple[str, str]] = {}
    for table, pair in raw.items():
        if table.lower() not in known:
            raise ConfigError(f"[tool.failclosed.pit.columns] names {table!r}, which is not in tables")
        if not isinstance(pair, list) or len(pair) != 2:
            raise ConfigError(
                f"[tool.failclosed.pit.columns] {table} must be [event_column, knowledge_column]"
            )
        event, knowledge = (_identifier(column, f"columns.{table}") for column in pair)
        if event.lower() == knowledge.lower():
            raise ConfigError(f"[tool.failclosed.pit.columns] {table} names the same column twice")
        overrides[table] = (event, knowledge)
    return overrides


def load_config(repo: Path) -> Config:
    """Read ``[tool.failclosed.pit]`` from the repo's pyproject.

    Args:
        repo: Repository root.

    Returns:
        The settings.

    Raises:
        ConfigError: The section is missing, has an unknown key, or a value is malformed.
    """
    try:
        data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read pyproject.toml: {exc}") from exc
    section: object = data
    for key in ("tool", "failclosed", "pit"):
        section = section.get(key) if isinstance(section, dict) else None
    if not isinstance(section, dict):
        raise ConfigError("pyproject.toml has no [tool.failclosed.pit] table")
    if unknown := sorted(set(section) - _KEYS):
        raise ConfigError(f"[tool.failclosed.pit] has unknown key(s): {', '.join(unknown)}")
    tables = _string_list(section, "tables", required=True)
    for table in tables:
        _identifier(table, "tables")
    event = _identifier(section.get("event_column", "event_time"), "event_column")
    knowledge = _identifier(section.get("knowledge_column", "knowledge_time"), "knowledge_column")
    if event.lower() == knowledge.lower():
        raise ConfigError("[tool.failclosed.pit] event_column and knowledge_column must differ")
    return Config(
        tables=tables,
        paths=_string_list(section, "paths", required=True),
        exclude=_string_list(section, "exclude", required=False),
        event_column=event,
        knowledge_column=knowledge,
        columns=_column_overrides(section.get("columns", {}), tables),
    )


class _Folder:
    """Turns Python string expressions into SQL text, with holes for what is not literal."""

    def __init__(self, tree: ast.Module) -> None:
        self.constants = _module_constants(tree)
        self.replaced: dict[ast.AST, PyString] = {}
        self.consumed: set[ast.AST] = set()
        self.skipped: set[ast.AST] = set(_docstrings(tree))
        for statements in _statement_lists(tree):
            self._chains(statements)
        for scope in ast.walk(tree):
            if isinstance(scope, _SCOPES):
                self._joined_lists(scope)

    def fold(self, node: ast.AST) -> str | None:
        """The text of a string expression, or None if ``node`` is not one.

        Args:
            node: An expression.

        Returns:
            The text, with ``{}`` for each interpolated part.
        """
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.JoinedStr):
            return "".join(self._piece(value) for value in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            leaves = _sum_leaves(node)
            if any(self.fold(leaf) is not None or self._constant(leaf) is not None for leaf in leaves):
                return "".join(self._piece(leaf) for leaf in leaves)
            return None
        if isinstance(node, ast.Call) and (parts := _literal_join(node)) is not None:
            separator, elements = parts
            return separator.join(self._piece(element) for element in elements)
        return None

    def _constant(self, node: ast.AST) -> str | None:
        """The value of a module-level string constant named by ``node``."""
        return self.constants.get(node.id) if isinstance(node, ast.Name) else None

    def _piece(self, node: ast.AST) -> str:
        """One part of a string expression: its text, a constant's value, or a hole."""
        if isinstance(node, ast.FormattedValue):
            if node.conversion != -1 or node.format_spec is not None:
                return _HOLE
            node = node.value
        constant = self._constant(node)
        if constant is not None:
            return constant
        folded = self.fold(node)
        return _HOLE if folded is None else folded

    def _chains(self, statements: Sequence[ast.stmt]) -> None:
        """Fold ``name = "..."`` with the ``name += "..."`` statements directly after it."""
        index = 0
        while index < len(statements):
            target, value = _assignment(statements[index])
            end = index + 1
            while target and end < len(statements) and _appends_to(statements[end], target):
                end += 1
            if value is not None and end > index + 1 and (head := self.fold(value)) is not None:
                tail = [statements[k] for k in range(index + 1, end)]
                parts = [self._piece(s.value) for s in tail if isinstance(s, ast.AugAssign)]
                self.replaced[value] = PyString(
                    value.lineno, tail[-1].end_lineno or value.lineno, head + "".join(parts)
                )
                self.consumed.update(s.value for s in tail if isinstance(s, ast.AugAssign))
            index = max(end, index + 1)

    def _joined_lists(self, scope: ast.AST) -> None:
        """Fold a list of literals bound once to a name in ``scope`` and joined as ``sep.join(name)``."""
        bindings: Counter[str] = Counter()
        lists: dict[str, ast.List | ast.Tuple] = {}
        joins: list[tuple[str, str]] = []
        for node in _scope_nodes(scope):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bindings[node.id] += 1
            target, value = _assignment(node) if isinstance(node, ast.stmt) else ("", None)
            if target and isinstance(value, ast.List | ast.Tuple):
                lists[target] = value
            if (joined := _name_join(node)) is not None:
                joins.append(joined)
        for separator, name in joins:
            listed = lists.get(name)
            if listed is not None and bindings[name] == 1 and listed not in self.replaced:
                text = separator.join(self._piece(element) for element in listed.elts)
                self.replaced[listed] = PyString(listed.lineno, listed.end_lineno or listed.lineno, text)


def _sum_leaves(node: ast.expr) -> list[ast.expr]:
    """The operands of a chain of ``+``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [*_sum_leaves(node.left), *_sum_leaves(node.right)]
    return [node]


def _literal_join(node: ast.Call) -> tuple[str, list[ast.expr]] | None:
    """``("sep", elements)`` for ``"sep".join([...])`` with a literal list or tuple."""
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "join" and len(node.args) == 1):
        return None
    if not (isinstance(func.value, ast.Constant) and isinstance(func.value.value, str)) or node.keywords:
        return None
    argument = node.args[0]
    return (func.value.value, list(argument.elts)) if isinstance(argument, ast.List | ast.Tuple) else None


def _name_join(node: ast.AST) -> tuple[str, str] | None:
    """``("sep", name)`` for ``"sep".join(name)``."""
    if not isinstance(node, ast.Call) or len(node.args) != 1 or not isinstance(node.args[0], ast.Name):
        return None
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "join" and isinstance(func.value, ast.Constant):
        return (func.value.value, node.args[0].id) if isinstance(func.value.value, str) else None
    return None


def _assignment(statement: ast.AST) -> tuple[str, ast.expr | None]:
    """``(name, value)`` for ``name = value`` or ``name: T = value``; ``("", None)`` otherwise."""
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target = statement.targets[0]
        return (target.id, statement.value) if isinstance(target, ast.Name) else ("", None)
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return statement.target.id, statement.value
    return "", None


def _appends_to(statement: ast.stmt, name: str) -> bool:
    """Whether ``statement`` is ``name += ...``."""
    return (
        isinstance(statement, ast.AugAssign)
        and isinstance(statement.op, ast.Add)
        and isinstance(statement.target, ast.Name)
        and statement.target.id == name
    )


def _statement_lists(tree: ast.AST) -> Iterator[list[ast.stmt]]:
    """Every block of statements (bodies, else and finally blocks, handlers, match cases)."""
    for node in ast.walk(tree):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                yield block


def _scope_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """Nodes that belong to ``scope``, not to a function or class nested in it."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "text"`` whose name is bound nowhere else in the module."""
    bindings: Counter[str] = Counter()
    for node in ast.walk(tree):
        bindings.update(_bound_names(node))
    constants: dict[str, str] = {}
    for statement in tree.body:
        target, value = _assignment(statement)
        if (
            target
            and bindings[target] == 1
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            constants[target] = value.value
    return constants


def _bound_names(node: ast.AST) -> list[str]:
    """Names that ``node`` binds.

    ``global`` and ``nonlocal`` bind nothing themselves: the assignment, import or
    definition that follows them is counted where it is.
    """
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
        return [node.id]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.alias):
        return [(node.asname or node.name).split(".")[0]]
    # Functions, classes, ``except ... as name``, match captures and ``**rest``.
    names = (getattr(node, "name", None), getattr(node, "rest", None))
    return [name for name in names if isinstance(name, str)]


def _docstrings(tree: ast.Module) -> Iterator[ast.AST]:
    """The docstring nodes of the module, its classes and its functions."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                yield first.value


def sql_literals(tree: ast.Module) -> Iterator[PyString]:
    """Yield each outermost string expression, folded; docstrings are skipped.

    Args:
        tree: Parsed module.

    Yields:
        The folded strings, in source order.
    """
    folder = _Folder(tree)
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if node in folder.consumed or node in folder.skipped:
            continue
        if (replaced := folder.replaced.get(node)) is not None:
            yield replaced
            continue
        if isinstance(node, ast.expr) and (text := folder.fold(node)) is not None:
            end = node.end_lineno or node.lineno
            exact = isinstance(node, ast.Constant) and text.count("\n") == end - node.lineno
            yield PyString(node.lineno, end, text, exact_lines=exact)
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _pragmas(path: Path, source: str) -> tuple[dict[int, str], list[Finding]]:
    """``# pit: exempt <reason>`` comments by line, and findings for those without a reason."""
    exempt: dict[int, str] = {}
    findings: list[Finding] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type != tokenize.COMMENT or (reason := pragma_reason(token.string)) is None:
                continue
            if reason:
                exempt[token.start[0]] = reason
            else:
                findings.append(Finding(path, token.start[0], "pit: exempt needs a reason"))
    except (tokenize.TokenError, SyntaxError) as exc:
        raise ConfigError(f"cannot tokenize {path}: {exc}") from exc
    return exempt, findings


def _scan_python(path: Path, source: str, rules: Rules) -> list[Finding]:
    """Check the SQL strings of one Python module."""
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from exc
    exempt, findings = _pragmas(path, source)
    for string in sql_literals(tree):
        if any(line in exempt for line in range(string.line, string.end_line + 1)):
            continue
        if not looks_like_sql(string.text):
            continue
        for issue in check_sql(string.text, rules):
            line = string.line + (string.text.count("\n", 0, issue.offset) if string.exact_lines else 0)
            findings.append(Finding(path, line, issue.message))
    return findings


def _scan_sql(path: Path, text: str, rules: Rules) -> list[Finding]:
    """Check a whole ``.sql`` file."""
    return [Finding(path, text.count("\n", 0, i.offset) + 1, i.message) for i in check_sql(text, rules)]


def scan_file(path: Path, config: Config) -> list[Finding]:
    """Check one Python or SQL file.

    Args:
        path: File to scan (``.py`` or ``.sql``).
        config: Settings.

    Returns:
        Findings in line order.

    Raises:
        ConfigError: The file cannot be read, parsed, or checked because it is too deeply
            nested (a scan that skipped it would pass).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    scan = _scan_sql if path.suffix == ".sql" else _scan_python
    try:
        findings = scan(path, text, config.rules())
    except RecursionError as exc:
        raise ConfigError(f"{path} is too deeply nested to check") from exc
    return sorted(findings, key=lambda f: f.line)


def _excluded(relative: str, patterns: Sequence[str]) -> bool:
    """Whether a repo-relative path matches an exclude pattern."""
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in patterns)


def _relative(path: Path, repo: Path) -> str:
    """``path`` relative to the repository, POSIX style; absolute if it is outside."""
    return (path.relative_to(repo) if path.is_relative_to(repo) else path).as_posix()


def _pruned(directory: Path) -> bool:
    """Whether a directory below a configured path is never scanned."""
    if directory.name in _ALWAYS_SKIPPED or (directory / "pyvenv.cfg").exists():
        return True
    return directory.name in _SKIPPED_UNLESS_PACKAGE and not (directory / "__init__.py").exists()


def _walk(root: Path, repo: Path, exclude: Sequence[str]) -> Iterator[Path]:
    """Files to scan below a configured directory."""
    for directory, subdirectories, files in os.walk(root):
        here = Path(directory)
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if not _pruned(here / name) and not _excluded(_relative(here / name, repo), exclude)
        )
        for name in files:
            candidate = here / name
            if candidate.suffix in _SUFFIXES and not _excluded(_relative(candidate, repo), exclude):
                yield candidate


def source_files(repo: Path, paths: Sequence[str], exclude: Sequence[str] = ()) -> list[Path]:
    """Expand configured paths to the Python and SQL files to scan.

    Args:
        repo: Repository root.
        paths: Files or directories, relative to ``repo``.
        exclude: Glob patterns against repo-relative paths.

    Returns:
        Sorted file list.

    Raises:
        ConfigError: A configured path does not exist, a configured file is neither
            Python nor SQL, or nothing is left to scan.
    """
    repo = repo.resolve()
    files: set[Path] = set()
    for entry in paths:
        target = (repo / entry).resolve()
        if not target.exists():
            raise ConfigError(f"configured path does not exist: {entry}")
        if target.is_dir():
            files.update(_walk(target, repo, exclude))
        elif target.suffix not in _SUFFIXES:
            raise ConfigError(f"configured file is neither .py nor .sql: {entry}")
        elif not _excluded(_relative(target, repo), exclude):
            files.add(target)
    if not files:
        raise ConfigError(f"no .py or .sql files to scan under {', '.join(paths)}")
    return sorted(files)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check.

    Args:
        argv: Command-line arguments.

    Returns:
        0 clean, 1 violations, 2 configuration error.
    """
    parser = argparse.ArgumentParser(prog="failclosed-pit-check", description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=Path())
    parser.add_argument("paths", nargs="*", help="override the configured paths")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    try:
        config = load_config(repo)
        files = source_files(repo, args.paths or config.paths, config.exclude)
        findings = [f for path in files for f in scan_file(path, config)]
    except ConfigError as exc:
        print(f"pit check: configuration error: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.render(repo))
    print(f"pit check: {len(files)} file(s), {len(findings)} violation(s)", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
