"""Short-lived owner session for checking and changing HEMS membership.

Protocol adapted from Ebenhoeh80/zendure_cloud 88d0e89dc0d1d8b240781919ad6f71b8145e1b11
(Apache-2.0). This version uses platform cryptography, pins the origin, omits
broker support and persistence, and restricts writes to a verified device pair.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass, replace
from typing import Any

import aiohttp

PRODUCT_KEY = "5fG27j"  # SolarFlow 2400 AC+
_PAGE_SIZE = 50
_MAX_RESPONSE = 2_000_000
ORIGIN = "https://app.zendure.tech/v2/"
# Resolve only exact known routes. Never construct a request URL from provider data.
_BASES = (ORIGIN, "https://app.zendure.tech/eu/", "https://app.zendure.tech/as/")
_ROUTES = {key: base for base in _BASES for key in (base, base[:-1])}
VERSION = "7.2.0"
LOGIN = "auth/app/token"
OWN = "productModule/device/queryDeviceListByConsumerId"
SYSTEMS = "hems/system/list"
SYSTEM = "hems/system/detail"
DETAIL = "device/solarFlow/detail"
LEAVE = "hems/device/delete"
JOIN = "hems/device/save"

# Public protocol key from the pinned client.
APP_PUBLIC_KEY_B64 = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCwoqArnVK5cuSHL3t9uf3d1CGlmcaFE/NT"
    "+t84RuMfLZzfuZbmElP3XmyywvTkNUlBdr6Za2tjVKQqKo5AVV1cxVpa+GLrLpSuH4U/zeLz"
    "eKLpNy9k+B9FoLXBDT4LaJoIcj9VLhlZWMTLxVwXU5NhI/lxWj7cK337dux7NbKltwIDAQAB"
)


class CheckError(Exception):
    """Only fixed, non-sensitive error codes may escape this module."""


def require(test: Any, reason: str) -> None:
    """Reject an unverified condition."""
    if not test:
        raise CheckError(reason)


def _number(value: Any) -> int:
    require(type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,9}", str(value)), "shape")
    require(int(value) <= 2_147_483_647, "shape")
    return int(value)


def _same_id(value: Any, expected: int) -> bool:
    # Even a non-canonical duplicate makes a claimed match or absence ambiguous.
    return value == expected or (isinstance(value, str) and value.lstrip("0") == str(expected))


def _unshared(row: dict) -> None:
    require(isinstance(row, dict), "shape")
    for key in ("cached", "stale", "failed"):
        require(row.get(key, False) in (False, "false", "0"), "response")
    require(row.get("success", True) is True, "response")
    for key in ("share", "hemsShareFlag", "isShare", "isShared", "shareFlag"):
        require(row.get(key, False) in (False, "false", "0"), "shared")


def _plan(row: dict) -> tuple[int, int, int]:
    """Pin the owner service's selection, operating mode and online state."""

    def mode(key: str) -> int:
        value = row.get(key)
        require(type(value) in (str, int) and re.fullmatch(r"[0-9]{1,2}", str(value)), "plan")
        return int(value)

    offline = row.get("runOffline")
    require(offline is False or type(offline) in (int, str) and str(offline) == "0", "plan")
    return mode("checkMode"), mode("modeType"), 0


def _rows(data: Any) -> list[dict]:
    require(isinstance(data, list) and all(isinstance(row, dict) for row in data), "shape")
    return data


@dataclass(frozen=True, repr=False)
class Local:
    serial: str
    key: str
    product: str

    def validate(self) -> None:
        require(
            isinstance(self.serial, str)
            and re.fullmatch(r"[a-zA-Z0-9]{8,48}", self.serial)
            and isinstance(self.key, str)
            and self.key.strip()
            and self.product == PRODUCT_KEY,
            "local",
        )

    def match(self, row: dict, *, detail: bool = False) -> None:
        _unshared(row)
        # List responses can omit serial and status. Detail must prove both.
        require(row.get("deviceKey") == self.key and row.get("productKey") == self.product, "identity")
        if detail or "snNumber" in row:
            require(row.get("snNumber") == self.serial, "identity")
        if detail or "onlineFlag" in row:
            require(row.get("onlineFlag") == "00601", "offline")

    def identifies(self, row: dict, field: str, expected: int | None) -> bool:
        return (
            row.get("deviceKey") == self.key
            or row.get("snNumber") == self.serial
            or (expected is not None and _same_id(row.get(field), expected))
        )

    def unique(self, rows: list[dict], field: str, expected: int | None = None) -> tuple[dict, int]:
        hits = [row for row in rows if self.identifies(row, field, expected)]
        require(len(hits) == 1, "identity")
        row = hits[0]
        self.match(row)
        ident = _number(row.get(field))
        require(expected is None or ident == expected, "identity")
        require(sum(_same_id(r.get(field), ident) for r in rows) == 1, "identity")
        return row, ident


@dataclass(frozen=True, repr=False)
class Binding:
    local: Local
    peer: Local
    device: int
    other: int
    system: int
    product_type: str
    plan: tuple[int, int, int] | None = None

    def pin(self) -> dict:
        """Return the original cloud identifiers needed to verify a fresh session."""
        return {
            "device": self.device,
            "other": self.other,
            "system": self.system,
            "product_type": self.product_type,
            **({"plan": list(self.plan)} if self.plan is not None else {}),
        }

    def payload(self, joining: bool) -> dict:
        body: dict = {"deviceId": self.device, "hemsId": self.system}
        if joining:
            body.update(productType=self.product_type, deviceType=3)
        return body


def _public_headers(path: str, timestamp: int) -> dict[str, str]:
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    public = load_der_public_key(base64.b64decode(APP_PUBLIC_KEY_B64))
    require(isinstance(public, rsa.RSAPublicKey), "protocol")
    label = f"{VERSION}./{path}/{timestamp}".encode("ascii")
    sealed = public.encrypt(label, padding.PKCS1v15())
    return {
        "appVersion": VERSION,
        "timestamps": str(timestamp),
        "Accept-Language": "en",
        "style": "light",
        "sign": base64.b64encode(sealed).decode("ascii"),
    }


class Account:
    """One in-memory session, without credential fallback, retries or redirects."""

    def __init__(self) -> None:
        """Start without a session or a verified membership state."""
        self._base: str | None = None
        self._token: str | None = None
        self.binding: Binding | None = None
        self._present: bool | None = None
        self._next_write: str | None = None
        self._confirmed = False

    @property
    def present(self) -> bool | None:
        return self._present

    def clear(self) -> None:
        self._base = self._token = self.binding = self._present = None
        self._next_write = None
        self._confirmed = False

    async def _request(self, path: str, data: dict | None = None) -> Any:
        require(path in (LOGIN, OWN, SYSTEMS, SYSTEM, DETAIL, LEAVE, JOIN), "protocol")
        require((path == LOGIN) == (self._token is None), "session")
        base = ORIGIN if path == LOGIN else self._base
        require(base in _BASES, "region")
        if path in (LEAVE, JOIN):
            require(self.binding and data == self.binding.payload(path == JOIN), "identity")
            require(self._next_write == path and self._confirmed and self._present is (path == LEAVE), "membership")
            # Consume each write before sending it. A lost reply requires readback.
            self._present = None
            self._next_write = JOIN if path == LEAVE else None
            self._confirmed = False
        try:
            headers = _public_headers(path, int(time.time()))
            if self._token is not None:
                headers["Blade-Auth"] = "bearer " + self._token
            # Keep credentials and cookies isolated from other integration traffic.
            async with (
                aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=6), trust_env=False, cookie_jar=aiohttp.DummyCookieJar()
                ) as http,
                http.post(base + path, json=data, headers=headers, allow_redirects=False) as response,
            ):
                require(response.status not in (401, 403), "session")
                require(response.status == 200, "response")
                raw = bytearray()
                async for block in response.content.iter_chunked(16384):
                    require(len(raw) + len(block) <= _MAX_RESPONSE, "response")
                    raw.extend(block)
            reply = json.loads(raw)
            require(isinstance(reply, dict), "response")
            code = reply.get("code")
            require(code not in (401, 403), "session")
            require(type(code) is int and code == 200 and reply.get("success", True) is True, "response")
            return reply.get("data")
        except CheckError:
            raise
        except (ValueError, RecursionError):
            raise CheckError("response") from None
        except Exception:
            raise CheckError("network") from None

    async def login(self, account: str, password: str) -> None:
        require(isinstance(account, str) and account.strip() and isinstance(password, str) and password, "session")
        response = await self._request(
            LOGIN,
            {
                "account": account.strip(),
                "password": password,
                "appType": "Android",
                "grantType": "password",
                "tenantId": "",
            },
        )
        require(isinstance(response, dict), "session")
        node = response.get("serverNodeUrl")
        require(isinstance(node, str) and node in _ROUTES, "region")
        token = response.get("accessToken")
        require(isinstance(token, str) and re.fullmatch(r"[!-~]+", token), "session")
        self._base = _ROUTES[node]
        self._token = token

    async def _detail(self, local: Local, ident: int, product_type: str) -> int | None:
        row = await self._request(DETAIL, {"deviceId": ident})
        local.match(row, detail=True)
        require(_number(row.get("deviceId")) == ident and str(row.get("productType")) == product_type, "identity")
        require("hemsId" in row, "membership")
        return None if row["hemsId"] is None else _number(row["hemsId"])

    async def _pair(self, local: Local, peer: Local) -> tuple[Binding, bool]:
        """Resolve the original system through its remaining member."""
        owned = _rows(await self._request(OWN))
        row, ident = local.unique(owned, "id")
        sibling, other = peer.unique(owned, "id")
        product_type = str(_number(row.get("productType")))
        require(ident != other and str(sibling.get("productType")) == product_type, "identity")
        state = await self._detail(local, ident, product_type)
        system = await self._detail(peer, other, product_type)
        require(system is not None and state in (system, None), "membership")
        return Binding(local, peer, ident, other, system, product_type), state is not None

    async def _check_system(self, binding: Binding, present: bool) -> dict:
        data = await self._request(SYSTEM, {"id": binding.system})
        _unshared(data)
        require(_number(data.get("id")) == binding.system, "membership")
        lists = [data[key] for key in ("deviceList", "energys") if data.get(key) is not None]
        require(len(lists) == 1, "membership")
        rows = _rows(lists[0])
        peer, _ = binding.peer.unique(rows, "deviceId", binding.other)
        # Some system lists omit the peer's type. Both owner and detail must supply it.
        require(
            _number(peer.get("hemsId", binding.system)) == binding.system
            and str(peer.get("productType", binding.product_type)) == binding.product_type
            and str(peer.get("deviceType", 3)) == "3",
            "membership",
        )
        if not present:
            require(
                not any(binding.local.identifies(row, "deviceId", binding.device) for row in rows), "membership"
            )
            return data
        target, _ = binding.local.unique(rows, "deviceId", binding.device)
        require(
            str(target.get("productType")) == binding.product_type
            and str(target.get("deviceType")) == "3"
            and _number(target.get("hemsId", binding.system)) == binding.system,
            "membership",
        )

        # Verify an attached pair before release and after return. While detached
        # a different plan must never prevent rejoining the original system.
        if binding.plan is not None:
            require(_plan(data) == binding.plan, "plan")
        return data

    async def verify(self, local: Local, peer: Local, expected: dict | None = None) -> Binding:
        """Match both devices to one owned system. A saved pin only permits recovery."""
        local.validate()
        peer.validate()
        require(self.binding is None and local.serial != peer.serial and local.key != peer.key, "identity")
        binding, present = await self._pair(local, peer)
        if expected is None:
            require(present, "membership")
        else:
            # Older recovery records have no plan and can only restore membership.
            require(isinstance(expected, dict), "identity")
            if "plan" in expected:
                plan = expected["plan"]
                require(
                    type(plan) is list and len(plan) == 3 and all(type(v) is int and 0 <= v <= 99 for v in plan)
                    and plan[2] == 0, "plan"
                )
                binding = replace(binding, plan=tuple(plan))
            pin = binding.pin()
            require(expected == pin and all(type(expected[k]) is type(v) for k, v in pin.items()), "identity")
        page = await self._request(SYSTEMS, {"pageNum": 1, "pageSize": _PAGE_SIZE})
        homes = _rows(page.get("records") if isinstance(page, dict) else page)
        require(len(homes) < _PAGE_SIZE, "shape")
        if isinstance(page, dict):
            require(
                str(page.get("total", len(homes))) == str(len(homes)) and str(page.get("pages", 1)) == "1", "shape"
            )
        matches = [home for home in homes if _same_id(home.get("id"), binding.system)]
        require(len(matches) == 1 and _number(matches[0]["id"]) == binding.system, "membership")
        _unshared(matches[0])
        system = await self._check_system(binding, present)
        if expected is None:
            binding = replace(binding, plan=_plan(system))
        self.binding = binding
        self._present = present
        self._next_write = LEAVE if expected is None else (None if present else JOIN)
        self._confirmed = expected is None
        return binding

    async def member(self) -> bool:
        """Require device detail and original system to agree, with peer still present."""
        binding = self.binding
        require(binding, "session")
        self._present = None
        current, present = await self._pair(binding.local, binding.peer)
        require(current == replace(binding, plan=None), "identity")
        await self._check_system(binding, present)
        self._present = present
        self._confirmed = True
        return present

    async def change(self, joining: bool) -> None:
        """Submit one bound request. The caller confirms the result with member()."""
        binding = self.binding
        require(binding is not None and type(joining) is bool, "identity")
        await self._request(JOIN if joining else LEAVE, binding.payload(joining))
