"""The Safety Guard: the gate before every movement of the hand (FR-10, C-04).

Before a press, in this order, and the first that fails cancels the run with its reason:

1. **Risk.** The risk class must allow the press (FR-06, C-03). A high-risk device is turned on only
   after the resident said yes for this run; turning it off follows the low-risk rules.
2. **Position.** The control is found again where it was saved and the press plan names an actuator the
   hub has (`refind`, FR-09; press.py).
3. **People.** No person or pet in the work area of the actuators, on a photo taken just before the press
   (`people`; answers.py). Asked again before the second press (FR-11).

Before every leg of a move order, check 3 runs on the whole view instead (the route). No answer in time
means no movement: every check goes on the safe side.
"""

from backend.common.vocab import DeviceAction, Risk

HIGH_RISK_ON = "a high-risk device is turned on only after you say yes"


def risk_allows(risk: str, action: str, approved: bool) -> tuple[bool, str | None]:
    """Check 1. `approved`: the resident answered yes to this run's question."""
    if risk == Risk.HIGH and action == DeviceAction.ON and not approved:
        return False, HIGH_RISK_ON
    return True, None
