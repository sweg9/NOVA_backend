"""scan.py: same control or new one (FR-01), nothing from a photo with a person (C-05), and a flip watched
into a Pending mapping (FR-02, C-08)."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.common.messages import Sealed
from backend.common.settings import HubSettings, RiskSettings, load
from backend.hub.db.models import Base, Control, Device, Mapping
from backend.hub.db.session import make_engine, make_sessionmaker
from backend.hub.registry import add_control
from backend.hub.scan import Scanner, iou
from tests.conftest import sealed

S = load(HubSettings, "hub.yaml").model_copy(
    update={"spots": {"living_wall_1": "living_room"}, "watch_interval_s": 1, "effect_wait_s": 1, "map_watch_s": 30}
)
RISK = load(RiskSettings, "risk.yaml")
SPOT = "living_wall_1"


def photo_():
    return Sealed.model_validate(sealed("ph_s0001"))


def found(box, state="off", clear=True, control_id=None, kind="switch"):
    return {
        "kind": kind,
        "box": box,
        "score": 0.9,
        "clear": clear,
        "state": state,
        "state_confidence": 0.9,
        "gang": None,
        "link_guess": None,
        "control_id": control_id,
    }


class Fake:
    """Answers recognize and check in order, and records what was asked."""

    def __init__(self, recognize=(), checks=()):
        self.recognize = list(recognize)
        self.checks = list(checks)
        self.asked = []
        self.events = []

    async def ask(self, type_, payload, timeout_s, run_id=None):
        self.asked.append((type_, payload))
        queue = self.recognize if type_ == "recognize" else self.checks
        return SimpleNamespace(payload=queue.pop(0)) if queue else None

    async def photo(self, lock=False):
        return photo_()

    async def emit(self, kind, data):
        self.events.append((kind, data))


@pytest.fixture
def db():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return make_sessionmaker(engine)


def scanner(db, fake):
    sc = Scanner(fake.ask, fake.photo, db, S, RISK, fake.emit)
    sc.speed = 1000
    return sc


def test_iou():
    assert iou((0, 0, 1, 1), (0, 0, 1, 1)) == 1
    assert iou((0, 0, 0.5, 1), (0.5, 0, 1, 1)) == 0


@pytest.mark.fr("FR-01")
def test_a_clear_control_is_saved_once_and_found_again(db):
    first = Fake(
        [{"controls": [found([0.4, 0.3, 0.5, 0.45]), found([0.7, 0.3, 0.8, 0.45], clear=False)], "person": False}]
    )
    report = asyncio.run(scanner(db, first).scan(SPOT))
    assert len(report.saved) == len(report.new) == 1  # the unclear one is not saved
    again = Fake([{"controls": [found([0.41, 0.31, 0.51, 0.46], state="on")], "person": False}])
    report2 = asyncio.run(scanner(db, again).scan(SPOT))
    assert report2.saved == report.saved and report2.new == []
    with db() as s:
        c = s.scalars(select(Control)).one()
        assert c.state == "on" and c.box == [0.41, 0.31, 0.51, 0.46]


@pytest.mark.fr("FR-01")
def test_a_photo_with_a_person_saves_nothing(db):
    fake = Fake([{"controls": [found([0.4, 0.3, 0.5, 0.45])], "person": True}])
    report = asyncio.run(scanner(db, fake).scan(SPOT))
    assert report.person and report.saved == []
    with db() as s:
        assert s.scalars(select(Control)).all() == []


@pytest.mark.fr("FR-01")
def test_no_answer_saves_nothing_and_says_why(db):
    report = asyncio.run(scanner(db, Fake()).scan(SPOT))
    assert report.status == "failed" and report.reason == "no answer from the recognizer"


@pytest.mark.fr("FR-02")
def test_a_watched_flip_becomes_a_verified_mapping_to_the_device_that_changed(db):
    fake = Fake(
        recognize=[
            {"controls": [found([0.4, 0.3, 0.5, 0.45])], "person": False},  # the scan; the watch is answered below
        ],
        checks=[
            {
                "change": "off_to_on",
                "answer": None,
                "device_box": [0.3, 0.0, 0.6, 0.2],
                "device_type": "light",
                "confidence": 0.86,
                "reason": "the ceiling area got brighter",
            }
        ],
    )
    sc = scanner(db, fake)

    # The control id is known only after the scan saved it: answer the watch with it then.
    async def ask(type_, payload, timeout_s, run_id=None):
        if type_ == "recognize" and payload.purpose == "watch":
            cid = payload.known[0].control_id
            n = sum(1 for t, p in fake.asked if t == "recognize" and p.purpose == "watch")
            fake.asked.append((type_, payload))
            state = "off" if n == 0 else "on"  # the resident flips it on the second look
            return SimpleNamespace(
                payload={"controls": [found([0.4, 0.3, 0.5, 0.45], state, control_id=cid)], "person": False}
            )
        return await fake.ask(type_, payload, timeout_s, run_id)

    sc.ask = ask
    report = asyncio.run(sc.scan(SPOT))
    assert len(report.mapped) == 1
    with db() as s:
        m = s.get(Mapping, report.mapped[0])
        d = s.get(Device, m.device_id)
        assert m.status == "Verified"  # C-08: a clear change and a light found where it happened
        assert (m.control_before, m.control_after) == ("off", "on")
        assert d.type == "light" and d.room == "living_room"
    assert (
        "mapping",
        {
            "mapping_id": m.mapping_id,
            "control_id": m.control_id,
            "device_id": d.device_id,
            "status": "Verified",
            "confidence": 0.86,
        },
    ) in fake.events


@pytest.mark.fr("FR-01")
def test_an_old_control_without_a_box_does_not_match(db):
    with db() as s:
        add_control(s, "switch", "off", 0.9, ["press"], None, SPOT)
        s.commit()
    fake = Fake([{"controls": [found([0.4, 0.3, 0.5, 0.45])], "person": False}])
    report = asyncio.run(scanner(db, fake).scan(SPOT))
    assert len(report.new) == 1


@pytest.mark.fr("FR-01")
def test_post_scans_drives_there_scans_and_refuses_while_busy():
    from tests.hub.test_scenarios import Hub

    async def go():
        h = Hub()
        h.orch.speed = 1000
        fake = Fake([{"controls": [found([0.1, 0.1, 0.2, 0.2])], "person": False}])
        sc = Scanner(fake.ask, fake.photo, h.db, S, RISK, h.orch.emit)
        sc.speed = 1000
        h.app.scanner, h.app.spots = sc, S.spots
        await h.call("POST", "/login", {"password": "pw"})
        assert (await h.call("POST", "/scans", {"spot_id": "nowhere"})).status == 404
        r = await h.call("POST", "/scans", {"spot_id": SPOT})
        assert r.status == 202 and r.body["spot_id"] == SPOT
        assert (await h.call("POST", "/scans", {"spot_id": SPOT})).status == 409
        await h.orch.task
        scans = [d for k, d in h.events if k == "scan"]
        assert scans[0]["status"] == "started" and scans[-1]["status"] == "done"
        assert scans[-1]["scan_id"] == r.body["scan_id"]
        assert h.orch.robot.spot_id == SPOT and h.orch.robot.state == "idle"

    asyncio.run(go())


@pytest.mark.fr("FR-02")
def test_a_flip_with_no_device_found_stays_pending_without_a_device(db):
    check = {
        "change": "off_to_on",
        "answer": None,
        "device_box": None,
        "device_type": None,
        "confidence": 0.7,
        "reason": "the room got brighter",
    }
    fake = Fake(recognize=[{"controls": [found([0.4, 0.3, 0.5, 0.45])], "person": False}], checks=[check])
    sc = scanner(db, fake)
    looks = []

    async def ask(type_, payload, timeout_s, run_id=None):
        if type_ == "recognize" and payload.purpose == "watch":
            looks.append(1)
            cid = payload.known[0].control_id
            state = "off" if len(looks) == 1 else "on"
            return SimpleNamespace(
                payload={"controls": [found([0.4, 0.3, 0.5, 0.45], state, control_id=cid)], "person": False}
            )
        return await fake.ask(type_, payload, timeout_s, run_id)

    sc.ask = ask
    report = asyncio.run(sc.scan(SPOT))
    with db() as s:
        m = s.get(Mapping, report.mapped[0])
        assert (m.status, m.device_id) == ("Pending", None)  # C-08: the app asks which device it is
