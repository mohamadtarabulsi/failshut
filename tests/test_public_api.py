"""The public API: every exported name resolves, and each package imports on its own."""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

PACKAGES = ("failclosed.core", "failclosed.llm", "failclosed.mcp", "failclosed.pit", "failclosed.rails")


@pytest.mark.parametrize("package", PACKAGES)
def test_every_exported_name_resolves(package: str) -> None:
    module = importlib.import_module(package)
    exported = getattr(module, "__all__", [])
    missing = [name for name in exported if not hasattr(module, name)]
    assert not missing
    assert len(exported) == len(set(exported))


@pytest.mark.parametrize("package", PACKAGES)
def test_each_package_imports_first_in_a_fresh_interpreter(package: str) -> None:
    # Import order bugs (cycles through package __init__ files) only show when a
    # package is the first thing imported.
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, "-c", f"import {package}"], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr


def test_ci_tools_import_without_the_runtime_stack() -> None:
    code = "import sys, failclosed.tools.pit_scan, failclosed.tools.mutation_gate; " + (
        "print(sorted(m for m in ('asyncpg', 'redis', 'mcp', 'pydantic') if m in sys.modules))"
    )
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    assert result.stdout.strip() == "[]", "the CI tools must run where only the standard library is installed"
