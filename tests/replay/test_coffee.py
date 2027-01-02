"""The coffee machine against the live Distribution: how far the meter shoots over when the load falls away."""

import asyncio

import pytest

from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.zendure.solarflow import LINE_AHEAD_S
from replay import replay

# one cup of coffee on the meter, (s, W): measured 2026-12-26 on 21 flanks with the fleet standing still, the meter at 1 Hz
COFFEE = ((0, 1550), (13, 0), (17, 1550), (21, 950), (63, 0))
# the production fleet, charged as on 2026-12-27 08:39:55, just before a recorded cup under smart discharging: key, kWh, rated power, soc
FLEET = (("sf4000_35", 8.0, 2400, 72), ("sf4000_74", 8.0, 3000, 72), ("sf2400_45", 6.24, 2400, 71), ("sf2400_12", 10.08, 2400, 74), ("sf2400_37", 8.64, 2000, 71), ("sf1600_62", 1.92, 800, 72), ("sf800_50", 1.92, 800, 72))
# how that cup started: the two that carried the base load, W, and the start from standstill that fits its meter, s
RUNNING = {"sf2400_45": 600, "sf2400_12": 637}
START = {"sf4000_35": 3.0}
LEAD_S, TAIL_S = 120, 60  # s of base load before the cup, so the fleet has settled, and after it

# per base load the current control's result, measured 2026-12-28 under the device model of replay.py: worse on any measure fails
# measured again 2027-01-02: a third battery starts only after 20 s, so the cup falls away under two
# 1237 W is what the fleet delivered just before that recorded cup
BENCHMARKS = {1237: {"overshoot": 1549, "export_wh": 3.1}}


def series(base: int, extra: dict | None = None) -> dict:
    # the house: the base load with one cup in it; the recording has no fleet in it, so its meter is the house
    seconds = range(LEAD_S + COFFEE[-1][0] + TAIL_S)
    flat = {key: [0] * len(seconds) for key, *_ in FLEET}
    return {
        "devices": [{"key": key, "kwh": kwh, "power_discharge": watts, "power_charge": -watts, "soc_min": 10.0, "soc_max": 92.0, "power": RUNNING.get(key, 0), **({"start_s": START[key]} if key in START else {}), **(extra or {}).get(key, {})} for key, kwh, watts, _ in FLEET],
        "t": list(seconds),
        "p1": [base + next((watts for at, watts in reversed(COFFEE) if at <= second - LEAD_S), 0) for second in seconds],
        "pv": [0] * len(seconds),
        "power": flat,
        "solar": flat,
        "soc": {key: [soc] * len(seconds) for key, _, _, soc in FLEET},
    }


def run(base: int, monkeypatch, extra: dict | None = None, age: float = 0.0) -> dict:
    # the meter the control was given at every tick, next to what the replay sums up
    grid, ages, process = [], [], Distribution._process_p1

    async def record(self, p1, power, now):
        grid.append(p1)
        if age:
            self.meter_line = (0.3, 1.5, 0.8)  # a meter that shifts, its place on the line is still to be found
        await process(self, p1, power, now)
        ages.append(self.meter_age)

    monkeypatch.setattr(Distribution, "_process_p1", record)
    result = asyncio.run(replay({**series(base, extra), "meter_age": age}, DistributionMode.SMART_DISCHARGING))
    cup = grid[LEAD_S:]
    return {"overshoot": -min(cup), "export_wh": sum(-watts for watts in cup if watts < 0) / 3600, "import_wh": sum(watts for watts in cup if watts > 0) / 3600, "grid": grid, "total_wh": result["total_wh"], "meter_age": ages[-1]}


@pytest.mark.parametrize("base", sorted(BENCHMARKS))
def test_coffee_overshoot(base: int, monkeypatch) -> None:
    bench, result = BENCHMARKS[base], run(base, monkeypatch)
    assert result["overshoot"] <= bench["overshoot"] * 1.01 + 1, f"base {base} W: the meter shot {result['overshoot']} W over against {bench['overshoot']} W"
    assert result["export_wh"] <= bench["export_wh"] * 1.01 + 0.1, f"base {base} W: {result['export_wh']:.1f} Wh fed in against {bench['export_wh']} Wh"


@pytest.mark.parametrize("age", [0.6, 1.1])
def test_the_control_measures_how_old_the_meter_value_is(age: float, monkeypatch) -> None:
    # the control calculates every device from the setpoints it sent, with the wait and the rate of that device, and finds the place on the line of the meter at which the house stays flat while they move;
    # the replay's devices take every command at once here, so that calculation holds
    extra = {key: {"setpoint_s": 1.4, "ramp_w_s": 235.0, "process_s": 0.0, "believed": (1.4, 235.0)} for key, *_ in FLEET}
    assert abs(run(1237, monkeypatch, extra, age)["meter_age"] - LINE_AHEAD_S - age) <= 0.15
