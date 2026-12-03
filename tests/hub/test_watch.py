"""watch.py: a flip by the resident is one use of the Verified device (FR-04, C-08)."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.common.messages import Sealed
from backend.common.settings import HubSettings, load
from backend.hub.db.models import Base, Crop, Device, Use
from backend.hub.db.session import make_engine, make_sessionmaker
from backend.hub.registry import add_control, add_crop, add_mapping, verify_mapping
from backend.hub.watch import Watcher
from tests.conftest import sealed

S = load(HubSettings, "hub.yaml").model_copy(update={"spots": {"living_wall_1": "living_room"}, "watch_quiet_s": 10})
SPOT = "living_wall_1"
BOX = [0.4, 0.3, 0.5, 0.45]
T = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def home():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = make_sessionmaker(engine)
    with db() as s:
        s.add(
            Device(
                device_id="dev_1",
                name="ceiling light",
                type="light",
                room="living_room",
                risk="low",
                created_at=T,
                updated_at=T,
            )
        )
        verified = add_control(s, "switch", "off", 0.9, ["press"], None, SPOT, box=BOX)
        pending = add_control(s, "switch", "off", 0.9, ["press"], None, SPOT, box=[0.6, 0.3, 0.7, 0.45])
        s.flush()
        for c, ok in ((verified, True), (pending, False)):
            m = add_mapping(
                s,
                c,
                "dev_1",
                0.9,
                before=add_crop(s, "device_before", "x"),
                after=add_crop(s, "device_after", "x"),
                device_box=[0, 0, 1, 1],
                change_score=0.9,
                device_type_seen="light",
                reason="seen",
            )
            if ok:
                verify_mapping(s, m, "dev_1", 0.9, "checked")
        s.commit()
        ids = verified.control_id, pending.control_id
    return db, ids


def watcher(db, states, idle=True):
    """`states`: the control states the enclave sees, one dict per look."""
    looks = list(states)
    asked = []

    async def ask(type_, payload, timeout_s, run_id=None):
        asked.append(payload)
        seen = looks.pop(0)
        return SimpleNamespace(
            payload={
                "controls": [
                    {
                        "kind": k.kind,
                        "box": list(k.box),
                        "score": 0.9,
                        "clear": True,
                        "state": seen[k.control_id],
                        "state_confidence": 0.9,
                        "gang": None,
                        "link_guess": None,
                        "control_id": k.control_id,
                    }
                    for k in payload.known
                ],
                "person": False,
            }
        )

    async def photo(lock=False):
        return Sealed.model_validate(sealed())

    w = Watcher(ask, photo, db, S, spot=lambda: SPOT, idle=lambda: idle)
    return w, asked


@pytest.mark.fr("FR-04")
def test_a_flip_is_one_use_of_the_verified_device_only(home):
    db, (verified, pending) = home
    w, asked = watcher(db, [{verified: "on"}, {verified: "on"}])
    first = asyncio.run(w.look())
    again = asyncio.run(w.look())  # the same state seen again is not a new use
    assert len(first) == 1 and again == []
    assert [k.control_id for k in asked[0].known] == [verified]  # C-08: only Verified controls are watched
    with db() as s:
        use = s.scalars(select(Use)).one()
        assert (use.device_id, use.action, use.source) == ("dev_1", "on", "watch")


@pytest.mark.fr("FR-04")
def test_a_flip_back_within_the_quiet_time_is_not_counted(home):
    db, (verified, _) = home
    w, _ = watcher(db, [{verified: "on"}, {verified: "off"}])
    assert len(asyncio.run(w.look())) == 1
    assert asyncio.run(w.look()) == []


@pytest.mark.fr("FR-04")
def test_no_look_while_the_robot_works(home):
    db, _ = home
    w, asked = watcher(db, [], idle=False)
    assert asyncio.run(w.look()) == [] and asked == []


@pytest.mark.fr("FR-04")
def test_an_unknown_state_is_not_a_use(home):
    db, (verified, _) = home
    w, _ = watcher(db, [{verified: "unknown"}])
    assert asyncio.run(w.look()) == []
    with db() as s:
        assert s.scalars(select(Use)).all() == [] and s.scalars(select(Crop)).all()
