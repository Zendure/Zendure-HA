"""Config flow: one instance with its settings, and a subentry per device the driver finds; every form is built from the settings lists."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, ConfigSubentryData, ConfigSubentryFlow, SubentryFlowResult
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import selector

from .config import ConfigField
from .const import DOMAIN, PANEL_TITLE
from .distribution import Distribution
from .entity import unique_name
from .hems_flow import HemsFlow
from .zendure.driver import ZendureDriver
from .zendure.hems_account import PRODUCT_KEY

SETTINGS = {"distribution": Distribution.CONFIG, ZendureDriver.id: ZendureDriver.CONFIG}  # the entry data holds one section per object, under its key
DEFAULTS = {"distribution": {"max_kw": 17.0}, ZendureDriver.id: {"mqtt_port": 1883, "mqtt_log": False}}  # what a new entry suggests
P1_OWN = ("p1_total", "p1_consumed", "p1_produced")  # the user's own P1 entities, filtered on the saved P1 device
PANEL = vol.Schema({vol.Optional("power_entity"): selector({"entity": {"domain": "sensor"}}), vol.Optional("derate_entity"): selector({"entity": {"domain": "number"}})})
PANEL_ADD = vol.Schema({vol.Required("name"): str, **PANEL.schema})  # a manual add names the group as well
PAIRING = [ConfigField("wifi_ssid", {"text": {}}, cast=str, required=False, expert=True, transient=True, section_key="pairing"), ConfigField("wifi_psw", {"text": {"type": "password"}}, cast=str, required=False, expert=True, transient=True, section_key="pairing")]  # the network a pairing sends the device to: asked in the reconfigure form, never stored


def inputs(fields: list[ConfigField]) -> list[ConfigField]:
    # what a form asks for: not the key, nothing read-only, no entity
    return [f for f in fields if f.cast is not None and not f.readonly and not f.is_key]


def secret(field: ConfigField) -> bool:
    return field.selector.get("text", {}).get("type") == "password"


def schema(fields: list[ConfigField], values: dict[str, Any]) -> tuple[vol.Schema, dict[str, Any]]:
    # the inputs as a form, a section per section_key that starts collapsed when it only holds expert fields; the stored values suggested, a secret never
    top: dict = {}
    sections: dict[str, dict] = {}
    suggested: dict[str, Any] = {}
    for f in inputs(fields):
        (sections.setdefault(f.section_key, {}) if f.section_key else top)[(vol.Required if f.required else vol.Optional)(f.id)] = selector(f.selector)
        if values.get(f.id) is not None and not secret(f):
            (suggested.setdefault(f.section_key, {}) if f.section_key else suggested)[f.id] = values[f.id]
    for name, group in sections.items():
        top[vol.Required(name)] = section(vol.Schema(group), {"collapsed": all(f.expert for f in inputs(fields) if f.section_key == name)})
    return vol.Schema(top), suggested


def shown(obj: Any, fields: list[ConfigField]) -> str:
    # the key and the read-only fields are no inputs: a running object's values as text for the step's description; an entity field is not shown
    return "\n".join(f"- {f.id}: {value}" for f in fields if (f.is_key or f.readonly) and f.cast is not None and (value := getattr(obj, f.id, None)) not in (None, ""))


def stored(fields: list[ConfigField], user_input: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    # the submitted inputs flat, out of their sections and through their cast; a secret left empty keeps the stored one
    given = {k: v for key, value in user_input.items() for k, v in (value.items() if isinstance(value, dict) else [(key, value)])}
    out = {}
    for f in inputs(fields):
        if (value := given.get(f.id)) in (None, "") and secret(f):
            value = old.get(f.id)
        if value is not None:
            out[f.id] = f.cast(value)
    return out


def settings(user_input: dict[str, Any], data: dict[str, Any]) -> dict[str, dict]:
    # the one settings form back to a section per object
    return {key: stored(fields, user_input, data.get(key, {})) for key, fields in SETTINGS.items()}


class ZendureConfigFlow(ConfigFlow, domain=DOMAIN):
    """Single-instance flow: the settings form, and discovery that starts the entry with the device it found."""

    VERSION = 2
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._found: list[ConfigSubentryData] = []  # devices identified over their local API or Bluetooth before the entry existed

    def settings_form(self, step_id: str, data: dict[str, Any], objects: dict[str, Any]) -> ConfigFlowResult:
        # one form over the settings of every object; a running coordinator shows what its objects only show
        given = {k: v for key in SETTINGS for k, v in data.get(key, {}).items()}
        # the own P1 entities list only the integration of the saved P1 device; without a device every sensor
        device = dr.async_get(self.hass).async_get(given.get("p1_device") or "")
        meter = self.hass.config_entries.async_get_entry(device.primary_config_entry) if device and device.primary_config_entry else None
        data_schema, suggested = schema([replace(f, selector={"entity": {**f.selector["entity"], "integration": meter.domain}}) if meter and f.id in P1_OWN else f for fields in SETTINGS.values() for f in fields], given)
        values = "\n".join(text for key, fields in SETTINGS.items() if (text := shown(objects.get(key), fields)))
        return self.async_show_form(step_id=step_id, data_schema=self.add_suggested_values_to_schema(data_schema, suggested), description_placeholders={"values": values})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(PANEL_TITLE)
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.settings_form("user", DEFAULTS, {})
        distribution = ConfigSubentryData(data={}, subentry_type="distribution", title="Distribution", unique_id="distribution")  # the fleet control gets its own card
        return self.async_create_entry(title=PANEL_TITLE, data=settings(user_input, {}), subentries=[distribution, *self._found])

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if user_input is None:
            coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            return self.settings_form("reconfigure", dict(entry.data), {"distribution": coordinator.distribution, ZendureDriver.id: coordinator.zendure} if coordinator else {})
        return self.async_update_reload_and_abort(entry, data={**entry.data, **settings(user_input, dict(entry.data))})

    async def _find(self, discovery_info: Any) -> None:
        # the driver is asked whether the find is its device; one that told us who it is becomes a subentry of the entry about to be created
        if (found := await ZendureDriver.first_find(self.hass, discovery_info)) is None:
            return
        if (family := ZendureDriver.device_family(found)) is not None and not any(s["data"]["sn"] == found["sn"] for s in self._found):
            title = unique_name(family, found["sn"], {s["title"] for s in self._found})
            self._found.append(ConfigSubentryData(data=found, subentry_type=ZendureDriver.id, title=title, unique_id=f"{ZendureDriver.id}_{found['sn']}"))

    async def async_step_zeroconf(self, discovery_info: Any) -> ConfigFlowResult:
        # only before the entry exists, so the new entry starts with that device; once the fleet runs the coordinator listens itself
        await self.async_set_unique_id(PANEL_TITLE)
        self._abort_if_unique_id_configured()
        await self._find(discovery_info)
        return await self.async_step_user()

    async def async_step_bluetooth(self, discovery_info: Any) -> ConfigFlowResult:
        # an advertisement before the entry exists, asked the same way
        await self.async_set_unique_id(PANEL_TITLE)
        self._abort_if_unique_id_configured()
        await self._find(discovery_info)
        return await self.async_step_user()

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        return sum(sub.data.get("prodkey") == PRODUCT_KEY for sub in config_entry.subentries.values()) == 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HemsFlow:
        return HemsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {ZendureDriver.id: DeviceSubentryFlow, "solar_panel": SolarPanelSubentryFlow}


class DeviceSubentryFlow(ConfigSubentryFlow):
    # A manual add asks for the identity the driver needs, a reconfigure edits what the device's class lets edit.
    # The name is computed once from the family and the serial, exactly like a discovered device, and never changes.

    def __init__(self) -> None:
        self._pairing: asyncio.Task | None = None  # the running provision: kept on the flow, so a repeated call of the step never starts a second one
        self._changed = False  # the save changed an address: the reload waits until the pairing is over

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        driver = ZendureDriver
        errors: dict = {}
        if user_input is not None:
            data = {"ip": "", "blemac": "", **stored(driver.ADD, user_input, {})}
            entry = self._get_entry()
            if any(s.data.get("sn") == data["sn"] for s in entry.subentries.values()):
                errors["sn"] = "device_exists"
            elif (family := driver.device_family(data)) is None:
                errors["product"] = "unknown_product"
            else:
                title = unique_name(family, data["sn"], {s.title for s in entry.subentries.values()})
                return self.async_create_entry(title=title, data=data)
        data_schema, suggested = schema(driver.ADD, user_input or {})
        return self.async_show_form(step_id="user", data_schema=self.add_suggested_values_to_schema(data_schema, suggested), errors=errors)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        fields = row.cls.CONFIG if (row := ZendureDriver.product_row(dict(sub.data))) else []
        # a pairing under way: HA calls this step again when it ends and may call it before, so the one task's progress, then the step that ends the flow
        if self._pairing is not None:
            return self.async_show_progress_done(next_step_id="paired") if self._pairing.done() else self.async_show_progress(step_id="reconfigure", progress_action="pair", progress_task=self._pairing, description_placeholders={"name": sub.title})
        if user_input is not None:
            old = dict(sub.data)
            data = {**old, **stored(fields, user_input, old)}
            self.hass.config_entries.async_update_subentry(self._get_entry(), sub, data=data)
            # its connection is built with the device: a new address needs a new build, and only a reload replaces its entities with it; allow_control the coordinator applies itself
            changed = any(data[k] != old.get(k) for k in data if k != "allow_control")
            # a network name pairs the running device to the broker before the reload; the network and its password are only handed to it
            if (ssid := user_input.get("pairing", {}).get("wifi_ssid")) and (device := self.running_device()) is not None:
                self._changed = changed
                self._pairing = self.hass.async_create_task(device.provision(ssid, user_input["pairing"].get("wifi_psw") or ""))
                return await self.async_step_reconfigure()
            self.reload(changed)
            return self.reconfigure_form({"base": "not_loaded"}) if ssid else self.async_abort(reason="reconfigure_successful")
        return self.reconfigure_form({})

    async def async_step_paired(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        # the pairing is over: the reload it held back, then the end of the flow, or the form again when it failed
        failed, self._pairing = self._pairing.exception(), None
        self.reload(self._changed)
        return self.reconfigure_form({"base": "pair_failed"}) if failed else self.async_abort(reason="reconfigure_successful")

    def reconfigure_form(self, errors: dict[str, str]) -> SubentryFlowResult:
        # what the device's class lets edit, the running device's values as text, and the pairing section for a class that pairs once its Bluetooth address is known
        sub = self._get_reconfigure_subentry()
        fields = row.cls.CONFIG if (row := ZendureDriver.product_row(dict(sub.data))) else []
        device = self.running_device()
        pairing = PAIRING if row and hasattr(row.cls, "provision") and (sub.data.get("blemac") or getattr(device, "blemac", "")) else []
        data_schema, suggested = schema([*fields, *pairing], dict(sub.data))
        return self.async_show_form(step_id="reconfigure", data_schema=self.add_suggested_values_to_schema(data_schema, suggested), errors=errors, description_placeholders={"name": sub.title, "values": shown(device, fields)})

    def running_device(self) -> Any:
        # the device of this subentry in the running coordinator, None when the entry is not loaded
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._get_entry().entry_id)
        return coordinator.zendure.devices.get(self._get_reconfigure_subentry().data.get("sn")) if coordinator else None

    def reload(self, changed: bool) -> None:
        # a changed address is only built into the device by a reload of the entry
        if changed:
            self.hass.async_create_task(self.hass.config_entries.async_reload(self._get_entry().entry_id))


class SolarPanelSubentryFlow(ConfigSubentryFlow):
    # a solar group: the entity it reports its power on, and the number entity that can throttle it when export is not allowed

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            return self.async_create_entry(title=user_input.pop("name"), data={"power_entity": "", "derate_entity": "", **user_input})
        return self.async_show_form(step_id="user", data_schema=PANEL_ADD)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        if user_input is not None:
            self.hass.config_entries.async_update_subentry(self._get_entry(), sub, data={**sub.data, **user_input})
            return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(step_id="reconfigure", data_schema=self.add_suggested_values_to_schema(PANEL, {k: v for k, v in sub.data.items() if v}), description_placeholders={"name": sub.title})
