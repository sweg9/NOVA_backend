"""Watches the controls with a `Verified` mapping at the robot's current spot and writes a row in `uses`
for each flip the resident makes (FR-04; wiki: Database > uses). The habits are found from these rows.

Every `watch_interval_s` while the robot is idle: one photo, `recognize` with purpose watch and the known
controls of this spot with their last box. A known control whose state went from `on` to `off` or back is
a use of the device its `Verified` mapping runs (C-08). After a use, the control is not counted again for
`watch_quiet_s`, so one flip seen in two photos is one use.

The watch pauses while a run, a scan or a move goes on: a press by the robot is not a use by the resident.
A photo with a person in it is still read for the controls' states, but nothing else is kept (C-05).
A photo or answer that does not come is skipped; the watch never moves the hand.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.common.ids import new_id
from backend.common.messages import KnownControl, Recognize, RecognizeResult, Sealed
from backend.common.settings import HubSettings
from backend.common.vocab import ControlState, DeviceAction, MappingStatus
from backend.hub.db.models import Control, Mapping, Use
from backend.hub.registry import now

log = logging.getLogger(__name__)
Ask = Callable[..., Awaitable[Any]]
Photo = Callable[..., Awaitable[Sealed | None]]


def known_at(db, spot_id: str) -> list[tuple[Control, str]]:
    """The controls with a box and a Verified mapping at this spot, each with its device (C-08)."""
    rows = db.execute(
        select(Control, Mapping.device_id)
        .join(Mapping, Mapping.control_id == Control.control_id)
        .where(
            Control.seen_spot_id == spot_id,
            Mapping.status == MappingStatus.VERIFIED,
        )
    ).all()
    return [(c, d) for c, d in rows if c.box]  # a JSON null box: saved before boxes were kept


class Watcher:
    def __init__(
        self,
        ask: Ask,
        photo: Photo,
        db: sessionmaker,
        s: HubSettings,
        spot: Callable[[], str],
        idle: Callable[[], bool],
    ):
        self.ask, self.photo, self.db, self.s = ask, photo, db, s
        self.spot, self.idle = spot, idle
        self.quiet_until: dict[str, datetime] = {}
        self.watching = 0  # how many controls the last look covered, for hub.status

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(self.s.watch_interval_s)
            try:
                await self.look()
            except asyncio.CancelledError:
                raise
            except Exception:  # one bad look must not end the watch
                log.exception("the watch failed one look")

    async def look(self) -> list[str]:
        """One look; returns the ids of the uses it wrote."""
        if not self.idle():
            return []
        spot_id = self.spot()
        room = self.s.spots.get(spot_id)
        with self.db() as db:
            known = [(c.control_id, c.kind, tuple(c.box), c.state, d) for c, d in known_at(db, spot_id)]
        self.watching = len(known)
        if not known or room is None:
            return []
        photo = await self.photo()
        if photo is None:
            return []
        req = Recognize(
            purpose="watch",
            spot_id=spot_id,
            room=room,
            photo=photo,
            known=[KnownControl(control_id=i, kind=k, box=b) for i, k, b, _, _ in known],
        )
        answer = await self.ask("recognize", req, self.s.recognize_timeout_s)
        if answer is None or not self.idle():  # a run started while the enclave looked: not the resident
            return []
        result = RecognizeResult.model_validate(answer.payload)
        by_id = {i: (state, device) for i, _, _, state, device in known}
        t = now()
        written: list[str] = []
        with self.db() as db:
            for f in result.controls:
                if f.control_id not in by_id:
                    continue
                was, device_id = by_id[f.control_id]
                c = db.get(Control, f.control_id)
                c.box, c.seen_at = list(f.box), t
                if f.state == ControlState.UNKNOWN:
                    continue
                c.state, c.state_confidence = f.state, f.state_confidence
                quiet = self.quiet_until.get(f.control_id)
                if was == ControlState.UNKNOWN or f.state == was or (quiet and t < quiet):
                    continue
                use = Use(
                    use_id=new_id("use"),
                    device_id=device_id,
                    control_id=f.control_id,
                    action=DeviceAction.ON if f.state == ControlState.ON else DeviceAction.OFF,
                    at=t,
                    source="watch",
                )
                db.add(use)
                written.append(use.use_id)
                self.quiet_until[f.control_id] = t + timedelta(seconds=self.s.watch_quiet_s)
            db.commit()
        if written:
            log.info("the watch saw %d use(s) at %s", len(written), spot_id)
        return written
