"""PII and secret scrubbing for every outbound prompt.

This is best-effort defence in depth, not a guarantee. It catches the common shapes of
personal data and credentials that end up in prompts by accident; it does not stop a
caller who sets out to smuggle data past it, and it knows nothing about meaning. Keep
secrets out of prompts in the first place.

Each match is replaced with a typed placeholder (``[redacted:email]`` and so on), so the
model still knows *what kind* of thing was there.

**The text sent on is never normalised.** Outside the redacted spans it stays exactly as
the caller wrote it, code point for code point. Matching runs on a *shadow* copy built
one code point at a time: format characters (Unicode category ``Cf``: zero-width spaces
and joiners, soft hyphens, direction marks) are dropped, every Unicode space becomes a
plain space, and a code point whose NFKC form is one or two ASCII characters takes that
form (fullwidth letters and digits, mathematical letters, the ``fi`` ligature). Every
other code point is copied as it is, so the shadow is at most twice as long as the text.
An index map leads each shadow position back to the original. Every rule below is matched on the
shadow. Overlapping matches are merged into one span, labelled by the match that starts
first (then the longest, then the rule listed first). The merged spans of the original,
including any invisible characters inside them, are replaced.

============  ==========================================================================
kind          covered shapes
============  ==========================================================================
api_key       the value after a secret-named key: ``api_key=...``, ``secret: ...``,
              ``"token": "..."``. The key may carry identifier prefixes (``DB_PASSWORD``,
              ``GITHUB_TOKEN``, ``aws_secret_access_key``, ``X-Api-Key``) or be written in
              camelCase (``accessToken``, ``clientSecret``). Key names end in api key,
              access/secret/private/signing/encryption key, secret, token, password,
              passwd or passphrase. A quoted value may contain spaces and escaped quotes
              and ends at its closing quote on the same line (without one, only its first
              word counts); an unquoted value ends at the first space, quote, comma,
              semicolon or brace. The value may start on the next line when the key's
              line ends at the separator and the next line is indented and holds only the
              value (a YAML block). A lone ``None``, ``null``, ``true``, ``false``,
              ``enabled`` or ``disabled`` is left alone.
auth_header   the credentials after ``Authorization:`` with a scheme (``Bearer``,
              ``Basic``, ``Token``, ``Digest``...) or, without one, a token-like value of
              12+ characters with a digit that is not a function call; and, anywhere,
              ``Bearer`` followed by a token of 16+ characters with a digit
jwt           three base64url segments, the first two starting ``eyJ``
secret_token  prefixed keys and tokens: ``sk-...``, ``sk_live_``/``sk_test_``/
              ``rk_live_``..., ``ghp_``/``gho_``/``ghu_``/``ghs_``/``ghr_``,
              ``github_pat_``, ``xoxb-``/``xoxp-``/``xoxa-``...
aws_key       ``AKIA``/``ASIA`` + 16 upper-case alphanumerics
email         bounded-length local part and labels (linear-time regex)
ssn           ``123-45-6789`` or ``123 45 6789`` (SSA-invalid area/group/serial excluded)
card          13-19 digits, Luhn-checked, alone or in groups joined by one or two spaces
              or by a dash. In a run of groups, every window of whole groups that holds
              13-19 digits and starts with a group of four or more digits (or is written
              one digit at a time) is tried; the longest passing window from each start
              counts, and overlapping ones merge. So two cards in a row, a card after an
              account or phone number, and a card followed by an expiry date or a CVV are
              all found. A letter or a dash may come right before it (``INV-4111...``).
              Digits next to a decimal point belong to another number and never count. A
              window must start like a payment card number: not with 0 or 7, with 1 only
              when 15 digits long, with 2 only in 2200-2204 or 2221-2720, and with 4 when
              13 digits long.
ipv4          dotted quad with octets 0-255
phone         US formats; international with a country code (``+44 20 7946 0123``)
============  ==========================================================================

Not covered, and passed through unchanged:

* personal names and postal addresses;
* IBANs, bank account numbers and routing numbers;
* 9-digit SSNs written without separators;
* card numbers split by other characters (dots, slashes, tabs, three or more spaces),
  written in groups of two or three digits, or one digit at a time among more than 40
  one-digit groups; and card numbers outside the prefixes above: those starting with 0
  or 7 (some fleet and fuel cards), with 1 and not 15 digits long, with 2 outside the two
  ranges, and 13-digit numbers that do not start with 4;
* secrets in free text (``the password is hunter2``), in XML elements, inside URLs
  (``scheme://user:password@host``), in PEM blocks, or after a key whose name ends
  otherwise (``SECRET_KEY_BASE=``, ``session=``, cookies) or is written in one case with
  no separator (``DBPASSWORD``);
* the rest of an unquoted value after its first space, of an unclosed quoted value after
  its first word, and of any value that continues on the next line; a value on the next
  line that is not indented or shares that line with other text;
* emails written out in words (``jane at example dot com``);
* look-alike letters from other scripts (Cyrillic small a, U+0430, is not Latin ``a``),
  invisible code points that are not format characters (combining marks, fillers), and
  compatibility forms that are not short ASCII (``1/2`` written as one code point).

It also errs the other way: a value after a secret-named key is redacted even when it is
harmless (``token = get_token()``, ``max_token=1024``); a Luhn-valid number with a card
prefix is redacted whatever it really is; and a list of numbers joined by spaces or
dashes (four-digit codes, single digits) can hold a window that passes the checks by
chance, which is redacted too.

:func:`scrub` walks nested payloads and **never raises**. It only descends into exact
``dict``/``list``/``tuple``/``set``/``frozenset`` structures via the built-in methods
(user code such as an overridden ``items()`` or ``__str__`` is never run). Anything it
cannot inspect is replaced by a placeholder rather than passed through. Cycles and
excessive depth are cut. Strings over 1 MiB are truncated before scanning, which bounds
the work; the dropped tail is never sent.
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

# The longest NFKC form a code point may take in the shadow (``fi`` for U+FB01), so the
# shadow is never more than twice as long as the text.
_MAX_FOLD = 2
# Code point -> its text in the shadow, only where the two differ. Filled as code points
# are first seen, so it holds at most a few thousand entries.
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

    The three arrays hold one entry per original code point whose fold is not exactly one
    character (it was dropped or expanded): where its fold starts in the shadow, where the
    code point is in the original, and the fold's length. Every other code point sits at
    the same offset from the last such entry in both texts.
    """

    text: str
    starts: array[int]
    origins: array[int]
    lengths: array[int]

    def origin(self, index: int) -> int:
        """The original position of the code point that produced shadow position ``index``."""
        entry = bisect_right(self.starts, index) - 1
        if entry < 0:
            return index
        start, origin, length = self.starts[entry], self.origins[entry], self.lengths[entry]
        if index < start + length:
            return origin
        return origin + 1 + index - start - length

    def original_span(self, start: int, end: int) -> tuple[int, int]:
        """The original span that produced the shadow span ``[start, end)``."""
        return self.origin(start), self.origin(end - 1) + 1


def _shadow(text: str) -> _Shadow:
    """Build the shadow copy of ``text`` that the rules are matched on."""
    starts, origins, lengths = array("q"), array("q"), array("q")
    if text.isascii():  # ASCII folds to itself
        return _Shadow(text, starts, origins, lengths)
    chars = set(text)
    _learn_folds(chars)
    folding = [char for char in chars if ord(char) in _FOLDS]
    if not folding:
        return _Shadow(text, starts, origins, lengths)
    uneven = {char: len(_FOLDS[ord(char)]) for char in folding if len(_FOLDS[ord(char)]) != 1}
    if uneven:
        pattern = re.compile("[" + "".join(re.escape(char) for char in uneven) + "]")
        origins.extend(map(re.Match.start, pattern.finditer(text)))
        lengths.extend(map(uneven.__getitem__, map(text.__getitem__, origins)))
        starts.extend(map(operator.add, origins, accumulate(map((-1).__add__, lengths), initial=0)))
    return _Shadow(text.translate(_FOLDS), starts, origins, lengths)


# --------------------------------------------------------------------------- rules

_NOT_A_PLACEHOLDER = r"(?!\[redacted:)"
_KEY_NAME_ENDINGS = (
    r"(?:api[_-]?key|apikey|(?:access|secret|private|signing|encryption)[_-]?key"
    r"|secret|token|password|passwd|passphrase)"
)
# The key name ends an identifier: nothing alphanumeric before it (DB_PASSWORD, X-Api-Key),
# or a camelCase hump (accessToken, clientSecret).
_KEY_NAME_START = r"(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z0-9])(?=[A-Z])))"
_NOT_A_LITERAL = r"(?!(?:none|null|nil|true|false|undefined|enabled|disabled)(?:[\s\"',;{})\]]|$))"
# A value may start on the next line when the key's line ends at the separator, the next
# line is indented, and the value is all that line holds (a YAML block, not prose).
_NEXT_LINE = r"(?P<next_line>\r?\n[ \t]+(?![A-Za-z_][\w.-]*[ \t]*[:=]))?"
_WHOLE_LINE = r"(?(next_line)(?=[ \t]*(?:\r?\n|$)))"
_API_KEY_RE = re.compile(
    rf"(?i){_KEY_NAME_START}{_KEY_NAME_ENDINGS}[\"']?\s*(?:=>|:=|[:=])[ \t]*{_NEXT_LINE}"
    rf"(?:\"{_NOT_A_PLACEHOLDER}(?P<double>(?:[^\"\\\n]|\\.)+)\""
    rf"|'{_NOT_A_PLACEHOLDER}(?P<single>(?:[^'\\\n]|\\.)+)'"
    rf"|[\"']{_NOT_A_PLACEHOLDER}(?P<unclosed>[^\s\"',;{{}}]{{4,}})"
    rf"|{_NOT_A_PLACEHOLDER}{_NOT_A_LITERAL}(?P<bare>[^\s\"',;{{}}]{{4,}})){_WHOLE_LINE}"
)
# With a known scheme any credential counts; without one, only a token-like value does
# (12+ token characters with a digit, not followed by a call's parenthesis), so
# ``authorization: see below`` and ``authorization = base64.decodebytes(raw)`` are left alone.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])authorization[\"']?[ \t]*[:=][ \t]*[\"']?"
    rf"(?:(?:bearer|basic|token|digest|negotiate|apikey|dpop)[ \t]+{_NOT_A_PLACEHOLDER}"
    r"(?P<value>[^\s\"',;]{4,})"
    r"|(?P<bare>(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{12,}+(?!\()))"
)
_BEARER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])bearer[ \t]+(?P<value>(?=[A-Za-z0-9._~+/-]*\d)[A-Za-z0-9._~+/-]{16,}=*)"
)
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_=-]*")
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}"
    r"|[sr]k_(?:live|test|prod)_[A-Za-z0-9]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abposr]-(?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]{10,}"
    r")"
)
_AWS_KEY_RE = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@(?:[A-Za-z0-9\-]{1,63}\.){1,8}[A-Za-z]{2,24}")
_DASHES = "\\-\u2010-\u2015\u2212"
_SSN_RE = re.compile(
    rf"(?<![\d{_DASHES}])(?!000|666|9\d\d)\d{{3}}(?P<sep>[ {_DASHES}])(?!00)\d{{2}}(?P=sep)"
    rf"(?!0000)\d{{4}}(?![\d{_DASHES}])"
)
# Digit groups joined by one or two spaces, or by a dash with optional spaces around it,
# up to _RUN_GROUPS of them at a time. Digits on either side of a decimal point belong to
# another number (a price, a ratio, an IP address), never to a card: such a group ends
# the run. The lookahead skips, cheaply, runs too short to hold a card.
_RUN_GROUPS = 256
_GROUP = r"\d++(?!\.\d)"
_DIGIT_RUN_RE = re.compile(
    rf"(?<!\d)(?<!\d\.)(?=[\d {_DASHES}]{{13}})"
    rf"{_GROUP}(?:(?: {{1,2}}| ?[{_DASHES}] ?){_GROUP}){{0,{_RUN_GROUPS - 1}}}"
)
_DIGIT_GROUP_RE = re.compile(r"\d+")
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4_RE = re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\d.])")
_PHONE_RE = re.compile(
    r"(?<![\w+])(?:\+?1[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-]?)\d{3}[ .-]?\d{4}(?!\d)"
    # International, with a country code: 8-15 digits, single separators allowed between
    # them (``+14155550123``, ``+44 20 7946 0123``, ``+49-30-1234-5678``).
    r"|(?<![\w+])\+[1-9](?:[ .-]?\d){7,14}(?![\d])"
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

    ``sums[p][i]`` is the Luhn sum of ``digits[:i]`` with the digits at an index of parity
    ``p`` doubled. In a slice ending at ``end``, those are the ones of parity ``end % 2``.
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

        A card starts with a group of four or more digits, or is written one digit at a
        time; a list of short numbers (``100 250 75 300 ...``) is not a card.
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

        The longest card starting at each group counts, and overlapping cards are merged,
        so a window that starts early and passes by chance never hides the real card after
        it.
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


# A card written one digit at a time stands among at most this many one-digit groups; a
# longer stretch of them is a list of numbers.
_MAX_SINGLES = 40
# Over a run's groups classed S (one digit), M (two or three: never the first group of a
# card), C (4-19) or L (longer than a card): the stretches that can hold a card.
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


def _find_cards(text: str) -> Iterator[_Span]:
    position = 0
    while (run := _DIGIT_RUN_RE.search(text, position)) is not None:
        groups = [group.span() for group in _DIGIT_GROUP_RE.finditer(text, run.start(), run.end())]
        yield from _cards_among(text, groups)
        # A longer run is taken in pieces that overlap by as many groups as a card can hold.
        position = run.end() if len(groups) < _RUN_GROUPS else groups[-_CARD_LENGTHS[0]][0]


# Listed in priority order: on a tie (same start, same length) the earlier rule names the span.
_RULES: tuple[tuple[str, Callable[[str], Iterator[_Span]]], ...] = (
    ("api_key", _regex_finder(_API_KEY_RE, "double", "single", "unclosed", "bare")),
    ("auth_header", _regex_finder(_AUTH_HEADER_RE, "value", "bare")),
    ("auth_header", _regex_finder(_BEARER_RE, "value")),
    ("jwt", _regex_finder(_JWT_RE)),
    ("secret_token", _regex_finder(_SECRET_TOKEN_RE)),
    ("aws_key", _regex_finder(_AWS_KEY_RE)),
    ("email", _regex_finder(_EMAIL_RE)),
    ("ssn", _regex_finder(_SSN_RE)),
    ("card", _find_cards),
    ("ipv4", _regex_finder(_IPV4_RE)),
    ("phone", _regex_finder(_PHONE_RE)),
)


def _redactions(shadow: str) -> list[tuple[int, int, str]]:
    """Every rule's matches, overlapping ones merged into one span.

    A merged span is labelled by the match that starts first, then the longest, then the
    rule listed first. Every match of every rule lies wholly inside one returned span.
    """
    found = sorted(
        (start, start - end, priority, kind)
        for priority, (kind, finder) in enumerate(_RULES)
        for start, end in finder(shadow)
        if end > start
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

    Matching runs on a normalised shadow copy; the result differs from the input only
    inside the redacted spans (see the module docstring).

    Args:
        text: Input text (truncated to 1 MiB first).

    Returns:
        The scrubbed text and a report.
    """
    report = ScrubReport()
    plain = str.__str__(text)
    original = plain[:MAX_SCRUB_CHARS]
    if len(plain) > MAX_SCRUB_CHARS:
        report.counts["truncated"] += 1
    shadow = _shadow(original)
    pieces: list[str] = []
    cursor = 0
    for start, end, kind in _redactions(shadow.text):
        first, stop = shadow.original_span(start, end)
        # Two spans can meet inside one original code point that folded to several.
        first = max(first, cursor)
        if stop <= first:
            continue
        pieces += (original[cursor:first], _placeholder(kind))
        cursor = stop
        report.counts[kind] += 1
    pieces.append(original[cursor:])
    return "".join(pieces), report


_PASSTHROUGH = (bool, int, float, Decimal, type(None))


def scrub(value: object) -> tuple[object, ScrubReport]:
    """Scrub any JSON-like payload. Never raises.

    Args:
        value: A string, number, ``None``, or nested dict/list/tuple/set of those.

    Returns:
        A scrubbed copy (the input is not mutated) and a report.
    """
    report = ScrubReport()
    return _walk(value, report, depth=0, seen=set()), report


def _walk(value: object, report: ScrubReport, *, depth: int, seen: set[int]) -> object:
    # type(value), never value.__class__ or isinstance: a payload object cannot lie about
    # its type or run code while being classified.
    if issubclass(type(value), str):
        text, sub = scrub_text(cast(str, value))
        report.merge(sub)
        return text
    if type(value) in _PASSTHROUGH:
        return value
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
    if issubclass(type(value), dict):
        pairs = dict.items(cast(dict[object, object], value))
        return {_key(k, report): _walk(v, report, depth=nxt, seen=seen) for k, v in pairs}
    if issubclass(type(value), list):
        items: Iterator[object] = list.__iter__(cast(list[object], value))
        return [_walk(item, report, depth=nxt, seen=seen) for item in items]
    if issubclass(type(value), tuple):
        items = tuple.__iter__(cast(tuple[object, ...], value))
        return tuple(_walk(item, report, depth=nxt, seen=seen) for item in items)
    if issubclass(type(value), frozenset):
        items = frozenset.__iter__(cast(frozenset[object], value))
        return frozenset(_hashable(_walk(item, report, depth=nxt, seen=seen)) for item in items)
    if issubclass(type(value), set):
        items = set.__iter__(cast(set[object], value))
        return {_hashable(_walk(item, report, depth=nxt, seen=seen)) for item in items}
    report.counts["unsupported"] += 1  # pragma: no cover - guarded by the caller
    return _placeholder("unsupported")  # pragma: no cover


def _key(key: object, report: ScrubReport) -> object:
    if issubclass(type(key), str):
        text, sub = scrub_text(cast(str, key))
        report.merge(sub)
        return text
    if type(key) in _PASSTHROUGH:
        return key
    report.counts["unsupported"] += 1
    return _placeholder("unsupported_key")


def _hashable(value: object) -> object:
    try:
        hash(value)
    except TypeError:
        return _placeholder("unhashable")
    return value
