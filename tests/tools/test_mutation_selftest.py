"""The mutation gate's self-test stops the gate cleanly when it is cut short."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from tools import mutation_selftest

REPO = Path(__file__).resolve().parents[2]

# Stands in for the gate: on SIGTERM it cleans up and exits 2, as the gate does.
GATE_STAND_IN = textwrap.dedent(
    """\
    import os, signal, sys, time
    from pathlib import Path

    def stop(*_):
        print("stand-in: cleaned up after SIGTERM", flush=True)
        sys.exit(2)

    signal.signal(signal.SIGTERM, stop)
    Path(sys.argv[1]).write_text(str(os.getpid()))
    time.sleep(60)
    """
)


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(path: Path, process: subprocess.Popen[bytes] | None = None) -> int:
    deadline = time.monotonic() + 30
    while not path.exists() or not path.read_text():
        assert process is None or process.poll() is None, process.communicate()
        assert time.monotonic() < deadline, "the stand-in never started"
        time.sleep(0.05)
    return int(path.read_text())


def test_a_gate_that_runs_out_of_time_is_stopped_with_sigterm(tmp_path: Path) -> None:
    # Before, subprocess.run's timeout sent SIGKILL: the gate could not kill its tests or
    # remove its scratch copy, and the TimeoutExpired escaped as a traceback (exit 1).
    pid_file = tmp_path / "gate.pid"
    command = [sys.executable, "-c", GATE_STAND_IN, str(pid_file)]
    started = time.monotonic()
    code, output = mutation_selftest.run_gate(command, timeout_s=3)
    assert code is None
    assert "stand-in: cleaned up after SIGTERM" in output
    assert time.monotonic() - started < 30
    assert not _running(_wait_for(pid_file))


def test_sigterm_to_the_self_test_stops_the_gate_first(tmp_path: Path) -> None:
    # Before, SIGTERM ended the self-test at once: the gate it had started kept running,
    # orphaned, with its scratch copy and the self-test's clone left behind.
    pid_file = tmp_path / "gate.pid"
    driver = textwrap.dedent(
        f"""\
        import sys
        sys.path.insert(0, {str(REPO)!r})
        from tools.mutation_selftest import Stopped, run_gate

        try:
            run_gate([sys.executable, "-c", {GATE_STAND_IN!r}, {str(pid_file)!r}])
        except Stopped:
            sys.exit(2)
        sys.exit(0)
        """
    )
    with subprocess.Popen(
        [sys.executable, "-c", driver], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as running:
        try:
            gate_pid = _wait_for(pid_file, running)
            running.send_signal(signal.SIGTERM)
            _, err = running.communicate(timeout=30)
        finally:
            if running.poll() is None:
                running.kill()
    assert running.returncode == 2, err
    assert b"stand-in: cleaned up after SIGTERM" in err
    assert not _running(gate_pid), "the gate outlived the self-test"
