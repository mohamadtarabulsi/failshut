"""The kill-switch CLI refuses a scope the server does not read (no database needed)."""

import importlib

import pytest

from failclosed.cli.kill_switch import SERVED_SCOPE, parse_args


def test_the_default_scope_is_the_one_the_server_reads() -> None:
    assert parse_args(["engage", "--reason", "drill", "--actor", "ops"]).scope == SERVED_SCOPE


@pytest.mark.parametrize("scope", ["Global", "globl", "GLOBAL", "global\n", "", "a" * 33, "../x"])
def test_a_scope_the_server_does_not_read_is_refused(scope: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        parse_args(["--scope", scope, "engage", "--reason", "drill", "--actor", "ops"])
    assert exit_.value.code == 2
    assert "scope" in capsys.readouterr().err


def test_a_custom_scope_needs_saying_so() -> None:
    args = parse_args(["--scope", "desk-2", "--custom-scope", "status"])
    assert args.scope == "desk-2"


def test_the_status_help_names_the_exit_when_postgres_cannot_be_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unreadable durable row exits 1, not 3: a monitor told only "3 unless CLEAR" misses it."""
    with pytest.raises(SystemExit):
        parse_args(["--help"])
    listed = " ".join(capsys.readouterr().out.split())
    assert "exit 3 if PAUSE or HALT or Redis is unreadable, 1 if Postgres is unreadable" in listed


COMMANDS = [("kill_switch", ["status"]), ("spend_cap", ["status"]), ("migrate", [])]
BAD = [
    ("FAILCLOSED_MAX_LOS_LIMIT_USD", "1"),
    ("FAILCLOSED_DB_STATEMENT_TIMEOUT_S", "inf"),
    ("FAILCLOSED_KILL_SWITCH_CONFIRMATION", " " * 8),
]


@pytest.mark.parametrize("command", COMMANDS, ids=[c[0] for c in COMMANDS])
@pytest.mark.parametrize("setting", BAD, ids=[b[0] for b in BAD])
def test_a_bad_setting_is_one_line_and_exit_2(
    command: tuple[str, list[str]],
    setting: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(*setting)
    module, argv = command
    cli = importlib.import_module(f"failclosed.cli.{module}")
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert err.startswith("settings refused:")
    assert err.count("\n") == 1
    assert setting[0] in err
    assert "Traceback" not in err
