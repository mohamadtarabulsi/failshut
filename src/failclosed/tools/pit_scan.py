"""Fail the build when code reads a point-in-time table without bounding both time axes.

Scans Python files for SQL string literals (plain, implicitly or explicitly concatenated,
and the literal parts of f-strings) that read from a configured point-in-time table, and
requires both ``event_time <= <bound>`` and ``knowledge_time <= <bound>`` in the same
statement. Writes (INSERT, UPDATE, DELETE, DDL) are not reads and are skipped. A
statement that really must read every version carries ``-- pit: exempt <reason>``.

This is a lexical check, not a SQL parser: it is meant to catch the common mistake
(forgetting the knowledge-time bound), not to prove a query correct.

Usage: ``failclosed-pit-check [--repo .] [PATH ...]``.
Exit codes: 0 clean, 1 violations, 2 configuration error.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

_WRITES = frozenset({"insert", "update", "delete", "create", "alter", "drop", "truncate", "grant", "comment"})
_EXEMPT = re.compile(r"--\s*pit:\s*exempt\b", re.IGNORECASE)
_FIRST_WORD = re.compile(r"^\W*(\w+)")


class ConfigError(Exception):
    """The ``[tool.failclosed.pit]`` settings are missing or malformed."""


@dataclass(frozen=True)
class Finding:
    """One statement missing a bound."""

    path: Path
    line: int
    table: str
    missing: tuple[str, ...]

    def render(self, root: Path) -> str:
        """Format for the terminal.

        Args:
            root: Paths are shown relative to this.

        Returns:
            ``path:line: message``.
        """
        shown = self.path.relative_to(root) if self.path.is_relative_to(root) else self.path
        bounds = " and ".join(f"{column} <= asof" for column in self.missing)
        return f"{shown}:{self.line}: reads {self.table} without {bounds}"


@dataclass(frozen=True)
class Config:
    """Tables to guard and where to look."""

    tables: tuple[str, ...]
    paths: tuple[str, ...]


def load_config(repo: Path) -> Config:
    """Read ``[tool.failclosed.pit]`` from the repo's pyproject.

    Args:
        repo: Repository root.

    Returns:
        The settings.

    Raises:
        ConfigError: The section, its tables or its paths are missing.
    """
    try:
        data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read pyproject.toml: {exc}") from exc
    section = data.get("tool", {}).get("failclosed", {}).get("pit", {})
    tables, paths = section.get("tables"), section.get("paths")
    if not tables or not all(isinstance(t, str) and t.isidentifier() for t in tables):
        raise ConfigError("[tool.failclosed.pit] tables must be a non-empty list of identifiers")
    if not paths or not all(isinstance(p, str) for p in paths):
        raise ConfigError("[tool.failclosed.pit] paths must be a non-empty list of paths")
    return Config(tables=tuple(tables), paths=tuple(paths))


def _folded(node: ast.expr) -> str | None:
    """The literal text of a string expression, with ``{}`` for interpolated parts."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_folded(part) or "{}" for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded(node.left), _folded(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def sql_literals(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Yield ``(line, text)`` for each outermost string expression.

    Args:
        tree: Parsed module.

    Yields:
        Line number and folded text.
    """
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.expr) and (text := _folded(node)) is not None:
            yield node.lineno, text
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def check_statement(text: str, tables: Sequence[str]) -> tuple[str, tuple[str, ...]] | None:
    """Return ``(table, missing bounds)`` if ``text`` reads a guarded table unbounded.

    Args:
        text: A SQL string.
        tables: Guarded tables.

    Returns:
        The violation, or ``None``.
    """
    first = _FIRST_WORD.match(text)
    if first is None or first.group(1).lower() in _WRITES or _EXEMPT.search(text):
        return None
    for table in tables:
        if re.search(rf"\b(?:from|join)\s+(?:\w+\.)?{table}\b", text, re.IGNORECASE):
            missing = tuple(
                column
                for column in ("event_time", "knowledge_time")
                if not re.search(rf"\b(?:\w+\.)?{column}\s*<=?", text, re.IGNORECASE)
            )
            return (table, missing) if missing else None
    return None


def scan_file(path: Path, tables: Sequence[str]) -> list[Finding]:
    """Check one Python file.

    Args:
        path: File to scan.
        tables: Guarded tables.

    Returns:
        Findings in line order.

    Raises:
        ConfigError: The file cannot be parsed (a scan that skipped it would pass).
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from exc
    findings = [
        Finding(path, line, *hit)
        for line, text in sql_literals(tree)
        if (hit := check_statement(text, tables)) is not None
    ]
    return sorted(findings, key=lambda f: f.line)


def python_files(repo: Path, paths: Sequence[str]) -> list[Path]:
    """Expand configured paths to Python files.

    Args:
        repo: Repository root.
        paths: Files or directories, relative to ``repo``.

    Returns:
        Sorted file list.

    Raises:
        ConfigError: A configured path does not exist.
    """
    files: set[Path] = set()
    for entry in paths:
        target = (repo / entry).resolve()
        if not target.exists():
            raise ConfigError(f"configured path does not exist: {entry}")
        files.update([target] if target.is_file() else target.rglob("*.py"))
    return sorted(f for f in files if "__pycache__" not in f.parts)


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
        files = python_files(repo, args.paths or config.paths)
        findings = [f for path in files for f in scan_file(path, config.tables)]
    except ConfigError as exc:
        print(f"pit check: configuration error: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.render(repo))
    print(f"pit check: {len(files)} file(s), {len(findings)} violation(s)", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
