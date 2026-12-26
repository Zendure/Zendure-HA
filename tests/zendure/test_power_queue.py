"""Offline recovery must not replay a superseded SolarFlow setpoint."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.coordinator import Coordinator
from custom_components.zendure_ha.zendure import solarflow
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.solarflow import _limits
from test_zendure import FakeSession, make_device


@pytest.fixture
async def device(monkeypatch):
    recorder = AsyncMock()
    recorder.async_add_executor_job.return_value = 0
    monkeypatch.setattr(solarflow, "get_instance", lambda hass: recorder)
    d = make_device()
    d.connection = ConnectionType.ZENSDK
    # The previous report expires between enqueue and the first device-loop round.
    d._msg_update = 0

    async def recover() -> None:
        d.connection = ConnectionType.ZENSDK
        d._msg_update = time.time()

    d.cmd_recover = AsyncMock(side_effect=recover)
    d.cmd_zensdk = AsyncMock()
    d.cmd_ble = AsyncMock()
    try:
        yield d
    finally:
        d.unload()
        await asyncio.gather(d.device_task, return_exceptions=True)


@pytest.mark.parametrize("transport", [ConnectionType.ZENSDK, ConnectionType.BLE])
@pytest.mark.parametrize("watts", [-1400, 700])
async def test_stop_wins_over_pre_recovery_power(device, transport, watts) -> None:
    async def recover() -> None:
        device.connection = transport
        device._msg_update = time.time()

    device.cmd_recover.side_effect = recover
    device.power(watts, DistributionMode.MANUAL)
    device.power_off()
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    device.cmd_recover.assert_awaited_once()
    send = device.cmd_zensdk if transport == ConnectionType.ZENSDK else device.cmd_ble
    assert send.await_args_list == [call(_limits(0))]


async def test_power_off_during_recovery_invalidates_pending_start(device) -> None:
    async def recover() -> None:
        # While offline, power_off changes the target but cannot enqueue a command.
        device.power_off()
        device.connection = ConnectionType.ZENSDK
        device._msg_update = time.time()

    device.cmd_recover.side_effect = recover
    device.power(-1400, DistributionMode.MANUAL)
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    device.cmd_zensdk.assert_not_awaited()


async def test_stop_precedes_hems_release_on_recovery(device) -> None:
    device.hems_state = True
    device.power_off()
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    assert device.cmd_zensdk.await_args_list == [call(_limits(0)), call({"properties": {"hemsState": 0}})]


async def test_recovery_keeps_current_power_and_other_writes(device) -> None:
    device.power(-900, DistributionMode.MANUAL)
    device.properties_write({"minSoc": 150})
    device.properties_write({"lampSwitch": 0})
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    assert device.cmd_zensdk.await_args_list == [call(_limits(-900)), call({"properties": {"minSoc": 150}}), call({"properties": {"lampSwitch": 0}})]


async def test_recovery_does_not_start_power_on_silent_ble(device) -> None:
    async def connect_without_report() -> None:
        if device.cmd_recover.await_count == 1:
            device.connection = ConnectionType.BLE

    device.cmd_recover.side_effect = connect_without_report
    device.power(-900, DistributionMode.MANUAL)
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    device.cmd_recover.assert_awaited_once()
    device.cmd_ble.assert_not_awaited()


async def test_recovery_failure_leaves_no_power_retry(device) -> None:
    device.cmd_recover.side_effect = None
    device.power(-900, DistributionMode.MANUAL)
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    device.cmd_recover.assert_awaited_once()
    device.cmd_ble.assert_not_awaited()
    device.cmd_zensdk.assert_not_awaited()


async def test_reconnected_http_only_posts_stop(monkeypatch, device) -> None:
    # Exercise the actual recovery GET, write body and readback on an in-memory session.
    session = FakeSession({"sn": device.sn, "properties": {"outputHomePower": 0, "gridInputPower": 0}})
    monkeypatch.setattr(solarflow, "async_get_clientsession", lambda hass: session)
    del device.cmd_recover, device.cmd_zensdk
    device.ip = "192.0.2.1"
    device.power(-1400, DistributionMode.MANUAL)
    device.power_off()
    await asyncio.wait_for(device.device_queue.join(), timeout=1)
    assert [json.loads(body)["properties"] for _, body in session.posts] == [_limits(0)["properties"]]


def fail_one_readback(monkeypatch, device, *, enqueue_stop=False):
    failed = asyncio.Event()

    class Session(FakeSession):
        def get(self, *args, **kwargs):
            if not failed.is_set():
                if enqueue_stop:
                    device.power_off()
                failed.set()
                raise OSError("lost readback")
            return super().get(*args, **kwargs)

    session = Session({"sn": device.sn, "properties": {"outputHomePower": 0, "gridInputPower": 0}})
    monkeypatch.setattr(solarflow, "async_get_clientsession", lambda hass: session)
    del device.cmd_zensdk
    device._msg_update = time.time()
    return failed, session


@pytest.mark.parametrize("trigger", ["queued", "backoff", "unload", "setpoint"])
async def test_stop_is_not_held_by_the_poll_backoff(monkeypatch, device, trigger) -> None:
    # The post succeeds but its readback fails. An unload waits only five
    # seconds for a queued stop and HEMS release before cancelling the loop.
    failed, session = fail_one_readback(monkeypatch, device, enqueue_stop=trigger == "queued")
    device.hems_state = True
    watts = 900 if trigger == "setpoint" else -1400
    device.power(watts, DistributionMode.MANUAL)
    await asyncio.wait_for(failed.wait(), timeout=1)
    if trigger == "unload":
        controller = SimpleNamespace(
            _store_save=AsyncMock(), _browser=None, _unsubs=[], _p1_unsubs=[], _track_unsubs=[],
            devices=[device], distribution=SimpleNamespace(devices=[device]), zendure=AsyncMock(),
        )
        await Coordinator.unload(controller)
        await asyncio.gather(device.device_task, return_exceptions=True)
        assert device.device_task.cancelled()
    elif trigger == "setpoint":
        device.power_since = 0  # the normal hold on a setpoint has expired
        device.power(0, DistributionMode.MANUAL)
    elif trigger == "backoff":
        device.power_off()

    expected = [_limits(watts)["properties"], _limits(0)["properties"]]
    if trigger != "setpoint":
        expected.append({"hemsState": 0})
    if trigger != "unload":
        await asyncio.wait_for(device.device_queue.join(), timeout=1)
    assert [json.loads(body)["properties"] for _, body in session.posts] == expected


async def test_unload_cancellation_wins_over_simultaneous_wakeup(monkeypatch, device) -> None:
    failed, session = fail_one_readback(monkeypatch, device)
    device.power(-1400, DistributionMode.MANUAL)
    await asyncio.wait_for(failed.wait(), timeout=1)
    device.power_off()
    device.unload()
    await asyncio.wait_for(asyncio.gather(device.device_task, return_exceptions=True), timeout=1)
    assert device.device_task.cancelled()
    assert len(session.posts) == 1


async def test_failed_stop_keeps_its_own_backoff_and_cancellation(monkeypatch, device) -> None:
    failed = asyncio.Event()
    posts = []

    class Session:
        def post(self, url, data, **kwargs):
            posts.append(json.loads(data)["properties"])
            failed.set()
            raise OSError("write unavailable")

    monkeypatch.setattr(solarflow, "async_get_clientsession", lambda hass: Session())
    del device.cmd_zensdk
    device._msg_update = time.time()
    device.hems_state = True
    device.power_off()
    await asyncio.wait_for(failed.wait(), timeout=1)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(device.device_queue.join(), timeout=0.05)
    device.unload()
    await asyncio.gather(device.device_task, return_exceptions=True)
    assert device.device_task.cancelled()
    assert posts == [_limits(0)["properties"]]
