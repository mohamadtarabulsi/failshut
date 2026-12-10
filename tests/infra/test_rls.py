"""Row-level security, proven from a login that is not a superuser and cannot bypass RLS.

The probe role is created for the run with a random password, logs in on its own
connection, and is dropped afterwards. Its rows are committed (another connection has
to see them) under random tenant ids and deleted afterwards.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal

import asyncpg
import pytest

from failclosed.core.db import SingleConnectionSource
from failclosed.mcp.repository import APP_ROLE, TenantRepository
from tests.conftest import CONNECT_TIMEOUT_S, DATABASE_URL

PROBE_ROLE = "failclosed_rls_probe"


@dataclass
class Probe:
    conn: asyncpg.Connection
    tenant_a: str
    tenant_b: str


async def _create_probe_role(admin: asyncpg.Connection, password: str) -> None:
    await admin.execute(f"DROP ROLE IF EXISTS {PROBE_ROLE}")
    statement = await admin.fetchval(
        "SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',"
        " $1::text, $2::text)",
        PROBE_ROLE,
        password,
    )
    await admin.execute(statement)
    await admin.execute(f"GRANT {APP_ROLE} TO {PROBE_ROLE}")


@pytest.fixture
async def probe() -> AsyncIterator[Probe]:
    admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    password = secrets.token_urlsafe(24)
    tenant_a, tenant_b = (f"ACCT-RLS-{secrets.token_hex(4).upper()}" for _ in range(2))
    try:
        await _create_probe_role(admin, password)
        await admin.executemany(
            "INSERT INTO tenant_accounts (tenant_id, cash_usd) VALUES ($1, $2)",
            [(tenant_a, Decimal("1000")), (tenant_b, Decimal("2000"))],
        )
        await admin.executemany(
            "INSERT INTO tenant_positions (tenant_id, symbol, quantity) VALUES ($1, $2, $3)",
            [(tenant_a, "ALFA", 10), (tenant_b, "BRVO", 20), (tenant_b, "CHRL", -5)],
        )
        conn = await asyncpg.connect(
            DATABASE_URL, user=PROBE_ROLE, password=password, timeout=CONNECT_TIMEOUT_S
        )
        try:
            yield Probe(conn, tenant_a, tenant_b)
        finally:
            await conn.close()
    finally:
        await admin.execute(
            "DELETE FROM tenant_positions WHERE tenant_id = ANY($1::text[])", [tenant_a, tenant_b]
        )
        await admin.execute(
            "DELETE FROM tenant_accounts WHERE tenant_id = ANY($1::text[])", [tenant_a, tenant_b]
        )
        await admin.execute(f"DROP ROLE IF EXISTS {PROBE_ROLE}")
        await admin.close()


async def test_the_probe_and_app_roles_cannot_bypass_rls(probe: Probe) -> None:
    roles = await probe.conn.fetch(
        "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles "
        "WHERE rolname = ANY($1::text[]) ORDER BY rolname",
        [APP_ROLE, PROBE_ROLE],
    )
    assert [(r["rolname"], r["rolsuper"], r["rolbypassrls"]) for r in roles] == [
        (APP_ROLE, False, False),
        (PROBE_ROLE, False, False),
    ]
    assert await probe.conn.fetchval("SELECT current_user") == PROBE_ROLE
    tables = await probe.conn.fetch(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relname IN ('tenant_accounts', 'tenant_positions') ORDER BY relname"
    )
    assert [tuple(t.values()) for t in tables] == [
        ("tenant_accounts", True, True),
        ("tenant_positions", True, True),
    ]


async def test_no_tenant_set_reads_nothing(probe: Probe) -> None:
    assert await probe.conn.fetchval("SELECT count(*) FROM tenant_positions") == 0
    assert await probe.conn.fetchval("SELECT count(*) FROM tenant_accounts") == 0
    named = await probe.conn.fetchval(
        "SELECT count(*) FROM tenant_positions WHERE tenant_id = $1", probe.tenant_b
    )
    assert named == 0, "naming a tenant in WHERE does not get around the policy"


async def test_a_tenant_sees_only_its_own_rows(probe: Probe) -> None:
    await probe.conn.execute("SELECT set_config('app.tenant_id', $1, false)", probe.tenant_a)
    rows = await probe.conn.fetch("SELECT tenant_id, symbol FROM tenant_positions")
    assert [(r["tenant_id"], r["symbol"]) for r in rows] == [(probe.tenant_a, "ALFA")]
    other = await probe.conn.fetchval(
        "SELECT count(*) FROM tenant_positions WHERE tenant_id = $1", probe.tenant_b
    )
    assert other == 0
    assert await probe.conn.fetchval("SELECT cash_usd FROM tenant_accounts") == Decimal("1000")


async def test_the_app_role_cannot_write(probe: Probe) -> None:
    await probe.conn.execute("SELECT set_config('app.tenant_id', $1, false)", probe.tenant_a)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await probe.conn.execute(
            "INSERT INTO tenant_positions (tenant_id, symbol, quantity) VALUES ($1, 'DLTA', 1)",
            probe.tenant_a,
        )


async def test_the_repository_reads_as_the_app_role_and_leaves_no_trace(
    db: SingleConnectionSource, db_conn: asyncpg.Connection
) -> None:
    await db_conn.execute("INSERT INTO tenant_accounts (tenant_id, cash_usd) VALUES ('ACCT-DEMO-0001', 500)")
    await db_conn.execute("INSERT INTO tenant_accounts (tenant_id, cash_usd) VALUES ('ACCT-DEMO-0002', 900)")
    await db_conn.execute(
        "INSERT INTO tenant_positions (tenant_id, symbol, quantity) VALUES ('ACCT-DEMO-0002', 'BRVO', 7)"
    )
    session_user = await db_conn.fetchval("SELECT current_user")
    book = await TenantRepository(db, timeout_s=5).book("ACCT-DEMO-0001")
    assert book.cash_usd == Decimal("500")
    assert book.positions == ()
    assert await db_conn.fetchval("SELECT current_user") == session_user
    assert await db_conn.fetchval("SELECT current_setting('app.tenant_id', true)") in ("", None)
