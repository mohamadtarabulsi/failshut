"""Prompt-cache guard: the cached prefix is built only from declared, static, PII-free blocks."""

import pytest

from failclosed.llm.cache_guard import StaticBlockRegistry, build_cached_prefix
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
    ],
)
def test_live_data_in_a_static_block_is_refused(text: str, finding: str) -> None:
    with pytest.raises(CacheGuardError, match=finding):
        StaticBlockRegistry().declare("bad", text)


@pytest.mark.parametrize("field", ["price", "account_state", "positions", "as_of", "last_close"])
def test_live_field_names_are_refused_even_with_harmless_values(field: str) -> None:
    with pytest.raises(CacheGuardError, match="live-data fields"):
        StaticBlockRegistry().declare("bad", "Context: {%s}" % field, fields={field: "n/a"})  # noqa: UP031


def test_static_fields_render_into_the_block() -> None:
    block = StaticBlockRegistry().declare(
        "persona", "You write for {audience}.", fields={"audience": "engineers"}
    )
    assert block.text == "You write for engineers."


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
