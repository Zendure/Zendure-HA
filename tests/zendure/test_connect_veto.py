"""Exercise a queued SolarFlow power command across a real HTTP connection wait."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, TCPConnector, TraceConfig, web
from aiohttp.test_utils import TestServer

from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.zendure import solarflow
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.solarflow import _limits
from test_zendure import make_device


@pytest.mark.parametrize("watts", [-1400, 900])
@pytest.mark.parametrize("reconnect", [True, False])
@pytest.mark.parametrize("case", ["stop", "double_stop", "after_apply", "grid_loss", "valid"])
async def test_stop_during_start_connection(monkeypatch, reconnect, watts, case) -> None:
    writes, silence = [], []
    reports = 0
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def post(request):
        body = await request.json()
        assert body["sn"] == device.sn
        writes.append(body["properties"])
        silence.append(device._silent)
        if case == "after_apply" and len(writes) == 1:
            waiting.set()
            await release.wait()
        return web.json_response({})

    async def get(request):
        nonlocal reports
        reports += 1
        return web.json_response({"sn": device.sn, "properties": {"outputHomePower": 0, "gridInputPower": 0}})

    async def at_connection(session, context, params):
        # Recovery makes one GET before the first POST. Force a fresh socket for each.
        if case != "after_apply" and reports == int(reconnect) and not waiting.is_set():
            waiting.set()
            await release.wait()

    app = web.Application()
    app.router.add_post("/properties/write", post)
    app.router.add_get("/properties/report", get)
    trace = TraceConfig()
    trace.on_connection_create_start.append(at_connection)
    async with TestServer(app, host="127.0.0.1") as server, ClientSession(
        trust_env=False, connector=TCPConnector(force_close=True), trace_configs=[trace]
    ) as client:
        recorder = AsyncMock()
        recorder.async_add_executor_job.return_value = 0
        monkeypatch.setattr(solarflow, "get_instance", lambda hass: recorder)
        monkeypatch.setattr(solarflow, "async_get_clientsession", lambda hass: client)
        device = make_device()
        device.ip = f"127.0.0.1:{server.port}"
        device.connection = ConnectionType.ZENSDK
        device._msg_update = 0 if reconnect else time.time()
        device.hems_state = True
        start, stop = _limits(watts)["properties"], _limits(0)["properties"]
        try:
            device.power(watts, DistributionMode.MANUAL)
            await asyncio.wait_for(waiting.wait(), timeout=1)
            assert reports == int(reconnect)
            assert writes == ([start] if case == "after_apply" else [])
            if case == "grid_loss":
                device.grid_state = 0
                expected = []
            elif case == "valid":
                expected = [start]
            else:
                device.power_off()
                assert device.power_setpoint == 0
                expected = [stop, {"hemsState": 0}]
                if case == "double_stop":
                    device.power_off()
                    expected.append(stop)
                if case == "after_apply":
                    await asyncio.sleep(0)
                    assert writes == [start]
                    expected.insert(0, start)
            release.set()
            await asyncio.wait_for(device.device_queue.join(), timeout=2)
            assert writes == expected
            assert device._silent == 0 and not any(silence)
            assert reports == int(reconnect) + len(writes)
        finally:
            release.set()
            device.unload()
            await asyncio.gather(device.device_task, return_exceptions=True)
