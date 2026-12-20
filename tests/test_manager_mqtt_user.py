"""Tests for the automatic MQTT users that ZendureManager.loadDevices creates."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.providers import homeassistant as auth_ha
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.zendure_ha import manager as manager_module
from custom_components.zendure_ha.api import Api
from custom_components.zendure_ha.const import CONF_AUTO_MQTT_USER, CONF_MQTTSERVER
from custom_components.zendure_ha.manager import ZendureManager

DEVICE_ID = "AbCd1234"
PASSWORD = hashlib.md5(DEVICE_ID.encode()).hexdigest().upper()[8:24]  # noqa: S324


@pytest.fixture(autouse=True)
async def _fresh_start(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put Api in the state it has after a restart of Home Assistant, without network access."""
    hass.auth = await auth_manager_from_config(hass, [{"type": "homeassistant"}], [])
    device = {
        "deviceKey": DEVICE_ID,
        "deviceName": "Hub 1200",
        "productModel": "Hub 1200",
        "productKey": "testProdKey",
        "snNumber": "PO1HTEST1",
        "ip": "",
    }
    monkeypatch.setattr(Api, "devices", {})
    monkeypatch.setattr(Api, "localServer", "")
    monkeypatch.setattr(Api, "Connect", AsyncMock(return_value={"mqtt": {}, "deviceList": [device]}))
    monkeypatch.setattr(Api, "Init", MagicMock())
    monkeypatch.setattr(manager_module, "async_get_integration", AsyncMock(return_value=SimpleNamespace(manifest={})))


async def _load_devices(hass: HomeAssistant, data: dict[str, Any]) -> None:
    entry = MagicMock(spec=ConfigEntry)
    entry.data = data
    manager = ZendureManager(hass, entry)
    manager.update_fusegroups = AsyncMock()
    manager.update_p1meter = MagicMock()
    await manager.loadDevices()
    assert DEVICE_ID in Api.devices


async def test_user_is_created_on_first_load(hass: HomeAssistant) -> None:
    """The device can log in after a fresh start, before Api.Init has set Api.localServer."""
    await _load_devices(hass, {CONF_AUTO_MQTT_USER: True, CONF_MQTTSERVER: "192.0.2.1"})

    await auth_ha.async_get_provider(hass).async_validate_login(DEVICE_ID, PASSWORD)
    users = [user for user in await hass.auth.async_get_users() if user.name == DEVICE_ID]
    assert len(users) == 1
    assert users[0].local_only


@pytest.mark.parametrize(
    "data",
    [
        {CONF_AUTO_MQTT_USER: False, CONF_MQTTSERVER: "192.0.2.1"},
        {CONF_AUTO_MQTT_USER: True},
        {CONF_AUTO_MQTT_USER: True, CONF_MQTTSERVER: ""},
    ],
    ids=["option off", "no server", "empty server"],
)
async def test_no_user_is_created(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """No user is created without the option or without a local server."""
    await _load_devices(hass, data)

    assert DEVICE_ID not in [user.name for user in await hass.auth.async_get_users()]
