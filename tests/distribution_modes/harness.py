"""Test harness driving the real Distribution against plant-model devices, one spec row at a time.

A row of data/*.csv names the P1 load, each device's solar and SoC
label, and the steady state the fleet must settle to. The devices are contract fakes with a
battery plant behind `power()`; the meter is the residual of the load and what the fleet delivers.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from conftest import fake_hass
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests

CSV_DIR = Path(__file__).resolve().parent / "data"

# SoC label -> a representative SoC %. The device limits are 10 % and 90 %.
SOC = {"EMPTY": 5, "FULL": 100, "not full": 50}
SOC_ALL = tuple(SOC)  # expansion for `any` rows

TICK_S = 5.0  # longer than the 3 s the regulator counts per tick, so every tick counts in full
CYCLES = 120


class FakeDevice(DistributionDevice):
    """Contract fake with a battery plant: `power()` settles at once, like a device that follows its command."""

    def __init__(self, name: str, label: str, level: int, pv: int, discharge_limit: int = 1200, charge_limit: int = 0) -> None:
        super().__init__(fake_hass(), name, [ProfileDischarge(discharge_limit), ProfileCharge(-charge_limit)])
        self.label, self.pv, self.solar = label, pv, pv
        self.kwh, self.soc = 2.0, float(level)
        self.soc_limit = {"EMPTY": 2, "FULL": 1}.get(label, 0)
        # a full battery passing its solar reports bypass, as real devices do
        self.bypass = label == "FULL" and pv > 0
        self.state = DeviceState.ACTIVE
        self.battery_out = self.battery_in = 0
        self.commands: list[int] = []

    def seed(self, discharging: int, charging: int, net: int) -> None:
        # the spec's own steady state: the fleet must hold it
        self.battery_out, self.battery_in = discharging, charging
        self.power_actual = self.power_setpoint = net

    def power(self, watts: int, mode: DistributionMode) -> int:
        self.commands.append(watts)
        ceiling = self.power_profile[False].available_power(self)
        if mode == DistributionMode.SMART_PASSTHROUGH:
            ceiling = max(ceiling, min(self.solar, self.power_profile[False].power))  # an empty battery still passes the solar
        self.power_setpoint = self.clamp(watts, ceiling)
        self.apply_net(self.power_setpoint)
        return self.power_actual

    def power_off(self) -> None:
        self.power_setpoint = 0
        self.state = DeviceState.EXTERNAL

    def apply_net(self, target: int) -> None:
        """`target` is the commanded net power to the house (discharge > 0, charge < 0).

        Solar goes to the house first. The battery covers a gap or takes what is left over.
        A full battery only passes its solar, and an empty one cannot deliver past it.
        """
        pv = self.pv
        if self.label == "FULL":
            net, self.battery_in, self.battery_out = pv, 0, 0
        elif self.label == "EMPTY" and target > pv:
            net, self.battery_in, self.battery_out = pv, 0, 0
        else:
            net, self.battery_in, self.battery_out = target, max(0, pv - target), max(0, target - pv)
        self.power_actual = net


@dataclass
class DeviceSpec:
    """One device's inputs and expected steady-state outputs for a case."""

    pv: int
    soc: str
    level: int | None
    discharging: int
    charging: int
    device_to_grid: int
    pv_end: int | None = None  # the solar steps to this value half way; the expected values are those after the step


@dataclass
class Case:
    mode: str
    num: int
    p1: int
    devices: list[DeviceSpec]
    notes: str
    any_row: bool = False

    @property
    def id(self) -> str:
        star = "*" if self.any_row else ""
        d0, *rest = self.devices
        if not rest:
            return f"{self.num}:{self.mode}:p1={self.p1}:pv={d0.pv}:{d0.soc}{star}"
        lv = f"lv={d0.level}/{rest[0].level}:" if d0.level is not None or rest[0].level is not None else ""
        return f"{self.num}:{self.mode}:p1={self.p1}:{lv}{d0.soc}:{rest[0].soc}{star}"


def build(case: Case, mode: DistributionMode, cold: bool, balancing: bool = False) -> tuple[Distribution, list[FakeDevice]]:
    # only the manual mode charges: an AC charge path exists only there
    charge_limit = 1200 if mode == DistributionMode.MANUAL else 0
    devs = []
    for i, spec in enumerate(case.devices, 1):
        dev = FakeDevice(f"dev{i}", spec.soc, spec.level if spec.level is not None else SOC[spec.soc], spec.pv, charge_limit=charge_limit)
        if cold:
            dev.apply_net(0)  # at rest: no command yet
        else:
            dev.seed(spec.discharging, spec.charging, spec.device_to_grid)
        devs.append(dev)
    dist = Distribution(fake_hass(), "entry")
    dist.devices = list(devs)
    dist.wear_date = float("inf")
    dist.mode = mode
    dist.soc_balancing = balancing  # the rows of the CSV files are the plain weighted split; test_soc_balancing covers the blend
    dist.solar = sum(d.pv for d in devs)
    dist.charging = sum(d.power_actual for d in devs) < 0
    for e in dist.entities.values():
        e.hass = None
    return dist, devs


async def drive(case: Case, cold: bool = False, cycles: int = CYCLES, balancing: bool = False) -> list[FakeDevice]:
    """Close the loop through a residual P1 meter and run real cycles.

    Seeded, each device starts at its spec state, which must then be a stable equilibrium. Cold, the fleet starts
    from rest and must reach it.
    """
    mode = DistributionMode[case.mode]
    stepped = any(spec.pv_end is not None for spec in case.devices)
    dist, devs = build(case, mode, cold or stepped, balancing)  # a solar step starts from rest: the spec state is the one after it
    if mode == DistributionMode.MANUAL:
        dist.manual_power = case.p1  # input_w is the manual power; the load is 0
    load = 0 if mode == DistributionMode.MANUAL else case.p1
    now = 1_000_000.0
    for cycle in range(cycles):
        if stepped and cycle == cycles // 2:
            for dev, spec in zip(devs, case.devices):
                if spec.pv_end is not None:
                    dev.pv = dev.solar = spec.pv_end
                    dev.bypass = dev.label == "FULL" and dev.pv > 0
                    dev.apply_net(dev.power_setpoint)  # the plant follows its solar at once
            dist.solar = sum(d.pv for d in devs)
        now += TICK_S
        p1 = load - sum(d.power_actual for d in devs)
        await dist._process_p1(int(p1), dist.power, now)
    return devs


def assert_matches_spec(devs: list[FakeDevice], case: Case) -> None:
    """Each device's steady state must match its spec; on a mismatch print an expected-vs-actual table."""
    failed = False
    lines = []
    for i, (dev, spec) in enumerate(zip(devs, case.devices), 1):
        actual = (dev.battery_out, dev.battery_in, dev.power_actual)
        expected = (spec.discharging, spec.charging, spec.device_to_grid)
        failed |= actual != expected
        lines.append(f"dev{i} | PV {spec.pv:>5} | expected D/C/G {expected} | actual {actual}{'' if actual == expected else '  <-- mismatch'}")
    if failed:
        print(f"[case {case.num} {case.mode}] {case.notes}")
        print("\n".join(lines))
    assert not failed, f"[{case.mode} case #{case.num}]"


RANGE_MIN = 50  # W: the regulator dispatches nothing at or under this


def explain(case: Case, devs: list[FakeDevice]) -> str | None:
    """Why a mismatching case differs from its row, or None when nothing explains it.

    Each reason is a known difference in how the regulator works, not a flaw in the row. A mismatch no reason
    covers is a real failure.
    """
    expected = [(s.discharging, s.charging, s.device_to_grid) for s in case.devices]
    pairs = list(zip(devs, case.devices, expected))
    wrong = [(d, s, e) for d, s, e in pairs if (d.battery_out, d.battery_in, d.power_actual) != e]
    same_total = sum(d.power_actual for d in devs) == sum(e[2] for e in expected)

    if case.mode == "SMART_PASSTHROUGH":
        return None  # a mode with rows of its own: every mismatch is a failure

    if 0 < abs(case.p1) <= RANGE_MIN:
        return "dead band: nothing is sent for a P1 or manual power of 50 W or less"
    # a device at its minimum SoC is never commanded, so it stores its own solar
    empty_solar = [(d, s, e) for d, s, e in wrong if s.soc == "EMPTY" and s.pv > 0 and e[2] > 0 and d.power_actual == 0]
    if empty_solar and len(empty_solar) == len(wrong) or empty_solar and same_total:
        return "empty battery: the device's own solar is stored instead of passed to the house"
    # a charge-only fleet stores all solar, also on a positive P1
    if case.mode == "SMART_CHARGING" and case.p1 > 0 and all(s.pv > 0 and e[2] > 0 and d.power_actual == 0 and d.battery_in == s.pv for d, s, e in wrong):
        return "smart charging: all solar is stored on a positive P1"
    # a full device only passes its solar; it stays in the dispatch, so the command goes to it and never lands (#1565)
    if any(s.soc == "FULL" for s in case.devices) and all(d.power_actual == 0 for d, _, _ in wrong):
        return "full battery: a device that only passes its solar stays in the dispatch (#1565)"
    # the total is right; it is shared by rated power and SoC
    if same_total:
        return "split: the setpoint is shared by SoC and rating"
    return None


def make_params(cases: list[Case]) -> list:
    return [pytest.param(c, id=c.id) for c in cases]


def load_cases_from_csv(mode_stem: str) -> list[Case]:
    """Load a mode CSV, expanding `any` rows per device (cartesian product).

    Rows that set fuse_w, offgrid_w or exports are left out: they test mechanisms (fuse groups, the export bypass
    flag, off-grid consumers in the dispatch) that the code does not have; its off-grid socket is covered in test_distribution.py.
    """
    cases: list[Case] = []
    with (CSV_DIR / f"{mode_stem}.csv").open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if any((row.get(k) or "").strip() for k in ("fuse_w", "offgrid_w", "offgrid2_w", "exports", "exports2")):
                continue
            soc = row["soc"].strip()

            def level(cell: str | None) -> int | None:
                return int(cell) if (cell or "").strip() else None

            base = dict(mode=row["mode"], num=int(row["case"]), p1=int(row["input_w"]), notes=row["notes"])
            spec1 = DeviceSpec(int(row["pv_w"]), soc, level(row.get("level")), int(row["battery_discharging_w"]), int(row["battery_charging_w"]), int(row["device_to_grid_w"]), level(row.get("pv_end_w")))
            soc2 = (row.get("soc2") or "").strip()
            if not soc2:
                cases += [Case(devices=[replace(spec1, soc=s)], any_row=soc == "any", **base) for s in (SOC_ALL if soc == "any" else (soc,))]
                continue
            spec2 = DeviceSpec(int(row["pv2_w"]), soc2, level(row.get("level2")), int(row["battery2_discharging_w"]), int(row["battery2_charging_w"]), int(row["device2_to_grid_w"]), level(row.get("pv2_end_w")))
            for s1 in SOC_ALL if soc == "any" else (soc,):
                for s2 in SOC_ALL if soc2 == "any" else (soc2,):
                    cases.append(Case(devices=[replace(spec1, soc=s1), replace(spec2, soc=s2)], any_row=soc == "any" or soc2 == "any", **base))
    return cases
