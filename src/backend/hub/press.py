"""At the press spot: `refind` for the control's box and the press plan, before the gate and the press
(FR-09, C-04; wiki: Hub messages > refind).

The orchestrator asks `Answers.refind(control_id)` once it stands at the press spot. The answer is a
`Refound`: whether the control is where it was saved, and which actuator pushes for how long. A control
that is not found is never pressed: the run is cancelled with the reason, as for a failed gate (C-04).

The press plan comes from the enclave's motion planner (C-13). The hub only checks that the actuator is one
it has and caps the push time at the board's limit, so a wrong plan cannot push longer than the firmware
allows.
"""

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session as Db

from backend.common.messages import ActuatorFaces, PressPlan, Refind, RefindControl, RefindResult, Sealed
from backend.common.settings import HubSettings
from backend.hub.db.models import Control

log = logging.getLogger(__name__)

NOT_FOUND = "control not found"
NO_BOX = "the control's place is not saved; scan it first"


@dataclass(frozen=True)
class Refound:
    found: bool
    actuator: str | None = None  # None: the orchestrator's default actuator
    push_ms: int | None = None  # None: the orchestrator's default push time
    reason: str | None = None


FOUND_BY_DEFAULT = Refound(found=True)  # scripted runs and tests: the control is where it was


def refind_request(db: Db, control_id: str | None, photo: Sealed, s: HubSettings) -> Refind | str:
    """The `refind` message for this control, or why it cannot be asked."""
    c = db.get(Control, control_id) if control_id else None
    if c is None:
        return NOT_FOUND
    if not c.box:
        return NO_BOX
    return Refind(
        photo=photo,
        control=RefindControl(
            control_id=c.control_id,
            kind=c.kind,
            box=tuple(c.box),
            fingerprint=_fingerprint(c.fingerprint),
        ),
        actuators=[ActuatorFaces(id=a.id, faces=a.faces) for a in s.actuators],
    )


def read_result(r: RefindResult, s: HubSettings, max_push_ms: int) -> Refound:
    """The enclave's answer as the orchestrator needs it; an unknown actuator is not pressed (C-04)."""
    if not r.found:
        return Refound(found=False, reason=r.reason or NOT_FOUND)
    if r.plan is None:
        return Refound(found=True, reason=r.reason)
    known = {a.id for a in s.actuators}
    plan: PressPlan = r.plan
    if plan.actuator not in known:
        log.warning("refind planned actuator %s, which the hub does not have", plan.actuator)
        return Refound(found=False, reason=f"the plan names an unknown actuator {plan.actuator}")
    return Refound(found=True, actuator=plan.actuator, push_ms=min(plan.push_ms, max_push_ms), reason=r.reason)


def _fingerprint(raw: bytes | None):
    if not raw:
        return None
    import numpy as np

    return [float(x) for x in np.frombuffer(raw, dtype="<f4")]
