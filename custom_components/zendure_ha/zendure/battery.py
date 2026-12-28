"""ZendureBattery: battery pack child device of a ZendureDevice, discovered through MQTT packData."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from ..const import DOMAIN
from ..entity import EntityDevice, unique_name, via_device
from ..sensor import HaSensor
from .device import centi_convert, deci_convert, temp_convert


def battery_type(sn: str, pack_type: int | None = None) -> tuple[str, float]:
    """Model and capacity from the serial prefix; packType tells the internal 8 kWh pack of an SF4000 or SF3000 Mix apart from the AB1000S it shares a prefix with."""
    match sn[0]:
        case "A":
            return ("AIO2400", 2.4) if sn[3] == "3" else ("AB1000", 0.96)
        case "B":
            return ("I8000", 8.0) if pack_type == 70 else ("AB1000S", 0.96)
        case "C":
            return ("AB2000" + ("S" if sn[3] == "F" else "X" if sn[3] == "E" else ""), 1.92)
        case "F":
            return ("AB3000", 2.88)
        case "G":
            return ("AB3000L", 2.88)
        case "J":
            return ("I2400", 2.4)  # JO2A: internal pack of the SF2400 Pro, JO4A: of the SF2400 AC+
        case _:
            return ("Unknown", 0.0)


def named_type(sn: str, name: str) -> tuple[str, float]:
    # model and capacity of a pack in a device's list, where no packType is at hand: the name it got at first sight starts with its model
    return battery_type(sn, 70 if name.startswith("I8000") else None)


def has_internal_pack(parent: Any) -> bool:
    # only an SF4000 or SF3000 Mix has a built-in pack, told from an AB1000S by packType 70
    return getattr(parent, "model", "").lower().replace(" ", "").startswith(("solarflow4000", "solarflow3000mix"))


class ZendureBattery(EntityDevice):
    """Battery pack with per-cell monitoring entities."""

    _registry: dict[str, ZendureBattery] = {}
    DIAGNOSTIC = HaSensor  # a reported property without a definition is shown as a diagnostic sensor, not dropped
    HANDLED = ("packType",)  # read when the pack is created

    def __init__(self, hass: HomeAssistant, sn: str, parent: Any, pack_type: int | None = None) -> None:
        ZendureBattery._registry[sn] = self
        self.sn = sn
        # packType 70 marks the internal pack only under an SF4000 or SF3000 Mix: an SF800 reports it for every pack, the AB1000S included
        self.model, self.kWh = battery_type(sn, pack_type if has_internal_pack(parent) else None)
        device_id = f"{self.model}_{sn[-8:]}"

        # the name is fixed the first time the pack is seen and kept in the parent's subentry, like the device names
        names: dict[str, str] = getattr(parent, "battery_names", {})
        if not (name := names.get(sn)):
            driver = getattr(parent, "driver", None)
            taken = {d.name for d in driver.devices.values()} if driver is not None else set()
            name = unique_name(self.model, sn, taken | {b.name for b in ZendureBattery._registry.values() if b is not self})
            names[sn] = name
            if hasattr(parent, "config_changed"):
                parent.config_changed()

        self.hass, self.device_id, self.name = hass, device_id, name
        self.link(parent)
        super().__init__(hass, device_id, name, getattr(parent, "subentry_id", None))

    def link(self, parent: Any) -> None:
        # the pack hangs under the device that reports it, also in HA: at its creation and again when it moved to another device
        self.subentry_id = getattr(parent, "subentry_id", None)
        if driver := getattr(parent, "driver", None):
            # the parent is registered in ZendureDevice.__init__, so its id is known here
            dr.async_get(self.hass).async_get_or_create(config_entry_id=driver.entry_id, config_subentry_id=parent.subentry_id, identifiers={(DOMAIN, self.device_id)}, name=self.name, manufacturer=driver.manufacturer, model=self.model, **via_device(self.hass, parent.device_id))

    def entity_create(self) -> None:
        # packState is not created: the packs report their state in state; a pack that does report packState gets it as a diagnostic sensor
        HaSensor(self, "soc", "socLevel", uom="%", device_class="battery", state_class="measurement")
        HaSensor(self, "state")
        HaSensor(self, "power", uom="W", device_class="power", state_class="measurement")
        HaSensor(self, "maxTemp", uom="°C", device_class="temperature", state_class="measurement", convert=temp_convert)
        HaSensor(self, "totalVol", uom="V", device_class="voltage", state_class="measurement", convert=centi_convert)
        HaSensor(self, "batcur", uom="A", device_class="current", state_class="measurement", convert=deci_convert)
        HaSensor(self, "maxVol", uom="V", device_class="voltage", state_class="measurement", convert=centi_convert)
        HaSensor(self, "minVol", uom="V", device_class="voltage", state_class="measurement", convert=centi_convert)

    def update_properties(self, payload: dict, now: float) -> None:
        """Update battery properties from MQTT telemetry (packData entry)."""
        for key, value in payload.items():
            self.entity_update(key, value)
