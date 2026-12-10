"""The suite refuses to run without real Postgres and Redis. It never skips."""

from __future__ import annotations

import os
import subprocess
import sys

from tests.conftest import ROOT


def run_suite(*tests: str, **overrides: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **overrides}
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    command += list(tests) or ["tests/core/test_db.py"]
    return subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False
    )


def test_settings_in_the_shell_that_runs_the_suite_change_nothing_it_tests() -> None:
    """The no-Docker path sources ``.env`` and then runs ``make test``."""
    done = run_suite(
        "tests/rails/test_cli.py",
        FAILCLOSED_REDIS_KEY_PREFIX="from-the-shell",
        FAILCLOSED_DATABASE_URL="postgresql://nobody:nothing@localhost:1/none",
        FAILCLOSED_DB_APP_ROLE="from_the_shell",
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_an_unreachable_database_fails_the_run() -> None:
    done = run_suite(FAILCLOSED_TEST_DATABASE_URL="postgresql://nobody:nothing@localhost:1/none")
    assert done.returncode == 3, done.stdout + done.stderr
    assert "real infrastructure required" in done.stdout + done.stderr
    assert "skipped" not in done.stdout


def test_an_unreachable_redis_fails_the_run() -> None:
    done = run_suite(FAILCLOSED_TEST_REDIS_URL="redis://localhost:1/0")
    assert done.returncode == 3, done.stdout + done.stderr
    assert "skipped" not in done.stdout
