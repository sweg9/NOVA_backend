"""WIFI channel (FR-07): a smart plug or bulb on the home network, which reports its state (FR-08).

Two platforms, chosen by the channel's `address` (wiki: Stack > Libraries):

    {"platform": "kasa", "host": "192.168.0.31"}                      TP-Link Kasa or Tapo (python-kasa)
    {"platform": "kasa", "host": "192.168.0.31", "child": 2}           one socket of a Kasa power strip
    {"platform": "tuya", "id": "bf12...", "host": "192.168.0.32",     Tuya local protocol (tinytuya)
     "key_env": "TUYA_KEY_DESK_LAMP", "version": 3.3, "switch": 1}

Secrets never sit in the address, the database or a settings file (C-10): Tapo devices read the account
from KASA_USERNAME and KASA_PASSWORD, and a Tuya device reads its local key from the environment variable
named in `key_env`.

After a command the adapter reads the device again and reports the state it gives, so the result is the
platform's report, not the camera (FR-08, L-09). An error or a missing state is a failed send.
"""

import asyncio
import logging
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from backend.common.vocab import Channel, DeviceAction
from backend.hub.channels.base import SendResult

log = logging.getLogger(__name__)


def _ms(t: float) -> int:
    return int((time.monotonic() - t) * 1000)


async def kasa_connect(host: str, username: str | None, password: str | None):
    from kasa import Discover

    dev = await Discover.discover_single(host, username=username, password=password)
    await dev.update()
    return dev


def tuya_device(dev_id: str, host: str, local_key: str, version: float):
    import tinytuya

    d = tinytuya.OutletDevice(dev_id, host, local_key, version=version)
    d.set_socketTimeout(3)
    d.set_socketRetryLimit(1)
    return d


class WifiAdapter:
    channel = Channel.WIFI

    def __init__(
        self,
        connect: Callable[..., Any] = kasa_connect,
        tuya: Callable[..., Any] = tuya_device,
        env: Mapping[str, str] = os.environ,
    ):
        self._connect, self._tuya, self._env = connect, tuya, env

    # --- the two abilities ---------------------------------------------------------------------

    async def reachable(self, device_id: str, address: dict | None) -> bool:
        try:
            platform = self._platform(address)
            if platform == "kasa":
                dev = await self._kasa(address)
                await _close(dev)
                return True
            status = await asyncio.to_thread(self._tuya_device(address).status)
            return isinstance(status, dict) and "dps" in status
        except Exception as e:
            log.info("WIFI cannot reach %s: %s", device_id, e)
            return False

    async def send(self, device_id: str, address: dict | None, action: DeviceAction) -> SendResult:
        t = time.monotonic()
        try:
            platform = self._platform(address)
            state = await (self._send_kasa if platform == "kasa" else self._send_tuya)(address, action)
        except Exception as e:  # the platform said no or did not answer: a failure (FR-08)
            log.warning("WIFI send to %s failed: %s", device_id, e)
            return SendResult(sent=False, reported_state=None, latency_ms=_ms(t), reason=f"the plug refused: {e}")
        if state is None:
            return SendResult(sent=False, reported_state=None, latency_ms=_ms(t), reason="the plug reported no state")
        return SendResult(sent=True, reported_state=state, latency_ms=_ms(t))

    # --- Kasa and Tapo ---------------------------------------------------------------------------

    async def _kasa(self, address: dict):
        return await self._connect(
            address["host"], self._env.get("KASA_USERNAME") or None, self._env.get("KASA_PASSWORD") or None
        )

    async def _send_kasa(self, address: dict, action: DeviceAction) -> str | None:
        dev = await self._kasa(address)
        try:
            target = dev.children[int(address["child"])] if "child" in address else dev
            await (target.turn_on() if action == DeviceAction.ON else target.turn_off())
            await dev.update()
            return "on" if target.is_on else "off"
        finally:
            await _close(dev)

    # --- Tuya ------------------------------------------------------------------------------------

    def _tuya_device(self, address: dict):
        key_env = address.get("key_env")
        key = self._env.get(key_env) if key_env else None
        if not key:
            raise ValueError(f"the Tuya local key is not in the environment ({key_env})")  # C-10
        return self._tuya(address["id"], address["host"], key, float(address.get("version", 3.3)))

    async def _send_tuya(self, address: dict, action: DeviceAction) -> str | None:
        d = self._tuya_device(address)
        switch = int(address.get("switch", 1))

        def go():
            r = d.turn_on(switch=switch) if action == DeviceAction.ON else d.turn_off(switch=switch)
            if isinstance(r, dict) and r.get("Error"):
                raise RuntimeError(r["Error"])
            return d.status()

        status = await asyncio.to_thread(go)
        value = (status or {}).get("dps", {}).get(str(switch))
        return None if value is None else ("on" if value else "off")

    @staticmethod
    def _platform(address: dict | None) -> str:
        platform = (address or {}).get("platform")
        if platform not in ("kasa", "tuya"):
            raise ValueError(f"unknown WIFI platform {platform!r}; use kasa or tuya")
        return platform


async def _close(dev) -> None:
    close = getattr(dev, "disconnect", None)
    if close is not None:
        try:
            await close()
        except Exception:
            pass
