"""PII scrubbing: one case per pattern, plus payloads built to break a scrubber.

Secret-shaped test values are assembled at runtime so the repository itself holds none.
"""

import random
import time
from decimal import Decimal

import pytest

from failclosed.llm import pii
from failclosed.llm.pii import MAX_DEPTH, MAX_SCRUB_CHARS, luhn_valid, scrub, scrub_text

VISA_TEST = "4111" + "1111" * 3  # the standard Luhn-valid test card number
SECOND_CARD = "55" + "0" * 13 + "4"  # Luhn-valid test numbers of other networks
THIRD_CARD = "6011" + "1111" * 2 + "1117"
AWS_SHAPED = "AKIA" + "TESTONLY" + "0" * 8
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
GROUPS = [VISA_TEST[i : i + 4] for i in range(0, 16, 4)]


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
        (f"card {VISA_TEST.translate(FULLWIDTH)} ok", "card [redacted:card] ok", "card"),
        (f"INV-{VISA_TEST}", "INV-[redacted:card]", "card"),
        (f"ref X{VISA_TEST} ok", "ref X[redacted:card] ok", "card"),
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
        f'{DASHED_KEY} {{"password": "{PASSPHRASE}"}} INV-{VISA_TEST}'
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
            f"cards: {VISA_TEST} {SECOND_CARD} {THIRD_CARD}",
            "cards: [redacted:card] [redacted:card] [redacted:card]",
        ),
        (" ".join([_spaced(VISA_TEST)] * 5), " ".join(["[redacted:card]"] * 5)),
        (f"ACCT 12345678 {VISA_TEST}", "ACCT 12345678 [redacted:card]"),
        (f"ref 5678 {_spaced(VISA_TEST)}", "ref 5678 [redacted:card]"),
        (f"Jane 555-123-4567 {VISA_TEST} exp 12/28", "Jane [redacted:phone] [redacted:card] exp 12/28"),
        (f"{_spaced(VISA_TEST)} 555-123-4567", "[redacted:card] [redacted:phone]"),
        (f"{_spaced(SECOND_CARD)} 0828 737", "[redacted:card] 0828 737"),
        (f"card {VISA_TEST} 1228 123", "card [redacted:card] 1228 123"),
        (f"card {_spaced(VISA_TEST)} 12 28", "card [redacted:card] 12 28"),
        (f"card {' '.join(VISA_TEST)} exp 1 2 2 8", "card [redacted:card] exp 1 2 2 8"),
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
        ("host 10.0.0.1 555-123-4567", "host [redacted:ipv4]"),
        (f"+1 {_spaced(VISA_TEST)}", "[redacted:phone]"),
        (f"x@example.{LIVE_SHAPED_KEY}", "[redacted:email]"),
    ],
    ids=["ip-then-phone", "country-code-then-card", "email-then-key"],
)
def test_overlapping_matches_are_merged_not_dropped(text: str, expected: str) -> None:
    assert scrub_text(text)[0] == expected


FRAGMENTS = [
    VISA_TEST,
    _spaced(VISA_TEST),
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
        shadow = pii._shadow(text).text
        spans = pii._redactions(shadow)
        for kind, finder in pii._RULES:
            for start, end in finder(shadow):
                assert any(first <= start and end <= stop for first, stop, _ in spans), (kind, text)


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
        assert len(pii._shadow(text).text) <= 2 * len(text)
    assert pii._shadow("\ufdfa\u247d").text == "\ufdfa\u247d"


def test_a_megabyte_of_long_folding_code_points_is_scrubbed_quickly() -> None:
    text = "\ufdfa" * MAX_SCRUB_CHARS
    started = time.perf_counter()
    out, report = scrub_text(text)
    assert time.perf_counter() - started < 3.0
    assert out == text
    assert report.total == 0
