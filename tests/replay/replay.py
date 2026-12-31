"""Replay a recorded series against the live Distribution and report what the meter would have done."""

# usage: python tests/replay/replay.py replay-0813.json [mode] ; mode is one of the DistributionModi keys, default smart

import asyncio
import bisect
import importlib.util
import json
import sys
import time
from collections import deque

# fabricates the homeassistant modules; under pytest the suite conftest already did it, and a second set of dummies clashes on metaclass
if "homeassistant" not in sys.modules:
    spec = importlib.util.spec_from_file_location("_conftest", "tests/conftest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["conftest"] = module

from conftest import fake_hass  # noqa: E402
from custom_components.zendure_ha.binary_sensor import HaBinarySensor  # noqa: E402
from custom_components.zendure_ha.const import DistributionMode, DistributionModi, Phase  # noqa: E402
from custom_components.zendure_ha.device import REPORT_WAIT_S, DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge  # noqa: E402
from custom_components.zendure_ha.distribution import Distribution  # noqa: E402
from custom_components.zendure_ha.number import HaNumber  # noqa: E402
from custom_components.zendure_ha.select import HaSelect  # noqa: E402
from custom_components.zendure_ha.sensor import HaSensor  # noqa: E402
from custom_components.zendure_ha.zendure.solarflow import LINE_AHEAD_S, LINE_KEEP_S, LINE_STEP_S, ZendureSolarFlow  # noqa: E402

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform outside HA

# measured 2026-09-21/22 on the fleet with EM unloaded, direct commands, the device polled at 15 Hz (scratchpad rhythm_campaign): the
# setpoint is in the device 1.8 s after the command (1.1 to 2.4 s per device, ZenSDK ~0.4 s quicker than hemsEP), the power then follows
# at ~200 W/s (150 to 210 on the 2400s, the 1600/800 not resolved); from 0 W the first power flows only 6 to 15 s after the command,
# already after 15 s idle; a stop lands after 2.3 s; commands are handled in order, one per ~1.3 s, a quicker follower is dropped
SETPOINT_S = 1.8  # command to setpoint in the device
RAMP_W_S = 200.0  # the power moves toward the applied setpoint at this slope
START_S = 8.4  # from standstill the first power flows this long after the command, median of five SolarFlows
STOP_S = 2.3  # a command to 0 W lands after this, in one step
PROCESS_S = 1.3  # one command per this; a command sent sooner after the previous one is dropped
LAG_ENABLED = True  # False reproduces the old optimistic bound, where a device followed its setpoint within one tick


class ReplayDevice(DistributionDevice):
    # the vendor contract, reduced to what a replay needs: remember the clamped command, follow it, drain the pack
    DEADBAND_W = 20  # as the SolarFlow

    def __init__(self, hass, spec: dict) -> None:
        super().__init__(hass, spec["key"], [ProfileDischarge(spec["power_discharge"]), ProfileCharge(spec["power_charge"])])
        self.kwh = spec["kwh"]
        self.soc_min = spec.get("soc_min", self.soc_min)
        self.soc_max = spec.get("soc_max", self.soc_max)
        self.power_phase = Phase(spec.get("phase", 0))
        self.setpoint_s = spec.get("setpoint_s", SETPOINT_S)  # command to setpoint in this device, when it was measured
        self.ramp_w_s = spec.get("ramp_w_s", RAMP_W_S)  # the slope of this device, when it was measured
        self.process_s = spec.get("process_s", PROCESS_S)  # one command per this in this device, when it was measured
        self.start_s = spec.get("start_s", START_S)  # from standstill to the first power in this device, when it was measured
        self.state = DeviceState.ACTIVE
        self.now = 0.0  # the replay clock, set by the loop; the state stamp carries it instead of the wall clock
        self.queue: list[tuple[float, int]] = []  # commands on their way into the device: (accepted at, target)
        self.applied = self.power_setpoint = self.power_actual = spec.get("power", 0)  # the setpoint the device works with; a device can start out running
        self.flow_at = 0.0  # from standstill: when the inverter is up and the power starts to move
        self.at = 0.0  # up to when the power has been followed
        self.last_accept = -1e18
        # what the control is given of this device: its real power, or with `believed` (wait s, rate W/s) the driver's own calculation from the setpoints sent
        self.believed = spec.get("believed")
        self.age = spec.get("age")  # s the meter value is old as the control knows it; None: the age the control measures itself
        self.wait, self.ramp, self.speed, self.start_at = ((self.believed or (0, 0))[0] - LINE_AHEAD_S,) * 2, [(self.believed or (0, 0))[1]] * 2, (0.0, 0.0, 0.0, 0.0), 0.0
        self._sent: deque[tuple[float, int]] = deque(maxlen=8)
        self._line: deque[tuple[float, float]] = deque([(-LINE_KEEP_S, float(self.applied))], maxlen=int(LINE_KEEP_S / LINE_STEP_S) + 8)
        self.meter_age = LINE_AHEAD_S
        self.power_since = -1e18

    def power(self, watts: int, mode: DistributionMode) -> int:
        watts = max(self.power_profile[1].power, min(self.power_profile[0].power, int(watts)))

        # bypass: a full pack cannot take more, an empty one passes through no more than the panels make
        level = (self.soc - self.soc_min) / (self.soc_max - self.soc_min) * 100 if self.soc_max > self.soc_min else 0.0
        if watts < 0 and level >= 99:
            watts = 0
        elif level <= 1:
            watts = min(self.solar, watts)

        # the driver's rule for a device that was just read: a change from DEADBAND_W goes out at once, a smaller one waits until the last command has been applied, REPORT_WAIT_S at most
        if abs(watts - self.power_setpoint) < self.DEADBAND_W and self.applied != self.power_setpoint and self.now - self.power_since < REPORT_WAIT_S:
            return self.power_actual

        # no command while both the measured power and the last setpoint sit within DEADBAND_W of the target; otherwise it
        # goes out (again), SENT until the power follows. The device takes one command per PROCESS_S, in order, with one waiting
        # place: a command that would wait longer than a period is dropped (measured 25 percent lost at 1 Hz, none at 2 s)
        if abs(self.power_actual - watts) < self.DEADBAND_W and abs(self.power_setpoint - watts) < self.DEADBAND_W:
            return self.power_actual
        if self.power_setpoint != watts:
            self.power_since = self.now
        self.power_setpoint = watts
        self._sent.append((self.now, watts))
        self.state = DeviceState.SENT
        self.state_since = self.now
        accept = max(self.now, self.last_accept + self.process_s)
        if accept - self.now < self.process_s or not self.process_s:
            self.queue.append((accept, watts))
            self.last_accept = accept
        return self.power_actual

    def power_off(self) -> None:
        self.power_setpoint = 0

    def power_metered(self, age: float = 0.0) -> int:
        # the driver's calculation at the moment the meter value is from: the replay's meter holds the fleet as it stood when it was last followed, a moment and not the second before it
        if not self.believed:
            return self.power_actual
        ZendureSolarFlow.line_to(self, self.now)
        self.meter_age = age if self.age is None else self.age
        at = self.at - self.meter_age
        return round(next((watts for t, watts in reversed(self._line) if t <= at), self._line[0][1]))

    toward = ZendureSolarFlow.toward
    moves_at = ZendureSolarFlow.moves_at

    def report(self, now: float) -> None:
        # as the driver on a reading: a device that has followed its setpoints in the calculation is what it reports
        ZendureSolarFlow.line_to(self, now)
        watts = self._line[-1][1]
        moves = [(self.moves_at(sent, target, watts), target) for sent, target in self._sent]
        due = [(at, target) for at, target in moves if at <= now]
        shown = next((w for at, w in reversed(self._line) if at <= now - self.meter_age), watts)
        if not due or due[-1][0] + self.meter_age <= now and abs(due[-1][1] - shown) < 1 and abs(due[-1][1] - watts) < 1:
            self._sent = deque((s for s, (at, _) in zip(self._sent, moves) if at > now), maxlen=self._sent.maxlen)
            # the report is the power of now, which on the line lies LINE_AHEAD_S back; from there it is calculated again
            while self._line and self._line[-1][0] > now - LINE_AHEAD_S:
                self._line.pop()
            self._line.append((now - LINE_AHEAD_S, float(self.power_actual)))

    def follow(self, until: float, floor: float) -> None:
        # the power up to `until`: a stop lands at once, otherwise it moves toward the setpoint at its slope once the inverter runs, from where it was left and no further back than `floor`
        since = max(self.at, self.flow_at, floor)
        if self.applied == 0:
            self.power_actual = 0
        elif until > since:
            move = self.ramp_w_s * (until - since)
            delta = self.applied - self.power_actual
            self.power_actual = self.applied if abs(delta) <= move else self.power_actual + (move if delta > 0 else -move)
        self.at = until


async def replay(data: dict, mode: DistributionMode) -> dict:
    hass = fake_hass()
    dist = Distribution(hass, "replay")
    dist.wear_date = float("inf")
    dist.mode = mode
    dist.p1_device = "replay"
    dist.devices = [ReplayDevice(hass, spec) for spec in data["devices"]]
    for entity in dist.entities.values():
        if entity:
            entity.hass = None

    # the soc has to start where the recording starts, otherwise the ranking is wrong from the first tick
    keys = [spec["key"] for spec in data["devices"]]
    for device, key in zip(dist.devices, keys):
        device.soc = data["soc"][key][0]

    times, p1s, pvs = data["t"], data["p1"], data["pv"]
    age, meter = data.get("meter_age", 0.0), []  # s the meter value is old when the control gets it, and the meter as it really was at every tick
    segments, import_wh, export_wh, switches, previous = [], 0.0, 0.0, 0, set()
    recorded_wh = 0.0  # the meter as it actually ran that day, over the same steps: what the other control achieved
    ticks = []  # wall time of every _process_p1 call in ms: the control's own cost per meter reading, without HA's state writes and MQTT
    limit = dist.phase_limit_w
    over_s, recorded_over_s, phase_peak = 0.0, 0.0, 0.0  # seconds a phase sat over its limit, ours and the recording's, and our worst phase
    for i in range(len(times) - 1):
        step = min(times[i + 1] - times[i], 60.0)

        # what the house drew net of its own PV, from the recording; the fleet part is replaced by ours
        measured = sum(data["power"][key][i] for key in keys)
        house = p1s[i] + pvs[i] + measured
        fleet = sum(d.power_actual for d in dist.devices)
        grid = house - pvs[i] - fleet
        for device, key in zip(dist.devices, keys):
            device.now = times[i]
            device.solar = data["solar"][key][i]  # the panels on the device itself, what a bypass can pass through
            device.bypass = not device.kwh  # no pack means the panels always run straight through; an empty pack still charges

        # the meter per phase, the same way: the recorded fleet part out, ours in; a device without a known phase counts a third on each
        if "l1" in data:
            for phase in (1, 2, 3):
                swap = sum((data["power"][key][i] - device.power_actual) * (1.0 if device.power_phase == phase else 1 / 3 if device.power_phase == Phase.all else 0.0) for device, key in zip(dist.devices, keys))
                dist.power[phase] = data[f"l{phase}"][i] + swap
            over_s += step if max(dist.power[1:]) > limit else 0.0
            recorded_over_s += step if max(data[f"l{phase}"][i] for phase in (1, 2, 3)) > limit else 0.0
            phase_peak = max(phase_peak, max(dist.power[1:]))

        # follow the mode the recording was in; manual needs its recorded setpoint, without it that stretch is mirrored and skipped
        recorded = data.get("mode", [None] * len(times))[i]
        manual = data.get("manual")
        replayable = recorded != "off" and (recorded != "manual" or manual is not None)
        if recorded:
            dist.mode = next((k for k, v in DistributionModi.items() if v == recorded), dist.mode)
        if manual is not None:
            dist.manual_power = manual[i]

        # the control gets the meter of `age` s ago, between two ticks in proportion; the sums below keep the meter as it really was
        meter.append(grid)
        at = times[i] - age
        j = max(bisect.bisect_right(times, at, 0, i + 1) - 1, 0)
        k = min(j + 1, i)
        metered = meter[j] + (meter[k] - meter[j]) * max(at - times[j], 0.0) / (times[k] - times[j] or 1.0) if age else grid

        dist.solar = pvs[i]  # the panels as the stabilizer sees them live
        started = time.perf_counter()
        await dist._process_p1(int(metered), dist.power, times[i])
        ticks.append((time.perf_counter() - started) * 1000)

        # a real device answers after its measured dead time and then slews; LAG_ENABLED False is the old optimistic bound
        now = times[i]
        for device, key in zip(dist.devices, keys):
            if not replayable:
                device.power_actual = data["power"][key][i]
                continue
            if not LAG_ENABLED:
                device.power_actual = device.power_setpoint
                continue
            if not device.kwh:  # no pack: the panels run straight through, the recording is what it delivered
                device.power_actual = data["power"][key][i]
                continue
            # the device applies its commands in order: a stop after STOP_S, a setpoint after its own time; from standstill the inverter first has to start
            # it moves to each setpoint from the moment that one landed, inside the tick, and no further back than this tick
            while device.queue and now >= (landed := device.queue[0][0] + (STOP_S if device.queue[0][1] == 0 else device.setpoint_s)):
                device.follow(landed, now - step)
                accepted, target = device.queue.pop(0)
                if device.applied == 0 and target != 0:
                    device.flow_at = accepted + device.start_s
                device.applied = target
            device.follow(now, now - step)
            if device.believed:
                device.report(now)
            # the state follows the report like the driver: ACTIVE once the power is within 40 W of the setpoint
            if device.state == DeviceState.SENT and abs(device.power_actual - device.power_setpoint) <= 40:
                device.state = DeviceState.ACTIVE
            if device.kwh:
                device.soc = max(0.0, min(100.0, device.soc - device.power_actual * step / 36000.0 / device.kwh))
                level = (device.soc - device.soc_min) / (device.soc_max - device.soc_min) * 100 if device.soc_max > device.soc_min else 0.0
                device.soc_limit = 2 if level <= 1 else 1 if level >= 99 else 0  # the pack's own verdict, as the real device reports it

        if not replayable:
            continue
        segments.append((abs(grid), step))
        import_wh += max(0, grid) * step / 3600
        export_wh += max(0, -grid) * step / 3600
        recorded_wh += abs(p1s[i]) * step / 3600
        active = {d.device_id for d in dist.devices if d.power_setpoint}
        switches += len(active ^ previous)
        previous = active

    total = sum(step for _, step in segments)
    segments.sort()
    ticks.sort()

    def percentile(share: float) -> float:
        seen = 0.0
        for value, step in segments:
            seen += step
            if seen >= total * share:
                return value
        return segments[-1][0]

    within = lambda watts: sum(step for value, step in segments if value <= watts) / total * 100
    return {
        "mode": mode,
        "hours": total / 3600,
        "import_wh": import_wh,
        "export_wh": export_wh,
        "total_wh": import_wh + export_wh,
        "recorded_wh": recorded_wh,
        "median": percentile(0.5),
        "p90": percentile(0.9),
        "p99": percentile(0.99),
        "within": {watts: within(watts) for watts in (100, 250, 500)},
        "switches": switches,
        "tick_ms": {"median": ticks[len(ticks) // 2], "p99": ticks[int(len(ticks) * 0.99)], "max": ticks[-1]},
        "soc": {device.device_id: device.soc for device in dist.devices},
        "over_s": over_s,
        "recorded_over_s": recorded_over_s,
        "phase_peak": phase_peak,
    }


async def main() -> None:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    mode = next((k for k, v in DistributionModi.items() if v == (sys.argv[2] if len(sys.argv) > 2 else "smart")), DistributionMode.SMART)
    result = await replay(data, mode)

    print(f"{sys.argv[1]}  mode {DistributionModi[result['mode']]}  {result['hours']:.1f} h  {len(result['soc'])} devices")
    print(f"  import {result['import_wh']:8.0f} Wh   export {result['export_wh']:8.0f} Wh   totaal {result['total_wh']:8.0f} Wh   opgenomen {result['recorded_wh']:8.0f} Wh")
    print(f"  mediaan {result['median']:6.0f} W   p90 {result['p90']:6.0f} W   p99 {result['p99']:6.0f} W")
    print(f"  binnen 100 W {result['within'][100]:5.1f}%   250 W {result['within'][250]:5.1f}%   500 W {result['within'][500]:5.1f}%")
    print(f"  schakelingen {result['switches']}")
    print(f"  tick mediaan {result['tick_ms']['median']:.3f} ms   p99 {result['tick_ms']['p99']:.3f} ms   max {result['tick_ms']['max']:.2f} ms")
    if "l1" in data:
        print(f"  fase boven de grens {result['over_s']:.0f} s (opgenomen {result['recorded_over_s']:.0f} s)   hoogste fase {result['phase_peak']:.0f} W")
    for key, soc in result["soc"].items():
        print(f"    {key:<24} soc {data['soc'][key][0]:5.1f} -> {soc:5.1f}")


if __name__ == "__main__":
    asyncio.run(main())
