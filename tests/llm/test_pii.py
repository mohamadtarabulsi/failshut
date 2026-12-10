"""PII scrubbing: one case per pattern, plus payloads built to break a scrubber.

Secret-shaped test values are assembled at runtime so the repository itself holds none.
"""

import json
import random
import time
from collections import Counter
from decimal import Decimal

import pytest

from failclosed.llm import pii
from failclosed.llm.pii import MAX_DEPTH, MAX_SCRUB_CHARS, luhn_valid, scrub, scrub_text

CARD_TEST = "4111" + "1111" * 3  # the standard Luhn-valid test card number
SECOND_CARD = "55" + "0" * 13 + "4"  # Luhn-valid test numbers of other networks
THIRD_CARD = "6011" + "1111" * 2 + "1117"
AWS_SHAPED = "AKIA" + "TESTONLY" + "0" * 8
AWS_SHAPED_LETTERS = "AKIA" + "TESTONLY" + "ABCDEFGH"
# Fake values in the shapes real credentials take. None is a working key.
LIVE_SHAPED_KEY = "sk_" + "live_" + "51Habcdef" + "GHIJKL0123"
TEST_SHAPED_KEY = "sk_" + "test_" + "Demo0nly" + "NotARealKey0001"
DASHED_KEY = "sk-" + "proj-" + "Abc123def456" + "ghi789jkl"
REPO_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" + "K1l2M3n4O5p6Q7r8"
FINE_GRAINED_TOKEN = "github_" + "pat_" + "11ABCDEFG0123456789" + "_abcdefghij"
BOT_TOKEN = "xoxb-" + "123456789012-" + "abcdefABCDEF"
USER_TOKEN = "xoxp-" + "123456789012-" + "123456789012-" + "abcdef"
CLOUD_SECRET = "Demo0nly" + "/NotARealSecret+" + "abcdefghij0123456789"
PLAIN_PASSWORD = "Tr0ub4dor" + "-and-3"
PASSPHRASE = "correct horse battery staple"
OPAQUE_TOKEN = "0123456789" + "abcdefXYZ"
BASIC_CREDENTIALS = "ZGVtbzpub3Qt" + "YS1wYXNzd29yZA=="  # base64 of an example user:password pair
JWT_SHAPED = ".".join(
    (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "eyJzdWIiOiJBQ0NULURFTU8tMDAwMSJ9",
        "bm90LWEtcmVhbC1zaWduYXR1cmU",
    )
)
FULLWIDTH = str.maketrans(
    "0123456789-@.abcdefghijklmnopqrstuvwxyz",
    "".join(chr(0xFF10 + i) for i in range(10))
    + "\uff0d\uff20\uff0e"
    + "".join(chr(0xFF41 + i) for i in range(26)),
)
ZWSP = "\u200b"  # zero-width space (a format character)
NBSP = "\u00a0"  # no-break space
SHY = "\u00ad"  # soft hyphen (a format character)
EN_DASH = "\u2013"
GROUPS = [CARD_TEST[i : i + 4] for i in range(0, 16, 4)]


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
            f"card {CARD_TEST[:4]} {CARD_TEST[4:8]} {CARD_TEST[8:12]} {CARD_TEST[12:]}",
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
    assert luhn_valid(CARD_TEST)
    assert not luhn_valid(CARD_TEST[:-1] + "2")


def test_scrubbing_is_idempotent() -> None:
    once, _ = scrub_text(f"a@example.com api_key={'k' * 9} {CARD_TEST}")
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


@pytest.mark.parametrize(
    ("text", "expected", "kind"),
    [
        # Key names that end an identifier.
        (
            f"Fix my config:\nPAYMENTS_API_KEY={LIVE_SHAPED_KEY}\n",
            "Fix my config:\nPAYMENTS_API_KEY=[redacted:api_key]\n",
            "api_key",
        ),
        (f"DB_PASSWORD={PLAIN_PASSWORD}", "DB_PASSWORD=[redacted:api_key]", "api_key"),
        (f"GITHUB_TOKEN={REPO_TOKEN}", "GITHUB_TOKEN=[redacted:api_key]", "api_key"),
        (f"aws_secret_access_key = {CLOUD_SECRET}", "aws_secret_access_key = [redacted:api_key]", "api_key"),
        (f"X-Api-Key: {OPAQUE_TOKEN}", "X-Api-Key: [redacted:api_key]", "api_key"),
        # Quoted values may contain spaces and escaped quotes.
        (f'{{"password": "{PASSPHRASE}"}}', '{"password": "[redacted:api_key]"}', "api_key"),
        (f"password: '{PASSPHRASE}'", "password: '[redacted:api_key]'", "api_key"),
        (
            f"export POSTGRES_PASSWORD='{PASSPHRASE}'",
            "export POSTGRES_PASSWORD='[redacted:api_key]'",
            "api_key",
        ),
        (
            f'{{"secret": "ab\\"cd {PLAIN_PASSWORD}", "user": "demo"}}',
            '{"secret": "[redacted:api_key]", "user": "demo"}',
            "api_key",
        ),
        (f'password: "{PLAIN_PASSWORD} and more', 'password: "[redacted:api_key] and more', "api_key"),
        # Card numbers with other separators, or with a letter or dash before them.
        (f"card {ZWSP.join(GROUPS)} ok", "card [redacted:card] ok", "card"),
        (f"card {NBSP.join(GROUPS)} ok", "card [redacted:card] ok", "card"),
        (f"card {EN_DASH.join(GROUPS)} ok", "card [redacted:card] ok", "card"),
        (f"card {CARD_TEST.translate(FULLWIDTH)} ok", "card [redacted:card] ok", "card"),
        (f"INV-{CARD_TEST}", "INV-[redacted:card]", "card"),
        (f"ref X{CARD_TEST} ok", "ref X[redacted:card] ok", "card"),
        (f"card {' '.join(GROUPS)} 12/28", "card [redacted:card] 12/28", "card"),
        (f"card {' '.join(GROUPS)} 123", "card [redacted:card] 123", "card"),
        ("card 3782 822463 10005", "card [redacted:card]", "card"),
        # SSNs and emails with invisible or fullwidth characters.
        (f"ssn 123-45{ZWSP}-6789 on file", "ssn [redacted:ssn] on file", "ssn"),
        (f"ssn 123{NBSP}45{NBSP}6789 on file", "ssn [redacted:ssn] on file", "ssn"),
        (f"ssn {'123-45-6789'.translate(FULLWIDTH)} on file", "ssn [redacted:ssn] on file", "ssn"),
        (f"mail jane{ZWSP}@example.com now", "mail [redacted:email] now", "email"),
        (f"mail {'jane@example.com'.translate(FULLWIDTH)} now", "mail [redacted:email] now", "email"),
        (f"mail jane@exam{SHY}ple.com now", "mail [redacted:email] now", "email"),
        # Credentials in headers, JWTs and prefixed tokens.
        (
            f"Authorization: Bearer {JWT_SHAPED}",
            "Authorization: Bearer [redacted:auth_header]",
            "auth_header",
        ),
        (
            f"Authorization: Basic {BASIC_CREDENTIALS}",
            "Authorization: Basic [redacted:auth_header]",
            "auth_header",
        ),
        (
            f"curl -H 'Authorization: Bearer {OPAQUE_TOKEN}' https://localhost/v1",
            "curl -H 'Authorization: Bearer [redacted:auth_header]' https://localhost/v1",
            "auth_header",
        ),
        (f"Authorization: {OPAQUE_TOKEN}", "Authorization: [redacted:auth_header]", "auth_header"),
        (f"send bearer {OPAQUE_TOKEN} with it", "send bearer [redacted:auth_header] with it", "auth_header"),
        (f"session {JWT_SHAPED} expired", "session [redacted:jwt] expired", "jwt"),
        (f"the key {DASHED_KEY} leaked", "the key [redacted:secret_token] leaked", "secret_token"),
        (f"the key {LIVE_SHAPED_KEY} leaked", "the key [redacted:secret_token] leaked", "secret_token"),
        (f"the key {TEST_SHAPED_KEY} leaked", "the key [redacted:secret_token] leaked", "secret_token"),
        (f"clone with {REPO_TOKEN} today", "clone with [redacted:secret_token] today", "secret_token"),
        (
            f"clone with {FINE_GRAINED_TOKEN} today",
            "clone with [redacted:secret_token] today",
            "secret_token",
        ),
        (f"bot {BOT_TOKEN} posts", "bot [redacted:secret_token] posts", "secret_token"),
        (f"user {USER_TOKEN} posts", "user [redacted:secret_token] posts", "secret_token"),
    ],
    # Explicit ids: the default ids would copy the key-shaped samples into pytest's cache.
    ids=[
        "key-identifier-prefix",
        "key-db-password",
        "key-repo-token-variable",
        "key-cloud-secret-variable",
        "key-header",
        "key-json-quoted-spaces",
        "key-yaml-single-quoted",
        "key-shell-single-quoted",
        "key-json-escaped-quote",
        "key-unclosed-quote",
        "card-zero-width-separators",
        "card-no-break-spaces",
        "card-en-dashes",
        "card-fullwidth-digits",
        "card-after-dash",
        "card-after-letter",
        "card-then-expiry",
        "card-then-cvv",
        "card-15-digit",
        "ssn-zero-width",
        "ssn-no-break-spaces",
        "ssn-fullwidth",
        "email-zero-width",
        "email-fullwidth",
        "email-soft-hyphen",
        "auth-bearer-jwt",
        "auth-basic",
        "auth-curl-header",
        "auth-no-scheme",
        "bearer-alone",
        "jwt",
        "token-dashed-key",
        "token-live-key",
        "token-test-key",
        "token-repo",
        "token-fine-grained",
        "token-bot",
        "token-user",
    ],
)
def test_common_real_world_forms_are_redacted(text: str, expected: str, kind: str) -> None:
    out, report = scrub_text(text)
    assert out == expected
    assert report.counts == {kind: 1}


def test_text_outside_redactions_is_sent_exactly_as_written() -> None:
    # Fullwidth letters, no-break and zero-width spaces, combining marks and emoji stay
    # untouched; only the email (with a zero-width space inside it) is replaced.
    before = f"\uff2e\uff4f\uff54\uff45\uff1a{NBSP}cafe\u0301 {ZWSP}reach "
    after = f" \u2014 merci \U0001f600 {'x'.translate(FULLWIDTH)}{ZWSP}"
    out, report = scrub_text(f"{before}jane{ZWSP}@example.com{after}")
    assert out == f"{before}[redacted:email]{after}"
    assert report.counts == {"email": 1}


@pytest.mark.parametrize(
    "text",
    [
        "The quarterly report is due on Friday; please review the totals and reply by noon.",
        "Order ORD-2026-000123 shipped; order 123456789 is pending, invoice INV-0042 is paid.",
        "Run at 2026-01-15T14:30:00Z and again on 2026-01-16 at 09:15:00.",
        "Window 2026-01-01 2026-01-09 is closed.",  # two dates whose digits pass Luhn
        "Logged at 1767225600009 ms, or 1767225600000008 us.",  # epoch values that pass Luhn
        "Revenue for 2023 2024 2025 2026 rose.",  # years whose digits pass Luhn
        "Ratio 0.4111111111111111 and 4111111111111111.5 are measurements.",
        "Prices: $1,234.56, 99.95 USD, EUR 1.234,50, 12.5% off.",
        "Set max_tokens=1024; the reply used tokens: 512 and token_count: 1536.",
        "Bearer tokens are described in RFC 6750. Basic authentication is weaker.",
        "The secret sauce is patience; the password policy needs twelve characters.",
        "DB_PASSWORD=\nDB_USER=demo",  # an empty value never swallows the next line
        "Request 550e8400-e29b-41d4-a716-446655440000 finished in 1.5 s.",
        "Account ACCT-DEMO-0001 uses release v1.2.3 from 2026.",
        "cache_token = None; password=None",
        "def ask(prompt='Password: ', stream=None):",
        "authorization: the header value, checked first.",
    ],
    ids=[
        "prose",
        "order-ids",
        "iso-dates",
        "date-pair",
        "epoch-timestamps",
        "year-list",
        "decimal-fractions",
        "prices",
        "token-counts",
        "auth-scheme-names",
        "secret-words-in-prose",
        "empty-env-value",
        "uuid",
        "ids-and-versions",
        "literal-values",
        "quote-closing-elsewhere",
        "authorization-in-prose",
    ],
)
def test_ordinary_text_passes_through_unchanged(text: str) -> None:
    out, report = scrub_text(text)
    assert out == text
    assert report.total == 0


def test_every_new_kind_is_idempotent() -> None:
    once, first = scrub_text(
        f"PAYMENTS_API_KEY={LIVE_SHAPED_KEY} Authorization: Bearer {OPAQUE_TOKEN} {JWT_SHAPED} "
        f'{DASHED_KEY} {{"password": "{PASSPHRASE}"}} INV-{CARD_TEST}'
    )
    assert set(first.counts) == {"api_key", "auth_header", "jwt", "secret_token", "card"}
    twice, second = scrub_text(once)
    assert twice == once
    assert second.total == 0


def _with_check_digit(body: str) -> str:
    """``body`` and the digit that makes it Luhn-valid."""
    return next(body + digit for digit in "0123456789" if luhn_valid(body + digit))


def _spaced(number: str) -> str:
    return " ".join(number[index : index + 4] for index in range(0, len(number), 4))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"cards: {CARD_TEST} {SECOND_CARD} {THIRD_CARD}",
            "cards: [redacted:card] [redacted:card] [redacted:card]",
        ),
        (" ".join([_spaced(CARD_TEST)] * 5), " ".join(["[redacted:card]"] * 5)),
        (f"ACCT 12345678 {CARD_TEST}", "ACCT 12345678 [redacted:card]"),
        (f"ref 5678 {_spaced(CARD_TEST)}", "ref 5678 [redacted:card]"),
        (f"Jane 555-123-4567 {CARD_TEST} exp 12/28", "Jane [redacted:phone] [redacted:card] exp 12/28"),
        (f"{_spaced(CARD_TEST)} 555-123-4567", "[redacted:card] [redacted:phone]"),
        (f"{_spaced(SECOND_CARD)} 0828 737", "[redacted:card] 0828 737"),
        (f"card {CARD_TEST} 1228 123", "card [redacted:card] 1228 123"),
        (f"card {_spaced(CARD_TEST)} 12 28", "card [redacted:card] 12 28"),
        (f"card {' '.join(CARD_TEST)} exp 1 2 2 8", "card [redacted:card] exp 1 2 2 8"),
    ],
    ids=[
        "three-cards",
        "five-spaced-cards",
        "after-account-number",
        "after-four-digit-group",
        "after-phone",
        "before-phone",
        "then-expiry-and-cvv-spaced",
        "then-expiry-and-cvv",
        "then-month-and-year",
        "one-digit-at-a-time",
    ],
)
def test_cards_next_to_other_numbers_are_found(text: str, expected: str) -> None:
    out, report = scrub_text(text)
    assert out == expected
    assert report.counts["card"] == expected.count("[redacted:card]")


@pytest.mark.parametrize(
    "body",
    ["220000000000000", "220400000000000", "810000000000000", "820000000000000", "979200000000000"],
    ids=["2200", "2204", "81", "82", "9792"],
)
def test_cards_of_networks_outside_the_common_ranges_are_found(body: str) -> None:
    out, report = scrub_text(f"pay with {_spaced(_with_check_digit(body))} today")
    assert out == "pay with [redacted:card] today"
    assert report.counts == {"card": 1}


def test_a_fifteen_digit_card_starting_with_one_is_found() -> None:
    out, report = scrub_text(f"ticket card {_with_check_digit('1' + '0' * 13)}")
    assert out == "ticket card [redacted:card]"
    assert report.counts == {"card": 1}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"123-45-6789 {_spaced(CARD_TEST)}", "[redacted:ssn]"),
        (f"+1 {_spaced(CARD_TEST)}", "[redacted:phone]"),
        (f"x@example.{LIVE_SHAPED_KEY}", "[redacted:email]"),
    ],
    ids=["ssn-then-card", "country-code-then-card", "email-then-key"],
)
def test_overlapping_matches_are_merged_not_dropped(text: str, expected: str) -> None:
    assert scrub_text(text)[0] == expected


FRAGMENTS = [
    CARD_TEST,
    _spaced(CARD_TEST),
    SECOND_CARD,
    "555-123-4567",
    "(555) 010-0199",
    "+44 20 7946 0123",
    "10.0.0.1",
    "192.0.2.44",
    "123-45-6789",
    "jane@example.com",
    AWS_SHAPED,
    LIVE_SHAPED_KEY,
    REPO_TOKEN,
    JWT_SHAPED,
    f"api_key={OPAQUE_TOKEN}",
    f"Authorization: Bearer {OPAQUE_TOKEN}",
    "2026-01-15",
    "1.5",
    "INV",
    "x",
    "1",
    "42",
    "0828",
]
GLUES = ["", " ", "  ", ".", "-", "@", "_", "\n", ": ", "=", ZWSP, NBSP, "+1 "]


def test_every_match_of_every_rule_lies_inside_a_redaction() -> None:
    rng = random.Random(20261210)
    for _ in range(3000):
        parts = rng.choices(FRAGMENTS, k=rng.randint(2, 5))
        glues = rng.choices(GLUES, k=len(parts))
        text = "".join(glue + part for glue, part in zip(glues, parts, strict=True))
        spans = pii._redactions(text)
        for shadow in pii._shadows(text):
            for kind, finder in pii._RULES:
                for start, end in finder(shadow.text):
                    first, stop = shadow.original_span(start, end)
                    assert any(lo <= first and stop <= hi for lo, hi, _ in spans), (kind, text)


@pytest.mark.parametrize(
    "text",
    [
        f'{{"accessToken": "{OPAQUE_TOKEN}"}}',
        f'{{"clientSecret": "{CLOUD_SECRET}"}}',
        f"authToken={OPAQUE_TOKEN}",
        f"refreshToken: {OPAQUE_TOKEN}",
        f"dbPassword={PLAIN_PASSWORD}",
        f"repoToken={REPO_TOKEN}",
    ],
    ids=["access-token", "client-secret", "auth-token", "refresh-token", "db-password", "repo-token"],
)
def test_camel_case_secret_keys_are_redacted(text: str) -> None:
    out, report = scrub_text(text)
    assert report.counts == {"api_key": 1}
    assert "[redacted:api_key]" in out
    for secret in (OPAQUE_TOKEN, CLOUD_SECRET, PLAIN_PASSWORD, REPO_TOKEN):
        assert secret not in out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password:\n  hunter2hunter2", "password:\n  [redacted:api_key]"),
        (
            f"db:\n  token:\n    {OPAQUE_TOKEN}\n  user: demo",
            "db:\n  token:\n    [redacted:api_key]\n  user: demo",
        ),
        (f"secret:\r\n\t'{PASSPHRASE}'\r\n", "secret:\r\n\t'[redacted:api_key]'\r\n"),
    ],
    ids=["yaml-block", "nested-yaml-block", "quoted-crlf"],
)
def test_a_value_on_the_next_indented_line_is_redacted(text: str, expected: str) -> None:
    assert scrub_text(text)[0] == expected


@pytest.mark.parametrize(
    "text",
    [
        "Quantities 100 250 75 300 125 80 60 40 20 10 5 were shipped.",
        "Prices 101 102 103 104 105 106 107 108 are list prices.",
        "Set maxTokens: 1024 and accessTokenTtl: 3600; passwordPolicy: strict.",
        "secret:\n  name: demo-config\n  namespace: payments",
        "Reset your password:\n    Open settings, then sign in again.",
        "password=\nnext line",
        "authorization = base64.decodebytes(raw)",
        "reset_password: enabled",
    ],
    ids=[
        "number-list",
        "price-list",
        "camel-case-settings",
        "yaml-mapping-under-secret",
        "indented-prose",
        "unindented-next-line",
        "authorization-call",
        "enabled-flag",
    ],
)
def test_more_ordinary_text_passes_through_unchanged(text: str) -> None:
    assert scrub_text(text) == (text, scrub_text(text)[1])
    assert scrub_text(text)[1].total == 0


def test_a_ligature_inside_an_email_is_redacted_with_it() -> None:
    assert scrub_text("mail \ufb01nance@example.com now")[0] == "mail [redacted:email] now"


def test_the_shadow_copy_is_never_more_than_twice_the_text() -> None:
    # U+FDFA folds to 18 characters and U+247D to four: both are copied as they are.
    for char in ("\ufdfa", "\u247d", "\ufb03", "\ufb00", ZWSP, "\uff21", NBSP):
        text = f"a{char}b" * 1000
        assert all(len(shadow.text) <= 2 * len(text) for shadow in pii._shadows(text))
    assert [shadow.text for shadow in pii._shadows("\ufdfa\u247d")] == ["\ufdfa\u247d"]


def test_a_megabyte_of_long_folding_code_points_is_scrubbed_quickly() -> None:
    text = "\ufdfa" * MAX_SCRUB_CHARS
    started = time.perf_counter()
    out, report = scrub_text(text)
    assert time.perf_counter() - started < 3.0
    assert out == text
    assert report.total == 0


@pytest.mark.parametrize(
    ("text", "expected", "kind"),
    [
        (f"the{ZWSP}{AWS_SHAPED} was used", f"the{ZWSP}[redacted:aws_key] was used", "aws_key"),
        (f"the\u200d{AWS_SHAPED}", "the\u200d[redacted:aws_key]", "aws_key"),
        (f"call{ZWSP}555-123-4567", f"call{ZWSP}[redacted:phone]", "phone"),
        (f"Total 101.25{ZWSP}{CARD_TEST}", f"Total 101.25{ZWSP}[redacted:card]", "card"),
        (f"ref 2026{ZWSP}{CARD_TEST}", f"ref 2026{ZWSP}[redacted:card]", "card"),
        (f"ref 2026\ufeff{CARD_TEST}\u2060 ok", "ref 2026\ufeff[redacted:card]\u2060 ok", "card"),
        (f"order 300{SHY}177-47-6168", f"order 300{SHY}[redacted:ssn]", "ssn"),
        (f"config{ZWSP}password={PLAIN_PASSWORD}", f"config{ZWSP}password=[redacted:api_key]", "api_key"),
    ],
    ids=[
        "aws-after-zero-width-space",
        "aws-after-zero-width-joiner",
        "phone-after-word",
        "card-after-decimal",
        "card-after-year",
        "card-between-other-format-characters",
        "ssn-after-number",
        "key-after-word",
    ],
)
def test_a_format_character_at_the_edge_of_a_value_does_not_hide_it(
    text: str, expected: str, kind: str
) -> None:
    out, report = scrub_text(text)
    assert out == expected
    assert report.counts == {kind: 1}


def test_a_long_run_of_authorization_keys_is_scrubbed_in_linear_time() -> None:
    text = ("authorization=" * 15_000)[:200_000]
    started = time.perf_counter()
    out, report = scrub_text(text)
    # An illustrative budget: a scan that went back over the run for every key took minutes.
    assert time.perf_counter() - started < 2.0
    assert out == text
    assert report.total == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"Authorization: {OPAQUE_TOKEN}==", "Authorization: [redacted:auth_header]"),
        ("authorization=" + "abc123def456ghi", "authorization=[redacted:auth_header]"),
        ("authorization = base64.decodebytes(raw1234567)", "authorization = base64.decodebytes(raw1234567)"),
    ],
    ids=["padded-token", "token-after-equals", "call"],
)
def test_a_bare_authorization_value_is_a_token_with_only_trailing_padding(text: str, expected: str) -> None:
    assert scrub_text(text)[0] == expected


@pytest.mark.parametrize(
    "text",
    [
        f"API Key: {OPAQUE_TOKEN}",
        f"api key: {OPAQUE_TOKEN}",
        f"Your API key: {OPAQUE_TOKEN}",
        f"Secret Key: {OPAQUE_TOKEN}",
        f"Access Key: {OPAQUE_TOKEN}",
        f"Private Key: {OPAQUE_TOKEN}",
        f"**Password:** {PLAIN_PASSWORD}",
        f"*Password*: {PLAIN_PASSWORD}",
        f"__Password__: {PLAIN_PASSWORD}",
        f"`password`: {PLAIN_PASSWORD}",
        f"DBPassword={PLAIN_PASSWORD}",
        f'"JWTSecret": "{OPAQUE_TOKEN}"',
        f"SMTPPassword: {PLAIN_PASSWORD}",
        f'"HMACSecret": "{OPAQUE_TOKEN}"',
    ],
    ids=[
        "api-key-words",
        "api-key-lower-case-words",
        "api-key-in-a-sentence",
        "secret-key-words",
        "access-key-words",
        "private-key-words",
        "markdown-bold",
        "markdown-italic",
        "markdown-underscores",
        "backticks",
        "acronym-db",
        "acronym-jwt",
        "acronym-smtp",
        "acronym-hmac",
    ],
)
def test_secret_labels_in_words_emphasis_and_acronyms_are_redacted(text: str) -> None:
    out, report = scrub_text(text)
    assert report.counts == {"api_key": 1}
    assert OPAQUE_TOKEN not in out
    assert PLAIN_PASSWORD not in out


@pytest.mark.parametrize(
    "text",
    [
        '{"time": 1733832000, "pnl": "+152340.25"}',
        "Unrealized P&L: +646031.21",
        "Net +1234567.89 USD today",
        "notional 2345678901.38 and ratio 0.2345678901",
        "delta +12345678 lots",
        "Bars at 1733832000, 1733832060 and 1733832120.",
        "client v2.16.15.2 and version 1.2.3.4",
    ],
    ids=[
        "epoch-and-pnl",
        "signed-pnl",
        "signed-amount",
        "decimals",
        "signed-delta",
        "epoch-list",
        "versions",
    ],
)
def test_financial_numbers_are_not_phone_numbers_or_addresses(text: str) -> None:
    out, report = scrub_text(text)
    assert out == text
    assert report.total == 0


@pytest.mark.parametrize(
    "text",
    [
        "+44 20 7946 0123",
        "(555) 123-4567",
        "Phone(555) 123-4567",
        "+44 (0)20 7946 0123",
        "+49 (30) 1234-5678",
        "+14155550123",
        "call 2345678901",
        "call 1-555-123-4567",
    ],
    ids=[
        "intl",
        "us-parens",
        "us-parens-after-word",
        "trunk-prefix",
        "area-in-parens",
        "e164",
        "nanp",
        "us-1",
    ],
)
def test_phone_numbers_are_still_redacted(text: str) -> None:
    out, report = scrub_text(text)
    assert report.counts == {"phone": 1}
    assert not any(char.isdigit() for char in out)


@pytest.mark.parametrize(
    ("text", "expected", "kind"),
    [
        ("SSN-123-45-6789", "SSN-[redacted:ssn]", "ssn"),
        ("ssn:123-45-6789-", "ssn:[redacted:ssn]-", "ssn"),
        ("user jos\u00e9@example.com", "user [redacted:email]", "email"),
        ("user jose\u0301@example.com", "user [redacted:email]", "email"),
        ("mail jane@b\u00fcro.example.com", "mail [redacted:email]", "email"),
        ("contact j\u00fcrgen.m\u00fcller@example.com", "contact [redacted:email]", "email"),
        ("GET /unsubscribe?email=jane%40example.com", "GET /unsubscribe?email=[redacted:email]", "email"),
        (f"password: |\n  {PLAIN_PASSWORD}", "password: |\n  [redacted:api_key]", "api_key"),
        (f"password: >-\n  {PLAIN_PASSWORD}", "password: >-\n  [redacted:api_key]", "api_key"),
    ],
    ids=[
        "ssn-after-label-dash",
        "ssn-then-dash",
        "email-accented-local-part",
        "email-combining-accent",
        "email-accented-subdomain",
        "email-accented-dotted-local-part",
        "email-percent-encoded-at",
        "yaml-literal-block",
        "yaml-folded-block",
    ],
)
def test_more_shapes_of_covered_kinds_are_redacted(text: str, expected: str, kind: str) -> None:
    out, report = scrub_text(text)
    assert out == expected
    assert report.counts == {kind: 1}


@pytest.mark.parametrize(
    "token",
    [
        "whsec_" + "abcdefghijklmnop" + "1234",
        "glpat-" + "abcdefghij" + "1234567890",
        "hf_" + "aBcDeFgHiJ" * 3 + "kLmN",
    ],
    ids=["webhook-secret", "repo-token", "model-hub-token"],
)
def test_more_token_prefixes_are_redacted(token: str) -> None:
    out, report = scrub_text(f"use {token} here")
    assert out == "use [redacted:secret_token] here"
    assert report.counts == {"secret_token": 1}


@pytest.mark.parametrize(
    "text",
    ["order 300-177-47-6168 shipped", "ref 123-45-6789-01", "hf_compute_gradient_norm_for_layers_and_blocks"],
    ids=["ssn-joined-to-digits-before", "ssn-joined-to-digits-after", "identifier-with-token-prefix"],
)
def test_longer_numbers_and_identifiers_are_not_ssns_or_tokens(text: str) -> None:
    assert scrub_text(text) == (text, scrub_text(text)[1])
    assert scrub_text(text)[1].total == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"123-45-6789{DASHED_KEY}", "[redacted:ssn][redacted:secret_token]"),
        (f"{AWS_SHAPED_LETTERS}{_spaced(CARD_TEST)}", "[redacted:aws_key][redacted:card]"),
        (f"10.0.0.1token: {OPAQUE_TOKEN}", "[redacted:ipv4]token: [redacted:api_key]"),
        (
            f"10.0.0.1{AWS_SHAPED_LETTERS}+44 20 7946 0123",
            "[redacted:ipv4][redacted:aws_key][redacted:phone]",
        ),
    ],
    ids=["ssn-then-key", "aws-key-then-card", "ip-then-secret-key", "three-in-a-chain"],
)
def test_values_glued_together_are_all_redacted_in_one_call(text: str, expected: str) -> None:
    once, _ = scrub_text(text)
    assert once == expected
    assert scrub_text(once) == (once, scrub_text(once)[1])
    assert scrub_text(once)[1].total == 0


def test_a_chain_still_growing_after_the_last_scan_is_replaced_whole() -> None:
    # Each value hides the next one until it is redacted, so every scan finds one more.
    text = f"10.0.0.1{AWS_SHAPED_LETTERS}+44 20 7946 0123{AWS_SHAPED_LETTERS}"
    assert pii.MAX_SCRUB_PASSES == 4
    out, report = scrub_text(text)
    assert out == "[redacted:unsettled]"
    assert report.counts["unsettled"] == 1


def test_scrubbing_glued_fragments_twice_changes_nothing() -> None:
    rng = random.Random(20261211)
    for _ in range(2000):
        text = "".join(rng.choices(FRAGMENTS, k=rng.randint(2, 6)))
        once, _ = scrub_text(text)
        twice, report = scrub_text(once)
        assert twice == once, text
        assert report.total == 0, text


def test_whole_numbers_that_read_as_cards_or_phone_numbers_are_scrubbed() -> None:
    payload = {
        "pan": int(CARD_TEST),
        "phone": 2345678901,
        "time": 1733832000,
        "qty": 300,
        "flag": True,
        "ratio": 4111111111111111.0,
        int(CARD_TEST): "keyed by a card",
        "huge": 10**400,
    }
    out, report = scrub(payload)
    assert out == {
        "pan": "[redacted:card]",
        "phone": "[redacted:phone]",
        "time": 1733832000,
        "qty": 300,
        "flag": True,
        "ratio": 4111111111111111.0,
        "[redacted:card]": "keyed by a card",
        "huge": 10**400,
    }
    assert report.counts == {"card": 2, "phone": 1}


# Assembled at runtime: the markers and a base64 body in the shape of a key, not a key.
PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "\n" + "AbCdEfGh+/aB1cD2eF3gH4=="
DASHES = "-" * 5


def _pem(label: str, body: str, newline: str = "\n") -> str:
    return f"{DASHES}BEGIN {label}{DASHES}{newline}{body}{newline}{DASHES}END {label}{DASHES}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"key:\n{_pem('PRIVATE KEY', PEM_BODY)}\nthanks.", "key:\n[redacted:private_key]\nthanks."),
        (_pem("RSA PRIVATE KEY", PEM_BODY), "[redacted:private_key]"),
        (_pem("OPENSSH PRIVATE KEY", PEM_BODY), "[redacted:private_key]"),
        (
            _pem(
                "EC PRIVATE KEY",
                "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF\n\n" + PEM_BODY,
            ),
            "[redacted:private_key]",
        ),
        (_pem("PGP PRIVATE KEY BLOCK", "Version: 1\n\n" + PEM_BODY + "\n=AbCd"), "[redacted:private_key]"),
        (
            '{"pem": "' + _pem("PRIVATE KEY", PEM_BODY.replace("\n", "\\n"), newline="\\n") + '", "n": 1}',
            '{"pem": "[redacted:private_key]", "n": 1}',
        ),
        (
            f"cut off: {DASHES}BEGIN PRIVATE KEY{DASHES}\n{PEM_BODY}, sorry",
            "cut off: [redacted:private_key], sorry",
        ),
    ],
    ids=["pkcs8", "rsa", "openssh", "encrypted-headers", "pgp-block", "json-escaped", "no-end-line"],
)
def test_pem_private_key_blocks_are_redacted_whole(text: str, expected: str) -> None:
    out, report = scrub_text(text)
    assert out == expected
    assert report.counts == {"private_key": 1}


def test_certificates_and_public_keys_are_not_secrets() -> None:
    for label in ("CERTIFICATE", "PUBLIC KEY"):
        text = _pem(label, PEM_BODY)
        assert scrub_text(text) == (text, pii.ScrubReport())


def test_a_megabyte_of_unterminated_pem_markers_is_scrubbed_quickly() -> None:
    for text in (
        f"{DASHES}BEGIN PRIVATE KEY{DASHES}" * (MAX_SCRUB_CHARS // 27),
        f"{DASHES}BEGIN PRIVATE KEY{DASHES}\nA:" + "\\x" * (MAX_SCRUB_CHARS // 2),
    ):
        started = time.perf_counter()
        out, _ = scrub_text(text)
        assert time.perf_counter() - started < 3.0
        assert "PRIVATE KEY" not in out


# --------------------------------------------------------------------------- escaped text

# A random-looking value in the shape of a password, assembled at runtime.
SECRET_VALUE = "Xk9pQ2mZ" + "7vR4tW8y"


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"tool": "read_file", "content": f'API_KEY = "{SECRET_VALUE}"\nDEBUG = false\n'}),
        json.dumps({"tool": "read_file", "content": f'db:\n  password: "{SECRET_VALUE}"\n'}),
        json.dumps({"tool": "read_file", "content": f'export DB_PASSWORD="{SECRET_VALUE}"\n'}),
        json.dumps({"body": json.dumps({"password": SECRET_VALUE, "access_token": SECRET_VALUE})}),
        json.dumps({"body": json.dumps({"body": json.dumps({"client_secret": SECRET_VALUE})})}),
        json.dumps({"src": f'headers = {{"Authorization": "Basic {SECRET_VALUE}"}}'}),
    ],
    ids=["python-file", "yaml-file", "env-file", "json-in-json", "json-in-json-in-json", "auth-header"],
)
def test_secrets_inside_escaped_text_are_redacted(text: str) -> None:
    out, report = scrub_text(text)
    assert SECRET_VALUE not in out
    assert report.total >= 1
    json.loads(out)  # still a JSON document: no escape is left half-removed


@pytest.mark.parametrize(
    ("value", "expected", "kind"),
    [
        (AWS_SHAPED, "[redacted:aws_key]", "aws_key"),
        (JWT_SHAPED, "[redacted:jwt]", "jwt"),
        (REPO_TOKEN, "[redacted:secret_token]", "secret_token"),
        (f"password={PLAIN_PASSWORD}", "password=[redacted:api_key]", "api_key"),
        (
            f"Authorization: Bearer {OPAQUE_TOKEN}",
            "Authorization: Bearer [redacted:auth_header]",
            "auth_header",
        ),
        ("+14155550123", "[redacted:phone]", "phone"),
        ("jane@example.com", "[redacted:email]", "email"),
    ],
    ids=["aws", "jwt", "token", "password", "authorization", "phone", "email"],
)
def test_a_value_at_the_start_of_an_escaped_line_is_redacted(value: str, expected: str, kind: str) -> None:
    # In a JSON string a line break is a backslash and an ``n``: the ``n`` is no word glued
    # to the value.
    out, report = scrub_text(json.dumps({"log": f"line one\n{value}\nline three"}))
    assert json.loads(out) == {"log": f"line one\n{expected}\nline three"}
    assert report.counts == {kind: 1}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"email": "jos\\u00e9@example.com"}', '{"email": "[redacted:email]"}'),
        ('{"email": "\\u7530\\u4e2d@example.com"}', '{"email": "[redacted:email]"}'),
        ('{"email": "jane@d\\u00e9mo.example.com"}', '{"email": "[redacted:email]"}'),
    ],
    ids=["accent", "kanji", "domain"],
)
def test_an_email_with_unicode_escapes_is_redacted_whole(text: str, expected: str) -> None:
    assert scrub_text(text) == (expected, pii.ScrubReport(Counter({"email": 1})))


def test_covered_values_never_survive_one_or_two_levels_of_escaping() -> None:
    # Each value is placed in a line of a file, a log record or a config, which is then
    # carried as a JSON string once or twice (a tool result, JSON inside JSON).
    rng = random.Random(20261213)
    values = [
        (f'API_KEY = "{SECRET_VALUE}"', SECRET_VALUE),
        (f"password: '{SECRET_VALUE}'", SECRET_VALUE),
        (f'{{"client_secret": "{SECRET_VALUE}"}}', SECRET_VALUE),
        (f"Authorization: Basic {BASIC_CREDENTIALS}", BASIC_CREDENTIALS),
        (AWS_SHAPED, AWS_SHAPED[4:]),
        (REPO_TOKEN, REPO_TOKEN[4:]),
        (JWT_SHAPED, JWT_SHAPED.split(".")[1]),
        ("jane.o'reilly@example.com", "reilly@example"),
        (_spaced(CARD_TEST), CARD_TEST[4:8] + " " + CARD_TEST[8:12]),
        ("+14155550123", "4155550123"),
        (KEY_PEM, KEY_LINES[1]),
    ]
    lines = ["2026-12-10T14:30:00Z INFO start", "qty=300 px=101.25", "", "done."]
    for _ in range(600):
        value, needle = rng.choice(values)
        body = rng.choice(["\n", "\r\n"]).join([*rng.sample(lines, 2), value, rng.choice(lines)])
        text = json.dumps({"content": body}, ensure_ascii=rng.random() < 0.5)
        if rng.random() < 0.5:
            text = json.dumps({"tool": "read_file", "result": text})
        out, _ = scrub_text(text)
        assert needle not in out.replace("\\", ""), text


def test_scrubbing_escaped_text_twice_changes_nothing() -> None:
    rng = random.Random(20261212)
    escaped = [*FRAGMENTS, '\\"', "\\n", "\\\\", "\\u00e9", f'password: \\"{PLAIN_PASSWORD}\\"']
    for _ in range(2000):
        text = "".join(rng.choices(escaped, k=rng.randint(2, 6)))
        once, _ = scrub_text(text)
        twice, report = scrub_text(once)
        assert twice == once, text
        assert report.total == 0, text


def test_a_megabyte_of_escapes_is_scrubbed_quickly() -> None:
    for unit in ("\\", '\\"', "\\n", '\\"password\\": \\"abcdefgh\\", '):
        text = (unit * (MAX_SCRUB_CHARS // len(unit) + 1))[:MAX_SCRUB_CHARS]
        started = time.perf_counter()
        scrub_text(text)
        # An illustrative budget: about a second on a laptop.
        assert time.perf_counter() - started < 5.0


# --------------------------------------------------------------------------- PEM blocks

KEY_LINES = [(PEM_BODY.replace("\n", "") * 3)[index : index + 64] for index in range(0, 96, 32)]
KEY_PEM = (
    f"{DASHES}BEGIN RSA PRIVATE KEY{DASHES}\n"
    + "\n".join(KEY_LINES)
    + f"\n{DASHES}END RSA PRIVATE KEY{DASHES}\n"
)


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"payload": json.dumps({"type": "service_account", "private_key": KEY_PEM})}),
        json.dumps({"material": KEY_PEM}).replace("/", "\\/"),
        "KEY = (\n" + "\n".join(f'    "{line}\\n"' for line in KEY_PEM.splitlines()) + "\n)\n",
        json.dumps({"lines": KEY_PEM.splitlines()}),
        "\n".join(f"2026-12-10T14:30:00Z DEBUG {line}" for line in KEY_PEM.splitlines()),
        "\n".join(f"> {line}" for line in KEY_PEM.splitlines()),
        KEY_PEM.replace("\n", "<br>"),
    ],
    ids=[
        "json-in-json",
        "escaped-slashes",
        "string-literals",
        "array-of-lines",
        "log-prefix",
        "quoted",
        "html",
    ],
)
def test_a_private_key_is_redacted_from_begin_to_end_whatever_lies_between(text: str) -> None:
    out, report = scrub_text(text)
    for line in KEY_LINES:
        assert line not in out.replace("\\/", "/")
    assert report.counts["private_key"] == 1


def test_a_private_key_without_its_own_end_line_stops_at_its_body() -> None:
    # The first block is cut off: the next BEGIN line comes before any END line, so the
    # first runs over its body only and the prose after it is kept.
    cut = f"{DASHES}BEGIN PRIVATE KEY{DASHES}\n{PEM_BODY}"
    out, report = scrub_text(f"{cut}\n(truncated) the second one:\n{KEY_PEM}")
    assert out == "[redacted:private_key](truncated) the second one:\n[redacted:private_key]\n"
    assert report.counts == {"private_key": 2}
    # An END line too far away belongs to something else.
    far = f"{cut}\n(truncated){' filler' * 3000}\n{DASHES}END PRIVATE KEY{DASHES}"
    assert scrub_text(far)[0].startswith("[redacted:private_key](truncated) filler")


def test_a_megabyte_of_begin_lines_before_one_end_line_is_scrubbed_quickly() -> None:
    begin = f"{DASHES}BEGIN PRIVATE KEY{DASHES}\n"
    text = begin * (MAX_SCRUB_CHARS // len(begin) - 1) + f"{DASHES}END PRIVATE KEY{DASHES}"
    started = time.perf_counter()
    out, _ = scrub_text(text)
    assert time.perf_counter() - started < 3.0
    assert "PRIVATE KEY" not in out


# --------------------------------------------------------------------------- code shapes


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f'    db_password: str = "{SECRET_VALUE}"', "    db_password: [redacted:api_key]"),
        (f'const apiKey: string = "{SECRET_VALUE}";', "const apiKey: [redacted:api_key];"),
        (f'let password: &str = "{SECRET_VALUE}";', "let password: [redacted:api_key];"),
        (f'val clientSecret: String = "{SECRET_VALUE}"', "val clientSecret: [redacted:api_key]"),
        (f'api_key: SecretStr = SecretStr("{SECRET_VALUE}")', "api_key: [redacted:api_key]"),
        (f"app.secret_key = b'{SECRET_VALUE}'", "app.secret_key = b'[redacted:api_key]'"),
        (f'PASSWORD = r"{SECRET_VALUE}"', 'PASSWORD = r"[redacted:api_key]"'),
        (f'var password = @"{SECRET_VALUE}";', 'var password = @"[redacted:api_key]";'),
        (f'PASSWORD = """{SECRET_VALUE}"""', 'PASSWORD = """[redacted:api_key]"""'),
        (f'api_key = os.getenv("API_KEY", "{SECRET_VALUE}")', "api_key = [redacted:api_key]"),
    ],
    ids=[
        "annotated",
        "typescript",
        "rust",
        "kotlin",
        "secret-type",
        "bytes",
        "raw",
        "verbatim",
        "triple-quoted",
        "call-default",
    ],
)
def test_typed_prefixed_and_defaulted_secret_assignments_are_redacted(text: str, expected: str) -> None:
    assert scrub_text(text) == (expected, pii.ScrubReport(Counter({"api_key": 1})))


@pytest.mark.parametrize(
    "text",
    [
        "def connect(password: str = None) -> None:",
        'if password == "":',
        "max_tokens: int = 1024",
    ],
)
def test_declarations_without_a_secret_value_pass(text: str) -> None:
    assert scrub_text(text) == (text, pii.ScrubReport())


# --------------------------------------------------------------------------- other shapes


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The ledger replica is at 10.20.30.40.", "The ledger replica is at [redacted:ipv4]."),
        ("Connect to 192.168.10.20. Then retry.", "Connect to [redacted:ipv4]. Then retry."),
        ("tables 1.2.3.4.5 and v2.16.15.2.", "tables 1.2.3.4.5 and v2.16.15.2."),
    ],
    ids=["end-of-text", "end-of-sentence", "longer-dotted-numbers"],
)
def test_an_ipv4_address_may_end_a_sentence(text: str, expected: str) -> None:
    assert scrub_text(text)[0] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("contact o'brien@example.com today", "contact [redacted:email] today"),
        ("contact john.o'connor@example.com today", "contact [redacted:email] today"),
        ("contact d\u2019arcy@example.com today", "contact [redacted:email] today"),
        ("contact \u0930\u093e\u092e@example.com today", "contact [redacted:email] today"),
        ("name='jane@example.com'", "name='[redacted:email]'"),
    ],
    ids=["apostrophe", "dotted-apostrophe", "typographic-apostrophe", "combining-mark", "quoted"],
)
def test_an_email_local_part_may_hold_an_apostrophe_or_a_mark(text: str, expected: str) -> None:
    assert scrub_text(text)[0] == expected


@pytest.mark.parametrize(
    "text",
    [
        "GET https://localhost/sms?to=%2B14155550123&body=hi",
        "call 415\u2013555\u20130123 today",
        "call +1 415\u2014555\u20140123 today",
    ],
    ids=["url-encoded-plus", "en-dashes", "em-dashes"],
)
def test_phone_numbers_with_an_encoded_plus_or_unicode_dashes_are_redacted(text: str) -> None:
    out, report = scrub_text(text)
    assert "0123" not in out
    assert report.counts == {"phone": 1}


def test_scrub_keeps_every_entry_whose_key_scrubs_to_the_same_text() -> None:
    balances = {
        "jane@example.com": Decimal("1200.00"),
        "john@example.com": Decimal("800.00"),
        "ACCT-DEMO-0001": Decimal("50.00"),
    }
    out, report = scrub(balances)
    assert out == {
        "[redacted:email]": Decimal("1200.00"),
        "[redacted:email]#2": Decimal("800.00"),
        "ACCT-DEMO-0001": Decimal("50.00"),
    }
    assert report.counts == {"email": 2, "renamed": 1}
    by_card, _ = scrub({int(CARD_TEST): "first", int(SECOND_CARD): "second"})
    assert by_card == {"[redacted:card]": "first", "[redacted:card]#2": "second"}
    emails, _ = scrub(frozenset({"jane@example.com", "john@example.com"}))
    assert emails == frozenset({"[redacted:email]", "[redacted:email]#2"})


# --------------------------------------------------------------------------- calls, types, levels


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (
            json.dumps({"step": 3, "code": "token = auth.fetch_token()", "orders": [{"id": "ORD-000123"}]}),
            '", "orders": [{"id": "ORD-000123"}]}',
        ),
        (
            '{"detail":"token=refresh(old)","fill":{"id":"ORD-000124","qty":300,"px":"101.25"}}',
            '","fill":{"id":"ORD-000124","qty":300,"px":"101.25"}}',
        ),
        (
            "INFO password=check(user) ok; order=ORD-000123 qty=300 px=101.25",
            " ok; order=ORD-000123 qty=300 px=101.25",
        ),
        (
            json.dumps({"content": "self.token = client.refresh(self.token)\nqty = 300\n"}),
            "\\nqty = 300\\n",
        ),
    ],
    ids=["one-line-json", "json-log-record", "log-line", "escaped-line-break"],
)
def test_a_call_ends_at_its_closing_parenthesis(text: str, kept: str) -> None:
    # A one-line JSON document or log record has no line break after the call: the rest of
    # it (the open orders a tool returned) is not the call's.
    out, report = scrub_text(text)
    assert kept in out
    assert report.counts == {"api_key": 1}


@pytest.mark.parametrize(
    "text",
    [
        f'api_key = os.getenv("API_KEY", "{SECRET_VALUE}")  # the default for tests',
        f'api_key = os.getenv("API_KEY", "a)b{SECRET_VALUE}")',
        f"token = get(cfg.get('t'), default=load('{SECRET_VALUE}'))",
        f'password = f(g(h(i("{SECRET_VALUE}"))))',
        f'secret = load("{SECRET_VALUE}"',
        json.dumps({"content": f'api_key = os.getenv("API_KEY", "a)b{SECRET_VALUE}")\nqty = 300\n'}),
        json.dumps({"body": json.dumps({"content": f'token = load("{SECRET_VALUE}")\nqty = 300'})}),
    ],
    ids=["comment", "parenthesis-in-string", "nested", "too-deep", "unclosed", "escaped", "escaped-twice"],
)
def test_a_value_inside_a_call_is_redacted_with_the_call(text: str) -> None:
    out, report = scrub_text(text)
    assert SECRET_VALUE[:6] not in out.replace("\\", "")
    assert SECRET_VALUE[-6:] not in out.replace("\\", "")
    assert report.counts == {"api_key": 1}
    assert scrub_text(out) == (out, pii.ScrubReport())


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Token: an expiry of t = 3600 seconds, then refresh", None),
        ("Password: at most 3 tries, then lockout = 15min for ACCT-DEMO-0001", None),
        ("Token: refresh, then t = 3600", "Token: [redacted:api_key], then t = 3600"),
        (
            "API key: used for signing, e.g. signature = HMAC(secret, payload); price = 101.25",
            "API key: [redacted:api_key] for signing, e.g. signature = HMAC(secret, payload); price = 101.25",
        ),
    ],
    ids=["expiry", "lockout", "comma", "first-word"],
)
def test_prose_before_an_equals_sign_is_not_read_as_a_type(text: str, expected: str | None) -> None:
    assert scrub_text(text)[0] == (text if expected is None else expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f'api_key: Optional[str] = "{SECRET_VALUE}"', "api_key: [redacted:api_key]"),
        (f'const API_KEY: &\'static str = "{SECRET_VALUE}";', "const API_KEY: [redacted:api_key];"),
        (f'token: str | None = os.getenv("T", "{SECRET_VALUE}")', "token: [redacted:api_key]"),
        (f'apiKey: Map<string, Array<number>> = "{SECRET_VALUE}";', "apiKey: [redacted:api_key];"),
        (f'private token: string[] | undefined = "{SECRET_VALUE}";', "private token: [redacted:api_key];"),
    ],
    ids=["optional", "lifetime", "union-and-call", "nested-generic", "array-or-undefined"],
)
def test_types_with_arguments_and_unions_are_redacted_with_the_value(text: str, expected: str) -> None:
    assert scrub_text(text) == (expected, pii.ScrubReport(Counter({"api_key": 1})))


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize(
    "password",
    [
        "Q7mZ" + '"' + "p4vXw9tLk2s",
        "Q7mZ" + "\\" + "p4vXw9tLk2s",
        "Q7mZ" + "'/\t" + "p4vXw9tLk2s",
        "Q7mZp4vXw9tLk2s" + "\\",
    ],
    ids=["quote", "backslash", "apostrophe-slash-tab", "ends-in-backslash"],
)
def test_a_secret_holding_an_escaped_character_is_redacted_whole_at_any_level(
    depth: int, password: str
) -> None:
    # One level of escapes is read at a time, so a quote escaped inside the value one level
    # down is still escaped, not the value's end, and a backslash that ends the value does
    # not escape the quote after it: the field after it is kept, and every level parses.
    text = json.dumps({"password": password, "account": "ACCT-DEMO-0001"})
    for _ in range(depth - 1):
        text = json.dumps({"level": "info", "body": text})
    out, report = scrub_text(text)
    assert "p4vXw9tLk2s" not in out
    assert "Q7mZ" not in out
    assert report.counts == {"api_key": 1}
    for _ in range(depth - 1):
        out = json.loads(out)["body"]
    assert json.loads(out) == {"password": "[redacted:api_key]", "account": "ACCT-DEMO-0001"}


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"log": repr(json.dumps({"value": f'api_key="{SECRET_VALUE}"'}))}),
        json.dumps({"log": repr(json.dumps({"api_key": SECRET_VALUE}))}),
        json.dumps({"a": json.dumps({"b": json.dumps({"c": json.dumps({"client_secret": SECRET_VALUE})})})}),
    ],
    ids=["repr-of-json-value", "repr-of-json", "four-levels"],
)
def test_a_value_escaped_by_layers_of_any_kind_is_redacted(text: str) -> None:
    # A Python repr doubles backslashes but leaves double quotes alone, and four levels are
    # more than are read one at a time: dropping every run of backslashes before an escaped
    # character reads both.
    out, report = scrub_text(text)
    assert SECRET_VALUE not in out
    assert report.total >= 1
    json.loads(out)


def test_random_passwords_in_json_inside_json_never_leave_a_piece() -> None:
    rng = random.Random(20261214)
    alphabet = "".join(map(chr, range(33, 127)))
    for _ in range(400):
        password = "".join(rng.choice(alphabet) for _ in range(16))
        text = json.dumps(
            {"msg": "login", "body": json.dumps({"user": "ACCT-DEMO-0001", "password": password})}
        )
        out, _ = scrub_text(text)
        inner = json.loads(json.loads(out)["body"])
        assert inner == {"user": "ACCT-DEMO-0001", "password": "[redacted:api_key]"}, text


@pytest.mark.parametrize(
    "text",
    [
        r"$w = \begin{bmatrix} 15608 \\ 49487 \\ 14064 \\ 45314 \end{bmatrix}$",
        r"path=C:\Users\analyst\nav\8965\3938\3723\9156.txt",
        json.dumps({"path": r"D:\exports\nav\8965\3938\3723\9156.txt"}),
    ],
    ids=["latex-vector", "windows-path", "escaped-windows-path"],
)
def test_numbers_split_by_a_backslash_stay_apart(text: str) -> None:
    # A backslash before a space or a digit escapes nothing: it stays between the numbers,
    # which are not joined into a card.
    assert scrub_text(text) == (text, pii.ScrubReport())


def test_prose_that_names_a_begin_line_and_later_an_end_line_keeps_the_text_between() -> None:
    orders = "\n".join(f"ORD-{i:06d} ACME BUY 300 @ 101.{i:02d}" for i in range(40))
    text = (
        f"Runbook: a key file starts with {DASHES}BEGIN PRIVATE KEY{DASHES} on its first line.\n"
        f"Open orders for ACCT-DEMO-0001:\n{orders}\n"
        f"The file ends with {DASHES}END PRIVATE KEY{DASHES} on its last line."
    )
    # The BEGIN line pairs with no END line: it runs over what a key body may hold, to the
    # full stop, and the orders and the END line are kept.
    out, report = scrub_text(text)
    assert out == text.replace(
        f"{DASHES}BEGIN PRIVATE KEY{DASHES} on its first line", "[redacted:private_key]"
    )
    assert report.counts == {"private_key": 1}


def test_a_private_key_under_a_secret_named_key_is_labelled_a_private_key_at_any_level() -> None:
    text = json.dumps({"private_key": KEY_PEM})
    for _ in range(3):
        out, report = scrub_text(text)
        assert report.counts == {"private_key": 1}
        assert all(line not in out for line in KEY_LINES)
        text = json.dumps({"payload": text})


@pytest.mark.parametrize("depth", [1, 2])
def test_an_email_after_an_escaped_backslash_is_redacted_whole(depth: int) -> None:
    # Only the letter of an escaped break (the n of \n) is no part of a local part: the first
    # letter of a user after a domain and an escaped backslash is.
    text = json.dumps({"user": "CORP\\jane@example.com"})
    for _ in range(depth - 1):
        text = json.dumps({"body": text})
    out, report = scrub_text(text)
    assert report.counts == {"email": 1}
    for _ in range(depth - 1):
        out = json.loads(out)["body"]
    assert json.loads(out) == {"user": "CORP[redacted:email]"}


def test_set_elements_that_scrub_alike_are_kept_apart() -> None:
    pairs = frozenset({("jane@example.com", "ORD-000123"), ("john@example.com", "ORD-000123")})
    out, report = scrub(pairs)
    assert out == frozenset({("[redacted:email]", "ORD-000123"), "('[redacted:email]', 'ORD-000123')"})
    assert report.counts == {"email": 2, "renamed": 1}
    cards, report = scrub({("ACCT-DEMO-0001", CARD_TEST), ("ACCT-DEMO-0001", SECOND_CARD)})
    assert isinstance(cards, set)
    assert len(cards) == 2
    assert report.counts == {"card": 2, "renamed": 1}
