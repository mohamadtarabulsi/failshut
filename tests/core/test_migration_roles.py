"""The migrations run as a login role without superuser rights, the way a DBA sets one up.

Roles are cluster-wide, so each test makes a login role with a random name and a database
that role owns, and drops both afterwards (and any app role it made for itself).
``failclosed_app`` itself already exists: the suite's own migrations made it.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
import pytest
import redis.asyncio as aioredis
import structlog

from failclosed.cli import kill_switch as kill_switch_cli
from failclosed.cli import migrate
from failclosed.core.db import SingleConnectionSource, load_migrations
from failclosed.mcp.repository import APP_ROLE, TenantRepository
from tests.conftest import CONNECT_TIMEOUT_S, DATABASE_URL, MIGRATIONS, REDIS_URL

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


def _admin_url(database: str) -> str:
    return DATABASE_URL.rsplit("/", 1)[0] + "/" + database


@asynccontextmanager
async def _app_role(*, create: bool = True) -> AsyncIterator[str]:
    """A name for an app role, made as a DBA would (``CREATE ROLE ... NOLOGIN NOBYPASSRLS``)
    unless ``create`` is false, and dropped afterwards. Enter it before the login roles that
    use it, so their databases, which hold its grants, are dropped first.
    """
    name = f"failclosed_mig_{uuid.uuid4().hex[:10]}_app"
    admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        if create:
            await admin.execute(f'CREATE ROLE "{name}" NOLOGIN NOBYPASSRLS')
        yield name
    finally:
        await admin.execute(f'DROP ROLE IF EXISTS "{name}"')
        await admin.close(timeout=CONNECT_TIMEOUT_S)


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
    assert (
        f"migration 0005_tenant_rls failed: RaiseError: role {login.role} may not switch to failclosed_app"
        in err
    )
    assert (
        f"hint: A DBA runs: GRANT failclosed_app TO {login.role}{await _set_true()}; then migrate again."
        in err
    )


async def _set_true() -> str:
    """From Postgres 16 on, the hint names the SET option: a plain GRANT keeps an existing SET FALSE."""
    admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        version = int(await admin.fetchval("SHOW server_version_num"))
    finally:
        await admin.close(timeout=CONNECT_TIMEOUT_S)
    return " WITH SET TRUE" if version >= 160000 else ""


def _hinted(err: str) -> str:
    """The statement a migration's hint tells a DBA to run."""
    found = re.search(r"^hint: A DBA runs: (.+); then migrate again\.$", err, re.MULTILINE)
    assert found, err
    return found.group(1)


async def test_a_membership_without_the_set_option_gets_a_hint_that_fixes_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _login(createrole=False, member=False) as login:
        admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
        try:
            if await _set_true():
                await admin.execute(f'GRANT {APP_ROLE} TO "{login.role}" WITH SET FALSE')
            code, _, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
            assert code == 1
            await admin.execute(_hinted(err))  # the DBA runs what the hint says, literally
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)
        code, out, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
    assert code == 0, err
    assert "applied 3 migration(s): 0005_tenant_rls, 0006_pit_observations, 0007_" in out


async def test_a_role_that_may_not_create_the_app_role_is_told_what_a_dba_must_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _app_role(create=False) as app_role, _login(createrole=False, member=False) as login:
        monkeypatch.setenv("FAILCLOSED_DB_APP_ROLE", app_role)
        code, _, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
        assert code == 1
        assert (
            f"migration 0005_tenant_rls failed: RaiseError: role {login.role} may not create role {app_role}"
            in err
        )
        hinted = _hinted(err)
        assert hinted == f"CREATE ROLE {app_role} NOLOGIN NOBYPASSRLS; GRANT {app_role} TO {login.role}"
        admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
        try:
            await admin.execute(hinted)  # the DBA runs what the hint says, literally
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)
        code, _, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
        assert code == 0, err


async def test_a_schema_the_app_role_cannot_reach_stops_the_migration_with_a_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The login role may create in the schema but not grant on it: GRANT would only warn."""
    async with _login(createrole=False, member=True) as login:
        admin = await asyncpg.connect(_admin_url(login.database), timeout=CONNECT_TIMEOUT_S)
        try:
            await admin.execute("CREATE SCHEMA dba_owned")  # owned by the DBA, not the login role
            await admin.execute(f'GRANT USAGE, CREATE ON SCHEMA dba_owned TO "{login.role}"')
            code, _, err = await _migrate(monkeypatch, capsys, login.url("?search_path=dba_owned"))
            assert code == 1
            assert f"role {login.role} may not grant USAGE on schema dba_owned to failclosed_app" in err
            assert _hinted(err) == "GRANT USAGE ON SCHEMA dba_owned TO failclosed_app"
            await admin.execute(_hinted(err))
            code, _, err = await _migrate(monkeypatch, capsys, login.url("?search_path=dba_owned"))
            assert code == 0, err
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)
        conn = await asyncpg.connect(login.url("?search_path=dba_owned"), timeout=CONNECT_TIMEOUT_S)
        try:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {APP_ROLE}")
                assert await conn.fetchval("SELECT count(*) FROM tenant_accounts") == 0, "the app role reads"
        finally:
            await conn.close(timeout=CONNECT_TIMEOUT_S)


async def test_a_schema_the_login_role_may_not_create_in_is_named_with_the_grant_that_fixes_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A DBA made the schema and granted the login role nothing on it, or only USAGE."""
    async with _login(createrole=False, member=True) as login:
        admin = await asyncpg.connect(_admin_url(login.database), timeout=CONNECT_TIMEOUT_S)
        try:
            await admin.execute("CREATE SCHEMA dba_owned")
            await admin.execute(f"GRANT USAGE ON SCHEMA dba_owned TO {APP_ROLE}")
            for granted in ("", f'GRANT USAGE ON SCHEMA dba_owned TO "{login.role}"'):
                if granted:
                    await admin.execute(granted)
                code, _, err = await _migrate(monkeypatch, capsys, login.url("?search_path=dba_owned"))
                assert code == 1
                assert (
                    "migration failed: InsufficientPrivilegeError: "
                    f"role {login.role} may not create tables in schema dba_owned"
                ) in err
                assert _hinted(err) == f"GRANT USAGE, CREATE ON SCHEMA dba_owned TO {login.role}"
            await admin.execute(_hinted(err))  # the DBA runs what the hint says, literally
            code, out, err = await _migrate(monkeypatch, capsys, login.url("?search_path=dba_owned"))
            assert code == 0, err
            assert f"applied {len(load_migrations(MIGRATIONS))} migration(s)" in out
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)


async def test_a_search_path_that_names_no_existing_schema_is_refused_before_anything_is_created(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _login(createrole=False, member=True) as login:
        code, _, err = await _migrate(monkeypatch, capsys, login.url("?search_path=not_created_yet"))
        assert code == 1
        assert "InvalidSchemaNameError: no schema on the search_path (not_created_yet) exists" in err
        assert "hint: Create the schema that FAILCLOSED_DATABASE_URL names, then migrate again." in err
        conn = await asyncpg.connect(login.url(), timeout=CONNECT_TIMEOUT_S)
        try:
            made = await conn.fetchval("SELECT count(*) FROM pg_tables WHERE tableowner = $1", login.role)
        finally:
            await conn.close(timeout=CONNECT_TIMEOUT_S)
        assert made == 0


async def test_deployments_that_share_a_cluster_cannot_read_each_others_tenants(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each deployment names its own app role; A by failclosed-migrate, B by the printed SQL."""
    async with (
        _app_role() as a_role,
        _app_role() as b_role,
        _login(createrole=False, member=False) as a,
        _login(createrole=False, member=False) as b,
    ):
        roles = {a.role: a_role, b.role: b_role}
        admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
        try:
            for login, role in roles.items():
                await admin.execute(f"GRANT {role} TO {login}")  # the DBA path, once per deployment
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)
        monkeypatch.setenv("FAILCLOSED_DB_APP_ROLE", a_role)
        code, _, err = await _migrate(monkeypatch, capsys, a.url(f"?search_path={SCHEMA}"))
        assert code == 0, err
        monkeypatch.setenv("FAILCLOSED_DB_APP_ROLE", b_role)
        assert migrate.main(["--print-sql"]) == 0
        printed = capsys.readouterr().out
        assert f"SET failclosed.app_role = '{b_role}';" in printed
        for login, sql in ((a, "SELECT 1"), (b, printed)):
            conn = await asyncpg.connect(login.url(f"?search_path={SCHEMA}"), timeout=CONNECT_TIMEOUT_S)
            try:
                await conn.execute(sql)
                async with conn.transaction():  # the documented way to write a tenant's row
                    await conn.execute("SELECT set_config('app.tenant_id', 'ACCT-DEMO-0001', true)")
                    await conn.execute("INSERT INTO tenant_accounts VALUES ('ACCT-DEMO-0001', 1000)")
                repository = TenantRepository(
                    SingleConnectionSource(conn), timeout_s=5, app_role=roles[login.role]
                )
                book = await repository.book("ACCT-DEMO-0001")
                assert book.cash_usd == 1000, "each deployment reads its own tenants through its own role"
            finally:
                await conn.close(timeout=CONNECT_TIMEOUT_S)
        for reader, owner in ((a, b), (b, a)):
            # PUBLIC may connect to every database: the schema and tables are what stay closed.
            url = reader.url().replace(f"/{reader.database}", f"/{owner.database}")
            conn = await asyncpg.connect(url, timeout=CONNECT_TIMEOUT_S)
            try:
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.fetch(f"SELECT * FROM {SCHEMA}.tenant_accounts")  # noqa: S608 - a constant
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(f"SET ROLE {roles[owner.role]}")
            finally:
                await conn.close(timeout=CONNECT_TIMEOUT_S)


async def test_sql_printed_for_a_dba_works_when_applied_as_the_login_role(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A superuser applies the file after SET ROLE and SET search_path, as its header says."""
    assert migrate.main(["--print-sql"]) == 0
    printed = capsys.readouterr().out
    assert "Apply this file as the login role in\n-- FAILCLOSED_DATABASE_URL, with the search_path" in printed
    prefix = f"fcmig{uuid.uuid4().hex[:8]}"
    async with _login(createrole=False, member=True) as login:
        admin = await asyncpg.connect(_admin_url(login.database), timeout=CONNECT_TIMEOUT_S)
        try:
            await admin.execute(f'SET ROLE "{login.role}"')
            await admin.execute(f"SET search_path = {SCHEMA}")
            await admin.execute(printed)
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)
        code, out, err = await _migrate(monkeypatch, capsys, login.url(f"?search_path={SCHEMA}"))
        assert (code, out) == (
            0,
            f"applied 0 migration(s) (database {login.database!r}, schema {SCHEMA!r})\n",
        ), err
        monkeypatch.setenv("FAILCLOSED_REDIS_URL", REDIS_URL)
        monkeypatch.setenv("FAILCLOSED_REDIS_KEY_PREFIX", prefix)
        try:
            engage = ["engage", "--reason", "drill", "--actor", "ops"]
            assert await asyncio.to_thread(kill_switch_cli.main, engage) == 0, capsys.readouterr().err
        finally:
            redis = aioredis.Redis.from_url(REDIS_URL, socket_timeout=1)
            try:
                await redis.delete(f"{prefix}:killswitch:global")
            finally:
                await redis.aclose()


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
