"""PII and secret scrubbing for every outbound prompt.

Best effort: each match becomes a typed placeholder such as ``[redacted:email]``.

============  ====================================================================
kind          covered shapes
============  ====================================================================
api_key       value after a secret-named key (``api_key=``, ``"token": "..."``,
              ``DB_PASSWORD``, ``accessToken``, ``**Password:**``)
auth_header   credentials after ``Authorization:``, or ``Bearer`` and a token
jwt           three base64url segments, the first two starting ``eyJ``
secret_token  ``sk-``, ``sk_live_``, ``ghp_``, ``github_pat_``, ``xoxb-``, ``glpat-``,
              ``hf_``, ``whsec_`` and similar prefixes
aws_key       ``AKIA``/``ASIA`` + 16 upper-case alphanumerics
private_key   a PEM private-key block, BEGIN line to END line
email         local part (up to 64 chars) and domain, any script, ``@`` or ``%40``
ssn           ``123-45-6789`` or ``123 45 6789``, invalid ranges excluded
card          13-19 Luhn-valid digits with a card prefix, grouped or not
ipv4          dotted quad with octets 0-255, not after ``v`` or ``version``
phone         US formats, and international numbers with a country code
============  ====================================================================

Not covered: names, addresses, bank numbers, bare 9-digit SSNs, secrets in prose.
"""

from __future__ import annotations

import functools
import operator
import re
import sys
import unicodedata
from array import array
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import accumulate
from typing import cast

MAX_SCRUB_CHARS = 1 << 20
MAX_DEPTH = 32
# Max scans of one string; the last must find nothing new (illustrative).
MAX_SCRUB_PASSES = 4


def _placeholder(kind: str) -> str:
    return f"[redacted:{kind}]"


def luhn_valid(digits: str) -> bool:
    """Return whether a digit string passes the Luhn checksum.

    Args:
        digits: Digits only.

    Returns:
        ``True`` for a Luhn-valid number.
    """
    if not digits.isdigit():
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


# --------------------------------------------------------------------------- shadow copy

# Longest NFKC fold kept (``fi`` for U+FB01).
_MAX_FOLD = 2
# Code point -> its shadow text, where they differ; filled lazily.
_FOLDS: dict[int, str] = {}
_FOLD_KNOWN = bytearray(sys.maxunicode + 1)


def _fold(char: str) -> str:
    """What one code point becomes in the shadow copy."""
    category = unicodedata.category(char)
    if category == "Cf":
        return ""
    if category == "Zs":
        return " "
    folded = unicodedata.normalize("NFKC", char)
    return folded if len(folded) <= _MAX_FOLD and folded.isascii() else char


def _learn_folds(chars: Iterable[str]) -> None:
    for char in chars:
        point = ord(char)
        if not _FOLD_KNOWN[point]:
            folded = _fold(char)
            if folded != char:
                _FOLDS[point] = folded
            _FOLD_KNOWN[point] = 1


@dataclass(frozen=True)
class _Shadow:
    """The text rules are matched on, and the way back to the original.

    The arrays hold shadow start, origin and fold length of each fold not one char long.
    """

    text: str
    starts: array[int]
    origins: array[int]
    lengths: array[int]
    # Shadow this one was unescaped from; positions map back through it.
    base: _Shadow | None = None

    def origin(self, index: int) -> int:
        """The original position of the code point that produced shadow position ``index``."""
        entry = bisect_right(self.starts, index) - 1
        if entry < 0:
            position = index
        else:
            start, origin, length = self.starts[entry], self.origins[entry], self.lengths[entry]
            position = origin if index < start + length else origin + 1 + index - start - length
        return position if self.base is None else self.base.origin(position)

    def original_span(self, start: int, end: int) -> tuple[int, int]:
        """The original span that produced the shadow span ``[start, end)``."""
        return self.origin(start), self.origin(end - 1) + 1


def _shadow(text: str, folds: dict[str, str]) -> _Shadow:
    """Build one shadow copy of ``text``, each code point in ``folds`` replaced by its fold."""
    starts, origins, lengths = array("q"), array("q"), array("q")
    uneven = {char: len(fold) for char, fold in folds.items() if len(fold) != 1}
    if uneven:
        pattern = re.compile("[" + "".join(re.escape(char) for char in uneven) + "]")
        origins.extend(map(re.Match.start, pattern.finditer(text)))
        lengths.extend(map(uneven.__getitem__, map(text.__getitem__, origins)))
        starts.extend(map(operator.add, origins, accumulate(map((-1).__add__, lengths), initial=0)))
    table = {ord(char): fold for char, fold in folds.items()}
    return _Shadow(text.translate(table) if table else text, starts, origins, lengths)


# Escapable after a backslash: punctuation, n, r, t, or the u of \uXXXX.
_ESCAPED = r"[!-/:-@\[-`{-~nrt]|u(?=[0-9A-Fa-f]{4})"
_ESCAPE_RE = re.compile(rf"\\({_ESCAPED})")
# Backslash run before a non-backslash escape: all levels at once.
_ESCAPE_RUN_RE = re.compile(rf"(?<!\\)\\++((?!\\)(?:{_ESCAPED}))")
_ESCAPED_BREAKS = {"n": "\n", "r": "\r", "t": "\t"}
# Stands in for a backslash that ends a value one level down.
_LITERAL_BACKSLASH = "\x7f"
# Escape levels read one at a time (illustrative bound).
_ESCAPE_LEVELS = 3


def _unescape(match: re.Match[str]) -> str:
    char = match[1]
    return _ESCAPED_BREAKS.get(char, char)


def _flatten_escapes(shadow: _Shadow) -> _Shadow | None:
    """``shadow`` with every run of backslashes before an escaped character dropped."""
    # Per run: where its escaped char lands, and its last backslash.
    starts, origins = array("q"), array("q")
    dropped = 0

    def flatten(run: re.Match[str]) -> str:
        nonlocal dropped
        starts.append(run.start() - dropped)
        origins.append(run.end() - 2)
        dropped += run.end() - run.start() - 1
        return _unescape(run)

    text = _ESCAPE_RUN_RE.sub(flatten, shadow.text)
    if not origins:
        return None
    lengths = array("q", bytes(origins.itemsize * len(origins)))
    return _Shadow(text, starts, origins, lengths, base=shadow)


def _read_escapes(shadow: _Shadow) -> _Shadow | None:
    """``shadow`` read as escaped text one level down, or ``None`` when it holds no escape.

    An escaped backslash before an unescaped quote becomes :data:`_LITERAL_BACKSLASH`.
    """
    text = shadow.text
    drops = array("q")

    def read(match: re.Match[str]) -> str:
        drops.append(match.start())
        char = match[1]
        if char == "\\" and text.startswith('"', match.end()):
            return _LITERAL_BACKSLASH
        return _ESCAPED_BREAKS.get(char, char)

    read_text = _ESCAPE_RE.sub(read, text)
    if not drops:
        return None
    starts = array("q", map(operator.sub, drops, range(len(drops))))
    lengths = array("q", bytes(drops.itemsize * len(drops)))
    return _Shadow(read_text, starts, drops, lengths, base=shadow)


def _shadows(text: str) -> tuple[_Shadow, ...]:
    """The shadow copies of ``text`` that the rules are matched on.

    Format chars dropped, then as spaces; then escapes flattened and read level by level.
    """
    folds: dict[str, str] = {}
    if not text.isascii():  # ASCII folds to itself
        chars = set(text)
        _learn_folds(chars)
        folds = {char: _FOLDS[ord(char)] for char in chars if ord(char) in _FOLDS}
    shadows = [_shadow(text, folds)]
    if "" in folds.values():
        shadows.append(_shadow(text, {char: fold or " " for char, fold in folds.items()}))
    if "\\" not in shadows[0].text:
        return tuple(shadows)
    flat = _flatten_escapes(shadows[0])
    if flat is None:
        return tuple(shadows)
    shadows.append(flat)
    level: _Shadow | None = shadows[0]
    for _ in range(_ESCAPE_LEVELS):
        level = _read_escapes(level) if level is not None and "\\" in level.text else None
        if level is None:
            break
        if level.text != flat.text:
            shadows.append(level)
    return tuple(shadows)


# --------------------------------------------------------------------------- rules

_NOT_A_PLACEHOLDER = r"(?!\[redacted:)"
_KEY_NAME_ENDINGS = (
    r"(?:api[ _-]?key|(?:access|secret|private|signing|encryption)[ _-]?key"
    r"|secret|token|password|passwd|passphrase)"
)
# Word boundary before the key name: DB_PASSWORD, accessToken, JWTSecret.
_KEY_NAME_START = r"(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z0-9])(?=[A-Z]))|(?-i:(?<=[A-Z])(?=[A-Z][a-z])))"
# Optional closing quote or markdown emphasis, then the separator.
_KEY_SEPARATOR = r"(?:[\"'`]|[*_]{1,2})?\s*(?:=>|:=|[:=])(?:[*_]{1,2}(?=\s))?[ \t]*"
_NOT_A_LITERAL = r"(?!(?:none|null|nil|true|false|undefined|enabled|disabled)(?:[\s\"',;{})\]]|$))"
# The value may sit alone on the next indented line (YAML block).
_BLOCK_INDICATOR = r"(?:[|>][1-9+-]{0,2}[ \t]*(?=\r?\n))?"
_NEXT_LINE = r"(?P<next_line>\r?\n[ \t]+(?![A-Za-z_][\w.-]*[ \t]*[:=]))?"
_WHOLE_LINE = r"(?(next_line)(?=[ \t]*(?:\r?\n|$)))"
# String literal prefix: b, r, u, f or C# @.
_LITERAL_START = r"(?:[bBrRuUfF]{1,2}|@)?"
_DOUBLE_QUOTED = r"(?:[^\"\\\n]|\\.)+"
_SINGLE_QUOTED = r"(?:[^'\\\n]|\\.)+"
# Call arguments; an escaped line break ends the line like a real one.
_CALL_STRING = r"\"(?:[^\"\\\r\n]|\\[^\r\n])*+\"|'(?:[^'\\\r\n]|\\[^\r\n])*+'"
_CALL_ARGUMENT = rf"(?:{_CALL_STRING}|\\(?-i:[^nr\r\n])|[^()\\\r\n])"
_REST_OF_LINE = r"(?:[^\\\r\n]|\\(?-i:[^nr\r\n]))*+"
# A call runs to its closing paren (3 nested levels), else to end of line.
_CALL = (
    rf"\((?:{_CALL_ARGUMENT}|\((?:{_CALL_ARGUMENT}|\((?:{_CALL_ARGUMENT})*+\))*+\))*+"
    rf"(?:\)|{_REST_OF_LINE})"
)
# Unquoted value up to a space, quote, comma, semicolon or brace; or a call.
_BARE_VALUE = rf"(?=[^\s\"',;{{}}]{{4}})[^\s\"',;{{}}(]*+(?:{_CALL})?"
# Type before "=" (apiKey: string = "..."), redacted with the value.
_TYPE_NAME = r"(?:&(?:'[A-Za-z_]\w*[ \t]+)?(?:mut[ \t]+)?)?[A-Za-z_][\w.:]*+"
_TYPE_SUFFIX = r"(?:<[\w.:&'|,?*<>\[\] \t]{1,60}>|\[[\w.:&'|,?*<>\[\] \t]{0,60}\]|[?*])*+"
_TYPE = rf"{_TYPE_NAME}{_TYPE_SUFFIX}(?:[ \t]*[|&][ \t]*{_TYPE_NAME}{_TYPE_SUFFIX}){{0,4}}"
# A value starting with a PEM BEGIN line is left to the private_key rule.
_PEM_LABEL = r"(?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?"
_NOT_A_KEY_BLOCK = rf"(?!{_LITERAL_START}(?:\"{{1,3}}|'{{1,3}})?(?-i:-----BEGIN {_PEM_LABEL}-----))"
_TYPED_VALUE = (
    rf"{_TYPE}[ \t]*=(?![=>])[ \t]*"
    rf"(?:{_LITERAL_START}\"{_NOT_A_PLACEHOLDER}{_DOUBLE_QUOTED}\""
    rf"|{_LITERAL_START}'{_NOT_A_PLACEHOLDER}{_SINGLE_QUOTED}'"
    rf"|{_NOT_A_PLACEHOLDER}{_NOT_A_LITERAL}{_BARE_VALUE})"
)
_API_KEY_RE = re.compile(
    rf"(?i){_KEY_NAME_START}{_KEY_NAME_ENDINGS}{_KEY_SEPARATOR}{_BLOCK_INDICATOR}{_NEXT_LINE}"
    rf"{_NOT_A_KEY_BLOCK}(?:{_NOT_A_PLACEHOLDER}{_NOT_A_LITERAL}(?P<typed>{_TYPED_VALUE})"
    rf"|{_LITERAL_START}(?:\"\"(?=\"))?\"{_NOT_A_PLACEHOLDER}(?P<double>{_DOUBLE_QUOTED})\""
    rf"|{_LITERAL_START}(?:''(?='))?'{_NOT_A_PLACEHOLDER}(?P<single>{_SINGLE_QUOTED})'"
    rf"|{_LITERAL_START}[\"']{_NOT_A_PLACEHOLDER}(?P<unclosed>[^\s\"',;{{}}]{{4,}})"
    rf"|{_NOT_A_PLACEHOLDER}{_NOT_A_LITERAL}(?P<bare>{_BARE_VALUE})){_WHOLE_LINE}"
)
# Known scheme: any credential. No scheme: token-like values only.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])authorization[\"']?[ \t]*[:=][ \t]*[\"']?"
    rf"(?:(?:bearer|basic|token|digest|negotiate|apikey|dpop)[ \t]+{_NOT_A_PLACEHOLDER}"
    r"(?P<value>[^\s\"',;]{4,})"
    r"|(?P<bare>(?=[A-Za-z0-9._~+/-]*\d)[A-Za-z0-9._~+/-]{12,}+=*+(?!\()))"
)
_BEARER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])bearer[ \t]+(?P<value>(?=[A-Za-z0-9._~+/-]*\d)[A-Za-z0-9._~+/-]{16,}+=*+)"
)
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_=-]*")
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}"
    r"|[sr]k_(?:live|test|prod)_[A-Za-z0-9]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abposr]-(?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]{10,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|whsec_[A-Za-z0-9+/=]{20,}"
    r")"
)
_AWS_KEY_RE = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")
# PEM block: BEGIN to END if a key body lies between, else over the body.
_PEM_BEGIN_RE = re.compile(rf"-----BEGIN {_PEM_LABEL}-----")
_PEM_END_RE = re.compile(rf"-----END {_PEM_LABEL}-----")
_PEM_BODY_RE = re.compile(
    r"(?:\s++|\\[rn]|[A-Za-z][A-Za-z0-9-]*+:(?:[^\r\n\\]++|\\(?![rn]))*+|[A-Za-z0-9+/=]++)*+"
    rf"(?:-----END {_PEM_LABEL}-----)?"
)
# Fits an RSA-4096 key escaped twice (illustrative).
_PEM_REACH = 16 * 1024
# Split on any line break; a key body line holds a 16-char base64 run.
_PEM_LINE_BREAK_RE = re.compile(r"\r\n?|\n|\\+[rn]|<br\s*/?>", re.IGNORECASE)
_PEM_TEXT_RE = re.compile(r"[A-Za-z0-9]")
_PEM_RUN_RE = re.compile(r"[A-Za-z0-9+/=\\]{16}")
# Emails are found from each @ (or %40): domain after, local part before.
_EMAIL_AT_RE = re.compile(r"@|%40")
_EMAIL_DOMAIN_RE = re.compile(r"(?:[\w\-\u0300-\u036f]{1,63}\.){1,8}[^\W\d_]{2,24}")
_EMAIL_LOCAL_MAX = 64  # longest local part the email standard allows
_DASHES = "\\-\u2010-\u2015\u2212"
# A dash may touch it (SSN-123-45-6789) but not join it to more digits.
_SSN_RE = re.compile(
    rf"(?<!\d)(?<!\d[{_DASHES}])(?!000|666|9\d\d)\d{{3}}(?P<sep>[ {_DASHES}])(?!00)\d{{2}}(?P=sep)"
    rf"(?!0000)\d{{4}}(?!\d)(?![{_DASHES}]\d)"
)
# Digit groups joined by spaces or a dash; a decimal point ends the run.
_RUN_GROUPS = 256
_GROUP = r"\d++(?!\.\d)"
_DIGIT_RUN_RE = re.compile(
    rf"(?<!\d)(?<!\d\.)(?=[\d {_DASHES}]{{13}})"
    rf"{_GROUP}(?:(?: {{1,2}}| ?[{_DASHES}] ?){_GROUP}){{0,{_RUN_GROUPS - 1}}}"
)
_DIGIT_GROUP_RE = re.compile(r"\d+")
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
# Not after "v" or "version "; a full stop may end it, not join more digits.
_IPV4_RE = re.compile(rf"(?<![\d.vV])(?<!(?i:version) ){_OCTET}(?:\.{_OCTET}){{3}}(?!\.?\d)")
_US_START = r"(?<![\w+])(?<!\d\.)"
_PLUS = r"(?:\+|%2[Bb])"
_PHONE_SEP = rf"[ .{_DASHES}]"
_PHONE_RE = re.compile(
    # US; ten bare digits only in NANP shape, so epoch seconds pass.
    rf"(?:{_US_START}{_PLUS}?1{_PHONE_SEP}?)?\(\d{{3}}\)\s?\d{{3}}{_PHONE_SEP}?\d{{4}}(?!\d)(?!\.\d)"
    rf"|{_US_START}(?:{_PLUS}?1{_PHONE_SEP}?)?"
    rf"(?:\d{{3}}{_PHONE_SEP}\d{{3}}{_PHONE_SEP}?|\d{{6}}{_PHONE_SEP}|[2-9]\d{{2}}[2-9]\d{{2}})"
    r"\d{4}(?!\d)(?!\.\d)"
    # International with a country code; a signed decimal is no phone.
    rf"|(?<![\w+]){_PLUS}(?!\d+\.\d+(?!{_PHONE_SEP}?\d))[1-9]"
    rf"(?:\d{{9,14}}|(?=\d{{0,13}}[ .(){_DASHES}]\(?\d)(?:\)?{_PHONE_SEP}?\(?\d){{7,14}})(?!\d)(?!\.\d)"
)

_Span = tuple[int, int]


def _regex_finder(pattern: re.Pattern[str], *value_groups: str) -> Callable[[str], Iterator[_Span]]:
    """Spans of whole matches, or of the first of ``value_groups`` that took part in each."""

    def find(text: str) -> Iterator[_Span]:
        for match in pattern.finditer(text):
            name = next((g for g in value_groups if match.start(g) >= 0), None)
            yield match.span(name) if name is not None else match.span()

    return find


_CARD_MIN_DIGITS = 13
_CARD_LENGTHS = tuple(range(19, _CARD_MIN_DIGITS - 1, -1))  # longest first
_LUHN_PLAIN = bytes.maketrans(b"0123456789", bytes(range(10)))
_LUHN_DOUBLED = bytes.maketrans(b"0123456789", bytes((0, 2, 4, 6, 8, 1, 3, 5, 7, 9)))


@functools.cache  # at most 10,000 distinct leads
def _card_lengths(lead: str) -> tuple[int, ...]:
    """The lengths, longest first, a payment card number starting with ``lead`` can have.

    Not 0 or 7; 1 only for 15 digits; 2 only in 2200-2204 and 2221-2720; 13 digits only
    after a 4.
    """
    first = lead[0]
    if first in "07":
        return ()
    if first == "1":
        return (15,)
    if first == "4":
        return _CARD_LENGTHS
    if first == "2" and not (2200 <= int(lead) <= 2204 or 2221 <= int(lead) <= 2720):
        return ()
    return _CARD_LENGTHS[:-1]


def _luhn_sums(digits: str) -> tuple[list[int], list[int]]:
    """Prefix sums for a Luhn check on any slice of ``digits`` (ASCII digits).

    ``sums[p][i]`` sums ``digits[:i]``, doubling indexes of parity ``p`` (use ``end % 2``).
    """
    raw = digits.encode("ascii")
    plain, doubled = raw.translate(_LUHN_PLAIN), raw.translate(_LUHN_DOUBLED)
    even, odd = bytearray(plain), bytearray(doubled)
    even[0::2], odd[0::2] = doubled[0::2], plain[0::2]
    return list(accumulate(even, initial=0)), list(accumulate(odd, initial=0))


class _DigitRun:
    """A run of digit groups, set up to check any window of whole groups for a card."""

    def __init__(self, groups: list[_Span], digits: str) -> None:
        self.digits = digits
        # bounds[k]: how many digits the first k groups hold; group_at inverts it.
        self.bounds = list(accumulate((end - start for start, end in groups), initial=0))
        self.group_at = {bound: index for index, bound in enumerate(self.bounds)}
        self.luhn = _luhn_sums(digits)

    def longest_card_end(self, first: int, reach: int) -> int | None:
        """Where (in digits) the longest card starting at group ``first`` ends, if past ``reach``.

        A card starts with a 4+ digit group or is written one digit at a time.
        """
        start = self.bounds[first]
        size = self.bounds[first + 1] - start
        if 1 < size < 4:
            return None
        for length in _card_lengths(self.digits[start : start + 4]):
            end = start + length
            if end <= reach:
                return None
            stop = self.group_at.get(end)
            if stop is None or (size == 1 and stop - first != length):
                continue
            sums = self.luhn[end % 2]
            if (sums[end] - sums[start]) % 10 == 0:
                return end
        return None

    def cards(self) -> Iterator[tuple[int, int]]:
        """``(first, stop)`` group ranges that cover every card in the run.

        Takes the longest card from each group and merges overlaps.
        """
        current: tuple[int, int] | None = None
        reach = 0
        for first in range(len(self.bounds) - 1):
            end = self.longest_card_end(first, reach)
            if end is None:
                continue
            if current is not None and self.bounds[first] < reach:
                current = (current[0], self.group_at[end])
            else:
                if current is not None:
                    yield current
                current = (first, self.group_at[end])
            reach = end
        if current is not None:
            yield current


# More one-digit groups than this in a row is a list, not a card.
_MAX_SINGLES = 40
# Groups classed S (1 digit), M (2-3), C (4-19), L (longer): card stretches.
_CARD_PARTS_RE = re.compile(rf"(?:[MC]|(?<!S)S{{1,{_MAX_SINGLES}}}(?!S))+")
_GROUP_KINDS = "-SMM" + "C" * 16 + "L"  # by digit count; index 20 stands for any longer group


def _cards_among(text: str, groups: list[_Span]) -> Iterator[_Span]:
    """Spans covering the cards made of whole groups of one run."""
    kinds = "".join(_GROUP_KINDS[min(end - start, 20)] for start, end in groups)
    for part in _CARD_PARTS_RE.finditer(kinds):
        if "C" not in part[0] and "S" not in part[0]:
            continue
        piece = groups[part.start() : part.end()]
        digits = "".join(text[start:end] for start, end in piece)
        if len(digits) < _CARD_MIN_DIGITS:
            continue
        if not digits.isascii():  # ``\d`` also matches other scripts' decimal digits
            digits = "".join(str(unicodedata.decimal(char)) for char in digits)
        for first, stop in _DigitRun(piece, digits).cards():
            yield piece[first][0], piece[stop - 1][1]


def _in_email_local_part(char: str) -> bool:
    """Whether ``char`` may stand in an email's local part: a word character, ``.%+-`` or a mark."""
    return char.isalnum() or char in "_.%+-" or unicodedata.category(char).startswith("M")


# Escaped-break letters never join a local part; apostrophes only mid-word.
_ESCAPED_BREAK_LETTERS = "nrt"
_EMAIL_APOSTROPHES = "'\u2019"


def _find_emails(text: str) -> Iterator[_Span]:
    """Emails, found from each ``@`` so the cost does not depend on the length of words."""
    floor = 0
    for at in _EMAIL_AT_RE.finditer(text):
        if at.start() < floor:
            continue
        domain = _EMAIL_DOMAIN_RE.match(text, at.end())
        if domain is None:
            continue
        start, limit = at.start(), max(floor, at.start() - _EMAIL_LOCAL_MAX)
        while (
            start > limit
            and (start < 2 or text[start - 2] != "\\" or text[start - 1] not in _ESCAPED_BREAK_LETTERS)
            and (
                _in_email_local_part(text[start - 1])
                or (
                    text[start - 1] in _EMAIL_APOSTROPHES
                    and start - 1 > limit
                    and text[start - 2].isalnum()
                    and start < at.start()
                )
            )
        ):
            start -= 1
        if start < at.start():
            yield start, domain.end()
            floor = domain.end()


def _looks_like_key_body(text: str) -> bool:
    """Whether ``text``, found between a BEGIN line and an END line, reads as a key body.

    At least half its text lines must hold a base64 run.
    """
    lines = [line for line in _PEM_LINE_BREAK_RE.split(text) if _PEM_TEXT_RE.search(line)]
    return 2 * sum(1 for line in lines if _PEM_RUN_RE.search(line)) >= len(lines)


def _find_private_keys(text: str) -> Iterator[_Span]:
    """PEM private-key blocks, each from its BEGIN line to its END line or over its body.

    Each END search resumes past the last one, so the cost stays linear.
    """
    begins = list(_PEM_BEGIN_RE.finditer(text))
    end: re.Match[str] | None = None
    searched = False
    floor = 0
    for index, begin in enumerate(begins):
        if begin.start() < floor:
            continue
        if not searched or (end is not None and end.start() < begin.end()):
            end, searched = _PEM_END_RE.search(text, begin.end()), True
        following = begins[index + 1].start() if index + 1 < len(begins) else len(text)
        if (
            end is not None
            and end.start() <= following
            and end.start() - begin.end() <= _PEM_REACH
            and _looks_like_key_body(text[begin.end() : end.start()])
        ):
            floor = end.end()
        else:
            body = _PEM_BODY_RE.match(text, begin.end())
            floor = body.end() if body is not None else begin.end()
        yield begin.start(), floor


def _find_cards(text: str) -> Iterator[_Span]:
    position = 0
    while (run := _DIGIT_RUN_RE.search(text, position)) is not None:
        groups = [group.span() for group in _DIGIT_GROUP_RE.finditer(text, run.start(), run.end())]
        yield from _cards_among(text, groups)
        # Long runs go in pieces overlapping by one card's worth of groups.
        position = run.end() if len(groups) < _RUN_GROUPS else groups[-_CARD_LENGTHS[0]][0]


# Priority order: on a tie, the earlier rule names the span.
_RULES: tuple[tuple[str, Callable[[str], Iterator[_Span]]], ...] = (
    ("api_key", _regex_finder(_API_KEY_RE, "typed", "double", "single", "unclosed", "bare")),
    ("auth_header", _regex_finder(_AUTH_HEADER_RE, "value", "bare")),
    ("auth_header", _regex_finder(_BEARER_RE, "value")),
    ("jwt", _regex_finder(_JWT_RE)),
    ("secret_token", _regex_finder(_SECRET_TOKEN_RE)),
    ("aws_key", _regex_finder(_AWS_KEY_RE)),
    ("private_key", _find_private_keys),
    ("email", _find_emails),
    ("ssn", _regex_finder(_SSN_RE)),
    ("card", _find_cards),
    ("ipv4", _regex_finder(_IPV4_RE)),
    ("phone", _regex_finder(_PHONE_RE)),
)


# Most backslashes a span takes in before it (illustrative bound).
_MAX_ESCAPES = 16


def _escape_start(text: str, start: int) -> int:
    """Move ``start`` back over the backslashes right before it.

    A stray backslash would escape the placeholder's bracket.
    """
    floor = max(0, start - _MAX_ESCAPES)
    while start > floor and text[start - 1] == "\\":
        start -= 1
    return start


def _escape_end(text: str, end: int) -> int:
    """Move ``end`` past the character its last backslash escapes.

    Ending on an odd backslash run would leave a bare quote.
    """
    run = 0
    while run < _MAX_ESCAPES and run < end and text[end - run - 1] == "\\":
        run += 1
    return end + 1 if run % 2 and _ESCAPE_RE.match(text, end - 1) else end


def _redactions(text: str) -> list[tuple[int, int, str]]:
    """Every rule's matches on every shadow of ``text``, as merged spans of ``text``.

    Overlaps merge, labelled by the earliest, then longest, then first-listed match.
    """
    found = sorted(
        (begin, begin - _escape_end(text, stop), priority, kind)
        for shadow in _shadows(text)
        for priority, (kind, finder) in enumerate(_RULES)
        for start, end in finder(shadow.text)
        if end > start
        for first, stop in (shadow.original_span(start, end),)
        for begin in (_escape_start(text, first),)
    )
    spans: list[tuple[int, int, str]] = []
    for start, negative_length, _, kind in found:
        end = start - negative_length
        if spans and start < spans[-1][1]:
            if end > spans[-1][1]:
                spans[-1] = (spans[-1][0], end, spans[-1][2])
        else:
            spans.append((start, end, kind))
    return spans


@dataclass
class ScrubReport:
    """How many of each kind were replaced."""

    counts: Counter[str] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        """Total replacements."""
        return sum(self.counts.values())

    def merge(self, other: ScrubReport) -> None:
        """Add another report's counts into this one.

        Args:
            other: The report to merge.
        """
        self.counts.update(other.counts)


def scrub_text(text: str) -> tuple[str, ScrubReport]:
    """Scrub one string.

    Rescans its own output until nothing new is found, up to :data:`MAX_SCRUB_PASSES`.

    Args:
        text: Input text; only the first 1 Mi code points are kept.

    Returns:
        The scrubbed text and a report.
    """
    report = ScrubReport()
    plain = str.__str__(text)
    current = plain[:MAX_SCRUB_CHARS]
    if len(plain) > MAX_SCRUB_CHARS:
        report.counts["truncated"] += 1
    for _ in range(MAX_SCRUB_PASSES):
        spans = _redactions(current)
        if not spans:
            return current, report
        pieces: list[str] = []
        cursor = 0
        for first, stop, kind in spans:
            pieces += (current[cursor:first], _placeholder(kind))
            cursor = stop
            report.counts[kind] += 1
        pieces.append(current[cursor:])
        current = "".join(pieces)
    report.counts["unsettled"] += 1
    return _placeholder("unsettled"), report


_PASSTHROUGH = (bool, int, float, Decimal, type(None))
# Ints of 10-19 digits are scrubbed as text: they may be a card or phone.
_NUMBER_TEXT_RANGE = (10**9, 10**19)


def scrub(value: object) -> tuple[object, ScrubReport]:
    """Scrub any JSON-like payload. Never raises.

    Unsupported objects become placeholders; so do 10-19 digit ints that read as PII.

    Args:
        value: A string, number, ``None``, or nested dict/list/tuple/set of those.

    Returns:
        A scrubbed copy (the input is not mutated) and a report.
    """
    report = ScrubReport()
    return _walk(value, report, depth=0, seen=set()), report


def _walk(value: object, report: ScrubReport, *, depth: int, seen: set[int]) -> object:
    # type(), not isinstance: a payload object cannot lie or run code.
    if issubclass(type(value), str):
        text, sub = scrub_text(cast(str, value))
        report.merge(sub)
        return text
    if type(value) in _PASSTHROUGH:
        return _number(value, report)
    if depth >= MAX_DEPTH:
        report.counts["too_deep"] += 1
        return _placeholder("too_deep")
    container = type(value)
    if not issubclass(container, dict | list | tuple | set | frozenset):
        report.counts["unsupported"] += 1
        return _placeholder("unsupported")
    if id(value) in seen:
        report.counts["cycle"] += 1
        return _placeholder("cycle")
    seen.add(id(value))
    try:
        return _walk_container(value, report, depth=depth, seen=seen)
    finally:
        seen.discard(id(value))


def _walk_container(value: object, report: ScrubReport, *, depth: int, seen: set[int]) -> object:
    nxt = depth + 1
    suffixes: Counter[str] = Counter()
    if issubclass(type(value), dict):
        pairs = dict.items(cast(dict[object, object], value))
        scrubbed: dict[object, object] = {}
        for k, v in pairs:
            key = _distinct(_key(k, report), scrubbed, suffixes, report)
            scrubbed[key] = _walk(v, report, depth=nxt, seen=seen)
        return scrubbed
    if issubclass(type(value), list):
        items: Iterator[object] = list.__iter__(cast(list[object], value))
        return [_walk(item, report, depth=nxt, seen=seen) for item in items]
    if issubclass(type(value), tuple):
        items = tuple.__iter__(cast(tuple[object, ...], value))
        return tuple(_walk(item, report, depth=nxt, seen=seen) for item in items)
    if issubclass(type(value), frozenset | set):
        if issubclass(type(value), frozenset):
            items = frozenset.__iter__(cast(frozenset[object], value))
        else:
            items = set.__iter__(cast(set[object], value))
        elements: set[object] = set()
        for item in items:
            element = _hashable(_walk(item, report, depth=nxt, seen=seen))
            elements.add(_distinct(element, elements, suffixes, report))
        return frozenset(elements) if issubclass(type(value), frozenset) else elements
    report.counts["unsupported"] += 1  # pragma: no cover - guarded by the caller
    return _placeholder("unsupported")  # pragma: no cover


def _distinct(
    name: object, taken: dict[object, object] | set[object], suffixes: Counter[str], report: ScrubReport
) -> object:
    """``name``, or ``name#2``, ``name#3``... if an earlier key or element took it.

    A colliding non-string is replaced by its scrubbed text.
    """
    if name not in taken:
        return name
    report.counts["renamed"] += 1
    if issubclass(type(name), str):
        text = cast(str, name)
    else:
        text, sub = scrub_text(repr(name))
        report.merge(sub)
    while text in taken:
        suffixes[text] += 1
        text = f"{text}#{suffixes[text] + 1}"
    return text


def _key(key: object, report: ScrubReport) -> object:
    if issubclass(type(key), str):
        text, sub = scrub_text(cast(str, key))
        report.merge(sub)
        return text
    if type(key) in _PASSTHROUGH:
        return _number(key, report)
    report.counts["unsupported"] += 1
    return _placeholder("unsupported_key")


def _number(value: object, report: ScrubReport) -> object:
    """A passthrough value, or the scrubbed text of a whole number that reads as a covered value."""
    low, high = _NUMBER_TEXT_RANGE
    if type(value) is not int or not low <= abs(value) < high:
        return value
    text, sub = scrub_text(str(value))
    if not sub.total:
        return value
    report.merge(sub)
    return text


def _hashable(value: object) -> object:
    try:
        hash(value)
    except TypeError:
        return _placeholder("unhashable")
    return value
