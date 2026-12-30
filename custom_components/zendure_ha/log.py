"""The last log lines of the integration in memory, for the diagnostics tab of the panel."""

from __future__ import annotations

import logging
import time
from collections import Counter, deque
from itertools import count

LINES = 2000  # log lines kept in memory; the oldest falls off
LOGGER = logging.getLogger(__package__)  # every logger of the integration sits under it
LEVELS = {"info": logging.INFO, "debug": logging.DEBUG}  # anything else leaves the level to Home Assistant
EVENT = logging.getLogger(f"{__package__}.event")  # what the integration decided or noticed; always logged, whatever the level
EVENT.setLevel(logging.INFO)
_FORMAT = logging.Formatter()


class Counts:
    """What a device was sent, counted per hour over the last 24 hours."""

    def __init__(self) -> None:
        self.hours: dict[int, Counter] = {}
        self.error = ""  # the last thing that went wrong

    def add(self, kind: str, error: str = "") -> None:
        # a new hour opens its own count and drops the one of a day ago
        if (hour := int(time.time() // 3600)) not in self.hours:
            self.hours = {h: c for h, c in self.hours.items() if h > hour - 24} | {hour: Counter()}
        self.hours[hour][kind] += 1
        self.error = error or self.error

    def total(self) -> dict:
        return dict(sum(self.hours.values(), Counter()))


def sent(devices) -> list[dict]:
    # per device that counts, its connection, what it was sent and its last error: for the panel and the download
    return [{"name": d.title, "connection": d.connection.name.lower(), "error": d.counts.error} | d.counts.total() for d in devices if hasattr(d, "counts")]


class LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: deque[dict] = deque(maxlen=LINES)
        self._seq = count(1)

    def emit(self, record: logging.LogRecord) -> None:
        # a line as the panel shows it, numbered so the panel asks only for what is new; an exception keeps its traceback
        msg = record.getMessage() + (f"\n{_FORMAT.formatException(record.exc_info)}" if record.exc_info else "")
        self.lines.append({"n": next(self._seq), "t": record.created, "level": record.levelname, "name": record.name.removeprefix(f"{LOGGER.name}."), "msg": msg})

    def use(self, name: str) -> None:
        # the level of the setting; a Handler already has an attribute called level
        LOGGER.setLevel(LEVELS.get(name, logging.NOTSET))
