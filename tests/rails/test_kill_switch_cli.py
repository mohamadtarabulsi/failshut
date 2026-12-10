"""The kill-switch CLI refuses a scope the server does not read (no database needed)."""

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
