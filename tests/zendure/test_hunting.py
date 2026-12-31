"""Two SF2400 AC on a meter of a known age that is quicker than the set wait: a load that goes off must not make the setpoints hunt."""

import asyncio
import random

import pytest
from test_zendure import ConnectionType, make_device, zendure_module

from conftest import fake_hass
from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.device import DeviceState
from custom_components.zendure_ha.distribution import METER_AGE_MARGIN_S, Distribution

STEP_S = 0.05  # s per step of the simulated batteries and meter
SWITCH_S = 40  # s between switching the load
LOAD_W, BASE_W = 1000, 160  # as in Zendure-HA issue 1881


def hunt(monkeypatch, wait: float, rate: float, delay: float, mean: float, ramp: float, set_wait: float) -> float:
    # the mean import and export while the load goes off for the third to fifth time; the batteries move `wait` s after a command at `rate` W/s, the meter shows the mean of `mean` s, `delay` s later
    async def scenario() -> float:
        now, rng, grid = [1000.0], random.Random(1), []
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        dist = Distribution(fake_hass(), "entry")
        dist.wear_date, dist.mode = float("inf"), DistributionMode.SMART
        for e in dist.entities.values():
            e.hass = None
        for i in range(2):
            d = make_device()
            d.unload()
            d.connection, d.state, d.kwh, d.soc, d.soc_min, d.ramp = ConnectionType.ZENSDK, DeviceState.ACTIVE, 5.0, 60.0 + i, 10.0, [ramp, ramp]
            d.entities["meter_wait"].update_value(set_wait)
            d.update_properties({"properties": {"outputHomePower": 580}}, now[0])
            d.setpoint.update_value(580)
            dist.devices.append(d)
        # the age of this meter is known, as learned from the recorder: what it shows later than the calculated power, that covers one second
        dist.meter_age = wait + delay + (mean - 1) / 2 - d.wait[1]
        watts, commands, read_at, history, noise = [580.0, 580.0], [[], []], [1000.3, 1000.7], [], 0.0
        for step in range(1, int((60 + 10 * SWITCH_S) / STEP_S)):
            now[0] = t = 1000.0 + step * STEP_S
            off = int((t - 1060) // SWITCH_S) if t >= 1060 else -1
            noise = rng.gauss(0, 8) if step % 20 == 0 else noise
            for i, d in enumerate(dist.devices):
                while not d.device_queue.empty():
                    d.device_queue.get_nowait()
                    commands[i].append((t, d.power_setpoint))
                target = next((w for sent, w in reversed(commands[i]) if sent + wait <= t), watts[i])
                watts[i] += max(-rate * STEP_S, min(rate * STEP_S, target - watts[i]))
            history.append((BASE_W + (LOAD_W if off % 2 else 0) + noise - sum(watts), *watts))

            # the device reports 0.4 s old power, every 0.25 s while it moves and every 2 s at rest, as the loop reads it
            for i, d in enumerate(dist.devices):
                if t >= read_at[i]:
                    seen = history[max(0, len(history) - 1 - int(0.4 / STEP_S))][1 + i]
                    d.update_properties({"properties": {"outputHomePower": int(max(0, seen)), "gridInputPower": int(max(0, -seen))}}, t)
                    read_at[i] = t + (0.25 if abs(d.power_actual - d.power_setpoint) > d.DEADBAND_W else 2.0)
            if step % 20 == 0:
                end = max(1, len(history) - int(delay / STEP_S))
                second = [h[0] for h in history[max(0, end - max(1, int(mean / STEP_S))):end]]
                await dist._process_p1(p1 := int(sum(second) / len(second)), [0, p1, 0, 0], t)
                if off in (4, 6, 8) and (t - 1060) % SWITCH_S >= 3:
                    grid.append(abs(p1))
        return sum(grid) / len(grid)

    return asyncio.run(scenario())


def test_the_fleet_is_steered_on_less_than_the_measured_age(monkeypatch) -> None:
    # an age that is taken too old makes the setpoints hunt, so the control stays a margin under it and never under 0; the measured age itself stays as it is
    async def scenario() -> None:
        dist, d, asked = Distribution(fake_hass(), "entry"), make_device(), []
        d.unload()
        d.state = DeviceState.ACTIVE
        monkeypatch.setattr(d, "power_metered", lambda age: asked.append(age) or 0)
        dist.devices.append(d)
        for e in dist.entities.values():
            e.hass = None
        for age in (1.6, 0.1):
            dist.meter_age = age
            dist.update_telemetry(0)
            assert dist.meter_age == age
        assert asked == [pytest.approx(1.6 - METER_AGE_MARGIN_S), 0.0]

    asyncio.run(scenario())


# the limits lie between what this gives and what it gave before the calculated power ran ahead and the SF2400 AC started at its own rate, 29-12-2026
@pytest.mark.parametrize("case, limit", [((0.9, 3000.0, 0.0, 1.0, 1500.0, 1.35), 60), ((0.9, 1000.0, 0.3, 0.0, 1500.0, 1.35), 80), ((1.4, 240.0, 0.6, 1.0, 240.0, 1.4), 100)])
def test_a_load_that_goes_off_does_not_make_the_setpoints_hunt(case, limit: int, monkeypatch) -> None:
    result = hunt(monkeypatch, *case)
    assert result <= limit, f"{result:.0f} W on the meter against {limit} W"
