"""The four ``make demo`` scenarios. Each checks what it prints, so the demo is also a smoke test."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import redis.asyncio as aioredis

from failclosed.core.clock import ManualClock
from failclosed.core.db import ConnectionSource
from failclosed.core.settings import DEFAULT_APP_ROLE

CONFIRMATION = "resume: the demo operator has checked the cause"


class DemoFailure(AssertionError):
    """A scenario did not behave as it claims."""


def expect(condition: bool, claim: str) -> None:
    """Fail the demo if ``condition`` is false.

    Args:
        condition: What the scenario just observed.
        claim: What it is supposed to show.

    Raises:
        DemoFailure: The claim does not hold.
    """
    if not condition:
        raise DemoFailure(claim)


@dataclass(frozen=True)
class DemoContext:
    """Real Postgres (one rolled-back transaction) and Redis (a throwaway prefix)."""

    db: ConnectionSource
    redis: aioredis.Redis
    key_prefix: str
    clock: ManualClock
    out: Callable[[str], None]
    app_role: str = DEFAULT_APP_ROLE  # FAILCLOSED_DB_APP_ROLE: the role tenant reads run as
