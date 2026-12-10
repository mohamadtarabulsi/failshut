"""The point-in-time scanner flags reads that bound only one time axis."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from tests.conftest import ROOT
from tools import check_pit_knowledge_time as pit

CONFIG = '[tool.failclosed.pit]\ntables = ["pit_observations"]\npaths = ["src"]\n'


def scan(tmp_path: Path, code: str) -> list[str]:
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "pyproject.toml").write_text(CONFIG)
    target = tmp_path / "src" / "reader.py"
    target.write_text(textwrap.dedent(code))
    return [f.render(tmp_path) for f in pit.scan_file(target, ("pit_observations",))]


def test_both_bounds_pass(tmp_path: Path) -> None:
    code = """
    SQL = "SELECT value FROM pit_observations WHERE event_time <= $1 AND knowledge_time <= $1"
    """
    assert scan(tmp_path, code) == []


def test_missing_knowledge_bound_is_flagged(tmp_path: Path) -> None:
    code = """
    def read(conn, asof):
        return conn.fetch(
            "SELECT value FROM pit_observations o "
            "WHERE o.event_time <= $1 ORDER BY o.event_time DESC",
            asof,
        )
    """
    assert scan(tmp_path, code) == ["src/reader.py:4: reads pit_observations without knowledge_time <= asof"]


def test_joins_fstrings_and_concatenation_are_scanned(tmp_path: Path) -> None:
    code = """
    COLUMNS = "value"
    A = f"SELECT {COLUMNS} FROM series s JOIN pit_observations p ON p.series_id = s.id"
    B = "SELECT value FROM " + "pit_observations WHERE knowledge_time <= $1"
    """
    assert scan(tmp_path, code) == [
        "src/reader.py:3: reads pit_observations without event_time <= asof and knowledge_time <= asof",
        "src/reader.py:4: reads pit_observations without event_time <= asof",
    ]


def test_writes_and_exemptions_are_not_reads(tmp_path: Path) -> None:
    code = """
    W = "INSERT INTO pit_observations (series_id) VALUES ($1)"
    D = "DELETE FROM pit_observations WHERE series_id = $1"
    X = "SELECT count(*) FROM pit_observations -- pit: exempt audit of every version"
    O = "SELECT value FROM other_table"
    """
    assert scan(tmp_path, code) == []


def test_bad_config_or_unparsable_source_exits_2(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.failclosed.pit]\ntables = []\n")
    assert pit.main(["--repo", str(tmp_path)]) == 2
    (tmp_path / "pyproject.toml").write_text(CONFIG)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "broken.py").write_text("def (:\n")
    assert pit.main(["--repo", str(tmp_path)]) == 2


def test_violations_exit_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    scan(tmp_path, 'Q = "SELECT * FROM pit_observations"\n')
    assert pit.main(["--repo", str(tmp_path)]) == 1
    assert "reads pit_observations" in capsys.readouterr().out


def test_this_repository_is_clean() -> None:
    assert pit.main(["--repo", str(ROOT)]) == 0
