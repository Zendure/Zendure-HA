"""A setup that fails after the driver connected stops the driver: the broker it opened must not outlive the failed setup."""

from types import SimpleNamespace

import pytest

from custom_components.zendure_ha import async_setup_entry


def module_with(calls: list, fail: bool) -> SimpleNamespace:
    class Coordinator:
        def __init__(self, hass, entry) -> None:
            self.zendure = SimpleNamespace(unload=self.driver_unload)

        async def async_setup(self) -> None:
            calls.append("setup")
            if fail:
                raise RuntimeError("the setup fails after the broker started")

        async def driver_unload(self) -> None:
            calls.append("driver unload")

    return SimpleNamespace(Coordinator=Coordinator)


def hass_with(module: SimpleNamespace) -> SimpleNamespace:
    async def import_module(_func, *_args):
        return module

    async def forward(_entry, _platforms):
        return None

    return SimpleNamespace(data={}, async_add_import_executor_job=import_module, config_entries=SimpleNamespace(async_forward_entry_setups=forward))


async def test_a_failed_setup_stops_the_driver_it_started() -> None:
    calls: list[str] = []
    hass = hass_with(module_with(calls, fail=True))
    with pytest.raises(RuntimeError):
        await async_setup_entry(hass, SimpleNamespace(entry_id="entry"))
    assert calls == ["setup", "driver unload"]
    assert hass.data == {}


async def test_a_setup_that_works_keeps_the_driver_running() -> None:
    calls: list[str] = []
    hass = hass_with(module_with(calls, fail=False))
    assert await async_setup_entry(hass, SimpleNamespace(entry_id="entry"))
    assert calls == ["setup"]
    assert "entry" in hass.data["zendure_ha"]
