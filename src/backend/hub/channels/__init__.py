"""Pick the wireless channel adapters from settings (C-13): `wireless: stub` for tests and the demo, which
has no wireless device, or `wireless: real` for the smart plug (WIFI), the IR blaster (IR) and Bluetooth
(BT). The real adapters need the `wireless` extra (`uv sync --extra hub --extra wireless`)."""

from typing import Literal

from backend.common.vocab import Channel


def make_adapters(mode: Literal["stub", "real"]) -> dict:
    if mode == "stub":
        from backend.hub.channels.stub import StubAdapter

        return {c: StubAdapter(c) for c in (Channel.IR, Channel.WIFI, Channel.BT)}
    if mode == "real":
        from backend.hub.channels.bt import BtAdapter
        from backend.hub.channels.ir import IrAdapter
        from backend.hub.channels.wifi import WifiAdapter

        return {Channel.IR: IrAdapter(), Channel.WIFI: WifiAdapter(), Channel.BT: BtAdapter()}
    raise ValueError(f"unknown wireless mode {mode!r}; use stub or real")
