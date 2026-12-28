from __future__ import annotations

import importlib
import logging

from .const import DOMAIN
from .entity import migrate_unique_ids

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["sensor", "number", "binary_sensor", "select", "switch", "button", "time"]
GONE = ("wifi_ssid", "wifi_psw", "cloud_url")  # settings of 2.1 the driver no longer has


def settings_2_2(data: dict) -> dict:
    # mqtt_log moves from the distribution to the driver ("zendure"), the settings that are gone leave, and so does the mDNS seed
    sections = {k: {f: v for f, v in s.items() if f not in GONE} for k, s in data.items() if isinstance(s, dict) and k != "zeroconf"}
    if "mqtt_log" in (distribution := sections.setdefault("distribution", {})):
        sections.setdefault("zendure", {})["mqtt_log"] = distribution.pop("mqtt_log")
    return {**{k: v for k, v in data.items() if not isinstance(v, dict)}, **sections}


async def async_remove_config_entry_device(hass, entry, device) -> bool:
    # HA asks this before it lets the user delete a device from the entry; a deleted pack leaves the list of its device, and its capacity with it
    for d in getattr(hass.data.get(DOMAIN, {}).get(entry.entry_id), "devices", ()):
        if hasattr(d, "pack_deleted"):
            for domain, device_id in device.identifiers:
                if domain == DOMAIN:
                    d.pack_deleted(device_id)
    return True


async def async_migrate_entry(hass, entry) -> bool:
    # version 1 is the zendure_ha 1.x entry: its settings, devices and entity ids move to the v2 shape
    if entry.version == 1:
        from .migration import async_migrate

        await async_migrate(hass, entry)
    # 2.1 -> 2.2: the settings follow the shared lists and the unique_ids move from the device name to the device identity, once; a newer minor version (a downgrade) is left alone
    if entry.version == 2 and entry.minor_version < 2:
        data = settings_2_2(dict(entry.data))
        migrate_unique_ids(hass, entry.entry_id)
        hass.config_entries.async_update_entry(entry, data=data, minor_version=2)
    return True


async def async_setup_entry(hass, entry) -> bool:
    # Import in the executor, not on the loop: paho-mqtt/bleak do blocking I/O at import time.
    module = await hass.async_add_import_executor_job(importlib.import_module, ".coordinator", __package__)

    # Init the platforms  must be wired before Coordinator.__init__ registers Distribution's entities.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator = module.Coordinator(hass, entry)
    try:
        await coordinator.async_setup()
    except Exception:
        # no unload follows a failed setup: the broker the driver opened would keep its port for the retry
        await coordinator.zendure.unload()
        raise
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return True


async def async_unload_entry(hass, entry) -> bool:
    coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coordinator is not None:
        await coordinator.unload()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
