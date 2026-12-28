"""Coordinator: the driver and the distribution from the config entry, the devices from its subentries, the P1 meter and the store."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from functools import partial
from types import MappingProxyType
from typing import Any

from homeassistant.components import bluetooth, persistent_notification, zeroconf
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import Event, HomeAssistant, callback as ha_callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_entity_registry_updated_event, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .config import Config
from .log import EVENT
from .const import DOMAIN, PANEL_TITLE, Phase, watt_factor
from .device import DistributionDevice
from .distribution import Distribution, move_to_subentry
from .entity import EntityDevice, device_by_identifier, snakecase, unique_name
from .zendure.driver import ZendureDriver

_LOGGER = logging.getLogger(__name__)

# per integration how its grid total is read: ("enum", power fragment, direction fragment, the state that means export),
# or a list of (unique_id fragment, sign) for the total and the phases, the first that fits counts and 0 leaves a total out; absent means the default produced/consumed rules
P1_PROFILES: dict[str, Any] = {
    "solaredge": ("enum", "grid_power", "grid_flow_direction", "export"),
    "enphase_envoy": [("balanced_net_consumption", 0), ("net_consumption", 1)],
    "sma": [("metering_power_absorbed", 1), ("metering_power_supplied", -1), ("feed", -1), ("draw", 1)],
    "dsmr": [("current_electricity_usage", 1), ("current_electricity_delivery", -1), ("_positive", 1), ("_negative", -1)],
    "tibber": [("rt_powerproduction", -1), ("rt_power", 1)],
    "youless": [("extra_usage", 0), ("_usage", 1)],
    "anker_solix": [("grid_power_signed", 1)],
}
# each a way a meter names L1, L2 and L3 in its unique_id
PHASE_FRAGS = [[f % n for n in numbers] for f in ("phase_%s", "phase%s", "_l%s", "fase_%s", "power%s", "grid_%s_power", "_%s_act_power") for numbers in ("123", "abc", ("one", "two", "three"))]
# P1 entities in W or kW that are no reading of the grid: the capacity tariff, the meter's statistics and thresholds, a battery group
NOT_METER = ("demand", "peak", "average", "min_power", "max_power", "threshold", "battery", "solar", "inverter")
# name fragments that give a P1 entity its direction: export (DSMR says returned) and import (DSMR says delivered)
PRODUCED = ("produc", "returned")
CONSUMED = ("consum", "delivered", "verbruik")


def phase_of(key: str, frags: list) -> Phase:
    # the phase a P1 key points at; Phase.all is a grid total
    return next((Phase(t.index(f) + 1) for t in frags for f in t if f in key), Phase.all)


class Coordinator:
    # The one coordinator: driver + distribution from the entry data, devices from the subentries.

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self.devices: list[EntityDevice] = []

        # the distribution lives in its own subentry so its device and entities sit on their own card; created once for entries that predate it
        if (sub := next((s for s in entry.subentries.values() if s.subentry_type == "distribution"), None)) is None:
            sub = ConfigSubentry(data=MappingProxyType({}), subentry_type="distribution", title="Distribution", unique_id="distribution")
            hass.config_entries.async_add_subentry(entry, sub)
        self.distribution = Distribution(hass, self.entry_id, sub.subentry_id)
        self.distribution.id = "distribution"  # the key its settings section in the entry data and the payload address it by
        self.distribution.on_save = self._store_save
        self.config = Config(store=Store(hass, version=1, key=f"{DOMAIN}.devices", atomic_writes=True))  # the Store: the restorable entity states and power_phase per device
        self.zendure = ZendureDriver(hass, self.entry_id, self.devices, self.distribution)
        self.zendure.on_discovered = partial(self.discovered, kind=self.zendure.id)
        self.zendure.on_save = self._driver_save  # the Zendure driver stores the switch to the broker that holds its port
        self._browser: AsyncServiceBrowser | None = None  # mDNS for the driver's service types
        self._unsubs: list = []  # registrations for the life of the coordinator: the store timer and the discovery callbacks
        self._p1_unsubs: list = []  # the P1 meter's registrations; they go when another meter is chosen
        self._track_unsubs: list = []  # the solar panels' registrations; they go when the panels are tracked again
        self.p1_entities: list[list[tuple[str, float]]] = [[], [], [], []]  # indexed on Phase: the meter entities of the total (0) and each phase, one net or a consumed/produced pair, as (entity_id, signed watt factor)
        self.p1_direction = ("", "")  # the direction enum entity and its export state, for a meter that reports the total as a magnitude (SolarEdge)
        self._p1_missing = ""  # the total part that could not be read, so its warning comes once per outage
        self._settings: dict[str, Any] = {}  # the entry data as last applied, to tell a settings change from a subentry change

    async def async_setup(self) -> None:
        # the fleet device, then the vendor devices from the entry's subentries
        self.devices.clear()
        self.devices.append(self.distribution)
        self.apply_settings()
        await self.config.load()
        self.distribution.device_load(self.config.section("devices", self.distribution.device_id))
        self.sync_devices()
        self.sync_subentries()
        self.entry.async_on_unload(self.entry.add_update_listener(self._entry_updated))
        await self.zendure.connect()
        await self._listen()

        # periodic dump: without it the kWh counters only reach the Store when a user happens to move a knob
        self._unsubs.append(async_track_time_interval(self.hass, self.timer_elapsed, timedelta(minutes=15)))
        if self.distribution.p1_device or self.distribution.p1_source != "auto":  # every power entity on the P1 device feeds total/L1/L2/L3 by unique_id; the user's own entities need no device
            self._track_p1(self.distribution.p1_device)
        self._track_solar()

    def apply_settings(self) -> None:
        # the entry data holds one section per object under its key, "distribution" and "zendure"; each value goes on through its field's cast
        settings = Config()
        settings.payload = {k: dict(v) for k, v in self.entry.data.items() if isinstance(v, dict)}
        settings.deserialize(self.distribution, Distribution.CONFIG)
        settings.deserialize(self.zendure, ZendureDriver.CONFIG)
        self.distribution.phase_limit_w = self.distribution.max_kw * 1000 / self.distribution.phases
        self._settings = settings.payload

    async def _entry_updated(self, _hass: HomeAssistant, entry: ConfigEntry) -> None:
        # HA's own dialogs and our discovery both land here: new subentries become devices, changed settings reconnect the driver
        self.sync_devices()
        self.sync_subentries()
        if {k: dict(v) for k, v in entry.data.items() if isinstance(v, dict)} != self._settings:
            self.apply_settings()
            await self.zendure.connect()
            if self.distribution.p1_device or self.distribution.p1_source != "auto":
                self._track_p1(self.distribution.p1_device)
            self._track_solar()

    def sync_devices(self) -> None:
        # the vendor devices mirror the entry's subentries: build what is new, drop what is gone. A subentry's data is the driver's business.
        built = {d.subentry_id: d for d in self.devices if d.subentry_id}
        for sid, sub in self.entry.subentries.items():
            if sid in built or sub.subentry_type != self.zendure.id:
                continue
            # a device that cannot be built is skipped: one bad subentry must not keep the rest from starting
            try:
                device = self.zendure.init_device(sid, self.stable_name(sub), dict(sub.data))
            except Exception:
                _LOGGER.exception("%s: %s not built", self.zendure.manufacturer, sub.title)
                continue
            if device is None:
                continue
            device.on_config_changed = self.persist_device
            device.device_load(self.config.section("devices", device.device_id))
            self.persist_device(device)  # what the build learned on its own (an ip mDNS saw before) reaches the subentry now
            self.leave_main_entry(device)
        for sid, device in built.items():
            if sid not in self.entry.subentries:
                device.driver.remove_device(device)  # HA already cleared its registry device and entities along with the subentry
            # a reconfigured allow_control moves the device in or out of the fleet without a reload; one taken out gets 0 W and HEMS back first
            elif isinstance(device, DistributionDevice) and (allow := self.entry.subentries[sid].data.get("allow_control", True)) != (device in self.distribution.devices):
                device.allow_control = allow
                if allow:
                    self.distribution.devices.append(device)
                    device.on_invalidate = self.distribution.on_invalidate
                else:
                    device.power_off()
                    self.distribution.devices.remove(device)
                self.distribution.on_invalidate()

    def sync_subentries(self) -> None:
        # HA's own rename dialog checks nothing, so a duplicate name is repaired here with a suffix
        seen: set[str] = set()
        for sid in sorted(self.entry.subentries):
            sub = self.entry.subentries[sid]
            title, n = sub.title, 1
            while snakecase(title) in seen:
                n += 1
                title = f"{sub.title} {n}"
            if title != sub.title:
                self.hass.config_entries.async_update_subentry(self.entry, sub, title=title)
            seen.add(snakecase(title))
        self.distribution.solar_panels = [(str(sub.data.get("power_entity") or ""), str(sub.data.get("derate_entity") or "")) for sub in self.entry.subentries.values() if sub.subentry_type == "solar_panel"]

        # a rename changes only what is shown: the device name in HA follows the title, the ids keep the stable name
        for device in self.devices:
            if device.subentry_id and (sub := self.entry.subentries.get(device.subentry_id)) is not None and device.title != sub.title:
                device.title = sub.title
                dr.async_get(self.hass).async_get_or_create(config_entry_id=self.entry_id, config_subentry_id=device.subentry_id, identifiers={(DOMAIN, device.device_id)}, name=sub.title)

    def discovered(self, data: dict[str, Any], kind: str) -> str | None:
        # the driver found a device: it becomes a subentry with a name that never changes again; the update listener builds it from there
        sn = data["sn"]
        if any(s.data.get("sn") == sn for s in self.entry.subentries.values()):
            return None
        family = data.pop("family")
        taken = {s.title for s in self.entry.subentries.values()} | {d.name for d in self.devices}
        name = unique_name(family, sn, taken)
        sub = ConfigSubentry(data=MappingProxyType(data), subentry_type=kind, title=name, unique_id=f"{kind}_{sn}")
        self.hass.config_entries.async_add_subentry(self.entry, sub)
        return sub.subentry_id

    def stable_name(self, sub) -> str:
        # the name every unique_id is built on: the title it had first, kept in the subentry, so a rename only changes what is shown
        if "stable_name" not in sub.data:
            self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, "stable_name": sub.title})
        return sub.data.get("stable_name", sub.title)

    def persist_device(self, device: EntityDevice) -> bool:
        # ip, blemac and the pack names back into the device's subentry; False when nothing changed
        if (sub := self.entry.subentries.get(device.subentry_id or "")) is None:
            return False
        data = {**sub.data, **device.subentry_data()}
        if dict(sub.data) == data:
            return False
        self.hass.config_entries.async_update_subentry(self.entry, sub, data=data)
        return True

    def leave_main_entry(self, device: EntityDevice) -> None:
        # a device or battery pack migrated from 1.x is still a member of the main entry; take it out so it only belongs to the device's subentry
        registry = dr.async_get(self.hass)
        if (dev := device_by_identifier(self.hass, device.device_id)) is None:
            return
        for d in (dev, *(p for p in registry.devices.values() if p.via_device_id == dev.id)):
            if not move_to_subentry(registry, d, self.entry_id, device.subentry_id) and None in d.config_entries_subentries.get(self.entry_id, set()):
                registry.async_get_or_create(config_entry_id=self.entry_id, config_subentry_id=device.subentry_id, identifiers=d.identifiers)
                registry.async_update_device(d.id, remove_config_entry_id=self.entry_id, remove_config_subentry_id=None)

    async def _listen(self) -> None:
        # after setup HA starts no discovery flows for us (single instance): one mDNS browser for the driver's service types,
        # one Bluetooth callback per matcher; a find goes to the driver
        try:
            types = {m["type"] for m in self.zendure.ZEROCONF}
            aiozc = await zeroconf.async_get_async_instance(self.hass)
            self._browser = AsyncServiceBrowser(aiozc.zeroconf, list(types), handlers=[self._on_zeroconf])
            self._unsubs += [bluetooth.async_register_callback(self.hass, self.zendure.bluetooth_found, m, bluetooth.BluetoothScanningMode.ACTIVE) for m in self.zendure.BLUETOOTH]
        except Exception as err:
            _LOGGER.debug("Discovery listeners not available: %s", err)

    def _on_zeroconf(self, zeroconf: Any, service_type: str, name: str, state_change: Any) -> None:
        if state_change is not ServiceStateChange.Removed:
            self.hass.async_create_task(self._resolve_find(zeroconf, service_type, name))

    async def _resolve_find(self, zc: Any, service_type: str, name: str) -> None:
        # resolved once, then handed to the driver
        info = AsyncServiceInfo(service_type, name)
        if await info.async_request(zc, 3000) and (addresses := info.parsed_addresses()):
            await self.zendure.zeroconf_found(name, addresses[0], info.decoded_properties)

    async def unload(self) -> None:
        await self._store_save()
        for unsub in (*self._unsubs, *self._p1_unsubs, *self._track_unsubs):
            unsub()
        self._unsubs = []
        self._p1_unsubs = []
        self._track_unsubs = []
        if self._browser is not None:
            await self._browser.async_cancel()
            self._browser = None
        # stop the fleet and hand HEMS back, so no device keeps running on our last setpoint once we are gone
        for d in self.distribution.devices:
            d.power_off()
        # wait up to 5 s for the queued 0 W and HEMS release on zenSDK and BLE, before the device loops are cancelled
        with suppress(TimeoutError):
            async with asyncio.timeout(5):
                await asyncio.gather(*(d.device_queue.join() for d in self.distribution.devices if hasattr(d, "device_queue")))
        for d in self.devices:
            d.unload()
        await self.zendure.unload()

    async def timer_elapsed(self, _now=None) -> None:
        await self._store_save()
        # every quarter a device with a loop of its own is watched
        for d in self.devices:
            if hasattr(d, "watch"):
                d.watch()

    async def _store_save(self) -> None:
        # the devices key is replaced as a whole, so removed devices drop out; every other setting in the payload stays.
        devices = {}
        for d in self.devices:
            d.device_save(devices.setdefault(d.device_id, {}))
        self.config.payload["devices"] = devices
        await self.config.save()

    async def _driver_save(self, driver) -> None:
        # a driver's settings it changed itself, stored in its section of the entry data; the known settings follow, so the update does not reconnect it
        settings = Config()
        settings.payload = {k: dict(v) for k, v in self.entry.data.items() if isinstance(v, dict)}
        settings.serialize(driver, driver.id, settings.payload)
        self._settings = settings.payload
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, **settings.payload})

    def track(self, entity_id: str, callback: Callable[[float], None], factor: float | None = None, phase: Phase = Phase.all, keep: bool = False, raw: bool = False) -> None:
        # the coordinator owns every entity-event registration; parses the state to float (x factor) so the caller only implements the value handler.
        # Without a factor the unit decides: kW becomes watts, and a current is converted with the voltage that follows from the phase.
        # keep: for the life of the coordinator (the P1 meter); otherwise until the solar panels are tracked again.
        @ha_callback
        def handler(event: Event) -> None:
            new = event.data.get("new_state")
            if new is None:
                return
            # raw: the state as it is, for an on/off or enum status
            if raw:
                callback(new.state)
                return
            try:
                value = float(new.state) * (factor or watt_factor(new, phase))
            except (ValueError, TypeError):
                return
            callback(value)

        if entity_id != "":
            (self._p1_unsubs if keep else self._track_unsubs).append(async_track_state_change_event(self.hass, [entity_id], handler))
        # the current value at once, so a restart does not leave the entry at 0; the P1 meter (keep) waits for its first real reading
        if entity_id != "" and not keep and (state := self.hass.states.get(entity_id)) is not None:
            handler(Event("state_changed", {"new_state": state}))

    def _track_solar(self) -> None:
        # the registrations of the panels tracked before go first
        for unsub in self._track_unsubs:
            unsub()
        self._track_unsubs.clear()

        # the live solar of the panels: every reading lands as the sum of all panel power entities on the distribution
        solar: dict[str, float] = {}

        def solar_sum(eid: str, watts: float) -> None:
            solar[eid] = watts
            self.distribution.solar = int(sum(solar.values()))

        for eid in {power_entity for power_entity, _ in self.distribution.solar_panels if power_entity}:
            self.track(eid, lambda w, e=eid: solar_sum(e, w))

    def _track_p1(self, device_id: str) -> None:
        # the meter chosen before lets go first, so a new choice works without a restart
        for unsub in self._p1_unsubs:
            unsub()
        self._p1_unsubs.clear()
        # every power entity on the P1 device goes on its phase (0 = the grid total) with a signed watt factor, except the capacity tariff's peak and average; only the total entities trigger
        # its sub-devices count as the meter too: Shelly puts each phase of a Pro 3EM on a device via the meter, from HA 2026.12 on a child device, which HA keeps apart in child_devices
        registry = dr.async_get(self.hass)
        ids = [device_id, *(d.id for d in registry.devices.values() if device_id in (d.via_device_id, getattr(d, "parent_device_id", None))), *(d.id for d in getattr(registry, "child_devices", ()) if d.parent_device_id == device_id)]
        entries = [e for i in ids for e in er.async_entries_for_device(er.async_get(self.hass), i)]
        states = getattr(self.hass, "states", None)  # absent offline (tests/tools), then the registry is all there is
        # the unique_id says what an entity is in every language; the name does not
        uids = {e.entity_id: re.sub(r"[^a-z0-9]+", "_", e.unique_id.lower()) for e in entries}
        entities = []
        for e in entries:
            attrs = getattr(states.get(e.entity_id) if states else None, "attributes", None) or {}
            unit = attrs.get("unit_of_measurement") or e.unit_of_measurement  # the integration sets both at runtime, so the state comes first
            if (attrs.get("device_class") or e.original_device_class or e.device_class) == "power" or unit in ("W", "kW", "kilowatt", "kilowatts"):
                entities.append((e.entity_id, 1000 if unit in ("kW", "kilowatt", "kilowatts") else 1))
        # the part every unique_id shares (the serial or MAC) goes, back to its last separator; a word that is no grid reading strikes the entity
        cut = max(os.path.commonprefix([uids[eid] for eid, _ in entities]).rfind("_"), 0) if len(entities) > 1 else 0
        keys = {eid: uids[eid][cut:] for eid, _ in entities}
        entities = [(eid, factor) for eid, factor in entities if not any(f in keys[eid] for f in NOT_METER)]
        # a way of naming the phases counts when all three occur; with one phase every match only stays out of the total
        frags = [t for t in PHASE_FRAGS if self.distribution.phases == 1 or all(any(f in keys[eid] for eid, _ in entities) for f in t)]
        platform = entries[0].platform if entries else ""
        flip = -1 if platform == "huawei_solar" else 1  # Huawei signs the grid the other way: positive is export

        # the sign of a total: the profile names it, else produced/consumed in the name does, and a net wins over the pair
        totals = [eid for eid, _ in entities if phase_of(keys[eid], frags) == Phase.all]
        has_net = any(not any(f in keys[eid] for f in PRODUCED + CONSUMED) for eid in totals)
        profile = P1_PROFILES.get(platform)
        if profile and profile[0] == "enum":
            # SolarEdge: an unsigned magnitude, its sign comes live from a separate direction enum; without that enum the magnitude is useless
            self.p1_direction = (next((e.entity_id for e in entries if profile[2] in uids[e.entity_id]), ""), profile[3])
            profile = [(profile[1], 1 if self.p1_direction[0] else 0)]

        # every entity on its phase with its signed factor: the profile signs what it names, else a phase entity is consumed unless its name says produced
        self.p1_entities = [[], [], [], []]
        for eid, factor in entities:
            phase = phase_of(keys[eid], frags)
            if profile and (match := next((s for frag, s in profile if frag in uids[eid]), 0)):
                sign = match
            elif phase != Phase.all:
                sign = -1 if any(f in keys[eid] for f in PRODUCED) else 1
            elif profile:
                sign = 0
            elif any(f in keys[eid] for f in PRODUCED):
                sign = 0 if has_net else -1
            else:
                sign = 0 if has_net and any(f in keys[eid] for f in CONSUMED) else 1
            if sign and (phase == Phase.all or self.distribution.phases != 1):
                self.p1_entities[phase].append((eid, sign * flip * factor))
        # the user's own entities are the total; derived it is one net entity or one pair, anything else is a guess the regulator does not run on
        total, d = self.p1_entities[Phase.all], self.distribution
        found = ", ".join(eid for eid, _ in total) or "none"
        if own := {"total": [(d.p1_total, 1)], "pair": [(d.p1_consumed, 1), (d.p1_produced, -1)]}.get(d.p1_source):
            total[:] = [(eid, sign * watt_factor(self.hass.states.get(eid))) for eid, sign in own if eid]
        elif sorted(f * flip > 0 for _, f in total) not in ([True], [False, True]):
            total.clear()
        self.distribution.p1_entities = self.p1_entities  # export_replay reads the total entities from it

        # only the total entities trigger; the phases are read along with them
        for eid, _ in self.p1_entities[Phase.all]:
            self.track(eid, self._p1_changed, keep=True)
        # a P1 entity renamed or removed in HA is followed instead of read as gone
        self._p1_unsubs.append(async_track_entity_registry_updated_event(self.hass, [eid for phase in self.p1_entities for eid, _ in phase], self._p1_renamed))
        # a new manual power or mode runs the distribution at once on the meter as it stands; a slow meter would hold it back until its next report
        for key in ("manual_power", "mode"):
            if isinstance(eid := self.distribution.entities[key].entity_id, str):
                self.track(eid, self._p1_changed, keep=True, raw=True)

        # the regulator never runs without a total: name the meter that gave none
        if not self.p1_entities[Phase.all]:
            persistent_notification.async_create(self.hass, f"P1 meter '{platform}' gave no single grid total (found: {found}). Choose the entities yourself under P1 source.", PANEL_TITLE, f"{DOMAIN}_p1")
        EVENT.info("P1 meter %s (%s): %s", platform, d.p1_source, self.p1_entities)

    async def _p1_renamed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        # only a new id or a removal matters, not another name shown
        data, d = event.data, self.distribution
        if data["action"] == "update" and "old_entity_id" not in data:
            return
        # an own P1 entity keeps its place under its new id, then the meter is collected again
        for key in ("p1_total", "p1_consumed", "p1_produced"):
            if getattr(d, key) == data.get("old_entity_id"):
                setattr(d, key, data["entity_id"])
                await self._driver_save(d)
        self._track_p1(d.p1_device)

    def _p1_changed(self, _: float) -> None:
        # a grid total entity reported: read the meter, each value its one net entity or consumed and produced added through their signed factors, and hand total and phases to the regulator
        power = [0.0] * 4
        for phase in Phase:
            for eid, factor in self.p1_entities[phase]:
                try:
                    power[phase] += float(self.hass.states.get(eid).state) * factor
                except (AttributeError, ValueError):
                    # a total part that cannot be read leaves the grid incomplete: skip this reading, the last setpoint stays as with a lone total that goes unavailable
                    if phase == Phase.all:
                        if not self._p1_missing:
                            _LOGGER.warning("P1 entity %s cannot be read: the grid total is incomplete, the setpoint stays", eid)
                        self._p1_missing = eid
                        return
        self._p1_missing = ""
        # the total leaves slot 0, which stays 0 for the distribution; a meter that reports a magnitude (SolarEdge) gets its sign from the direction enum
        p1 = power[Phase.all]
        power[Phase.all] = 0.0
        direction, export = self.p1_direction
        if direction and (state := self.hass.states.get(direction)) and state.state == export:
            p1 = -p1
        # one phase: the total is L1, also for a meter that reports no phases
        if self.distribution.phases == 1:
            power[Phase.l1] = p1
        self.hass.async_create_task(self.distribution._process_p1(int(p1), power, now=time.time()))
