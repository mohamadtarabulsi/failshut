"""Prompt-cache guard: the cached prefix is built only from declared, static, PII-free blocks."""

import pytest

from failclosed.llm.cache_guard import LIVE_DATA_KINDS, StaticBlockRegistry, build_cached_prefix
from failclosed.llm.errors import CacheGuardError

POLICY = "You are a careful assistant. Answer only from the supplied material."
FORMAT = "Reply in plain English, at most three sentences."


def registry() -> StaticBlockRegistry:
    reg = StaticBlockRegistry()
    reg.declare("policy", POLICY)
    reg.declare("format", FORMAT)
    return reg


@pytest.mark.parametrize(
    ("text", "finding"),
    [
        ("Market snapshot as of 2026-01-15T14:30.", "iso_timestamp"),
        ("Session opened at 9:30 ET.", "clock_time"),
        ("The account holds $12,000.", "dollar_amount"),
        ("Last price: 101.25", "labelled_number"),
        ("Summarise {headline} for the user.", "format_placeholder"),
        ("Spot is 101.5 USD as of Jan 15 2026, 3pm. Last close 99.2.", "month_date"),
        ("As of January 15, 2026 the desk is open.", "month_date"),
        ("Contracts settle on 15th of March.", "month_date"),
        ("Figures for MAR 2026 follow.", "month_date"),
        ("The auction runs at 3pm.", "clock_time"),
        ("Orders close at 11 a.m. sharp.", "clock_time"),
        ("Spot is 101.5 USD.", "currency_amount"),
        ("Notional is EUR 250 per lot.", "currency_amount"),
        ("The fee is \u20ac12 per trade.", "currency_amount"),
        ("Last close 99.2", "market_number"),
        ("Spot is 101.5", "market_number"),
        ("The book shows bid 101 ask 102", "market_number"),
        ("Spot: 101.5", "labelled_number"),
        ("Close: 99.2", "labelled_number"),
        ("spot=101.5", "labelled_number"),
        ("The price is 101.5 today.", "market_number"),
        ("Mark 101.5 on the screen.", "market_number"),
        ("Rate 4.25% this week.", "market_number"),
        ("Last trade bid 101.", "market_number"),
        ("Notional is 101.5 usd.", "currency_amount"),
        ("Settlement on 01/15/2026.", "numeric_date"),
        ("Settlement on 2026/01/15.", "numeric_date"),
        ("Prices as of 15.01.2026 apply.", "numeric_date"),
        ("Prices as of 1/15/26 apply.", "numeric_date"),
        ("Figures for MAY 2026 follow.", "month_date"),
        ("The auction runs at 3 PM.", "clock_time"),
        ("Orders open at 9AM.", "clock_time"),
        ("Account balance 25,000.00", "market_number"),
        ("NAV 101.25", "market_number"),
        ("Equity 125000", "market_number"),
        ("ACME is trading at 101.25", "market_number"),
        ("Portfolio value: 1,234,567.89", "market_number"),
        ("VWAP 101.22", "market_number"),
        ("Mid 101.25 on the book.", "market_number"),
        ("Unrealized pnl 1520.25", "market_number"),
        ("EURUSD 1.0845", "currency_pair"),
        ("EUR/USD 1.08 at the fix.", "currency_pair"),
        ("BTC 97000.50", "currency_amount"),
        ("Positions: 300 ACME, 200 XYZ", "labelled_number"),
        ("Data as of 1733832000.", "epoch_timestamp"),
        ("Snapshot 1733832000123 ms.", "epoch_timestamp"),
    ],
)
def test_live_data_in_a_static_block_is_refused(text: str, finding: str) -> None:
    with pytest.raises(CacheGuardError, match=finding):
        StaticBlockRegistry().declare("bad", text)


@pytest.mark.parametrize("field", ["price", "account_state", "positions", "as_of", "last_close"])
def test_live_field_names_are_refused_even_with_harmless_values(field: str) -> None:
    with pytest.raises(CacheGuardError, match="live-data fields"):
        StaticBlockRegistry().declare("bad", "Context: {%s}" % field, fields={field: "n/a"})  # noqa: UP031


@pytest.mark.parametrize(
    "value",
    [
        "101.5",
        "1,234",
        "-3.5%",
        "$12",
        "1e5",
        "7",
        "2026-01-15",
        "2026-01-15T14:30:00",
        "14:30",
        "15/01/2026",
    ],
)
def test_field_values_that_read_as_numbers_or_dates_are_refused(value: str) -> None:
    with pytest.raises(CacheGuardError, match="live-data field values"):
        StaticBlockRegistry().declare("bad", "Spot reference is {p}.", fields={"p": value})


def test_non_string_field_values_are_refused() -> None:
    with pytest.raises(CacheGuardError, match="live-data field values"):
        StaticBlockRegistry().declare("bad", "Use {n} items.", fields={"n": 3})  # type: ignore[dict-item]


@pytest.mark.parametrize(
    "text",
    [
        "Ask 2 clarifying questions before answering.",
        "Use the last 5 messages of context and close the ticket when done.",
        "Summarise the last 25 messages, then ask 1 follow-up question.",
        "You may cite sources. Keep answers to 3 bullet points and under 200 words.",
        "Spot 3 differences between the drafts; mark the answer as final.",
        "Bid farewell politely. Escalate after 3 failed attempts.",
        "Write in a plain style. Version 2 of the policy applies.",
        "Step 2 MAY be omitted. Rule 4 MAY be skipped when the user asks.",
        "TRY 2 approaches before you give up; try 3 if the first two fail.",
        "Read the last 3. Ask 3.",
        "Escalate to 1 PM on the team.",
        "Use Python 3.12.10 and follow section 4.2.1.",
        "Close 15 tickets a day; the last 30 days matter.",
        "Rate limit: 10 requests per second. Answer in 2 or 3 sentences.",
        "Never trade more than 10 contracts. Keep a cash buffer.",
        "Balance the portfolio quarterly; report P&L in the summary.",
        "The NAV is published daily. Trading 100 shares is the limit.",
        "The policy applies until mid 2027. Keep 3 positions at most.",
        "TLS 1.3 is required.",
    ],
)
def test_ordinary_static_instructions_are_accepted(text: str) -> None:
    assert StaticBlockRegistry().declare("ok", text).text == text


def test_static_fields_render_into_the_block() -> None:
    block = StaticBlockRegistry().declare(
        "persona",
        "You write for {audience} in a {tone} tone.",
        fields={"audience": "engineers", "tone": "v2"},
    )
    assert block.text == "You write for engineers in a v2 tone."


@pytest.mark.parametrize(
    "text", ["Escalate to oncall@example.com.", "", "   ", "Use api_key=" + "z" * 10 + " for calls."]
)
def test_pii_or_empty_blocks_are_refused(text: str) -> None:
    with pytest.raises(CacheGuardError):
        StaticBlockRegistry().declare("bad", text)


@pytest.mark.parametrize("name", ["", "Policy", "1policy", "has space", "x" * 65])
def test_block_names_are_validated(name: str) -> None:
    with pytest.raises(CacheGuardError):
        StaticBlockRegistry().declare(name, POLICY)


def test_redeclaring_a_block_is_refused() -> None:
    reg = registry()
    with pytest.raises(CacheGuardError, match="already declared"):
        reg.declare("policy", "Something else entirely.")


def test_cache_control_only_on_the_last_block() -> None:
    prefix = build_cached_prefix(registry(), ["policy", "format"])
    assert [b["text"] for b in prefix.system] == [POLICY, FORMAT]
    assert "cache_control" not in prefix.system[0]
    assert prefix.system[-1]["cache_control"] == {"type": "ephemeral"}


def test_prefix_hash_is_stable_and_sensitive_to_content_and_order() -> None:
    first = build_cached_prefix(registry(), ["policy", "format"]).sha256
    assert first == build_cached_prefix(registry(), ["policy", "format"]).sha256
    assert first is not None
    assert len(first) == 64
    assert build_cached_prefix(registry(), ["format", "policy"]).sha256 != first
    changed = StaticBlockRegistry()
    changed.declare("policy", POLICY + " ")
    changed.declare("format", FORMAT)
    assert build_cached_prefix(changed, ["policy", "format"]).sha256 != first


def test_undeclared_or_repeated_blocks_are_refused_and_empty_prefix_has_no_hash() -> None:
    with pytest.raises(CacheGuardError, match="never declared"):
        build_cached_prefix(registry(), ["policy", "todays_news"])
    with pytest.raises(CacheGuardError, match="twice"):
        build_cached_prefix(registry(), ["policy", "policy"])
    empty = build_cached_prefix(registry(), [])
    assert empty.system == ()
    assert empty.sha256 is None


@pytest.mark.parametrize(
    ("text", "allow"),
    [
        ("Format dates as ISO 8601, for example 2026-01-15.", ("iso_timestamp",)),
        ("US equities trade from 9:30 to 16:00 ET.", ("clock_time",)),
        ("Fees are $0.65 per contract.", ("dollar_amount",)),
        ("Escalate losses over 500 USD to a human.", ("currency_amount",)),
        ("Assume a risk-free rate of 4.5%.", ("market_number",)),
        ("The fiscal year ends 31 March.", ("month_date",)),
        ("Reports are due by 5pm on Fridays.", ["clock_time"]),
        ("Sessions run 9:30 to 16:00, fees are $0.65.", frozenset({"clock_time", "dollar_amount"})),
    ],
)
def test_a_block_may_hold_the_live_data_kinds_it_allows(text: str, allow: tuple[str, ...]) -> None:
    with pytest.raises(CacheGuardError, match="live data"):
        StaticBlockRegistry().declare("policy", text)
    assert StaticBlockRegistry().declare("policy", text, allow=allow).text == text


def test_allowing_one_kind_does_not_allow_another() -> None:
    with pytest.raises(CacheGuardError, match=r"live data: \['dollar_amount'\]"):
        StaticBlockRegistry().declare("policy", "Trade 9:30 to 16:00 for $5.", allow=("clock_time",))


def test_an_unknown_allowed_kind_is_refused() -> None:
    with pytest.raises(CacheGuardError, match=r"unknown live-data kinds: \['clock_tme'\]"):
        StaticBlockRegistry().declare("policy", "Trade from 9:30.", allow=("clock_tme",))
    with pytest.raises(CacheGuardError, match="unknown"):
        StaticBlockRegistry().declare("policy", "Reach ops by email.", allow=("email",))


def test_pii_is_refused_whatever_the_block_allows() -> None:
    with pytest.raises(CacheGuardError, match="PII"):
        StaticBlockRegistry().declare("policy", "Page oncall@example.com from 9:30.", allow=LIVE_DATA_KINDS)


def test_a_single_kind_may_be_given_as_a_string() -> None:
    text = "US equities trade from 9:30 to 16:00 ET."
    assert StaticBlockRegistry().declare("policy", text, allow="clock_time").text == text


@pytest.mark.parametrize(
    "text",
    [
        "Unrealized P&L: -1,250.50",
        "Realized P&L today: +3,400.00",
        "Margin used: 45,000.00",
        "Exposure: 2,500,000 notional",
        "VaR (95%): 125,000",
        "Mark-to-market: 1,234,567.00",
        "Account ACCT-DEMO-0001 net liquidation 125,430.12",
        "ACME closed at 101.25 yesterday",
        "Last fill: BUY 300 ACME @ 101.25",
        "10-year yield rose to 4.25%",
        "Margin: 45000",
        "Exposure: 1,250,000",
        "Notional: 101250.00",
        "Fills: 1,200",
        "P&L: -250",
    ],
)
def test_account_values_and_fills_are_refused(text: str) -> None:
    with pytest.raises(CacheGuardError, match="live data"):
        StaticBlockRegistry().declare("policy", text)


@pytest.mark.parametrize(
    "text",
    [
        "Report realized and unrealized P&L separately.",
        "Never let margin use exceed the configured limit.",
        "Closed positions are listed after open ones.",
        "Round the price to 10 decimal places at most.",
        "Explain VaR in plain words.",
        "Margin: 25% of the position value must be held as collateral.",
        "Maximum exposure: 5 positions per symbol.",
        "Notional: 2 decimal places, in USD.",
        "Orders are filled to 100% before the next one is sent.",
    ],
)
def test_instructions_about_account_values_are_accepted(text: str) -> None:
    assert StaticBlockRegistry().declare("policy", text).text == text


def test_allow_none_allows_nothing() -> None:
    assert StaticBlockRegistry().declare("policy", POLICY, allow=None).text == POLICY
    with pytest.raises(CacheGuardError, match="live data"):
        StaticBlockRegistry().declare("policy", "Trade from 9:30.", allow=None)


@pytest.mark.parametrize("allow", [5, [["clock_time"]], [1, "clock_time"]])
def test_an_allow_that_is_not_a_collection_of_kinds_is_refused(allow: object) -> None:
    with pytest.raises(CacheGuardError, match="allow"):
        StaticBlockRegistry().declare("policy", "Trade from 9:30.", allow=allow)  # type: ignore[arg-type]


def test_an_example_fill_is_refused_unless_the_block_allows_market_numbers() -> None:
    text = "Use limit orders; e.g. buy 100 ACME @ 10 means a limit of 10."
    with pytest.raises(CacheGuardError, match="market_number"):
        StaticBlockRegistry().declare("policy", text)
    assert StaticBlockRegistry().declare("policy", text, allow=("market_number",)).text == text
