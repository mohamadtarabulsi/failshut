"""Show the mutation gate going red on this repository.

Commits an unpinned guard in a scratch clone and expects the gate to exit 1.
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
TARGET = Path("src/agentfuse/core/decimal_money.py")
ANCHOR = """    if not result.is_finite():
        raise NonFiniteMoneyError(f"non-finite amount: {result!r}")
"""
UNPINNED_GUARD = """    if abs(result) > Decimal("1e15"):
        raise MoneyParseError("amount out of range")
"""
SCRATCH_IDENTITY = ("-c", "user.name=gate-selftest", "-c", "user.email=gate-selftest@example.com")
# Limits for the gate run and for its clean-up after SIGTERM.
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

    On a timeout, SIGTERM or Ctrl-C the gate gets SIGTERM so it can clean up.

    Args:
        command: The gate's argv.
        timeout_s: Limit for the whole run, in seconds.
        stop_timeout_s: Limit for the gate's clean-up after SIGTERM.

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
        0 the gate went red, 1 it did not, 2 setup failed, timeout or SIGTERM.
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
            "agentfuse.tools.mutation_gate",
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
