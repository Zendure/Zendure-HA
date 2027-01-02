"""Distribution: fleet manager."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_loaded_integration
from homeassistant.util import dt as dt_util

from .button import HaButton
from .config import ConfigField
from .const import DOMAIN, PANEL_TITLE, DistributionMode, DistributionModi, Phase, PhaseModi, watt_factor
from .device import DeviceState, DistributionDevice
from .entity import EntityDevice, snakecase
from .log import EVENT
from .number import HaNumber
from .select import HaSelect
from .sensor import HaSensor
from .switch import HaSwitch


_LOGGER = logging.getLogger(__name__)

RANGE_MIN = 50  # minimal watts
PAIR_S = 0.03  # s in which consumed and produced of one meter message both arrive
MIN_DISCHARGE = 7.5  # % of a device's rated discharge power: the least it runs at, under it the efficiency drops
LAST_DISCHARGE = 80  # W: the least the only discharging device runs at, whatever its rating; below it the fixed loss of its inverter costs more than the grid (Jan, 2027-01-02)
MIN_CHARGE = 8  # % of its rated charge power, the same for charging
GOOD_LOAD, LOW_LOAD, ADD_LOAD = 0.15, 0.075, 0.40  # load as a share of the maximum: good enough from, clearly too low under, and together above it one more may start (Jan, 2027-01-02)
GOOD_S, LOW_S, START_S = 60, 40, 20  # s a device may go on just under GOOD_LOAD and from LOW_LOAD down, and s the load is above ADD_LOAD before one more starts
SOC_BALANCE = 2  # power of the SoC in a discharging device's share: above 1 the fullest delivers more than its part and the packs grow towards each other
WEAR_DAYS = 7
WEAR_BIAS = 0.6  # wear weight in the order score
PHASE_DAYS = 10  # how far back the detection reads the recorder; raw states live about this long
PHASE_JUMP_W = 50  # an entity update that moves this much is a jump, everything smaller stays in the database
PHASE_STEP_W = 150  # a device event this big is worth matching
PHASE_MERGE_S = 15.0  # device jumps this close together are one event: the ramp of one command
PHASE_BEFORE_S, PHASE_AFTER_S, PHASE_MARGIN_S = 2.0, 10.0, 5.0  # the window around an event, and how long before it the rest must already be quiet
PHASE_LAG_MAX_S = 60.0  # the most a meter's report may trail its step; a meter that reports rarer is not looked for further back
PHASE_MIN_EVENTS, PHASE_SURE_EVENTS = 5, 10  # clean events needed for a verdict, and for applying it
PHASE_SURE, PHASE_OTHER = 0.9, 0.3  # the ratio a device must show on its own phase, and the most the other two may show
PHASE_MARGIN_W = 230  # 1 A at 230 V: a phase at its limit is landed this far under it
REPLAY_HOURS = 24  # the window the export button pulls from the recorder
METER_AGES = np.arange(26) / 10  # s the meter value can be old when it arrives, against the calculated power that runs 1 s ahead; it ran up to 2.45 s (27-12-2026)
METER_AGE_AHEAD_S = 1.0  # s of that which is the calculated power running ahead (LINE_AHEAD_S), not the meter
METER_AGE_START_S = 1.6  # s the meter value is taken to be old until it is learned: the middle of what it runs through
METER_AGE_MARGIN_S = 0.3  # s under the measured age that is steered on: 0.5 s too old makes the setpoints hunt, too young costs next to nothing (30-12-2026)
METER_AGE_MOVE_S = 15  # s after a new setpoint in which the age is measured: the device moves and the meter follows
METER_AGE_KEEP = 0.99  # share of the counted jumps kept per measured meter value
METER_DAYS = 3  # days the line of the meter is averaged over
METER_BIN_S = 300  # s per measured age in a day
METER_MIN_BINS = 20  # ages a day needs to count
METER_SHIFT = 0.85  # the meter shifts when the line leaves less than this share of the deviation of a fixed age; a fixed one left over 0.92 of it in made up days, with a restless house and a meter that reports every 10 s
METER_HOLD = 100  # W per s the learned place on the line counts until the batteries move
METER_PHASES = np.arange(25) / 25  # places on the line
METER_LINES = [x.ravel() for x in np.meshgrid(np.arange(10, 61) / 100, np.arange(9, 17) / 10, METER_PHASES, indexing="ij")]  # per candidate line the s it climbs per hour, the s it falls back and its place at the end of the day


def move_to_subentry(registry: dr.DeviceRegistry, dev: dr.DeviceEntry, entry_id: str, subentry_id: str) -> bool:
    # HA >= 2026.8: a device has one entry and one subentry, and one outside its subentry moves there in one call; False on an older core, which keeps its own path
    if not hasattr(dev, "config_subentry_id"):
        return False
    if dev.config_subentry_id != subentry_id:
        registry.async_update_device(dev.id, new_config_entry_id=entry_id, new_config_subentry_id=subentry_id)
    return True

@dataclass
class DistributionProfile:
    """Per-direction settings and device order for the fleet regulator."""

    reverse_ws: int = 3000  # watt-seconds of opposite demand before the fleet reverses to this direction
    last_change: float = 0.0  # timestamp of the last reversal to this direction
    order: list[DistributionDevice] = field(default_factory=list)
    phases: list[list[DistributionDevice]] = field(default_factory=lambda: [[], [], [], []])


class Distribution(EntityDevice):
    """Per-meter fleet manager (active when self.devices is non-empty)."""

    CONFIG = [
        ConfigField("id", {"text": {}}, cast=str, is_key=True, readonly=True),
        ConfigField("max_kw", {"number": {"min": 0, "step": 0.1, "unit_of_measurement": "kW"}}, cast=float),
        ConfigField("phases", {"select": {"options": [{"value": "3", "label": "3"}, {"value": "1", "label": "1"}]}}, cast=int, required=False),
        ConfigField("max_output", {"number": {"min": 0, "step": 100, "unit_of_measurement": "W"}}, cast=int, required=False),
        ConfigField("p1_device", {"device": {}}, cast=str, required=False),
        # how the grid total is read: derived from the meter, or the user's own entities
        ConfigField("p1_source", {"select": {"options": [{"value": "auto", "label": "auto"}, {"value": "total", "label": "total"}, {"value": "pair", "label": "consumed + produced"}]}}, cast=str, required=False, expert=True, section_key="expert"),
        ConfigField("p1_total", {"entity": {"domain": "sensor", "device_class": "power"}}, cast=str, required=False, expert=True, section_key="expert", visible_when={"p1_source": "total"}),
        *(ConfigField(k, {"entity": {"domain": "sensor", "device_class": "power"}}, cast=str, required=False, expert=True, section_key="expert", visible_when={"p1_source": "pair"}) for k in ("p1_consumed", "p1_produced")),
        *(ConfigField(k, {"entity": {}}, readonly=True) for k in ("mode", "manual_power", "setpoint_correction", "soc", "available_kwh", "capacity_kwh", "charge_power", "discharge_power", "charge_power_aggr", "discharge_power_aggr", "grid_import", "grid_export", "grid_l1", "grid_l2", "grid_l3")),
    ]

    def __init__(self, hass: HomeAssistant, entry_id: str, subentry_id: str | None = None) -> None:
        # display name only, ids stay on PANEL_TITLE; the version of the integration replaces the one 1.x left on the device
        dev = dr.async_get(hass).async_get_or_create(config_entry_id=entry_id, config_subentry_id=subentry_id, identifiers={(DOMAIN, PANEL_TITLE)}, name="Distribution", sw_version=str(async_get_loaded_integration(hass, DOMAIN).version))

        # the device migrated from 1.x is still a member of the main entry; take it out so it only belongs to its subentry
        if subentry_id and not move_to_subentry(dr.async_get(hass), dev, entry_id, subentry_id) and None in dev.config_entries_subentries.get(entry_id, set()):
            dr.async_get(hass).async_update_device(dev.id, remove_config_entry_id=entry_id, remove_config_subentry_id=None)
        EntityDevice.__init__(self, hass, PANEL_TITLE, subentry_id=subentry_id)
        self.p1_device: str = ""
        self.p1_source: str = "auto"  # auto derives the total from the meter, total and pair take the user's own entities
        self.p1_total = self.p1_consumed = self.p1_produced = ""
        self.on_save: Callable | None = None  # set by the coordinator: persists the store
        self.p1_entities: list[list[tuple[str, float]]] = [[], [], [], []]  # set by the coordinator: its p1_entities, indexed on Phase, as (entity_id, signed watt factor)
        self.solar = 0  # W the solar panels make now, set by the coordinator
        self.solar_panels: list[tuple[str, str]] = []  # set by the coordinator: per solar panel its power entity and derate entity
        self.allow_export = True  # entity value: off means the batteries never deliver to the grid, only solar is exported
        self.max_kw: float = 17.0
        self.phases: int = 3  # the phases of the grid connection: 1 puts the whole connection on L1
        self.max_output: int = 0  # W the fleet may deliver to the house in total; 0 = no cap, 800 for Germany
        self.phase_limit_w = 17000 / 3

        # entity values: the declaration is the initial state, the entity writes it from here on
        self.mode = DistributionMode.OFF
        self.manual_power = 0.0
        self.setpoint_correction = 0.0

        self.devices: list[DistributionDevice] = []
        self.profile = [DistributionProfile(), DistributionProfile()]
        self.charging = False
        self.reverse_delta = 0.0  # 0 = no reversal running, otherwise watt-seconds left until the flip
        self.p1_time = 0.0
        self.p1_latest: tuple[int, list[float], float] = (0, [0, 0, 0, 0], 0.0)  # the newest meter reading: total, per phase, time
        self.p1_waiting = False  # the other half of a consumed/produced pair is on its way
        self.meter_age = METER_AGE_START_S  # s the meter value is old when it arrives, learned from the recorder
        self.meter_demand = np.zeros(len(METER_AGES))  # the house demand at the last measured meter value, per candidate age
        self.meter_jumps = np.zeros(len(METER_PHASES))  # how much that demand jumped, per place on the line
        self.meter_line: tuple[float, float, float] | None = None  # s it climbs per hour, s it falls back and the lowest age; None: the meter does not shift
        self.meter_since = 0.0  # when the line was learned
        self.meter_fits: deque[tuple] = deque(maxlen=METER_DAYS)  # what each of the last days gave
        self.wear_date = 0.0
        self.order_date = 0.0
        self.setpoint_avg = 0.0
        self.elapsed = 1.0  # s since the previous meter value, 3 at most
        self.low_used = 0.0  # the part that is used of the time a device may run at a low load, it stops at 1
        self.stopped: set[DistributionDevice] = set()  # asked for nothing and still ramping down: they do not count as running
        self.high_s = 0.0  # s the running devices together are above ADD_LOAD
        # indexed by Phase: 0 the three-phase devices, 1 to 3 the phases
        self.power: list[float] = [0, 0, 0, 0]  # what the meter shows per phase
        self.sp: list[int] = [0, 0, 0, 0]  # per phase the sum of the setpoints of its devices, index 0 the three-phase ones
        self.actual: list[int] = [0, 0, 0, 0]  # per phase what its devices deliver now, index 0 the three-phase ones
        self.available: list[int] = [0, 0, 0, 0]  # per phase what its devices can still deliver, 0 for an empty one
        self.phase_limited = [False, False, False, False]  # per phase whether the phase guard holds it out of the regular distribution
        self.setpoint: int = 0
        self.capacity = 0.0

    def entity_create(self) -> None:
        HaSelect(self, "mode", DistributionModi, on_changed=self.update_mode, restore=True)
        HaNumber(self, "manual_power", uom="W", minimum=-10000, maximum=10000, restore=True)
        HaNumber(self, "setpoint_correction", uom="W", minimum=-1000, maximum=1000, restore=True)
        HaSwitch(self, "allow_export", restore=True, default=True)

        # Battery fleet aggregate (sum / capacity-weighted over all units)
        HaSensor(self, "soc", uom="%", device_class="battery", state_class="measurement", precision=1)
        HaSensor(self, "capacity_kwh", uom="kWh", device_class="energy_storage", state_class="measurement", precision=1)
        HaSensor(self, "available_kwh", uom="kWh", device_class="energy_storage", state_class="measurement", precision=2)
        HaSensor(self, "charge_power", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "discharge_power", uom="W", device_class="power", state_class="measurement", aggr=True)

        # System totals from the live P1 telemetry
        HaSensor(self, "house_load", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "house_solar", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "surplus", uom="W", device_class="power", state_class="measurement")  # export plus what the fleet charges now
        HaSensor(self, "grid_import", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "grid_export", uom="W", device_class="power", state_class="measurement", aggr=True)
        # what the P1 meter shows per phase as the distribution computes it, any brand: + import, - export
        for phase in (1, 2, 3):
            HaSensor(self, f"grid_l{phase}", uom="W", device_class="power", state_class="measurement")

        # the last day of P1 and fleet telemetry as a replay file, for tests/replay/replay.py
        HaButton(self, "export_replay", press=self.export_replay)
        HaButton(self, "detect_phases", press=self.detect_phases)  # every device's phase from its power jumps in the recorder

    async def export_replay(self, _entity: Any = None, hours: float = REPLAY_HOURS) -> str | None:
        """Pull the P1 total and every device's power, solar and soc from the recorder into the zendure_ha folder of the configuration, in the replay JSON shape."""
        if not self.p1_entities[Phase.all]:
            persistent_notification.async_create(self.hass, "No P1 meter configured, nothing to export", PANEL_TITLE, f"{DOMAIN}_replay")
            return None
        end = dt_util.utcnow()
        start = end - timedelta(hours=hours)
        # every series from the recorder on the P1 clock; without P1 readings there is nothing to export
        if not (pulled := await self.replay_pull(start, end)):
            persistent_notification.async_create(self.hass, f"No P1 readings in the last {hours:.0f} h, nothing to export", PANEL_TITLE, f"{DOMAIN}_replay")
            return None
        return await self.replay_write(start, end, hours, *pulled)

    async def series(self, entity_id: str, start, end) -> list[tuple[float, float]]:
        # numeric (timestamp, value) pairs in the window, seeded with the last value before it
        states = await get_instance(self.hass).async_add_executor_job(history.state_changes_during_period, self.hass, start, end, entity_id, True)
        out = []
        for s in states.get(entity_id, []):
            try:
                out.append((s.last_updated.timestamp(), float(s.state)))
            except (TypeError, ValueError):
                continue
        return out

    async def replay_pull(self, start, end) -> tuple | None:
        # the P1 total, the solar panels and every device's power, solar and soc, forward-filled onto the P1 timeline
        def fill(points: list[tuple[float, float]], timeline: list[float]) -> list[float]:
            # forward-fill a sparse series onto the master timeline; before the first point it is 0
            out, i, last = [], 0, 0.0
            for t in timeline:
                while i < len(points) and points[i][0] <= t:
                    last = points[i][1]
                    i += 1
                out.append(last)
            return out

        # the P1 readings are the master clock; a consumed/produced pair is summed with its signs
        p1_series = [(await self.series(eid, start, end), factor) for eid, factor in self.p1_entities[Phase.all]]
        timeline = sorted({t for points, _ in p1_series for t, _ in points if t >= start.timestamp()})
        if not timeline:
            return None
        p1 = [0.0] * len(timeline)
        for points, factor in p1_series:
            for i, v in enumerate(fill(points, timeline)):
                p1[i] += v * factor

        # the solar panels summed on the same clock, in watts; live this is self.solar, the stabilizer's solar input
        pv = [0.0] * len(timeline)
        for eid in {power_entity for power_entity, _ in self.solar_panels if power_entity}:
            factor = watt_factor(self.hass.states.get(eid))
            for i, v in enumerate(fill(await self.series(eid, start, end), timeline)):
                pv[i] += v * factor

        meta, power, solar, soc = [], {}, {}, {}
        for d in self.devices:
            ids = {key: getattr(d.entities.get(key), "entity_id", None) for key in ("home_output", "home_input", "solar", "soc")}
            if not (ids["home_output"] and ids["home_input"] and ids["soc"]):
                continue
            key = snakecase(d.name)
            meta.append(
                {
                    "key": key,
                    "name": d.name,
                    "model": getattr(d, "model", ""),
                    "kwh": round(d.kwh, 2),
                    "power_discharge": d.power_profile[0].power,
                    "power_charge": d.power_profile[1].power,
                    "soc_min": d.soc_min,
                    "soc_max": d.soc_max,
                }
            )
            # the device contract is one signed value: positive discharges, negative charges
            out = fill(await self.series(ids["home_output"], start, end), timeline)
            inp = fill(await self.series(ids["home_input"], start, end), timeline)
            power[key] = [round(a - b) for a, b in zip(out, inp)]
            solar[key] = [round(v) for v in fill(await self.series(ids["solar"], start, end), timeline)] if ids["solar"] else [0] * len(timeline)
            soc[key] = fill(await self.series(ids["soc"], start, end), timeline)
        return timeline, p1, pv, meta, power, solar, soc

    async def replay_write(self, start, end, hours: float, timeline: list[float], p1: list[float], pv: list[float], meta: list, power: dict, solar: dict, soc: dict) -> str:
        payload = {
            "meta": {
                "source": f"{DOMAIN}-recorder",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "samples": len(timeline),
                "p1_entity": ",".join(e for e, _ in self.p1_entities[Phase.all]),
                "pv_entity": ",".join(power_entity for power_entity, _ in self.solar_panels if power_entity),
            },
            "devices": meta,
            "t": [round(t, 3) for t in timeline],
            "p1": [round(v) for v in p1],
            "pv": [round(v) for v in pv],
            "power": power,
            "solar": solar,
            "soc": soc,
        }
        # the replay JSON outside www, so it is never served without login; the notification says where it is
        name = f"{DOMAIN}_replay_{dt_util.now():%Y%m%d_%H%M}.json"
        folder = Path(self.hass.config.path(DOMAIN))
        await self.hass.async_add_executor_job(lambda: (folder.mkdir(exist_ok=True), (folder / name).write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")))
        message = f"Replay data written to {folder / name}: {len(timeline)} samples over {hours:.0f} h, {len(meta)} devices. Fetch it with the File editor or Samba."
        persistent_notification.async_create(self.hass, message, PANEL_TITLE, f"{DOMAIN}_replay")
        _LOGGER.info("Replay export: %s", message)
        return name

    async def update_mode(self, entity: HaSelect, _operation: Any) -> None:
        mode = DistributionMode(entity.value)
        EVENT.info("Mode set by the user: %s", mode.name)

        if mode != DistributionMode.OFF and (len(self.devices) == 0 or all(d.state in (DeviceState.OFFLINE, DeviceState.NOGRID, DeviceState.CONTROLLER) for d in self.devices)):
            _LOGGER.warning("No devices online, not possible to start the operation")
            persistent_notification.async_create(self.hass, "No devices online, not possible to start the operation", PANEL_TITLE, PANEL_TITLE)
            self.power_off()  # the select already shows the new mode: back to off
            return

        if mode != DistributionMode.OFF and not self.p1_device and self.p1_source == "auto":
            _LOGGER.warning("No P1 meter configured, the distribution never runs without it")
            persistent_notification.async_create(self.hass, "No P1 meter configured, the distribution never runs without it", PANEL_TITLE, PANEL_TITLE)
            self.power_off()  # the select already shows the new mode: back to off
            return

        if mode == DistributionMode.OFF:
            for d in self.devices:
                d.power_off()

        # persist the settings right away: a crash or container stop must not lose the mode
        if self.on_save is not None:
            await self.on_save()

    def power_off(self) -> None:
        # the fleet off: the mode to off and every battery back to its own behaviour
        self.entities["mode"].update_value(DistributionMode.OFF)
        for d in self.devices:
            d.power_off()

    def on_invalidate(self) -> None:
        self.order_date = 0
        self.capacity = sum(0 if d.state <= DeviceState.OFFLINE else d.kwh * (d.soc_max - d.soc_min) / 100 for d in self.devices)
        self.entities["capacity_kwh"].update_value(self.capacity)

        # in off no device with a battery keeps a setpoint, such as the plain-inverter one update_order gave before its packs reported
        if self.mode == DistributionMode.OFF:
            for d in self.devices:
                if d.kwh and d.power_setpoint:
                    d.power(0, self.mode)

    async def _process_p1(self, p1: int, power: list[float], now: float) -> None:
        # consumed and produced report one after the other: one calculation, on the newest of both
        self.p1_latest = p1, power, now or time.time()
        if len(self.p1_entities[Phase.all]) > 1:
            if self.p1_waiting:
                return
            self.p1_waiting = True
            await asyncio.sleep(PAIR_S)
            self.p1_waiting = False
        p1, power, now = self.p1_latest
        self.power = power  # what the meter shows per phase, slot 0 is the three-phase slot and stays 0

        # once a day: the 7-day wear/RTE figures, and every device's phase from its jumps in the recorder
        if now >= self.wear_date:
            self.wear_date = now + 86400
            self.hass.async_create_task(self.update_wear())
            self.hass.async_create_task(self.detect_phases())
            self.hass.async_create_task(self.learn_meter())

        # a meter that shifts: with the right place on the line the house demand stays flat while a device moves; in between the line is followed
        if self.meter_line:
            ages = self.meter_ages(now)
            fleet = [d for d in self.devices if d.state > DeviceState.EXTERNAL]
            if fleet and now - max(d.power_since for d in fleet) < METER_AGE_MOVE_S:
                demand = p1 + np.array([sum(d.power_metered(age) for d in fleet) for age in METER_AGES])
                jump = np.abs(demand - self.meter_demand)
                self.meter_demand = demand
                self.meter_jumps = self.meter_jumps * METER_AGE_KEEP + jump[np.clip(np.rint(ages * 10).astype(int), 0, len(METER_AGES) - 1)]
            self.meter_age = float(ages[self.meter_jumps.argmin()])
        power_actual = self.update_telemetry(p1)

        # rebuild the order every 10 minutes, and right away when a device joins or drops out
        if now >= self.order_date:
            self.order_date = now - now % 600 + 600
            self.update_order()

        # off: the sensors are updated, the fleet is not steered; the tick length feeds every rate below
        if self.mode == DistributionMode.OFF:
            return
        if self.mode == DistributionMode.INDIVIDUAL:
            self.update_individual()
            return
        elapsed = self.elapsed = min(3.0, now - self.p1_time) if self.p1_time else 1.0
        self.p1_time = now

        # the demand is what the meter shows plus what the fleet delivers; the setpoint follows from mode, stabilizer and direction
        self.setpoint = self.update_setpoint(self.mode, p1 + power_actual + int(self.setpoint_correction), self.solar, now, elapsed)
        self.setpoint_avg += (abs(self.setpoint) - self.setpoint_avg) * elapsed / 900  # ~15-min EMA of the demand
        self.update_power(self.setpoint < 0, self.setpoint, elapsed)

        # a battery the fleet left without a setpoint hears the mode as well: one that regulates itself picks its setting from it, one at rest is a no-op for its dead band
        for d in self.devices:
            if d.kwh and not d.power_setpoint and (d.state in (DeviceState.EXTERNAL, DeviceState.CONTROLLER) or abs(d.power_actual) < 10):
                d.power(0, self.mode)

    def update_telemetry(self, p1: int) -> int:
        """What the fleet does now: the sum, the setpoint per phase in self.sp, the live sensors; returns power_actual."""
        power_actual = 0
        kwh = 0.0
        self.sp = [0, 0, 0, 0]
        self.actual = [0, 0, 0, 0]  # per phase what its devices deliver now, + output, - input
        self.available = [0, 0, 0, 0]
        for d in self.devices:
            # the content counts the batteries the capacity counts, also one that is not under our control
            if d.state > DeviceState.OFFLINE:
                kwh += d.kwh * (d.soc - d.soc_min) / 100
            if d.state <= DeviceState.EXTERNAL:
                continue  # not ours: it sits in the meter reading like any other load
            # a passing device counts the DC solar that passes through as house baseline; the off-grid socket sits in the grid side only with smartMode 0, so only then it is added back with its sign (negative is a feed-in)
            power = d.power_metered(max(0.0, self.meter_age - METER_AGE_MARGIN_S))
            power_actual += power - (min(power, d.solar) if d.passing else 0) + (0 if d.smart_mode else d.grid_off_power)
            self.sp[d.power_phase or Phase.all] += d.power_setpoint  # Phase.all is 0, so a device without a known phase lands on the three-phase slot as well
            self.actual[d.power_phase or Phase.all] += power
            self.available[d.power_phase or Phase.all] += d.power_profile[False].available_power(d)

        # live display sensors from current telemetry (every P1 tick, regardless of mode)
        entities = self.entities
        entities["grid_import"].update_value(max(0, p1))
        entities["grid_export"].update_value(max(0, -p1))
        for phase in (1, 2, 3):
            entities[f"grid_l{phase}"].update_value(int(self.power[phase]))
        entities["discharge_power"].update_value(max(0, power_actual))
        entities["charge_power"].update_value(max(0, -power_actual))
        entities["house_load"].update_value(max(0, p1 + self.solar + power_actual))  # consumption = grid import + solar + fleet delivery
        entities["house_solar"].update_value(self.solar)
        entities["surplus"].update_value(-(p1 + power_actual))  # + export, + fleet charging
        # without a battery that reports the content is unknown, not empty
        entities["available_kwh"].update_value(kwh if self.capacity else None)
        entities["soc"].update_value(kwh / self.capacity * 100 if self.capacity else None)
        return power_actual

    def update_setpoint(self, mode: DistributionMode, setpoint: int, solar: int, now: float, elapsed: float) -> int:
        """The fleet setpoint: manual is the knob, the other modes clamp, every mode is capped; idle and a pending reversal hold the fleet at 0."""
        if mode == DistributionMode.MANUAL:
            setpoint = int(self.manual_power)
        elif mode in (DistributionMode.SMART_DISCHARGING, DistributionMode.SMART_PASSTHROUGH):
            setpoint = max(setpoint, 0)
        elif mode == DistributionMode.SMART_CHARGING:
            setpoint = min(setpoint, 0)
        elif mode == DistributionMode.STORE_SOLAR:
            setpoint = min(setpoint, 0) if solar > 0 else 0

        # the regulatory cap on what the fleet delivers to the house (Germany: 800 W); the app limit per device is not enough with several devices
        if self.max_output > 0:
            setpoint = min(setpoint, self.max_output)

        # idle holds the fleet at 0; a reversal holds it at 0 while the watt-seconds of opposite demand count down, a flip back to charging within minutes costs up to five times as much
        charging = setpoint < 0
        if abs(setpoint) <= RANGE_MIN:
            return 0
        if charging == self.charging:
            self.reverse_delta = 0.0
            return setpoint
        if self.reverse_delta <= 0:
            factor = 1 if not charging else max(1, 5 - int((now - self.profile[charging].last_change) / 60))
            self.reverse_delta = factor * self.profile[charging].reverse_ws
        else:
            self.reverse_delta -= abs(setpoint) * elapsed
            # counted down: flip the direction
            if self.reverse_delta <= 0:
                self.charging = charging
                self.profile[charging].last_change = now
        return 0

    def update_power(self, charging: bool, setpoint: int, elapsed: float) -> None:
        # the rule: nothing over its limit, nothing held, and the demand fits under 17 kW with 1 A margin per phase; the phase guard below is the exception
        if max(self.power) <= self.phase_limit_w and True not in self.phase_limited and sum(self.power) + sum(self.sp) - setpoint <= self.phases * (self.phase_limit_w - PHASE_MARGIN_W):
            self.distribute_power(setpoint, self.profile[charging].order)
            return

        # phase guard, first pass: per phase the room under its limit, 1 A under it, the house on a phase being the meter plus our setpoint there;
        # a phase over the limit is limited until it reads 2 A under, in the band its devices keep what they do, the free phases share the rest
        room = [0, 0, 0, 0]
        total = 0  # room of the free phases together
        sp_all = self.sp[Phase.all]
        for phase in range(1, self.phases + 1):
            room[phase] = self.phase_guard(phase)
            if self.power[phase] > self.phase_limit_w:
                setpoint -= min(-room[phase], self.available[phase])  # what its own devices keep taking or have to deliver, 1 A under the limit
                if room[phase] < 0:  # at 0 they are not enough: the three-phase devices give way, a third of theirs lands here (all of it on one phase)
                    sp_all = max(sp_all, self.sp[Phase.all] - self.phases * room[phase])
            elif self.phase_limited[phase]:
                setpoint -= self.sp[phase]  # in the band: its devices keep what they do
            else:
                room[phase] = max(0, room[phase])
                total += room[phase]

        # the three-phase devices: what is needed as far as they can, limited while they help, released with the last limited phase
        if sp_all != self.sp[Phase.all]:
            sp_all = min(sp_all, self.available[Phase.all])
            self.phase_limited[Phase.all] = True
            self.distribute_power(sp_all, self.profile[sp_all < 0].phases[Phase.all])
            setpoint -= sp_all
        elif self.phase_limited[Phase.all]:
            self.phase_limited[Phase.all] = True in self.phase_limited[1:]
            if self.phase_limited[Phase.all]:
                setpoint -= self.sp[Phase.all]

        # phase guard, second pass: write per phase over the ranked order filtered on it
        for phase in range(1, self.phases + 1):
            devices = self.profile[charging].phases[phase]
            if self.phase_limited[phase]:
                if self.power[phase] > self.phase_limit_w:
                    self.distribute_power(min(-room[phase], self.available[phase]), devices)  # over: 1 A under the limit by its own devices, as far as they can
                continue
            self.distribute_power(int(setpoint * room[phase] / max(total, -setpoint, 1)), devices)  # its share of the rest pro rata on room, never past it

    def phase_guard(self, phase: int) -> int:
        """A phase's room 1 A under its limit, the house on it being the meter plus what our devices deliver now; limited from over the limit until it reads 2 A under."""
        if self.power[phase] < self.phase_limit_w - 2 * PHASE_MARGIN_W:
            self.phase_limited[phase] = False
        if self.power[phase] > self.phase_limit_w:
            self.phase_limited[phase] = True
        # the house is the meter plus what our devices do now, a command still ramping is not in the meter yet
        return int(self.phase_limit_w - PHASE_MARGIN_W - self.power[phase] - self.actual[phase])

    def update_individual(self) -> None:
        """Every battery its own setpoint; a limited phase is landed by the phase guard with all its batteries instead."""
        for phase in range(1, self.phases + 1):
            room = self.phase_guard(phase)
            if self.power[phase] > self.phase_limit_w:
                target = min(-room, self.available[phase])
                order = self.profile[target < 0].phases[phase]
                self.distribute_power(target, order)  # 1 A under the limit by its own batteries, as far as they can
                for d in self.devices:
                    if d.power_phase == phase and d not in order:
                        d.power(0, self.mode)  # a battery that cannot help in this direction stops, so it adds nothing
            # a free phase whose batteries together would charge past the room is held by the guard at the room
            elif not self.phase_limited[phase] and sum(d.individual or 0 for d in self.devices if d.power_phase == phase) < -room:
                self.phase_limited[phase] = True
                self.distribute_power(-room, self.profile[True].phases[phase])

        # the batteries of a free phase, and those without a known phase, their own setpoint on every P1 tick
        alone = sum((d.individual or 0) > 0 for d in self.devices) == 1
        for d in self.devices:
            if d.individual is not None and not (d.power_phase and self.phase_limited[d.power_phase]):
                # a delivery under the device's own minimum is dropped, or under LAST_DISCHARGE when it is the only one: its panels fill the pack instead
                d.power(0 if 0 < d.individual < (LAST_DISCHARGE if alone else self.floor(d, False)) else d.individual, self.mode)

    def floor(self, d: DistributionDevice, charging: bool) -> int:
        # the least a device runs at this way: its own percentage of its rating, never under RANGE_MIN
        return int(max(RANGE_MIN, abs(d.power_profile[charging].power) * (MIN_CHARGE if charging else MIN_DISCHARGE) // 100))

    def least(self, d: DistributionDevice, charging: bool) -> int:
        # the demand a device starts at and stops under when it runs alone
        return self.floor(d, True) if charging else LAST_DISCHARGE

    @staticmethod
    def next_up(need: float, order: list, run: list, room: dict, weight: dict, rating: dict) -> Any:
        # who may join those that run: the first in the order once their load is above ADD_LOAD, if each then has GOOD_LOAD or they cannot carry the demand
        total = sum(room[x] for x in run)
        if run and need <= ADD_LOAD * total:
            return None
        for d in order:
            # one that is full or empty is passed over
            if d in run or room[d] <= 0:
                continue
            both = sum(weight[x] for x in (*run, d))
            if not run or need >= total or all(need * weight[x] >= GOOD_LOAD * rating[x] * both for x in (*run, d)):
                return d
        return None

    def distribute_power(self, setpoint: int, order: list[DistributionDevice]) -> None:
        """The setpoint over the devices that already run this way, weighted by rated power and the room in the pack; then one may stop on a low load and one more may start on a high load."""
        charging = setpoint < 0
        sign = -1 if charging else 1
        need = demand = abs(setpoint)

        # the emptiest goes first when charging and the fullest first when discharging
        order = sorted(order, key=lambda d: -sign * d.soc)

        # who runs this way, the last in the order first; whoever delivers runs, also without a setpoint of ours, as after a restart
        running: list[DistributionDevice] = []
        room: dict[DistributionDevice, int] = {}
        weights: dict[DistributionDevice, int] = {}
        for d in reversed(order):
            # what it proves to manage, before any share is worked out: the others take the rest at once
            d.update_limit(d.power_setpoint)
            room[d] = abs(d.power_profile[charging].available_power(d))
            weights[d] = abs(d.power_profile[charging].power) * ((100 - int(d.soc)) if charging else int(d.soc) ** SOC_BALANCE)
            if d.power_actual * sign > 0 and d not in self.stopped:
                running.append(d)
            elif d.power_actual:
                d.power(0, self.mode)
            else:
                self.stopped.discard(d)

        # each its share, capped at its rating and at what the rest cannot carry
        rated, weight = sum(room[d] for d in running), sum(weights[d] for d in running)
        demand = min(rated, demand)
        for i, d in enumerate(running):
            share = int(demand * weights[d] / weight) if weight else 0
            weight -= weights[d]
            rated -= room[d]
            share = min(max(share, demand - rated), demand, room[d])
            if i == 0 and self.stops(d, share, charging, len(running) == 1) and (len(running) == 1 or need <= rated):
                share = 0
                self.low_used = 0.0
            d.power(sign * share, self.mode)
            if not share:
                self.stopped.add(d)
            # a change too small to send goes to the next device; the solar a device passes is no part of the demand
            done = sign * (max(0, d.power_setpoint - d.solar) if d.passing else d.power_setpoint)
            demand = max(0, demand - (done if abs(done - share) < d.DEADBAND_W else share))

        self.start_next(need, charging, order, running, room, weights)

    def stops(self, d: DistributionDevice, share: int, charging: bool, alone: bool) -> bool:
        """The further a device is under GOOD_LOAD, or alone under the least it runs at, the sooner its time is up."""
        load = share / (abs(d.power_profile[charging].power) or 1)
        if share >= self.least(d, charging) if alone else load >= GOOD_LOAD:
            self.low_used = 0.0
        else:
            part = min(1.0, max(0.0, (load - LOW_LOAD) / (GOOD_LOAD - LOW_LOAD)))
            self.low_used += self.elapsed / (LOW_S + (GOOD_S - LOW_S) * part)
        return self.low_used >= 1

    def start_next(self, need: int, charging: bool, order: list[DistributionDevice], running: list[DistributionDevice], room: dict[DistributionDevice, int], weights: dict[DistributionDevice, int]) -> None:
        """One more starts when the load of those that run stays above ADD_LOAD, the higher the sooner and from 100 % at once, and each then has GOOD_LOAD."""
        sign = -1 if charging else 1
        # one that is starting counts as running
        group = [d for d in order if (d in running or d.power_setpoint * sign > 0) and d not in self.stopped]
        for d in group:
            # a start can get lost on its way: again until it runs
            if not d.power_actual:
                d.power(sign * min(self.floor(d, charging), need), self.mode)

        def start(d: DistributionDevice) -> None:
            d.power(sign * min(self.floor(d, charging), need), self.mode)
            self.stopped.discard(d)
            group.append(d)
            self.high_s = 0.0

        rating = {d: abs(d.power_profile[charging].power) for d in order}
        load = lambda: min(1.0, need / (sum(room[d] for d in group) or need or 1))
        self.high_s = self.high_s + self.elapsed if load() > ADD_LOAD else 0.0
        while (d := self.next_up(need, order, group, room, weights, rating)) is not None and need >= self.least(d, charging) and self.high_s >= START_S * (1 - load()) / (1 - ADD_LOAD):
            start(d)

    def update_order(self) -> None:
        """Every 10 minutes: rank the devices per direction; frozen in between."""
        active = [d.wear for d in self.devices if d.kwh and d.state > DeviceState.OFFLINE]  # only the packs that can run: an offline one or one without a pack would pull the mean down
        wear_mean = sum(active) / len(active) if active else 0.0
        demand = max(RANGE_MIN, self.setpoint_avg)
        # a device without a battery works as a plain inverter: without this power command it delivers nothing
        for d in self.devices:
            if not d.kwh and d.state > DeviceState.OFFLINE:
                d.power(d.power_profile[False].power, self.mode)
        for charging in (False, True):
            scores: dict[DistributionDevice, float] = {}
            for d in self.devices:
                # the device's own verdict overrules the percentage
                if d.soc_limit == (1 if charging else 2):
                    continue
                if d.state <= DeviceState.EXTERNAL or not d.kwh or (d.soc >= d.soc_max if charging else d.soc <= d.soc_min):
                    continue
                soc = int(d.soc / 10) * 10  # quantized: the ranking only moves on a real SoC difference
                span = d.soc_max - d.soc_min
                head = ((d.soc_max - soc) if charging else (soc - d.soc_min)) / span if span else 0.0
                profile = d.power_profile[charging]
                if not profile.power:  # nothing to give in this direction: the app limit or the model says 0
                    continue
                # fit favors devices whose working band matches the expected demand (small at night, big at high load)
                fit = min(1.0, demand / profile.band_low, profile.band_high / demand)
                scores[d] = head * head * fit / (1.0 + WEAR_BIAS * (d.wear / wear_mean if wear_mean else 0.0))
            order = sorted(scores, key=scores.get, reverse=True)
            # on an equal band the current head stays in front: a swap costs a stop and a cold start for a fit or wear difference
            if (head_now := self.profile[charging].order[0] if self.profile[charging].order else None) in scores and int(head_now.soc / 10) == int(order[0].soc / 10):
                order.remove(head_now)
                order.insert(0, head_now)
            self.profile[charging].order = order
            self.profile[charging].phases = [[d for d in order if (d.power_phase or Phase.all) == phase] for phase in (0, 1, 2, 3)]
        # a battery outside the order of the fleet's direction stops; in individual every battery follows its own setpoint instead
        for d in self.devices:
            if d.power_setpoint and d.kwh and d not in self.profile[self.charging].order and self.mode != DistributionMode.INDIVIDUAL:
                d.power(0, self.mode)

    def read_jumps(self, entity_ids: list[str]) -> dict[str, list[tuple[float, float]]]:
        # per entity the moments it jumped more than PHASE_JUMP_W against its previous value, as (time, delta); runs on the recorder's thread
        from homeassistant.components.recorder.db_schema import States, StatesMeta
        from homeassistant.components.recorder.util import session_scope
        from sqlalchemy import Float, cast, func, select

        value = cast(States.state, Float)
        previous = func.lag(value).over(partition_by=States.metadata_id, order_by=States.last_updated_ts)
        rows = (
            select(StatesMeta.entity_id, States.last_updated_ts, value.label("v"), previous.label("prev"))
            .join(StatesMeta, StatesMeta.metadata_id == States.metadata_id)
            .where(StatesMeta.entity_id.in_(entity_ids), States.last_updated_ts > time.time() - PHASE_DAYS * 86400, States.state.not_in(("unknown", "unavailable")))
            .subquery()
        )
        query = select(rows.c.entity_id, rows.c.last_updated_ts, rows.c.v - rows.c.prev).where(func.abs(rows.c.v - rows.c.prev) > PHASE_JUMP_W).order_by(rows.c.last_updated_ts)
        jumps: dict[str, list[tuple[float, float]]] = {eid: [] for eid in entity_ids}
        with session_scope(hass=self.hass, read_only=True) as session:
            for eid, ts, delta in session.execute(query):
                jumps[eid].append((ts, delta))
        return jumps

    async def detect_phases(self, _entity: Any = None) -> None:
        """Button on the distribution, and once a day: every battery's phase from its power jumps in the recorder; the matching runs on the recorder's thread, the result is applied here."""
        # one phase: every battery is on L1, nothing to match
        if self.phases == 1:
            verdicts, last = dict.fromkeys(self.devices, Phase.l1), dict.fromkeys(self.devices, (PHASE_SURE_EVENTS,))
        else:
            # batteries by their output (+) and input (-)
            sources = {d: ([(d.entities["home_output"].entity_id, 1), (d.entities["home_input"].entity_id, -1)], d.power_phase) for d in self.devices if d.entities.get("home_output") and d.entities.get("home_input")}
            verdicts, last = await get_instance(self.hass).async_add_executor_job(self.match_phases, sources)

        # only a sure phase that differs from the set one is applied, and only a change gives a notification
        lines = []
        for d, phase in verdicts.items():
            if last[d][0] >= PHASE_SURE_EVENTS and d.power_phase != phase:
                lines.append(f"{d.name}: {phase.name}, changed from {PhaseModi[d.power_phase]}")
                d.entities["power_phase"].update_value(phase)
                # the hook a chosen phase fires: the battery regroups the fleet
                await d.update_phase()
        if lines:
            persistent_notification.async_create(self.hass, "\n".join(lines), f"{PANEL_TITLE} phases", f"{DOMAIN}_phases")
            if self.on_save is not None:
                await self.on_save()

    def match_phases(self, sources: dict) -> tuple[dict, dict]:
        # sources: per device its power entities with their sign and its set phase.
        # every device's power jumps matched to the phase that jumps with them, in rounds: a device with a known phase is subtracted, every device found joins the known. Runs on the recorder's thread.
        roof = [eid for eid, _ in self.solar_panels if eid]
        meter = [eid for phase in (Phase.l1, Phase.l2, Phase.l3) for eid, _ in self.p1_entities[phase]]
        ids = meter + roof + [eid for ents, _ in sources.values() for eid, _ in ents]
        jumps = self.read_jumps(ids)
        roof_jumps = sorted(j for eid in roof for j in jumps[eid])

        # per device its jumps as one signed series (output up is +, input up is -), merged into events along the ramp of one command
        moves, events, lag = {}, {}, {}
        for d, (ents, _) in sources.items():
            moves[d] = sorted((t, sign * v) for eid, sign in ents for t, v in jumps[eid])
            # how late its meter reports: the shortest gap between two of its updates, so a step is looked for that much earlier
            lag[d] = min(PHASE_LAG_MAX_S, min((b - a for (a, _), (b, _) in zip(moves[d], moves[d][1:]) if b > a), default=0.0))
            events[d] = []
            for t, v in moves[d]:
                if events[d] and t - events[d][-1][1] <= PHASE_MERGE_S:
                    events[d][-1][1], events[d][-1][2] = t, events[d][-1][2] + v
                else:
                    events[d].append([t, t, v])

        # rounds: a device with a set phase is known from the start and is still judged itself; an unknown device with a sure ratio joins the known
        known = {d: phase for d, (_, phase) in sources.items() if phase is not None}
        verdicts: dict = {}
        last: dict = {}
        while True:
            new = {}
            for d in sources:
                if d in verdicts:
                    continue
                # a clean event: neither the roof nor an unknown device moved in its window; a known device that moved gives its jump back to its own phase
                blockers = [roof_jumps] + [moves[o] for o in sources if o is not d and o not in known]
                others = [(moves[o], phase) for o, phase in known.items() if o is not d]
                clean = []
                for t0, t1, dv in events[d]:
                    lo, hi = t0 - PHASE_BEFORE_S - lag[d], t1 + PHASE_AFTER_S
                    if abs(dv) < PHASE_STEP_W or any(lo - PHASE_MARGIN_S <= t <= hi for rows in blockers for t, _ in rows):
                        continue
                    dp = [0.0] + [sum(factor * v for eid, factor in self.p1_entities[phase] for t, v in jumps[eid] if lo <= t <= hi) for phase in (Phase.l1, Phase.l2, Phase.l3)]
                    for rows, phase in others:
                        dp[phase] += sum(v for t, v in rows if lo - PHASE_MARGIN_S <= t <= hi)
                    clean.append((dv, dp))
                # the phase that follows the device one to one: a ratio near -1 there and near 0 on the other two
                total = sum(dv * dv for dv, _ in clean) or 1.0  # no clean events: ratios of 0, no verdict
                ratio = [sum(dv * dp[n] for dv, dp in clean) / total for n in range(4)]
                last[d] = (len(clean), ratio)
                best, second = sorted((Phase.l1, Phase.l2, Phase.l3), key=lambda p: ratio[p])[:2]
                if len(clean) >= PHASE_MIN_EVENTS and ratio[best] <= -PHASE_SURE and ratio[second] >= -PHASE_OTHER:
                    new[d] = best
            if not new:
                break
            verdicts.update(new)
            known.update({d: phase for d, phase in new.items() if d not in known})

        return verdicts, last

    def meter_ages(self, now: float) -> np.ndarray:
        # the age now for every place on the line
        slope, drop, low = self.meter_line
        return low + np.mod(slope * (now - self.meter_since) / 3600 + METER_PHASES * drop, drop)

    async def learn_meter(self) -> None:
        """Once a day the last day, after a start the last METER_DAYS: whether the meter shifts, and the line or the fixed age."""
        now, began = dt_util.now(), time.time()
        for back in range(1 if self.meter_fits else METER_DAYS, 0, -1):
            start, end = now - timedelta(days=back), now - timedelta(days=back - 1)
            meter = [(await self.series(eid, start, end), factor) for eid, factor in self.p1_entities[Phase.all]]
            sent = {d: await self.series(d.setpoint.entity_id, start, end) for d in self.devices}
            if fit := await self.hass.async_add_executor_job(self.fit_meter, meter, sent, start.timestamp(), end.timestamp()):
                self.meter_fits.append(fit)
        if not self.meter_fits:
            EVENT.info("Not enough battery movement to learn the delay of the meter")
            return

        # the mean of the days decides: the line, or one fixed age
        slope, drop, low, off_line, fixed, off_fixed, _ = np.mean(self.meter_fits, axis=0)
        self.meter_line = (slope, drop, low) if off_line < METER_SHIFT * off_fixed else None
        if self.meter_line:
            self.meter_since = now.timestamp()
            self.meter_jumps = np.abs(self.meter_ages(self.meter_since) - self.meter_fits[-1][-1]) * METER_HOLD
            age = self.meter_ages(self.meter_since)[self.meter_jumps.argmin()] - METER_AGE_AHEAD_S
            EVENT.info("The meter shifts: %.2f s per hour, falls back %.2f s, now %.2f s old, learned from %d days in %.1f s", slope, drop, age, len(self.meter_fits), time.time() - began)
        else:
            self.meter_age = float(fixed)
            EVENT.info("The meter value is %.2f s old on arrival, learned from %d days in %.1f s", fixed - METER_AGE_AHEAD_S, len(self.meter_fits), time.time() - began)

    def fit_meter(self, meter: list, sent: dict, start: float, end: float) -> tuple | None:
        # one day from the recorder, on an executor thread: the power of the batteries and the meter values
        grid = np.arange(start - 60, end, 0.1)
        total = np.cumsum(sum((d.power_history(points, grid) for d, points in sent.items()), np.zeros(len(grid))))
        times = np.unique([t for points, _ in meter for t, _ in points if t >= start])
        times = times[np.diff(times, prepend=0) > PAIR_S]
        if len(times) < METER_MIN_BINS:
            return None

        # a meter reports on its own fixed interval, the time seen most between two values; the recorder leaves out a value that stayed the same, so those moments are filled in
        gaps = np.diff(times)
        interval = max(1, np.bincount(np.rint(gaps * 10).astype(int)).argmax()) / 10
        number = np.concatenate([[0], np.cumsum(np.maximum(1, np.rint(gaps / interval)))])
        times = np.interp(np.arange(number[-1] + 1), number, times)
        p1 = sum(factor * np.array([w for _, w in points])[np.maximum(0, np.searchsorted([t for t, _ in points], times + PAIR_S, "right") - 1)] for points, factor in meter if points)

        # the house demand per age, only where a battery moved in the 5 s before the interval or in it
        ends = np.clip(np.searchsorted(grid, times[:, None] - METER_AGES), 11, len(grid)) - 1
        jumps = np.minimum(np.abs(np.diff(p1[:, None] + (total[ends] - total[ends - 10]) / 10, axis=0)), 300)
        back = range(0, 50 + int(interval * 10), 5)
        seen = np.clip(np.searchsorted(grid, times[1:]), back[-1] + 1, len(grid) - 1)
        moved = np.ptp([total[seen - i] - total[seen - i - 1] for i in back], axis=0) > 50
        bins, index, count = np.unique(times[1:][moved] // METER_BIN_S, return_inverse=True, return_counts=True)
        if (count >= 5).sum() < METER_MIN_BINS:
            return None

        # one age per bin, that counts for as much as the other ages are worse
        cost = np.stack([np.bincount(index, jump) for jump in jumps[moved].T], axis=1)[count >= 5]
        ages, weight = METER_AGES[cost.argmin(axis=1)], cost.mean(axis=1) - cost.min(axis=1)
        hours = ((bins[count >= 5] + 0.5) * METER_BIN_S - end) / 3600

        # the line that climbs and falls back against one fixed age, by their standard deviation
        slope, drop, phase = METER_LINES
        line = np.mod(slope[:, None] * hours + (phase * drop)[:, None], drop[:, None])
        low, fixed = np.median(ages - line, axis=1), np.median(ages)
        spread = lambda off: np.sqrt(np.minimum(np.abs(off), 0.6) ** 2 @ weight / weight.sum())
        off = spread(ages - line - low[:, None])
        best = off.argmin()
        return slope[best], drop[best], low[best], off[best], fixed, spread(ages - fixed), low[best] + phase[best] * drop[best]

    async def update_wear(self) -> None:
        """Daily: 7-day pack throughput per device -> wear (cycles/week) + RTE sensor."""
        start = dt_util.now() - timedelta(days=WEAR_DAYS)
        for d in self.devices:
            sensors = {key: d.entities[key].entity_id for key in ("battery_input_aggr", "battery_output_aggr", "soc")}
            stats = await get_instance(self.hass).async_add_executor_job(statistics_during_period, self.hass, start, None, set(sensors.values()), "hour", None, {"mean", "change"})

            # the hourly growth of the kWh counters, summed over the window; a device that stops reporting or a counter that starts again adds nothing
            kwh_in = sum(max(0, row["change"] or 0) for row in stats.get(sensors["battery_input_aggr"], []))
            kwh_out = sum(max(0, row["change"] or 0) for row in stats.get(sensors["battery_output_aggr"], []))
            d.wear = (kwh_in + kwh_out) / (2 * d.kwh) if d.kwh else 0.0  # equivalent full cycles per week

            # RTE = out / in, corrected for the SoC shift between the first and the last hour of the window
            if kwh_in > 0 and (soc := stats.get(sensors["soc"], [])):
                soc_shift = ((soc[-1]["mean"] or 0) - (soc[0]["mean"] or 0)) / 100 * d.kwh
                d.entity_update("rte", max(0.0, min(100.0, (kwh_out + soc_shift) / kwh_in * 100)))
