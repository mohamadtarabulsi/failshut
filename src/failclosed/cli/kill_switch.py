"""Operate the kill switch: ``failclosed-kill-switch status|engage|clear``.

The switch is deliberately not an MCP tool: an agent can be stopped by it but can never
clear it. Clearing reads the confirmation phrase from stdin, so it does not end up in
shell history, and every attempt (refused ones included) is recorded.

Settings come from the same ``FAILCLOSED_*`` variables as the services. Every command
prints the Redis key it read or wrote, so an operator can compare it with the services'
``FAILCLOSED_REDIS_KEY_PREFIX``. Log lines go to standard error. ``status`` prints one
JSON object on standard output (an unreadable Redis reads as HALT, as the services read
it); when the durable row in Postgres cannot be read it prints nothing there and exits 1.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Awaitable, Callable

from redis.exceptions import RedisError

from failclosed.cli import configure_cli_logging, load_settings
from failclosed.core.db import DB_ERRORS, DirectSource
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings
from failclosed.rails.kill_switch import (
    KillMode,
    KillSwitch,
    KillSwitchConfirmationError,
    KillSwitchWriteError,
)

Action = Callable[[KillSwitch, argparse.Namespace], Awaitable[int]]

SERVED_SCOPE = "global"
"""The scope the MCP server from :func:`failclosed.mcp.create_mcp_app` reads."""

_SCOPE_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


async def _status(switch: KillSwitch, _: argparse.Namespace) -> int:
    live = await switch.mode()
    durable = await switch.durable_state()
    print(
        json.dumps(
            {
                "effective_mode": live.value,
                "durable_mode": durable.mode.value if durable else None,
                "reason": durable.reason if durable else None,
                "changed_by": durable.changed_by if durable else None,
                "changed_at": durable.changed_at.isoformat() if durable and durable.changed_at else None,
                "redis_key": switch.redis_key,
            }
        )
    )
    return 0 if live is KillMode.CLEAR else 3


async def _engage(switch: KillSwitch, args: argparse.Namespace) -> int:
    await switch.engage(KillMode(args.mode), reason=args.reason, actor=args.actor)
    print(
        f"kill switch engaged: {args.mode} (scope {args.scope}, Redis key {switch.redis_key!r}, "
        f"effective mode {(await switch.mode()).value})"
    )
    return 0


async def _clear(switch: KillSwitch, args: argparse.Namespace) -> int:
    print("Type the confirmation phrase to clear the kill switch:", file=sys.stderr)
    # Bytes, so a CRLF line ending is stripped and input that is not UTF-8 is a wrong phrase
    # (refused and recorded), not a crash. surrogateescape keeps every byte, as the
    # environment the configured phrase comes from does.
    phrase = sys.stdin.buffer.readline().rstrip(b"\r\n").decode("utf-8", "surrogateescape")
    await switch.clear(confirmation=phrase, actor=args.actor, reason=args.reason)
    print(f"kill switch cleared (scope {args.scope}, Redis key {switch.redis_key!r})")
    return 0


_UNREACHABLE: tuple[type[Exception], ...] = (*DB_ERRORS, RedisError)

ACTIONS: dict[str, Action] = {"status": _status, "engage": _engage, "clear": _clear}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="failclosed-kill-switch", description=__doc__)
    parser.add_argument(
        "--scope",
        default=SERVED_SCOPE,
        type=_scope,
        help=f"switch scope (default: {SERVED_SCOPE}, the one the MCP server reads)",
    )
    parser.add_argument(
        "--custom-scope",
        action="store_true",
        help=f"allow a scope other than {SERVED_SCOPE!r}, for a server you built to read it",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser(
        "status",
        help="print the effective and durable mode "
        "(exit 3 if PAUSE or HALT or Redis is unreadable, 1 if Postgres is unreadable)",
    )
    engage = sub.add_parser("engage", help="PAUSE or HALT every tool")
    engage.add_argument(
        "--mode",
        choices=[KillMode.PAUSE.value, KillMode.HALT.value],
        default="HALT",
        help="recorded as given; both modes refuse every tool call (default: HALT)",
    )
    clear = sub.add_parser("clear", help="resume (reads the confirmation phrase from stdin)")
    for command in (engage, clear):
        command.add_argument("--reason", required=True, help="why, recorded in the durable history")
        command.add_argument("--actor", required=True, help="who, recorded in the durable history")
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
        switch = KillSwitch.from_settings(settings, db, redis, scope=args.scope)
        return await ACTIONS[args.action](switch, args)
    finally:
        await redis.aclose()


def _scope(value: str) -> str:
    if not _SCOPE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("a scope is 1-32 lowercase letters, digits, '_' or '-'")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line, refusing a scope the server does not read unless asked.

    A typo such as ``--scope Global`` or ``--scope globl`` would otherwise engage a switch
    nothing reads and report success while the agent keeps running.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        The parsed arguments.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    if args.scope != SERVED_SCOPE and not args.custom_scope:
        parser.error(
            f"the MCP server reads the {SERVED_SCOPE!r} scope only; pass --custom-scope to use {args.scope!r}"
        )
    return args


def main(argv: list[str] | None = None) -> int:
    """Run one kill switch action.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        0 on success; 1 when a write failed, the clear was refused, or Postgres could not be
        read (``status`` then prints nothing on standard output); 2 when the settings are
        refused; 3 when ``status`` finds the switch engaged or Redis unreadable.
    """
    args = parse_args(argv)
    configure_cli_logging()
    settings = load_settings("database_url", "redis_url")
    if settings is None:
        return 2
    try:
        return asyncio.run(_run(settings, args))
    except KillSwitchConfirmationError:
        print(
            "refused: confirmation phrase, actor or reason missing or wrong (attempt recorded)",
            file=sys.stderr,
        )
        return 1
    except KillSwitchWriteError as exc:
        print(f"write failed, switch may be partially set: {exc}", file=sys.stderr)
        return 1
    except _UNREACHABLE as exc:
        print(f"state unreachable ({type(exc).__name__}): nothing was changed", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
