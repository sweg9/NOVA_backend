"""Channel scores, mapping confidence and Stale, and the press spot, in the run's transaction (FR-12;
wiki: Database > runs).

Called by the orchestrator with the run entry it is about to write, in the same session, so the log and
what was learned from it are committed together.

- **Channel score.** For each wireless attempt (`IR`, `WIFI`, `BT`) with a `yes` or `no` answer, the
  device's channel row gets a running average: the newest result counts `channel_newest_weight` (30%).
  The latency is averaged the same way. An `unsure` answer teaches nothing.
- **Link confidence.** A camera check after a press is a check of the mapping too: `yes` adds
  `link_confidence_step` to the mapping's confidence, `no` takes it away. Below `stale_below` the mapping
  becomes `Stale` and is verified again before it is used (C-08).
- **Press spot.** After a press that worked, the spot where the robot stood is saved as the control's
  press spot.

Routine priority follows the resident's accept and reject answers (app.py, FR-04), not the runs.
"""

from dataclasses import dataclass

from sqlalchemy.orm import Session as Db

from backend.common.runlog import RunEntry
from backend.common.vocab import Channel, CheckAnswer, MappingStatus, RunResult
from backend.hub.db.models import ChannelRow, Control, Mapping
from backend.hub.registry import now

WIRELESS = (Channel.IR, Channel.WIFI, Channel.BT)


@dataclass(frozen=True)
class LearnSettings:
    channel_newest_weight: float = 0.3  # FR-12
    link_confidence_step: float = 0.05
    stale_below: float = 0.2


@dataclass
class Learned:
    """What changed, for the log and the tests."""

    channels: dict[str, float]
    mapping_confidence: float | None = None
    stale: bool = False
    press_spot: str | None = None


def learn(
    db: Db,
    entry: RunEntry,
    *,
    mapping_id: str | None,
    control_id: str | None,
    press_spot: str | None,
    s: LearnSettings,
) -> Learned:
    out = Learned(channels={})
    t = now()
    w = s.channel_newest_weight
    for a in entry.attempts:
        channel, answer = Channel(a.channel), CheckAnswer(a.answer)
        if channel not in WIRELESS or answer == CheckAnswer.UNSURE:
            continue
        row = db.get(ChannelRow, (entry.device_id, channel))
        if row is None:
            continue
        hit = 1.0 if answer == CheckAnswer.YES else 0.0
        row.success_score = round((1 - w) * row.success_score + w * hit, 4)
        row.latency_ms = int(round((1 - w) * row.latency_ms + w * a.latency_ms))
        row.tries = (row.tries or 0) + 1
        row.updated_at = t
        out.channels[str(channel)] = row.success_score

    presses = [a for a in entry.attempts if Channel(a.channel) == Channel.ARM]
    m = db.get(Mapping, mapping_id) if mapping_id else None
    if m is not None and presses:
        last = CheckAnswer(presses[-1].answer)
        if last != CheckAnswer.UNSURE:
            step = s.link_confidence_step if last == CheckAnswer.YES else -s.link_confidence_step
            m.confidence = round(min(1.0, max(0.0, m.confidence + step)), 4)
            m.updated_at = t
            out.mapping_confidence = m.confidence
            if m.confidence < s.stale_below and m.status == MappingStatus.VERIFIED:
                m.status = MappingStatus.STALE
                m.status_reason = f"confidence fell to {m.confidence:.2f} after presses the camera did not confirm"
                out.stale = True

    if entry.result == RunResult.SUCCESS and entry.channel == Channel.ARM and control_id and press_spot:
        c = db.get(Control, control_id)
        if c is not None:
            c.press_spot_id = press_spot
            out.press_spot = press_spot
    return out
