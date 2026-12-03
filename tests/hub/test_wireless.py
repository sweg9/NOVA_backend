"""The real wireless adapters (FR-07, FR-08, C-10, C-13), with the device libraries replaced by fakes."""

import asyncio
import base64

import pytest

from backend.common.vocab import Channel
from backend.hub.channels import make_adapters
from backend.hub.channels.bt import BtAdapter
from backend.hub.channels.ir import IrAdapter, learn_code
from backend.hub.channels.stub import StubAdapter
from backend.hub.channels.wifi import WifiAdapter


def run(coro):
    return asyncio.run(coro)


# --- WIFI --------------------------------------------------------------------------------------------


class KasaPlug:
    def __init__(self, fail=False):
        self.is_on, self.fail, self.children, self.closed = False, fail, [], False

    async def turn_on(self):
        if self.fail:
            raise RuntimeError("device error")
        self.is_on = True

    async def turn_off(self):
        self.is_on = False

    async def update(self):
        pass

    async def disconnect(self):
        self.closed = True


class TuyaPlug:
    def __init__(self):
        self.dps = {"1": False}

    def turn_on(self, switch=1):
        self.dps[str(switch)] = True
        return {"dps": dict(self.dps)}

    def turn_off(self, switch=1):
        self.dps[str(switch)] = False
        return {"dps": dict(self.dps)}

    def status(self):
        return {"dps": dict(self.dps)}


@pytest.mark.fr("FR-08")
def test_kasa_reports_the_state_it_reads_back():
    plug, seen = KasaPlug(), []

    async def connect(host, username, password):
        seen.append((host, username, password))
        return plug

    a = WifiAdapter(connect=connect, env={"KASA_USERNAME": "u", "KASA_PASSWORD": "p"})
    r = run(a.send("dev_1", {"platform": "kasa", "host": "10.0.0.5"}, "on"))
    assert (r.sent, r.reported_state) == (True, "on") and plug.closed
    assert seen[0] == ("10.0.0.5", "u", "p")  # the account comes from the environment (C-10)
    assert run(a.reachable("dev_1", {"platform": "kasa", "host": "10.0.0.5"}))


@pytest.mark.fr("FR-08")
def test_a_platform_error_is_a_failed_send():
    async def connect(host, username, password):
        return KasaPlug(fail=True)

    r = run(WifiAdapter(connect=connect, env={}).send("dev_1", {"platform": "kasa", "host": "h"}, "on"))
    assert not r.sent and "device error" in r.reason


@pytest.mark.fr("FR-07")
def test_tuya_reads_its_local_key_from_the_environment_only():
    plug, made = TuyaPlug(), []

    def tuya(dev_id, host, key, version):
        made.append((dev_id, host, key, version))
        return plug

    address = {"platform": "tuya", "id": "bf1", "host": "10.0.0.6", "key_env": "TUYA_KEY_LAMP"}
    a = WifiAdapter(tuya=tuya, env={"TUYA_KEY_LAMP": "s3cr3t"})
    r = run(a.send("dev_1", address, "on"))
    assert (r.sent, r.reported_state) == (True, "on") and made[0] == ("bf1", "10.0.0.6", "s3cr3t", 3.3)
    no_key = run(WifiAdapter(tuya=tuya, env={}).send("dev_1", address, "on"))
    assert not no_key.sent and "TUYA_KEY_LAMP" in no_key.reason  # C-10: never a key in the address


def test_an_unknown_platform_cannot_be_reached():
    assert not run(WifiAdapter(env={}).reachable("d", {"platform": "hue"}))


# --- IR ----------------------------------------------------------------------------------------------


class Blaster:
    def __init__(self, learned=None):
        self.sent, self.learned, self.checks = [], learned, 0

    def send_data(self, data):
        self.sent.append(data)

    def enter_learning(self):
        pass

    def check_data(self):
        self.checks += 1
        if self.checks < 2:
            raise OSError("no data yet")
        return self.learned


@pytest.mark.fr("FR-07")
def test_ir_sends_the_learned_code_and_reports_nothing():
    b = Blaster()
    on, toggle = base64.b64encode(b"ON").decode(), base64.b64encode(b"PWR").decode()
    a = IrAdapter(connect=lambda host: b)
    r = run(a.send("dev_1", {"host": "10.0.0.7", "on": on, "toggle": toggle}, "on"))
    run(a.send("dev_1", {"host": "10.0.0.7", "on": on, "toggle": toggle}, "off"))  # no off code: the toggle
    assert (r.sent, r.reported_state) == (True, None)  # the camera decides (FR-08, L-09)
    assert b.sent == [b"ON", b"PWR"]
    assert not run(a.reachable("dev_1", {"host": "10.0.0.7"}))  # no code learned yet


def test_ir_learn_returns_the_next_code_as_base64():
    assert learn_code("h", 5, connect=lambda host: Blaster(learned=b"\x26\x00")) == "JgA="


# --- BT ----------------------------------------------------------------------------------------------


class Gatt:
    def __init__(self):
        self.value = b"\x00"
        self.writes = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def write_gatt_char(self, char, data, response):
        self.writes.append((char, data))
        self.value = data

    async def read_gatt_char(self, char):
        return bytearray(self.value)


BT = {"mac": "AA:BB:CC:DD:EE:FF", "char": "c1", "on": "01", "off": "00", "state_char": "c2", "state_on": "01"}


@pytest.mark.fr("FR-08")
def test_bt_writes_then_reports_the_state_it_reads():
    g = Gatt()

    async def find(mac, timeout=4):
        return object()

    a = BtAdapter(find_device=find, make_client=lambda d: g)
    r = run(a.send("dev_1", BT, "on"))
    assert (r.sent, r.reported_state) == (True, "on") and g.writes == [("c1", b"\x01")]
    assert run(a.reachable("dev_1", BT))


@pytest.mark.fr("FR-08")
def test_bt_without_a_state_to_read_or_out_of_range_fails():
    async def gone(mac, timeout=4):
        return None

    a = BtAdapter(find_device=gone, make_client=lambda d: Gatt())
    assert not run(a.send("dev_1", BT, "on")).sent
    no_state = {k: v for k, v in BT.items() if k != "state_char"}
    r = run(BtAdapter(make_client=lambda d: Gatt()).send("dev_1", no_state, "on"))
    assert not r.sent and "state_char" in r.reason


# --- the choice in settings --------------------------------------------------------------------------


def test_adapters_come_from_the_settings():
    assert all(isinstance(a, StubAdapter) for a in make_adapters("stub").values())
    real = make_adapters("real")
    assert {type(real[c]) for c in (Channel.IR, Channel.WIFI, Channel.BT)} == {IrAdapter, WifiAdapter, BtAdapter}
    with pytest.raises(ValueError):
        make_adapters("zigbee")
