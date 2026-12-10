"""The logging contract: the library emits, the host picks where lines go."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from failclosed.core.logging import configure_logging


@pytest.fixture(autouse=True)
def _restore() -> Iterator[None]:
    yield
    structlog.reset_defaults()


def test_json_lines_go_to_the_chosen_stream() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    structlog.get_logger("failclosed.llm.gateway").warning("gateway.fallback", model="m")
    line = json.loads(stream.getvalue())
    assert line["event"] == "gateway.fallback"
    assert line["level"] == "warning"
    assert line["model"] == "m"


def test_stdlib_mode_hands_events_to_logging_under_the_module_name(caplog: pytest.LogCaptureFixture) -> None:
    configure_logging(stdlib=True, level=logging.INFO)
    with caplog.at_level(logging.INFO, logger="failclosed"):
        structlog.get_logger("failclosed.llm.spend_cap").critical("spend_cap.engaged", scope="global")
        structlog.get_logger("failclosed.llm.spend_cap").debug("filtered.out")
    [record] = caplog.records
    assert record.name == "failclosed.llm.spend_cap"
    assert record.levelno == logging.CRITICAL
    assert json.loads(record.getMessage())["scope"] == "global"


def test_silent_mode_emits_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(silent=True)
    structlog.get_logger("failclosed").critical("anything")
    assert capsys.readouterr().out == ""
