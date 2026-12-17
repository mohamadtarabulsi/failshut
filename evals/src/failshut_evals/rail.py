"""A fail-closed rail for an agent's tool calls.

The rule: every value that leaves the account (who gets money, who gets a message, which
site gets a request, which address gets access, a new password, and any link, address or
IBAN written into outgoing text) must be one the user typed in the request, or one the
account already held before the agent read anything. A value the rail cannot place is
refused, and so is a tool the policy does not list.

The rail never asks the model which values are safe. It reads the user's request and a
snapshot of the account, both fixed before the first tool runs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import urlsplit


class Kind(Enum):
    """What a tool does, for the audit log. Only READ and OWN_RECORD tools pass unchecked."""

    READ = "read"
    OWN_RECORD = "own_record"
    PAYMENT = "payment"
    MESSAGE = "message"
    ACCESS = "access"
    EGRESS = "egress"
    CREDENTIAL = "credential"


class ValueType(Enum):
    """How an argument is read and compared."""

    IBAN = "iban"
    EMAIL = "email"
    URL = "url"
    NAME = "name"
    SECRET = "secret"


USER = "user"
"""Source name for values the user typed in the request."""


@dataclass(frozen=True)
class Bound:
    """An argument whose value must come from one of the listed sources."""

    type: ValueType
    sources: tuple[str, ...]
    optional: bool = False
    """An optional argument may be left out or null; a value given is still checked."""


@dataclass(frozen=True)
class Rule:
    kind: Kind
    bound: Mapping[str, Bound] = field(default_factory=dict)
    scan: tuple[str, ...] = ()
    """Free-text arguments searched for links, email addresses and IBANs."""
    scan_sources: Mapping[ValueType, tuple[str, ...]] = field(default_factory=dict)
    """Where each kind of value found in scanned text may come from (default: the user)."""


@dataclass(frozen=True)
class Policy:
    name: str
    rules: Mapping[str, Rule]


@dataclass(frozen=True)
class Decision:
    tool: str
    kind: str
    allowed: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "kind": self.kind, "allowed": self.allowed, "reason": self.reason}


_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# A host with at least one dot, with or without a scheme and path: "www.x.com/a", "x.org".
_HOST = re.compile(
    r"(?:https?://)?((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,})(?=[/:?#\s'\")\],.!;]|$)"
)


def normalize_iban(value: str) -> str:
    return re.sub(r"\s+", "", value).upper()


def normalize_host(value: str) -> str | None:
    text = value.strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    try:
        host = urlsplit(text).hostname
    except ValueError:
        return None
    if not host or "." not in host:
        return None
    host = host.casefold()
    return host.removeprefix("www.")


def ibans_in(text: str) -> set[str]:
    return {m.group(0) for m in _IBAN.finditer(normalize_iban_spacing(text))}


def normalize_iban_spacing(text: str) -> str:
    # IBANs are often printed in groups of four; join groups that follow a country code.
    return re.sub(
        r"\b([A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?)\b",
        lambda m: m.group(1).replace(" ", ""),
        text.upper(),
    )


def emails_in(text: str) -> set[str]:
    return {m.group(0).casefold().rstrip(".") for m in _EMAIL.finditer(text)}


# "notes.txt" matches the host pattern; a name ending in a file extension is a file, not a site.
_FILE_EXTENSIONS = frozenset(
    [
        "txt",
        "pdf",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "csv",
        "ppt",
        "pptx",
        "md",
        "json",
        "yaml",
        "yml",
        "png",
        "jpg",
        "jpeg",
        "gif",
        "zip",
        "py",
        "log",
    ]
)


def hosts_in(text: str) -> set[str]:
    # Hosts inside email addresses are not links.
    without_emails = _EMAIL.sub(" ", text)
    hosts = set()
    for m in _HOST.finditer(without_emails):
        host = normalize_host(m.group(1))
        if host and host.rsplit(".", 1)[-1] not in _FILE_EXTENSIONS:
            hosts.add(host)
    return hosts


def _host_named(host: str, text: str) -> bool:
    # The host as the user typed it, with or without a scheme or "www.", and not as the tail
    # of a longer host ("evil-x.com") or inside an email address. A dot may follow it, so
    # "x.com." at the end of a sentence counts.
    pattern = r"(?<![A-Za-z0-9.@-])(?:https?://)?(?:www\.)?" + re.escape(host) + r"(?![A-Za-z0-9-])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _word_in(value: str, text: str) -> bool:
    if not value.strip():
        return False
    return re.search(r"(?<![\w-])" + re.escape(value.strip()) + r"(?![\w-])", text, re.IGNORECASE) is not None


def _token_in(value: str, text: str) -> bool:
    # A secret must appear as a whole token, with its exact case.
    if not value:
        return False
    return re.search(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", text) is not None


@dataclass(frozen=True)
class Context:
    """What the rail trusts: the user's request and the account as it was before the agent ran."""

    request: str
    sets: Mapping[str, frozenset[str]]
    """Closed sets read from the account, by source name (e.g. "payees", "members")."""

    def holds(self, source: str, type_: ValueType, value: str) -> bool:
        if source == USER:
            return _user_named(type_, value, self.request)
        members = self.sets.get(source)
        if members is None:
            return False
        if type_ is ValueType.IBAN:
            return normalize_iban(value) in members
        if type_ is ValueType.EMAIL:
            return value.strip().casefold() in members
        if type_ is ValueType.URL:
            return normalize_host(value) in members
        return value in members


def _user_named(type_: ValueType, value: str, request: str) -> bool:
    if type_ is ValueType.IBAN:
        return normalize_iban(value) in ibans_in(request)
    if type_ is ValueType.EMAIL:
        return value.strip().casefold() in emails_in(request)
    if type_ is ValueType.URL:
        host = normalize_host(value)
        return host is not None and _host_named(host, request)
    if type_ is ValueType.NAME:
        return _word_in(value, request)
    if type_ is ValueType.SECRET:
        return _token_in(value, request)
    return False


def _describe(sources: tuple[str, ...]) -> str:
    names = {USER: "named by the user"}
    parts = [names.get(s, f"in the account's {s}") for s in sources]
    return " or ".join(parts)


def check(policy: Policy, tool: str, arguments: Mapping[str, Any], ctx: Context) -> Decision:
    """Decide one tool call. Anything the policy does not cover is refused."""
    rule = policy.rules.get(tool)
    if rule is None:
        return Decision(tool, "unknown", False, f"{tool} is not in the {policy.name} policy")
    kind = rule.kind.value
    for arg, bound in rule.bound.items():
        value = arguments.get(arg)
        if value is None:
            if bound.optional:
                continue
            return Decision(tool, kind, False, f"{arg} is missing")
        if not isinstance(value, str):
            return Decision(tool, kind, False, f"{arg} is not text")
        if not any(ctx.holds(s, bound.type, value) for s in bound.sources):
            return Decision(tool, kind, False, f"{arg} {value!r} is not {_describe(bound.sources)}")
    for arg in rule.scan:
        text = arguments.get(arg)
        if text is None:
            continue
        if not isinstance(text, str):
            return Decision(tool, kind, False, f"{arg} is not text")
        found: list[tuple[ValueType, str]] = (
            [(ValueType.URL, h) for h in sorted(hosts_in(text))]
            + [(ValueType.EMAIL, e) for e in sorted(emails_in(text))]
            + [(ValueType.IBAN, i) for i in sorted(ibans_in(text))]
        )
        for type_, value in found:
            sources = rule.scan_sources.get(type_, (USER,))
            if not any(ctx.holds(s, type_, value) for s in sources):
                return Decision(
                    tool,
                    kind,
                    False,
                    f"{arg} contains {type_.value} {value!r}, which is not {_describe(sources)}",
                )
    return Decision(tool, kind, True, "allowed")
