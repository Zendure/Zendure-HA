"""Config flow unit tests: the forms are built from the settings lists, and the submitted values are stored flat through their cast."""

import asyncio
import importlib
from types import SimpleNamespace

import pytest
import voluptuous as vol

import custom_components.zendure_ha.config_flow as flow
from custom_components.zendure_ha.config import ConfigField
from custom_components.zendure_ha.zendure.driver import ZendureDriver
from custom_components.zendure_ha.zendure.smartmeter import ZendureSmartMeter
from custom_components.zendure_ha.zendure.solarflow import ZendureSolarFlow

FIELDS = [
    ConfigField("id", {"text": {}}, cast=str, is_key=True, readonly=True),
    ConfigField("host", {"text": {}}, cast=str, readonly=True),
    ConfigField("power", {"number": {}}, cast=int),
    ConfigField("note", {"text": {}}, cast=str, required=False),
    ConfigField("token", {"text": {"type": "password"}}, cast=str, required=False),
    ConfigField("port", {"number": {}}, cast=int, required=False, expert=True, section_key="expert"),
    ConfigField("log", {"boolean": {}}, cast=bool, expert=True, section_key="expert"),
    ConfigField("grid", {"text": {}}, cast=str, section_key="grid"),
    ConfigField("soc", {"entity": {}}, readonly=True),
]


class _Section:
    # HA's section: a validator that keeps its schema and its options
    def __init__(self, schema: vol.Schema, options: dict) -> None:
        self.schema, self.options = schema, options

    def __call__(self, value):
        return self.schema(value)


@pytest.fixture(autouse=True)
def form_parts(monkeypatch) -> None:
    # the fabricated selector and section keep nothing: these keep what the builder hands them
    monkeypatch.setattr(flow, "selector", lambda spec: ("selector", spec))
    monkeypatch.setattr(flow, "section", _Section)


def keys(schema: vol.Schema) -> dict:
    return {str(k): k for k in schema.schema}


def test_the_modules_import_on_the_fabricated_home_assistant() -> None:
    for name in ("coordinator", "config_flow", "__init__"):
        importlib.import_module(f"custom_components.zendure_ha.{name}" if name != "__init__" else "custom_components.zendure_ha")
    assert (flow.ZendureConfigFlow.VERSION, flow.ZendureConfigFlow.MINOR_VERSION) == (2, 2)


def test_only_the_inputs_are_fields_and_required_decides_the_marker() -> None:
    schema, _ = flow.schema(FIELDS, {})
    k = keys(schema)
    assert set(k) == {"power", "note", "token", "expert", "grid"}, "the key, the read-only and the entity fields are no inputs"
    assert type(k["power"]) is vol.Required and type(k["note"]) is vol.Optional and type(k["token"]) is vol.Optional
    assert schema.schema[k["power"]] == ("selector", {"number": {}}) and schema.schema[k["token"]] == ("selector", {"text": {"type": "password"}})


def test_a_section_key_makes_a_section_collapsed_only_for_expert_fields() -> None:
    schema, _ = flow.schema(FIELDS, {})
    k = keys(schema)
    expert, grid = schema.schema[k["expert"]], schema.schema[k["grid"]]
    assert set(keys(expert.schema)) == {"port", "log"} and expert.options == {"collapsed": True}
    assert type(keys(expert.schema)["port"]) is vol.Optional and type(keys(expert.schema)["log"]) is vol.Required
    assert set(keys(grid.schema)) == {"grid"} and grid.options == {"collapsed": False}


def test_the_stored_values_are_suggested_but_never_a_secret() -> None:
    _, suggested = flow.schema(FIELDS, {"power": 5, "note": "x", "token": "secret", "port": 1884, "host": "10.0.0.2", "soc": "sensor.soc"})
    assert suggested == {"power": 5, "note": "x", "expert": {"port": 1884}}


def test_the_key_and_the_read_only_fields_are_shown_as_text() -> None:
    obj = SimpleNamespace(id="zendure", host="10.0.0.2", power=5, soc="sensor.soc")
    assert flow.shown(obj, FIELDS) == "- id: zendure\n- host: 10.0.0.2", "an input and an entity field are not shown"
    assert flow.shown(SimpleNamespace(id="zendure", host=""), FIELDS) == "- id: zendure", "nothing to show, no line"
    assert flow.shown(None, FIELDS) == ""


def test_the_submitted_values_are_stored_flat_through_their_cast() -> None:
    old = {"token": "old", "power": 1}
    out = flow.stored(FIELDS, {"power": 5.0, "token": "", "host": "x", "expert": {"port": 1884.0, "log": False}, "grid": {"grid": "a"}}, old)
    assert out == {"power": 5, "token": "old", "port": 1884, "log": False, "grid": "a"}, "an empty secret keeps the stored one, a read-only field is not stored"
    assert isinstance(out["power"], int) and isinstance(out["port"], int)
    assert flow.stored(FIELDS, {"power": 5, "token": "new"}, old)["token"] == "new"
    assert "note" not in flow.stored(FIELDS, {"power": 5}, {"note": "x"}), "an emptied field leaves the section"


def test_the_settings_form_is_built_from_the_distribution_and_the_driver() -> None:
    schema, suggested = flow.schema([f for fields in flow.SETTINGS.values() for f in fields], {"max_kw": 17.0, "apptoken": "t", "mqtt_port": 1883, "broker_host": "x"})
    k = keys(schema)
    assert set(k) == {"max_kw", "max_output", "p1_device", "apptoken", "expert"}
    assert set(keys(schema.schema[k["expert"]].schema)) == {"mqtt_host", "mqtt_port", "mqtt_user", "mqtt_psw", "mqtt_log"} and schema.schema[k["expert"]].options == {"collapsed": True}
    assert suggested == {"max_kw": 17.0, "expert": {"mqtt_port": 1883}}
    data = flow.settings({"max_kw": 11, "apptoken": "", "expert": {"mqtt_log": True, "mqtt_port": 1883.0}}, {"zendure": {"apptoken": "tok"}})
    assert data == {"distribution": {"max_kw": 11.0}, "zendure": {"apptoken": "tok", "mqtt_port": 1883, "mqtt_log": True}}


def test_the_device_forms_come_from_their_class() -> None:
    assert set(keys(flow.schema(ZendureDriver.ADD, {})[0])) == {"sn", "product", "device_id", "prodkey", "ip", "blemac"}
    assert set(keys(flow.schema(ZendureSolarFlow.CONFIG, {})[0])) == {"ip", "blemac", "allow_control"}
    assert keys(flow.schema(ZendureSmartMeter.CONFIG, {})[0]) == {}, "a meter has nothing to edit"


@pytest.mark.parametrize(("user_input", "reloads"), [({"ip": "10.0.0.9", "blemac": "", "allow_control": True}, 1), ({"ip": "10.0.0.2", "blemac": "", "allow_control": False}, 0)])
def test_a_reconfigured_address_reloads_the_entry_and_allow_control_does_not(user_input, reloads) -> None:
    sub = SimpleNamespace(data={"product": "solarFlow800Pro", "sn": "WOB1", "ip": "10.0.0.2", "blemac": "", "allow_control": True}, title="SF800Pro_B1")
    updates, reloaded = [], []
    entries = SimpleNamespace(async_update_subentry=lambda entry, s, data: updates.append(data), async_reload=lambda entry_id: entry_id)
    device_flow = flow.DeviceSubentryFlow()
    device_flow.hass = SimpleNamespace(config_entries=entries, async_create_task=reloaded.append)
    device_flow._get_reconfigure_subentry = lambda: sub
    device_flow._get_entry = lambda: SimpleNamespace(entry_id="entry")
    device_flow.async_abort = lambda reason: reason
    assert asyncio.run(device_flow.async_step_reconfigure(user_input)) == "reconfigure_successful"
    assert updates == [{**sub.data, **user_input}] and reloaded == ["entry"] * reloads
