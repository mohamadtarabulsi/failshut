"""Show the mutation gate going red on this repository.

Clones HEAD into a scratch directory, commits a range guard in ``to_money`` that no
test pins, and runs this checkout's gate on that commit. The self-test passes only if the gate
exits 1 and names a survivor. Nothing is written to this repository.

Usage: ``python tools/mutation_selftest.py``. Exit codes: 0 the gate went red as
expected, 1 it did not, 2 the self-test could not be set up.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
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


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, timeout=120)


def main() -> int:
    """Run the self-test.

    Returns:
        0 if the gate went red, 1 if it did not, 2 if setup failed.
    """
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
        done = subprocess.run(gate, capture_output=True, text=True, timeout=1800, check=False)
    print(done.stdout + done.stderr)
    if done.returncode == 1 and "SURVIVED" in done.stdout:
        print("self-test passed: a guard no test pins turned the gate red")
        return 0
    print(f"self-test FAILED: expected exit 1 with a survivor, got exit {done.returncode}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
