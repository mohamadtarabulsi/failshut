"""PII and secret scrubbing for every outbound prompt.

This is best-effort defence in depth, not a guarantee. It catches the common shapes of
personal data and credentials that end up in prompts by accident; it does not stop a
caller who sets out to smuggle data past it, and it knows nothing about meaning. Keep
secrets out of prompts in the first place.

Each match is replaced with a typed placeholder (``[redacted:email]`` and so on), so the
model still knows *what kind* of thing was there.

**The text sent on is never normalised.** Outside the redacted spans it stays exactly as
the caller wrote it, code point for code point. Matching runs on a *shadow* copy built
one code point at a time: each code point is NFKC-normalised on its own (fullwidth
letters and digits become ASCII, no-break and other Unicode spaces become a plain space)
and format characters (Unicode category ``Cf``: zero-width spaces and joiners, soft
hyphens, direction marks) are dropped. An index map leads each shadow position back to
the original. Every rule below is matched on the shadow; where matches overlap, the one
that starts first wins, then the longest, then the rule listed first. The winners'
original spans, including any invisible characters inside them, are replaced.

============  ==========================================================================
kind          covered shapes
============  ==========================================================================
api_key       the value after a secret-named key: ``api_key=...``, ``secret: ...``,
              ``"token": "..."``. The key may carry identifier prefixes (``DB_PASSWORD``,
              ``GITHUB_TOKEN``, ``aws_secret_access_key``, ``X-Api-Key``). Key names end
              in api key, access/secret/private/signing/encryption key, secret, token,
              password, passwd or passphrase. A quoted value may contain spaces and
              escaped quotes and ends at its closing quote on the same line (without
              one, only its first word counts); an unquoted value ends at the first
              space, quote, comma, semicolon or brace. A lone ``None``, ``null``,
              ``true`` or ``false`` is left alone.
auth_header   the credentials after ``Authorization:`` with a scheme (``Bearer``,
              ``Basic``, ``Token``, ``Digest``...) or, without one, a token-like value of
              12+ characters with a digit; and, anywhere, ``Bearer`` followed by a token
              of 16+ characters with a digit
jwt           three base64url segments, the first two starting ``eyJ``
secret_token  prefixed keys and tokens: ``sk-...``, ``sk_live_``/``sk_test_``/
              ``rk_live_``..., ``ghp_``/``gho_``/``ghu_``/``ghs_``/``ghr_``,
              ``github_pat_``, ``xoxb-``/``xoxp-``/``xoxa-``...
aws_key       ``AKIA``/``ASIA`` + 16 upper-case alphanumerics
email         bounded-length local part and labels (linear-time regex)
ssn           ``123-45-6789`` or ``123 45 6789`` (SSA-invalid area/group/serial excluded)
card          13-19 digits joined by spaces or dashes, **Luhn-checked**, with a payment
              network prefix (3-6, or 2221-2720; 13 digits only after a 4). A short
              trailing or leading group (an expiry month, a CVV, a year) is ignored. A
              letter or a dash may come right before it (``INV-4111...``). Digits next
              to a decimal point belong to another number and never count.
ipv4          dotted quad with octets 0-255
phone         US formats; international with a country code (``+44 20 7946 0123``)
============  ==========================================================================

Not covered, and passed through unchanged:

* personal names and postal addresses;
* IBANs, bank account numbers and routing numbers;
* 9-digit SSNs written without separators; card numbers split by other characters or
  with a prefix outside the payment networks above (some fleet and airline cards);
* secrets in free text (``the password is hunter2``), in XML elements, inside URLs
  (``scheme://user:password@host``), in PEM blocks, or after a key whose name ends
  otherwise (``SECRET_KEY_BASE=``, ``session=``, cookies);
* the rest of an unquoted value after its first space, of an unclosed quoted value after
  its first word, and of any value that continues on the next line;
* emails written out in words (``jane at example dot com``);
* look-alike letters from other scripts (Cyrillic small a, U+0430, is not Latin ``a``),
  and invisible code points that are not format characters (combining marks, fillers).

It also errs the other way: a value after a secret-named key is redacted even when it is
harmless (``token = get_token()``), and a Luhn-valid number with a card prefix is
redacted whatever it really is.

:func:`scrub` walks nested payloads and **never raises**. It only descends into exact
``dict``/``list``/``tuple``/``set``/``frozenset`` structures via the built-in methods
(user code such as an overridden ``items()`` or ``__str__`` is never run). Anything it
cannot inspect is replaced by a placeholder rather than passed through. Cycles and
excessive depth are cut. Strings over 1 MiB are truncated before scanning, which bounds
the work; the dropped tail is never sent.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from array import array
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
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

_NON_ASCII_RUN_RE = re.compile(r"[^\x00-\x7f]+")


@dataclass(frozen=True)
class _Shadow:
    """The text rules are matched on, and the way back to the original.

    ``origin[i]`` is the index in the original of the code point that produced shadow
    position ``i``. ``None`` means the shadow is the original (pure ASCII text).
    """

    text: str
    origin: array[int] | None

    def original_span(self, start: int, end: int) -> tuple[int, int]:
        if self.origin is None:
            return start, end
        return self.origin[start], self.origin[end - 1] + 1


@functools.lru_cache(maxsize=4096)
def _fold(char: str) -> str:
    """One code point, NFKC-normalised on its own, with format (``Cf``) characters dropped."""
    return "".join(c for c in unicodedata.normalize("NFKC", char) if unicodedata.category(c) != "Cf")


def _shadow(text: str) -> _Shadow:
    """Build the shadow copy of ``text`` that the rules are matched on."""
    if text.isascii():  # ASCII is NFKC-stable and holds no format characters
        return _Shadow(text, None)
    parts: list[str] = []
    origin: array[int] = array("q")
    cursor = 0
    for run in _NON_ASCII_RUN_RE.finditer(text):
        start, end = run.span()
        parts.append(text[cursor:start])
        origin.extend(range(cursor, start))
        chunk = run[0]
        if all(_fold(char) == char for char in set(chunk)):  # most text: nothing to fold
            parts.append(chunk)
            origin.extend(range(start, end))
        else:
            for index, char in enumerate(chunk, start):
                folded = _fold(char)
                parts.append(folded)
                origin.extend([index] * len(folded))
        cursor = end
    parts.append(text[cursor:])
    origin.extend(range(cursor, len(text)))
    return _Shadow("".join(parts), origin)


# --------------------------------------------------------------------------- rules

_NOT_A_PLACEHOLDER = r"(?!\[redacted:)"
_KEY_NAME_ENDINGS = (
    r"(?:api[_-]?key|apikey|(?:access|secret|private|signing|encryption)[_-]?key"
    r"|secret|token|password|passwd|passphrase)"
)
_NOT_A_LITERAL = r"(?!(?:none|null|nil|true|false|undefined)(?:[\s\"',;{})\]]|$))"
# The key name may end an identifier (DB_PASSWORD, aws_secret_access_key, X-Api-Key): only a
# letter or digit right before it stops the match. A quoted value runs to its closing
# quote on the same line; with no closing quote, its first word counts. A bare value runs
# to the first space, quote, comma, semicolon or brace, and is never a lone literal.
_API_KEY_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9]){_KEY_NAME_ENDINGS}[\"']?\s*(?:=>|:=|[:=])[ \t]*"
    rf"(?:\"{_NOT_A_PLACEHOLDER}(?P<double>(?:[^\"\\\n]|\\.)+)\""
    rf"|'{_NOT_A_PLACEHOLDER}(?P<single>(?:[^'\\\n]|\\.)+)'"
    rf"|[\"']{_NOT_A_PLACEHOLDER}(?P<unclosed>[^\s\"',;{{}}]{{4,}})"
    rf"|{_NOT_A_PLACEHOLDER}{_NOT_A_LITERAL}(?P<bare>[^\s\"',;{{}}]{{4,}}))"
)
# With a known scheme any credential counts; without one, only a token-like value does
# (12+ token characters with a digit), so ``authorization: see below`` is left alone.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])authorization[\"']?[ \t]*[:=][ \t]*[\"']?"
    rf"(?:(?:bearer|basic|token|digest|negotiate|apikey|dpop)[ \t]+{_NOT_A_PLACEHOLDER}"
    r"(?P<value>[^\s\"',;]{4,})"
    r"|(?P<bare>(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{12,}))"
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
# Digit groups joined by a space or two, or by a dash with optional spaces around it.
_DIGIT_RUN_RE = re.compile(rf"\d+(?:(?:[ \t]{{1,2}}|[ \t]?[{_DASHES}][ \t]?)\d+)*")
_DIGIT_GROUP_RE = re.compile(r"\d+")
# A run longer than this holds more than 23 digits (at most three separator characters
# follow each digit), so no card window (13-19 digits, after dropping one group of up to
# four) fits in it.
_LONGEST_CARD_RUN = 4 * 23 - 3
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


def _payment_network_prefix(digits: str) -> bool:
    if len(digits) == 13:
        return digits[0] == "4"
    if digits[0] in "3456":
        return True
    return digits[0] == "2" and 2221 <= int(digits[:4]) <= 2720


def _decimal_neighbour(text: str, start: int, end: int) -> bool:
    """Whether the digit group ``text[start:end]`` is part of a decimal number like ``0.5``."""
    return (start >= 2 and text[start - 1] == "." and text[start - 2].isdigit()) or (
        end + 1 < len(text) and text[end] == "." and text[end + 1].isdigit()
    )


def _find_cards(text: str) -> Iterator[_Span]:
    for run in _DIGIT_RUN_RE.finditer(text):
        if len(run[0]) > _LONGEST_CARD_RUN:
            continue
        offset = run.start()
        groups = [(m.start() + offset, m.end() + offset) for m in _DIGIT_GROUP_RE.finditer(run[0])]
        # Digits on either side of a decimal point belong to another number (a price, a
        # ratio, an IP address), never to a card.
        if _decimal_neighbour(text, *groups[0]):
            groups = groups[1:]
        if groups and _decimal_neighbour(text, *groups[-1]):
            groups = groups[:-1]
        # The whole run, then without a short trailing group (an expiry month, a CVV, a
        # year), then without a short leading one.
        windows = [(0, len(groups))]
        if len(groups) > 1 and groups[-1][1] - groups[-1][0] <= 4:
            windows.append((0, len(groups) - 1))
        if len(groups) > 1 and groups[0][1] - groups[0][0] <= 4:
            windows.append((1, len(groups)))
        for first, last in windows:
            if not 13 <= sum(b - a for a, b in groups[first:last]) <= 19:
                continue
            # ``\d`` also matches other scripts' decimal digits; compare them as ASCII.
            digits = "".join(
                str(unicodedata.decimal(text[i])) for a, b in groups[first:last] for i in range(a, b)
            )
            if _payment_network_prefix(digits) and luhn_valid(digits):
                yield groups[first][0], groups[last - 1][1]
                break


# Listed in priority order: on a tie (same start, same length) the earlier rule wins.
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
    """Non-overlapping matches of every rule: earliest start, then longest, then priority."""
    found = [
        (start, -(end - start), priority, kind)
        for priority, (kind, finder) in enumerate(_RULES)
        for start, end in finder(shadow)
        if end > start
    ]
    found.sort()
    chosen: list[tuple[int, int, str]] = []
    reach = 0
    for start, negative_length, _, kind in found:
        if start >= reach:
            reach = start - negative_length
            chosen.append((start, reach, kind))
    return chosen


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
        # Two matches can meet inside one original code point that NFKC expanded.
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
