"""Prompt-cache guard: the cached prefix is built only from declared static blocks.

Prompt caching is a byte-prefix match. If a price, a timestamp or an account balance
leaks into the cached prefix, two things go wrong at once: every call writes a new
cache entry (the cache silently stops working and costs more), and stale live data
gets served from cache. So:

* Static blocks are declared once, by name, at start-up. Declaration refuses
  live-data field names (``price``, ``timestamp``, ``balance`` ...), template field
  values that read as a number, a date or a time (even ``{"retries": "3"}``: write a
  fixed number into the text instead), live-data text, PII, and ``str.format``
  placeholders that could be filled per call. A block whose fixed text trips a live-data
  pattern on purpose (``US equities trade from 9:30 to 16:00 ET.``) names the kinds it
  may hold, after review: ``declare(..., allow=("clock_time",))``. PII is never allowed.
* A request names the blocks it wants; unknown names are refused. Free text cannot
  enter the prefix.
* The last static block gets ``cache_control: {"type": "ephemeral"}``.
* The prefix is stamped with a sha256 over the block names and texts, so a changed
  prefix shows up in telemetry as a new hash.

The live-data check on text is a heuristic, not a proof: a set of patterns for some
common ways live values are written. Among others it refuses ISO and numeric dates
(``2026-01-15``, ``01/15/2026``, ``15.01.2026``), dates with month names
(``Jan 15 2026``, ``15 January``), clock times (``14:30``, ``3pm``, ``at 3 PM``),
amounts with a currency symbol or a currency code (``$12``, ``101.5 USD``, ``EUR 250``,
``BTC 97000.50``), currency pairs with a rate (``EURUSD 1.0845``), epoch timestamps
(``1733832000``), and market and account words with a value (``Spot: 101.5``,
``last close 99.2``, ``bid 101``, ``NAV 101.25``, ``balance 25,000.00``,
``trading at 101.25``, ``Positions: 300 ACME``, ``Unrealized P&L: -1,250.50``,
``Margin used: 45,000.00``, ``VaR (95%): 125,000``, ``ACME closed at 101.25``,
``net liquidation 125,430.12``), and a fill written with ``@`` (``300 ACME @ 101.25``).
Plenty of live data still passes: a bare number (``101.5``), a percentage on its own, a
ticker and a price (``ACME 101.25``), greeks, volumes and open interest
(``Delta 0.45``), a value in words (``ninety-nine and a quarter``) or in a layout the
patterns do not know. Some harmless text is refused too (``Ask 10.``, ``1/2/10``,
``Fees are $0.65 per contract.``, an example fill such as ``buy 100 ACME @ 10``, which
reads as ``market_number``); declare such a block with the kinds it may hold in
``allow``. Margin, exposure, notional, fills, P&L and VaR after a colon count only before
an amount (``Margin: 45,000.00``), so a rule (``Margin: 25% of the position value``) is
not refused. The PII check cannot be allowed, so text the scrubber mistakes for PII (a
list of strike prices that reads as a phone number, ``Secret: never share it.``) must be
reworded; the error names the kind. Declaration guards against accidents; it does not
prove a block is static. Keep live data in ``messages``, after the cache breakpoint,
where it belongs.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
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
# Title case and upper case only, so the verb "may" in an instruction is not a month. Upper
# case MAY is left out too ("Step 2 MAY be skipped"); it counts only before a year.
_MONTH = (
    "(?:"
    + "|".join(sorted({*_MONTHS, *(m.upper() for m in _MONTHS)} - {"MAY"}, key=len, reverse=True))
    + r")\.?"
)
# ISO 4217 codes of widely traded currencies, and two common crypto-asset tickers
# (illustrative, not exhaustive). TRY is also an English word, so it counts only after a
# number.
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
# Words that come before a quoted price or an account value. Any of them with a decimal
# number is live data; the first group also with a whole number of two or more digits
# ("bid 101", "Equity 125000"). "Last", "rate", "yield" and "mid" with a whole number read
# as instructions ("the last 25 messages", "until mid 2027"). A whole number followed by a
# percent sign is a percentage ("filled to 100%"), not a value.
_PRICE_WORDS = (
    r"bid|ask|spot|close|mark|settle|price|quote|vwap|nav|equity|balance|cash|pnl|trad(?:ing|es|ed)"
    r"|(?:portfolio|market|account)\s+value"
)
# Account words that also head rules ("Margin: 25% of the position value", "Maximum
# exposure: 5 positions", "Notional: 2 decimal places"): after a colon they count only
# before an amount, not before any digit.
_ACCOUNT_WORDS = (
    r"clos(?:ed|ing)|p&l|p/l|margin|exposure|notional|fill(?:ed|s)?"
    r"|net\s+liq(?:uidation)?(?:\s+value)?|mark[\s-]+to[\s-]+market|(?-i:VaR|VAR)"
)
_QUOTE_WORDS = rf"{_PRICE_WORDS}|{_ACCOUNT_WORDS}"
# An amount: a decimal, a number with thousands separators, or a whole number of two or
# more digits that no other digit, percent sign or word follows.
_AMOUNT = r"[-+]?(?:\d[\d,]*\.\d|\d{1,3}(?:,\d{3})+|\d{2,}+(?![,%]|\.\d|\s*[A-Za-z]))"
_MARKET_WORDS = rf"{_QUOTE_WORDS}|last|rate|yield|mid"
# Between a market word and its value: a qualifier in parentheses ("VaR (95%): 125,000")
# and filler words ("P&L today: +3,400.00", "Margin used: 45,000.00", "yield rose to 4.25").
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
            # An hour and am/pm with no minutes: 3pm, 9 a.m., 11AM. Upper case after a space
            # only after a word that introduces a time ("at 3 PM", not "to 1 PM on the team").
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
        # A market word and a number: "last close 99.2", "spot is 101.5", "Rate: 4.25%",
        # "bid 101". A whole number followed by a word ("ask 2 questions") is an instruction.
        # Also a quantity, a ticker and a price after "@" ("300 ACME @ 101.25").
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
# Every kind live_data_findings can report, and so every kind ``allow`` may name.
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
            fields: Values for the template. Names are checked against live-data names;
                a value must be a string that does not read as a number, a date or a time.
            allow: Live-data kinds (from :data:`LIVE_DATA_KINDS`) this block's text may
                hold, after a review that it is fixed text: ``("clock_time",)`` for
                ``US equities trade from 9:30 to 16:00 ET.`` ``None`` allows none. Field
                names, field values and PII are checked whatever it says.

        Returns:
            The declared block.

        Raises:
            CacheGuardError: The name is invalid or taken, ``allow`` is not a collection of
                kinds or names an unknown kind, a field name or value looks live, or the
                text holds live data that ``allow`` does not name, or PII.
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
