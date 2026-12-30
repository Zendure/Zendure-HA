"""The log lines the integration keeps for the diagnostics tab of the panel."""

import logging

import pytest

from custom_components.zendure_ha.log import EVENT, LINES, LOGGER, Counts, LogBuffer
from custom_components.zendure_ha.zendure.device import ConnectionType


@pytest.fixture
def log():
    # the buffer on the integration's logger, taken off again with the level it set
    buffer = LogBuffer()
    LOGGER.addHandler(buffer)
    yield buffer
    LOGGER.removeHandler(buffer)
    LOGGER.setLevel(logging.NOTSET)


def test_the_buffer_keeps_the_last_lines_and_numbers_on(log) -> None:
    for i in range(LINES + 5):
        logging.getLogger("custom_components.zendure_ha.zendure.driver").warning("round %d", i)
    assert len(log.lines) == LINES
    assert (log.lines[0]["n"], log.lines[-1]["n"]) == (6, LINES + 5)
    assert {k: v for k, v in log.lines[-1].items() if k != "t"} == {"n": LINES + 5, "level": "WARNING", "name": "zendure.driver", "msg": f"round {LINES + 4}"}


@pytest.mark.parametrize(("level", "kept"), [("default", ["warning"]), ("info", ["info", "warning"]), ("debug", ["debug", "info", "warning"])])
def test_the_level_follows_the_setting(log, level: str, kept: list) -> None:
    logger = logging.getLogger("custom_components.zendure_ha.solver")
    log.use(level)
    for name in ("debug", "info", "warning"):
        getattr(logger, name)(name)
    assert [line["msg"] for line in log.lines] == kept


def test_an_exception_keeps_its_traceback(log) -> None:
    try:
        raise ValueError("no plan")
    except ValueError:
        logging.getLogger("custom_components.zendure_ha.solver").exception("solve failed")
    assert log.lines[-1]["msg"].startswith("solve failed\nTraceback") and log.lines[-1]["msg"].endswith("ValueError: no plan")


def test_an_event_is_kept_at_the_default_level(log) -> None:
    logging.getLogger("custom_components.zendure_ha.solver").info("a plain info line")
    EVENT.info("Solver ran: %s", "kOptimal")
    assert [(line["name"], line["msg"]) for line in log.lines] == [("event", "Solver ran: kOptimal")]


def test_the_counts_cover_the_last_24_hours(monkeypatch) -> None:
    counts = Counts()
    # a write 25 hours ago, then two writes and a failed round now
    monkeypatch.setattr("custom_components.zendure_ha.log.time.time", lambda: 1000 * 3600.0)
    counts.add("zensdk")
    monkeypatch.setattr("custom_components.zendure_ha.log.time.time", lambda: 1025 * 3600.0)
    for kind, error in (("zensdk", ""), ("zensdk", ""), ("failed", "TimeoutError()")):
        counts.add(kind, error)
    assert (counts.total(), counts.error) == ({"zensdk": 2, "failed": 1}, "TimeoutError()")
