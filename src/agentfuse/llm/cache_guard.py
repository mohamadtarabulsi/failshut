"""Prompt-cache guard: the cached prefix is built only from declared static blocks.

Declaration refuses live data and PII by heuristic; keep live data in ``messages``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from agentfuse.llm.errors import CacheGuardError
from agentfuse.llm.pii import scrub_text
from agentfuse.llm.types import SystemBlock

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
# Case-sensitive, so "may" is no month; "MAY" counts only before a year.
_MONTH = (
    "(?:"
    + "|".join(sorted({*_MONTHS, *(m.upper() for m in _MONTHS)} - {"MAY"}, key=len, reverse=True))
    + r")\.?"
)
# Common currency codes (not exhaustive); TRY counts only after a number.
_CURRENCY_CODES = (
    "USD",
    *("EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "CNY", "CNH", "HKD", "SGD", "SEK", "NOK"),
    *("DKK", "INR", "KRW", "BRL", "MXN", "ZAR", "PLN", "CZK", "HUF", "ILS", "TRY", "TWD", "THB"),
    *("SAR", "AED", "BTC", "ETH"),
)
_ANY_CODE = "|".join(_CURRENCY_CODES)
_WORDLESS_CODES = "|".join(code for code in _CURRENCY_CODES if code != "TRY")
_CODE_AFTER_NUMBER = f"(?:{'|'.join(_CURRENCY_CODES)}|(?i:{_WORDLESS_CODES}))"  # 101.5 USD, 101.5 usd
_CODE_BEFORE_NUMBER = f"(?:{_WORDLESS_CODES})"  # EUR 250
_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_DAY_OR_MONTH = r"(?:0?[1-9]|[12]\d|3[01])"
# Words before a price or account value ("bid 101", "Equity 125000").
_PRICE_WORDS = (
    r"bid|ask|spot|close|mark|settle|price|quote|vwap|nav|equity|balance|cash|pnl|trad(?:ing|es|ed)"
    r"|(?:portfolio|market|account)\s+value"
)
# These also head rules ("Margin: 25%"): after a colon, only an amount counts.
_ACCOUNT_WORDS = (
    r"clos(?:ed|ing)|p&l|p/l|margin|exposure|notional|fill(?:ed|s)?"
    r"|net\s+liq(?:uidation)?(?:\s+value)?|mark[\s-]+to[\s-]+market|(?-i:VaR|VAR)"
)
_QUOTE_WORDS = rf"{_PRICE_WORDS}|{_ACCOUNT_WORDS}"
# Decimal, thousands-separated number, or bare whole number of 2+ digits.
_AMOUNT = r"[-+]?(?:\d[\d,]*\.\d|\d{1,3}(?:,\d{3})+|\d{2,}+(?![,%]|\.\d|\s*[A-Za-z]))"
# These need a decimal: "the last 25 messages" is no price.
_MARKET_WORDS = rf"{_QUOTE_WORDS}|last|rate|yield|mid"
# Optional "(95%)" qualifier and filler words before the value.
_QUALIFIER = r"(?:\s*\([^()\n]{1,20}\))?"
_FILLER = r"(?:\s+(?:price|is|was|at|of|to|now|today|used|rose|fell)\b)*"

_LIVE_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iso_timestamp", re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?")),
    (
        "numeric_date",
        re.compile(
            # 15/01/2026, 01-15-2026, 15.01.2026, 1/15/26, 2026/01/15, 2026.01.15
            rf"\b{_DAY_OR_MONTH}([/.-]){_DAY_OR_MONTH}\1(?:19|20)\d{{2}}\b"
            rf"|\b{_DAY_OR_MONTH}/{_DAY_OR_MONTH}/\d{{2}}\b"
            rf"|\b(?:19|20)\d{{2}}([/.])(?:0?[1-9]|1[0-2])\2{_DAY_OR_MONTH}\b"
        ),
    ),
    (
        "month_date",
        re.compile(
            rf"\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
            rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}(?![A-Za-z])"
            rf"|\b(?:{_MONTH}|MAY\.?)\s+\d{{4}}\b"
        ),
    ),
    (
        "clock_time",
        re.compile(
            r"\b\d{1,2}:\d{2}(?::\d{2})?\s?(?:am|pm|AM|PM|UTC|ET)?\b"
            # 3pm, 9 a.m., 11AM; "3 PM" only after "at", "by" and the like.
            r"|\b\d{1,2}\s?(?:am|pm|a\.m\.|p\.m\.)(?![A-Za-z])"
            r"|\b\d{1,2}(?:AM|PM)\b"
            r"|(?i:\b(?:at|by|until|till|before|after|from|around|since|between)\s+)\d{1,2}\s(?:AM|PM)\b"
        ),
    ),
    ("dollar_amount", re.compile(r"\$\s?\d")),
    (
        "currency_amount",
        re.compile(
            rf"\b{_NUMBER}\s?{_CODE_AFTER_NUMBER}\b|\b{_CODE_BEFORE_NUMBER}\s?-?\d"
            r"|[\u20ac\u00a3\u00a5\u20b9]\s?\d"
        ),
    ),
    (
        "labelled_number",
        re.compile(
            rf"(?i)\b(?:(?:{_PRICE_WORDS}|last|buying power|positions?|holdings?)\b{_QUALIFIER}"
            rf"\s*[:=]\s*[-+]?\d|(?:{_ACCOUNT_WORDS})\b{_QUALIFIER}\s*[:=]\s*{_AMOUNT})"
        ),
    ),
    (
        # "spot is 101.5", "bid 101", or a fill ("300 ACME @ 101.25").
        "market_number",
        re.compile(
            rf"(?i)\b(?:(?:{_MARKET_WORDS})\b{_QUALIFIER}{_FILLER}\s*[:=]?\s*[-+]?\d[\d,]*\.\d"
            rf"|(?:{_QUOTE_WORDS})\b{_QUALIFIER}{_FILLER}\s+[-+]?\d[\d,]*\d"
            r"(?![\d,%]|\.\d|\s*[A-Za-z])"
            r"|\d[\d,]*(?:\.\d+)?\s+(?-i:[A-Z][A-Z0-9.]{0,9})\s*@\s*\d)"
        ),
    ),
    # EURUSD 1.0845, EUR/USD 1.08
    ("currency_pair", re.compile(rf"\b(?:{_ANY_CODE})/?(?:{_ANY_CODE})\b\s*[:=]?\s*\d+\.\d")),
    # Unix time in seconds, milliseconds or microseconds, from 2017 to 2033.
    ("epoch_timestamp", re.compile(r"(?<!\d)(?<!\d\.)1[5-9]\d{8}(?:\d{3}){0,2}(?!\d)(?!\.\d)")),
    ("format_placeholder", re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")),
)
# Every kind ``allow`` may name.
LIVE_DATA_KINDS: frozenset[str] = frozenset(kind for kind, _ in _LIVE_VALUE_PATTERNS)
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


def _allowed_kinds(name: str, allow: Collection[str] | None) -> frozenset[object]:
    """The live-data kinds ``allow`` names: one kind, a collection of them, or ``None``."""
    try:
        allowed: frozenset[object] = frozenset([allow] if isinstance(allow, str) else allow or ())
    except TypeError:
        raise CacheGuardError(f"static block {name!r}: allow must be a collection of kinds") from None
    unknown = sorted(allowed - LIVE_DATA_KINDS, key=repr)
    if unknown:
        raise CacheGuardError(f"static block {name!r} allows unknown live-data kinds: {unknown}")
    return allowed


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

    def declare(
        self,
        name: str,
        text: str,
        *,
        fields: Mapping[str, str] | None = None,
        allow: Collection[str] | None = (),
    ) -> StaticBlock:
        """Declare a static block, optionally rendered from named fields.

        Args:
            name: Block name (lower-case identifier).
            text: Block text; with ``fields`` it is a ``str.format`` template.
            fields: Template values; names and values must not look live.
            allow: Live-data kinds this fixed text may hold, e.g. ``("clock_time",)``.
                Never covers field checks or PII.

        Returns:
            The declared block.

        Raises:
            CacheGuardError: Bad name or ``allow``, live-looking fields, or live data or PII in text.
        """
        if not _NAME_RE.match(name):
            raise CacheGuardError(f"invalid static block name {name!r}")
        if name in self._blocks:
            raise CacheGuardError(f"static block {name!r} already declared")
        allowed = _allowed_kinds(name, allow)
        rendered = text
        if fields is not None:
            bad = _field_name_violations(fields)
            if bad:
                raise CacheGuardError(f"static block {name!r} has live-data fields: {sorted(bad)}")
            bad = _field_value_violations(fields)
            if bad:
                raise CacheGuardError(f"static block {name!r} has live-data field values: {sorted(bad)}")
            rendered = text.format_map(dict(fields))
        findings = [kind for kind in live_data_findings(rendered) if kind not in allowed]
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
