"""The mutation gate, run against small throwaway repositories."""

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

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

# No pytest pythonpath: the tests import whatever ``bank`` is first on the path.
PYPROJECT_NO_PYTHONPATH = PYPROJECT.replace('pythonpath = ["src"]\n', "")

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

UNTESTED_GUARD = """
def fee(amount: int) -> int:
    if amount > 100:
        raise ValueError("over the example limit")
    return 1
"""


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    done = subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True
    )
    return done.stdout


def make_repo(
    tmp_path: Path,
    *,
    tests: str = PINNED_TESTS,
    change: str = GUARDED,
    base: str = BASE,
    pyproject: str = PYPROJECT,
    test_name: str = "test_bank.py",
    extra: Mapping[str, str] | None = None,
    changed_extra: Mapping[str, str] | None = None,
) -> Path:
    """A repository with a base commit and one change on ``main``.

    ``extra`` files are part of the base commit; ``changed_extra`` files are added by the change.
    """
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pyproject.toml").write_text(pyproject)
    (repo / "src" / "bank.py").write_text(textwrap.dedent(base))
    (repo / "tests" / test_name).write_text(textwrap.dedent(tests))
    for name, text in (extra or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(textwrap.dedent(text))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "bank.py").write_text(textwrap.dedent(change))
    for name, text in (changed_extra or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(textwrap.dedent(text))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return repo


def run_gate(
    repo: Path, capsys: pytest.CaptureFixture[str], base: str = "HEAD~1", *extra: str
) -> tuple[int, str]:
    code = gate.main(["--repo", str(repo), "--base", base, *extra])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


# --------------------------------------------------------------------------- reading the diff


def test_parse_diff_reads_added_lines_of_python_files() -> None:
    diff = textwrap.dedent(
        """\
        diff --git a/src/a.py b/src/a.py
        --- a/src/a.py
        +++ b/src/a.py
        @@ -3,0 +4,2 @@ def f():
        +    if x:
        +        return 1
        @@ -10 +12 @@
        -    y = 1
        +    y = 2
        @@ -20,2 +23,0 @@
        -    gone = 1
        -    gone = 2
        diff --git a/README.md b/README.md
        --- a/README.md
        +++ b/README.md
        @@ -1 +1 @@
        -old
        +new
        """
    )
    assert gate.parse_diff(diff) == {"src/a.py": {4, 5, 12}}


def test_parse_diff_reads_quoted_spaced_and_non_ascii_paths() -> None:
    # As git prints them with core.quotePath=false: a name with a space gets a trailing
    # tab, and a name with a quote, a tab or a backslash is C-quoted.
    diff = (
        "diff --git a/src/café.py b/src/café.py\n"
        "+++ b/src/café.py\n"
        "@@ -0,0 +1 @@\n"
        "+x = 1\n"
        "+++ b/src/plug ins/rule.py\t\n"
        "@@ -0,0 +1 @@\n"
        "+y = 1\n"
        '+++ "b/src/we\\"ird\\ttab.py"\n'
        "@@ -0,0 +1 @@\n"
        "+z = 1\n"
        '+++ "b/src/caf\\303\\251_quoted.py"\n'
        "@@ -0,0 +1,2 @@\n"
        "+++ looks like a header but is an added line\n"
        "+w = 1\n"
        "\\ No newline at end of file\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-gone = 1\n"
    )
    assert gate.parse_diff(diff) == {
        "src/café.py": {1},
        "src/plug ins/rule.py": {1},
        'src/we"ird\ttab.py': {1},
        "src/café_quoted.py": {1, 2},
    }


def test_parse_diff_counts_added_lines_not_context_lines() -> None:
    # Two hunks merged into one by a context setting: lines 3 to 6 are unchanged context lines.
    diff = textwrap.dedent(
        """\
        +++ b/src/a.py
        @@ -2,6 +2,6 @@
        -    \"\"\"Old wording.\"\"\"
        +    \"\"\"New wording.\"\"\"
             if amount < 0:
                 raise ValueError("negative")
             if amount > cap:
                 raise ValueError("over the cap")
        -    return 1
        +    return 2
        """
    )
    assert gate.parse_diff(diff) == {"src/a.py": {2, 7}}


@pytest.mark.parametrize(
    "diff",
    [
        "+++ src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",  # no b/ prefix
        '+++ "b/src/unterminated.py\n',
        '+++ "b/src/bad\\qescape.py"\n',
        "+++ b/src/a.py\n@@ -0,0 +1,2 @@\n+x = 1\n",  # the hunk is shorter than its header says
        "+++ b/src/a.py\n@@ garbled @@\n",
    ],
)
def test_parse_diff_refuses_what_it_cannot_read(diff: str) -> None:
    with pytest.raises(gate.Undecidable):
        gate.parse_diff(diff)


def test_changed_files_with_spaces_or_non_ascii_names_are_checked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    added = {"src/café.py": UNTESTED_GUARD, "src/plug ins/rule.py": UNTESTED_GUARD}
    code, out = run_gate(make_repo(tmp_path, changed_extra=added), capsys)
    assert code == 1, out
    assert "UNTESTED    src/café.py:3 guard `if amount > 100:` deleted" in out
    assert "UNTESTED    src/plug ins/rule.py:3 guard `if amount > 100:` deleted" in out


FEES_BASE = '''\
def withdraw(balance: int, amount: int) -> int:
    """Old wording."""
    if amount < 0:
        raise ValueError("negative")
    if amount > balance:
        raise ValueError("insufficient funds")
    return balance - amount
'''

FEES_CHANGE = FEES_BASE.replace("Old wording.", "New wording.").replace(
    "return balance - amount", "return balance - amount - 0"
)

FEES_TESTS = """
from bank import withdraw

def test_withdraw():
    assert withdraw(10, 3) == 7
"""


@pytest.mark.parametrize("context_from", ["config", "environment"])
def test_untouched_lines_between_changes_are_not_mutated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, context_from: str
) -> None:
    # Lines 2 and 7 change; the weakly tested guards on lines 3 to 6 do not. Before, a
    # user's diff.interHunkContext or GIT_DIFF_OPTS made them count as added: RED.
    repo = make_repo(tmp_path, tests=FEES_TESTS, base=FEES_BASE, change=FEES_CHANGE)
    if context_from == "config":
        _git(repo, "config", "diff.interHunkContext", "5")
    else:
        monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=3")
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert "green: 0 mutant(s)" in out


# --------------------------------------------------------------------------- mutants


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


SPLICED = '''\
# Licence: Apache-2.0
def withdraw(balance: int, amount: int) -> int:
    """Take amount out of balance."""
    if (amount  # requested
            > balance):  # never overdraw
        raise ValueError("insufficient funds")
    if amount not in ALLOWED:
        return 0
    elif amount < 0:
        return -1
    return balance - amount
'''


def test_a_mutant_changes_only_the_mutated_text() -> None:
    # Before, each mutant was the whole file run through ast.unparse: comments and
    # formatting were gone, so a test that reads the source failed on every mutant.
    mutants = {m.description: m.source for m in gate.mutants_for("src/bank.py", SPLICED, {5, 7, 9})}
    assert mutants["`amount > balance` -> `amount >= balance`"] == SPLICED.replace(
        "> balance)", ">= balance)"
    )
    assert mutants["`amount not in ALLOWED` -> `amount in ALLOWED`"] == SPLICED.replace(
        "amount not in ALLOWED", "amount in  ALLOWED"
    )
    assert mutants["`amount < 0` -> `amount < -1`"] == SPLICED.replace("amount < 0", "amount < -1")
    # An elif guard leaves an empty else branch; its lines stay, empty.
    assert mutants["guard `if amount < 0:` deleted"] == SPLICED.replace(
        "elif amount < 0:\n        return -1", "else: pass\n"
    )
    for source in mutants.values():
        compile(source, "mutant", "exec")
        assert len(source.splitlines()) == len(SPLICED.splitlines())
        assert source.startswith("# Licence: Apache-2.0\n")


def test_a_byte_order_mark_and_crlf_line_ends_are_kept() -> None:
    source = "﻿def f(x: int) -> int:\r\n    if x < 0:\r\n        raise ValueError\r\n    return x\r\n"
    mutants = {m.description: m.source for m in gate.mutants_for("src/f.py", source, {2})}
    assert mutants["`x < 0` -> `x <= 0`"] == source.replace("x < 0", "x <= 0")
    assert mutants["guard `if x < 0:` deleted"] == source.replace(
        "if x < 0:\r\n        raise ValueError", "pass\r\n"
    )


def test_a_mutant_that_cannot_be_written_exactly_is_undecidable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stands in for any source the text edit gets wrong: the edit is lost, so the written
    # file would be the unmutated source, which the tests pass. That must never count.
    monkeypatch.setattr(gate, "_pass_edits", lambda *_: [])
    with pytest.raises(gate.Undecidable, match=r"cannot write the mutant src/bank\.py:4 guard"):
        gate.mutants_for("src/bank.py", textwrap.dedent(GUARDED), {4})


def test_a_skip_pragma_excludes_a_line() -> None:
    source = "def f(x: int) -> bool:\n    return x > 0  # mutation: skip equivalent for unsigned input\n"
    assert gate.mutants_for("src/f.py", source, {2}) == []


EXITS = """\
def settle(ledger: dict[str, int], account: str, amount: int, kind: str) -> int:
    try:
        balance = ledger[account]
    except KeyError:
        raise LookupError("unknown account") from None
    if amount <= balance:
        balance -= amount
    else:
        raise ValueError("overdraft")
    match kind:
        case "debit":
            return balance
        case _:
            raise ValueError(f"unknown kind {kind}")


def stub() -> int:
    raise NotImplementedError


def reread(ledger: dict[str, int], account: str) -> int:
    try:
        return ledger[account]
    except KeyError:
        print("unknown account")
        raise


def refuse(amount: int) -> None:
    if amount > 100:
        raise ValueError("over the example limit")
"""


def test_an_added_raise_is_replaced_by_pass() -> None:
    # Before, only comparisons and guard conditions on added lines were mutated: a change
    # that only added these raises had 0 mutants and was green whatever the tests did.
    mutants = gate.mutants_for("src/bank.py", EXITS, {5, 9, 14, 18, 26, 31})
    assert [(m.line, m.description) for m in mutants] == [
        (5, "`raise LookupError(...)` -> `pass`"),
        # The raise that ends the else branch makes the condition count as changed.
        (6, "`amount <= balance` -> `amount < balance`"),
        (6, "`amount <= balance` -> `amount > balance`"),
        (9, "`raise ValueError(...)` -> `pass`"),
        (14, "`raise ValueError(...)` -> `pass`"),
        (26, "`raise` -> `pass`"),
        # A guard's own raise is covered by deleting the guard; a stub raise is left alone.
        (30, "`amount > 100` -> `amount <= 100`"),
        (30, "`amount > 100` -> `amount > 101`"),
        (30, "`amount > 100` -> `amount > 99`"),
        (30, "`amount > 100` -> `amount >= 100`"),
        (30, "guard `if amount > 100:` deleted"),
    ]
    by_line = {m.line: m for m in mutants}
    assert by_line[5].source == EXITS.replace('raise LookupError("unknown account") from None', "pass")
    assert by_line[5].lines == frozenset({5}), "judged by the tests that reach the raise"
    for mutant in mutants:
        compile(mutant.source, "mutant", "exec")


GUARD_GAINS_A_RAISE = """\
def withdraw(balance: int, amount: int) -> int:
    if amount > balance:
        log.warning("overdraft")
        raise ValueError("overdraft")
    return balance - amount
"""


def test_a_guard_whose_raise_is_added_counts_as_changed() -> None:
    # Only line 4 is added: the condition was there before, guarding a logged warning.
    mutants = gate.mutants_for("src/bank.py", GUARD_GAINS_A_RAISE, {4})
    assert [m.description for m in mutants] == [
        "`amount > balance` -> `amount <= balance`",
        "`amount > balance` -> `amount >= balance`",
        "guard `if amount > balance:` deleted",
    ]
    assert {m.lines for m in mutants} == {frozenset({2})}
    # A line added in the body that is not the guard's exit leaves the guard alone.
    assert gate.mutants_for("src/bank.py", GUARD_GAINS_A_RAISE, {3}) == []


NESTED_EXITS = """\
def withdraw(balance: int, amount: int) -> int | None:
    if amount > balance:
        if STRICT:
            raise LimitError("overdraft")  # added
    if amount > LIMIT:
        with audit("refused"):
            raise LimitError("over the limit")  # added
    if amount < balance:
        try:
            notify(amount)
        except OSError:
            raise LimitError("not notified") from None  # added
    if amount == balance:
        with audit("whole balance"):
            return None  # added
    match amount:
        case int(n) if n > balance:
            raise LimitError("overdraft")  # added
    return balance - amount


def not_decided(balance: int, amount: int) -> int:
    if amount > balance:
        for _ in range(3):
            raise LimitError("in a loop")  # added
    if amount < balance:
        try:
            raise LimitError("caught")  # added
        except LimitError:
            pass
    if amount == balance:
        return 0  # added
    else:
        return 1
"""


def test_an_exit_added_in_a_nested_block_counts_its_conditions_as_changed() -> None:
    # Before, only an if whose own last statement was the added exit counted: under an
    # inner if, a with block, a try handler or in a match case, the condition that decides
    # the new refusal (an overdraft boundary, say) was never mutated, and green.
    added = {n for n, line in enumerate(NESTED_EXITS.splitlines(), start=1) if line.endswith("# added")}
    mutants = gate.mutants_for("src/bank.py", NESTED_EXITS, added)
    assert [(m.line, m.description) for m in mutants] == [
        (2, "`amount > balance` -> `amount <= balance`"),
        (2, "`amount > balance` -> `amount >= balance`"),
        (3, "guard `if STRICT:` deleted"),
        (5, "`amount > LIMIT` -> `amount <= LIMIT`"),
        (5, "`amount > LIMIT` -> `amount >= LIMIT`"),
        (7, "`raise LimitError(...)` -> `pass`"),
        (8, "`amount < balance` -> `amount <= balance`"),
        (8, "`amount < balance` -> `amount >= balance`"),
        (12, "`raise LimitError(...)` -> `pass`"),
        # A return that ends a guard, here through a with block.
        (13, "`amount == balance` -> `amount != balance`"),
        # The guard of a match case.
        (17, "`n > balance` -> `n <= balance`"),
        (17, "`n > balance` -> `n >= balance`"),
        (18, "`raise LimitError(...)` -> `pass`"),
        # A loop ends the path, a try body's raise can be caught by its own handler, and
        # a return in an if with an else is one result of two: their conditions stay.
        (25, "`raise LimitError(...)` -> `pass`"),
        (28, "`raise LimitError(...)` -> `pass`"),
    ]
    assert {m.lines for m in mutants if m.line == 2} == {frozenset({2})}
    for mutant in mutants:
        compile(mutant.source, "mutant", "exec")
    # A new final `else: raise` is reached only when every condition of the elif chain is
    # false, so each of them counts as changed, not only the last.
    chain = textwrap.dedent(
        """\
        def side(kind: str) -> int:
            if kind == "buy":
                return 1
            elif kind == "sell":
                return -1
            else:
                raise ValueError(kind)
        """
    )
    assert [(m.line, m.description) for m in gate.mutants_for("src/side.py", chain, {6, 7})] == [
        (2, "`kind == 'buy'` -> `kind != 'buy'`"),
        (4, "`kind == 'sell'` -> `kind != 'sell'`"),
        (7, "`raise ValueError(...)` -> `pass`"),
    ]


def test_a_raise_that_ends_an_iteration_is_not_replaced() -> None:
    # Before, `raise StopIteration` became `pass`: __next__ then returned None forever,
    # the mutant ran until mutant_timeout_s, and a correct, tested iterator exited 2.
    source = textwrap.dedent(
        """\
        class Pages:
            def __next__(self) -> int:
                try:
                    return self.items.pop(0)
                except IndexError:
                    raise StopIteration from None

            async def __anext__(self) -> int:
                if self.items:
                    return self.items.pop(0)
                else:
                    raise StopAsyncIteration()
        """
    )
    assert [m.description for m in gate.mutants_for("src/pages.py", source, set(range(1, 13)))] == []


def test_the_script_entry_check_is_not_mutated() -> None:
    # Before: flipped, it ran main() with pytest's arguments on import (exit 2), and
    # deleted, it survived (RED), for every module with a command line.
    source = textwrap.dedent(
        """\
        def main() -> int:
            return 0


        if __name__ == "__main__":
            raise SystemExit(main())
        if "__main__" == __name__:
            raise SystemExit(main())
        """
    )
    assert gate.mutants_for("src/cli.py", source, set(range(1, 9))) == []
    # Only that check is left alone: another test of __name__, and a guard whose condition
    # is not a comparison, are mutated as usual.
    other = textwrap.dedent(
        """\
        def f(flag: bool) -> None:
            if not flag:
                raise ValueError("flag required")
            if __name__ != "__main__":
                return
        """
    )
    assert [m.description for m in gate.mutants_for("src/f.py", other, set(range(1, 6)))] == [
        "guard `if not flag:` deleted",
        "`__name__ != '__main__'` -> `__name__ == '__main__'`",
        "guard `if __name__ != '__main__':` deleted",
    ]


def test_a_self_documenting_f_string_is_not_mutated() -> None:
    # Python copies the text of `amount > balance` into a string constant for the `=`
    # form. Before, the mutant could not be written and the whole gate exited 2.
    source = textwrap.dedent(
        """\
        def withdraw(balance: int, amount: int) -> int:
            log.debug(f"{amount > balance=} {amount >= 0 = }")
            log.debug(f"{amount < 0}")
            if amount > balance:
                raise ValueError("overdraft")
            return balance - amount
        """
    )
    mutants = gate.mutants_for("src/bank.py", source, {2, 3, 4, 5})
    assert [(m.line, m.description) for m in mutants] == [
        (3, "`amount < 0` -> `amount < -1`"),
        (3, "`amount < 0` -> `amount < 1`"),
        (3, "`amount < 0` -> `amount <= 0`"),
        (3, "`amount < 0` -> `amount >= 0`"),
        (4, "`amount > balance` -> `amount <= balance`"),
        (4, "`amount > balance` -> `amount >= balance`"),
        (4, "guard `if amount > balance:` deleted"),
    ]


def test_a_parenthesised_self_documenting_field_is_not_mutated() -> None:
    # The closing bracket stands between the expression and the `=`. Before, the field
    # was mutated, the mutant could not be written exactly and the whole gate exited 2.
    source = textwrap.dedent(
        """\
        def withdraw(balance: int, amount: int) -> int:
            log.debug(f"{(amount > balance)=} {( amount < 0 ) = }")
            log.debug(f"{(amount == balance)!r}")
            return balance - amount
        """
    )
    mutants = gate.mutants_for("src/bank.py", source, {2, 3})
    assert [m.description for m in mutants] == ["`amount == balance` -> `amount != balance`"]


def test_a_template_string_field_is_not_mutated(monkeypatch: pytest.MonkeyPatch) -> None:
    # Python 3.14 copies the text of each t-string field into its `str`, so a mutant of
    # the expression cannot be written exactly: before, `t"{amount > balance}"` made the
    # whole gate exit 2. On Python 3.12 the f-string field stands in for the t-string
    # field, which this version cannot parse.
    source = 'def entry(balance: int, amount: int) -> str:\n    return f"refused={amount > balance}"\n'
    assert len(gate.mutants_for("src/bank.py", source, {2})) == 2
    monkeypatch.setattr(gate, "_TEMPLATE_FIELD", ast.FormattedValue)
    assert gate.mutants_for("src/bank.py", source, {2}) == []


def test_a_lone_carriage_return_does_not_shift_the_changed_lines() -> None:
    # git ends lines at \n only; Python also at a \r that no \n follows. git numbers the
    # added guard 3, Python 4. Before, line 3 (the def) was searched: 0 mutants, green.
    source = "x = 1\r\r\ndef f(a: int) -> int:\r\n    if a > 1: raise ValueError\r\n    return a\r\n"
    assert source.split("\n")[2] == "    if a > 1: raise ValueError\r", "git's line 3"
    mutants = gate.mutants_for("src/f.py", source, {3})
    assert [(m.line, m.description) for m in mutants] == [
        (4, "`a > 1` -> `a <= 1`"),
        (4, "`a > 1` -> `a > 0`"),
        (4, "`a > 1` -> `a > 2`"),
        (4, "`a > 1` -> `a >= 1`"),
        (4, "guard `if a > 1:` deleted"),
    ]
    # A git line that holds a lone \r covers two Python lines; the last line maps too,
    # and a line past the end maps to nothing.
    assert gate._Text(source).python_lines({1}) == {1, 2}
    assert gate._Text(source).python_lines({4, 5}) == {5}


# --------------------------------------------------------------------------- settings

VALID_SECTION = {
    "src_paths": '["src"]',
    "test_paths": '["tests"]',
    "test_command": '["python", "-m", "pytest"]',
    "mutant_timeout_s": "60",
}


def settings_dir(tmp_path: Path, **overrides: str | None) -> Path:
    """A directory with src/, tests/test_x.py, lib/ and the given section (``None`` drops a key)."""
    for name in ("src/bank", "tests", "lib"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "bank" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
    section = {**VALID_SECTION, **overrides}
    lines = [f"{key} = {value}" for key, value in section.items() if value is not None]
    (tmp_path / "pyproject.toml").write_text("[tool.failclosed.mutation]\n" + "\n".join(lines) + "\n")
    return tmp_path


@pytest.mark.parametrize(
    ("key", "value", "named"),
    [
        ("src_paths", '["src/Bank"]', "src_paths"),  # wrong case: green forever before
        ("src_paths", '["src/nowhere"]', "src_paths"),
        ("src_paths", '"src"', "src_paths"),
        ("src_paths", "[]", "src_paths"),
        ("src_paths", '["../outside"]', "src_paths"),
        ("src_paths", '["/src"]', "src_paths"),
        ("src_paths", '["tests/test_x.py"]', "src_paths"),
        ("src_paths", None, "src_paths"),
        ("test_paths", '["test"]', "test_paths"),
        ("test_paths", "[1]", "test_paths"),
        ("test_command", '"python -m pytest -x -q"', "test_command"),
        ("test_command", '["sh", "-c", "pytest"]', "gate's interpreter"),
        ("test_command", '[".venv/bin/python", "-m", "pytest"]', "test_command"),
        ("test_command", '["python", "tests"]', "test_command"),
        ("test_command", '["python", "-m"]', "test_command"),
        ("test_command", "[]", "test_command"),
        ("mutant_timeout_s", '"60"', "mutant_timeout_s"),
        ("mutant_timeout_s", "0", "mutant_timeout_s"),
        ("mutant_timeout_s", "true", "mutant_timeout_s"),
        ("mutant_timeout_s", "inf", "mutant_timeout_s"),
        ("mutant_timeout_s", None, "mutant_timeout_s"),
        ("exclude_tests", '"tests/*"', "exclude_tests"),
        ("test_globs", "[]", "test_globs"),
        ("test_globs", '["check_*.py"]', "test_globs"),
        ("import_roots", '["nowhere"]', "import_roots"),
        ("runner_image", "1", "runner_image"),
        ("runner_image", '"--privileged"', "runner_image"),
        ("src_path", '["src"]', "src_path"),  # a misspelled key is not ignored
    ],
)
def test_settings_are_validated(tmp_path: Path, key: str, value: str | None, named: str) -> None:
    with pytest.raises(gate.Undecidable, match=r"\[tool\.failclosed\.mutation\]") as refused:
        gate.load_settings(settings_dir(tmp_path, **{key: value}))
    assert named in str(refused.value)


def test_every_test_file_excluded_is_refused(tmp_path: Path) -> None:
    with pytest.raises(gate.Undecidable, match="no file under test_paths"):
        gate.load_settings(settings_dir(tmp_path, exclude_tests='["tests/*"]'))


@pytest.mark.parametrize(
    ("command", "normalised"),
    [
        ('["python3", "-m", "pytest", "-q"]', ("python", "-m", "pytest", "-q")),
        ('["python3.12", "-m", "pytest"]', ("python", "-m", "pytest")),
        ('["pytest", "-x"]', ("python", "-m", "pytest", "-x")),
    ],
)
def test_test_command_accepts_interpreter_names_and_bare_pytest(
    tmp_path: Path, command: str, normalised: tuple[str, ...]
) -> None:
    settings = gate.load_settings(settings_dir(tmp_path, test_command=command))
    assert settings.test_command == normalised
    assert settings.test_globs == ("test_*.py", "*_test.py")
    assert settings.src_paths == ("src",)


def test_default_import_roots_hold_the_top_level_package(tmp_path: Path) -> None:
    for package in ("src/pkg/sub", "flat"):
        (tmp_path / package).mkdir(parents=True)
    for init in ("src/pkg/__init__.py", "src/pkg/sub/__init__.py", "flat/__init__.py"):
        (tmp_path / init).write_text("")
    roots = gate.default_import_roots(tmp_path, ["src/pkg/sub", "src/pkg", "flat", "src"])
    assert roots == ("src", ".")


def test_a_misspelled_src_path_is_undecidable_not_green(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path, pyproject=PYPROJECT.replace('src_paths = ["src"]', 'src_paths = ["Src"]'))
    code, out = run_gate(repo, capsys)
    assert code == 2, out
    assert "src_paths entry 'Src' is not a directory" in out


# --------------------------------------------------------------------------- the revision under test


def test_uncommitted_edits_are_ignored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path, tests=WEAK_TESTS)
    edited = '"""Six lines that shift\n\nevery line\nnumber\nof the\nfile."""\n' + textwrap.dedent(GUARDED)
    (repo / "src" / "bank.py").write_text(edited)
    status_before = _git(repo, "status", "--porcelain")
    code, out = run_gate(repo, capsys)
    assert code == 1, out
    assert "SURVIVED    src/bank.py:4 `amount > balance` -> `amount >= balance`" in out
    assert (repo / "src" / "bank.py").read_text() == edited, "the working tree is never modified"
    assert _git(repo, "status", "--porcelain") == status_before
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_head_need_not_be_checked_out(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path, tests=WEAK_TESTS)
    _git(repo, "branch", "feature")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    code, out = run_gate(repo, capsys, "main", "--head", "feature")
    assert code == 1, out
    assert "SURVIVED    src/bank.py:4 `amount > balance` -> `amount >= balance`" in out


def test_repo_must_be_the_top_level(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path)
    (repo / "sub").mkdir()
    (repo / "sub" / "pyproject.toml").write_text(PYPROJECT)
    code, out = run_gate(repo / "sub", capsys)
    assert code == 2, out
    assert "--repo must be the top level" in out


# --------------------------------------------------------------------------- outcomes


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


LEDGER_BASE = '''
import logging

log = logging.getLogger(__name__)


class LimitError(Exception):
    """Refused."""


def withdraw(balance: int, amount: int) -> int:
    """Take amount out of balance."""
    if amount > balance:
        log.warning("overdraft")
    return balance - amount


def settle(ledger: dict[str, int], account: str, amount: int) -> int:
    """Take amount out of an account's balance."""
    try:
        balance = ledger[account]
    except KeyError:
        log.warning("unknown account")
        balance = 0
    return balance - amount


def capped(balance: int, amount: int) -> int:
    """Take amount out of balance, or nothing if it does not fit."""
    if amount <= balance:
        return balance - amount
    return balance
'''

LEDGER_TESTS = """
from bank import capped, settle, withdraw

def test_withdraw():
    assert withdraw(10, 3) == 7

def test_settle():
    assert settle({"ACCT-DEMO-0001": 10}, "ACCT-DEMO-0001", 3) == 7

def test_capped():
    assert capped(10, 3) == 7
"""

# Each change turns a logged or silent fallback into a refusal, the usual way to make
# code fail closed, and the tests above check none of the refusals.
FAIL_CLOSED_CHANGES = {
    "guard body": (
        'log.warning("overdraft")',
        'raise LimitError("overdraft")',
        "SURVIVED    src/bank.py:13 guard `if amount > balance:` deleted",
    ),
    "except branch": (
        'log.warning("unknown account")\n        balance = 0',
        'raise LimitError("unknown account") from None',
        "UNTESTED    src/bank.py:23 `raise LimitError(...)` -> `pass`",
    ),
    "else branch": (
        "        return balance - amount\n    return balance\n",
        '        return balance - amount\n    else:\n        raise LimitError("does not fit")\n',
        "UNTESTED    src/bank.py:33 `raise LimitError(...)` -> `pass`",
    ),
}


@pytest.mark.parametrize("where", sorted(FAIL_CLOSED_CHANGES))
def test_a_new_refusal_no_test_checks_is_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    # Before, each of these changes gave 0 mutants and exit 0.
    old, new, expected = FAIL_CLOSED_CHANGES[where]
    assert old in LEDGER_BASE
    change = LEDGER_BASE.replace(old, new)
    code, out = run_gate(make_repo(tmp_path, tests=LEDGER_TESTS, base=LEDGER_BASE, change=change), capsys)
    assert code == 1, out
    assert expected in out


def test_a_new_refusal_the_tests_check_is_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old, new, _ = FAIL_CLOSED_CHANGES["else branch"]
    change = LEDGER_BASE.replace(old, new)
    tests = LEDGER_TESTS + textwrap.dedent(
        """
        import pytest
        from bank import LimitError

        def test_whole_balance_fits():
            assert capped(10, 10) == 0

        def test_one_more_is_refused():
            with pytest.raises(LimitError):
                capped(10, 11)
        """
    )
    code, out = run_gate(make_repo(tmp_path, tests=tests, base=LEDGER_BASE, change=change), capsys)
    assert code == 0, out
    assert "killed      src/bank.py:33 `raise LimitError(...)` -> `pass`" in out
    assert out.count("killed") == 3


NESTED_BASE = '''
import contextlib
import logging

log = logging.getLogger(__name__)
STRICT = True


class LimitError(Exception):
    """Refused."""


def withdraw(balance: int, amount: int) -> int:
    """Take amount out of balance."""
    if amount > balance:
        if STRICT:
            log.warning("overdraft")
    return balance - amount


def transfer(balance: int, amount: int) -> int:
    """Move amount out of balance."""
    if amount > balance:
        with contextlib.nullcontext():
            log.warning("overdraft")
    return balance - amount


def place(order: dict[str, int], limit: int) -> int:
    """The quantity of an order."""
    match order:
        case {"qty": qty} if qty > limit:
            log.warning("too big")
        case _:
            pass
    return order["qty"]
'''

NESTED_TESTS = """
import pytest
from bank import LimitError, place, transfer, withdraw

def test_withdraw():
    assert withdraw(10, 3) == 7
    with pytest.raises(LimitError):
        withdraw(10, 20)

def test_transfer():
    assert transfer(10, 3) == 7
    with pytest.raises(LimitError):
        transfer(10, 20)

def test_place():
    assert place({"qty": 3}, 10) == 3
    with pytest.raises(LimitError):
        place({"qty": 20}, 10)
"""


def test_a_new_refusal_in_a_nested_block_checks_the_boundary_above_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The tests check a far overdraft and never the boundary (withdraw(10, 10)). Before,
    # only the inner `if STRICT:` and the raises were mutated: all killed, green (exit 0).
    change = NESTED_BASE.replace('log.warning("overdraft")', 'raise LimitError("overdraft")').replace(
        'log.warning("too big")', 'raise LimitError("too big")'
    )
    code, out = run_gate(make_repo(tmp_path, tests=NESTED_TESTS, base=NESTED_BASE, change=change), capsys)
    assert code == 1, out
    assert "SURVIVED    src/bank.py:15 `amount > balance` -> `amount >= balance`" in out
    assert "SURVIVED    src/bank.py:23 `amount > balance` -> `amount >= balance`" in out
    assert "SURVIVED    src/bank.py:32 `qty > limit` -> `qty >= limit`" in out


def test_a_failing_baseline_is_undecidable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    broken = PINNED_TESTS + "\ndef test_already_broken():\n    assert withdraw(1, 1) == 1\n"
    code, out = run_gate(make_repo(tmp_path, tests=broken), capsys)
    assert code == 2, out
    assert "baseline run of tests/test_bank.py did not pass" in out


def test_a_test_file_pytest_never_collects_is_named_with_the_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Sample input shaped like a test file, which the project's own run skips through
    # collect_ignore. The gate passes files by name, so pytest runs it anyway.
    extra = {
        "tests/conftest.py": 'collect_ignore = ["data"]\n',
        "tests/data/test_sample_input.py": "def test_sample():\n    assert False\n",
    }
    code, out = run_gate(make_repo(tmp_path, extra=extra), capsys)
    assert code == 2, out
    assert "baseline run of tests/data/test_sample_input.py did not pass" in out
    assert "collect_ignore and norecursedirs do not apply" in out
    assert "never collects in exclude_tests" in out

    pyproject = PYPROJECT + 'exclude_tests = ["tests/data/*"]\n'
    (tmp_path / "excluded").mkdir()
    code, out = run_gate(make_repo(tmp_path / "excluded", extra=extra, pyproject=pyproject), capsys)
    assert code == 0, out


def test_an_unknown_base_is_undecidable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_gate(make_repo(tmp_path, tests=PINNED_TESTS), capsys, base="no-such-branch")
    assert code == 2, out
    assert "UNDECIDABLE: git diff failed" in out


def test_a_change_with_nothing_to_mutate_is_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    renamed = BASE.replace("Take amount out of balance.", "Subtract amount from balance.")
    code, out = run_gate(make_repo(tmp_path, tests=PINNED_TESTS, change=renamed), capsys)
    assert code == 0, out
    assert "0 mutant(s)" in out
    # Green, but not silently: the adopter is told that nothing was checked.
    assert "note: the change adds 1 Python line(s) under src_paths and none holds a comparison" in out


def test_a_kill_that_does_not_repeat_on_clean_source_is_undecidable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The extra test passes on its first run and fails on every later one, as a test that
    # leaves a row in a shared database would. Before, it turned the survivor into a kill.
    marker = tmp_path / "left-behind"
    leaky = WEAK_TESTS + textwrap.dedent(
        f"""
        from pathlib import Path

        def test_leaves_state_behind():
            marker = Path({str(marker)!r})
            assert not marker.exists(), "state left behind by an earlier run"
            marker.write_text("x")
        """
    )
    code, out = run_gate(make_repo(tmp_path, tests=leaky), capsys)
    assert code == 2, out
    assert "killed" not in out
    assert out.count("also failed on the unmutated source when run again afterwards") == 3


def test_a_kill_that_happens_once_is_undecidable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The extra test fails on its second run only, as a one-off timeout or race would.
    # That run is the surviving mutant's (`>=`); the others stop at an earlier failure.
    # Before, the one failure counted as a kill and the clean re-run passed: green.
    counter = tmp_path / "runs"
    flaky = WEAK_TESTS + textwrap.dedent(
        f"""
        from pathlib import Path

        def test_fails_on_its_second_run_only():
            counter = Path({str(counter)!r})
            runs = int(counter.read_text()) + 1 if counter.exists() else 1
            counter.write_text(str(runs))
            assert runs != 2, "an intermittent failure"
        """
    )
    code, out = run_gate(make_repo(tmp_path, tests=flaky), capsys)
    assert code == 2, out
    assert (
        "undecidable src/bank.py:4 `amount > balance` -> `amount >= balance` "
        "(the covering tests failed on this mutant, then passed on it when run again" in out
    )
    assert out.count("killed") == 2


def test_a_test_that_reads_the_source_cannot_fake_a_kill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    licence = "# Licence: Apache-2.0\n"
    tests = WEAK_TESTS + textwrap.dedent(
        """
        from pathlib import Path

        def test_the_licence_header_is_kept():
            source = Path(__file__).parents[1] / "src" / "bank.py"
            assert source.read_text().startswith("# Licence: Apache-2.0")
        """
    )
    repo = make_repo(tmp_path, tests=tests, base=licence + BASE, change=licence + GUARDED)
    code, out = run_gate(repo, capsys)
    assert code == 1, out
    assert "SURVIVED    src/bank.py:5 `amount > balance` -> `amount >= balance`" in out


def test_a_git_ignored_file_the_tests_need_is_named_as_the_cause(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A generated, git-ignored module (a build-time version file) exists in the working
    # tree only. The copy holds tracked files only, so the baseline fails; the message
    # must say so rather than only blame the suite.
    change = "from _version import VERSION\n" + GUARDED
    repo = make_repo(tmp_path, change=change, extra={".gitignore": "src/_version.py\n"})
    (repo / "src" / "_version.py").write_text('VERSION = "0.0.0"\n')
    code, out = run_gate(repo, capsys)
    assert code == 2, out
    assert "No module named '_version'" in out
    assert "holds only the files tracked in that commit (no generated, git-ignored or submodule" in out


def test_no_repository_hook_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path)
    marker = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n")
    hook.chmod(0o755)
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert not marker.exists(), "a repository hook ran"


def test_files_named_like_x_test_py_are_mapped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_gate(make_repo(tmp_path, tests=PINNED_TESTS, test_name="bank_test.py"), capsys)
    assert code == 0, out
    assert out.count("killed") == 3


# --------------------------------------------------------------------------- the test interpreter


def test_tests_import_the_copy_even_when_the_package_is_installed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, pyproject=PYPROJECT_NO_PYTHONPATH)
    # Stands in for an installed package (editable or not): the original source is importable.
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert out.count("killed") == 3


def test_coverage_that_sees_no_source_is_undecidable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = PYPROJECT_NO_PYTHONPATH + 'import_roots = ["lib"]\n'
    repo = make_repo(tmp_path, pyproject=pyproject, extra={"lib/README": "not a package\n"})
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    code, out = run_gate(repo, capsys)
    assert code == 2, out
    assert "coverage recorded no executed line under src_paths" in out


def test_a_bare_pytest_command_runs_under_the_gates_interpreter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = PYPROJECT.replace('test_command = ["python", "-m", "pytest"', 'test_command = ["pytest"')
    code, out = run_gate(make_repo(tmp_path, pyproject=pyproject), capsys)
    assert code == 0, out
    assert out.count("killed") == 3


# What pytest-cov does when addopts enables it: start its own coverage measurement, which
# replaces the gate's. The real plugin is not a dependency of this project.
PYTEST_COV_STAND_IN = """
import coverage

_started = []


def pytest_addoption(parser):
    group = parser.getgroup("cov")
    group.addoption("--cov", action="append", default=[], dest="cov_source")
    group.addoption("--no-cov", action="store_true", default=False, dest="no_cov")


def pytest_configure(config):
    if config.option.cov_source and not config.option.no_cov:
        measurement = coverage.Coverage(source=config.option.cov_source, data_file=None)
        measurement.start()
        _started.append(measurement)


def pytest_unconfigure(config):
    for measurement in _started:
        measurement.stop()
"""


def test_pytest_cov_in_addopts_does_not_hide_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    addopts = 'pythonpath = ["src"]\naddopts = "-p pytest_cov --cov=src"'
    pyproject = PYPROJECT.replace('pythonpath = ["src"]', addopts)
    repo = make_repo(tmp_path, pyproject=pyproject, extra={"pytest_cov.py": PYTEST_COV_STAND_IN})
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert out.count("killed") == 3


def test_pytest_cov_installed_but_not_loaded_gets_no_extra_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The plugin is importable but pytest does not load it (as with -p no:pytest_cov or
    # PYTEST_DISABLE_PLUGIN_AUTOLOAD). Before, --no-cov was passed anyway and pytest
    # refused it: every run was undecidable.
    repo = make_repo(tmp_path, extra={"pytest_cov.py": PYTEST_COV_STAND_IN})
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert out.count("killed") == 3


# What pytest-xdist does with -n N: run the tests in worker processes, which the gate's
# coverage measurement does not see. The real plugin is not a dependency of this project.
XDIST_STAND_IN = """
import subprocess
import sys


def pytest_addoption(parser):
    group = parser.getgroup("xdist")
    group._addoption("-n", "--numprocesses", type=int, default=0, dest="numprocesses")


def pytest_runtestloop(session):
    if not session.config.option.numprocesses:
        return None
    args = [*session.config.invocation_params.args, "-n", "0"]
    worker = subprocess.run([sys.executable, "-m", "pytest", *args], check=False)
    session.testsfailed = int(worker.returncode != 0)
    return True
"""


def test_xdist_workers_do_not_hide_coverage(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    addopts = 'pythonpath = ["src"]\naddopts = "-p xdist_stand_in -n 2"'
    pyproject = PYPROJECT.replace('pythonpath = ["src"]', addopts)
    repo = make_repo(tmp_path, pyproject=pyproject, extra={"xdist_stand_in.py": XDIST_STAND_IN})
    code, out = run_gate(repo, capsys)
    assert code == 0, out
    assert out.count("killed") == 3


def test_missing_coverage_is_undecidable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    monkeypatch.setitem(sys.modules, "coverage", None)  # makes `import coverage` fail
    code, out = run_gate(repo, capsys)
    assert code == 2, out
    assert "UNDECIDABLE: coverage is not importable" in out
    # The PyPI project named failclosed is another one: the hint names coverage itself.
    assert "pip install 'coverage[toml]>=7.5'" in out
    assert "failclosed[gate]" not in out


def test_help_explains_every_option(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        gate.main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--repo REPO the repository's top level" in text
    assert "(default: $MUTATION_BASE, then origin/main)" in text
    assert "--head HEAD the commit to check" in text


def test_an_unexpected_error_is_undecidable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> list[gate.Mutant]:
        raise RuntimeError("unforeseen")

    repo = make_repo(tmp_path)
    monkeypatch.setattr(gate, "mutants_for", broken)
    code, out = run_gate(repo, capsys)
    assert code == 2, out
    assert "UNDECIDABLE: internal error: RuntimeError('unforeseen')" in out


def test_an_output_encoding_without_the_characters_still_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As with PYTHONIOENCODING=ascii or a C locale on some systems. Before, printing the
    # first result raised UnicodeEncodeError after the whole run: exit 1, read as red.
    mutant = gate.Mutant("src/fx.py", 3, frozenset({3}), "`currency == '€'` -> `currency != '€'`", "")
    monkeypatch.setattr(
        gate, "gate", lambda *_: gate.Report([(mutant, gate.Status.KILLED, "1 test file(s)")])
    )
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", stdout)
    assert gate.main(["--repo", str(tmp_path), "--base", "HEAD~1"]) == 0
    stdout.flush()
    assert "killed      src/fx.py:3 `currency == '\\u20ac'`" in stdout.buffer.getvalue().decode("ascii")


def test_a_report_nobody_reads_is_undecidable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # As with `failclosed-mutation-gate | head -0`. Before, printing the first result
    # raised BrokenPipeError: a green run exited 1, which the contract reads as red.
    class ClosedPipe(io.StringIO):
        def write(self, _: str) -> int:
            raise BrokenPipeError(32, "Broken pipe")

    mutant = gate.Mutant("src/bank.py", 4, frozenset({4}), "`amount > balance` -> `amount >= balance`", "")
    monkeypatch.setattr(
        gate, "gate", lambda *_: gate.Report([(mutant, gate.Status.KILLED, "1 test file(s)")])
    )
    monkeypatch.setattr(sys, "stdout", ClosedPipe())
    assert gate.main(["--repo", str(tmp_path), "--base", "HEAD~1"]) == 2
    assert "UNDECIDABLE: cannot write the report to standard output" in capsys.readouterr().err


def test_the_gate_imports_only_the_standard_library() -> None:
    # The documented install is `pip install --no-deps` beside coverage, so the gate must
    # not need any of the package's runtime dependencies.
    probe = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import failclosed.tools.mutation_gate\n"
        "print(' '.join(sorted({m.split('.')[0] for m in set(sys.modules) - before})))\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True)
    imported = set(done.stdout.split())
    assert imported - set(sys.stdlib_module_names) == {"failclosed"}


# --------------------------------------------------------------------------- processes

COUNTDOWN_BASE = '''
def countdown(n: int) -> int:
    """Steps to reach zero."""
    return n
'''

COUNTDOWN = '''
def countdown(n: int) -> int:
    """Steps to reach zero."""
    steps = 0
    while True:
        if n == 0:
            return steps
        n -= 1
        steps += 1
'''


def _alive(pid: int) -> bool:
    """Whether ``pid`` is running; a killed process not yet reaped (a zombie) is not."""
    if Path("/proc/self").exists():
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in {"Z", "X"}
        except (OSError, IndexError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _survivors(pid_dir: Path, wait_s: float = 10) -> list[int]:
    """The processes recorded in ``pid_dir`` that are still running after up to ``wait_s``.

    SIGKILL is queued, not instant: under load, a process killed a moment before the gate
    returned can still be finishing a system call. One that was never killed stays
    running for the whole wait and is returned.
    """
    pids = [int(p.name) for p in pid_dir.iterdir()]
    deadline = time.monotonic() + wait_s
    while (alive := [pid for pid in pids if _alive(pid)]) and time.monotonic() < deadline:
        time.sleep(0.05)
    return alive


@pytest.fixture
def pid_dir(tmp_path: Path) -> Iterator[Path]:
    pids = tmp_path / "pids"
    pids.mkdir()
    yield pids
    for pid in (int(p.name) for p in pids.iterdir()):
        if _alive(pid):  # left behind: never let the test leak it too
            os.kill(pid, signal.SIGKILL)


def test_a_timed_out_mutant_leaves_no_process_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pid_dir: Path
) -> None:
    # Every run starts a helper (as a test that starts a local server would) and the
    # mutant that deletes the guard loops forever.
    tests = textwrap.dedent(
        f"""
        import subprocess
        import sys
        from pathlib import Path

        from bank import countdown

        def test_countdown():
            helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            Path({str(pid_dir)!r}, str(helper.pid)).touch()
            assert countdown(3) == 3
        """
    )
    pyproject = PYPROJECT.replace("mutant_timeout_s = 60", "mutant_timeout_s = 10")
    repo = make_repo(tmp_path, tests=tests, base=COUNTDOWN_BASE, change=COUNTDOWN, pyproject=pyproject)
    code, out = run_gate(repo, capsys)
    assert _survivors(pid_dir) == [], "helpers outlived their runs"
    pids = list(pid_dir.iterdir())
    assert code == 2, out
    assert "undecidable src/bank.py:6 guard `if n == 0:` deleted (timed out)" in out
    assert out.count("killed") == 3
    assert len(pids) == 9, "baseline, four mutants, a second run of each of the three kills, one clean re-run"


def test_sigterm_kills_the_running_tests_and_removes_the_copy(tmp_path: Path, pid_dir: Path) -> None:
    # SIGTERM is what timeout, docker stop and CI cancellation send. Before, it ended the
    # gate at once: the test run, which leads its own session, and the scratch copy
    # outlived it.
    tests = PINNED_TESTS + textwrap.dedent(
        f"""
        import os
        import time
        from pathlib import Path

        def test_slow():
            Path({str(pid_dir)!r}, str(os.getpid())).touch()
            time.sleep(120)
        """
    )
    repo = make_repo(tmp_path, tests=tests)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    command = [
        sys.executable,
        "-m",
        "failclosed.tools.mutation_gate",
        "--repo",
        str(repo),
        "--base",
        "HEAD~1",
    ]
    with subprocess.Popen(
        command, env={**os.environ, "TMPDIR": str(scratch)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as running:
        try:
            deadline = time.monotonic() + 60
            while not any(pid_dir.iterdir()):
                assert running.poll() is None, running.communicate()
                assert time.monotonic() < deadline, "the test run never started"
                time.sleep(0.1)
            running.send_signal(signal.SIGTERM)
            _, err = running.communicate(timeout=30)
        finally:
            if running.poll() is None:
                running.kill()
    assert running.returncode == 2, err
    assert b"UNDECIDABLE: stopped by SIGTERM" in err
    assert _survivors(pid_dir) == []
    assert list(scratch.iterdir()) == [], "the scratch copy outlived the gate"


def test_sigterm_while_the_copy_is_removed_still_removes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # SIGTERM can land while the scratch copy is being removed, which takes seconds for a
    # repository of many files. Before, it stopped the removal half way: the copy stayed
    # behind, and the message said it had been removed.
    repo = make_repo(tmp_path, change=BASE.replace("Take amount", "Subtract amount"))
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    real_rmtree = shutil.rmtree
    interrupted: list[str] = []

    def rmtree_interrupted(path: str, *args: Any, **kwargs: Any) -> None:
        if not interrupted:
            interrupted.append(path)
            signal.raise_signal(signal.SIGTERM)  # the gate's handler raises here
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree_interrupted)
    # Some Python versions bind shutil.rmtree inside tempfile when it is imported.
    monkeypatch.setattr(tempfile, "_rmtree", rmtree_interrupted, raising=False)
    code, out = run_gate(repo, capsys)
    assert code == 2, out
    assert "UNDECIDABLE: stopped by SIGTERM" in out
    assert interrupted, "the removal was never interrupted"
    assert list(scratch.iterdir()) == [], "the scratch copy outlived the gate"


def test_the_first_sigterm_raises_and_later_ones_are_ignored() -> None:
    def callers_own_handler(*_: object) -> None:
        pass

    previous = signal.signal(signal.SIGTERM, callers_own_handler)
    try:
        with gate._stop_on_sigterm():
            with pytest.raises(gate._Stopped):
                signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)  # during the clean-up: ignored
        assert signal.getsignal(signal.SIGTERM) is callers_own_handler, "the handler is put back"
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_sigterm_handling_is_skipped_outside_the_main_thread() -> None:
    # signal.signal refuses to run there; main() called from a worker thread must still work.
    errors: list[BaseException] = []

    def enter() -> None:
        try:
            with gate._stop_on_sigterm():
                pass
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion below
            errors.append(exc)

    worker = threading.Thread(target=enter)
    worker.start()
    worker.join()
    assert errors == []


def test_a_run_cut_short_kills_its_group_and_stops_the_container(tmp_path: Path, pid_dir: Path) -> None:
    # Killing the docker client does not stop its container, so a run cut short must
    # call on_stop (docker kill) as a timeout does. Before, only a timeout called it.
    stopped: list[bool] = []

    class CutShort(Exception):
        pass

    def cut_short(*_: object) -> None:
        raise CutShort

    child = (
        f"import os, pathlib, time; pathlib.Path({str(pid_dir)!r}, str(os.getpid())).touch(); time.sleep(60)"
    )
    previous = signal.signal(signal.SIGALRM, cut_short)
    signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        with pytest.raises(CutShort):
            gate._run([sys.executable, "-c", child], tmp_path, 60, os.environ, lambda: stopped.append(True))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert stopped == [True]
    assert _survivors(pid_dir) == []


# --------------------------------------------------------------------------- runner_image


def test_runner_image_wraps_each_command_in_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAILCLOSED_TEST_DATABASE_URL", "postgresql://localhost/x")
    monkeypatch.setenv("UNRELATED_TOKEN", "never-forwarded")
    settings = gate.Settings(
        ("src",), ("tests",), ("python", "-m", "pytest"), 60, runner_image="failclosed-test:local"
    )
    command = gate.build_command(settings, tmp_path, ["-m", "pytest"], import_roots=("src", "."))
    assert command[:2] == ["docker", "run"]
    assert command[-4:] == ["failclosed-test:local", "python", "-m", "pytest"]
    assert f"{tmp_path}:/work" in command
    forwarded = [command[i + 1] for i, part in enumerate(command) if part == "-e"]
    assert "FAILCLOSED_TEST_DATABASE_URL" in forwarded
    assert "PYTHONPATH=/work/src:/work" in forwarded, "container paths, not host paths"
    names = [name for name in forwarded if "=" not in name]
    assert all(name.startswith("FAILCLOSED_") for name in names)
    assert "UNRELATED_TOKEN" not in " ".join(command)
    assert "postgresql://localhost/x" not in command, "values come from the environment, not argv"


# Stands in for the docker CLI. `docker run` is emulated with a copy for the bind mount
# (copied in before the run and back afterwards), a working directory, and an
# environment holding only PATH and the -e variables, so coverage in the "container"
# records paths under the container root, as a real container would.
DOCKER_SHIM = """\
#!{python}
import json, os, shutil, subprocess, sys

argv = sys.argv[1:]
with open({log!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\\n")
if argv[:1] == ["kill"]:
    sys.exit(0)
args = argv[1:]
mounts, workdir, env = [], None, {{"PATH": os.environ["PATH"]}}
while args[0].startswith("-"):
    flag = args.pop(0)
    if flag == "--rm":
        continue
    value = args.pop(0)
    if flag == "-v":
        mounts.append(value.rsplit(":", 1))
    elif flag == "-w":
        workdir = value
    elif flag == "-e":
        name, sep, given = value.partition("=")
        if sep:
            env[name] = given
        elif name in os.environ:
            env[name] = os.environ[name]
image, program, *rest = args
for host, container in mounts:
    shutil.rmtree(container, ignore_errors=True)
    shutil.copytree(host, container, symlinks=True)
code = subprocess.run([{python!r}, *rest], cwd=workdir, env=env, check=False).returncode
for host, container in mounts:
    shutil.copytree(container, host, symlinks=True, dirs_exist_ok=True)
sys.exit(code)
"""


def test_runner_image_runs_every_command_in_the_container(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    shim_dir.mkdir()
    (shim_dir / "docker").write_text(DOCKER_SHIM.format(python=sys.executable, log=str(log)))
    (shim_dir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    container_root = tmp_path / "container" / "work"
    monkeypatch.setattr(gate, "CONTAINER_ROOT", str(container_root))
    monkeypatch.setenv("FAILCLOSED_GATE_SAMPLE", "forwarded")
    monkeypatch.setenv("UNRELATED_SAMPLE", "kept out")
    # The tests prove what reached the container: the forwarded variable, nothing else of
    # the gate's environment, and the copy (not the host path) first on the import path.
    tests = PINNED_TESTS + textwrap.dedent(
        f"""
        import os
        import bank

        def test_ran_in_the_container():
            assert os.environ.get("FAILCLOSED_GATE_SAMPLE") == "forwarded"
            assert "UNRELATED_SAMPLE" not in os.environ
            assert bank.__file__.startswith({str(container_root)!r})
        """
    )
    pyproject = PYPROJECT_NO_PYTHONPATH + 'runner_image = "sample-test:local"\n'
    code, out = run_gate(make_repo(tmp_path, tests=tests, pyproject=pyproject), capsys)
    assert code == 0, out
    assert out.count("killed") == 3
    runs = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(runs) == 9, "pytest --help, baseline, three mutants run twice each, one clean re-run"
    for run in runs:
        assert run[:2] == ["run", "--rm"]
        forwarded = run.index("FAILCLOSED_GATE_SAMPLE")
        assert run[forwarded - 1] == "-e", "forwarded by name; docker reads the value"
        after_image = run[run.index("sample-test:local") + 1 :]
        assert after_image[0] == "python"
        assert not any(os.path.isabs(arg.split("=", 1)[-1]) for arg in after_image[1:]), after_image
