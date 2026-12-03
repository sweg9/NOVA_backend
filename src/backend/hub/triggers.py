"""Triggers on the hub (FR-05, FR-06): routine times from APScheduler, sensor events, and the daily habit
search. Each one opens a situation in the orchestrator, which sends `decide` (no answer: only suggest).

- **Routines.** Every active routine with a time runs each day at that local time (`trigger: routine`).
  The schedule follows the database: it is read again every `ROUTINE_SYNC_S`, so a routine the resident
  adds, changes or removes takes effect without a restart.
- **Sensors.** `POST /sensors/{sensor}/events` with `{"event": ...}` is matched against `sensor_rules` in
  settings/hub.yaml; each matching rule names the devices and actions by device name (`trigger: sensor`).
- **Habits.** Once a day at `habit_run_at` (routines.py, FR-04).
- **Duplicates.** The same trigger for the same devices within `duplicate_trigger_s` is merged into the one
  already opened (FR-05). One situation runs at a time: the next waits until the robot is free.
- **Pause.** While the resident has paused proactive features, a situation only suggests (FR-06).
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.common.settings import HubSettings, SensorRule
from backend.common.vocab import DeviceAction, MappingStatus, Trigger
from backend.hub.db.models import Device, Mapping, Routine
from backend.hub.prefs import proactive
from backend.hub.routines import add_habits, habit_message
from backend.hub.views import routine_view

log = logging.getLogger(__name__)
ROUTINE_SYNC_S = 60


@dataclass
class Fired:
    key: tuple
    trigger: Trigger
    kind: str
    summary: str
    wants: list[tuple[str, DeviceAction]]


class Triggers:
    def __init__(self, orch: Any, db: sessionmaker, s: HubSettings, clock: Callable[[], float] = time.monotonic):
        self.orch, self.db, self.s, self.clock = orch, db, s, clock
        self.recent: dict[tuple, float] = {}
        self.queue: asyncio.Queue[Fired] = asyncio.Queue()
        self.scheduler: Any = None
        self.jobs: dict[str, str] = {}  # routine_id -> "HH:MM" scheduled

    # --- opening situations ----------------------------------------------------------------------

    def fire(self, trigger: Trigger, kind: str, summary: str, wants: list[tuple[str, DeviceAction]]) -> bool:
        """Queues a situation; False when it merges into the same one opened within duplicate_trigger_s."""
        if not wants:
            return False
        key = (trigger, kind, tuple(sorted((d, str(a)) for d, a in wants)))
        t = self.clock()
        last = self.recent.get(key)
        if last is not None and t - last < self.s.duplicate_trigger_s:
            log.info("trigger %s merged into the one %.1f s ago", kind, t - last)
            return False
        self.recent = {k: v for k, v in self.recent.items() if t - v < self.s.duplicate_trigger_s}
        self.recent[key] = t
        self.queue.put_nowait(Fired(key, trigger, kind, summary, wants))
        return True

    async def run_next(self) -> dict[str, Any] | None:
        """Waits for the robot, then runs the next queued situation to its end."""
        f = await self.queue.get()
        while self.orch.busy:  # asyncio.wait: a stopped task must not end the trigger loop
            await asyncio.wait([self.orch.task])
        with self.db() as db:
            paused = bool(proactive(db).get("paused"))
        done: asyncio.Future = asyncio.get_running_loop().create_future()

        async def work() -> None:
            done.set_result(await self.orch.handle_situation(f.kind, f.trigger, f.summary, f.wants, paused))

        self.orch.start(f"trigger {f.kind}", work)
        await asyncio.wait([self.orch.task])
        return done.result() if done.done() else None

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_next()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("a triggered situation failed")

    # --- routines on the clock --------------------------------------------------------------------

    def routine_fired(self, routine_id: str) -> bool:
        with self.db() as db:
            r = db.get(Routine, routine_id)
            if r is None or r.removed_at is not None:
                return False
            m = db.get(Mapping, r.mapping_id)
            if m is None or m.status != MappingStatus.VERIFIED or m.device_id is None:  # C-08
                return False
            d = db.get(Device, m.device_id)
            name = d.name if d else m.device_id
            device_id, action = m.device_id, DeviceAction(r.action)
            at = r.time
        return self.fire(
            Trigger.ROUTINE, "routine", f"Your {at} routine: turn {action} the {name}.", [(device_id, action)]
        )

    def sync_routines(self) -> dict[str, str]:
        """Makes the scheduled jobs match the active routines with a time."""
        with self.db() as db:
            want = {
                r.routine_id: r.time
                for r in db.scalars(select(Routine).where(Routine.removed_at.is_(None), Routine.time.is_not(None)))
            }
        for routine_id in list(self.jobs):
            if want.get(routine_id) != self.jobs[routine_id]:
                if self.scheduler is not None:
                    self.scheduler.remove_job(f"routine-{routine_id}")
                del self.jobs[routine_id]
        for routine_id, at in want.items():
            if routine_id in self.jobs:
                continue
            if self.scheduler is not None:
                h, m = at.split(":")
                self.scheduler.add_job(
                    self.routine_fired,
                    "cron",
                    hour=int(h),
                    minute=int(m),
                    args=[routine_id],
                    id=f"routine-{routine_id}",
                )
            self.jobs[routine_id] = at
        return dict(self.jobs)

    async def habits(self) -> int:
        """FR-04, once a day: new habits become routines and the resident is told."""
        with self.db() as db:
            added = add_habits(db, self.s)
            told = [(routine_view(r), habit_message(db, r, h)) for r, h in added]
            db.commit()
        for view, message in told:
            await self.orch.emit("routine", view)
            await self.orch.notify("habit", message, routine_id=view["routine_id"])
        self.sync_routines()
        return len(told)

    def start(self) -> None:
        """Starts APScheduler in the running event loop: routine times, the habit search, the sync."""
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        self.scheduler = AsyncIOScheduler(timezone=self.s.time_zone)
        h, m = self.s.habit_run_at.split(":")
        self.scheduler.add_job(self.habits, "cron", hour=int(h), minute=int(m), id="habits")
        self.scheduler.add_job(self.sync_routines, "interval", seconds=ROUTINE_SYNC_S, id="sync")
        self.scheduler.start()
        self.sync_routines()

    def stop(self) -> None:
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)

    # --- sensors -------------------------------------------------------------------------------------

    def sensor_event(self, sensor: str, event: str) -> list[str]:
        """Fires every rule of `sensor_rules` for this event; returns the kinds of the situations opened."""
        opened = []
        for rule in self.s.sensor_rules:
            if rule.sensor != sensor or rule.event != event:
                continue
            wants = self._resolve(rule)
            if wants and self.fire(Trigger.SENSOR, rule.kind, rule.summary, wants):
                opened.append(rule.kind)
        return opened

    def _resolve(self, rule: SensorRule) -> list[tuple[str, DeviceAction]]:
        out = []
        with self.db() as db:
            for name, action in rule.devices.items():
                d = db.scalar(select(Device).where(Device.name == name))
                if d is None:
                    log.warning("sensor rule %s names an unknown device %r", rule.kind, name)
                    continue
                out.append((d.device_id, DeviceAction(action)))
        return out
