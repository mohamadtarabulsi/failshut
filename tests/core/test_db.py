"""Migrations ship in the package, apply once, are recorded, and refuse an empty run."""

from pathlib import Path

import asyncpg
import pytest

from failclosed.core.db import (
    MIGRATIONS_TABLE,
    MigrationsNotFoundError,
    apply_migrations,
    load_migrations,
    packaged_migrations,
)
from tests.conftest import MIGRATIONS


async def test_migrations_are_idempotent(db_conn: asyncpg.Connection) -> None:
    names = [name for name, _ in load_migrations(MIGRATIONS)]
    assert names == sorted(names)
    assert await apply_migrations(db_conn, timeout_s=30) == [], "the packaged set is the default"
    # A subset, not equality: a database shared with a newer checkout may hold more.
    rows = await db_conn.fetch(f"SELECT version FROM {MIGRATIONS_TABLE}")  # noqa: S608 - constant name
    applied = {row["version"] for row in rows}
    assert set(names) <= applied


def test_migrations_are_inside_the_package() -> None:
    folder = packaged_migrations()
    assert folder.parent.name == "failclosed"
    assert len(load_migrations()) >= 6


@pytest.mark.parametrize("name", ["missing", "empty"])
async def test_a_folder_without_migrations_refuses_instead_of_reporting_success(
    db_conn: asyncpg.Connection, tmp_path: Path, name: str
) -> None:
    folder = tmp_path / name
    if name == "empty":
        folder.mkdir()
    with pytest.raises(MigrationsNotFoundError):
        await apply_migrations(db_conn, folder, timeout_s=30)
