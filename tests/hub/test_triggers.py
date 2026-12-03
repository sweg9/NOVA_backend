"""Habits and the resident's answers (FR-04, C-03), and the triggers that open situations (FR-05, FR-06)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.common.settings import HubSettings, SensorRule, load
from backend.hub.db.models import Device, Feedback, Mapping, Routine, Use
from backend.hub.registry import new_id
from backend.hub.routines import add_habits, find_habits, record_answer
from backend.hub.scenario import ScriptedAnswers
from backend.hub.triggers import Triggers
from tests.hub.test_scenarios import Hub

S = load(HubSettings, "hub.yaml")
NOW = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)  # 12:00 in Seoul
LIGHT = "Living room ceiling light"


def light(h):
    with h.db() as s:
        d = s.scalar(select(Device).where(Device.name == LIGHT))
        m = s.scalar(select(Mapping).where(Mapping.device_id == d.device_id, Mapping.status == "Verified"))
        return d.device_id, m.mapping_id


def add_uses(h, device_id, times):
    """`times`: (days ago, "HH:MM" in Seoul)."""
    with h.db() as s:
        for days, hhmm in times:
            hh, mm = map(int, hhmm.split(":"))
            local = (NOW + timedelta(hours=9) - timedelta(days=days)).replace(hour=hh, minute=mm)
            s.add(
                Use(
                    use_id=new_id("use"),
                    device_id=device_id,
                    control_id=None,
                    action="on",
                    at=(local - timedelta(hours=9)).replace(tzinfo=UTC),
                    source="watch",
                )
            )
        s.commit()


def clear_routines(h, mapping_id):
    with h.db() as s:
        for r in s.scalars(select(Routine).where(Routine.mapping_id == mapping_id)):
            r.removed_at = NOW - timedelta(days=365)
        s.query(Use).delete()
        s.commit()


@pytest.mark.fr("FR-04")
def test_the_same_action_within_30_minutes_on_three_days_is_a_habit():
    h = Hub()
    dev, mapping_id = light(h)
    clear_routines(h, mapping_id)
    add_uses(h, dev, [(1, "21:02"), (2, "21:20"), (3, "20:58"), (4, "09:00")])
    with h.db() as s:
        habits = [x for x in find_habits(s, S, NOW) if x.device_id == dev]
    assert len(habits) == 1 and habits[0].days == 3 and habits[0].time == "21:05"


@pytest.mark.fr("FR-04")
def test_two_days_or_a_spread_over_more_than_the_window_is_not_a_habit():
    h = Hub()
    dev, mapping_id = light(h)
    clear_routines(h, mapping_id)
    add_uses(h, dev, [(1, "21:00"), (2, "21:10"), (3, "22:30")])
    with h.db() as s:
        assert [x for x in find_habits(s, S, NOW) if x.device_id == dev] == []


@pytest.mark.fr("FR-04")
def test_a_habit_becomes_an_ask_first_routine_once_and_not_after_the_resident_removed_it():
    h = Hub()
    dev, mapping_id = light(h)
    clear_routines(h, mapping_id)
    add_uses(h, dev, [(1, "07:00"), (2, "07:10"), (3, "07:05")])
    with h.db() as s:
        added = [(r, x) for r, x in add_habits(s, S, NOW) if x.device_id == dev]
        assert len(added) == 1
        r = added[0][0]
        assert (r.source, r.independence, r.time, r.mapping_id) == ("habit", "ask_first", "07:05", mapping_id)
        assert [x for _, x in add_habits(s, S, NOW) if x.device_id == dev] == []  # already a routine
        r.removed_at = NOW - timedelta(days=1)  # the resident removed it yesterday
        s.flush()
        assert [x for _, x in add_habits(s, S, NOW) if x.device_id == dev] == []  # blocked for 30 days


@pytest.mark.fr("FR-04")
def test_three_rejections_in_a_row_make_a_routine_less_independent():
    h = Hub()
    with h.db() as s:
        r = s.scalar(select(Routine).where(Routine.removed_at.is_(None)))
        r.independence, r.reject_streak, start = "act_and_tell", 0, r.priority
        assert record_answer(s, r.routine_id, False, 3) == {}
        record_answer(s, r.routine_id, True, 3)  # a yes resets the streak
        assert r.reject_streak == 0
        outs = [record_answer(s, r.routine_id, False, 3) for _ in range(3)]
        assert outs[-1] == {"demoted": ("act_and_tell", "ask_first")} and r.independence == "ask_first"
        assert r.priority == pytest.approx(max(0, start - 0.1 + 0.1 - 0.3))
        kinds = [f.kind for f in s.scalars(select(Feedback).where(Feedback.routine_id == r.routine_id))]
        assert kinds.count("reject") == 4 and kinds.count("accept") == 1


# --- triggers ----------------------------------------------------------------------------------------


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


@pytest.mark.fr("FR-05")
def test_the_same_trigger_within_10_s_is_merged():
    h = Hub()
    dev, _ = light(h)
    clock = Clock()
    tr = Triggers(h.orch, h.db, S, clock)
    assert tr.fire("sensor", "coming_home", "x", [(dev, "on")])
    clock.t += 5
    assert not tr.fire("sensor", "coming_home", "x", [(dev, "on")])
    assert tr.fire("sensor", "coming_home", "x", [(dev, "off")])  # other devices or actions are not merged
    clock.t += 11
    assert tr.fire("sensor", "coming_home", "x", [(dev, "on")])
    assert tr.queue.qsize() == 3


@pytest.mark.fr("FR-05")
def test_a_sensor_event_opens_the_situation_of_its_rule_and_runs_it():
    h = Hub()
    h.orch.answers, h.orch.speed = ScriptedAnswers(act=True), 1000
    rule = SensorRule(
        sensor="front_door",
        event="opened",
        kind="coming_home",
        summary="You came home.",
        devices={LIGHT: "on", "No such device": "on"},
    )
    tr = Triggers(h.orch, h.db, S.model_copy(update={"sensor_rules": [rule]}))
    h.app.triggers = tr

    async def go():
        await h.call("POST", "/login", {"password": "pw"})
        r = await h.call("POST", "/sensors/front_door/events", {"event": "opened"})
        assert r.status == 202 and r.body == {"opened": ["coming_home"]}
        assert (await h.call("POST", "/sensors/front_door/events", {"event": "closed"})).body == {"opened": []}
        return await tr.run_next()

    sit = asyncio.run(go())
    assert sit["trigger"] == "sensor" and [i["name"] for i in sit["plan"]] == [LIGHT]
    assert h.runs()[-1].trigger == "sensor"


@pytest.mark.fr("FR-06")
def test_a_paused_home_only_suggests():
    h = Hub()
    dev, _ = light(h)
    h.orch.answers, h.orch.speed = ScriptedAnswers(act=True), 1000
    tr = Triggers(h.orch, h.db, S)

    async def go():
        await h.call("POST", "/login", {"password": "pw"})
        await h.call("PUT", "/proactive", {"paused": True})
        tr.fire("routine", "routine", "x", [(dev, "on")])
        return await tr.run_next()

    assert asyncio.run(go())["status"] == "suggested"


@pytest.mark.fr("FR-05")
def test_routine_times_follow_the_database():
    h = Hub()
    tr = Triggers(h.orch, h.db, S)
    jobs = tr.sync_routines()
    with h.db() as s:
        timed = {r.routine_id: r.time for r in s.scalars(select(Routine).where(Routine.removed_at.is_(None))) if r.time}
        assert jobs == timed
        some = next(iter(timed))
        s.get(Routine, some).removed_at = NOW
        s.commit()
    assert some not in tr.sync_routines()


@pytest.mark.fr("FR-04")
def test_a_no_to_a_routine_that_asked_is_recorded_as_a_rejection():
    h = Hub()
    with h.db() as s:
        r = s.scalar(select(Routine).where(Routine.removed_at.is_(None)))
        routine_id, streak = r.routine_id, r.reject_streak or 0
    items = [{"decision": "ask", "routine_id": routine_id, "name": "lamp"}, {"decision": "act", "routine_id": None}]
    asyncio.run(h.orch.routine_answers(items, approved=False))
    with h.db() as s:
        assert s.get(Routine, routine_id).reject_streak == streak + 1


@pytest.mark.fr("FR-05")
def test_the_scheduler_holds_the_habit_search_the_sync_and_every_routine_time():
    h = Hub()
    tr = Triggers(h.orch, h.db, S)

    async def go():
        tr.start()
        ids = {j.id for j in tr.scheduler.get_jobs()}
        tr.stop()
        return ids

    ids = asyncio.run(go())
    assert {"habits", "sync"} <= ids and {f"routine-{r}" for r in tr.jobs} <= ids and tr.jobs
