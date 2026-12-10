"""Operator commands against the real database and Redis."""

from __future__ import annotations

import asyncio
import io
import json
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest
import redis.asyncio as aioredis
import structlog

from failclosed.cli import kill_switch as cli
from failclosed.cli import migrate
from tests.conftest import CONNECT_TIMEOUT_S, DATABASE_URL, MIGRATIONS, REDIS_URL

PHRASE = "resume: the drill is over and checked"


@pytest.fixture(autouse=True)
def default_logging() -> Iterator[None]:
    yield
    structlog.reset_defaults()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", REDIS_URL)
    monkeypatch.setenv("FAILCLOSED_KILL_SWITCH_CONFIRMATION", PHRASE)


async def _cleanup(scope: str) -> list[str]:
    conn = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    redis = aioredis.Redis.from_url(REDIS_URL, socket_timeout=1)
    try:
        events = await conn.fetch("SELECT action FROM kill_switch_events WHERE scope = $1 ORDER BY id", scope)
        await conn.execute("DELETE FROM kill_switch_events WHERE scope = $1", scope)
        await conn.execute("DELETE FROM kill_switch_state WHERE scope = $1", scope)
        await redis.delete(f"failclosed:killswitch:{scope}")
        return [row["action"] for row in events]
    finally:
        await redis.aclose()
        await conn.close()


async def _redis_mode(scope: str) -> str | None:
    redis = aioredis.Redis.from_url(REDIS_URL, socket_timeout=1, decode_responses=True)
    try:
        value = await redis.get(f"failclosed:killswitch:{scope}")
    finally:
        await redis.aclose()
    return None if value is None else str(value)


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    stdin: str | bytes = "",
) -> tuple[int, str]:
    raw = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    # As standard input reads on POSIX: no newline translation, and undecodable bytes kept.
    monkeypatch.setattr(
        "sys.stdin",
        io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="surrogateescape", newline="\n"),
    )
    code = cli.main(argv)
    return code, capsys.readouterr().out


@pytest.mark.usefixtures("env")
def test_kill_switch_cli_round_trip(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scope = f"cli-{uuid.uuid4().hex[:8]}"
    base = ["--scope", scope, "--custom-scope"]
    try:
        code, out = _run(monkeypatch, capsys, [*base, "status"])
        assert code == 3, "a scope with no durable row reads as HALT"
        assert json.loads(out)["effective_mode"] == "HALT"

        code, out = _run(
            monkeypatch, capsys, [*base, "engage", "--mode", "PAUSE", "--reason", "drill", "--actor", "ops"]
        )
        assert code == 0
        assert f"Redis key 'failclosed:killswitch:{scope}'" in out, "the operator sees which key was written"
        status = json.loads(_run(monkeypatch, capsys, [*base, "status"])[1])
        assert (status["effective_mode"], status["redis_key"]) == ("PAUSE", f"failclosed:killswitch:{scope}")
        assert status["changed_at"] is not None

        wrong = ["clear", "--reason", "drill over", "--actor", "ops"]
        assert _run(monkeypatch, capsys, [*base, *wrong], stdin="yes\n")[0] == 1
        assert _run(monkeypatch, capsys, [*base, *wrong], stdin=PHRASE + "\n")[0] == 0
        code, out = _run(monkeypatch, capsys, [*base, "status"])
        assert code == 0
        assert json.loads(out)["durable_mode"] == "CLEAR"
    finally:
        actions = asyncio.run(_cleanup(scope))
    assert actions == ["engage", "clear_refused", "clear"]


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize(
    ("stdin", "code", "recorded"),
    [(b"\xff\n", 1, "clear_refused"), ((PHRASE + "\r\n").encode("utf-8"), 0, "clear")],
    ids=["not-utf-8", "crlf"],
)
def test_clear_reads_the_phrase_as_bytes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdin: bytes,
    code: int,
    recorded: str,
) -> None:
    scope = f"cli-{uuid.uuid4().hex[:8]}"
    base = ["--scope", scope, "--custom-scope"]
    try:
        assert _run(monkeypatch, capsys, [*base, "engage", "--reason", "drill", "--actor", "ops"])[0] == 0
        clear = [*base, "clear", "--reason", "drill over", "--actor", "ops"]
        assert _run(monkeypatch, capsys, clear, stdin=stdin)[0] == code
    finally:
        actions = asyncio.run(_cleanup(scope))
    assert actions == ["engage", recorded], "a wrong phrase is recorded; a CRLF line ending is no part of one"


@pytest.mark.usefixtures("env")
def test_status_prints_only_json_on_stdout_while_log_lines_go_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("FAILCLOSED_REDIS_CONNECT_TIMEOUT_S", "0.2")
    assert cli.main(["status"]) == 3
    captured = capsys.readouterr()
    assert json.loads(captured.out)["effective_mode"] == "HALT", "an abnormal state still parses"
    assert "kill_switch.redis_unreadable" in captured.err


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("unset", ["FAILCLOSED_DATABASE_URL", "FAILCLOSED_REDIS_URL"])
def test_a_store_left_unset_is_refused_rather_than_defaulted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unset: str
) -> None:
    async def no_store(*args: object) -> int:
        raise AssertionError("reached a store nobody named")

    monkeypatch.delenv(unset)
    monkeypatch.setattr(cli, "_run", no_store)
    monkeypatch.setattr(migrate, "_run", no_store)
    for argv in (["engage", "--reason", "drill", "--actor", "ops"], ["status"]):
        assert cli.main(argv) == 2
        assert (
            capsys.readouterr().err
            == f"settings refused: {unset} not set: there is no default, so name the store explicitly\n"
        )
    if unset == "FAILCLOSED_DATABASE_URL":
        assert migrate.main([]) == 2
        assert unset in capsys.readouterr().err


@pytest.mark.usefixtures("env")
def test_engage_still_stops_tools_while_postgres_is_down(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scope = f"cli-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", "postgresql://nobody:nothing@localhost:1/none")
    monkeypatch.setenv("FAILCLOSED_DB_CONNECT_TIMEOUT_S", "0.5")
    try:
        engage = ["engage", "--reason", "db down", "--actor", "ops"]
        code = cli.main(["--scope", scope, "--custom-scope", *engage])
        assert code == 1
        assert "partially set" in capsys.readouterr().err
        code, out = _run(monkeypatch, capsys, ["--scope", scope, "--custom-scope", "status"])
        assert code == 1, "status cannot read the durable row, so it reports failure"
        assert out == "", "and prints nothing a status probe could parse as a state"
    finally:
        monkeypatch.setenv("FAILCLOSED_DATABASE_URL", DATABASE_URL)
        live = asyncio.run(_redis_mode(scope))
        asyncio.run(_cleanup(scope))
    assert live == "HALT", "Redis was written first, so every tool already refuses"


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize(
    ("name", "value", "named"),
    [
        ("FAILCLOSED_DATABSE_URL", "postgresql://failclosed@localhost:1/none", "FAILCLOSED_DATABSE_URL"),
        ("FAILCLOSED_PROVIDER_TIMEOUT_S", "inf", "FAILCLOSED_PROVIDER_TIMEOUT_S"),
        ("FAILCLOSED_DAILY_CAP_USD_PER_PROVIDER", "-5", "FAILCLOSED_DAILY_CAP_USD_PER_PROVIDER"),
    ],
    ids=["unknown-name", "infinite-timeout", "negative-cap"],
)
def test_bad_settings_are_a_one_line_refusal_that_touches_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str, value: str, named: str
) -> None:
    scope = f"cli-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv(name, value)
    try:
        for command in (
            lambda: cli.main(
                ["--scope", scope, "--custom-scope", "engage", "--reason", "drill", "--actor", "ops"]
            ),
            lambda: cli.main(["--scope", scope, "--custom-scope", "status"]),
            lambda: migrate.main([]),
        ):
            assert command() == 2
            err = capsys.readouterr().err
            assert err.count("\n") == 1
            assert err.startswith("settings refused:")
            assert named in err
    finally:
        live = asyncio.run(_redis_mode(scope))
        actions = asyncio.run(_cleanup(scope))
    assert live is None
    assert actions == []


@pytest.mark.usefixtures("env")
def test_migrate_cli_is_idempotent(capsys: pytest.CaptureFixture[str]) -> None:
    assert migrate.main([]) == 0, "the packaged migrations are the default"
    assert "applied 0 migration(s)" in capsys.readouterr().out
    assert migrate.main(["--dir", str(MIGRATIONS)]) == 0


async def test_migrate_cli_names_the_failed_version_and_prints_the_detail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], scratch_database: str, tmp_path: Path
) -> None:
    (tmp_path / "0001_fc_detail_table.sql").write_text(
        "CREATE TABLE fc_detail (id integer PRIMARY KEY); INSERT INTO fc_detail VALUES (1);", encoding="utf-8"
    )
    (tmp_path / "0002_fc_detail_again.sql").write_text("INSERT INTO fc_detail VALUES (1);", encoding="utf-8")
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", scratch_database)
    assert await asyncio.to_thread(migrate.main, ["--dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "migration 0002_fc_detail_again failed: UniqueViolationError: duplicate key value" in err
    assert "\ndetail: Key (id)=(1) already exists.\n" in err


def test_migrate_cli_fails_when_it_finds_no_migrations(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert migrate.main(["--dir", str(tmp_path / "nowhere")]) == 1
    assert "no *.sql migrations" in capsys.readouterr().err


def test_migrate_cli_prints_the_sql_for_other_migration_tools(capsys: pytest.CaptureFixture[str]) -> None:
    assert migrate.main(["--print-sql"]) == 0
    out = capsys.readouterr().out
    assert "-- failclosed migration 0001_llm_cost_ledger" in out
    assert "CREATE TABLE IF NOT EXISTS llm_cost_ledger" in out


def test_migrate_cli_waits_a_bounded_time_for_the_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", "postgresql://failclosed:failclosed@localhost:1/failclosed")
    monkeypatch.setattr(migrate, "RETRY_INTERVAL_S", 0.05)
    started = time.monotonic()
    assert migrate.main(["--wait", "0.3"]) == 1
    elapsed = time.monotonic() - started
    assert 0.2 <= elapsed < 5, "it retried until the deadline, then gave up"
    assert "migration failed" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        migrate.main(["--wait", "-1"])
