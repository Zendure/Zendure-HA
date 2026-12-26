"""Exercise HEMS confirmation and recovery through Home Assistant's options manager."""

import asyncio
from types import SimpleNamespace

import pytest
from helpers import subentry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.zendure_ha.const import DOMAIN, DistributionMode
from custom_components.zendure_ha.zendure.hems_account import (
    PRODUCT_KEY,
    Account,
    Binding,
    CheckError,
    Local,
)

TARGET = Local("TESTBATTERY1111", "device-a", PRODUCT_KEY)
PEER = Local("TESTBATTERY2222", "device-b", PRODUCT_KEY)
PIN = Binding(TARGET, PEER, 101, 102, 201, "22").pin()
PENDING = {"serial": TARGET.serial, "pin": PIN}
OWNER, PASSWORD, TOKEN = "owner@example.invalid", "offline-password", "offline-token"


@pytest.fixture
def hems(hass, hass_storage, monkeypatch) -> SimpleNamespace:  # noqa: ANN001
    for dep in ("recorder", "bluetooth", "network", "zeroconf"):
        hass.config.components.add(dep)
    devices = {}
    subs = []
    for local in (TARGET, PEER):
        data = {"sn": local.serial, "prodkey": local.product, "product": "solarflow2400ac+", "device_id": local.key}
        subs.append(subentry(data, local.key))
        devices[local.serial] = SimpleNamespace(
            sn=local.serial, device_key=local.key, prodkey=local.product, allow_control=True
        )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Zendure",
        unique_id="Zendure",
        version=2,
        minor_version=2,
        data={"distribution": {}, "zendure": {}},
        subentries_data=subs,
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    distribution = SimpleNamespace(mode=DistributionMode.OFF)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = SimpleNamespace(
        distribution=distribution, zendure=SimpleNamespace(devices=devices)
    )
    state = SimpleNamespace(
        options=hass.config_entries.options,
        entry=entry,
        storage=hass_storage,
        distribution=distribution,
        devices=devices,
        present=True,
        lost=False,
        sessions=[],
        verified=[],
        reads=[],
        writes=[],
        key=f"{DOMAIN}.hems.{entry.entry_id}",
    )

    async def login(self: Account, account: str, password: str) -> None:
        assert (account, password) == (OWNER, PASSWORD)
        self._token = TOKEN
        state.sessions.append(self)

    async def verify(self: Account, local: Local, peer: Local, expected: dict | None = None) -> Binding:
        state.verified.append((local, peer, expected))
        self.binding = Binding(local, peer, 101, 102, 201, "22")
        self._present = state.present
        return self.binding

    async def member(self: Account) -> bool:
        state.reads.append(state.present)
        self._present = state.present
        return state.present

    async def change(self: Account, joining: bool) -> None:
        assert state.storage[state.key]["data"] == PENDING
        state.writes.append((self.binding.local, joining))
        state.present = joining
        if state.lost:
            raise CheckError("network")

    monkeypatch.setattr(Account, "login", login)
    monkeypatch.setattr(Account, "verify", verify)
    monkeypatch.setattr(Account, "member", member)
    monkeypatch.setattr(Account, "change", change)
    return state


def _private(hems: SimpleNamespace, result: dict) -> None:
    entry = hems.entry
    saved = (entry.data, entry.options, [sub.data for sub in entry.subentries.values()], hems.storage)
    for secret in (OWNER, PASSWORD, TOKEN):
        assert secret not in repr((result, saved))


async def _check(hems: SimpleNamespace, *, consent: bool = True) -> dict:
    result = await hems.options.async_init(hems.entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    data = {"device": TARGET.serial, "account": OWNER, "password": PASSWORD, "consent": consent}
    result = await hems.options.async_configure(result["flow_id"], data)
    _private(hems, result)
    return result


async def _finish(hems: SimpleNamespace, step: dict, *, confirm: bool = True) -> str:
    result = await hems.options.async_configure(step["flow_id"], {"confirm": confirm})
    _private(hems, result)
    assert result["type"] is FlowResultType.ABORT
    assert all(session._token is None for session in hems.sessions)
    return result["reason"]


async def test_without_consent_never_signs_in(hems: SimpleNamespace) -> None:
    result = await _check(hems, consent=False)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "cancelled"
    assert not hems.sessions and not hems.writes


async def test_read_only_check_never_changes_membership(hems: SimpleNamespace) -> None:
    step = await _check(hems)
    assert step["step_id"] == "leave"
    assert hems.verified == [(TARGET, PEER, None)]
    assert not hems.writes
    assert await _finish(hems, step, confirm=False) == "cancelled"
    assert not hems.writes and hems.key not in hems.storage


@pytest.mark.parametrize("lost", [False, True])
async def test_round_trip_in_fresh_flows_with_readback(hems: SimpleNamespace, lost: bool) -> None:
    hems.lost = lost
    leave = await _check(hems)
    assert leave["step_id"] == "leave"
    assert await _finish(hems, leave) == "left"
    assert hems.writes == [(TARGET, False)] and hems.reads[-1] is False
    assert hems.storage[hems.key]["data"] == PENDING

    join = await _check(hems)
    assert join["step_id"] == "join"
    assert hems.verified == [(TARGET, PEER, None), (TARGET, PEER, PIN)]
    assert hems.sessions[0] is not hems.sessions[1]
    assert await _finish(hems, join) == "joined"
    assert hems.writes == [(TARGET, False), (TARGET, True)] and hems.reads[-1] is True
    assert hems.key not in hems.storage
    assert not hems.entry.options


async def test_active_distribution_blocks_release(hems: SimpleNamespace) -> None:
    step = await _check(hems)
    hems.distribution.mode = DistributionMode.MANUAL
    assert await _finish(hems, step) == "check_failed"
    assert not hems.writes


async def test_stale_membership_blocks_release(hems: SimpleNamespace) -> None:
    step = await _check(hems)
    hems.present = False
    assert await _finish(hems, step) == "check_failed"
    assert not hems.writes


async def test_distribution_already_running_refuses_before_login(hems: SimpleNamespace) -> None:
    hems.distribution.mode = DistributionMode.SMART
    result = await hems.options.async_init(hems.entry.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unsupported"
    assert not hems.sessions and not hems.writes


async def test_cancelled_return_retains_pin_until_manual_rejoin_is_verified(hems: SimpleNamespace) -> None:
    assert await _finish(hems, await _check(hems)) == "left"
    join = await _check(hems)
    assert join["step_id"] == "join"
    assert await _finish(hems, join, confirm=False) == "cancelled"
    assert hems.storage[hems.key]["data"] == PENDING

    hems.present = True
    result = await _check(hems)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_joined"
    assert hems.verified[-1] == (TARGET, PEER, PIN)
    assert hems.writes == [(TARGET, False)] and hems.key not in hems.storage


async def test_unwritten_recovery_record_blocks_release(hems, monkeypatch):
    from homeassistant.helpers.storage import Store

    async def dropped(self, data):
        pass

    step = await _check(hems)
    monkeypatch.setattr(Store, "async_save", dropped)
    assert await _finish(hems, step) == "check_failed"
    assert not hems.writes and hems.key not in hems.storage


async def test_aborting_check_forgets_account_and_allows_new_flow(hems):
    first = await _check(hems)
    hems.options.async_abort(first["flow_id"])
    assert hems.sessions[0]._token is None
    assert await _finish(hems, await _check(hems), confirm=False) == "cancelled"
    assert not hems.writes


async def test_changed_identity_cannot_issue_a_command(hems):
    step = await _check(hems)
    hems.devices[PEER.serial].device_key = "replacement"
    assert await _finish(hems, step) == "check_failed"
    assert not hems.writes and hems.key not in hems.storage


async def test_session_cannot_change_another_device_during_confirmation(hems):
    step = await _check(hems)
    result = await hems.options.async_init(hems.entry.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "busy"
    assert len(hems.sessions) == 1
    assert await _finish(hems, step, confirm=False) == "cancelled"
    assert not hems.writes


@pytest.mark.parametrize("joining", [False, True], ids=["already_joined", "join"])
@pytest.mark.parametrize("fault", ["membership", "session", "device", "distribution", "record"])
async def test_uncertain_return_keeps_recovery_record(hems, monkeypatch, joining, fault):
    # A lost response can leave the first view of a returned device out of date.
    hems.lost = True
    assert await _finish(hems, await _check(hems)) == "left"
    saved = PENDING
    member = Account.member
    confirmations = 0

    async def interrupted(self):
        nonlocal confirmations, saved
        if hems.present:
            confirmations += 1
            # In a fresh check, verify() has already supplied the first view.
            if confirmations == (2 if joining else 1):
                if fault == "membership":
                    hems.present = False
                elif fault == "session":
                    raise CheckError("session")
                elif fault == "device":
                    hems.devices[PEER.serial].device_key = "replacement"
                elif fault == "distribution":
                    hems.distribution.mode = DistributionMode.SMART
                elif fault == "record":
                    saved = {"serial": TARGET.serial, "pin": {**PIN, "system": 202}}
                    hems.storage[hems.key]["data"] = saved
        return await member(self)

    monkeypatch.setattr(Account, "member", interrupted)
    if joining:
        reason = await _finish(hems, await _check(hems))
    else:
        hems.present = True
        reason = (await _check(hems))["reason"]
    assert reason == "uncertain"
    assert hems.storage[hems.key]["data"] == saved
    assert hems.writes == ([(TARGET, False), (TARGET, True)] if joining else [(TARGET, False)])
    assert all(session._token is None for session in hems.sessions)


async def test_interrupted_release_allows_fresh_recovery_without_repeating_leave(hems, monkeypatch):
    leave = await _check(hems)
    change = Account.change

    async def interrupted(self, joining):
        await change(self, joining)
        raise asyncio.CancelledError

    monkeypatch.setattr(Account, "change", interrupted)
    try:
        with pytest.raises(asyncio.CancelledError):
            await _finish(hems, leave)
        assert hems.storage[hems.key]["data"] == PENDING
        assert hems.sessions[0]._token is None
        monkeypatch.setattr(Account, "change", change)
        join = await _check(hems)
        assert join["step_id"] == "join" and hems.verified[-1] == (TARGET, PEER, PIN)
        assert await _finish(hems, join) == "joined"
        assert hems.writes == [(TARGET, False), (TARGET, True)]
        assert hems.key not in hems.storage
    finally:
        hems.options.async_abort(leave["flow_id"])


async def test_interrupted_owner_check_does_not_block_the_next_recovery(hems, monkeypatch):
    assert await _finish(hems, await _check(hems)) == "left"
    first = await hems.options.async_init(hems.entry.entry_id)
    data = {"device": TARGET.serial, "account": OWNER, "password": PASSWORD, "consent": True}

    async def interrupted(*args):
        raise asyncio.CancelledError

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Account, "verify", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await hems.options.async_configure(first["flow_id"], data)
        assert hems.sessions[-1]._token is None
        assert hems.storage[hems.key]["data"] == PENDING
        assert await _finish(hems, await _check(hems)) == "joined"
        assert hems.writes == [(TARGET, False), (TARGET, True)]
    finally:
        hems.options.async_abort(first["flow_id"])
