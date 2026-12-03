"""IR channel (FR-07): a Wi-Fi IR blaster, Broadlink RM4 mini (python-broadlink).

IR does not answer, so the result is always the camera check (FR-08, L-09): `reported_state` is None.
The channel's `address` names the blaster and the codes it learned from the device's remote:

    {"host": "192.168.0.40", "on": "JgBQAAAB...", "off": "JgBQAAAB..."}   separate on and off buttons
    {"host": "192.168.0.40", "toggle": "JgBQAAAB..."}                       one power button

Codes are base64, as `backend ir-learn` prints them. A device with only a power toggle is still sent the
toggle for both actions; the camera check tells whether it went the right way.
"""

import asyncio
import base64
import logging
import time
from collections.abc import Callable
from typing import Any

from backend.common.vocab import Channel, DeviceAction
from backend.hub.channels.base import SendResult

log = logging.getLogger(__name__)
LEARN_WAIT_S = 30


def broadlink_device(host: str, timeout: float = 3):
    import broadlink

    dev = broadlink.hello(host, timeout=timeout)
    dev.auth()
    return dev


def code_for(address: dict, action: DeviceAction) -> bytes:
    raw = address.get(str(action)) or address.get("toggle")
    if not raw:
        raise ValueError(f"no IR code for {action} and no toggle code")
    return base64.b64decode(raw)


class IrAdapter:
    channel = Channel.IR

    def __init__(self, connect: Callable[[str], Any] = broadlink_device):
        self._connect = connect

    async def reachable(self, device_id: str, address: dict | None) -> bool:
        try:
            if not address or "host" not in address:
                raise ValueError("no blaster host")
            code_for(address, DeviceAction.ON)
            await asyncio.to_thread(self._connect, address["host"])
            return True
        except Exception as e:
            log.info("IR cannot reach %s: %s", device_id, e)
            return False

    async def send(self, device_id: str, address: dict | None, action: DeviceAction) -> SendResult:
        t = time.monotonic()
        try:
            code = code_for(address or {}, action)

            def go():
                self._connect(address["host"]).send_data(code)

            await asyncio.to_thread(go)
        except Exception as e:
            log.warning("IR send to %s failed: %s", device_id, e)
            return SendResult(sent=False, reported_state=None, latency_ms=_ms(t), reason=f"the IR blaster failed: {e}")
        return SendResult(sent=True, reported_state=None, latency_ms=_ms(t))


def learn_code(host: str, wait_s: float = LEARN_WAIT_S, connect: Callable[[str], Any] = broadlink_device) -> str:
    """Puts the blaster in learning mode and returns the next code it hears, as base64."""
    dev = connect(host)
    dev.enter_learning()
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        time.sleep(0.5)
        try:
            data = dev.check_data()
        except Exception:  # broadlink raises until a code arrives
            continue
        if data:
            return base64.b64encode(data).decode()
    raise TimeoutError(f"no IR code within {wait_s:g} s")


def _ms(t: float) -> int:
    return int((time.monotonic() - t) * 1000)
