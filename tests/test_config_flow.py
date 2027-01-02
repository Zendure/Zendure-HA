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
    assert set(k) == {"max_kw", "phases", "max_output", "p1_device", "apptoken", "expert"}
    assert set(keys(schema.schema[k["expert"]].schema)) == {"p1_source", "p1_total", "p1_consumed", "p1_produced", "mqtt_connection", "mqtt_host", "mqtt_port", "mqtt_user", "mqtt_psw", "mqtt_log"} and schema.schema[k["expert"]].options == {"collapsed": True}
    assert suggested == {"max_kw": 17.0, "expert": {"mqtt_port": 1883}}
    data = flow.settings({"max_kw": 11, "apptoken": "", "expert": {"mqtt_log": True, "mqtt_port": 1883.0}}, {"zendure": {"apptoken": "tok"}})
    assert data == {"distribution": {"max_kw": 11.0}, "zendure": {"apptoken": "tok", "mqtt_port": 1883, "mqtt_log": True}}


@pytest.mark.parametrize(("device", "wanted"), [("meter", {"domain": "sensor", "device_class": "power", "integration": "shelly"}), ("", {"domain": "sensor", "device_class": "power"})])
def test_the_own_p1_entities_list_the_integration_of_the_saved_p1_device(monkeypatch, device, wanted) -> None:
    # with a P1 device only its integration's power sensors, without one every power sensor
    monkeypatch.setattr(flow, "dr", SimpleNamespace(async_get=lambda hass: SimpleNamespace(async_get=lambda did: SimpleNamespace(primary_config_entry="entry") if did == "meter" else None)))
    f = flow.ZendureConfigFlow()
    f.hass = SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=lambda eid: SimpleNamespace(domain="shelly")))
    f.async_show_form = lambda **kw: kw
    f.add_suggested_values_to_schema = lambda schema, suggested: schema
    schema = f.settings_form("init", {"distribution": {"p1_device": device}}, {})["data_schema"]
    expert = schema.schema[keys(schema)["expert"]].schema
    assert [expert.schema[keys(expert)[k]] for k in ("p1_total", "p1_consumed", "p1_produced")] == [("selector", {"entity": wanted})] * 3


def test_the_device_forms_come_from_their_class() -> None:
    assert set(keys(flow.schema(ZendureDriver.ADD, {})[0])) == {"sn", "product", "device_id", "prodkey", "ip", "blemac"}
    assert set(keys(flow.schema(ZendureSolarFlow.CONFIG, {})[0])) == {"ip", "blemac", "allow_control"}
    assert keys(flow.schema(ZendureSmartMeter.CONFIG, {})[0]) == {}, "a meter has nothing to edit"


class PairingDevice:
    # a running device whose provision waits for the test, and fails when told to
    def __init__(self, blemac: str = "", fail: Exception | None = None) -> None:
        self.blemac, self.fail, self.calls, self.gate = blemac, fail, [], asyncio.Event()
        self.driver = SimpleNamespace(broker_host="10.0.0.5")

    async def provision(self, ssid: str, password: str, step) -> None:
        self.calls.append((ssid, password))
        await self.gate.wait()
        if self.fail:
            raise self.fail


def make_flow(blemac: str = "", device: PairingDevice | None = None) -> tuple:
    # the subentry flow on a fabricated hass: the subentry, the running device when given, and what the flow saves and reloads
    sub = SimpleNamespace(data={"product": "solarFlow800Pro", "sn": "WOB1", "ip": "10.0.0.2", "blemac": blemac, "allow_control": True}, title="SF800Pro_B1")
    updates, reloaded = [], []
    entries = SimpleNamespace(async_update_subentry=lambda entry, s, data: updates.append(data), async_reload=lambda entry_id: entry_id)
    device_flow = flow.DeviceSubentryFlow()
    coordinators = {"entry": SimpleNamespace(zendure=SimpleNamespace(devices={"WOB1": device}))} if device else {}
    device_flow.hass = SimpleNamespace(config_entries=entries, async_create_task=lambda job: asyncio.get_running_loop().create_task(job) if asyncio.iscoroutine(job) else reloaded.append(job), data={flow.DOMAIN: coordinators})
    device_flow._get_reconfigure_subentry = lambda: sub
    device_flow._get_entry = lambda: SimpleNamespace(entry_id="entry")
    device_flow.async_abort = lambda reason: reason
    device_flow.async_show_form = lambda **kwargs: ("form", kwargs)
    device_flow.async_show_progress = lambda **kwargs: ("progress", kwargs)
    device_flow.async_show_progress_done = lambda next_step_id: ("done", next_step_id)
    device_flow.add_suggested_values_to_schema = lambda schema, suggested: schema
    return device_flow, sub, updates, reloaded


@pytest.mark.parametrize(("user_input", "reloads"), [({"ip": "10.0.0.9", "blemac": "", "allow_control": True}, 1), ({"ip": "10.0.0.2", "blemac": "", "allow_control": False}, 0)])
def test_a_reconfigured_address_reloads_the_entry_and_allow_control_does_not(user_input, reloads) -> None:
    device_flow, sub, updates, reloaded = make_flow()
    assert asyncio.run(device_flow.async_step_reconfigure(user_input)) == "reconfigure_successful"
    assert updates == [{**sub.data, **user_input}] and reloaded == ["entry"] * reloads


@pytest.mark.parametrize(("blemac", "device", "provision", "section"), [
    ("AA:BB:CC:DD:EE:01", None, True, True),  # the address in the subentry
    ("", PairingDevice("AA:BB:CC:DD:EE:01"), True, True),  # the address the running device learned
    ("", None, True, False),  # no address known: nothing to pair over
    ("AA:BB:CC:DD:EE:01", None, False, False),  # a class without provision
])
def test_the_pairing_section_only_for_a_class_that_pairs_with_a_known_address(monkeypatch, blemac, device, provision, section) -> None:
    if not provision:
        monkeypatch.setattr(flow.ZendureDriver, "product_row", classmethod(lambda cls, data: SimpleNamespace(cls=SimpleNamespace(CONFIG=ZendureSolarFlow.CONFIG))))
    f, *_ = make_flow(blemac, device)
    _, form = asyncio.run(f.async_step_reconfigure())
    k = keys(form["data_schema"])
    assert ("pairing" in k) is section and form["errors"] == {}
    if section:
        pairing = form["data_schema"].schema[k["pairing"]]
        assert set(keys(pairing.schema)) == {"wifi_ssid", "wifi_psw"} and pairing.options == {"collapsed": True}
        assert pairing.schema.schema[keys(pairing.schema)["wifi_psw"]] == ("selector", {"text": {"type": "password"}})


def test_a_network_name_pairs_the_running_device_once_and_stores_nothing_of_it() -> None:
    async def scenario() -> None:
        device = PairingDevice()
        f, sub, updates, reloaded = make_flow("AA:BB:CC:DD:EE:01", device)
        user_input = {"ip": "10.0.0.9", "blemac": "AA:BB:CC:DD:EE:01", "allow_control": True, "pairing": {"wifi_ssid": "home", "wifi_psw": "pw"}}
        kind, progress = await f.async_step_reconfigure(user_input)
        assert kind == "progress" and progress["step_id"] == "reconfigure" and progress["progress_action"] == "pair" and progress["progress_task"] is f._pairing
        await asyncio.sleep(0)
        assert await f.async_step_reconfigure() == ("progress", progress), "a call before the end shows the same task"
        assert updates == [{**sub.data, "ip": "10.0.0.9"}], "the network and its password are never stored"
        assert reloaded == [], "the reload waits until the pairing is over"
        device.gate.set()
        await f._pairing
        assert await f.async_step_reconfigure() == ("done", "paired")
        assert await f.async_step_paired() == "reconfigure_successful"
        assert device.calls == [("home", "pw")] and reloaded == ["entry"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("key", "error"), [(None, "pair_failed"), ("login", "pair_login")])
def test_a_failed_pairing_shows_the_form_again_with_the_error(key, error) -> None:
    async def scenario() -> None:
        # a pairing that stopped with a key shows the text of that reason, with the broker it is about
        device = PairingDevice(fail=RuntimeError("no answer over Bluetooth"))
        if key:
            device.fail.key = key
        f, *_ = make_flow("AA:BB:CC:DD:EE:01", device)
        await f.async_step_reconfigure({"ip": "10.0.0.2", "blemac": "AA:BB:CC:DD:EE:01", "allow_control": True, "pairing": {"wifi_ssid": "home"}})
        device.gate.set()
        await asyncio.wait([f._pairing])
        assert await f.async_step_reconfigure() == ("done", "paired")
        kind, form = await f.async_step_paired()
        assert kind == "form" and form["step_id"] == "reconfigure" and form["errors"] == {"base": error} and form["description_placeholders"]["broker"] == "10.0.0.5"
        assert device.calls == [("home", "")], "an open network has no password"
        assert await f.async_step_reconfigure({"ip": "10.0.0.2", "blemac": "AA:BB:CC:DD:EE:01", "allow_control": True}) == "reconfigure_successful", "the next save starts afresh"

    asyncio.run(scenario())


def test_a_network_name_without_a_running_device_shows_the_error() -> None:
    f, *_ = make_flow("AA:BB:CC:DD:EE:01")
    kind, form = asyncio.run(f.async_step_reconfigure({"ip": "10.0.0.2", "blemac": "AA:BB:CC:DD:EE:01", "allow_control": True, "pairing": {"wifi_ssid": "home", "wifi_psw": "pw"}}))
    assert kind == "form" and form["errors"] == {"base": "not_loaded"} and f._pairing is None


def test_without_a_network_name_nothing_is_paired() -> None:
    device = PairingDevice()
    f, sub, updates, _ = make_flow("AA:BB:CC:DD:EE:01", device)
    assert asyncio.run(f.async_step_reconfigure({"ip": "10.0.0.2", "blemac": "AA:BB:CC:DD:EE:01", "allow_control": True, "pairing": {}})) == "reconfigure_successful"
    assert device.calls == [] and f._pairing is None and updates == [dict(sub.data)]
