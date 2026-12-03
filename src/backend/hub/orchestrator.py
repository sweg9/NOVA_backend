"""Runs what a trigger asks for (FR-05 to FR-12, C-09): the plan, the wireless channels in order, the
visit order for what wireless could not do, the press at each spot, and the run entry for each device.
Every step goes to the app as `app.event`.

Where the answers come from is behind `Answers`: the decision (the enclave's `decide`), the effect check
(the platform's report or the camera's `check`) and the safety gate (`people`). The real answers go over
the link (answers.py); a scenario (scenario.py) gives fixed ones. Rules kept whatever the answers are:

- Wireless first, then the press, and only after wireless failed or when there is none (C-09, L-05).
- The press only after the gate passed right before it (C-04).
- A failed check after a press leads to one more press after a new gate, at most 2 presses (FR-11, L-04).
- `unsure` is looked at once more without pressing again, then stays unsure; the resident chooses retry
  or leave (FR-08, FR-11).
- The emergency stop turns the hand off first, then cancels everything open, a move order too (FR-10).
- A move order passes the safety gate before every leg (C-04) and presses nothing.
- A high-risk device gets a notification after every run, whatever the result (C-03).
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session as Db
from sqlalchemy.orm import sessionmaker

from backend.common.ids import new_id
from backend.common.runlog import MAX_ARM_ATTEMPTS, RunEntry
from backend.common.vocab import (
    Channel,
    CheckAnswer,
    Decision,
    DeviceAction,
    MappingStatus,
    Risk,
    RunResult,
    Stage,
    Trigger,
)
from backend.hub.channels.base import ChannelAdapter, SendResult
from backend.hub.db.models import ChannelRow, Control, Device, Mapping, OpenRun, Routine, Run, Situation
from backend.hub.explain import explain, in_sentence
from backend.hub.learning import LearnSettings, learn
from backend.hub.press import NOT_FOUND, Refound
from backend.hub.ral.base import RobotAbstractionLayer
from backend.hub.runs import write_run
from backend.hub.safety import risk_allows
from backend.hub.views import iso, run_view, situation_view

log = logging.getLogger(__name__)
Emit = Callable[[str, dict[str, Any]], Awaitable[None]]

HOME_SPOT = "dock"
PUSH_MS = 2000  # how long an actuator pushes. The board's cap (MAX_PUSH_MS); not measured on the power strip
# (none at the bench, 2026-11-26): mount the actuator so the switch goes down within it
HOLD_S = 2.0  # how long it stays out on the switch before it pulls back; the board pulls back by itself at 5 s
ACTIVE = ("received", "planning", "waiting_for_answer", "running")
EMERGENCY = "emergency stop"


class Busy(Exception):
    pass


class NotArrived(Exception):
    """Nobody confirmed in the app that the cart stands at the spot (wiki: Modules, linear_actuators)."""


class Step(StrEnum):
    """A run's steps in `run.progress` and the robot's task (API 0.5.0). S4: decide. S5: wireless.
    S6: queued, move, gate, press, check."""

    DECIDE = "decide"
    WIRELESS = "wireless"
    QUEUED = "queued"
    MOVE = "move"
    GATE = "gate"
    PRESS = "press"
    CHECK = "check"


class Answers(Protocol):
    async def decide(self, item: dict[str, Any], paused: bool, trigger: Trigger) -> Decision: ...

    async def look_before(self, device_id: str, channel: Channel) -> None:
        """Just before a wireless command: whatever the effect check will compare against."""

    async def verify(
        self, device_id: str, channel: Channel, action: DeviceAction, sent: SendResult | None
    ) -> tuple[CheckAnswer, str | None]: ...

    async def refind(self, control_id: str | None, run_id: str) -> Refound: ...

    async def gate(self, device_id: str) -> tuple[bool, str | None]: ...

    async def route_gate(self, spot_id: str) -> tuple[bool, str | None]: ...


class SafeAnswers:
    """What the hub does when no answer comes in time (wiki: Hub messages > Answers that do not come):
    only suggest, unsure, and no press. The real answers are answers.LinkAnswers."""

    async def decide(self, item: dict[str, Any], paused: bool, trigger: Trigger) -> Decision:
        return Decision.SUGGEST

    async def look_before(self, device_id: str, channel: Channel) -> None:
        pass

    async def verify(self, device_id, channel, action, sent) -> tuple[CheckAnswer, str | None]:
        return CheckAnswer.UNSURE, "no check answer"

    async def refind(self, control_id: str | None, run_id: str) -> Refound:
        return Refound(found=False, reason=NOT_FOUND)

    async def gate(self, device_id: str) -> tuple[bool, str | None]:
        return False, "no answer from the safety gate"

    async def route_gate(self, spot_id: str) -> tuple[bool, str | None]:
        return False, "no answer from the safety gate"


def now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Robot:
    impl: str
    state: str = "idle"
    spot_id: str = HOME_SPOT
    task: dict[str, Any] | None = None
    plan: list[str] = field(default_factory=list)
    ral_state: str = "idle"

    def view(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "spot_id": self.spot_id,
            "task": self.task,
            "plan": list(self.plan),
            "ral": {"impl": self.impl, "state": self.ral_state},
        }


@dataclass
class RunCtx:
    """One run while it goes on; becomes a RunEntry when it ends."""

    run_id: str
    trigger: Trigger
    device_id: str
    device_name: str
    risk: str
    mapping_id: str | None
    control_id: str | None
    press_spot: str | None
    action: DeviceAction
    confidence: float
    decision: Decision
    routine_id: str | None
    routine_time: str | None
    situation_id: str | None
    retry_of: str | None = None
    approved: bool = False  # the resident said yes to this run (a question, a retry): FR-10 risk check
    started_at: datetime = field(default_factory=now)
    stages: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)


class Orchestrator:
    def __init__(
        self,
        db: sessionmaker,
        ral: RobotAbstractionLayer,
        adapters: dict[Channel, ChannelAdapter],
        answers: Answers,
        emit: Emit,
        *,
        time_zone: str,
        effect_wait_s: float,
        unsure_recheck_s: float,
        actuator: str,
        channel_timeout_s: float = 5.0,
        max_press_tries: int = MAX_ARM_ATTEMPTS,
        learning: LearnSettings | None = None,
        confirm_arrival: bool = False,
        arrive_wait_s: float = 120.0,
        demote_after_rejections: int = 3,
    ):
        self.db = db
        self.ral = ral
        self.adapters = adapters
        self.answers = answers
        self.emit = emit
        self.time_zone = time_zone
        self.effect_wait_s = effect_wait_s
        self.unsure_recheck_s = unsure_recheck_s
        self.actuator = actuator
        self.channel_timeout_s = channel_timeout_s  # FR-07: per channel
        self.max_press_tries = max(1, min(max_press_tries, MAX_ARM_ATTEMPTS))  # FR-11, L-04
        self.learning = learning or LearnSettings()  # FR-12
        self.confirm_arrival = confirm_arrival  # the presenter confirms each move of the pushed cart
        self.arrive_wait_s = arrive_wait_s
        self.arrival: asyncio.Future[bool] | None = None
        self.demote_after_rejections = demote_after_rejections  # FR-04
        self.speed = 1.0  # a scenario may play faster; real runs keep 1
        self.robot = Robot(impl=str(ral.impl))
        self.visits: list[dict[str, Any]] = []
        self.situations: dict[str, dict[str, Any]] = {}  # the ones still going on
        self.open: dict[str, RunCtx] = {}
        self.waiting: dict[str, asyncio.Future[bool]] = {}
        self.route: dict[str, Any] | None = None  # the move order going on, as in `robot.route`
        self.task: asyncio.Task | None = None
        self.task_name: str | None = None

    # --- the one task at a time ----------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self, name: str, work: Callable[[], Awaitable[None]]) -> None:
        if self.busy:
            raise Busy(f"the robot is busy with {self.task_name}")
        if self.robot.state == "stopped":  # a new task after the stop: the hand was reset by the resident
            self.robot.state, self.robot.ral_state = "idle", "idle"
            reset = getattr(self.ral, "reset", None)
            if reset is not None:
                reset()

        async def run() -> None:
            try:
                await work()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("task %s failed", name)
                await self.task_failed(name, e)

        self.task_name = name
        self.task = asyncio.create_task(run(), name=name)

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds / self.speed)

    # --- events --------------------------------------------------------------------------------

    async def notify(self, topic: str, message: str, level: str = "info", **extra: Any) -> None:
        # The hub log keeps what the resident was told, so a gate cancellation or a failure is never only on
        # a screen nobody watched.
        log.log(logging.WARNING if level == "warning" else logging.INFO, "notify %s: %s", topic, message)
        await self.emit("notification", {"level": level, "topic": topic, "message": message, "at": iso(now()), **extra})

    async def robot_event(self) -> None:
        await self.emit("robot", self.robot.view())

    async def visits_event(self) -> None:
        await self.emit("visits", {"visits": self.visits})

    async def progress(
        self, ctx: RunCtx, step: Step, text: str, stage: Stage, channel: Channel | None = None, **outcome: Any
    ) -> None:
        """One step of one run (`run.progress`). `outcome` holds what applies: `wireless` (success, failure,
        no_channel), `gate` (pass, fail), `answer` (yes, no, unsure) and `reason`."""
        method = None if channel is None else ("press" if channel == Channel.ARM else "wireless")
        await self.emit(
            "run.progress",
            {
                "run_id": ctx.run_id,
                "situation_id": ctx.situation_id,
                "device_id": ctx.device_id,
                "stage": stage,
                "step": step,
                "text": text,
                "method": method,
                "channel": channel,
                **outcome,
            },
        )

    async def set_task(
        self, step: Step, text: str, stage: Stage | None = None, ctx: RunCtx | None = None, channel=None
    ) -> None:
        """What the robot does now; for a run, its `run.progress` goes first so the robot never shows a
        newer step than the run."""
        method = None if channel is None else ("press" if channel == Channel.ARM else "wireless")
        self.robot.task = {
            "run_id": ctx.run_id if ctx else None,
            "device_id": ctx.device_id if ctx else None,
            "stage": stage,
            "step": step,
            "text": text,
            "method": method,
            "channel": channel,
        }
        if ctx is not None:
            await self.progress(ctx, step, text, stage, channel)
        await self.robot_event()

    async def move_to(self, spot: str) -> None:
        if self.robot.spot_id == spot:
            return
        self.robot.state, self.robot.ral_state = "moving", "busy"
        await self.robot_event()
        await self.ral.go_to_spot(spot)  # in the prototype a team member pushes the cart
        if self.confirm_arrival and spot != HOME_SPOT:
            await self.wait_for_arrival(spot)
        else:
            await self.wait(2.0)
        self.robot.spot_id = spot
        await self.robot_event()

    async def wait_for_arrival(self, spot: str) -> None:
        """The cart is pushed by hand: wait until the presenter presses Arrived in the app (POST
        /robot/arrived). No answer in `arrive_wait_s` raises NotArrived, and nothing is pressed there."""
        self.robot.state = "waiting"
        self.arrival = asyncio.get_running_loop().create_future()
        await self.robot_event()
        await self.notify("arrive", f"Push the cart to {spot}, then press Arrived.", spot_id=spot)
        try:
            async with asyncio.timeout(self.arrive_wait_s):
                await self.arrival
        except TimeoutError as e:
            raise NotArrived(f"nobody confirmed the cart at {spot}") from e
        finally:
            self.arrival = None
        self.robot.state = "moving"

    async def routine_answers(self, items: list[dict[str, Any]], approved: bool) -> None:
        """FR-04: a yes or no to a routine that asked first is accept or reject feedback; three rejections in
        a row make the routine one step less independent (C-03)."""
        from backend.hub.routines import record_answer

        asked = [i for i in items if i["decision"] == Decision.ASK and i.get("routine_id")]
        for i in asked:
            with self.db() as db:
                out = record_answer(db, i["routine_id"], approved, self.demote_after_rejections)
                db.commit()
            if "demoted" in out:
                before, after = out["demoted"]
                await self.notify(
                    "routine_demoted",
                    f"You said no {self.demote_after_rejections} times in a row, so the routine for the "
                    f"{in_sentence(i['name'])} now does less on its own ({str(after).replace('_', ' ')}).",
                    routine_id=i["routine_id"],
                )

    def arrived(self) -> bool:
        """POST /robot/arrived. False when the robot is not waiting for it."""
        if self.arrival is None or self.arrival.done():
            return False
        self.arrival.set_result(True)
        return True

    async def go_home(self) -> None:
        self.robot.task, self.robot.plan = None, []
        await self.move_to(HOME_SPOT)
        self.robot.state, self.robot.ral_state = "idle", "idle"
        await self.robot_event()

    # --- situations ----------------------------------------------------------------------------

    async def save_situation(self, sit: dict[str, Any]) -> None:
        with self.db() as db:
            row = db.get(Situation, sit["situation_id"])
            if row is None:
                db.add(
                    Situation(
                        situation_id=sit["situation_id"],
                        kind=sit["kind"],
                        trigger=sit["trigger"],
                        summary=sit["summary"],
                        status=sit["status"],
                        plan=sit["plan"],
                        received_at=datetime.fromisoformat(sit["received_at"].replace("Z", "+00:00")),
                        updated_at=now(),
                    )
                )
            else:
                row.status, row.plan, row.updated_at = sit["status"], list(sit["plan"]), now()
            db.commit()
        if sit["status"] in ACTIVE or sit["status"] == "needs_attention":
            self.situations[sit["situation_id"]] = sit
        else:
            self.situations.pop(sit["situation_id"], None)
        await self.emit("situation", sit)

    def plan_item(self, device_id: str, action: DeviceAction) -> dict[str, Any] | None:
        """The device with its Verified mapping, channels and routine; None without a Verified mapping (C-08)."""
        with self.db() as db:
            d = db.get(Device, device_id)
            m = db.scalar(
                select(Mapping).where(Mapping.device_id == device_id, Mapping.status == MappingStatus.VERIFIED)
            )
            if d is None or m is None:
                return None
            channels = db.scalars(
                select(ChannelRow.channel)
                .where(ChannelRow.device_id == device_id)
                .order_by(ChannelRow.success_score.desc())
            ).all()
            r = db.scalar(
                select(Routine).where(
                    Routine.mapping_id == m.mapping_id, Routine.action == action, Routine.removed_at.is_(None)
                )
            )
            return {
                "device_id": d.device_id,
                "name": d.name,
                "room": d.room,
                "risk": d.risk,
                "mapping_id": m.mapping_id,
                "routine_id": r.routine_id if r else None,
                "independence": r.independence if r else None,
                "action": action,
                "decision": None,
                "confidence": m.confidence,
                "method": "wireless" if channels else "press",
                "wireless": {"channel": channels[0], "result": "pending"}
                if channels
                else {"channel": None, "result": "no_channel"},
                "run_id": None,
                "result": None,
                "reason": None,
                "resolution": None,
            }

    async def handle_situation(
        self, kind: str, trigger: Trigger, summary: str, wants: list[tuple[str, DeviceAction]], paused: bool
    ) -> dict[str, Any]:
        sit = {
            "situation_id": new_id("sit"),
            "kind": kind,
            "trigger": trigger,
            "summary": summary,
            "received_at": iso(now()),
            "status": "received",
            "plan": [],
        }
        await self.save_situation(sit)
        await self.notify("situation", summary, situation_id=sit["situation_id"])
        await self.wait(1.5)

        # 1. The plan, device by device, so the screen can show it growing.
        sit["status"] = "planning"
        await self.save_situation(sit)
        for device_id, action in wants:
            item = self.plan_item(device_id, action)
            if item is None:
                continue
            item["decision"] = await self.answers.decide(item, paused, trigger)
            item.pop("independence")
            sit["plan"].append(item)
            await self.save_situation(sit)
            await self.wait(0.6)
        items = sit["plan"]
        if not items or all(i["decision"] == Decision.SUGGEST for i in items):
            sit["status"] = "suggested"
            await self.save_situation(sit)
            await self.notify("suggestion", "I only suggest this time: " + summary, situation_id=sit["situation_id"])
            return sit
        approved: set[str] = set()
        if any(i["decision"] == Decision.ASK for i in items):
            sit["status"] = "waiting_for_answer"
            await self.save_situation(sit)
            fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self.waiting[sit["situation_id"]] = fut
            await self.notify(
                "question",
                "Shall I go ahead? " + summary,
                situation_id=sit["situation_id"],
                choices=["approve", "dismiss"],
            )
            try:
                approved = await fut
            finally:
                self.waiting.pop(sit["situation_id"], None)
            await self.routine_answers(items, approved)
            if not approved:
                sit["status"] = "dismissed"
                await self.save_situation(sit)
                return sit
            for i in items:
                if i["decision"] == Decision.ASK:
                    i["decision"] = Decision.ACT
                    approved.add(i["device_id"])

        # 2. Wireless first, in the order of the device's channels (C-09).
        sit["status"] = "running"
        act = [i for i in items if i["decision"] == Decision.ACT]
        ctxs = {i["device_id"]: self.open_run(trigger, i, sit["situation_id"]) for i in act}
        for device_id in approved:
            if device_id in ctxs:
                ctxs[device_id].approved = True
        for i in act:
            i["run_id"] = ctxs[i["device_id"]].run_id
        await self.save_situation(sit)
        for i in act:
            await self.progress(ctxs[i["device_id"]], Step.DECIDE, "decided to act", Stage.S4)
        for i in act:
            if i["wireless"]["channel"] is None:
                continue
            ctx = ctxs[i["device_id"]]
            # FR-07: every channel in order of score and speed, each within its time limit; the next one only
            # after a failure (FR-08). `unsure` is looked at once more and never leads to another command.
            answer, why = CheckAnswer.NO, None
            for ch, address in self.ranked_channels(ctx.device_id):
                i["wireless"]["channel"] = str(ch)
                answer, why = await self.send_wireless(ctx, ch, address)
                if answer == CheckAnswer.UNSURE:
                    await self.progress(ctx, Step.WIRELESS, f"{ch}: unsure", Stage.S5, ch, answer=answer, reason=why)
                    await self.wait(self.unsure_recheck_s)
                    answer, why = await self.answers.verify(ctx.device_id, ch, ctx.action, None)
                    if answer == CheckAnswer.NO:  # the second look decides only what was unclear (FR-08)
                        answer = CheckAnswer.UNSURE
                result = {CheckAnswer.YES: "success", CheckAnswer.NO: "failure"}.get(answer, "unsure")
                i["wireless"]["result"] = "success" if answer == CheckAnswer.YES else "failure"
                await self.progress(
                    ctx,
                    Step.WIRELESS,
                    f"{ch}: " + {"success": "it worked", "failure": "it did not work"}.get(result, "still unsure"),
                    Stage.S5,
                    ch,
                    wireless=i["wireless"]["result"],
                    answer=answer,
                    reason=None if answer == CheckAnswer.YES else why,
                )
                if answer != CheckAnswer.NO:
                    break
            if answer == CheckAnswer.YES:
                await self.close(ctx, RunResult.SUCCESS)
            elif answer == CheckAnswer.UNSURE:  # C-09: the resident chooses; no press over an unsure command
                await self.close(ctx, RunResult.UNSURE, why)
            else:
                i["wireless"]["reason"] = why
                i["method"] = "press"
                await self.save_situation(sit)

        # 3. The visit order for what wireless could not do; then the robot goes on its own.
        todo = [ctxs[i["device_id"]] for i in act if i["result"] is None]
        if todo:
            by_spot: dict[str, list[RunCtx]] = {}
            for ctx in todo:
                by_spot.setdefault(ctx.press_spot or HOME_SPOT, []).append(ctx)
            for spot, group in by_spot.items():
                for ctx in group:
                    item = next(i for i in act if i["device_id"] == ctx.device_id)
                    no_channel = item["wireless"]["result"] == "no_channel"
                    if no_channel:
                        await self.progress(ctx, Step.WIRELESS, "no wireless channel", Stage.S5, wireless="no_channel")
                    self.add_visit(ctx, spot, "no_channel" if no_channel else "wireless_failed")
                    await self.progress(ctx, Step.QUEUED, "waits for the robot", Stage.S6, Channel.ARM)
            self.robot.plan = [v["spot_id"] for v in self.visits if v["status"] == "waiting"]
            await self.visits_event()
            await self.robot_event()
            await self.wait(1.0)
            for v in [v for v in self.visits if v["situation_id"] == sit["situation_id"] and v["status"] == "waiting"]:
                await self.press_visit(v, self.open[v["run_id"]])
            await self.go_home()

        sit["status"] = self.situation_end(sit)
        await self.save_situation(sit)
        return sit

    @staticmethod
    def situation_end(sit: dict[str, Any]) -> str:
        settled = all(i["result"] in (RunResult.SUCCESS, None) or i["resolution"] == "leave" for i in sit["plan"])
        return "done" if settled else "needs_attention"

    def answer(self, situation_id: str, yes: bool) -> bool:
        fut = self.waiting.get(situation_id)
        if fut is None or fut.done():
            return False
        fut.set_result(yes)
        return True

    # --- one run -------------------------------------------------------------------------------

    def open_run(
        self,
        trigger: Trigger,
        item: dict[str, Any],
        situation_id: str | None,
        retry_of: str | None = None,
        db: Db | None = None,
    ) -> RunCtx:
        """Writes the `open_runs` row. With `db` (a request's session) the row joins that transaction and the
        caller commits: a second session would wait on the request's write lock (`database is locked`)."""
        if db is not None:
            return self._open_run(db, trigger, item, situation_id, retry_of)
        with self.db() as own:
            ctx = self._open_run(own, trigger, item, situation_id, retry_of)
            own.commit()
        return ctx

    def _open_run(
        self, db: Db, trigger: Trigger, item: dict[str, Any], situation_id: str | None, retry_of: str | None
    ) -> RunCtx:
        m = db.get(Mapping, item["mapping_id"])
        c = db.get(Control, m.control_id) if m else None
        r = db.get(Routine, item["routine_id"]) if item.get("routine_id") else None
        ctx = RunCtx(
            run_id=new_id("r"),
            trigger=trigger,
            device_id=item["device_id"],
            device_name=item["name"],
            risk=item["risk"],
            mapping_id=item["mapping_id"],
            control_id=c.control_id if c else None,
            press_spot=c.press_spot_id if c else None,
            action=DeviceAction(item["action"]),
            confidence=item["confidence"],
            decision=Decision(item["decision"]),
            routine_id=item.get("routine_id"),
            routine_time=r.time if r else None,
            situation_id=situation_id,
            retry_of=retry_of,
        )
        ctx.stages.append({"stage": Stage.S4, "status": "ok", "latency_ms": 900})
        db.add(
            OpenRun(
                run_id=ctx.run_id,
                trigger=trigger,
                routine_id=ctx.routine_id,
                device_id=ctx.device_id,
                mapping_id=ctx.mapping_id,
                action=ctx.action,
                decision=ctx.decision,
                confidence=ctx.confidence,
                risk=ctx.risk,
                phase="running",
                started_at=ctx.started_at,
                dedup_key=f"{ctx.device_id}:{ctx.action}",
                situation_id=situation_id,
            )
        )
        self.open[ctx.run_id] = ctx
        return ctx

    def attempt(self, ctx: RunCtx, channel: Channel, answer: CheckAnswer, latency_ms: int, reason: str | None) -> None:
        arm = channel == Channel.ARM
        a = {
            "channel": channel,
            "latency_ms": latency_ms,
            "answer": answer,
            "source": "platform" if channel in (Channel.WIFI, Channel.BT) else "camera",
        }
        if arm:
            a["gate"] = "pass"
        ctx.attempts.append(a)
        ctx.stages.append(
            {
                "stage": Stage.S6 if arm else Stage.S5,
                "status": "ok" if answer == CheckAnswer.YES else "fail",
                "latency_ms": latency_ms,
                "reason": reason,
            }
        )

    def ranked_channels(self, device_id: str) -> list[tuple[Channel, dict | None]]:
        """The device's wireless channels, best first: the score, then the speed (FR-07)."""
        with self.db() as db:
            rows = db.scalars(
                select(ChannelRow)
                .where(ChannelRow.device_id == device_id, ChannelRow.channel != Channel.ARM)
                .order_by(ChannelRow.success_score.desc(), ChannelRow.latency_ms)
            ).all()
            return [(Channel(r.channel), r.address) for r in rows]

    async def send_wireless(
        self, ctx: RunCtx, channel: Channel, address: dict | None = None
    ) -> tuple[CheckAnswer, str | None]:
        await self.set_task(Step.WIRELESS, f"send over {channel}", Stage.S5, ctx, channel)
        t = now()
        adapter = self.adapters.get(channel)
        sent, why = None, None
        if adapter is None:
            why = f"no {channel} adapter on the hub"
        else:
            try:  # FR-07: each channel within channel_timeout_s
                # asyncio.timeout, not wait_for: on 3.11 wait_for can swallow the emergency stop's cancel
                async with asyncio.timeout(self.channel_timeout_s):
                    reachable = await adapter.reachable(ctx.device_id, address)
                if not reachable:
                    why = f"{channel} cannot reach the device"
                else:
                    await self.answers.look_before(ctx.device_id, channel)
                    async with asyncio.timeout(self.channel_timeout_s):
                        sent = await adapter.send(ctx.device_id, address, ctx.action)
            except TimeoutError:
                why = f"no answer over {channel} within {self.channel_timeout_s:g} s"
            except Exception as e:  # an adapter error is a failed channel, never a crashed run (C-09)
                log.warning("%s adapter failed for %s: %s", channel, ctx.device_id, e)
                why = f"the {channel} adapter failed"
        await self.wait(1.2)
        if sent is None or not sent.sent:
            answer, why = CheckAnswer.NO, (sent.reason if sent and sent.reason else why or f"no answer over {channel}")
        else:
            answer, why = await self.answers.verify(ctx.device_id, channel, ctx.action, sent)
        self.attempt(ctx, channel, answer, int((now() - t).total_seconds() * 1000), why)
        return answer, why

    def add_visit(self, ctx: RunCtx, spot: str, reason: str) -> dict[str, Any]:
        v = {
            "visit_id": new_id("vis"),
            "order": sum(1 for x in self.visits if x["status"] == "waiting") + 1,
            "situation_id": ctx.situation_id,
            "spot_id": spot,
            "control_id": ctx.control_id,
            "device_id": ctx.device_id,
            "run_id": ctx.run_id,
            "reason": reason,
            "status": "waiting",
        }
        self.visits = [x for x in self.visits if x["status"] in ("waiting", "moving", "pressing", "checking")]
        self.visits.append(v)
        return v

    async def press_visit(self, v: dict[str, Any], ctx: RunCtx) -> None:
        async def status(s: str) -> None:
            v["status"] = s
            await self.visits_event()

        await status("moving")
        await self.set_task(Step.MOVE, "drive to the switch", Stage.S6, ctx, Channel.ARM)
        try:
            await self.move_to(v["spot_id"])
        except NotArrived as e:  # no press where the cart may not be (C-04)
            why = str(e)
            await self.progress(ctx, Step.MOVE, why, Stage.S6, Channel.ARM, reason=why)
            ctx.stages.append({"stage": Stage.S6, "status": "skipped", "latency_ms": 0, "reason": why})
            await self.close(ctx, RunResult.CANCELLED, why)
            await status("cancelled")
            self.robot.state = "idle"
            await self.robot_event()
            return
        if self.robot.plan and self.robot.plan[0] == v["spot_id"]:
            self.robot.plan.pop(0)
        # FR-10 check 1: the risk class must allow the press (a high-risk device on only after a yes).
        ok, why = risk_allows(ctx.risk, ctx.action, ctx.approved)
        if not ok:
            await self.progress(
                ctx, Step.GATE, f"safety gate failed: {why}", Stage.S6, Channel.ARM, gate="fail", reason=why
            )
            ctx.stages.append({"stage": Stage.S6, "status": "skipped", "latency_ms": 0, "reason": why})
            await self.close(ctx, RunResult.CANCELLED, why)
            await status("cancelled")
            return
        # FR-09 (check 2): find the control again from where the robot stands, and get the press plan. Not
        # found: no press (C-04: the control's position must be reliable).
        await status("pressing")
        await self.set_task(Step.GATE, "find the switch again", Stage.S6, ctx, Channel.ARM)
        found = await self.answers.refind(ctx.control_id, ctx.run_id)
        if not found.found:
            why = found.reason or NOT_FOUND
            await self.progress(
                ctx, Step.GATE, f"switch not found: {why}", Stage.S6, Channel.ARM, gate="fail", reason=why
            )
            ctx.stages.append({"stage": Stage.S6, "status": "skipped", "latency_ms": 0, "reason": why})
            await self.close(ctx, RunResult.CANCELLED, why)
            await status("cancelled")
            return
        actuator = found.actuator or self.actuator
        push_ms = found.push_ms or PUSH_MS
        # FR-11: a failed check (`no`) leads to one more press, after a new gate; at most MAX_ARM_ATTEMPTS
        # presses (L-04). `unsure` is looked at once more and never pressed again (FR-08, C-09), even when
        # that second look says `no`: the camera could not tell, and a toggle pressed again would undo a
        # press that worked.
        for n in range(1, self.max_press_tries + 1):
            again = n > 1
            await status("pressing")
            self.robot.state = "pressing"
            await self.set_task(
                Step.GATE,
                "safety gate before the second press" if again else "safety gate: no person in the work area",
                Stage.S6,
                ctx,
                Channel.ARM,
            )
            ok, why = await self.answers.gate(ctx.device_id)
            await self.wait(1.0)
            await self.progress(
                ctx,
                Step.GATE,
                "safety gate passed" if ok else f"safety gate failed: {why}",
                Stage.S6,
                Channel.ARM,
                gate="pass" if ok else "fail",
                reason=None if ok else why,
            )
            if not ok:  # C-04: no press
                ctx.stages.append({"stage": Stage.S6, "status": "skipped", "latency_ms": 0, "reason": why})
                await self.close(ctx, RunResult.CANCELLED, why)
                await status("cancelled")
                return
            t = now()
            await self.set_task(Step.PRESS, "press again" if again else "press", Stage.S6, ctx, Channel.ARM)
            await self.ral.press(actuator, push_ms)
            await self.wait(HOLD_S)
            await self.ral.release(actuator)
            self.robot.state = "checking"
            await status("checking")
            await self.set_task(Step.CHECK, "check the effect with the camera", Stage.S6, ctx, Channel.ARM)
            await self.wait(self.effect_wait_s)
            answer, why = await self.answers.verify(ctx.device_id, Channel.ARM, ctx.action, None)
            was_unsure = answer == CheckAnswer.UNSURE
            if was_unsure:  # FR-08: one more look, never another press
                await self.progress(ctx, Step.CHECK, "unsure", Stage.S6, Channel.ARM, answer=answer, reason=why)
                await self.set_task(
                    Step.CHECK, "unsure: look once more without pressing again", Stage.S6, ctx, Channel.ARM
                )
                await self.wait(self.unsure_recheck_s)
                answer, why = await self.answers.verify(ctx.device_id, Channel.ARM, ctx.action, None)
            more = answer == CheckAnswer.NO and not was_unsure and n < self.max_press_tries
            await self.progress(
                ctx,
                Step.CHECK,
                {
                    CheckAnswer.YES: "it worked",
                    CheckAnswer.NO: "it did not work: press once more" if more else "it did not work",
                }.get(answer, "still unsure"),
                Stage.S6,
                Channel.ARM,
                answer=answer,
                reason=None if answer == CheckAnswer.YES else why,
            )
            self.attempt(ctx, Channel.ARM, answer, int((now() - t).total_seconds() * 1000), why)
            if not more:
                break
        if answer == CheckAnswer.NO and n > 1:
            why = f"pressed twice: {why or 'the check saw no change'}"
        result = {CheckAnswer.YES: RunResult.SUCCESS, CheckAnswer.NO: RunResult.FAILURE}.get(answer, RunResult.UNSURE)
        await self.close(ctx, result, why)
        await status("done" if result == RunResult.SUCCESS else "failed")

    async def close(self, ctx: RunCtx, result: RunResult, reason: str | None = None) -> None:
        if result != RunResult.SUCCESS and not reason:
            reason = {RunResult.FAILURE: "the check saw no change", RunResult.UNSURE: "the check could not tell"}.get(
                result, EMERGENCY
            )
        ctx.stages.append({"stage": Stage.S7, "status": "ok", "latency_ms": 120})
        last = ctx.attempts[-1] if ctx.attempts else None
        channel = Channel(last["channel"]) if last else None
        entry = RunEntry(
            run_id=ctx.run_id,
            trigger=ctx.trigger,
            started_at=ctx.started_at,
            intent=f"turn {ctx.action} the {in_sentence(ctx.device_name)}",
            device_id=ctx.device_id,
            risk=ctx.risk,
            confidence=ctx.confidence,
            decision=ctx.decision,
            channel=channel,
            result=result,
            reason=None if result == RunResult.SUCCESS else reason,
            checks={
                "source": last["source"] if last else None,
                "main": last["answer"] if last else None,
                "second": None,
                "disagree": False,
            },
            stages=ctx.stages,
            attempts=ctx.attempts,
            explanation=explain(
                device_name=ctx.device_name,
                action=ctx.action,
                trigger=ctx.trigger,
                started_at=ctx.started_at,
                time_zone=self.time_zone,
                result=result,
                channel=channel,
                reason=reason,
                routine_time=ctx.routine_time,
                retried=ctx.retry_of is not None,
            ),
        )
        with self.db() as db:
            row = write_run(
                db,
                entry,
                ended_at=now(),
                routine_id=ctx.routine_id,
                mapping_id=ctx.mapping_id,
                situation_id=ctx.situation_id,
            )
            if result == RunResult.SUCCESS and ctx.control_id:
                c = db.get(Control, ctx.control_id)
                c.state, c.seen_at = ctx.action, now()
            learned = learn(  # FR-12, in the same transaction as the run entry
                db,
                entry,
                mapping_id=ctx.mapping_id,
                control_id=ctx.control_id,
                press_spot=self.robot.spot_id,
                s=self.learning,
            )
            db.commit()
            view = run_view(row, retry_of=ctx.retry_of)
        self.open.pop(ctx.run_id, None)
        if learned.stale:
            await self.notify(
                "mapping_stale",
                f"I will check again which device the switch of the {in_sentence(ctx.device_name)} runs.",
                level="warning",
                device_id=ctx.device_id,
            )
        log.log(
            logging.INFO if result == RunResult.SUCCESS else logging.WARNING,
            "run %s (%s, %s): %s%s",
            ctx.run_id,
            ctx.device_name,
            channel or "no channel",
            result,
            "" if result == RunResult.SUCCESS else f": {reason}",
        )
        sit = self.situations.get(ctx.situation_id or "")
        if sit is not None:
            for i in sit["plan"]:
                if i["run_id"] == ctx.run_id:
                    i["result"], i["reason"] = result, entry.reason
            await self.save_situation(sit)
        await self.emit("run.result", view)
        if result in (RunResult.FAILURE, RunResult.UNSURE):
            await self.notify(
                "run_failed",
                entry.explanation,
                level="warning",
                run_id=ctx.run_id,
                device_id=ctx.device_id,
                situation_id=ctx.situation_id,
                choices=["retry", "leave"],
            )
        elif ctx.risk == Risk.HIGH:  # C-03: a notification on every run of a high-risk device
            await self.notify(
                "high_risk_run",
                entry.explanation,
                level="warning" if result == RunResult.CANCELLED else "info",
                run_id=ctx.run_id,
                device_id=ctx.device_id,
                situation_id=ctx.situation_id,
            )

    # --- after a failure, the resident chooses (C-09) -------------------------------------------

    def settled_run(self, run_id: str) -> tuple[Run, dict[str, Any] | None]:
        """The ended run and its plan item, if it came from a situation still kept in memory or the table."""
        with self.db() as db:
            run = db.get(Run, run_id)
            if run is None:
                raise KeyError(run_id)
            sit = next((s for s in self.situations.values() if any(i["run_id"] == run_id for i in s["plan"])), None)
            if sit is None:
                rows = db.scalars(select(Situation).order_by(Situation.received_at.desc()).limit(50)).all()
                for row in rows:
                    if any(i["run_id"] == run_id for i in row.plan):
                        sit = situation_view(row)
                        break
            return run, sit

    def start_retry(self, db: Db, run: Run, sit: dict[str, Any] | None) -> RunCtx | None:
        """Opens the new run in `db`, the request's session, and starts the robot on it; None without a
        Verified mapping (C-08). Raises Busy before anything is written. The task first runs after the
        request commits, since the handler does not await in between."""
        if self.busy:
            raise Busy(f"the robot is busy with {self.task_name}")
        item = self.plan_item(run.device_id, action_of(run, sit))
        if item is None:
            return None
        item["decision"] = Decision.ACT
        ctx = self.open_run(
            Trigger(run.trigger), item, sit["situation_id"] if sit else None, retry_of=run.run_id, db=db
        )
        ctx.approved = True  # the resident asked for this try
        self.start("retry", lambda: self.retry(ctx, run, sit))
        return ctx

    async def retry(self, ctx: RunCtx, run: Run, sit: dict[str, Any] | None) -> None:
        if sit is not None:
            for i in sit["plan"]:
                if i["run_id"] == run.run_id:
                    i.update(run_id=ctx.run_id, result=None, reason=None, resolution="retry")
            sit["status"] = "running"
            await self.save_situation(sit)
        await self.progress(ctx, Step.DECIDE, "you asked to try again", Stage.S4)
        v = self.add_visit(ctx, ctx.press_spot or HOME_SPOT, "requested")
        self.robot.plan = [v["spot_id"]]
        await self.visits_event()
        await self.progress(ctx, Step.QUEUED, "waits for the robot", Stage.S6, Channel.ARM)
        await self.press_visit(v, ctx)
        await self.go_home()
        if sit is not None:
            sit["status"] = self.situation_end(sit)
            await self.save_situation(sit)

    async def leave(self, run: Run, sit: dict[str, Any] | None) -> None:
        if sit is not None:
            for i in sit["plan"]:
                if i["run_id"] == run.run_id:
                    i["resolution"] = "leave"
            sit["status"] = self.situation_end(sit)
            await self.save_situation(sit)
        await self.notify("left_as_is", f"Left as it is: {run.entry['intent']}.", run_id=run.run_id)

    # --- control-method registration (FR-03) ----------------------------------------------------

    def start_channel_test(
        self, device_id: str, candidates: list[tuple[Channel, dict | None]], action: DeviceAction
    ) -> None:
        """Tests each wireless channel of the device (channels/register.py); the result comes as a
        `notification` with topic `channels`. Raises Busy: an IR test needs the camera."""
        from backend.hub.channels.register import register_channels

        async def work() -> None:
            await self.set_task(Step.WIRELESS, "test the wireless channels")
            reg = await register_channels(
                self.db, device_id, candidates, self.adapters, self.answers, action, wait_s=self.channel_timeout_s
            )
            kept = ", ".join(reg.kept) or "none"
            message = (
                f"Wireless channels that worked: {kept}."
                if reg.kept
                else "No wireless channel worked, so I will press its switch. Pick a method or check the device."
            )
            await self.notify("channels", message, level="info" if reg.kept else "warning", **reg.view())

        self.start("channel_test", work)

    # --- a scan at one spot (FR-01, FR-02) ------------------------------------------------------

    def start_scan(self, spot_id: str, scanner: Any) -> str:
        """Drives to the spot and runs `scanner.scan` there (scan.Scanner). Raises Busy. Returns the scan id."""
        scan_id = new_id("sc")

        async def work() -> None:
            await self.move_to(spot_id)
            self.robot.state = "scanning"
            await self.robot_event()
            try:
                await scanner.scan(spot_id, scan_id)
            finally:
                if self.robot.state == "scanning":
                    self.robot.state = "idle"
                    await self.robot_event()

        self.start("scan", work)
        return scan_id

    # --- a move order from the resident (FR-09, FR-10) --------------------------------------------

    def start_route(self, stops: list[str]) -> dict[str, Any]:
        """`stops` are spot ids, already resolved. Raises Busy."""
        if self.busy:
            raise Busy(f"the robot is busy with {self.task_name}")
        order = {"route_id": new_id("mv"), "stops": list(stops), "reached": 0, "state": "moving", "reason": None}
        self.start("route", lambda: self.drive(order))
        self.route = order
        return order

    async def route_event(self) -> None:
        if self.route is not None:
            await self.emit("robot.route", dict(self.route))

    async def drive(self, order: dict[str, Any]) -> None:
        await self.route_event()
        self.robot.plan = list(order["stops"])
        for spot in order["stops"]:
            await self.set_task(Step.GATE, f"safety gate: nobody on the way to {spot}")
            ok, why = await self.answers.route_gate(spot)
            if not ok:  # C-04: no movement
                order.update(state="cancelled", reason=f"safety gate failed: {why}")
                self.robot.task, self.robot.plan = None, []
                self.robot.state, self.robot.ral_state = "idle", "idle"
                await self.route_event()
                await self.robot_event()
                await self.notify("route_cancelled", f"I did not move: {why}.", "warning", route_id=order["route_id"])
                return
            await self.set_task(Step.MOVE, f"go to {spot}")
            try:
                await self.move_to(spot)
            except NotArrived as e:
                order.update(state="cancelled", reason=str(e))
                self.robot.task, self.robot.plan = None, []
                self.robot.state, self.robot.ral_state = "idle", "idle"
                await self.route_event()
                await self.robot_event()
                return
            if self.robot.plan and self.robot.plan[0] == spot:
                self.robot.plan.pop(0)
            order["reached"] += 1
            await self.route_event()
        order["state"] = "done"
        self.robot.task, self.robot.plan = None, []
        self.robot.state, self.robot.ral_state = "idle", "idle"
        await self.route_event()
        await self.robot_event()

    # --- emergency stop (FR-10) -----------------------------------------------------------------

    async def stop(self) -> str:
        """The hand first; then the task, the questions, the open runs, the visits and the situations."""
        ral = await self.stop_hand()
        if self.busy:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        await self.wind_down(EMERGENCY)
        await self.notify("stop", "Emergency stop: the hand stopped and the current run was cancelled.", "warning")
        return ral

    async def task_failed(self, name: str, error: Exception) -> None:
        """A task died on an error (C-04, FR-12): as after a stop, the hand stops and what was going on is
        cancelled, and the resident is told; the next task resets the hand, as after a stop."""
        why = f"the hub hit an error ({type(error).__name__})"
        try:
            await self.stop_hand()
            await self.wind_down(why)
        except Exception:
            log.exception("winding down after task %s failed", name)
        with contextlib.suppress(Exception):  # the event link itself may be what failed; the log has it
            await self.notify(
                "task_failed",
                f"I stopped: {why} during {name}. The hand stopped and the current run was cancelled.",
                "warning",
                task=name,
            )

    async def stop_hand(self) -> str:
        try:
            await self.ral.stop()
            ral = "stopped"
        except Exception:
            log.exception("the RAL did not stop")
            ral = "error"
        self.robot.state, self.robot.ral_state, self.robot.task, self.robot.plan = "stopped", ral, None, []
        return ral

    async def wind_down(self, reason: str) -> None:
        """Cancels the questions, the open runs, the visits, the situations and the move order."""
        for fut in self.waiting.values():
            if not fut.done():
                fut.cancel()
        self.waiting.clear()
        for ctx in list(self.open.values()):
            try:
                await self.close(ctx, RunResult.CANCELLED, reason)
            except Exception:  # one run that cannot be written must not leave the others open
                log.exception("could not close run %s", ctx.run_id)
                self.open.pop(ctx.run_id, None)
        for v in self.visits:
            if v["status"] in ("waiting", "moving", "pressing", "checking"):
                v["status"] = "cancelled"
        for sit in list(self.situations.values()):
            if sit["status"] in ACTIVE:
                sit["status"] = "cancelled"
                await self.save_situation(sit)
        if self.route is not None and self.route["state"] == "moving":
            self.route.update(state="cancelled", reason=reason)
            await self.route_event()
        await self.visits_event()
        await self.robot_event()


def action_of(run: Run, sit: dict[str, Any] | None) -> DeviceAction:
    """The run's action: from its plan item, or from its intent ("turn off the ...") when it had no situation."""
    for i in (sit or {}).get("plan", []):
        if i["run_id"] == run.run_id:
            return DeviceAction(i["action"])
    return DeviceAction(run.entry["intent"].split()[1])
