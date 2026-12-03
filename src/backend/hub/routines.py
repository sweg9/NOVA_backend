"""Finds habits once a day from `uses`, and handles the resident's answers to routine runs (FR-04, C-03).

**Habits.** Over the last `habit_lookback_days`, the uses of each device and action are grouped by the time
of day. When the same device and action happen within a `habit_window_min` window on at least
`habit_min_days` different days, it is a habit. It becomes a routine of the device's Verified mapping
(C-08) at the middle of those times, rounded to 5 minutes, with `habit_independence` (ask first), and the
resident is told what was added. Nothing is added when the device has no Verified mapping, when a routine
for the same mapping and action already runs within the window, or when the resident removed such a
routine less than `habit_removed_block_days` ago.

**Answers.** A run of a routine that asked first records the resident's yes or no as `accept` or `reject`
feedback. An accepted routine gains priority and a rejected one loses it. After
`demote_after_rejections` rejections in a row, the routine becomes one step less independent (act and tell,
then ask first, then suggest only) and the resident is told.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session as Db

from backend.common.ids import new_id
from backend.common.settings import HubSettings
from backend.common.vocab import Independence, MappingStatus
from backend.hub.db.models import Device, Feedback, Mapping, Routine, Use
from backend.hub.registry import now

log = logging.getLogger(__name__)
LESS_INDEPENDENT = {
    Independence.ACT_AND_TELL: Independence.ASK_FIRST,
    Independence.ASK_FIRST: Independence.SUGGEST_ONLY,
    Independence.SUGGEST_ONLY: Independence.SUGGEST_ONLY,
}
PRIORITY_STEP = 0.1


@dataclass
class Habit:
    device_id: str
    action: str
    time: str  # "HH:MM", local
    days: int


def _minutes(t: datetime, tz: ZoneInfo) -> tuple[int, str]:
    local = t.astimezone(tz)
    return local.hour * 60 + local.minute, local.date().isoformat()


def _hhmm(minutes: float) -> str:
    m = int(round(minutes / 5) * 5) % (24 * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def find_habits(db: Db, s: HubSettings, at: datetime | None = None) -> list[Habit]:
    """Same device and action within the window on enough different days (FR-04)."""
    at = at or now()
    tz = ZoneInfo(s.time_zone)
    rows = db.execute(
        select(Use.device_id, Use.action, Use.at).where(Use.at >= at - timedelta(days=s.habit_lookback_days))
    ).all()
    groups: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for device_id, action, t in rows:
        groups[(device_id, action)].append(_minutes(t, tz))
    habits = []
    for (device_id, action), uses in groups.items():
        best: list[tuple[int, str]] = []
        best_start = 0
        for start, _ in uses:  # each use opens a window; the one covering the most days wins
            inside = [u for u in uses if 0 <= (u[0] - start) % (24 * 60) <= s.habit_window_min]
            if len({d for _, d in inside}) > len({d for _, d in best}):
                best, best_start = inside, start
        days = len({d for _, d in best})
        if days >= s.habit_min_days:
            mid = best_start + sum((m - best_start) % (24 * 60) for m, _ in best) / len(best)
            habits.append(Habit(device_id, action, _hhmm(mid), days))
    return habits


def _clock(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _near(a: str, b: str, window: int) -> bool:
    d = abs(_clock(a) - _clock(b)) % (24 * 60)
    return min(d, 24 * 60 - d) <= window


def add_habits(db: Db, s: HubSettings, at: datetime | None = None) -> list[tuple[Routine, Habit]]:
    """Turns new habits into routines; the caller commits and tells the resident."""
    at = at or now()
    added = []
    for h in find_habits(db, s, at):
        m = db.scalar(select(Mapping).where(Mapping.device_id == h.device_id, Mapping.status == MappingStatus.VERIFIED))
        if m is None:  # C-08
            continue
        same = db.scalars(select(Routine).where(Routine.mapping_id == m.mapping_id, Routine.action == h.action)).all()
        if any(r.removed_at is None and r.time and _near(r.time, h.time, s.habit_window_min) for r in same):
            continue
        block = at - timedelta(days=s.habit_removed_block_days)
        if any(r.removed_at is not None and _as_utc(r.removed_at) >= block for r in same):
            continue  # the resident removed it: not added again for a while
        top = db.scalar(select(func.max(Routine.priority)).where(Routine.removed_at.is_(None)))
        r = Routine(
            routine_id=new_id("rt"),
            mapping_id=m.mapping_id,
            action=h.action,
            time=h.time,
            source="habit",
            independence=s.habit_independence,
            priority=(top or 0) + 1,
            reject_streak=0,
            created_at=at,
            updated_at=at,
        )
        db.add(r)
        added.append((r, h))
    db.flush()
    return added


def habit_message(db: Db, r: Routine, h: Habit) -> str:
    d = db.get(Device, h.device_id)
    name = d.name if d else h.device_id
    return (
        f"I added a routine: turn {h.action} the {name} at {h.time}, as you did on {h.days} days. "
        "You can keep, change or remove it."
    )


def record_answer(
    db: Db, routine_id: str, accepted: bool, demote_after: int, run_id: str | None = None
) -> dict[str, Any]:
    """FR-04, C-03: the resident's yes or no to a routine that asked first. Returns what changed."""
    r = db.get(Routine, routine_id)
    if r is None or r.removed_at is not None:
        return {}
    t = now()
    db.add(
        Feedback(
            feedback_id=new_id("fb"),
            routine_id=routine_id,
            run_id=run_id,
            kind="accept" if accepted else "reject",
            detail=None,
            at=t,
        )
    )
    out: dict[str, Any] = {}
    if accepted:
        r.reject_streak = 0
        r.priority = round(r.priority + PRIORITY_STEP, 4)
    else:
        r.reject_streak = (r.reject_streak or 0) + 1
        r.priority = round(max(0.0, r.priority - PRIORITY_STEP), 4)
        if r.reject_streak >= demote_after:
            before = r.independence
            r.independence = LESS_INDEPENDENT[Independence(r.independence)]
            r.reject_streak = 0
            if r.independence != before:
                out["demoted"] = (before, r.independence)
    r.updated_at = t
    return out


def _as_utc(t: datetime) -> datetime:
    from datetime import UTC

    return t if t.tzinfo else t.replace(tzinfo=UTC)
