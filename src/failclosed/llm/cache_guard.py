"""Prompt-cache guard: the cached prefix is built only from declared static blocks.

Prompt caching is a byte-prefix match. If a price, a timestamp or an account balance
leaks into the cached prefix, two things go wrong at once: every call writes a new
cache entry (the cache silently stops working and costs more), and stale live data
gets served from cache. So:

* Static blocks are declared once, by name, at start-up. Declaration refuses
  live-data field names (``price``, ``timestamp``, ``balance`` ...), template field
  values that parse as a number or a date, live-data text, PII, and ``str.format``
  placeholders that could be filled per call.
* A request names the blocks it wants; unknown names are refused. Free text cannot
  enter the prefix.
* The last static block gets ``cache_control: {"type": "ephemeral"}``.
* The prefix is stamped with a sha256 over the block names and texts, so a changed
  prefix shows up in telemetry as a new hash.

The live-data check on text is a heuristic: a set of patterns for the usual ways live
values are written. It refuses ISO dates and timestamps, dates with month names
(``Jan 15 2026``, ``15 January``), clock times (``14:30``, ``3pm``), amounts with a
currency symbol or an ISO currency code (``$12``, ``101.5 USD``, ``EUR 250``), and
market words followed by a number (``bid: 101.5``, ``last close 99.2``). Text that says
the same thing in other words (``ninety-nine and a quarter``) passes. Declaration is a
guard against accidents, not a proof that a block is static: keep live data in
``messages``, after the cache breakpoint, where it belongs.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from failclosed.llm.errors import CacheGuardError
from failclosed.llm.pii import scrub_text
from failclosed.llm.types import SystemBlock

_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

LIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "price",
        "prices",
        "bid",
        "ask",
        "last",
        "mark",
        "quote",
        "spot",
        "close",
        "open",
        "high",
        "low",
        "volume",
        "iv",
        "greeks",
        "delta",
        "gamma",
        "theta",
        "vega",
        "timestamp",
        "ts",
        "time",
        "date",
        "datetime",
        "now",
        "asof",
        "as_of",
        "today",
        "balance",
        "cash",
        "equity",
        "buying_power",
        "margin",
        "position",
        "positions",
        "pnl",
        "p_and_l",
        "nav",
        "account",
        "account_state",
        "orders",
        "fills",
        "news",
    }
)

_MONTHS = (
    *("January", "February", "March", "April", "May", "June", "July", "August"),
    *("September", "October", "November", "December"),
    *("Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec"),
)
# Title case and upper case only, so the verb "may" in an instruction is not a month.
_MONTH = "(?:" + "|".join(sorted({*_MONTHS, *(m.upper() for m in _MONTHS)}, key=len, reverse=True)) + r")\.?"
# ISO 4217 codes of widely traded currencies (illustrative, not exhaustive).
_CURRENCY_CODES = (
    "(?:USD|EUR|GBP|JPY|CHF|CAD|AUD|NZD|CNY|CNH|HKD|SGD|SEK|NOK|DKK|INR|KRW|BRL|MXN|ZAR"
    "|PLN|CZK|HUF|ILS|TRY|TWD|THB|SAR|AED)"
)
_NUMBER = r"\d[\d,]*(?:\.\d+)?"

_LIVE_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iso_timestamp", re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?")),
    (
        "month_date",
        re.compile(
            rf"\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
            rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}(?![A-Za-z])"
            rf"|\b{_MONTH}\s+\d{{4}}\b"
        ),
    ),
    (
        "clock_time",
        re.compile(
            r"\b\d{1,2}:\d{2}(?::\d{2})?\s?(?:am|pm|AM|PM|UTC|ET)?\b"
            # An hour with am/pm and no minutes: 3pm, 11 AM, 9 a.m.
            r"|(?i:\b\d{1,2}\s?[ap]\.?m\b)"
        ),
    ),
    ("dollar_amount", re.compile(r"\$\s?\d")),
    (
        "currency_amount",
        re.compile(
            rf"\b{_NUMBER}\s?{_CURRENCY_CODES}\b|\b{_CURRENCY_CODES}\s?-?\d|[\u20ac\u00a3\u00a5\u20b9]\s?\d"
        ),
    ),
    (
        "labelled_number",
        re.compile(
            r"(?i)\b(?:price|bid|ask|last|mark|balance|equity|cash|pnl|nav|buying power)\b\s*[:=]\s*-?\d"
        ),
    ),
    (
        # A market word and a number with no colon: "last close 99.2", "spot is 101.5",
        # "bid 101". A whole number followed by a word ("last 5 messages", "ask 2
        # questions") is an instruction, not a quote.
        "market_number",
        re.compile(
            r"(?i)\b(?:close|last|spot|bid|ask)\b(?:\s+(?:price|is|was|at|of))*\s+[-+]?"
            r"(?:\d[\d,]*\.\d+|\d[\d,]*(?![\d,]|\s*[A-Za-z]))"
        ),
    ),
    ("format_placeholder", re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")),
)
# Numeric date layouts a template value might use, beyond ISO 8601.
_DATE_FORMATS = ("%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%d/%m/%y", "%d.%m.%Y", "%d.%m.%y", "%Y/%m/%d")
_NUMBER_DECORATION = re.compile(r"^[\s+\-\u2212$\u20ac\u00a3\u00a5]+|[\s%]+$|[,_\s]")


@dataclass(frozen=True)
class StaticBlock:
    """A named, validated block of static prompt text."""

    name: str
    text: str


@dataclass(frozen=True)
class CachedPrefix:
    """System blocks ready to send, plus their stable hash."""

    system: tuple[SystemBlock, ...]
    sha256: str | None


def _field_name_violations(fields: Mapping[str, object]) -> list[str]:
    bad: list[str] = []
    for key in fields:
        tokens = set(re.split(r"[^a-z0-9]+", key.lower())) | {key.lower()}
        if tokens & LIVE_FIELD_NAMES:
            bad.append(key)
    return bad


def _is_number(text: str) -> bool:
    try:
        return Decimal(_NUMBER_DECORATION.sub("", text)).is_finite()
    except InvalidOperation:
        return False


def _is_date_or_time(text: str) -> bool:
    stripped = text.strip()
    for parse in (date.fromisoformat, datetime.fromisoformat, time.fromisoformat):
        try:
            parse(stripped)
        except ValueError:
            continue
        return True
    for layout in _DATE_FORMATS:
        try:
            datetime.strptime(stripped, layout)
        except ValueError:
            continue
        return True
    return False


def _field_value_violations(fields: Mapping[str, object]) -> list[str]:
    """Fields whose value is not a string, or reads as a number, a date or a time."""
    return [
        key
        for key, value in fields.items()
        if not isinstance(value, str) or _is_number(value) or _is_date_or_time(value)
    ]


def live_data_findings(text: str) -> list[str]:
    """Return the kinds of live data found in ``text``.

    Args:
        text: Candidate static text.

    Returns:
        Kinds found (empty when clean).
    """
    return [kind for kind, pattern in _LIVE_VALUE_PATTERNS if pattern.search(text)]


class StaticBlockRegistry:
    """Declared static blocks, by name."""

    def __init__(self) -> None:
        """Create an empty registry."""
        self._blocks: dict[str, StaticBlock] = {}

    def declare(self, name: str, text: str, *, fields: Mapping[str, str] | None = None) -> StaticBlock:
        """Declare a static block, optionally rendered from named fields.

        Args:
            name: Block name (lower-case identifier).
            text: Block text; with ``fields`` it is a ``str.format`` template.
            fields: Values for the template. Names are checked against live-data names;
                a value must be a string that does not read as a number, a date or a time.

        Returns:
            The declared block.

        Raises:
            CacheGuardError: The name is invalid or taken, a field name or value looks live,
                or the text holds live data or PII.
        """
        if not _NAME_RE.match(name):
            raise CacheGuardError(f"invalid static block name {name!r}")
        if name in self._blocks:
            raise CacheGuardError(f"static block {name!r} already declared")
        rendered = text
        if fields is not None:
            bad = _field_name_violations(fields)
            if bad:
                raise CacheGuardError(f"static block {name!r} has live-data fields: {sorted(bad)}")
            bad = _field_value_violations(fields)
            if bad:
                raise CacheGuardError(f"static block {name!r} has live-data field values: {sorted(bad)}")
            rendered = text.format_map(dict(fields))
        findings = live_data_findings(rendered)
        if findings:
            raise CacheGuardError(f"static block {name!r} contains live data: {findings}")
        if not rendered.strip():
            raise CacheGuardError(f"static block {name!r} is empty")
        _, report = scrub_text(rendered)
        if report.total:
            raise CacheGuardError(f"static block {name!r} contains PII-like content: {sorted(report.counts)}")
        block = StaticBlock(name=name, text=rendered)
        self._blocks[name] = block
        return block

    def get(self, name: str) -> StaticBlock:
        """Look up a declared block.

        Args:
            name: Block name.

        Returns:
            The block.

        Raises:
            CacheGuardError: The block was never declared.
        """
        block = self._blocks.get(name)
        if block is None:
            raise CacheGuardError(f"static block {name!r} was never declared")
        return block


def build_cached_prefix(registry: StaticBlockRegistry, names: Sequence[str]) -> CachedPrefix:
    """Assemble the cached system prefix from declared blocks only.

    Args:
        registry: Declared blocks.
        names: Block names, in order.

    Returns:
        System blocks with ``cache_control`` on the last one, and the prefix hash
        (``None`` when there are no blocks).

    Raises:
        CacheGuardError: A name is unknown or repeated.
    """
    if len(set(names)) != len(names):
        raise CacheGuardError("a static block is listed twice")
    blocks = [registry.get(name) for name in names]
    if not blocks:
        return CachedPrefix(system=(), sha256=None)
    canonical = json.dumps([[b.name, b.text] for b in blocks], ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    system: list[SystemBlock] = [{"type": "text", "text": b.text} for b in blocks[:-1]]
    system.append({"type": "text", "text": blocks[-1].text, "cache_control": {"type": "ephemeral"}})
    return CachedPrefix(system=tuple(system), sha256=digest)
