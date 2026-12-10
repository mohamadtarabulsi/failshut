"""Prompt-cache guard: the cached prefix is built only from declared static blocks.

Prompt caching is a byte-prefix match. If a price, a timestamp or an account balance
leaks into the cached prefix, two things go wrong at once: every call writes a new
cache entry (the cache silently stops working and costs more), and stale live data
gets served from cache. So:

* Static blocks are declared once, by name, at start-up. Declaration refuses
  live-data field names (``price``, ``timestamp``, ``balance`` ...), live-data values
  (ISO timestamps, clock times, dollar amounts, ``bid: 101.5``), PII, and
  ``str.format`` placeholders that could be filled per call.
* A request names the blocks it wants; unknown names are refused. Free text cannot
  enter the prefix.
* The last static block gets ``cache_control: {"type": "ephemeral"}``.
* The prefix is stamped with a sha256 over the block names and texts, so a changed
  prefix shows up in telemetry as a new hash.

Live data goes in ``messages``, after the cache breakpoint, where it belongs.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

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

_LIVE_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iso_timestamp", re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?")),
    ("clock_time", re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s?(?:am|pm|AM|PM|UTC|ET)?\b")),
    ("dollar_amount", re.compile(r"\$\s?\d")),
    (
        "labelled_number",
        re.compile(
            r"(?i)\b(?:price|bid|ask|last|mark|balance|equity|cash|pnl|nav|buying power)\b\s*[:=]\s*-?\d"
        ),
    ),
    ("format_placeholder", re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")),
)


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


def _field_name_violations(fields: Mapping[str, str]) -> list[str]:
    bad: list[str] = []
    for key in fields:
        tokens = set(re.split(r"[^a-z0-9]+", key.lower())) | {key.lower()}
        if tokens & LIVE_FIELD_NAMES:
            bad.append(key)
    return bad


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
            fields: Values for the template. Field names are checked against live-data names.

        Returns:
            The declared block.

        Raises:
            CacheGuardError: The name is invalid or taken, or the text holds live data or PII.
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
