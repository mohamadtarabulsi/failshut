"""The migrations run as a login role without superuser rights, the way a DBA sets one up.

Roles are cluster-wide, so each test makes a login role with a random name and a database
that role owns, and drops both afterwards. ``failclosed_app`` itself already exists: the
suite's own migrations made it.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
import pytest
import structlog

from failclosed.cli import migrate
from failclosed.core.db import load_migrations
from failclosed.mcp.repository import APP_ROLE
from tests.conftest import CONNECT_TIMEOUT_S, DATABASE_URL, MIGRATIONS

SCHEMA = "acme_failclosed"


@pytest.fixture(autouse=True)
def default_logging() -> Iterator[None]:
    yield
    structlog.reset_defaults()


@dataclass(frozen=True)
class Login:
    role: str
    password: str
    database: str

    def url(self, query: str = "") -> str:
        server = DATABASE_URL.rsplit("/", 1)[0].split("@", 1)[1]
        return f"postgresql://{self.role}:{self.password}@{server}/{self.database}{query}"


@asynccontextmanager
async def _login(*, createrole: bool, member: bool) -> AsyncIterator[Login]:
    """A login role (never superuser or BYPASSRLS) and a database it owns, with a schema of its own."""
    login = Login(
        role=f"failclosed_mig_{uuid.uuid4().hex[:10]}",
        password=secrets.token_urlsafe(24),
        database=f"failclosed_scratch_{uuid.uuid4().hex[:12]}",
    )
    admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        create = await admin.fetchval(
            "SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB %s PASSWORD %L',"
            " $1::text, $2::text, $3::text)",
            login.role,
            "CREATEROLE" if createrole else "NOCREATEROLE",
            login.password,
        )
        await admin.execute(create)
        if member:
            await admin.execute(f'GRANT {APP_ROLE} TO "{login.role}"')  # what a DBA runs once
        await admin.execute(f'CREATE DATABASE "{login.database}" OWNER "{login.role}"')
        conn = await asyncpg.connect(login.url(), timeout=CONNECT_TIMEOUT_S)
        try:
            await conn.execute(f"CREATE SCHEMA {SCHEMA}")
        finally:
            await conn.close(timeout=CONNECT_TIMEOUT_S)
        yield login
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{login.database}" WITH (FORCE)')
        await admin.execute(f'DROP ROLE IF EXISTS "{login.role}"')
        await admin.close(timeout=CONNECT_TIMEOUT_S)


async def _migrate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str
) -> tuple[int, str, str]:
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", url)
    code = await asyncio.to_thread(migrate.main, [])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


async def test_a_login_role_a_dba_made_a_member_of_the_app_role_runs_every_migration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _login(createrole=False, member=True) as login:
        code, out, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
        assert code == 0, err
        assert "db.migration_applied" in err, "log lines go to standard error"
        assert f"applied {len(load_migrations(MIGRATIONS))} migration(s)" in out
        assert f"(database {login.database!r}, schema {SCHEMA!r})" in out
        assert (await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}")))[:2] == (
            0,
            f"applied 0 migration(s) (database {login.database!r}, schema {SCHEMA!r})\n",
        )
        conn = await asyncpg.connect(login.url(), timeout=CONNECT_TIMEOUT_S)
        try:
            owner = await conn.fetchval(
                "SELECT tableowner FROM pg_tables WHERE schemaname = $1 AND tablename = 'llm_cost_ledger'",
                SCHEMA,
            )
            assert owner == login.role, "the login role owns the tables it made"
            async with conn.transaction():
                await conn.execute(f"SET LOCAL search_path = {SCHEMA}")
                await conn.execute(f"SET LOCAL ROLE {APP_ROLE}")
                assert await conn.fetchval("SELECT count(*) FROM tenant_accounts") == 0, "the app role reads"
        finally:
            await conn.close(timeout=CONNECT_TIMEOUT_S)


async def test_a_role_that_may_not_switch_to_the_app_role_is_told_what_a_dba_must_grant(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CREATEROLE is not enough once ``failclosed_app`` exists: only its creator holds ADMIN on it."""
    async with _login(createrole=True, member=False) as login:
        code, _, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
    assert code == 1
    assert f"role {login.role} may not switch to failclosed_app and may not grant it to itself" in err
    assert f"hint: A DBA runs: GRANT failclosed_app TO {login.role}; then migrate again." in err


async def test_sql_printed_for_another_migration_tool_records_its_versions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert migrate.main(["--print-sql"]) == 0
    printed = capsys.readouterr().out
    async with _login(createrole=False, member=True) as login:
        conn = await asyncpg.connect(login.url(), timeout=CONNECT_TIMEOUT_S)
        try:
            await conn.execute(f"SET search_path = {SCHEMA}")
            await conn.execute(printed)  # what the project's own migration tool runs
        finally:
            await conn.close(timeout=CONNECT_TIMEOUT_S)
        code, out, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
    assert (code, out) == (0, f"applied 0 migration(s) (database {login.database!r}, schema {SCHEMA!r})\n"), (
        err
    )
