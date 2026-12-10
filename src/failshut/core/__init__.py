"""Shared building blocks: money, clocks, storage plumbing, settings and logging."""

from __future__ import annotations

from failshut.core.clock import (
    Clock,
    ManualClock,
    SystemClock,
)
from failshut.core.db import (
    ConnectionSource,
    DirectSource,
    MigrationsNotFoundError,
    PoolSource,
    apply_migrations,
    create_pool,
    load_migrations,
    packaged_migrations,
)
from failshut.core.decimal_money import (
    MoneyError,
    to_money,
    to_non_negative_money,
)
from failshut.core.logging import (
    configure_logging,
)
from failshut.core.redis_client import (
    make_redis,
)
from failshut.core.settings import (
    MissingSettingError,
    Settings,
    UnknownSettingError,
)

__all__ = [
    "Clock",
    "ConnectionSource",
    "DirectSource",
    "ManualClock",
    "MigrationsNotFoundError",
    "MissingSettingError",
    "MoneyError",
    "PoolSource",
    "Settings",
    "SystemClock",
    "UnknownSettingError",
    "apply_migrations",
    "configure_logging",
    "create_pool",
    "load_migrations",
    "make_redis",
    "packaged_migrations",
    "to_money",
    "to_non_negative_money",
]
