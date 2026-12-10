"""PII scrubbing: one case per pattern, plus payloads built to break a scrubber.

Secret-shaped test values are assembled at runtime so the repository itself holds none.
"""

from decimal import Decimal

import pytest

from failclosed.llm.pii import MAX_DEPTH, MAX_SCRUB_CHARS, luhn_valid, scrub, scrub_text

VISA_TEST = "4111" + "1111" * 3  # the standard Luhn-valid test card number
AWS_SHAPED = "AKIA" + "TESTONLY" + "0" * 8


@pytest.mark.parametrize(
    ("text", "expected", "kind"),
    [
        ("ssn 123-45-6789 on file", "ssn [redacted:ssn] on file", "ssn"),
        ("call (555) 010-0199 today", "call [redacted:phone] today", "phone"),
        ("intl +442079460123 ok", "intl [redacted:phone] ok", "phone"),
        ("ring +44 20 7946 0123 today", "ring [redacted:phone] today", "phone"),
        ("fax +49-30-1234-5678.", "fax [redacted:phone].", "phone"),
        ("mail ops.team+alerts@example.com now", "mail [redacted:email] now", "email"),
        (
            f"card {VISA_TEST[:4]} {VISA_TEST[4:8]} {VISA_TEST[8:12]} {VISA_TEST[12:]}",
            "card [redacted:card]",
            "card",
        ),
        ("from 192.0.2.44:8080", "from [redacted:ipv4]:8080", "ipv4"),
        (f"key {AWS_SHAPED} leaked", "key [redacted:aws_key] leaked", "aws_key"),
        ("api_key=" + "q" * 6 + "Zr9", "api_key=[redacted:api_key]", "api_key"),
        ('{"token": "' + "t" * 5 + '42"}', '{"token": "[redacted:api_key]"}', "api_key"),
    ],
    # Explicit ids: the default ids would copy the key-shaped samples into pytest's cache.
    ids=[
        "ssn",
        "phone-us",
        "phone-intl",
        "phone-intl-spaced",
        "phone-intl-dashed",
        "email",
        "card",
        "ipv4",
        "aws-key",
        "api-key",
        "api-key-json",
    ],
)
def test_each_pattern_gets_a_typed_placeholder(text: str, expected: str, kind: str) -> None:
    out, report = scrub_text(text)
    assert out == expected
    assert report.counts[kind] == 1


@pytest.mark.parametrize(
    "text",
    [
        "4111 1111 1111 1112",  # fails Luhn: an order id, not a card
        "build 999.12.1.1",  # not an IPv4 address
        "ssn-like 000-12-3456",  # invalid SSN area
        "version 1.2.3, 2026 roadmap",
        "score +3 4 5",  # too few digits for a phone number
        "total +12.50 today",
    ],
)
def test_lookalikes_are_left_alone(text: str) -> None:
    assert scrub_text(text) == (text, scrub_text(text)[1])
    assert scrub_text(text)[1].total == 0


def test_luhn() -> None:
    assert luhn_valid(VISA_TEST)
    assert not luhn_valid(VISA_TEST[:-1] + "2")


def test_scrubbing_is_idempotent() -> None:
    once, _ = scrub_text(f"a@example.com api_key={'k' * 9} {VISA_TEST}")
    twice, report = scrub_text(once)
    assert twice == once
    assert report.total == 0


def test_nested_payload_is_copied_and_scrubbed_without_mutation() -> None:
    payload = {
        "user": {"email": "a@example.com", "ids": [1, 2.5, None, True, Decimal("1.1")]},
        "ips": ("192.0.2.1",),
    }
    out, report = scrub(payload)
    assert out == {
        "user": {"email": "[redacted:email]", "ids": [1, 2.5, None, True, Decimal("1.1")]},
        "ips": ("[redacted:ipv4]",),
    }
    assert payload["user"]["email"] == "a@example.com"  # type: ignore[index]
    assert report.counts == {"email": 1, "ipv4": 1}


class Explodes:
    def __str__(self) -> str:
        raise RuntimeError("boom")

    __repr__ = __str__


class LiesAboutClass:
    @property  # type: ignore[misc]
    def __class__(self) -> type:
        raise RuntimeError("payload code ran")


class SneakyDict(dict[str, str]):
    def items(self):  # type: ignore[no-untyped-def,override]
        raise RuntimeError("payload code ran")


class SneakyStr(str):
    __slots__ = ()

    def __str__(self) -> str:
        return "clean"


def test_hostile_payloads_never_raise_and_never_run_payload_code() -> None:
    cyclic: list[object] = ["a@example.com"]
    cyclic.append(cyclic)
    deep: object = "x"
    for _ in range(MAX_DEPTH + 5):
        deep = [deep]
    payload = {
        "explodes": Explodes(),
        "lies": LiesAboutClass(),
        "sneaky": SneakyDict(contact="a@example.com"),
        "str_subclass": SneakyStr("reach me at a@example.com"),
        "bytes": b"a@example.com",
        "cycle": cyclic,
        "deep": deep,
        ("tuple", "key"): "v",
        Explodes(): "object key",
        "set": {"192.0.2.1", 7},
    }
    out, report = scrub(payload)
    assert isinstance(out, dict)
    assert out["explodes"] == out["lies"] == out["bytes"] == "[redacted:unsupported]"
    assert out["sneaky"] == {"contact": "[redacted:email]"}
    assert out["str_subclass"] == "reach me at [redacted:email]"
    assert out["cycle"] == ["[redacted:email]", "[redacted:cycle]"]
    assert out["set"] == {"[redacted:ipv4]", 7}
    assert "[redacted:unsupported_key]" in out
    assert report.counts["too_deep"] == 1
    assert report.counts["cycle"] == 1


def test_oversized_text_is_truncated_and_flagged() -> None:
    out, report = scrub_text("a" * (MAX_SCRUB_CHARS + 10) + " a@example.com")
    assert len(out) == MAX_SCRUB_CHARS
    assert report.counts["truncated"] == 1
