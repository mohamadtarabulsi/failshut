"""Lexical analysis of SQL text for the point-in-time scan.

This is not a SQL parser. It splits the text into tokens (dropping comments, keeping
quoted names and interpolation holes), nests them by parentheses and walks each query
block: the tables it reads after ``FROM``, ``JOIN``, a comma in the ``FROM`` list,
``USING`` in ``DELETE`` or ``MERGE``, ``TABLE`` where a query can start, or ``COPY name
TO``, and the comparisons that are mandatory conjuncts of its ``WHERE`` and ``ON``
conditions. A read of a point-in-time table must bound both of its time columns in the
same block::

    col <= bound    col < bound    bound >= col    bound > col    col BETWEEN a AND b

When the table has an alias the bound must use it; an unqualified column counts only
when the block reads a single source and has no ``JOIN``. A ``WHERE`` bound counts for
the sources the statement read before it (not for those of an earlier statement that a
missing ``;`` runs into). An ``ON`` bound counts only for the sources that condition
filters: both sides of an inner join, the joined side of ``LEFT JOIN``, the preceding
side of ``RIGHT JOIN``, neither side of ``FULL JOIN``, and never the ``USING`` source of
``MERGE``.

Statements are split at ``;``, at set operators, at a ``SELECT`` that follows a
``SELECT`` or ``WHERE`` of the same level, at ``INSERT``, ``UPDATE``, ``DELETE`` or
``MERGE`` after a ``FROM`` list or ``WHERE`` (but not in ``DO UPDATE``, ``THEN UPDATE`` or
``FOR UPDATE``), and after the ``LOOP`` of a PL/pgSQL loop header.

A table name that is interpolated is treated as a point-in-time table, because the text
does not say which table it is. That covers ``{...}``, ``{{ ... }}``, ``${...}``, ``%s``
and ``%(name)s``, a quoted name that contains one (``"{table}"``), a name written
against one with no space between (``pit_{kind}``), a psql variable (``:name``), a
``string.Template`` name (``$name``), and, in a statement that starts with ``SELECT``,
``WITH`` or a write word, a ``FROM`` or ``JOIN`` at the end of the text, whose table is
appended by other code.

A comment that starts with ``pit: exempt <reason>`` (``-- pit: exempt ...`` or
``/* pit: exempt ... */``) exempts the statement or subquery it is attached to: a marker
at the end of a line attaches to the token before it, a marker on a line of its own to
the token after it. Parentheses, ``;`` and set operators are passed over. A marker with
no reason, or with no statement to attach to, is itself an issue. Bodies in dollar quotes
(``$$ ... $$``) are checked as SQL too. In a script, the data rows of ``COPY ... FROM
STDIN`` are skipped (see :func:`lex`).
"""

from __future__ import annotations

import bisect
import itertools
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypeGuard

_LEXEME = re.compile(
    r"""
      (?P<space>\s+)
    | (?P<block>/\*)
    | (?P<dollar>\$(?:[^\W\d]\w*)?\$)
    | (?P<comment>--[^\n\r]*)
    | (?P<string>[eE]'(?:[^'\\]|\\.|'')*'?|'(?:[^']|'')*'?)
    | (?P<ident>"(?:[^"]|"")*"?)
    | (?P<param>\$\d+)
    | (?P<hole>\{\{.*?\}\}|\$?\{[^{}\n]*\}|%(?:\([^()\n]*\))?s)
    | (?P<word>[^\W\d][\w$]*)
    | (?P<number>\d[\w.]*)
    | (?P<open>\()
    | (?P<close>\))
    | (?P<punct>::|[,;.:\[\]])
    | (?P<op>[-+*/<>=~!@#%^&|`?](?:(?!--|/\*|%(?:\([^()\n]*\))?s|\?(?![|&]))[-+*/<>=~!@#%^&|`?])*)
    | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)
_COMMENT_MARK = re.compile(r"/\*|\*/")
# The line that ends the data of ``COPY ... FROM STDIN`` in a psql script.
_COPY_DATA_END = re.compile(r"^\\\.\r?$", re.MULTILINE)
_DEPTH = {"/*": 1, "*/": -1}
_HOLE_INSIDE = re.compile(r"\{[^{}\n]*\}|%(?:\([^()\n]*\))?s")
_SQL_MARKER = re.compile(r"(?:--|/\*)[\s*]*pit:\s*exempt\b(?P<reason>.*)", re.IGNORECASE | re.DOTALL)
_PY_MARKER = re.compile(r"#\s*pit:\s*exempt\b(?P<reason>[^#]*)", re.IGNORECASE)

# Token kinds that can be part of a name; one of them written against a hole joins it.
_NAME_KINDS = frozenset({"word", "ident", "hole", "number"})

# How a token looks in the signature that ``looks_like_sql`` matches.
_SIGNS = {"ident": "\x01", "hole": "\x02", "string": "'", "number": "0", "param": "$"}
_N = r"(?:[\x01\x02]|[^\W\d][\w$]*)"
_QUALIFIED = rf"{_N}(?: \. {_N})*"
_SQL_SHAPE = re.compile(
    "|".join(
        [
            r"\(",
            r"(?:select|insert into|from)\b",
            r"(?:(?:natural|left|right|full|inner|cross|outer) )*join\b",
            r"\x02.*(?<!\S)(?:from|join|using)(?!\S)",
            rf"update (?:only )?{_QUALIFIED}(?: \*)?(?: (?:as )?{_N})? set\b",
            r"delete from\b",
            r"merge into\b",
            rf"copy (?:\(|{_QUALIFIED}(?: \( [^()]* \))? to\b)",
            rf"do (?:language {_N} )?'",
            rf"declare {_N} (?:(?:binary|asensitive|insensitive|no|scroll) )*"
            r"cursor (?:with(?:out)? hold )?for\b",
            r"create (?:or replace )?(?:(?:temp|temporary|unlogged|materialized|global|local|recursive) )*"
            r"(?:view|table|function|procedure|rule|trigger)\b",
            rf"with (?:recursive )?{_N}(?: \([^()]*\))? as (?:not )?(?:materialized )?\(",
            rf"table (?:only )?{_QUALIFIED}(?: \*)?"
            r"(?: (?:;|order|limit|offset|fetch|union|intersect|except)(?!\S).*)?$",
            r".*?(?<!\S)select(?!\S).*(?<!\S)from(?!\S)",
        ]
    ),
    re.DOTALL,
)

_SET_OPERATORS = frozenset({"union", "intersect", "except"})
_QUERY_STARTS = frozenset({"select", "with", "values", "table"})
_SELECT_CLAUSES = frozenset(
    {"select", "group", "having", "order", "limit", "offset", "fetch", "for", "window"}
)
_WRITE_WORDS = frozenset({"update", "delete", "insert", "merge"})
_STATEMENT_STARTS = _WRITE_WORDS | {"select", "with"}
# Words before a write word that keep it in the same statement: ``ON CONFLICT DO UPDATE``,
# ``MERGE ... THEN UPDATE``, ``FOR [NO KEY] UPDATE`` and ``CREATE RULE ... DO INSTEAD``.
_SAME_STATEMENT = frozenset({"do", "then", "for", "key", "instead", "also"})
# Words that end a WHERE or ON condition, or the FROM list, at the level they appear.
_CLAUSE_ENDS = _SELECT_CLAUSES | _WRITE_WORDS | frozenset({"returning", "into", "set", "values", "do"})
_JOIN_WORDS = frozenset({"inner", "left", "right", "full", "cross", "natural", "outer"})
_OUTER_JOINS = ("left", "right", "full")
# Words that cannot be a table alias.
_NOT_ALIAS = (
    _CLAUSE_ENDS
    | _JOIN_WORDS
    | _SET_OPERATORS
    | frozenset({"where", "join", "on", "using", "lateral", "tablesample", "from", "and", "or", "not"})
    | frozenset({"when", "else", "end", "with", "as", "only", "is", "in", "by", "loop"})
)
# Words that can follow a column named ``loop``; after any other word ``LOOP`` opens a
# PL/pgSQL loop body.
_AFTER_OPERAND = (
    _JOIN_WORDS
    | _SET_OPERATORS
    | (_SELECT_CLAUSES - {"select", "for", "fetch"})
    | frozenset({"and", "or", "is", "not", "from", "as", "in", "between", "like", "ilike", "similar"})
    | frozenset({"where", "then", "else", "when", "end", "asc", "desc", "nulls", "collate", "escape"})
    | frozenset({"isnull", "notnull", "into", "on", "using", "join", "returning"})
)
_UPPER_BOUNDS = frozenset({"<", "<="})
_LOWER_SIDE = frozenset({">", ">="})


@dataclass(frozen=True)
class Columns:
    """The two time columns of a point-in-time table."""

    event: str
    knowledge: str


@dataclass(frozen=True)
class Rules:
    """Point-in-time tables (lowercase names) and their time columns."""

    tables: Mapping[str, Columns]

    def pairs(self) -> tuple[Columns, ...]:
        """Every distinct column pair: the candidates for an interpolated table.

        Returns:
            The pairs, in first-seen order.
        """
        return tuple(dict.fromkeys(self.tables.values()))


@dataclass(frozen=True)
class Issue:
    """A problem in one SQL text, at a character offset into it."""

    offset: int
    message: str


@dataclass(frozen=True, slots=True)
class Token:
    """One lexeme. Words and quoted names are lowercased; a dollar quote keeps its body."""

    kind: str
    text: str
    start: int
    end: int
    index: int
    body: str | None = None
    body_start: int = 0


@dataclass(frozen=True, slots=True)
class Comment:
    """One ``--`` or ``/* */`` comment."""

    start: int
    end: int
    text: str


@dataclass(slots=True)
class Group:
    """A parenthesised run of tokens."""

    open: Token
    items: list[Token | Group]
    close: Token | None


Item = Token | Group


@dataclass
class _Source:
    """One entry of a FROM list."""

    table: str | None
    hole: bool
    alias: str | None
    offset: int


@dataclass
class _Block:
    """What one query block reads and how it bounds it.

    ``conditions`` holds the bounds of each ``WHERE`` or ``ON`` condition with the
    indices of the sources they filter.
    """

    sources: list[_Source] = field(default_factory=list)
    conditions: list[tuple[frozenset[int], set[tuple[str | None, str]]]] = field(default_factory=list)
    joined: bool = False

    def bounds_for(self, index: int) -> set[tuple[str | None, str]]:
        """The bounds that filter the source at ``index``.

        Args:
            index: Position in ``sources``.

        Returns:
            ``(qualifier, column)`` pairs.
        """
        found: set[tuple[str | None, str]] = set()
        for scope, bounds in self.conditions:
            if index in scope:
                found |= bounds
        return found


def lex(text: str) -> tuple[list[Token], list[Comment]]:
    r"""Split SQL text into tokens and comments.

    The rows that follow ``COPY ... FROM STDIN;`` (or psql's ``\copy ... from stdin``) in a
    script are data, not SQL: from the line break that ends the statement's line, they
    are skipped up to the end of the ``\.`` line that ends them. With no such line, or
    when a quoted string or comment runs across that line break, the text after the
    statement is read as SQL.

    Args:
        text: SQL text, possibly with interpolation holes.

    Returns:
        Tokens (comments and whitespace removed) and the comments, in text order.
    """
    tokens: list[Token] = []
    comments: list[Comment] = []
    pos = statement = 0  # ``statement``: index of the first token of the current statement
    data: tuple[int, int] | None = None  # a COPY data block ahead: (its line break, its end)
    meta = False  # inside a psql meta-command (``\copy ...``), which ends at the line break
    while (match := _LEXEME.match(text, pos)) is not None:
        kind, value, end = match.lastgroup or "other", match.group(), match.end()
        ended = meta and kind == "space" and ("\n" in value or "\r" in value)
        if ended:
            tokens.append(Token("punct", ";", pos, pos, len(tokens)))
            meta = False
        if kind == "block":
            end = _block_comment_end(text, pos)
            comments.append(Comment(pos, end, text[pos:end]))
        elif kind == "dollar":
            end = _dollar_quote(text, match, tokens)
        elif kind == "comment":
            comments.append(Comment(pos, end, value))
        elif kind != "space":
            _append(tokens, Token(_kind(kind, value), _normal(kind, value), pos, end, len(tokens)), text)
            meta = meta or (value == "\\" and text[end : end + 1].isalpha())
            ended = not meta and value == ";" and kind == "punct"
        if ended:  # a block already ahead stays: psql reads it after the COPY on its line
            data = data or _copy_data(text, tokens[statement:], pos)
            statement = len(tokens)
        if data is not None and kind == "space" and data[0] in range(pos, end):
            end, data = data[1], None
        pos = end
    return tokens, comments


def _copy_data(text: str, statement: Sequence[Token], end: int) -> tuple[int, int] | None:
    r"""The data rows after a statement that ends at ``end``, if it has them.

    That is a ``COPY ... FROM STDIN`` (psql's ``\copy`` too) followed, from the next line
    on, by rows and a line that is ``\.``.

    Returns:
        The offset of the line break before the rows and the end of the ``\.`` line;
        None if the statement has no data rows.
    """
    words = statement[1:] if _is_other(_at(statement, 0), "\\") else statement
    if not _is_word(_at(words, 0), "copy"):
        return None
    depth = 0
    stdin = False
    for previous, token in itertools.pairwise(words):
        depth += (token.kind == "open") - (token.kind == "close")
        stdin = stdin or (depth == 0 and _is_word(previous, "from") and _is_word(token, "stdin"))
    line = text.find("\n", end)  # -1 if there is none: no token holds it, so nothing is skipped
    closing = _COPY_DATA_END.search(text, line + 1) if stdin else None
    return None if closing is None else (line, closing.end())


def _kind(kind: str, value: str) -> str:
    """A quoted name with an interpolation inside is a hole."""
    return "hole" if kind == "ident" and _HOLE_INSIDE.search(value) else kind


def _append(tokens: list[Token], token: Token, text: str) -> None:
    """Add a token; a name part written against a hole joins it into one hole.

    A keyword is not a name part: in ``{columns}FROM t`` the ``FROM`` stays a keyword.
    """
    previous = tokens[-1] if tokens else None
    if (
        previous is not None
        and previous.end == token.start
        and "hole" in {previous.kind, token.kind}
        and _name_part(previous)
        and _name_part(token)
    ):
        joined = text[previous.start : token.end]
        tokens[-1] = Token("hole", joined, previous.start, token.end, previous.index)
    else:
        tokens.append(token)


def _name_part(token: Token) -> bool:
    """A token that can be part of a name written against a hole (not a keyword)."""
    return token.kind in _NAME_KINDS and not (token.kind == "word" and token.text in _NOT_ALIAS)


def _normal(kind: str, value: str) -> str:
    """Lowercase words; unquote quoted names."""
    if kind == "word":
        return value.lower()
    if kind == "ident":
        return value[1:].removesuffix('"').replace('""', '"').lower()
    return value


def _block_comment_end(text: str, start: int) -> int:
    """End offset of a (possibly nested, possibly unterminated) block comment."""
    depth = 0
    for mark in _COMMENT_MARK.finditer(text, start):
        depth += _DEPTH[mark.group()]
        if depth == 0:
            return mark.end()
    return len(text)


def _dollar_quote(text: str, tag: re.Match[str], tokens: list[Token]) -> int:
    """Append a dollar-quoted string token (with its body) and return the offset after it."""
    body, closing, _ = text[tag.end() :].partition(tag.group())
    end = tag.end() + len(body) + len(closing)
    tokens.append(Token("string", "", tag.start(), end, len(tokens), body=body, body_start=tag.end()))
    return end


def nest(tokens: Sequence[Token]) -> list[Item]:
    """Group tokens by parentheses; an unmatched ``)`` is dropped, an unclosed ``(`` ends at the end.

    Args:
        tokens: Output of :func:`lex`.

    Returns:
        Top-level items.
    """
    root: list[Item] = []
    stack: list[tuple[Token, list[Item]]] = []
    current = root
    for token in tokens:
        if token.kind == "open":
            stack.append((token, current))
            current = []
        elif token.kind == "close":
            if stack:
                opener, parent = stack.pop()
                parent.append(Group(opener, current, token))
                current = parent
        else:
            current.append(token)
    while stack:
        opener, parent = stack.pop()
        parent.append(Group(opener, current, None))
        current = parent
    return root


def looks_like_sql(text: str) -> bool:
    """Whether a string is SQL rather than prose: what the scan checks in Python code.

    After comments are removed it must start with ``SELECT``, ``(``, ``INSERT INTO``,
    ``FROM`` or a ``JOIN``; or be ``UPDATE <name> [AS alias] SET``, ``DELETE FROM``,
    ``MERGE INTO``, ``CREATE [OR REPLACE] [TEMP ...] VIEW|TABLE|FUNCTION|...``,
    ``WITH [RECURSIVE] <name> [(...)] AS (``, ``TABLE <name>``, ``COPY <name> [(...)] TO``,
    ``COPY (``, ``DO`` with a quoted or dollar-quoted body, or ``DECLARE <name> [...]
    CURSOR [WITH HOLD] FOR``; or start with an interpolation and contain ``FROM``,
    ``JOIN`` or ``USING``; or contain ``SELECT`` before ``FROM``.

    Args:
        text: A string from the source.

    Returns:
        True if it should be checked.
    """
    tokens, _ = lex(text)
    signature = " ".join(_SIGNS.get(token.kind, token.text) for token in tokens)
    return _SQL_SHAPE.match(signature) is not None


def marker_reason(comment: str) -> str | None:
    """The reason given by a ``pit: exempt`` marker at the start of an SQL comment.

    Args:
        comment: Comment text, starting with ``--`` or ``/*``.

    Returns:
        The reason, ``""`` if the marker has none, ``None`` if there is no marker.
    """
    return _reason(_SQL_MARKER.match(comment))


def pragma_reason(comment: str) -> str | None:
    """The reason given by a ``# pit: exempt`` pragma in a Python comment.

    The pragma must start a ``#`` segment of the comment, so ``# noqa: S608 # pit:
    exempt <reason>`` works and prose that mentions the words does not.

    Args:
        comment: Comment text, starting with ``#``.

    Returns:
        The reason, ``""`` if the pragma has none, ``None`` if there is no pragma.
    """
    return _reason(_PY_MARKER.search(comment))


def _reason(match: re.Match[str] | None) -> str | None:
    """The cleaned-up reason of a marker match."""
    if match is None:
        return None
    reason = match.group("reason").strip(" \t\r\n:-,.;#*/")
    return reason if any(c.isalnum() for c in reason) else ""


def check_sql(text: str, rules: Rules, *, open_end: bool = True) -> list[Issue]:
    """Every unbounded read of a point-in-time table in one SQL text.

    Args:
        text: The SQL (a folded Python string or a whole ``.sql`` file).
        rules: Tables and columns to enforce.
        open_end: A ``FROM`` or ``JOIN`` with no table after it reads a table that other
            code appends, which is treated as interpolated. False for a string that is
            only ever used inside a longer one, where that table is visible.

    Returns:
        Issues in offset order.
    """
    checker = _Checker(text, rules, base=0, open_end=open_end)
    checker.run(inherited=False)
    return sorted(checker.issues, key=lambda issue: issue.offset)


def _is_word(item: Item | None, *words: str) -> TypeGuard[Token]:
    """A word token, optionally one of ``words``."""
    return isinstance(item, Token) and item.kind == "word" and (not words or item.text in words)


def _is_punct(item: Item | None, text: str) -> TypeGuard[Token]:
    """The punctuation token ``text``."""
    return isinstance(item, Token) and item.kind == "punct" and item.text == text


def _is_other(item: Item | None, text: str) -> TypeGuard[Token]:
    """A character the lexer does not otherwise know, such as ``$`` or a backslash."""
    return isinstance(item, Token) and item.kind == "other" and item.text == text


def _is_op(item: Item | None, texts: frozenset[str] | None) -> TypeGuard[Token]:
    """An operator token, one of ``texts`` (any operator for None)."""
    return isinstance(item, Token) and item.kind == "op" and (texts is None or item.text in texts)


def _is_name(item: Item | None) -> TypeGuard[Token]:
    """A word that can name something, a quoted name, or an interpolation hole."""
    if not isinstance(item, Token):
        return False
    return item.kind in {"ident", "hole"} or (item.kind == "word" and item.text not in _NOT_ALIAS)


def _is_query(group: Group) -> bool:
    """A parenthesised subquery (as opposed to a function call, a list or a condition)."""
    return _is_word(_at(group.items, 0), *_QUERY_STARTS)


def _is_statement(group: Group) -> bool:
    """A parenthesised subquery or data-modifying statement (``WITH x AS (INSERT ...)``)."""
    return _is_query(group) or _is_word(_at(group.items, 0), *_WRITE_WORDS)


def _at(items: Sequence[Item], index: int) -> Item | None:
    """``items[index]``, or None past the end."""
    return items[index] if index < len(items) else None


def _offset(item: Item) -> int:
    """Character offset where an item starts."""
    return item.start if isinstance(item, Token) else item.open.start


def _span(item: Item) -> tuple[int, int]:
    """First and last token index of an item."""
    if isinstance(item, Token):
        return item.index, item.index
    last = item.close.index if item.close else (_span(item.items[-1])[1] if item.items else item.open.index)
    return item.open.index, last


def _nested(items: Sequence[Item]) -> Iterator[Group | Token]:
    """Subqueries, data-modifying statements and dollar-quoted bodies inside ``items``.

    Deeper ones (inside those) are not counted.
    """
    for item in items:
        if isinstance(item, Group):
            if _is_statement(item):
                yield item
            else:
                yield from _nested(item.items)
        elif item.body is not None:
            yield item


def _units(items: Sequence[Item]) -> list[list[Item]]:
    """Split one level into statements and query blocks.

    The split points are ``;``, ``UNION``/``INTERSECT``/``EXCEPT`` (with ``ALL`` or
    ``DISTINCT``), a statement that starts without a ``;`` before it (see
    :func:`_starts_statement`) and the end of a PL/pgSQL loop header (``... LOOP``).
    """
    units: list[list[Item]] = []
    current: list[Item] = []
    seen: set[str] = set()
    after_set_operator = False
    for position, item in enumerate(items):
        if after_set_operator and _is_word(item, "all", "distinct"):
            after_set_operator = False
            continue
        after_set_operator = _is_word(item, *_SET_OPERATORS)
        previous = items[position - 1] if position else None
        starts = _starts_statement(item, previous, seen)
        if after_set_operator or _is_punct(item, ";") or starts:
            units.append(current)
            current, seen = [], set()
            if not starts:
                continue
        current.append(item)
        if _is_word(item):
            seen.add(item.text)
        if _ends_loop_header(item, previous, _at(items, position + 1)):
            units.append(current)
            current, seen = [], set()
    units.append(current)
    return [unit for unit in units if unit]


def _starts_statement(item: Item, previous: Item | None, seen: set[str]) -> bool:
    """Whether ``item`` starts a new statement although no ``;`` came before it.

    That is a ``SELECT`` after a ``SELECT`` or ``WHERE`` of the same level, and a write
    word after a ``FROM`` list or a ``WHERE`` unless it continues the statement
    (``DO UPDATE``, ``THEN DELETE``, ``FOR UPDATE``): files of named queries
    without semicolons, and PL/pgSQL bodies.
    """
    if _is_word(item, "select"):
        return bool(seen & {"select", "where"})
    return (
        _is_word(item, *_WRITE_WORDS)
        and bool(seen & {"from", "join", "using", "where"})
        and not _is_word(previous, *_SAME_STATEMENT)
    )


def _ends_loop_header(item: Item, previous: Item | None, following: Item | None) -> bool:
    """Whether ``item`` is the ``LOOP`` that ends ``FOR ... IN <query> LOOP`` or ``WHILE ... LOOP``.

    A column named ``loop`` is told apart by what is around it: a qualifier or an
    operator before it, or an operator, punctuation or an expression word after it.
    """
    if not _is_word(item, "loop") or _is_punct(previous, ".") or _is_op(previous, None):
        return False
    return following is None or (_is_word(following) and following.text not in _AFTER_OPERAND)


class _Checker:
    """Checks one SQL text; dollar-quoted bodies get a checker of their own."""

    def __init__(self, text: str, rules: Rules, *, base: int, open_end: bool = True) -> None:
        self.rules = rules
        self.base = base
        self.open_end = open_end
        self.issues: list[Issue] = []
        self.tokens, comments = lex(text)
        self.starts = [token.start for token in self.tokens]
        marked: set[int] = set()
        for comment in comments:
            reason = marker_reason(comment.text)
            if reason is None:
                continue
            owner = self._owner(text, comment)
            if not reason:
                self.issues.append(Issue(base + comment.start, "pit: exempt needs a reason"))
            elif owner is None:
                self.issues.append(Issue(base + comment.start, "pit: exempt applies to no statement"))
            else:
                marked.add(owner)
        self.marked = sorted(marked)

    def _owner(self, text: str, comment: Comment) -> int | None:
        """Index of the token a marker attaches to, or None if there is none."""
        after = bisect.bisect_left(self.starts, comment.end)
        trailing = after > 0 and "\n" not in text[self.tokens[after - 1].end : comment.start]
        order = range(after - 1, -1, -1) if trailing else range(after, len(self.tokens))
        return next((index for index in order if not self._passed_over(index)), None)

    def _passed_over(self, index: int) -> bool:
        """Whether a marker skips this token: a parenthesis, ``;`` or a set operator."""
        token = self.tokens[index]
        previous = self.tokens[index - 1] if index else None
        return (
            token.kind in {"open", "close"}
            or _is_punct(token, ";")
            or _is_word(token, *_SET_OPERATORS)
            or (_is_word(token, "all", "distinct") and _is_word(previous, *_SET_OPERATORS))
        )

    def run(self, *, inherited: bool) -> None:
        """Check every statement.

        Args:
            inherited: The text is the body of an exempt statement.
        """
        self._level(nest(self.tokens), inherited=inherited)

    def _level(self, items: Sequence[Item], *, inherited: bool) -> None:
        """Check each statement or branch of one nesting level."""
        for unit in _units(items):
            self._unit(unit, inherited=inherited)

    def _unit(self, unit: Sequence[Item], *, inherited: bool) -> None:
        """Check one statement or branch, then its subqueries and dollar-quoted bodies."""
        nested = list(_nested(unit))
        exempt = inherited or self._marked(unit, nested)
        if not exempt:
            self._check_block(_walk_block(unit, open_end=self.open_end))
        for child in nested:
            if isinstance(child, Group):
                self._level(child.items, inherited=exempt)
            else:
                body = _Checker(child.body or "", self.rules, base=self.base + child.body_start)
                body.run(inherited=exempt)
                self.issues.extend(body.issues)

    def _marked(self, unit: Sequence[Item], nested: Sequence[Group | Token]) -> bool:
        """Whether a marker attaches to this unit's own tokens (not to a subquery's)."""
        low, high = _span(unit[0])[0], _span(unit[-1])[1]
        inner: set[int] = set()
        for child in nested:
            if isinstance(child, Group):
                first, last = _span(child)
                inner.update(range(first, last + 1))
        lower, upper = bisect.bisect_left(self.marked, low), bisect.bisect_right(self.marked, high)
        return any(index not in inner for index in self.marked[lower:upper])

    def _check_block(self, block: _Block) -> None:
        """Record an issue for each point-in-time source the block does not bound."""
        single = len(block.sources) == 1 and not block.joined
        for index, source in enumerate(block.sources):
            pairs = self.rules.pairs() if source.hole else self._columns(source.table)
            missing = _missing(source, pairs, block.bounds_for(index), single=single)
            if missing:
                self.issues.append(Issue(self.base + source.offset, _message(source, missing)))

    def _columns(self, table: str | None) -> tuple[Columns, ...]:
        """The column pair of a configured table; empty for any other table."""
        columns = self.rules.tables.get(table or "")
        return () if columns is None else (columns,)


def _missing(
    source: _Source, pairs: Sequence[Columns], bounds: set[tuple[str | None, str]], *, single: bool
) -> tuple[str, ...]:
    """The columns of the closest candidate pair that the block does not bound (empty if one is met)."""
    qualifier = source.alias or (None if source.hole else source.table)
    options = [
        tuple(
            column
            for column in (pair.event, pair.knowledge)
            if (qualifier, column) not in bounds and not (single and (None, column) in bounds)
        )
        for pair in pairs
    ]
    return min(options, key=len, default=())


def _message(source: _Source, missing: Sequence[str]) -> str:
    """``reads <table> [as <alias>] without <bounds>``."""
    what = "an interpolated table" if source.hole else source.table
    prefix = f"{source.alias}." if source.alias else ""
    alias = f" as {source.alias}" if source.alias else ""
    bounds = " and ".join(f"{prefix}{column} <= asof" for column in missing)
    return f"reads {what}{alias} without {bounds}"


def _walk_block(items: Sequence[Item], *, open_end: bool) -> _Block:
    """Sources and mandatory bounds of one query block."""
    block = _Block()
    _BlockWalker(items, block, in_from=False, open_end=open_end).run()
    return block


def _join_kind(words: Sequence[str]) -> str:
    """``left``, ``right`` or ``full`` for an outer join; ``inner`` otherwise."""
    return next((word for word in _OUTER_JOINS if word in words), "inner")


class _BlockWalker:
    """One left-to-right pass over a query block's items at a single level."""

    def __init__(self, items: Sequence[Item], block: _Block, *, in_from: bool, open_end: bool) -> None:
        self.items = items
        self.block = block
        self.open_end = open_end
        self.position = 0
        self.clause = "from" if in_from else ""
        self.expect_source = in_from
        self.write_target = False
        self.writer = False
        self.region: list[Item] = []
        self.scope: frozenset[int] = frozenset()
        # Sources from ``first`` on belong to the current FROM entry (the run of joins
        # since the last comma); sources from ``right`` on were added by its last JOIN.
        # Sources before ``sealed`` belong to a part of the statement that a later WHERE
        # does not filter (before a write word, or a COPY).
        self.first = self.right = self.sealed = len(block.sources)
        self.join = ""
        self.join_words: list[str] = []

    def run(self) -> None:
        """Walk the items, collecting sources and conditions into the block.

        ``CREATE STATISTICS ... FROM name`` names the table it describes; it reads no rows.
        """
        if _is_word(_at(self.items, 0), "create") and _is_word(_at(self.items, 1), "statistics"):
            return
        if _is_word(_at(self.items, 0), "table"):
            self.position, self.expect_source = 1, True
        elif _is_word(_at(self.items, 0), "copy"):
            self._copy(1)
        elif _is_other(_at(self.items, 0), "\\") and _is_word(_at(self.items, 1), "copy"):  # psql \copy
            self._copy(2)
        while (item := _at(self.items, self.position)) is not None:
            if self.expect_source and self._source(item):
                continue
            self.expect_source = False
            self._step(item)
            self.position += 1
        if self.expect_source and self.open_end and _is_word(_at(self.items, 0), *_STATEMENT_STARTS):
            self._record(_offset(self.items[-1]), None)  # ``SELECT ... FROM`` + a table appended elsewhere
        self._flush()

    def _peek(self, offset: int = 0) -> Item | None:
        """The item ``offset`` places ahead, or None past the end."""
        return _at(self.items, self.position + offset)

    def _flush(self) -> None:
        """Close the current WHERE or ON condition and keep its bounds."""
        if self.region:
            self.block.conditions.append((self.scope, _bounds(self.region)))
            self.region = []

    def _entry(self) -> None:
        """Start a FROM entry (after FROM, a comma or USING)."""
        self._flush()
        self.first = self.right = len(self.block.sources)
        self.join = ""
        self.clause, self.expect_source = "from", True

    def _step(self, item: Item) -> None:
        """Handle one item outside a FROM entry."""
        pending, self.join_words = self.join_words, []
        if _is_punct(item, ",") and self.clause in {"from", "on"}:
            self._entry()
        elif _is_word(item):
            self._word(item.text, pending)
        elif self.clause in {"where", "on"}:
            self.region.append(item)

    def _word(self, word: str, pending: Sequence[str]) -> None:
        """Move between clauses on keywords; other words in a condition are kept."""
        if word == "from" and not self._distinct_from():
            previous = _at(self.items, self.position - 1) if self.position else None
            self._entry()
            self.write_target = _is_word(previous, "delete")
        elif word == "join":
            self._flush()
            self.block.joined = True
            self.join = _join_kind(pending)
            self.right = len(self.block.sources)
            self.clause, self.expect_source = "from", True
        elif word == "where":
            self._flush()
            self.clause, self.scope = "where", frozenset(range(self.sealed, len(self.block.sources)))
        elif (word == "using" and self.writer) or (word == "table" and self._reads_table()):
            self._entry()
        elif word == "on" and self.clause == "from":
            self.clause, self.scope = "on", self._on_scope()
        elif word in _JOIN_WORDS and self.clause != "where":
            # Kept until the JOIN they qualify; any other item drops them. An ON
            # condition before them is closed by that JOIN.
            self.join_words = [*pending, word]
        elif word in _CLAUSE_ENDS or word == "on":
            self._end_clause(word)
        elif self.clause in {"where", "on"}:
            self.region.append(self.items[self.position])

    def _end_clause(self, word: str) -> None:
        """Close the clause at a keyword that ends it (``ON`` outside a FROM list included)."""
        self._flush()
        self.writer = self.writer or word in {"delete", "merge"}
        if word in _WRITE_WORDS:  # a WHERE after it filters what it writes, not what came before
            self.sealed = len(self.block.sources)
        self.clause = ""

    def _reads_table(self) -> bool:
        """Whether this ``TABLE`` starts a query.

        That is after ``AS``, ``)``, an ``INSERT INTO`` target, the ``FOR`` of a cursor
        (``DECLARE c CURSOR FOR``, PL/pgSQL ``OPEN c FOR``), the ``IN`` of a PL/pgSQL
        ``FOR`` loop or PL/pgSQL ``RETURN QUERY``; not in ``CREATE TABLE``, ``ALTER TABLE``,
        ``SELECT ... INTO TEMP TABLE``, ``CREATE PUBLICATION ... FOR TABLE`` and the like.
        A ``TABLE`` that starts the block is handled by :meth:`run`.
        """
        before = self.items[self.position - 1 :: -1]  # nearest first
        previous = before[0]
        if _is_word(previous, "as", "in", "query") or isinstance(previous, Group):
            return True
        if _is_word(previous, "for"):
            return not any(_is_word(item, "publication") for item in before)
        end = 0  # the qualified name before TABLE ends at ``before[end]``
        while _is_punct(_at(before, end + 1), ".") and _is_name(_at(before, end + 2)):
            end += 2
        target = _is_name(previous) and not _is_word(previous, "temp", "temporary", "unlogged")
        return target and _is_word(_at(before, end + 1), "into")

    def _copy(self, start: int) -> None:
        """``COPY name [(columns)] TO ...`` reads the table; ``COPY name FROM ...`` loads it."""
        end = start
        while _is_name(_at(self.items, end)) and _is_punct(_at(self.items, end + 1), "."):
            end += 2
        name = _at(self.items, end)
        after = end + 2 if isinstance(_at(self.items, end + 1), Group) else end + 1
        if _is_name(name) and _is_word(_at(self.items, after), "to"):
            self._record(_offset(self.items[start]), name)
            self.sealed = len(self.block.sources)
            self.position = after

    def _distinct_from(self) -> bool:
        """Whether the current ``FROM`` is part of ``IS [NOT] DISTINCT FROM``."""
        before = self.items[: self.position][-2:]
        return _is_word(_at(before, 1), "distinct") and _is_word(_at(before, 0), "is", "not")

    def _on_scope(self) -> frozenset[int]:
        """The sources an ON condition filters, by the kind of the join it belongs to."""
        now = len(self.block.sources)
        scopes = {
            "inner": range(self.first, now),
            "left": range(self.right, now),
            "right": range(self.first, self.right),
        }
        return frozenset(scopes.get(self.join, ()))

    def _source(self, item: Item) -> bool:
        """Consume one FROM-list entry starting at ``item``; False if it is not one."""
        if _is_word(item, "only", "lateral"):
            self.position += 1
            return True
        if isinstance(item, Group):
            if _is_query(item):  # a derived table: its own block is checked on its own
                self.block.sources.append(_Source(None, hole=False, alias=None, offset=item.open.start))
            else:  # a parenthesised join: its entries belong to this block
                _BlockWalker(item.items, self.block, in_from=True, open_end=self.open_end).run()
            self.position += 1
        elif _is_name(item):
            self._named_source(item)
        elif self._is_variable(item):  # psql ``:name`` or ``string.Template`` ``$name``
            self.position += 2
            self._record(_offset(item), None)
        else:
            return False
        self.expect_source = False
        self._alias()
        return True

    def _is_variable(self, item: Item) -> bool:
        """``:name``, ``:"name"``, ``:'name'`` or ``$name`` where a table name belongs."""
        following = self._peek(1)
        sigil = _is_punct(item, ":") or _is_other(item, "$")
        return sigil and isinstance(following, Token) and following.kind in {"word", "ident", "string"}

    def _named_source(self, first: Token) -> None:
        """Consume ``[schema.]name[ *]`` or a function call, and record the source."""
        last = first
        self.position += 1
        while _is_punct(self._peek(), ".") and _is_name(part := self._peek(1)):
            last = part
            self.position += 2
        if isinstance(self._peek(), Group):  # a set-returning function, not a table
            self.position += 1
            self.block.sources.append(_Source(None, hole=False, alias=None, offset=first.start))
            return
        if _is_op(self._peek(), frozenset({"*"})):  # ``name *``: the table and its descendants
            self.position += 1
        self._record(first.start, last)

    def _record(self, offset: int, name: Token | None) -> None:
        """Record a source named by ``name``; an interpolation or no name at all is a hole.

        The target of ``DELETE FROM`` is recorded as a source that reads nothing.
        """
        is_read = not self.write_target
        self.write_target = False
        if name is not None and name.kind != "hole":
            table = name.text if is_read else None
            self.block.sources.append(_Source(table, hole=False, alias=None, offset=offset))
        else:
            self.block.sources.append(_Source(None, hole=is_read, alias=None, offset=offset))

    def _alias(self) -> None:
        """Consume ``[AS] alias[(columns)]`` after a source."""
        if _is_word(self._peek(), "as"):
            self.position += 1
        alias = self._peek()
        if _is_name(alias) and alias.kind != "hole" and self.block.sources:
            self.block.sources[-1].alias = alias.text
            self.position += 1
            if isinstance(self._peek(), Group):  # column aliases
                self.position += 1


def _top_words(items: Sequence[Item]) -> Iterator[tuple[int, str]]:
    """``(index, word)`` for words outside ``CASE ... END``."""
    depth = 0
    for index, item in enumerate(items):
        if not _is_word(item):
            continue
        if item.text == "case":
            depth += 1
        elif item.text == "end" and depth:
            depth -= 1
        elif depth == 0:
            yield index, item.text


def _conjuncts(items: Sequence[Item]) -> list[list[Item]]:
    """Split a condition on top-level ``AND`` (not the one inside ``BETWEEN x AND y``)."""
    cuts: list[int] = []
    in_between = False
    for index, word in _top_words(items):
        if word == "between":
            in_between = True
        elif word == "and":
            if in_between:
                in_between = False
            else:
                cuts.append(index)
    parts: list[list[Item]] = []
    start = 0
    for cut in [*cuts, len(items)]:
        parts.append(list(items[start:cut]))
        start = cut + 1
    return [part for part in parts if part]


def _bounds(items: Sequence[Item]) -> set[tuple[str | None, str]]:
    """``(qualifier, column)`` of every upper bound that is a mandatory conjunct of a condition."""
    if any(word == "or" for _, word in _top_words(items)):
        return set()
    found: set[tuple[str | None, str]] = set()
    for conjunct in _conjuncts(items):
        if len(conjunct) == 1 and isinstance(conjunct[0], Group) and not _is_query(conjunct[0]):
            found |= _bounds(conjunct[0].items)
        elif (bound := _bound(conjunct)) is not None:
            found.add(bound)
    return found


def _bound(items: Sequence[Item]) -> tuple[str | None, str] | None:
    """The column a single conjunct bounds from above, if it is one of the accepted shapes.

    A conjunct with ``NOT`` or ``IS`` outside parentheses (``NOT x >= col``, ``col <= x
    IS NOT TRUE``) is not a bound.
    """
    if any(word in {"not", "is"} for _, word in _top_words(items)):
        return None
    length = _ref_length(items)
    after = _at(items, length)
    if length and (_is_op(after, _UPPER_BOUNDS) or _is_word(after, "between")):
        return _column_ref(items[:length])
    for length in (5, 3, 1):  # schema.table.column, table.column, column
        head, tail = items[:-length], items[-length:]
        if head and _is_op(head[-1], _LOWER_SIDE) and (reference := _column_ref(tail)) is not None:
            return reference
    return None


def _ref_length(items: Sequence[Item]) -> int:
    """Length of the ``name(.name)*`` run at the start of ``items``."""
    length = 1 if _is_ref_part(_at(items, 0)) else 0
    while length and _is_punct(_at(items, length), ".") and _is_ref_part(_at(items, length + 1)):
        length += 2
    return length


def _is_ref_part(item: Item | None) -> TypeGuard[Token]:
    """A part of a column reference: a word, a quoted name or a hole."""
    return isinstance(item, Token) and item.kind in {"word", "ident", "hole"}


def _column_ref(items: Sequence[Item]) -> tuple[str | None, str] | None:
    """``(qualifier, column)`` if ``items`` is exactly ``[qualifier.]column`` (schema allowed).

    An interpolated qualifier is returned as its hole text, which matches no source.
    """
    names = [name for name in items[0::2] if _is_ref_part(name)]
    if len(names) * 2 - 1 != len(items) or not all(_is_punct(dot, ".") for dot in items[1::2]):
        return None
    return (names[-2].text if len(names) > 1 else None), names[-1].text
