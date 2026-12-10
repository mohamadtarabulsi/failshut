"""Demo tenants: two synthetic accounts and their positions (idempotent)."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import asyncpg

from failclosed.core.settings import Settings

TENANT_A = "ACCT-DEMO-0001"
TENANT_B = "ACCT-DEMO-0002"

ACCOUNTS = ((TENANT_A, Decimal("50000.00")), (TENANT_B, Decimal("1000.00")))
POSITIONS = ((TENANT_A, "ALFA", 100), (TENANT_A, "CHRL", 20), (TENANT_B, "BRVO", 50))


async def seed(conn: asyncpg.Connection, *, timeout_s: float) -> None:
    """Insert the demo tenants unless they exist.

    Args:
        conn: A connection allowed to write the tenant tables (the migration owner).
        timeout_s: Statement timeout.
    """
    async with conn.transaction():
        await conn.executemany(
            "INSERT INTO tenant_accounts (tenant_id, cash_usd) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            ACCOUNTS,
            timeout=timeout_s,
        )
        await conn.executemany(
            "INSERT INTO tenant_positions (tenant_id, symbol, quantity) VALUES ($1, $2, $3) "
            "ON CONFLICT DO NOTHING",
            POSITIONS,
            timeout=timeout_s,
        )


async def _main() -> None:
    settings = Settings.from_env()
    settings.require("database_url")
    conn = await asyncpg.connect(settings.database_url, timeout=settings.db_connect_timeout_s)
    try:
        await seed(conn, timeout_s=settings.db_statement_timeout_s)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(_main())
    print(f"seeded {len(ACCOUNTS)} demo tenants")
