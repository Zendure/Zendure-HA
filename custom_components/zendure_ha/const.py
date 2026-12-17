"""Constants for the Zendure integration."""

from enum import Enum, IntEnum
from math import sqrt
from typing import Any

DOMAIN = "zendure_ha"

PANEL_TITLE = "Zendure"

class Phase(IntEnum):
    all = 0
    l1 = 1
    l2 = 2
    l3 = 3

    def __str__(self) -> str:
        return self.name.upper()


PhaseModi = {None: "unknown", Phase.all: "all", Phase.l1: "l1", Phase.l2: "l2", Phase.l3: "l3"}  # the select options: the key is the semantic value, the label its name


class DistributionMode(Enum):
    OFF = 0
    MANUAL = 1
    SMART = 2
    SMART_DISCHARGING = 3
    SMART_CHARGING = 4
    STORE_SOLAR = 5
    INDIVIDUAL = 6  # every battery its own setpoint from the plan
    SMART_PASSTHROUGH = 7  # smart discharging, and every device delivers at least its own solar: no solar is stored


DistributionModi = {m: m.name.lower() for m in DistributionMode}  # the select options keyed on the mode itself; the lowercase names are the translation keys


def watt_factor(state: Any, phase: Phase = Phase.all) -> float:
    # multiplier that turns a sensor reading into watts; a current needs a voltage, and that follows from the phase
    unit = state.attributes.get("unit_of_measurement") if state is not None else None
    if unit in ("kW", "kilowatt", "kilowatts"):
        return 1000.0
    if unit == "A":
        return 400.0 * sqrt(3) if phase == Phase.all else 230.0
    return 1.0

