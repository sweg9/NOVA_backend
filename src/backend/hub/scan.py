"""Runs a scan: sends `recognize` for each photo, saves the clear controls (same control or new one),
then watches for a flip and sends `check` with purpose map (FR-01, FR-02; wiki: Database > controls).

- **Same control or new one.** A clear control is the saved control of the same `kind` at the same spot
  whose box overlaps it most, if that overlap (IoU) is at least `same_control_overlap`. That row is
  updated; otherwise a new control is inserted. A control that is not clear is not saved (FR-01).
  The match is by place only: there are no fingerprints.
- **A person in the photo.** Nothing from that photo is saved (C-05).
- **Watching for a flip (FR-02).** For up to `map_watch_s` the hub asks `recognize` with purpose watch for
  the new controls. When one of them changes state, the photo before the flip and one taken
  `effect_wait_s` later go to `check` with purpose map. The enclave names a device only when the change
  is clear and the device detector finds a device in the changed region, so such a mapping becomes
  `Verified` at once (FR-02, C-08). Without a device it stays `Pending`, and the app asks which device it is.

Every photo, recognize or check that does not come is logged and the scan goes on with what it has: a scan
never moves the hand, so there is no safe side to fall to other than saving less.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session as Db
from sqlalchemy.orm import sessionmaker

from backend.common.ids import new_id
from backend.common.messages import Check, CheckResult, FoundControl, KnownControl, Recognize, RecognizeResult, Sealed
from backend.common.settings import HubSettings, RiskSettings, risk_of
from backend.common.vocab import ControlKind, ControlState, DeviceType
from backend.hub.db.models import Control, Device
from backend.hub.registry import add_control, add_crop, add_mapping, now, verify_mapping
from backend.hub.views import control_view, mapping_view

log = logging.getLogger(__name__)
Ask = Callable[..., Awaitable[Any]]  # HubLink.ask(type, payload, timeout_s, run_id=None)
Photo = Callable[..., Awaitable[Sealed | None]]  # Reader.photo(lock=...)
Emit = Callable[[str, dict], Awaitable[None]]

ACTIONS = {ControlKind.SWITCH: ["press"], ControlKind.POWER_STRIP: ["press"], ControlKind.TOGGLE: ["flip"]}
NO_PHOTO = "(scan: the photo stays sealed)"  # the hub keeps no frame (C-05); the crop row only names the check


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


@dataclass
class Saved:
    control: Control
    new: bool


def save_controls(db: Db, found: list[FoundControl], spot_id: str, s: HubSettings) -> list[Saved]:
    """Same control or new one for each clear control in one photo (FR-01). The caller commits."""
    saved: list[Saved] = []
    taken: set[str] = set()
    for f in found:
        if not f.clear:
            continue
        rows = db.scalars(select(Control).where(Control.kind == f.kind, Control.seen_spot_id == spot_id)).all()
        best, best_overlap = None, 0.0
        for c in rows:
            if c.control_id in taken or not c.box:  # JSON null: saved before boxes were kept
                continue
            overlap = iou(c.box, f.box)
            if overlap > best_overlap:
                best, best_overlap = c, overlap
        if best is not None and best_overlap >= s.same_control_overlap:
            best.state, best.state_confidence = f.state, f.state_confidence
            best.box, best.seen_spot_id, best.seen_at = list(f.box), spot_id, now()
            taken.add(best.control_id)
            saved.append(Saved(best, new=False))
            continue
        c = add_control(
            db, f.kind, f.state, f.state_confidence, ACTIONS[ControlKind(f.kind)], None, spot_id, box=list(f.box)
        )
        db.flush()
        taken.add(c.control_id)
        saved.append(Saved(c, new=True))
    return saved


def find_or_add_device(db: Db, device_type: DeviceType, room: str, risk: RiskSettings) -> Device:
    """A device of this type in this room, or a new one named after its type (wiki: Database > devices)."""
    d = db.scalar(select(Device).where(Device.type == device_type, Device.room == room).order_by(Device.created_at))
    if d is not None:
        return d
    t = now()
    d = Device(
        device_id=new_id("dev"),
        name=str(device_type).replace("_", " "),
        type=device_type,
        room=room,
        risk=risk_of(risk, device_type),
        created_at=t,
        updated_at=t,
    )
    db.add(d)
    return d


@dataclass
class ScanReport:
    scan_id: str
    spot_id: str
    status: str = "done"
    person: bool = False
    saved: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)
    mapped: list[str] = field(default_factory=list)
    reason: str | None = None

    def view(self) -> dict[str, Any]:
        return dict(self.__dict__)


class Scanner:
    def __init__(self, ask: Ask, photo: Photo, db: sessionmaker, s: HubSettings, risk: RiskSettings, emit: Emit):
        self.ask, self.photo, self.db, self.s, self.risk, self.emit = ask, photo, db, s, risk, emit
        self.speed = 1.0  # tests play faster

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds / self.speed)

    async def scan(self, spot_id: str, scan_id: str | None = None) -> ScanReport:
        report = ScanReport(scan_id=scan_id or new_id("sc"), spot_id=spot_id)
        room = self.s.spots.get(spot_id)
        if room is None:
            report.status, report.reason = "failed", f"unknown spot {spot_id}"
            return report
        await self.emit("scan", {"scan_id": report.scan_id, "status": "started", "spot_id": spot_id, "room": room})
        result = await self._recognize("scan", spot_id, room, None)
        if isinstance(result, str):
            report.status, report.reason = "failed", result
            await self.emit("scan", report.view())
            return report
        await self.emit(
            "scan",
            {
                "scan_id": report.scan_id,
                "status": "running",
                "spot_id": spot_id,
                "frame": 1,
                "person": result.person,
                "detections": [c.model_dump(mode="json") for c in result.controls],
            },
        )
        if result.person:  # C-05: nothing from a photo with a person in it
            report.person, report.reason = True, "a person was in the photo, so nothing was saved"
            await self.emit("scan", report.view())
            return report
        with self.db() as db:
            saved = save_controls(db, result.controls, spot_id, self.s)
            db.commit()
            views = [control_view(x.control) for x in saved]
            report.saved = [x.control.control_id for x in saved]
            report.new = [x.control.control_id for x in saved if x.new]
        for v in views:
            await self.emit("control", v)
        if report.new:
            report.mapped = await self.watch_for_flips(spot_id, room, report.new)
        await self.emit("scan", report.view())
        return report

    async def watch_for_flips(self, spot_id: str, room: str, control_ids: list[str]) -> list[str]:
        """FR-02 by watching: the resident flips a new control and the camera sees which device changed."""
        with self.db() as db:
            rows = [db.get(Control, i) for i in control_ids]
            known = {c.control_id: (c.kind, tuple(c.box), c.state) for c in rows if c is not None and c.box}
        mapped: list[str] = []
        loop = asyncio.get_running_loop()
        end = loop.time() + self.s.map_watch_s / self.speed
        before = await self.photo(lock=True)
        while known and loop.time() < end:
            await self.wait(self.s.watch_interval_s)
            req = [KnownControl(control_id=i, kind=k, box=b) for i, (k, b, _) in known.items()]
            photo = await self.photo()
            if photo is None or before is None:
                before = photo
                continue
            result = await self._ask_recognize("watch", spot_id, room, photo, req)
            if isinstance(result, str) or result.person:
                before = photo
                continue
            flipped = [
                c
                for c in result.controls
                if c.control_id in known
                and ControlState.UNKNOWN not in (c.state, known[c.control_id][2])
                and c.state != known[c.control_id][2]
            ]
            if not flipped:
                before = photo
                continue
            f = flipped[0]
            await self.wait(self.s.effect_wait_s)
            after = await self.photo()
            if after is not None:
                mapping_id = await self._map(f, known[f.control_id][2], before, after, room)
                if mapping_id:
                    mapped.append(mapping_id)
            known.pop(f.control_id)
            before = await self.photo(lock=True)
        return mapped

    async def _map(self, f: FoundControl, was: str, before: Sealed, after: Sealed, room: str) -> str | None:
        req = Check(purpose="map", before=[before], after=[after], device_box=None, device_type=None, action=None)
        answer = await self.ask("check", req, self.s.check_timeout_s)
        if answer is None:
            log.warning("no map check for %s", f.control_id)
            return None
        r = CheckResult.model_validate(answer.payload)
        if r.change == "none":
            log.info("map check for %s saw no change: %s", f.control_id, r.reason)
            return None
        with self.db() as db:
            c = db.get(Control, f.control_id)
            c.state, c.state_confidence, c.seen_at = f.state, f.state_confidence, now()
            device = None
            if r.device_type is not None and r.device_box is not None:
                device = find_or_add_device(db, r.device_type, room, self.risk)
                db.flush()
            m = add_mapping(
                db,
                c,
                device.device_id if device else None,
                r.confidence if device else min(r.confidence, 0.5),
                before=add_crop(db, "device_before", NO_PHOTO),
                after=add_crop(db, "device_after", NO_PHOTO),
                device_box=list(r.device_box) if r.device_box else [0.0, 0.0, 1.0, 1.0],
                change_score=r.confidence,
                device_type_seen=r.device_type,
                reason=r.reason,
            )
            m.control_before, m.control_after = was, f.state
            if device is not None:  # C-08: a clear change and a device found in its region
                db.flush()
                verify_mapping(db, m, device.device_id, r.confidence, f"seen: {r.reason}")
            db.commit()
            event = mapping_view(m)
        await self.emit("mapping", event)
        return event["mapping_id"]

    async def _recognize(self, purpose: str, spot_id: str, room: str, known) -> RecognizeResult | str:
        photo = await self.photo()
        if photo is None:
            return "no photo from the camera"
        return await self._ask_recognize(purpose, spot_id, room, photo, known)

    async def _ask_recognize(self, purpose, spot_id, room, photo, known) -> RecognizeResult | str:
        req = Recognize(purpose=purpose, spot_id=spot_id, room=room, photo=photo, known=known)
        answer = await self.ask("recognize", req, self.s.recognize_timeout_s)
        if answer is None:
            return "no answer from the recognizer"
        return RecognizeResult.model_validate(answer.payload)
