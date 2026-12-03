"""BT channel (FR-07): a Bluetooth LE switch or bulb, written to over GATT with `bleak`.

The channel's `address` says which characteristic to write, what to write, and where the device reports
its state (hex payloads):

    {"mac": "AA:BB:CC:DD:EE:FF", "char": "<uuid>", "on": "01", "off": "00",
     "state_char": "<uuid>", "state_on": "01"}

After the write the adapter reads `state_char` and reports the state (FR-08, L-09: for BT the result is the
platform's report). A device without a state to read cannot be checked this way: the send fails with that
reason, so FR-03 does not keep the channel and the device is pressed or reached another way instead.
"""

import logging
import time
from collections.abc import Callable
from typing import Any

from backend.common.vocab import Channel, DeviceAction
from backend.hub.channels.base import SendResult

log = logging.getLogger(__name__)
SCAN_S = 4.0
NEEDED = ("mac", "char", "on", "off", "state_char")


def checked(address: dict | None) -> dict:
    a = dict(address or {})
    missing = [k for k in NEEDED if k not in a]
    if missing:
        raise ValueError("the BT address needs " + ", ".join(missing))
    return a


async def find(mac: str, timeout: float = SCAN_S):
    from bleak import BleakScanner

    return await BleakScanner.find_device_by_address(mac, timeout=timeout)


def client(device):
    from bleak import BleakClient

    return BleakClient(device)


class BtAdapter:
    channel = Channel.BT

    def __init__(self, find_device: Callable[..., Any] = find, make_client: Callable[[Any], Any] = client):
        self._find, self._client = find_device, make_client

    async def reachable(self, device_id: str, address: dict | None) -> bool:
        try:
            a = checked(address)
            return await self._find(a["mac"]) is not None
        except Exception as e:
            log.info("BT cannot reach %s: %s", device_id, e)
            return False

    async def send(self, device_id: str, address: dict | None, action: DeviceAction) -> SendResult:
        t = time.monotonic()
        try:
            a = checked(address)
            device = await self._find(a["mac"])
            if device is None:
                raise ConnectionError("the device is not advertising")
            async with self._client(device) as c:
                await c.write_gatt_char(a["char"], bytes.fromhex(a[str(action)]), response=True)
                raw = await c.read_gatt_char(a["state_char"])
            state = "on" if bytes(raw) == bytes.fromhex(a.get("state_on", "01")) else "off"
        except Exception as e:
            log.warning("BT send to %s failed: %s", device_id, e)
            return SendResult(sent=False, reported_state=None, latency_ms=_ms(t), reason=f"the BT write failed: {e}")
        return SendResult(sent=True, reported_state=state, latency_ms=_ms(t))


def _ms(t: float) -> int:
    return int((time.monotonic() - t) * 1000)
