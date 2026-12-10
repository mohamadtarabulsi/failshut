"""Show the mutation gate going red on this repository.

Clones HEAD into a scratch directory, commits a range guard in ``to_money`` that no
test pins, and runs this checkout's gate on that commit. The self-test passes only if the gate
exits 1 and names a survivor. Nothing is written to this repository.

Usage: ``python tools/mutation_selftest.py``. Exit codes: 0 the gate went red as
expected, 1 it did not, 2 the self-test could not be set up, the gate ran out of time, or
SIGTERM stopped the self-test. In the last two cases the gate is sent SIGTERM and waited
for, so that it kills its tests and removes its own scratch copy; Ctrl-C does the same
and then ends the self-test with exit 130.
"""

from __future__ import annotations

import contextlib
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGET = Path("src/failclosed/core/decimal_money.py")
ANCHOR = """    if not result.is_finite():
        raise NonFiniteMoneyError(f"non-finite amount: {result!r}")
"""
UNPINNED_GUARD = """    if abs(result) > Decimal("1e15"):
        raise MoneyParseError("amount out of range")
"""
SCRATCH_IDENTITY = ("-c", "user.name=gate-selftest", "-c", "user.email=gate-selftest@example.com")
# Example limits: the whole gate run, and its clean-up once it has been sent SIGTERM.
GATE_TIMEOUT_S = 1800.0
GATE_STOP_TIMEOUT_S = 120.0


class Stopped(BaseException):
    """SIGTERM reached the self-test."""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, timeout=120)


@contextlib.contextmanager
def _stop_on_sigterm() -> Iterator[None]:
    """Turn the first SIGTERM into :class:`Stopped` while the block runs (main thread only)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    fired = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal fired
        if not fired:
            fired = True
            raise Stopped

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


def run_gate(
    command: Sequence[str], timeout_s: float = GATE_TIMEOUT_S, stop_timeout_s: float = GATE_STOP_TIMEOUT_S
) -> tuple[int | None, str]:
    """Run the gate and collect its output; stop it cleanly if the self-test is cut short.

    The gate runs in its own session, so a Ctrl-C at the terminal reaches only the
    self-test. On a timeout, SIGTERM to the self-test or Ctrl-C, the gate is sent SIGTERM
    and waited for (up to ``stop_timeout_s``, then killed): SIGTERM is the signal on which
    it kills its running tests and removes its scratch copy.

    Args:
        command: The gate's argv.
        timeout_s: Limit for the whole run, in seconds.
        stop_timeout_s: Limit for the gate's clean-up once it has been sent SIGTERM.

    Returns:
        The gate's exit code, or ``None`` if it ran out of time, and its output.

    Raises:
        Stopped: SIGTERM reached the self-test; the gate has been stopped.
        KeyboardInterrupt: Ctrl-C; the gate has been stopped.
    """
    with (
        _stop_on_sigterm(),
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        ) as gate,
    ):
        try:
            output, _ = gate.communicate(timeout=timeout_s)
        except (subprocess.TimeoutExpired, Stopped, KeyboardInterrupt) as exc:
            gate.send_signal(signal.SIGTERM)
            try:
                output, _ = gate.communicate(timeout=stop_timeout_s)
            except subprocess.TimeoutExpired:
                gate.kill()
                output, _ = gate.communicate()
            if not isinstance(exc, subprocess.TimeoutExpired):
                print(output, file=sys.stderr)
                raise
            return None, output
        return gate.returncode, output


def main() -> int:
    """Run the self-test.

    Returns:
        0 if the gate went red, 1 if it did not, 2 if setup failed, the gate ran out of
        time or SIGTERM stopped the self-test.
    """
    try:
        with _stop_on_sigterm():
            return _self_test()
    except Stopped:
        print("self-test: stopped by SIGTERM; a running gate was stopped first", file=sys.stderr)
        return 2


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="gate-selftest-") as scratch:
        clone = Path(scratch) / "repo"
        try:
            _git(REPO, "clone", "--quiet", "--no-hardlinks", str(REPO), str(clone))
            source = (clone / TARGET).read_text(encoding="utf-8")
            if ANCHOR not in source:
                print(f"self-test: anchor not found in {TARGET}", file=sys.stderr)
                return 2
            (clone / TARGET).write_text(source.replace(ANCHOR, ANCHOR + UNPINNED_GUARD, 1), encoding="utf-8")
            _git(
                clone,
                *SCRATCH_IDENTITY,
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qam",
                "add an unpinned guard",
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            print(f"self-test: setup failed: {exc}", file=sys.stderr)
            return 2
        gate = [
            sys.executable,
            "-m",
            "failclosed.tools.mutation_gate",
            "--repo",
            str(clone),
            "--base",
            "HEAD~1",
        ]
        code, output = run_gate(gate)
    print(output)
    if code is None:
        print(f"self-test: the gate did not finish within {GATE_TIMEOUT_S:.0f} s and was stopped")
        return 2
    if code == 1 and "SURVIVED" in output:
        print("self-test passed: a guard no test pins turned the gate red")
        return 0
    print(f"self-test FAILED: expected exit 1 with a survivor, got exit {code}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
