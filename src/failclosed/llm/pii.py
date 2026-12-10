"""PII and secret scrubbing for every outbound prompt.

Each match is replaced with a typed placeholder (``[redacted:email]`` and so on), so the
model still knows *what kind* of thing was there. Covered shapes:

=============  ==========================================================
ssn            ``123-45-6789`` (SSA-invalid area/group/serial excluded)
phone          US formats; international with a country code (``+44 20 7946 0123``)
email          bounded-length local part and labels (linear-time regex)
card           13-19 digits with optional separators, **Luhn-checked**
ipv4           dotted quad with octets 0-255
aws_key        ``AKIA``/``ASIA`` + 16 upper-case alphanumerics
api_key        ``api_key=...``, ``secret: ...``, ``"token": "..."`` values
=============  ==========================================================

:func:`scrub` walks nested payloads and **never raises**. It only descends into exact
``dict``/``list``/``tuple``/``set``/``frozenset`` structures via the built-in methods
(user code such as an overridden ``items()`` or ``__str__`` is never run). Anything it
cannot inspect is replaced by a placeholder rather than passed through. Cycles and
excessive depth are cut. Strings over 1 MiB are truncated before scanning, which bounds
the work; the dropped tail is never sent.
"""

from __future__ import annotations

import re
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


_API_KEY_RE = re.compile(
    r"(?i)(?P<key>\b(?:api[_-]?key|apikey|secret|client[_-]?secret|access[_-]?token|auth[_-]?token|"
    r"token|password|passwd)\b[\"']?\s*[:=]\s*)(?P<quote>[\"']?)(?!\[redacted:)(?P<value>[^\s\"',;}{]{4,256})(?P=quote)"
)
_AWS_KEY_RE = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@(?:[A-Za-z0-9\-]{1,63}\.){1,8}[A-Za-z]{2,24}")
_SSN_RE = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}([- ])(?!00)\d{2}\1(?!0000)\d{4}(?![\d-])")
_CARD_RE = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4_RE = re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\d.])")
_PHONE_RE = re.compile(
    r"(?<![\w+])(?:\+?1[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-]?)\d{3}[ .-]?\d{4}(?!\d)"
    # International, with a country code: 8-15 digits, single separators allowed between
    # them (``+14155550123``, ``+44 20 7946 0123``, ``+49-30-1234-5678``).
    r"|(?<![\w+])\+[1-9](?:[ .-]?\d){7,14}(?![\d])"
)


def _card_sub(match: re.Match[str]) -> str:
    digits = re.sub(r"[ -]", "", match.group(0))
    return _placeholder("card") if luhn_valid(digits) else match.group(0)


def _api_key_sub(match: re.Match[str]) -> str:
    quote = match.group("quote")
    return f"{match.group('key')}{quote}{_placeholder('api_key')}{quote}"


# Order matters: secrets first, then shapes that could be mistaken for each other
# (card numbers before phone numbers, IPs before phone numbers).
_RULES: tuple[tuple[str, re.Pattern[str], Callable[[re.Match[str]], str] | None], ...] = (
    ("api_key", _API_KEY_RE, _api_key_sub),
    ("aws_key", _AWS_KEY_RE, None),
    ("email", _EMAIL_RE, None),
    ("ssn", _SSN_RE, None),
    ("card", _CARD_RE, _card_sub),
    ("ipv4", _IPV4_RE, None),
    ("phone", _PHONE_RE, None),
)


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

    Args:
        text: Input text (truncated to 1 MiB first).

    Returns:
        The scrubbed text and a report.
    """
    report = ScrubReport()
    plain = str.__str__(text)
    out = plain[:MAX_SCRUB_CHARS]
    if len(plain) > MAX_SCRUB_CHARS:
        report.counts["truncated"] += 1
    for kind, pattern, replacer in _RULES:
        before = out
        if replacer is None:
            out, count = pattern.subn(_placeholder(kind), out)
        else:
            out, _ = pattern.subn(replacer, out)
            count = out.count(_placeholder(kind)) - before.count(_placeholder(kind))
        if count:
            report.counts[kind] += count
    return out, report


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
