"""ral/unity_sim.py: the RAL calls over the WebSocket to the simulator (FR-11, C-13, FR-10)."""

import asyncio
import json
import socket

import pytest
import websockets

from backend.hub.ral import make_ral
from backend.hub.ral.linear_actuators import HandError
from backend.hub.ral.unity_sim import UnitySimRal


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def fake_sim(port: int, seen: list, refuse: set[str] = frozenset(), silent: set[str] = frozenset()):
    """Connects as the simulator and answers every call, like web/index.html does."""
    ws = await websockets.connect(f"ws://127.0.0.1:{port}")
    await ws.send(json.dumps({"kind": "hello", "sim": "test"}))

    async def answer():
        async for raw in ws:
            msg = json.loads(raw)
            seen.append(msg)
            if msg["op"] in silent:
                continue
            ok = msg["op"] not in refuse
            await ws.send(json.dumps({"re": msg["id"], "ok": ok, **({} if ok else {"reason": "cannot reach"})}))

    return ws, asyncio.create_task(answer())


@pytest.mark.fr("FR-11")
def test_the_four_calls_reach_the_simulator_and_its_answers_come_back():
    async def go():
        port = free_port()
        ral = make_ral("unity_sim", None, ["A1", "A2"], port)
        assert isinstance(ral, UnitySimRal)
        await ral.start()
        seen: list = []
        ws, task = await fake_sim(port, seen)
        await ral.go_to_spot("living_wall_1")
        await ral.press("A2", 1500)
        await ral.release("A2")
        await ral.stop()
        assert [(m["op"], m.get("spot_id") or m.get("actuator")) for m in seen] == [
            ("go_to_spot", "living_wall_1"),
            ("press", "A2"),
            ("release", "A2"),
            ("stop", None),
        ]
        assert seen[1]["push_ms"] == 1500 and ral.sim == "test"
        ral.reset()
        await ral.press("A1", 100)  # after the stop: reset first, as with the board
        assert [m["op"] for m in seen[-2:]] == ["reset", "press"]
        task.cancel()
        await ws.close()
        await ral.close()

    asyncio.run(go())


@pytest.mark.fr("FR-11")
def test_a_refusal_no_simulator_and_a_bad_push_raise_hand_errors():
    async def go():
        port = free_port()
        ral = UnitySimRal(port, ["A1"])
        with pytest.raises(HandError, match="unknown actuator"):
            await ral.press("A9", 100)
        with pytest.raises(HandError, match="push_ms"):
            await ral.press("A1", 99999)
        import backend.hub.ral.unity_sim as u

        u.CONNECT_WAIT_S = 0.2
        with pytest.raises(HandError, match="no simulator"):
            await ral.go_to_spot("x")
        seen: list = []
        ws, task = await fake_sim(port, seen, refuse={"press"})
        with pytest.raises(HandError, match="cannot reach"):
            await ral.press("A1", 100)
        task.cancel()
        await ws.close()
        await ral.close()
        u.CONNECT_WAIT_S = 5.0

    asyncio.run(go())


@pytest.mark.fr("FR-10")
def test_stop_never_raises_even_when_the_simulator_is_silent():
    async def go():
        port = free_port()
        ral = UnitySimRal(port, ["A1"])
        await ral.stop()  # nobody connected: returns at once
        await ral.start()
        seen: list = []
        ws, task = await fake_sim(port, seen, silent={"stop"})
        await asyncio.sleep(0.05)
        t = asyncio.get_running_loop().time()
        await ral.stop()
        assert asyncio.get_running_loop().time() - t < 2
        task.cancel()
        await ws.close()
        await ral.close()

    asyncio.run(go())
