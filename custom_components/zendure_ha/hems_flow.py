"""Explicit, owner-verified changes to the Zendure app's Add to HEMS setting."""

from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import selector
from homeassistant.helpers.storage import Store

from .const import DOMAIN, DistributionMode
from .zendure.hems_account import PRODUCT_KEY, Account, CheckError, Local, require

_ACTIVE = f"{DOMAIN}.hems_flow"
_CONFIRM = vol.Schema({vol.Required("confirm", default=False): bool})


class HemsFlow(OptionsFlow):
    """A read-only check followed by at most one explicitly confirmed change."""

    _account: Account | None = None
    _timer: asyncio.TimerHandle | None = None

    @callback
    def async_remove(self) -> None:
        if self._timer:
            self._timer.cancel()
        if self._account:
            self._account.clear()
            self._account = None
        if self.hass.data.get(_ACTIVE) is self:
            self.hass.data.pop(_ACTIVE)

    def _pair(self) -> dict[str, Local]:
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.handler)
        if not coordinator or coordinator.distribution.mode != DistributionMode.OFF:
            return {}
        devices = coordinator.zendure.devices
        pair = {
            sn: Local(sn, d.device_key, d.prodkey)
            for sn, d in devices.items()
            if d.prodkey == PRODUCT_KEY and d.sn == sn
        }
        if len(pair) != 2:
            return {}
        for local in pair.values():
            local.validate()
        return pair

    def _allowed(self, serial: str, joining: bool) -> bool:
        # Disabling local control must not strand an already released device.
        return joining or self.hass.data[DOMAIN][self.handler].zendure.devices[serial].allow_control is True

    def _store(self) -> Store:
        return Store(self.hass, 1, f"{DOMAIN}.hems.{self.handler}", private=True, atomic_writes=True)

    async def _finish_return(self, account: Account, pair: dict[str, Local], saved: dict) -> bool:
        # After an interrupted change the first view can be stale. Keep the recovery
        # record unless a second read agrees and this flow still owns the same pair.
        try:
            require(await account.member() is True, "membership")
            store = self._store()
            require(await store.async_load() == saved, "storage")
            require(self.hass.data.get(_ACTIVE) is self and self._account is account, "session")
            require(self._pair() == pair, "identity")
            await store.async_remove()
        except (CheckError, HomeAssistantError, OSError):
            return False
        return True

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if _ACTIVE in self.hass.data:
            return self.async_abort(reason="busy")
        try:
            pair = self._pair()
            if not pair:
                return self.async_abort(reason="unsupported")
            pending = await self._store().async_load()
            require(self._pair() == pair, "identity")
            if pending is not None:
                require(isinstance(pending, dict) and isinstance(pending.get("pin"), dict), "identity")
                require(pending.get("serial") in pair, "identity")
            choices = [
                sn
                for sn in pair
                if (pending is None or pending["serial"] == sn) and self._allowed(sn, pending is not None)
            ]
            if not choices:
                return self.async_abort(reason="unsupported")
            if user_input is None:
                return self.async_show_form(
                    step_id="init",
                    data_schema=vol.Schema(
                        {
                            vol.Required("device"): vol.In(choices),
                            vol.Required("account"): str,
                            vol.Required("password"): selector({"text": {"type": "password"}}),
                            vol.Required("consent", default=False): bool,
                        }
                    ),
                )
            if user_input.get("consent") is not True:
                return self.async_abort(reason="cancelled")
            serial = user_input["device"]
            require(serial in choices and pair == self._pair(), "identity")
            if self.hass.data.setdefault(_ACTIVE, self) is not self:
                return self.async_abort(reason="busy")
            self._account = account = Account()
            await account.login(user_input["account"], user_input["password"])
            peer = next(d for sn, d in pair.items() if sn != serial)
            await account.verify(pair[serial], peer, pending["pin"] if pending else None)
            if pending and account.present is True:
                if not await self._finish_return(account, pair, pending):
                    return self.async_abort(reason="uncertain")
                return self.async_abort(reason="already_joined")
            require(account.present is (pending is None), "membership")
            self._timer = self.hass.loop.call_later(120, self.async_remove)
            return self.async_show_form(
                step_id="join" if pending else "leave",
                data_schema=_CONFIRM,
                description_placeholders={"device": serial},
            )
        except asyncio.CancelledError:
            self.async_remove()
            raise
        except (CheckError, HomeAssistantError, OSError):
            return self.async_abort(reason="check_failed")

    async def async_step_leave(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._confirm(False, user_input)

    async def async_step_join(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._confirm(True, user_input)

    async def _confirm(self, joining: bool, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        if not user_input or user_input.get("confirm") is not True:
            return self.async_abort(reason="cancelled")
        account = self._account
        if not account or not self._timer or self._timer.cancelled():
            return self.async_abort(reason="expired")
        self._timer.cancel()
        try:
            return await self._change(account, joining)
        finally:
            # A cancelled task can bypass the options manager's removal callback.
            self.async_remove()

    async def _change(self, account: Account, joining: bool) -> ConfigFlowResult:
        binding = account.binding
        if not binding:
            return self.async_abort(reason="expired")
        saved = {"serial": binding.local.serial, "pin": binding.pin()}
        try:
            store = self._store()
            require(await store.async_load() == (saved if joining else None), "identity")
            require(await account.member() is not joining, "membership")
            pair = {d.serial: d for d in (binding.local, binding.peer)}
            require(self._pair() == pair and self._allowed(binding.local.serial, joining), "control")
            if not joining:
                # Store may log an I/O error without raising. Read back before the leave.
                await store.async_save(saved)
                require(await self._store().async_load() == saved, "storage")
                require(self._pair() == pair and self._allowed(binding.local.serial, joining), "control")
        except (CheckError, HomeAssistantError, OSError):
            return self.async_abort(reason="check_failed")

        try:
            await account.change(joining)
        except CheckError:
            # A lost HTTP reply can still mean the write succeeded. Never replay it.
            pass
        for delay in (0, 1, 2):
            await asyncio.sleep(delay)
            try:
                if await account.member() is joining:
                    if joining and not await self._finish_return(account, pair, saved):
                        break
                    return self.async_abort(reason="joined" if joining else "left")
            except CheckError:
                continue
            except (HomeAssistantError, OSError):
                break
        return self.async_abort(reason="uncertain")
