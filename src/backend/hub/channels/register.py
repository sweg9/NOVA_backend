"""Control-method registration (FR-03): which wireless channels really work for a device.

For each candidate channel (IR, WIFI or BT, with its address): send a test command and keep the channel
only if the change is confirmed as in FR-08, by the state the platform reports or, for IR, by the camera.
Each try waits at most `wait_s` (5 s); a channel gets up to `tries` (3) tries. A kept channel is saved in
`channels` with the share of tries that worked as its first score and the measured latency, so FR-07 ranks
it from the start. A channel that never worked is removed. With no working channel left the device is an
actuator target, and the resident is asked to pick a method or check the device (C-08: a wireless method
is kept only if state verification confirmed it).
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import sessionmaker

from backend.common.vocab import Channel, CheckAnswer, DeviceAction
from backend.hub.db.models import ChannelRow
from backend.hub.registry import now

log = logging.getLogger(__name__)
WIRELESS = (Channel.IR, Channel.WIFI, Channel.BT)


@dataclass
class ChannelTest:
    channel: str
    kept: bool
    worked: int
    tries: int
    latency_ms: int | None
    reason: str | None


@dataclass
class Registration:
    device_id: str
    results: list[ChannelTest] = field(default_factory=list)

    @property
    def kept(self) -> list[str]:
        return [r.channel for r in self.results if r.kept]

    @property
    def actuator_target(self) -> bool:
        return not self.kept

    def view(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "kept": self.kept,
            "actuator_target": self.actuator_target,
            "results": [r.__dict__ for r in self.results],
        }


async def register_channels(
    db: sessionmaker,
    device_id: str,
    candidates: list[tuple[Channel, dict | None]],
    adapters: dict,
    answers: Any,
    action: DeviceAction,
    *,
    wait_s: float = 5.0,
    tries: int = 3,
) -> Registration:
    reg = Registration(device_id=device_id)
    for channel, address in candidates:
        channel = Channel(channel)
        if channel not in WIRELESS:
            raise ValueError(f"{channel} is not a wireless channel")
        test = await _test(device_id, channel, address, adapters.get(channel), answers, action, wait_s, tries)
        reg.results.append(test)
        with db() as s:
            row = s.get(ChannelRow, (device_id, channel))
            if test.kept:
                if row is None:
                    row = ChannelRow(device_id=device_id, channel=channel, tries=0)
                    s.add(row)
                row.address = address
                row.success_score = round(test.worked / test.tries, 4)
                row.latency_ms = test.latency_ms or 0
                row.tries = test.tries
                row.updated_at = now()
            elif row is not None:
                s.delete(row)
            s.commit()
        log.info("channel test %s for %s: %s", channel, device_id, "kept" if test.kept else test.reason)
    return reg


async def _test(device_id, channel, address, adapter, answers, action, wait_s, tries) -> ChannelTest:
    if adapter is None:
        return ChannelTest(str(channel), False, 0, 0, None, f"no {channel} adapter on the hub")
    worked, latencies, reason = 0, [], None
    for n in range(1, tries + 1):
        t = time.monotonic()
        try:
            async with asyncio.timeout(wait_s):
                if not await adapter.reachable(device_id, address):
                    return ChannelTest(str(channel), False, 0, n, None, f"{channel} cannot reach the device")
                await answers.look_before(device_id, channel)
                sent = await adapter.send(device_id, address, action)
            answer, why = (
                await answers.verify(device_id, channel, action, sent)
                if sent.sent
                else (CheckAnswer.NO, sent.reason or f"{channel} did not send")
            )
        except TimeoutError:
            answer, why = CheckAnswer.NO, f"no answer over {channel} within {wait_s:g} s"
        except Exception as e:  # an adapter error is a failed try
            answer, why = CheckAnswer.NO, f"the {channel} adapter failed: {type(e).__name__}"
        if answer == CheckAnswer.YES:
            worked += 1
            latencies.append(int((time.monotonic() - t) * 1000))
            return ChannelTest(str(channel), True, worked, n, latencies[-1], None)
        reason = why
    return ChannelTest(str(channel), False, 0, tries, None, reason)
