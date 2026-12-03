"""Starts the hub parts from settings/hub.yaml: the database, the RAL and the link to the server.

Built so far: the records and the app's calls (app.py), the orchestrator with the emergency stop, the
link with its heartbeat, the real answers over the link with the Reader's photos (answers.py, camera.py),
the scan (scan.py, `POST /scans`), the watch for the resident's uses (watch.py), the routine, sensor and
habit triggers (triggers.py), and the demo scenarios as a trigger source (--demo-scenarios).
"""

import asyncio
import logging
import os
from pathlib import Path

from alembic import command
from alembic.config import Config

from backend.common.messages import HubStatus, RalStatus, StopDone
from backend.common.settings import REPO, HubSettings, RiskSettings, load
from backend.hub.answers import LinkAnswers
from backend.hub.app import AppHandlers
from backend.hub.camera import Reader, camera_api, exposure_for, opencv_opener
from backend.hub.channels import make_adapters
from backend.hub.db.session import make_engine, make_sessionmaker
from backend.hub.learning import LearnSettings
from backend.hub.link import HubLink
from backend.hub.orchestrator import Orchestrator
from backend.hub.ral import make_ral
from backend.hub.runs import end_left_open
from backend.hub.scan import Scanner
from backend.hub.seal import data_keys
from backend.hub.triggers import Triggers
from backend.hub.watch import Watcher

log = logging.getLogger(__name__)


def migrate(database_url: str) -> None:
    """Brings the database to the newest migration; creates the file and its folder if needed."""
    if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
        Path(database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    cfg = Config(str(REPO / "alembic.ini"))
    old = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url  # migrations/env.py reads it
    try:
        command.upgrade(cfg, "head")
    finally:
        if old is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old


def build(
    s: HubSettings, server_url: str, hub_token: str, password_hash: str | None, demo_scenarios: bool = False
) -> HubLink:
    db = make_sessionmaker(make_engine(s.database_url))
    with db() as session:
        ended = end_left_open(session, s.time_zone)
    if ended:
        log.warning("ended %d runs left open by a restart", ended)
    ral = make_ral(s.hand, s.serial_port, [a.id for a in s.actuators], s.sim_port)

    async def emit(kind: str, data: dict) -> None:
        await link.event(kind, data)

    kms: list = []  # one KMS client, made at the first photo; SealError while kms_key_id is not set

    def keys():
        if not kms:
            kms.append(data_keys(s))
        return kms[0]

    api = camera_api(s.camera_api)
    exposure = exposure_for(
        api, s.camera_lock_exposure, s.camera_exposure_auto, s.camera_exposure_manual, s.camera_settle_frames
    )
    reader = Reader(
        s.camera_index,
        s.photo_max_side,
        s.photo_jpeg_quality,
        s.camera_flush_frames,
        keys=keys,
        exposure=exposure,
        open_capture=opencv_opener(api),
    )
    log.info("camera %s through %s, exposure lock %s", s.camera_index, api, "on" if exposure else "off")
    if not s.kms_key_id:
        log.warning("kms_key_id is not set: no photo leaves the home, so every camera step goes on the safe side")

    async def ask(type_, payload, timeout_s, run_id=None):
        return await link.ask(type_, payload, timeout_s, run_id)

    orch = Orchestrator(
        db,
        ral,
        make_adapters(s.wireless),
        LinkAnswers(ask, reader.photo, db, s),
        emit,
        time_zone=s.time_zone,
        effect_wait_s=s.effect_wait_s,
        unsure_recheck_s=s.unsure_recheck_s,
        actuator=s.actuators[0].id,
        channel_timeout_s=s.channel_timeout_s,
        max_press_tries=s.max_press_tries,
        learning=LearnSettings(s.channel_newest_weight, s.link_confidence_step, s.stale_below),
        confirm_arrival=s.confirm_arrival,
        arrive_wait_s=s.arrive_wait_s,
        demote_after_rejections=s.demote_after_rejections,
    )

    scanner = Scanner(ask, reader.photo, db, s, load(RiskSettings, "risk.yaml"), emit)
    triggers = Triggers(orch, db, s)
    watcher = Watcher(ask, reader.photo, db, s, spot=lambda: orch.robot.spot_id, idle=lambda: not orch.busy)

    async def on_stop() -> StopDone:
        return StopDone(ral=await orch.stop())

    def status() -> HubStatus:
        run_id = (orch.robot.task or {}).get("run_id")
        return HubStatus(
            camera="ok" if reader.up else "down",
            ral=RalStatus(impl=ral.impl, state=orch.robot.ral_state),
            run_id=run_id,
            watching=watcher.watching,
        )

    app = AppHandlers(
        db,
        s.session_days,
        password_hash,
        emit=emit,
        orch=orch,
        demo_scenarios=demo_scenarios,
        scanner=scanner,
        spots=s.spots,
        triggers=triggers,
    )
    link = HubLink(server_url, hub_token, app.handle, on_stop, status, heartbeat_s=s.heartbeat_s)
    link.watcher = watcher  # serve() runs it beside the link
    link.ral = ral
    link.triggers = triggers
    return link


async def serve(
    s: HubSettings, server_url: str, hub_token: str, password_hash: str | None, demo_scenarios: bool
) -> None:
    migrate(s.database_url)
    link = build(s, server_url, hub_token, password_hash, demo_scenarios)
    start_hand = getattr(link.ral, "start", None)  # unity_sim listens for the simulator
    if start_hand is not None:
        await start_hand()
    watch = asyncio.create_task(link.watcher.run_forever(), name="watch")
    link.triggers.start()  # routine times and the daily habit search (FR-04, FR-05)
    situations = asyncio.create_task(link.triggers.run_forever(), name="triggers")
    try:
        await link.run_forever()
    finally:
        watch.cancel()
        situations.cancel()
        link.triggers.stop()
        close_hand = getattr(link.ral, "close", None)
        if close_hand is not None:
            await close_hand()
        await link.close()


def run(s: HubSettings, server_url: str | None = None, demo_scenarios: bool = False) -> int:
    token = os.environ.get("HUB_TOKEN")
    password_hash = os.environ.get("APP_PASSWORD_HASH")
    if not token:
        log.error("HUB_TOKEN is not set: the server would refuse the hub")
        return 1
    if not password_hash:
        log.warning("APP_PASSWORD_HASH is not set: nobody can sign in (make one with `backend hash-password`)")
    try:
        if demo_scenarios:
            log.warning("demo scenarios are on: POST /scenarios/{name}/start plays fixed answers")
        asyncio.run(serve(s, server_url or s.server_url, token, password_hash, demo_scenarios))
    except KeyboardInterrupt:
        pass
    return 0
