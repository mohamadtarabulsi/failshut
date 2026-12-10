"""Fail the build when code reads a point-in-time table without bounding both time axes.

Scans Python files and ``.sql`` files (suffixes in any case) under the configured paths.
In Python it checks string expressions that are SQL: plain (``str``, or ``bytes`` that are
UTF-8), implicitly or explicitly concatenated (``+``), f-strings, ``"...".format(...)`` and
``"..." % ...`` templates, ``sep.join([...])`` of literals (directly or through a local
name), and a ``sql = "..."`` followed directly by ``sql += "..."`` statements. A
conditional part (``"FROM a" if c else "FROM b"``) is read with each branch, in every
combination with the string's other conditional parts; a string with more combinations
than the scan checks is reported. Other interpolated parts and format arguments become
holes, and the strings inside them are checked on their own. A module-level string
constant that is bound nowhere else in the module is substituted. What counts as
SQL is decided by :func:`failclosed.tools.pit_sql.looks_like_sql`: a string that starts
like a statement (``SELECT``, ``WITH name AS (``, ``UPDATE name SET``, ``COPY name TO``,
``DO $$`` and so on), like a fragment of one (``FROM``, ``JOIN``, or an interpolation
followed later by ``FROM``, ``JOIN`` or ``USING``), or that has ``SELECT`` before
``FROM``. Docstrings are skipped. Python is read as the interpreter reads it (a BOM or a
coding declaration is honoured). A ``.sql`` file, UTF-8 with or without a BOM, is
checked whole.

Every query block that reads a configured table (see :mod:`failclosed.tools.pit_sql` for
what that means) must bound both its time columns in a ``WHERE`` or ``ON`` condition.
A table name interpolated into the SQL is treated as a point-in-time table. Two ways
to exempt a read that really must see every version, each with a reason:

* a comment starting ``-- pit: exempt <reason>`` in the SQL: the statement or subquery
  it is attached to;
* ``# pit: exempt <reason>`` in a Python comment (it must start a ``#`` segment, so
  ``# noqa: S608 # pit: exempt <reason>`` works): every statement of every string that
  has a line on that physical line. A pragma on a line with no SQL string is reported.

Settings, in ``[tool.failclosed.pit]`` of ``pyproject.toml``:

* ``tables`` (required): the point-in-time tables;
* ``paths`` (required): files or directories to scan, relative to the repository;
* ``exclude``: glob patterns (``fnmatch``, ``*`` also matches ``/``) against paths
  relative to the repository; a leading ``./`` and a trailing ``/`` are dropped, and a
  pattern that matches a directory skips all of it. Below a configured path, ``.git``,
  ``.venv``, ``site-packages``, ``node_modules``, ``__pycache__`` and any directory
  holding a ``pyvenv.cfg`` are always skipped, and so are ``venv``, ``build`` and
  ``dist`` unless they hold an ``__init__.py`` (a package of that name is scanned).
  Symlinked directories are followed, each real directory once;
* ``event_column`` and ``knowledge_column``: the default time columns
  (``event_time``, ``knowledge_time``);
* ``[tool.failclosed.pit.columns]``: per-table overrides, ``table = [event, knowledge]``.

This is a lint, not a proof: it reads SQL that is visible in one string or file. A
query assembled elsewhere, or by a query builder, is not seen. The runtime guards
(:func:`failclosed.pit.require_asof`, :class:`failclosed.pit.PitStore`) and their tests
are the real check.

Usage: ``failclosed-pit-check [--repo .] [PATH ...]``.
Exit codes: 0 clean, 1 violations, 2 configuration error (including a directory that
cannot be listed, a file that cannot be read or parsed or is too deeply nested to check,
and nothing at all to scan).
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import io
import itertools
import math
import os
import re
import string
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
_SUFFIXES = frozenset({".py", ".sql"})  # compared case-insensitively
_KEYS = frozenset({"tables", "paths", "exclude", "event_column", "knowledge_column", "columns"})
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_HOLE = "{}"
# Combinations of conditional parts (``a if c else b``) checked for one string. A string
# with more is reported, so no combination goes unchecked silently; a sample of
# ``_SAMPLES`` of its combinations is still checked.
_MAX_VARIANTS = 256
_SAMPLES = 16
_FIELD_HEAD = re.compile(r"[.\[]")  # where ``name.attribute`` or ``name[index]`` starts
# A ``%`` conversion: ``%[(key)][flags][width][.precision][length]type``.
_PERCENT = re.compile(
    r"%(?:\((?P<key>[^()]*)\))?(?P<spec>[-#0 +]*(?:\*|\d+)?(?:\.(?:\*|\d+)?)?[hlL]?)(?P<type>.?)", re.DOTALL
)
_OVERFLOW = (
    f"has more than {_MAX_VARIANTS} combinations of conditional parts, too many to check each;"
    " split the query or exempt it"
)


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

    ``texts`` holds one text per combination of its conditional parts (``"FROM a" if c
    else "FROM b"``); most strings have one. ``exact_lines`` is set when the text's
    newlines are the source's line breaks, so an offset into the text maps to a source
    line. ``open_end`` is cleared for a module constant that every use folds into a
    longer string: a ``FROM`` at its end is completed, and checked, there. ``overflow``
    is set when the string has more combinations than :data:`_MAX_VARIANTS`; ``texts``
    then holds a sample of them.
    """

    line: int
    end_line: int
    texts: tuple[str, ...]
    exact_lines: bool = False
    open_end: bool = True
    overflow: bool = False


@dataclass(frozen=True)
class _Text:
    """A folded string expression: its texts and the parts that became holes.

    ``overflow`` means what it means for :class:`PyString`; ``names`` are the module
    constants put in.
    """

    texts: tuple[str, ...]
    holes: tuple[ast.AST, ...] = ()
    overflow: bool = False
    names: tuple[ast.Name, ...] = ()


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


def _exclude_patterns(section: Mapping[str, object]) -> tuple[str, ...]:
    """Validate ``exclude``; a leading ``./`` and a trailing ``/`` are dropped."""
    patterns = []
    for raw in _string_list(section, "exclude", required=False):
        pattern = raw.removeprefix("./").rstrip("/")
        if not pattern or pattern.startswith("/"):
            raise ConfigError(f"[tool.failclosed.pit] exclude pattern {raw!r} is not repository-relative")
        patterns.append(pattern)
    return tuple(patterns)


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
        exclude=_exclude_patterns(section),
        event_column=event,
        knowledge_column=knowledge,
        columns=_column_overrides(section.get("columns", {}), tables),
    )


class _Folder:
    """Turns Python string expressions into SQL text, with holes for what is not literal."""

    def __init__(self, tree: ast.Module) -> None:
        self.constants, self.constant_nodes = _module_constants(tree)
        self.loads: Counter[str] = Counter(
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in self.constants
        )
        self.substituted: set[ast.Name] = set()
        # Constants put into a string with too many combinations, whose sample may leave
        # them out: such a use does not complete the constant.
        self.unsampled: set[ast.Name] = set()
        self.folded: dict[ast.AST, _Text | None] = {}
        self.replaced: dict[ast.AST, tuple[PyString, tuple[ast.AST, ...]]] = {}
        self.consumed: set[ast.AST] = set()
        self.skipped: set[ast.AST] = set(_docstrings(tree))
        for statements in _statement_lists(tree):
            self._chains(statements)
        for scope in ast.walk(tree):
            if isinstance(scope, _SCOPES):
                self._joined_lists(scope)

    def fold(self, node: ast.AST) -> _Text | None:
        """The texts of a string expression, or None if ``node`` is not one.

        Args:
            node: An expression.

        Returns:
            The texts, with ``{}`` for each interpolated part, and the parts that became
            holes (their own strings are checked separately).
        """
        if node not in self.folded:
            self.folded[node] = self._fold(node)
        return self.folded[node]

    def _fold(self, node: ast.AST) -> _Text | None:
        """:meth:`fold`, without the memo (a nested expression is asked about more than once)."""
        if isinstance(node, ast.Constant):
            text = _constant_text(node.value)
            return None if text is None else _Text((text,))
        if isinstance(node, ast.JoinedStr):
            return self._concat(node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._sum(node)
        if isinstance(node, ast.Call):
            parts = _literal_join(node)
            return self._format_call(node) if parts is None else self._concat(parts[1], parts[0])
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return self._percent(node)
        return None

    def _sum(self, node: ast.BinOp) -> _Text | None:
        """A chain of ``+`` that has text in it, folded; None for one that has none."""
        leaves, adds = _sum_chain(node)
        if any(self.fold(leaf) is not None or self._constant(leaf) is not None for leaf in leaves):
            return self._concat(leaves)
        # No part of the chain is text, so no shorter chain inside it is either.
        self.folded.update(dict.fromkeys(adds))
        return None

    def composed(self) -> set[str]:
        """Module constants whose every use was folded into a longer string.

        Returns:
            Their names; complete only once every string of the module has been folded.
        """
        uses = Counter(node.id for node in self.substituted - self.unsampled)
        return {name for name, count in self.loads.items() if uses[name] == count}

    def _constant(self, node: ast.AST) -> str | None:
        """The value of a module-level string constant named by ``node``."""
        return self.constants.get(node.id) if isinstance(node, ast.Name) else None

    def _piece(self, node: ast.AST) -> _Text:
        """One part of a string expression: its texts, a constant's value, or a hole.

        A conditional expression gives the texts of both branches.
        """
        if isinstance(node, ast.FormattedValue):
            if node.conversion != -1 or node.format_spec is not None or _is_bytes(node.value):
                return _Text((_HOLE,), (node,))
            node = node.value
        constant = self._constant(node)
        if constant is not None and isinstance(node, ast.Name):
            self.substituted.add(node)
            return _Text((constant,), names=(node,))
        folded = self.fold(node)
        if folded is not None:
            return folded
        if isinstance(node, ast.IfExp):
            body, orelse = self._piece(node.body), self._piece(node.orelse)
            texts = tuple(dict.fromkeys(body.texts + orelse.texts))
            overflow = body.overflow or orelse.overflow or len(texts) > _MAX_VARIANTS
            kept = texts[: _SAMPLES if overflow else _MAX_VARIANTS]
            holes = (node.test, *body.holes, *orelse.holes)
            return self._sampled(_Text(kept, holes, overflow, body.names + orelse.names))
        return _Text((_HOLE,), (node,))

    def _sampled(self, text: _Text) -> _Text:
        """``text``, noting the constants in it if only a sample of it is checked."""
        if text.overflow:
            self.unsampled.update(text.names)
        return text

    def _concat(self, nodes: Sequence[ast.AST], separator: str = "") -> _Text:
        """The texts of ``nodes`` joined, one per combination of their conditional parts."""
        return self._sampled(_joined([self._piece(node) for node in nodes], separator))

    def _template(self, node: ast.AST, kinds: tuple[type, ...]) -> str | None:
        """The text of a literal or a module constant used as a format template."""
        if isinstance(node, ast.Constant):
            return _constant_text(node.value) if isinstance(node.value, kinds) else None
        return self._constant(node)

    def _argument(self, node: ast.AST | None, taken: set[ast.AST], *, plain: bool) -> _Text:
        """A format argument: its texts when it is put in as it is, else a hole."""
        if node is None:
            return _Text((_HOLE,))
        taken.add(node)
        return self._piece(node) if plain else _Text((_HOLE,), (node,))

    def _filled(self, template: ast.AST, pieces: Sequence[_Text], arguments: Sequence[ast.AST]) -> _Text:
        """A format template filled in; an argument no field took is checked on its own.

        ``pieces`` already took the arguments in ``arguments`` that a field names.
        """
        text = _joined(pieces)
        names = text.names
        if isinstance(template, ast.Name):
            self.substituted.add(template)
            names = (template, *names)
        return self._sampled(_Text(text.texts, (*text.holes, *arguments), text.overflow, names))

    def _format_call(self, node: ast.Call) -> _Text | None:
        """``"...".format(...)``, each field filled in from its argument or left a hole.

        A template Python refuses when it runs (``{}`` mixed with ``{0}``, a field with
        no argument) is filled in as far as it goes: that query never reaches the database.
        """
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "format":
            return None
        template = self._template(func.value, (str,))
        if template is None:
            return None
        try:
            fields = list(string.Formatter().parse(template))
        except ValueError:
            return None
        starred = any(isinstance(arg, ast.Starred) for arg in node.args)
        positional: dict[int, ast.expr] = {} if starred else dict(enumerate(node.args))
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg is not None}
        pieces: list[_Text] = []
        taken: set[ast.AST] = set()
        automatic = 0  # the index the next ``{}`` takes
        for literal, name, spec, conversion in fields:
            pieces.append(_Text((literal,)))
            if name is None:
                continue
            head = _FIELD_HEAD.split(name, maxsplit=1)[0]
            if head and not head.isdigit():
                argument = keywords.get(head)
            else:
                argument = positional.get(int(head) if head else automatic)
                automatic += not head
            plain = head == name and not spec and conversion in {None, "s"}
            pieces.append(self._argument(argument, taken, plain=plain))
        spare = [arg for arg in [*node.args, *(k.value for k in node.keywords)] if arg not in taken]
        return self._filled(func.value, pieces, spare)

    def _percent(self, node: ast.BinOp) -> _Text | None:
        """``"..." % values``, each conversion filled in from its value or left a hole.

        As with :meth:`_format_call`, a template Python refuses is filled in as far as it
        goes.
        """
        template = self._template(node.left, (str, bytes))
        if template is None:
            return None
        right = node.right
        values: Sequence[ast.expr] = [right]  # a single value, or a tuple that is not written out
        mapping: dict[str, ast.expr] = {}
        if isinstance(right, ast.Tuple) and not any(isinstance(e, ast.Starred) for e in right.elts):
            values = right.elts
        elif isinstance(right, ast.Dict):
            mapping = {
                key.value: value
                for key, value in zip(right.keys, right.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
        numbered = dict(enumerate(values))
        pieces: list[_Text] = []
        taken: set[ast.AST] = set()
        start = position = 0
        for match in _PERCENT.finditer(template):
            key, spec, kind = match.group("key", "spec", "type")
            pieces.append(_Text((template[start : match.start()],)))
            start = match.end()
            if kind == "%":  # ``%%``; with a key or a width Python refuses it
                pieces.append(_Text(("%",)))
                continue
            if key is None:
                argument = numbered.get(position)
                position += 1
            else:
                argument = mapping.get(key)
            pieces.append(self._argument(argument, taken, plain=kind == "s" and not spec))
        pieces.append(_Text((template[start:],)))
        candidates = right.values if isinstance(right, ast.Dict) else values
        return self._filled(node.left, pieces, [value for value in candidates if value not in taken])

    def _chains(self, statements: Sequence[ast.stmt]) -> None:
        """Fold ``name = "..."`` with the ``name += "..."`` statements directly after it."""
        index = 0
        while index < len(statements):
            target, value = _assignment(statements[index])
            end = index + 1
            while target and end < len(statements) and _appends_to(statements[end], target):
                end += 1
            if value is not None and end > index + 1 and self.fold(value) is not None:
                tail = [s for s in statements[index + 1 : end] if isinstance(s, ast.AugAssign)]
                text = self._concat([value, *(s.value for s in tail)])
                end_line = tail[-1].end_lineno or value.lineno
                string = PyString(value.lineno, end_line, text.texts, overflow=text.overflow)
                self.replaced[value] = (string, text.holes)
                self.consumed.update(tail)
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
                text = self._concat(listed.elts, separator)
                end_line = listed.end_lineno or listed.lineno
                string = PyString(listed.lineno, end_line, text.texts, overflow=text.overflow)
                self.replaced[listed] = (string, text.holes)


def _constant_text(value: object) -> str | None:
    """The text of a ``str`` constant, or of a ``bytes`` one that is UTF-8."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return None


def _joined(pieces: Sequence[_Text], separator: str = "") -> _Text:
    """The texts of ``pieces`` joined, one per combination of their texts.

    Past :data:`_MAX_VARIANTS` combinations the result overflows and keeps a sample of
    :data:`_SAMPLES` texts: the first text of every piece joined, then each other text
    of each piece in turn with the rest at their first.
    """
    holes = tuple(hole for piece in pieces for hole in piece.holes)
    names = tuple(name for piece in pieces for name in piece.names)
    overflow = any(piece.overflow for piece in pieces)
    if not overflow and math.prod(len(piece.texts) for piece in pieces) <= _MAX_VARIANTS:
        texts = (separator.join(parts) for parts in itertools.product(*(piece.texts for piece in pieces)))
        return _Text(tuple(dict.fromkeys(texts)), holes, names=names)
    first = [piece.texts[0] for piece in pieces]
    kept = [separator.join(first)]
    for index, piece in enumerate(pieces):
        for text in piece.texts[1 : 1 + _SAMPLES - len(kept)]:
            kept.append(separator.join([*first[:index], text, *first[index + 1 :]]))
    return _Text(tuple(dict.fromkeys(kept)), holes, overflow=True, names=names)


def _is_bytes(node: ast.AST) -> bool:
    """A ``bytes`` literal (which an f-string renders as ``b'...'``, not as its text)."""
    return isinstance(node, ast.Constant) and isinstance(node.value, bytes)


def _sum_chain(node: ast.expr) -> tuple[list[ast.expr], list[ast.BinOp]]:
    """The operands of a chain of ``+``, left to right, and the ``+`` nodes of the chain.

    Iterative, so a chain of thousands of operands does not exhaust the stack.
    """
    leaves: list[ast.expr] = []
    adds: list[ast.BinOp] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.BinOp) and isinstance(current.op, ast.Add):
            adds.append(current)
            stack.extend((current.right, current.left))
        else:
            leaves.append(current)
    return leaves, adds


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


def _module_constants(tree: ast.Module) -> tuple[dict[str, str], dict[ast.AST, str]]:
    """Module-level ``NAME = "text"`` whose name is bound nowhere else in the module.

    Returns the values by name, and the names by value node.
    """
    bindings: Counter[str] = Counter()
    for node in ast.walk(tree):
        bindings.update(_bound_names(node))
    constants: dict[str, str] = {}
    nodes: dict[ast.AST, str] = {}
    for statement in tree.body:
        target, value = _assignment(statement)
        if (
            target
            and bindings[target] == 1
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            constants[target] = value.value
            nodes[value] = target
    return constants, nodes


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

    The parts of a folded expression that became holes (a call's arguments, say) are
    searched for strings of their own, which are yielded separately.

    Args:
        tree: Parsed module.

    Yields:
        The folded strings, in source order.
    """
    folder = _Folder(tree)
    found: list[tuple[ast.AST, PyString]] = []
    stack: list[ast.AST] = [tree]
    visited: set[ast.AST] = set()  # each node once, however it is reached
    while stack:
        node = stack.pop()
        if node in visited or node in folder.consumed or node in folder.skipped:
            continue
        visited.add(node)
        holes: tuple[ast.AST, ...] = ()
        if (replaced := folder.replaced.get(node)) is not None:
            string, holes = replaced
            found.append((node, string))
        elif isinstance(node, ast.expr) and (text := folder.fold(node)) is not None:
            end = node.end_lineno or node.lineno
            exact = _exact_lines(node, text.texts)
            found.append((node, PyString(node.lineno, end, text.texts, exact, overflow=text.overflow)))
            holes = text.holes
        else:
            holes = tuple(ast.iter_child_nodes(node))
        stack.extend(reversed(holes))
    composed = folder.composed()
    for node, string in found:
        if folder.constant_nodes.get(node) in composed:
            yield PyString(string.line, string.end_line, string.texts, string.exact_lines, open_end=False)
        else:
            yield string


def _exact_lines(node: ast.expr, texts: Sequence[str]) -> bool:
    """Whether the texts' newlines are the source's line breaks.

    That holds for a literal that spans as many lines as it has newlines, and for such a
    literal used as a ``.format`` or ``%`` template when what is filled in adds none.
    """
    template: ast.AST = node
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        template = node.func.value
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        template = node.left
    if not isinstance(template, ast.Constant) or (text := _constant_text(template.value)) is None:
        return False
    newlines = text.count("\n")
    span = (template.end_lineno or template.lineno) - template.lineno
    return newlines == span and all(variant.count("\n") == newlines for variant in texts)


def _pragmas(path: Path, source: bytes) -> tuple[dict[int, str], list[Finding]]:
    """``# pit: exempt <reason>`` comments by line, and findings for those without a reason."""
    exempt: dict[int, str] = {}
    findings: list[Finding] = []
    try:
        for token in tokenize.tokenize(io.BytesIO(source).readline):
            if token.type != tokenize.COMMENT or (reason := pragma_reason(token.string)) is None:
                continue
            if reason:
                exempt[token.start[0]] = reason
            else:
                findings.append(Finding(path, token.start[0], "pit: exempt needs a reason"))
    except (tokenize.TokenError, SyntaxError, ValueError) as exc:
        raise ConfigError(f"cannot tokenize {path}: {exc}") from exc
    return exempt, findings


def _scan_python(path: Path, source: bytes, rules: Rules) -> list[Finding]:
    """Check the SQL strings of one Python module (bytes, so a BOM or coding cookie is honoured)."""
    try:
        tree = ast.parse(source, filename=str(path))
    except (SyntaxError, ValueError) as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from exc
    exempt, findings = _pragmas(path, source)
    used: set[int] = set()
    for literal in sql_literals(tree):
        texts = [text for text in literal.texts if looks_like_sql(text)]
        if not texts:
            continue
        pragmas = [line for line in range(literal.line, literal.end_line + 1) if line in exempt]
        if pragmas:
            used.update(pragmas)
            continue
        found: dict[tuple[int, str], None] = {}
        if literal.overflow:
            found[literal.line, _OVERFLOW] = None
        for text in texts:
            for issue in check_sql(text, rules, open_end=literal.open_end):
                line = literal.line + (text.count("\n", 0, issue.offset) if literal.exact_lines else 0)
                found[line, issue.message] = None
        findings.extend(Finding(path, line, message) for line, message in found)
    findings.extend(
        Finding(path, line, "pit: exempt applies to no SQL string") for line in exempt.keys() - used
    )
    return findings


def _scan_sql(path: Path, text: str, rules: Rules) -> list[Finding]:
    """Check a whole ``.sql`` file."""
    return [Finding(path, text.count("\n", 0, i.offset) + 1, i.message) for i in check_sql(text, rules)]


def _is_sql(path: Path) -> bool:
    """Whether a file is checked as SQL rather than Python."""
    return path.suffix.lower() == ".sql"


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
        data = path.read_bytes()
        text = data.decode("utf-8-sig") if _is_sql(path) else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        if _is_sql(path):
            findings = _scan_sql(path, text, config.rules())
        else:
            findings = _scan_python(path, data, config.rules())
    except RecursionError as exc:
        raise ConfigError(f"{path} is too deeply nested to check") from exc
    return sorted(findings, key=lambda f: f.line)


def _excluded(relative: str, patterns: Sequence[str]) -> bool:
    """Whether a repo-relative path matches an exclude pattern."""
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in patterns)


def _relative(path: Path, repo: Path) -> str:
    """``path`` relative to the repository, POSIX style; absolute if it is outside."""
    return (path.relative_to(repo) if path.is_relative_to(repo) else path).as_posix()


def _exists(path: Path) -> bool:
    """Whether ``path`` exists; a directory that cannot be searched is a configuration error."""
    try:
        return path.exists()
    except OSError as exc:
        raise ConfigError(f"cannot read {path.parent}: {exc.strerror or exc}") from exc


def _pruned(directory: Path) -> bool:
    """Whether a directory below a configured path is never scanned."""
    if directory.name in _ALWAYS_SKIPPED or _exists(directory / "pyvenv.cfg"):
        return True
    return directory.name in _SKIPPED_UNLESS_PACKAGE and not _exists(directory / "__init__.py")


def _unlistable(error: OSError) -> None:
    """``os.walk`` error handler: a directory that cannot be listed stops the scan."""
    raise ConfigError(f"cannot list {error.filename}: {error.strerror or error}")


def _has_suffix(path: Path) -> bool:
    """A ``.py`` or ``.sql`` file name, in any case."""
    return path.suffix.lower() in _SUFFIXES


def _walk(root: Path, repo: Path, exclude: Sequence[str], seen: set[Path]) -> Iterator[Path]:
    """Files to scan below a configured directory.

    Symlinked directories are followed; ``seen`` holds the real paths already walked, so
    a link loop or a second link to the same directory is walked once.
    """
    seen.add(root.resolve())
    for directory, subdirectories, files in os.walk(root, onerror=_unlistable, followlinks=True):
        here = Path(directory)
        kept = []
        for name in sorted(subdirectories):
            child = here / name
            if _pruned(child) or _excluded(_relative(child, repo), exclude):
                continue
            real = child.resolve()
            if real not in seen:
                seen.add(real)
                kept.append(name)
        subdirectories[:] = kept
        for name in files:
            candidate = here / name
            if _has_suffix(candidate) and not _excluded(_relative(candidate, repo), exclude):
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
    seen: set[Path] = set()
    for entry in paths:
        target = (repo / entry).resolve()
        if not _exists(target):
            raise ConfigError(f"configured path does not exist: {entry}")
        if target.is_dir() and _excluded(_relative(target, repo), exclude):
            continue
        if target.is_dir():
            files.update(_walk(target, repo, exclude, seen))
        elif not _has_suffix(target):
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
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path(),
        help="the directory whose pyproject.toml holds [tool.failclosed.pit] (default: current directory)",
    )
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
