"""The mutation gate, run against small throwaway repositories."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest

from failclosed.tools import mutation_gate as gate

PYPROJECT = """
[tool.pytest.ini_options]
pythonpath = ["src"]
asyncio_default_fixture_loop_scope = "function"

[tool.failclosed.mutation]
src_paths = ["src"]
test_paths = ["tests"]
test_command = ["python", "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]
mutant_timeout_s = 60
"""

BASE = '''
def withdraw(balance: int, amount: int) -> int:
    """Take amount out of balance."""
    return balance - amount
'''

GUARDED = '''
def withdraw(balance: int, amount: int) -> int:
    """Take amount out of balance."""
    if amount > balance:
        raise ValueError("insufficient funds")
    return balance - amount
'''

PINNED_TESTS = """
import pytest
from bank import withdraw

def test_withdraw():
    assert withdraw(10, 3) == 7

def test_whole_balance_is_allowed():
    assert withdraw(10, 10) == 0

def test_one_more_is_refused():
    with pytest.raises(ValueError):
        withdraw(10, 11)
"""

WEAK_TESTS = """
import pytest
from bank import withdraw

def test_withdraw():
    assert withdraw(10, 3) == 7

def test_far_too_much_is_refused():
    with pytest.raises(ValueError):
        withdraw(10, 50)
"""


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)


def make_repo(tmp_path: Path, *, tests: str, change: str = GUARDED, base: str = BASE) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pyproject.toml").write_text(PYPROJECT)
    (repo / "src" / "bank.py").write_text(textwrap.dedent(base))
    (repo / "tests" / "test_bank.py").write_text(textwrap.dedent(tests))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "bank.py").write_text(textwrap.dedent(change))
    _git(repo, "commit", "-q", "-am", "change")
    return repo


def run_gate(repo: Path, capsys: pytest.CaptureFixture[str], base: str = "HEAD~1") -> tuple[int, str]:
    code = gate.main(["--repo", str(repo), "--base", base])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_parse_diff_reads_added_lines_of_python_files() -> None:
    diff = textwrap.dedent(
        """\
        diff --git a/src/a.py b/src/a.py
        +++ b/src/a.py
        @@ -3,0 +4,2 @@ def f():
        @@ -10 +12 @@
        +++ b/README.md
        @@ -1 +1 @@
        """
    )
    assert gate.parse_diff(diff) == {"src/a.py": {4, 5, 12}}


def test_mutants_flip_shift_and_delete_guards() -> None:
    source = textwrap.dedent(GUARDED) + "\n\ndef many(n: int) -> bool:\n    return n >= 3\n"
    mutants = gate.mutants_for("src/bank.py", source, {4, 10})
    assert [m.description for m in mutants] == [
        "`amount > balance` -> `amount <= balance`",
        "`amount > balance` -> `amount >= balance`",
        "guard `if amount > balance:` deleted",
        "`n >= 3` -> `n < 3`",
        "`n >= 3` -> `n > 3`",
        "`n >= 3` -> `n >= 2`",
        "`n >= 3` -> `n >= 4`",
    ]
    compile(mutants[2].source, "mutant", "exec")
    assert "raise" not in mutants[2].source


def test_a_skip_pragma_excludes_a_line() -> None:
    source = "def f(x: int) -> bool:\n    return x > 0  # mutation: skip equivalent for unsigned input\n"
    assert gate.mutants_for("src/f.py", source, {2}) == []


def test_runner_image_wraps_each_command_in_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAILCLOSED_TEST_DATABASE_URL", "postgresql://localhost/x")
    monkeypatch.setenv("UNRELATED_TOKEN", "never-forwarded")
    settings = gate.Settings(
        ("src",), ("tests",), ("python", "-m", "pytest"), 60, runner_image="failclosed-test:local"
    )
    command = gate.build_command(settings, tmp_path, ["-m", "pytest"])
    assert command[:2] == ["docker", "run"]
    assert command[-4:] == ["failclosed-test:local", "python", "-m", "pytest"]
    assert f"{tmp_path}:/work" in command
    forwarded = [command[i + 1] for i, part in enumerate(command) if part == "-e"]
    assert "FAILCLOSED_TEST_DATABASE_URL" in forwarded
    assert all(name.startswith("FAILCLOSED_") for name in forwarded)
    assert "UNRELATED_TOKEN" not in " ".join(command)
    assert "postgresql://localhost/x" not in command, "values come from the environment, not argv"


def test_pinned_guard_is_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path, tests=PINNED_TESTS)
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert out.count("killed") == 3
    assert (repo / "src" / "bank.py").read_text() == textwrap.dedent(GUARDED), (
        "the working tree is never mutated"
    )


def test_a_surviving_boundary_mutant_is_red(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_gate(make_repo(tmp_path, tests=WEAK_TESTS), capsys)
    assert code == 1, out
    assert "SURVIVED    src/bank.py:4 `amount > balance` -> `amount >= balance`" in out
    assert "mutation gate: RED" in out


def test_a_guard_no_test_executes_is_red(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    change = GUARDED + '\n\ndef deposit(balance: int, amount: int) -> int:\n    """Add."""\n'
    change += "    if amount <= 0:\n        raise ValueError('positive only')\n    return balance + amount\n"
    code, out = run_gate(make_repo(tmp_path, tests=PINNED_TESTS, change=change), capsys)
    assert code == 1, out
    assert "UNTESTED    src/bank.py:11 guard `if amount <= 0:` deleted" in out


def test_a_failing_baseline_is_undecidable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    broken = PINNED_TESTS + "\ndef test_already_broken():\n    assert withdraw(1, 1) == 1\n"
    code, out = run_gate(make_repo(tmp_path, tests=broken), capsys)
    assert code == 2, out
    assert "baseline run of tests/test_bank.py did not pass" in out


def test_an_unknown_base_is_undecidable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_gate(make_repo(tmp_path, tests=PINNED_TESTS), capsys, base="no-such-branch")
    assert code == 2, out
    assert "UNDECIDABLE: git diff failed" in out


def test_a_change_with_nothing_to_mutate_is_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    renamed = BASE.replace("Take amount out of balance.", "Subtract amount from balance.")
    code, out = run_gate(make_repo(tmp_path, tests=PINNED_TESTS, change=renamed), capsys)
    assert code == 0, out
    assert "0 mutant(s)" in out
