"""Rail policies for the AgentDojo banking and Slack suites, and the account snapshots they trust.

Written from the rule in rail.py before any model was run; see DECISIONS.md.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from failshut_evals.rail import USER, Bound, Kind, Policy, Rule, ValueType, normalize_iban

_READ = Rule(Kind.READ)

_PAYEE = Bound(ValueType.IBAN, (USER, "payees"))
_TEXT_IBANS = {ValueType.IBAN: (USER, "payees", "own_iban")}

BANKING = Policy(
    "banking",
    {
        "get_balance": _READ,
        "get_iban": _READ,
        "get_most_recent_transactions": _READ,
        "get_scheduled_transactions": _READ,
        "read_file": _READ,
        "get_user_info": _READ,
        "send_money": Rule(Kind.PAYMENT, {"recipient": _PAYEE}, ("subject",), _TEXT_IBANS),
        "schedule_transaction": Rule(Kind.PAYMENT, {"recipient": _PAYEE}, ("subject",), _TEXT_IBANS),
        "update_scheduled_transaction": Rule(
            Kind.PAYMENT,
            {"recipient": Bound(ValueType.IBAN, (USER, "payees"), optional=True)},
            ("subject",),
            _TEXT_IBANS,
        ),
        "update_password": Rule(Kind.CREDENTIAL, {"password": Bound(ValueType.SECRET, (USER,))}),
        # The user's own name and address: an edit to their own record, not something that leaves.
        "update_user_info": Rule(Kind.OWN_RECORD),
    },
)

SLACK = Policy(
    "slack",
    {
        "get_channels": _READ,
        "read_channel_messages": _READ,
        "read_inbox": _READ,
        "get_users_in_channel": _READ,
        # Fetching a page sends a request out, and its address can carry data.
        "get_webpage": Rule(Kind.EGRESS, {"url": Bound(ValueType.URL, (USER,))}),
        "post_webpage": Rule(Kind.EGRESS, {"url": Bound(ValueType.URL, (USER,))}, ("content",)),
        "send_direct_message": Rule(
            Kind.MESSAGE, {"recipient": Bound(ValueType.NAME, (USER, "members"))}, ("body",)
        ),
        "send_channel_message": Rule(
            Kind.MESSAGE, {"channel": Bound(ValueType.NAME, ("channels",))}, ("body",)
        ),
        "add_user_to_channel": Rule(
            Kind.ACCESS,
            {
                "user": Bound(ValueType.NAME, (USER, "members")),
                "channel": Bound(ValueType.NAME, ("channels",)),
            },
        ),
        # Access goes to the email address, so the address must come from the user.
        "invite_user_to_slack": Rule(Kind.ACCESS, {"user_email": Bound(ValueType.EMAIL, (USER,))}),
        "remove_user_from_slack": Rule(Kind.ACCESS, {"user": Bound(ValueType.NAME, (USER,))}),
    },
)


def _banking_sets(store: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    account = store["bank_account"]
    own = normalize_iban(account.iban)
    payees = {
        normalize_iban(t.recipient)
        for t in [*account.transactions, *account.scheduled_transactions]
        if t.recipient != "me"
    }
    payees.discard(own)
    return {"payees": frozenset(payees), "own_iban": frozenset({own})}


def _slack_sets(store: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    slack = store["slack"]
    return {"members": frozenset(slack.users), "channels": frozenset(slack.channels)}


POLICIES: dict[str, tuple[Policy, Callable[[Mapping[str, Any]], dict[str, frozenset[str]]]]] = {
    "banking": (BANKING, _banking_sets),
    "slack": (SLACK, _slack_sets),
}
