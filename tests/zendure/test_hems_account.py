"""Offline tests for the HEMS owner session and its two independent readbacks."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from custom_components.zendure_ha.zendure import hems_account as api

LOCAL = api.Local("TESTALPHAXYZ", "key-alpha", "5fG27j")
PEER = api.Local("TESTBRAVOXYZ", "key-bravo", "5fG27j")
PIN = {"device": 101, "other": 102, "system": 201, "product_type": "22"}


class Cloud:
    """Serve synthetic JSON through the real request validation path."""

    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = None
        self.login = {"serverNodeUrl": api.ORIGIN, "accessToken": "fixture-token"}
        self.owned = [
            {"id": "101", "deviceKey": LOCAL.key, "productKey": LOCAL.product, "productType": 22},
            {"id": 102, "deviceKey": PEER.key, "productKey": PEER.product, "productType": 22},
        ]
        self.detail = {
            "deviceId": 101,
            "snNumber": LOCAL.serial,
            "deviceKey": LOCAL.key,
            "productKey": LOCAL.product,
            "productType": "22",
            "onlineFlag": "00601",
            "hemsId": 201,
        }
        self.peer_detail = dict(self.detail, deviceId=102, deviceKey=PEER.key, snNumber=PEER.serial)
        self.homes = [{"id": 201}]
        self.target = dict(self.detail, deviceType=3)
        self.peer = {"deviceId": 102, "deviceKey": PEER.key, "productKey": PEER.product, "deviceType": 3}
        self.system = {"id": 201, "deviceList": [self.peer, self.target], "checkMode": 12, "modeType": 12, "runOffline": 0}
        self.data = {
            api.LOGIN: self.login,
            api.OWN: self.owned,
            api.DETAIL: {101: self.detail, 102: self.peer_detail},
            api.SYSTEMS: {"records": self.homes},
            api.SYSTEM: self.system,
            api.LEAVE: None,
            api.JOIN: None,
        }

    def detach(self):
        self.detail["hemsId"] = None
        self.system["deviceList"].remove(self.target)

    @asynccontextmanager
    async def session(self, **options):
        assert options["trust_env"] is False
        assert isinstance(options["cookie_jar"], api.aiohttp.DummyCookieJar)
        yield self

    @asynccontextmanager
    async def post(self, url, *, json, headers, allow_redirects):
        assert allow_redirects is False
        self.calls.append((url, json, headers))
        if isinstance(self.body, BaseException):
            raise self.body
        self.content = self
        yield self

    async def iter_chunked(self, size):
        url, body, _ = self.calls[-1]
        path = url.split("/", 4)[4]
        data = self.data[path][body["deviceId"]] if path == api.DETAIL else self.data[path]
        raw = self.body if self.body is not None else json.dumps({"code": 200, "data": data}).encode()
        for i in range(0, len(raw), size):
            yield raw[i : i + size]


@pytest.fixture(autouse=True)
def cloud(monkeypatch):
    cloud = Cloud()
    monkeypatch.setattr(api.aiohttp, "ClientSession", cloud.session)
    monkeypatch.setattr(api, "_public_headers", lambda path, timestamp: {"sign": "mock"})
    return cloud


async def login():
    account = api.Account()
    await account.login(" fixture ", "dummy")
    return account


@pytest.mark.parametrize("region", ["eu", "as", "v2"])
@pytest.mark.parametrize("slash", ["", "/"])
async def test_read_only_check_and_session_isolation(cloud, region, slash):
    base = f"https://app.zendure.tech/{region}/"
    cloud.login["serverNodeUrl"] = base[:-1] + slash
    account = await login()
    binding = await account.verify(LOCAL, PEER)
    assert binding is account.binding
    assert (binding.local, binding.peer) == (LOCAL, PEER)
    assert account.present is True
    assert binding.pin() == dict(PIN, plan=[12, 12, 0])
    assert cloud.calls[0] == (
        "https://app.zendure.tech/v2/auth/app/token",
        {"account": "fixture", "password": "dummy", "appType": "Android", "grantType": "password", "tenantId": ""},
        {"sign": "mock"},
    )
    assert [(url, body) for url, body, _ in cloud.calls[1:]] == [
        (base + api.OWN, None),
        (base + api.DETAIL, {"deviceId": 101}),
        (base + api.DETAIL, {"deviceId": 102}),
        (base + api.SYSTEMS, {"pageNum": 1, "pageSize": 50}),
        (base + api.SYSTEM, {"id": 201}),
    ]
    assert all(headers["Blade-Auth"] == "bearer fixture-token" for _, _, headers in cloud.calls[1:])
    account.clear()
    assert account.binding is account._token is account._base is account.present is None
    with pytest.raises(api.CheckError):
        await account.change(False)
    assert len(cloud.calls) == 6


@pytest.mark.parametrize(
    "node",
    [
        "https://app.zendure.tech.example/eu",
        "http://app.zendure.tech/as",
        "https://app.zendure.tech/eu/../v2",
        "https://app.zendure.tech/as?query",
        "https://app.zendure.tech/unknown",
        "https://app.zendure.tech@invalid.example/eu/",
        None,
        [],
    ],
)
async def test_unrecognised_region_cannot_receive_token(cloud, node):
    cloud.login["serverNodeUrl"] = node
    account = api.Account()
    with pytest.raises(api.CheckError, match="^region$"):
        await account.login("fixture", "dummy")
    with pytest.raises(api.CheckError, match="^session$"):
        await account.verify(LOCAL, PEER)
    assert account._token is account._base is None
    assert len(cloud.calls) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (307, None),
        (403, None),
        (503, None),
        (200, b"not json"),
        pytest.param(200, b" " * 2_000_001, id="oversize"),
        (200, b'{"code":"200"}'),
        (200, b'{"code":200.0}'),
        (200, b'{"code":200,"success":false}'),
        (200, b'{"code":400,"msg":"fixture"}'),
        (200, TimeoutError("fixture")),
    ],
)
async def test_bad_responses_are_sanitised_and_never_retried(cloud, status, body):
    cloud.status, cloud.body = status, body
    if isinstance(body, bytes) and body.startswith(b"{"):
        cloud.body = json.dumps(dict(json.loads(body), data=cloud.login)).encode()
    with pytest.raises(api.CheckError, match="^(session|network|response)$"):
        await login()
    assert len(cloud.calls) == 1


async def test_invalid_token_and_cancelled_login(cloud):
    cloud.login["accessToken"] = "invalid\r\nheader"
    with pytest.raises(api.CheckError, match="^session$"):
        await login()
    cloud.body = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await login()


@pytest.mark.parametrize(
    "peer",
    [
        LOCAL,
        replace(PEER, serial=LOCAL.serial),
        replace(PEER, key=LOCAL.key),
        replace(PEER, key=" "),
        replace(PEER, serial="short"),
        replace(PEER, serial="x" * 49),
        replace(PEER, serial="invalid!"),
        replace(PEER, product="other"),
    ],
)
async def test_invalid_local_pair_stops_before_reads(cloud, peer):
    with pytest.raises(api.CheckError, match="^(identity|local)$"):
        await api.Account().verify(LOCAL, peer)
    assert not cloud.calls


@pytest.mark.parametrize(
    "modify",
    [
        lambda c: c.owned.pop(),
        lambda c: c.owned.append(c.owned[0]),
        lambda c: c.owned[1].update(id=101),
        lambda c: c.owned[1].update(productType=23),
        lambda c: c.owned[0].update(isShare=True),
        lambda c: c.owned[0].update(productKey="other"),
        lambda c: c.detail.pop("snNumber"),
        lambda c: c.detail.update(snNumber="OTHERALPHAXYZ"),
        lambda c: c.detail.update(onlineFlag="unknown"),
        lambda c: c.detail.update(hemsId=None),
        lambda c: c.homes[0].update(hemsShareFlag=1),
        lambda c: c.homes.extend({"id": n} for n in range(49)),
        lambda c: c.data[api.SYSTEMS].update(total=2),
        lambda c: c.homes.append({"id": "201"}),
        lambda c: c.system.update(id=202),
        lambda c: c.system.update(energys=[c.peer]),
        lambda c: c.system["deviceList"].append(c.target),
        lambda c: c.target.update(deviceType=2),
        lambda c: c.peer.update(deviceKey="wrong"),
        lambda c: c.peer.update(productType=23),
        lambda c: c.peer.update(hemsId=202),
    ],
)
async def test_incomplete_or_conflicting_verification_cannot_enable_writes(cloud, modify):
    modify(cloud)
    account = await login()
    with pytest.raises(api.CheckError):
        await account.verify(LOCAL, PEER)
    assert account.binding is None
    with pytest.raises(api.CheckError):
        await account.change(True)
    assert all(not url.endswith((api.JOIN, api.LEAVE)) for url, _, _ in cloud.calls)


async def test_bound_requests_and_independent_confirmation(cloud):
    account = await login()
    await account.verify(LOCAL, PEER)
    with pytest.raises(api.CheckError):
        await account._request(api.LEAVE, {"deviceId": 102, "hemsId": 201})
    await account.change(False)
    assert await account.member() is True  # an accepted request can precede a state change
    cloud.detail["hemsId"] = None
    with pytest.raises(api.CheckError):
        await account.member()  # system still lists the target
    cloud.system.pop("deviceList")
    cloud.system["energys"] = [cloud.peer]
    assert await account.member() is False
    await account.change(True)
    assert await account.member() is False
    cloud.detail["hemsId"] = 201
    cloud.system["energys"].append(cloud.target)
    assert await account.member() is True
    assert [(url, body) for url, body, _ in cloud.calls if url.endswith((api.LEAVE, api.JOIN))] == [
        (api.ORIGIN + "hems/device/delete", {"deviceId": 101, "hemsId": 201}),
        (api.ORIGIN + "hems/device/save", {"deviceId": 101, "hemsId": 201, "productType": "22", "deviceType": 3}),
    ]


async def test_lost_leave_reply_requires_readback_and_never_repeats(cloud):
    account = await login()
    await account.verify(LOCAL, PEER)
    with pytest.raises(api.CheckError):
        await account.change(True)
    cloud.body = TimeoutError("fixture")
    with pytest.raises(api.CheckError, match="^network$"):
        await account.change(False)
    cloud.body = None
    with pytest.raises(api.CheckError):
        await account.change(True)
    assert await account.member() is True
    with pytest.raises(api.CheckError):
        await account.change(False)
    cloud.detach()
    assert await account.member() is False
    await account.change(True)
    assert await account.member() is False
    with pytest.raises(api.CheckError):
        await account.change(True)
    writes = [url for url, _, _ in cloud.calls if url.endswith((api.LEAVE, api.JOIN))]
    assert writes == [api.ORIGIN + api.LEAVE, api.ORIGIN + api.JOIN]


@pytest.mark.parametrize(
    "modify",
    [
        lambda c: c.detail.pop("hemsId"),
        lambda c: c.detail.update(hemsId=0),
        lambda c: c.detail.update(hemsId=False),
        lambda c: c.detail.update(hemsId=202),
        lambda c: c.system["deviceList"].clear(),
        lambda c: c.peer.update(isShared=True),
        lambda c: c.peer_detail.update(onlineFlag="unknown"),
        lambda c: c.peer_detail.update(hemsId=None),
        lambda c: c.system["deviceList"].append({"deviceId": "101"}),
        lambda c: c.system["deviceList"].append({"deviceKey": LOCAL.key}),
        lambda c: c.system["deviceList"].append({"snNumber": LOCAL.serial}),
    ],
)
async def test_ambiguous_absence_is_never_confirmed(cloud, modify):
    account = await login()
    await account.verify(LOCAL, PEER)
    await account.change(False)
    cloud.detach()
    assert await account.member() is False
    modify(cloud)
    with pytest.raises(api.CheckError):
        await account.member()
    assert account.present is None
    with pytest.raises(api.CheckError):
        await account.change(True)
    assert all(not url.endswith(api.JOIN) for url, _, _ in cloud.calls)


async def test_fresh_login_can_only_rejoin_pinned_pair_after_readback(cloud):
    release = await login()
    saved = json.loads(json.dumps((await release.verify(LOCAL, PEER)).pin()))
    await release.change(False)
    cloud.detach()
    assert await release.member() is False
    release.clear()

    restore = await login()
    await restore.verify(LOCAL, PEER, saved)
    assert restore.present is False
    with pytest.raises(api.CheckError):
        await restore.change(True)
    assert await restore.member() is False
    await restore.change(True)
    assert restore.present is None
    cloud.detail["hemsId"] = 201
    cloud.system["deviceList"].append(cloud.target)
    assert await restore.member() is True
    with pytest.raises(api.CheckError):
        await restore.change(False)

    already_back = await login()
    await already_back.verify(LOCAL, PEER, saved)
    assert await already_back.member() is True
    with pytest.raises(api.CheckError):
        await already_back.change(False)
    writes = [url for url, _, _ in cloud.calls if url.endswith((api.LEAVE, api.JOIN))]
    assert writes == [api.ORIGIN + api.LEAVE, api.ORIGIN + api.JOIN]


@pytest.mark.parametrize(
    "modify",
    [
        lambda c: c.peer_detail.update(snNumber="OTHERBRAVOXYZ"),
        lambda c: c.peer_detail.update(productType="23"),
        lambda c: c.peer_detail.update(hemsId=202),
        lambda c: c.detail.pop("hemsId"),
        lambda c: c.system["deviceList"].append(c.target),
    ],
)
async def test_recovery_requires_original_pair_and_explicit_absence(cloud, modify):
    cloud.detach()
    modify(cloud)
    account = await login()
    with pytest.raises(api.CheckError):
        await account.verify(LOCAL, PEER, PIN)
    assert account.binding is account.present is None


async def test_recovery_rejects_unpinned_or_mismatched_absence(cloud):
    cloud.detach()
    account = await login()
    for expected in (None, {}, dict(PIN, system=202), dict(PIN, other=101), dict(PIN, device=101.0)):
        with pytest.raises(api.CheckError):
            await account.verify(LOCAL, PEER, expected)
    assert account.binding is account.present is None


@pytest.mark.parametrize("change", [
    {"checkMode": 11}, {"modeType": 11}, {"runOffline": 1}, {"checkMode": True},
    {"modeType": None}, {"cached": True}, {"stale": 1}, {"share": 1},
])
async def test_plan_change_before_release_disarms_write(cloud, change):
    cloud.system.update(checkMode=12, modeType="12", runOffline=False)
    account = await login()
    await account.verify(LOCAL, PEER)
    cloud.system.update(change)
    with pytest.raises(api.CheckError):
        await account.member()
    with pytest.raises(api.CheckError):
        await account.change(False)
    assert not any(url.endswith(api.LEAVE) for url, _, _ in cloud.calls)


async def test_fresh_session_restores_membership_but_cannot_claim_a_different_plan(cloud):
    cloud.system.update(checkMode="12", modeType=12, runOffline=0)
    release = await login()
    pin = json.loads(json.dumps((await release.verify(LOCAL, PEER)).pin()))
    await release.change(False)
    cloud.detach()
    release.clear()
    # A new selection while detached must not strand the device or be overwritten.
    cloud.system.update(checkMode=11, modeType=11)
    restore = await login()
    await restore.verify(LOCAL, PEER, pin)
    assert await restore.member() is False
    await restore.change(True)
    cloud.detail["hemsId"] = 201
    cloud.system["deviceList"].append(cloud.target)
    with pytest.raises(api.CheckError):
        await restore.member()
    assert restore.present is None
    with pytest.raises(api.CheckError):
        await restore.change(True)
    with pytest.raises(api.CheckError):
        await (await login()).verify(LOCAL, PEER, pin)
    cloud.system.update(checkMode=12, modeType="12", runOffline="0")
    assert await restore.member() is True
    assert [body for url, body, _ in cloud.calls if url.endswith(api.JOIN)] == [
        {"deviceId": 101, "hemsId": 201, "deviceType": 3, "productType": "22"}
    ]


async def test_no_release_without_a_baseline_but_legacy_pin_can_still_restore(cloud):
    cloud.system.pop("checkMode", None)
    account = await login()
    with pytest.raises(api.CheckError):
        await account.verify(LOCAL, PEER)
    cloud.detach()
    legacy = await login()
    await legacy.verify(LOCAL, PEER, PIN)
    assert await legacy.member() is False
    await legacy.change(True)
    cloud.detail["hemsId"] = 201
    cloud.system["deviceList"].append(cloud.target)
    assert await legacy.member() is True


@pytest.mark.parametrize("plan", [[12, 12, False], [12, 12], [12, 12, 0.0], None, [12, True, 0]])
async def test_corrupt_plan_pin_never_authorises_a_return(cloud, plan):
    cloud.detach()
    account = await login()
    with pytest.raises(api.CheckError):
        await account.verify(LOCAL, PEER, dict(PIN, plan=plan))
    with pytest.raises(api.CheckError):
        await account.change(True)
