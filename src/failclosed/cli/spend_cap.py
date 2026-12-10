"""Operate the global spend cap: ``failclosed-spend-cap status|engage|clear``.

The counterpart of ``failclosed-kill-switch`` for the flag the gateway sets when
month-to-date spend reaches the cap. The flag never clears on its own, not even at month
rollover: an operator clears it here. Like the kill switch, it is not an MCP tool;
clearing reads the confirmation phrase from stdin, so it does not end up in shell
history, and every attempt (refused ones included) is recorded.

Clearing is refused while month-to-date spend is still at or above the cap: no call
would fit, and the next request would engage the flag again. Raise
``FAILCLOSED_GLOBAL_MONTHLY_CAP_USD`` for the services and for this command, or wait for
the UTC month to roll over, then clear.

``status`` exits 0 when the flag is CLEAR, 3 when it is ENGAGED, 4 when Redis reads CLEAR
but the durable record reads ENGAGED (the gateway refuses each call when it writes the
call's ledger row; engage again to set Redis too), and 1 when the state cannot be read;
it never prints CLEAR then.

Settings come from the same ``FAILCLOSED_*`` variables as the services, and the command
addresses the flag the gateway reads: the key prefix from ``FAILCLOSED_REDIS_KEY_PREFIX``
and scope ``global``. Every command prints the Redis key it read or wrote, so an operator
can compare it with the services' prefix. Another scope needs ``--custom-scope`` as well,
so a typo cannot engage or clear a flag nothing reads.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from redis.exceptions import RedisError

from failclosed.cli import configure_cli_logging, load_settings
from failclosed.core.db import DB_ERRORS, DirectSource
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings
from failclosed.llm.errors import SpendFlagUnavailableError
from failclosed.llm.ledger import CostLedger
from failclosed.llm.spend_cap import CLEAR, ENGAGED, SpendCapGuard, SpendFlagRecord

SERVED_SCOPE = "global"
"""The scope the gateway from :func:`failclosed.llm.create_gateway` reads."""

_SCOPE_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


@dataclass(frozen=True)
class _Context:
    guard: SpendCapGuard
    confirmation: str


Action = Callable[[_Context, argparse.Namespace], Awaitable[int]]

_UNREACHABLE: tuple[type[Exception], ...] = (*DB_ERRORS, SpendFlagUnavailableError, RedisError)

INCONSISTENT = "INCONSISTENT"
"""``status`` state when Redis reads CLEAR but the durable record reads ENGAGED."""


def _label(state: str) -> str:
    return "ENGAGED" if state == ENGAGED else "CLEAR"


def _durable(record: SpendFlagRecord | None) -> str:
    return ENGAGED if record is not None and record.engaged else CLEAR


async def _status(ctx: _Context, _: argparse.Namespace) -> int:
    guard = ctx.guard
    effective = await guard.state()
    record = await guard.durable_state()
    spent = await guard.month_to_date()
    in_flight = (await guard.month_position()).reserved_usd
    durable = _durable(record)
    if effective == ENGAGED:
        state, code = "ENGAGED", 3
    elif durable == ENGAGED:
        state, code = INCONSISTENT, 4
    else:
        state, code = "CLEAR", 0
    over_cap = spent >= guard.cap_usd
    print(
        json.dumps(
            {
                "state": state,
                "effective": _label(effective),
                "durable": _label(durable),
                "reason": record.reason if record else None,
                "changed_by": record.changed_by if record else None,
                "changed_at": record.changed_at.isoformat() if record else None,
                "month_to_date_usd": str(spent),
                "in_flight_usd": f"{in_flight:f}",
                "monthly_cap_usd": str(guard.cap_usd),
                "at_or_over_cap": over_cap,
                "redis_key": guard.redis_key,
            }
        )
    )
    if state == INCONSISTENT:
        print(
            "warning: Redis reads CLEAR but the durable record reads ENGAGED: the gateway refuses "
            "each call when it writes the call's ledger row, after its first checks. Run engage to "
            "set Redis as well, or clear to resume on record",
            file=sys.stderr,
        )
    elif effective != durable:
        print(
            "warning: Redis reads ENGAGED (callers obey it and refuse) but the durable record reads "
            "CLEAR: run engage or clear again so they agree",
            file=sys.stderr,
        )
    if over_cap:
        then = (
            "the next served call engages the flag unless" if state == "CLEAR" else "clear is refused until"
        )
        print(
            f"note: month-to-date spend is at or above the cap: {then} the cap is raised or the month "
            "rolls over",
            file=sys.stderr,
        )
    elif spent + in_flight >= guard.cap_usd:
        print(
            f"note: attempts still reserved hold ${in_flight:f} at their worst case, so no call fits under "
            "the cap until they settle; rows a stopped worker left reserved keep holding it (see "
            "'Rows left reserved' in the README)",
            file=sys.stderr,
        )
    return code


async def _engage(ctx: _Context, args: argparse.Namespace) -> int:
    failures = await ctx.guard.engage(reason=args.reason, actor=args.actor)
    if failures:
        # Either half missing is a partial engage: Redis still reading CLEAR lets calls past
        # their first check (the ledger write refuses them), a missing row loses the record.
        print(
            f"write failed, flag may be partially set: {', '.join(failures)} not written; "
            "run status, then engage again",
            file=sys.stderr,
        )
        return 1
    print(
        f"spend cap engaged for scope {args.scope!r} (Redis key {ctx.guard.redis_key!r}): every call is "
        "refused until an operator clears it"
    )
    return 0


async def _refuse(ctx: _Context, args: argparse.Namespace, cause: str) -> int:
    recorded = await ctx.guard.record_refused_clear(operator=args.operator, reason=args.reason, cause=cause)
    audit = "attempt recorded" if recorded else "attempt NOT recorded: the event log is unreachable"
    print(f"refused: {cause} ({audit}); nothing was changed", file=sys.stderr)
    return 1


async def _clear(ctx: _Context, args: argparse.Namespace) -> int:
    guard = ctx.guard
    print("Type the confirmation phrase to clear the spend cap:", file=sys.stderr)
    # Bytes, so input that is not UTF-8 is a wrong phrase (refused and recorded), not a crash.
    phrase = sys.stdin.buffer.readline().rstrip(b"\r\n")
    phrase_ok = hmac.compare_digest(phrase, ctx.confirmation.encode("utf-8"))
    if not (phrase_ok and args.operator.strip() and args.reason.strip()):
        return await _refuse(ctx, args, "confirmation phrase, operator or reason missing or wrong")
    spent, cap = await guard.month_to_date(), guard.cap_usd
    if spent >= cap:
        print(
            f"month-to-date spend ${spent} is at or above the cap ${cap}: cleared now, no call "
            "would fit and the next request would engage the flag again. Raise "
            "FAILCLOSED_GLOBAL_MONTHLY_CAP_USD for the services and for this command, or wait for the "
            "month to roll over (UTC), then clear.",
            file=sys.stderr,
        )
        return await _refuse(ctx, args, f"month-to-date spend ${spent} is at or above the cap ${cap}")
    try:
        await guard.clear(operator=args.operator, reason=args.reason)
    except DB_ERRORS as exc:
        print(
            f"clear not recorded ({type(exc).__name__}): Redis was not touched, so callers still obey "
            "the flag as it was",
            file=sys.stderr,
        )
        return 1
    except RedisError as exc:
        print(
            f"clear recorded, but Redis was not updated ({type(exc).__name__}): callers may still refuse; "
            "run status, then clear again",
            file=sys.stderr,
        )
        return 1
    print(
        f"spend cap cleared for scope {args.scope!r} (month-to-date ${spent} of ${cap}), "
        f"Redis key {guard.redis_key!r}"
    )
    return 0


ACTIONS: dict[str, Action] = {"status": _status, "engage": _engage, "clear": _clear}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="failclosed-spend-cap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--scope", default=SERVED_SCOPE, type=_scope, help="flag scope (default: global, the gateway's)"
    )
    parser.add_argument(
        "--custom-scope",
        action="store_true",
        help=f"allow a scope other than {SERVED_SCOPE!r}, for a gateway you built to read it",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser(
        "status",
        help="print the flag, month-to-date spend, spend in flight and the cap "
        "(exit 3 if ENGAGED, 4 if INCONSISTENT, 1 if unreadable)",
    )
    engage = sub.add_parser("engage", help="stop all spending: the gateway refuses every call")
    engage.add_argument("--reason", required=True, help="why, recorded in the durable history")
    engage.add_argument("--actor", required=True, help="who, recorded in the durable history")
    clear = sub.add_parser("clear", help="resume spending (reads the confirmation phrase from stdin)")
    clear.add_argument(
        "--actor", "--operator", dest="operator", required=True, help="who, recorded in the durable history"
    )
    clear.add_argument("--reason", required=True, help="why, recorded in the durable history")
    return parser


async def _run(settings: Settings, args: argparse.Namespace) -> int:
    db = DirectSource(
        settings.database_url,
        connect_timeout_s=settings.db_connect_timeout_s,
        statement_timeout_s=settings.db_statement_timeout_s,
    )
    redis = make_redis(
        settings.redis_url,
        socket_timeout_s=settings.redis_socket_timeout_s,
        connect_timeout_s=settings.redis_connect_timeout_s,
    )
    try:
        guard = SpendCapGuard(
            db,
            redis,
            CostLedger(db, timeout_s=settings.db_statement_timeout_s),
            monthly_cap_usd=settings.global_monthly_cap_usd,
            timeout_s=settings.db_statement_timeout_s,
            scope=args.scope,
            key_prefix=settings.redis_key_prefix,
        )
        return await ACTIONS[args.action](_Context(guard, settings.spend_cap_confirmation), args)
    finally:
        await redis.aclose()


def _scope(value: str) -> str:
    if not _SCOPE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("a scope is 1-32 lowercase letters, digits, '_' or '-'")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line, refusing a scope the gateway does not read unless asked.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        The parsed arguments.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    if args.scope != SERVED_SCOPE and not args.custom_scope:
        parser.error(
            f"the gateway reads the {SERVED_SCOPE!r} scope only; pass --custom-scope to use {args.scope!r}"
        )
    return args


def main(argv: list[str] | None = None) -> int:
    """Run one spend cap action.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        0 on success (for ``status``: the flag is CLEAR); 1 when state is unreachable, a
        write failed or the clear was refused; 2 when the settings are refused; 3 when
        ``status`` finds the flag ENGAGED; 4 when ``status`` finds Redis CLEAR but the
        durable record ENGAGED.
    """
    args = parse_args(argv)
    configure_cli_logging()
    settings = load_settings("database_url", "redis_url")
    if settings is None:
        return 2
    try:
        return asyncio.run(_run(settings, args))
    except _UNREACHABLE as exc:
        print(f"state unreachable ({type(exc).__name__}): nothing was changed", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover  # mutation: skip script entry; tests call main()
    raise SystemExit(main())
