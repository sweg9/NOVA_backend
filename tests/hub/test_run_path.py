"""The run path on the hub: every wireless channel in order with its time limit (FR-07), an unsure command
never pressed over (C-09), the Safety Guard's risk check (FR-10), the press tries from the settings
(FR-11), and what a run teaches (FR-12)."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.common.runlog import RunEntry
from backend.common.vocab import Channel, CheckAnswer, MappingStatus
from backend.hub.channels.base import SendResult
from backend.hub.db.models import ChannelRow, Control, Device, Mapping
from backend.hub.learning import LearnSettings, learn
from backend.hub.safety import HIGH_RISK_ON, risk_allows
from backend.hub.scenario import ScriptedAnswers
from tests.hub.test_scenarios import Hub

LIGHT = "Living room ceiling light"  # no wireless channel in the demo home
T = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class Adapter:
    def __init__(self, channel, *, reachable=True, sent=True, slow=False):
        self.channel, self._reachable, self._sent, self.slow = channel, reachable, sent, slow
        self.sent_to = []

    async def reachable(self, device_id, address):
        return self._reachable

    async def send(self, device_id, address, action):
        if self.slow:
            await asyncio.sleep(10)
        self.sent_to.append((device_id, address, action))
        return SendResult(sent=self._sent, reported_state=None, latency_ms=300, reason=None if self._sent else "error")


class Answers(ScriptedAnswers):
    """Act at once; the camera answers in order for IR, the press checks say yes."""

    def __init__(self, ir_checks=()):
        super().__init__(act=True)
        self.ir_checks = list(ir_checks)

    async def verify(self, device_id, channel, action, sent):
        if channel == Channel.IR and self.ir_checks:
            return self.ir_checks.pop(0), "the camera saw it"
        return CheckAnswer.YES, None


def light_with_channels(h, *rows):
    with h.db() as s:
        dev = s.scalar(select(Device).where(Device.name == LIGHT))
        for channel, score, latency in rows:
            s.add(
                ChannelRow(
                    device_id=dev.device_id,
                    channel=channel,
                    address={"id": channel},
                    success_score=score,
                    latency_ms=latency,
                    tries=0,
                    updated_at=T,
                )
            )
        s.commit()
        return dev.device_id


def run(h, device_id, action="off", answers=None, **adapters):
    h.orch.answers = answers or Answers()
    h.orch.adapters = {Channel(k): v for k, v in adapters.items()}
    h.orch.speed = 1000
    h.orch.channel_timeout_s = 0.2

    async def go():
        await h.call("POST", "/login", {"password": "pw"})
        return await h.orch.handle_situation("test", "sensor", "A test.", [(device_id, action)], paused=False)

    asyncio.run(go())
    return h.runs()[-1]


def presses(h):
    return [c for c in h.ral.calls if c[0] == "press"]


@pytest.mark.fr("FR-07")
def test_the_best_channel_first_then_the_next_after_a_failure():
    h = Hub()
    dev = light_with_channels(h, ("WIFI", 0.9, 800), ("IR", 0.6, 400))
    wifi, ir = Adapter(Channel.WIFI, sent=False), Adapter(Channel.IR)
    r = run(h, dev, answers=Answers([CheckAnswer.YES]), WIFI=wifi, IR=ir)
    assert [a["channel"] for a in r.entry["attempts"]] == ["WIFI", "IR"]
    assert (r.result, r.channel) == ("success", "IR")
    assert ir.sent_to[0][1] == {"id": "IR"}  # the channel's address goes to the adapter
    assert presses(h) == []


@pytest.mark.fr("FR-07")
def test_a_channel_that_does_not_answer_in_time_or_cannot_reach_fails_and_the_press_follows():
    h = Hub()
    dev = light_with_channels(h, ("WIFI", 0.9, 800), ("BT", 0.5, 400))
    r = run(h, dev, WIFI=Adapter(Channel.WIFI, slow=True), BT=Adapter(Channel.BT, reachable=False))
    stages = [s.get("reason") for s in r.entry["stages"] if s["stage"] == "S5"]
    assert "no answer over WIFI within 0.2 s" in stages and "BT cannot reach the device" in stages
    assert r.channel == "ARM" and len(presses(h)) == 1  # C-09: the press only after every channel failed


@pytest.mark.fr("FR-08")
def test_an_unsure_wireless_command_is_looked_at_again_and_never_pressed_over():
    h = Hub()
    dev = light_with_channels(h, ("IR", 0.9, 400))
    r = run(h, dev, answers=Answers([CheckAnswer.UNSURE, CheckAnswer.UNSURE]), IR=Adapter(Channel.IR))
    assert r.result == "unsure" and presses(h) == []


@pytest.mark.fr("FR-10")
def test_the_risk_check():
    assert risk_allows("high", "on", approved=False) == (False, HIGH_RISK_ON)
    assert risk_allows("high", "on", approved=True) == (True, None)
    assert risk_allows("high", "off", approved=False) == (True, None)
    assert risk_allows("low", "on", approved=False) == (True, None)


@pytest.mark.fr("FR-10")
def test_a_high_risk_device_is_not_pressed_on_without_a_yes():
    h = Hub()
    with h.db() as s:
        d = s.scalar(select(Device).where(Device.name == LIGHT))
        d.risk = "high"
        s.commit()
        dev = d.device_id
    r = run(h, dev, action="on")  # ScriptedAnswers(act=True) acts without asking, as a wrong policy would
    assert (r.result, r.entry["reason"]) == ("cancelled", HIGH_RISK_ON)
    assert presses(h) == []


@pytest.mark.fr("FR-11")
def test_the_press_tries_come_from_the_settings():
    h = Hub()
    h.orch.max_press_tries = 1

    class No(Answers):
        async def verify(self, device_id, channel, action, sent):
            return CheckAnswer.NO, "no change"

    with h.db() as s:
        dev = s.scalar(select(Device).where(Device.name == LIGHT)).device_id
    r = run(h, dev, answers=No())
    assert r.result == "failure" and len(presses(h)) == 1


# --- FR-12 ------------------------------------------------------------------------------------------


def entry(attempts, result="success", channel=None):
    return RunEntry.model_validate(
        {
            "run_id": "r_1",
            "trigger": "routine",
            "started_at": T,
            "intent": None,
            "device_id": "dev_1",
            "risk": "low",
            "confidence": 0.9,
            "decision": "act",
            "channel": channel or (attempts[-1]["channel"] if attempts else None),
            "result": result,
            "reason": None if result == "success" else "x",
            "checks": {"main": None, "disagree": False},
            "stages": [{"stage": "S7", "status": "ok", "latency_ms": 0}],
            "attempts": attempts,
            "explanation": "x",
        }
    )


@pytest.fixture
def db():
    h = Hub()
    with h.db() as s:
        m = s.scalar(select(Mapping).where(Mapping.status == MappingStatus.VERIFIED))
        s.add(
            ChannelRow(
                device_id=m.device_id,
                channel="WIFI",
                address=None,
                success_score=0.5,
                latency_ms=1000,
                tries=0,
                updated_at=T,
            )
        )
        s.commit()
        ids = m.mapping_id, m.control_id, m.device_id
    return h.db, ids


@pytest.mark.fr("FR-12")
def test_a_channel_score_is_a_running_average_with_the_newest_at_30_percent(db):
    sm, (mapping_id, control_id, device_id) = db
    with sm() as s:
        e = entry([{"channel": "WIFI", "latency_ms": 500, "answer": "yes", "source": "platform"}])
        e = e.model_copy(update={"device_id": device_id})
        out = learn(s, e, mapping_id=mapping_id, control_id=control_id, press_spot=None, s=LearnSettings())
        row = s.get(ChannelRow, (device_id, "WIFI"))
        assert out.channels == {"WIFI": 0.65} and row.latency_ms == 850 and row.tries == 1


@pytest.mark.fr("FR-12")
def test_presses_move_the_link_confidence_and_a_low_one_goes_stale(db):
    sm, (mapping_id, control_id, device_id) = db
    press = {"channel": "ARM", "latency_ms": 900, "source": "camera", "gate": "pass"}
    with sm() as s:
        m = s.get(Mapping, mapping_id)
        m.confidence = 0.22
        e = entry([{**press, "answer": "no"}], result="failure").model_copy(update={"device_id": device_id})
        out = learn(s, e, mapping_id=mapping_id, control_id=control_id, press_spot="x", s=LearnSettings())
        assert out.mapping_confidence == pytest.approx(0.17) and out.stale and m.status == "Stale"
        assert s.get(Control, control_id).press_spot_id != "x"  # a failed press saves no spot


@pytest.mark.fr("FR-12")
def test_a_press_that_worked_raises_the_confidence_and_saves_the_press_spot(db):
    sm, (mapping_id, control_id, device_id) = db
    with sm() as s:
        before = s.get(Mapping, mapping_id).confidence
        e = entry([{"channel": "ARM", "latency_ms": 900, "answer": "yes", "source": "camera", "gate": "pass"}])
        out = learn(
            s,
            e.model_copy(update={"device_id": device_id}),
            mapping_id=mapping_id,
            control_id=control_id,
            press_spot="hall_wall_2",
            s=LearnSettings(),
        )
        assert out.mapping_confidence == pytest.approx(min(1.0, before + 0.05))
        assert s.get(Control, control_id).press_spot_id == "hall_wall_2"


# --- FR-03 ------------------------------------------------------------------------------------------


@pytest.mark.fr("FR-03")
def test_a_channel_is_kept_only_when_its_test_command_is_confirmed():
    from backend.hub.channels.register import register_channels

    h = Hub()
    dev = light_with_channels(h, ("BT", 0.4, 300))  # an old BT row that no longer works

    async def go():
        return await register_channels(
            h.db,
            dev,
            [(Channel.IR, {"code": "NEC 0x20DF"}), (Channel.WIFI, {"ip": "10.0.0.9"}), (Channel.BT, None)],
            {
                Channel.IR: Adapter(Channel.IR),
                Channel.WIFI: Adapter(Channel.WIFI, sent=False),
                Channel.BT: Adapter(Channel.BT, reachable=False),
            },
            Answers([CheckAnswer.NO, CheckAnswer.YES]),  # IR: the camera sees it on the second try
            "on",
            wait_s=0.2,
        )

    reg = asyncio.run(go())
    assert reg.kept == ["IR"] and not reg.actuator_target
    ir, wifi, bt = reg.results
    assert (ir.worked, ir.tries) == (1, 2) and (wifi.kept, wifi.tries) == (False, 3) and bt.tries == 1
    with h.db() as s:
        rows = {r.channel: r for r in s.scalars(select(ChannelRow).where(ChannelRow.device_id == dev))}
        assert set(rows) == {"IR"} and rows["IR"].success_score == 0.5 and rows["IR"].address == {"code": "NEC 0x20DF"}


@pytest.mark.fr("FR-03")
def test_post_channel_test_runs_it_and_tells_the_resident():
    h = Hub()
    with h.db() as s:
        dev = s.scalar(select(Device).where(Device.name == LIGHT)).device_id
    h.orch.adapters = {Channel.WIFI: Adapter(Channel.WIFI, sent=False)}
    h.orch.answers = Answers()
    h.orch.channel_timeout_s = 0.2

    async def go():
        await h.call("POST", "/login", {"password": "pw"})
        assert (
            await h.call("POST", "/devices/nope/channels/test", {"candidates": [{"channel": "WIFI"}]})
        ).status == 404
        r = await h.call("POST", f"/devices/{dev}/channels/test", {"candidates": [{"channel": "WIFI"}]})
        assert r.status == 202 and r.body == {"device_id": dev, "channels": ["WIFI"]}
        await h.orch.task

    asyncio.run(go())
    note = [d for k, d in h.events if k == "notification" and d["topic"] == "channels"][-1]
    assert note["actuator_target"] and note["kept"] == []


# --- the pushed cart: the presenter confirms each move ----------------------------------------------


@pytest.mark.fr("FR-09")
def test_the_robot_waits_for_arrived_before_it_presses():
    h = Hub()
    with h.db() as s:
        dev = s.scalar(select(Device).where(Device.name == LIGHT)).device_id
    h.orch.confirm_arrival, h.orch.answers, h.orch.speed = True, Answers(), 1000

    async def go():
        await h.call("POST", "/login", {"password": "pw"})
        assert (await h.call("POST", "/robot/arrived")).status == 409  # not waiting yet
        task = asyncio.create_task(h.orch.handle_situation("t", "sensor", "A test.", [(dev, "off")], paused=False))
        for _ in range(500):
            await asyncio.sleep(0.005)
            if h.orch.robot.state == "waiting":
                break
        assert h.orch.robot.state == "waiting" and presses(h) == []
        assert (await h.call("POST", "/robot/arrived")).status == 204
        await task

    asyncio.run(go())
    assert h.runs()[-1].result == "success" and len(presses(h)) == 1
    assert any(k == "notification" and d["topic"] == "arrive" for k, d in h.events)


@pytest.mark.fr("FR-10")
def test_no_arrived_in_time_cancels_without_a_press():
    h = Hub()
    with h.db() as s:
        dev = s.scalar(select(Device).where(Device.name == LIGHT)).device_id
    h.orch.confirm_arrival, h.orch.arrive_wait_s = True, 0.05
    r = run(h, dev)
    assert r.result == "cancelled" and "nobody confirmed the cart" in r.entry["reason"] and presses(h) == []
