"""RAL for the simulator (sim-demo): the same four calls as the real hand, over a WebSocket (C-13, FR-11).

The hub listens on `sim_port` (127.0.0.1 only) and the simulator connects to it: the Unity build or the
browser demo (`web/index.html?hub=ws://127.0.0.1:8765`), since a browser cannot listen. One simulator at a
time; a new one replaces the old.

Each call is one JSON text frame and waits for its answer:

    hub -> sim   {"id": "c7", "op": "go_to_spot", "spot_id": "living_wall_1"}
                 {"id": "c8", "op": "press", "actuator": "A1", "push_ms": 2000}
                 {"id": "c9", "op": "release", "actuator": "A1"}
                 {"id": "c10", "op": "stop"}          {"id": "c11", "op": "reset"}
    sim -> hub   {"re": "c8", "ok": true}  or  {"re": "c8", "ok": false, "reason": "cannot reach the switch"}
                 {"kind": "hello", "sim": "web"}  once, after it connects

No simulator, no answer in time or `ok: false` raise HandError, so the run ends on the safe side as with the
real board. `stop()` never raises and returns within STOP_WAIT_S (FR-10). After a stop the simulator
refuses `press` until `reset`, like the firmware.
"""

import asyncio
import contextlib
import itertools
import json
import logging
from collections.abc import Iterable
from typing import Any

from backend.common.vocab import HandOption
from backend.hub.ral.linear_actuators import MAX_PUSH_MS, HandError

log = logging.getLogger(__name__)

MOVE_WAIT_S = 60.0  # the simulated cart drives at walking pace
ANSWER_MARGIN_S = 3.0
HAND_MOVE_S = 10.0  # the simulated carriage also climbs to the control before the rod pushes
STOP_WAIT_S = 1.0
CONNECT_WAIT_S = 5.0  # how long a call waits for a simulator to connect


class UnitySimRal:
    impl = HandOption.UNITY_SIM

    def __init__(self, port: int, actuators: Iterable[str], host: str = "127.0.0.1") -> None:
        self.host, self.port = host, port
        self.actuators = set(actuators)
        self.sim: str | None = None  # what the simulator said it is
        self._ws: Any = None
        self._connected = asyncio.Event()
        self._server: Any = None
        self._waiting: dict[str, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._reset_due = False

    # --- the link ----------------------------------------------------------------------------------

    async def start(self) -> None:
        """Listens for the simulator. Called once when the hub starts; calls start it too if needed."""
        if self._server is not None:
            return
        import websockets

        self._server = await websockets.serve(self._serve, self.host, self.port)
        log.info("hand: waiting for the simulator on ws://%s:%s", self.host, self.port)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    async def _serve(self, ws) -> None:
        old = self._ws
        self._ws = ws
        self._connected.set()
        if old is not None:
            with contextlib.suppress(Exception):
                await old.close(code=4000, reason="a new simulator connected")
        log.info("hand: simulator connected")
        try:
            async for raw in ws:
                self._on_frame(raw)
        except Exception as e:  # a dropped connection is reported by the calls that wait
            log.warning("hand: simulator link failed: %s", e)
        finally:
            if self._ws is ws:
                self._ws = None
                self._connected.clear()
                self.sim = None
                for fut in self._waiting.values():
                    if not fut.done():
                        fut.set_exception(HandError("the simulator disconnected"))
                log.warning("hand: simulator disconnected")

    def _on_frame(self, raw) -> None:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("hand: the simulator sent a frame that is not JSON")
            return
        if msg.get("kind") == "hello":
            self.sim = str(msg.get("sim") or "unknown")
            log.info("hand: the simulator is %s", self.sim)
            return
        fut = self._waiting.get(str(msg.get("re")))
        if fut is None or fut.done():
            return
        if msg.get("ok"):
            fut.set_result(msg)
        else:
            fut.set_exception(HandError(str(msg.get("reason") or "the simulator refused")))

    async def _call(self, op: str, timeout_s: float, **fields: Any) -> dict:
        await self.start()
        if self._ws is None:
            try:
                await asyncio.wait_for(self._connected.wait(), CONNECT_WAIT_S)
            except TimeoutError as e:
                raise HandError(f"no simulator connected on port {self.port}") from e
        call_id = f"c{next(self._ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiting[call_id] = fut
        try:
            await self._ws.send(json.dumps({"id": call_id, "op": op, **fields}))
            return await asyncio.wait_for(fut, timeout_s)
        except TimeoutError as e:
            raise HandError(f"the simulator did not answer {op} in {timeout_s:.0f} s") from e
        except HandError:
            raise
        except Exception as e:
            raise HandError(f"the simulator link failed during {op}: {e}") from e
        finally:
            self._waiting.pop(call_id, None)

    # --- the four calls of the RAL -----------------------------------------------------------------

    async def go_to_spot(self, spot_id: str) -> None:
        await self._call("go_to_spot", MOVE_WAIT_S, spot_id=spot_id)

    async def press(self, actuator: str, push_ms: int) -> None:
        if actuator not in self.actuators:
            raise HandError(f"unknown actuator {actuator}")
        if not 1 <= push_ms <= MAX_PUSH_MS:
            raise HandError(f"push_ms {push_ms} is outside 1 to {MAX_PUSH_MS}")
        if self._reset_due:
            await self._call("reset", ANSWER_MARGIN_S)
            self._reset_due = False
        await self._call("press", push_ms / 1000 + HAND_MOVE_S, actuator=actuator, push_ms=push_ms)

    async def release(self, actuator: str) -> None:
        await self._call("release", HAND_MOVE_S, actuator=actuator)

    def reset(self) -> None:
        """After an emergency stop, when the resident starts something new: the next press resets first."""
        self._reset_due = True

    async def stop(self) -> None:
        self._reset_due = True
        if self._ws is None:
            return
        try:
            await asyncio.wait_for(self._call("stop", STOP_WAIT_S), STOP_WAIT_S + 0.5)
        except Exception as e:  # never raises (FR-10)
            log.warning("hand: stop not confirmed by the simulator: %s", e)
