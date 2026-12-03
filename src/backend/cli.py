"""`backend <command>`: the one entry point of the hub, the server and the enclave (wiki: Modules)."""

import argparse
import getpass
import os
import sys


def _hub(args) -> int:
    from backend.common import logs
    from backend.common.settings import HubSettings, load
    from backend.hub.main import run

    s = load(HubSettings, "hub.yaml")
    if args.stdout:
        logs.setup("hub")
    else:
        logs.setup("hub", s.log_file, s.log_max_mb, s.log_keep_files)
        print(f"hub logs go to {s.log_file}", file=sys.stderr)
    demo = args.demo_scenarios or os.environ.get("DEMO_SCENARIOS") == "1"
    return run(s, args.server_url, demo)


def _seed_demo(args) -> int:
    from backend.common.settings import HubSettings, load
    from backend.hub.db.session import make_engine, make_sessionmaker
    from backend.hub.main import migrate
    from backend.hub.seed import NotEmpty, seed_demo

    s = load(HubSettings, "hub.yaml")
    migrate(s.database_url)
    with make_sessionmaker(make_engine(s.database_url))() as db:
        try:
            counts = seed_demo(db, s.time_zone)
        except NotEmpty as e:
            print(f"{e}; delete {s.database_url} first to start over", file=sys.stderr)
            return 1
    print("added the demo home: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    return 0


def _server(args) -> int:
    import uvicorn

    from backend.common import logs

    logs.setup("server")
    # One worker: the hub's one WebSocket and the requests waiting for its answers live in one process.
    uvicorn.run(
        "backend.server.main:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=1,
        loop="asyncio",  # uvloop can neither connect nor stream a vsock socket (the Nitro Enclave link)
        log_config=None,
        proxy_headers=True,
    )
    return 0


def _enclave(args) -> int:
    import asyncio

    from backend.common import logs
    from backend.enclave.main import EnclaveProgram, build_handlers, serve

    logs.setup("enclave")  # stdout: seen only with nitro-cli console in debug mode
    tcp_host = None
    if args.tcp:
        tcp_host, _, port = args.tcp.rpartition(":")
        args.port = int(port)
    try:
        asyncio.run(serve(EnclaveProgram(build_handlers(args.engine_root)), args.port, tcp_host))
    except KeyboardInterrupt:
        pass
    return 0


def _judge(args) -> int:
    import asyncio
    import json

    from backend.tools.judge import JudgeError, aggregate, judge, summary, text

    password = os.environ.get("JUDGE_PASSWORD") or getpass.getpass("App password: ")
    names = {
        "demo": ["new_control", "one_press"],
        "all": ["new_control", "one_press", "leave_home"],
    }.get(args.scenario, [args.scenario])
    try:
        reports = asyncio.run(judge(args.url, password, names, args.speed, args.rounds, args.timeout))
    except JudgeError as e:
        print(f"judge: {e}", file=sys.stderr)
        return 2
    for r in reports:
        print(text(r) + "\n")
    if args.rounds > 1:
        print(json.dumps(aggregate(reports), indent=2))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(summary(reports) | {"aggregate": aggregate(reports)}, f, indent=2)
    return 0 if all(r.passed for r in reports) else 1


def _hand(args) -> int:
    """Talk to the board by hand, for the bench and after an emergency stop. The hub must not be running."""
    import asyncio

    from backend.common.settings import HubSettings, load
    from backend.hub.orchestrator import HOLD_S, PUSH_MS
    from backend.hub.ral.linear_actuators import HandError, LinearActuatorsRal

    s = load(HubSettings, "hub.yaml")
    port = args.port or s.serial_port
    if not port:
        print("set serial_port in settings/hub.yaml or pass --port", file=sys.stderr)
        return 1
    ral = LinearActuatorsRal(port, [a.id for a in s.actuators])
    push_ms = args.ms if args.ms is not None else PUSH_MS
    hold_s = args.hold_s if args.hold_s is not None else HOLD_S

    async def go() -> None:
        try:
            if args.action == "ping":
                print("OK PING " + await ral.ping())
            elif args.action == "press":
                await ral.press(args.actuator, push_ms)
                if not args.hold:
                    await asyncio.sleep(hold_s)  # on the switch, as the hub does
                    await ral.release(args.actuator)
            elif args.action == "release":
                await ral.release(args.actuator)
            elif args.action == "reset":
                await ral.reset_now()
            elif args.action == "stop":
                await ral.ping()
                await ral.stop()
        finally:
            await ral.close()

    try:
        asyncio.run(go())
    except HandError as e:
        print(f"hand: {e}", file=sys.stderr)
        return 1
    print("done")
    return 0


def _backup(args) -> int:
    from backend.common import logs
    from backend.common.settings import HubSettings, load
    from backend.hub.backup import run_backup

    logs.setup("hub")
    s = load(HubSettings, "hub.yaml")
    run_backup(s.database_url, s.crop_dir, s.backup_dir, s.backup_keep_days)
    return 0


def _hash_password(args) -> int:
    from argon2 import PasswordHasher

    pw = getpass.getpass("New app password: ")
    if pw != getpass.getpass("Again: "):
        print("The two passwords differ.", file=sys.stderr)
        return 1
    print(PasswordHasher().hash(pw))
    print("Put it in the hub's environment as APP_PASSWORD_HASH. Never commit it (C-10).", file=sys.stderr)
    return 0


def _dashboard(args) -> int:
    import subprocess
    from pathlib import Path

    from backend.common.settings import HubSettings, load

    s = load(HubSettings, "hub.yaml")
    screen = Path(__file__).resolve().parent / "hub" / "dashboard.py"
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(screen),
        "--server.address",
        "127.0.0.1",
        "--server.port",
        str(s.dashboard_port),
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
    ]
    print(f"the hub's screen: http://127.0.0.1:{s.dashboard_port}", file=sys.stderr)
    return subprocess.call(cmd)


def _ir_learn(args) -> int:
    from backend.hub.channels.ir import learn_code

    print(f"Point the remote at the blaster {args.host} and press the button within {args.wait:g} s.", file=sys.stderr)
    try:
        code = learn_code(args.host, args.wait)
    except Exception as e:
        print(f"no code: {e}", file=sys.stderr)
        return 1
    print(code)
    print("Put it in the IR channel's address as on, off or toggle (FR-03).", file=sys.stderr)
    return 0


def _export_runs(args) -> int:
    from datetime import UTC, datetime

    from backend.common.settings import HubSettings, load
    from backend.hub.db.session import make_engine, make_sessionmaker
    from backend.hub.export import export_runs

    since = None
    if args.since:
        since = datetime.fromisoformat(args.since)
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
    s = load(HubSettings, "hub.yaml")
    with make_sessionmaker(make_engine(s.database_url))() as db:
        if args.out:
            with open(args.out, "w", encoding="utf-8", newline="\n") as f:
                n = export_runs(db, f, since)
        else:
            sys.stdout.reconfigure(encoding="utf-8")
            n = export_runs(db, sys.stdout, since)
    print(f"wrote {n} run entries" + (f" to {args.out}" if args.out else ""), file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="backend")
    sub = p.add_subparsers(dest="command", required=True)
    h = sub.add_parser("hub", help="run on the laptop at home")
    h.add_argument("--server-url", help="instead of server_url in settings/hub.yaml, e.g. ws://127.0.0.1:8000/ws/hub")
    h.add_argument("--stdout", action="store_true", help="log to stdout instead of log_file (in a container)")
    h.add_argument(
        "--demo-scenarios",
        action="store_true",
        help="allow POST /scenarios/{name}/start (also DEMO_SCENARIOS=1); for development and the demo only",
    )
    h.set_defaults(func=_hub)
    e = sub.add_parser("enclave", help="run inside the Nitro Enclave")
    e.add_argument("--port", type=int, default=5000, help="the vsock port (enclave_port in settings/server.yaml)")
    e.add_argument(
        "--tcp",
        metavar="HOST:PORT",
        help="listen on TCP instead of vsock, for tests and development; sealed photos do not open there",
    )
    e.add_argument("--engine-root", help="where ai-engine's model files are (default: the ai-engine package's repo)")
    e.set_defaults(func=_enclave)
    c = sub.add_parser("server", help="run the server (a pod on k3s on AWS)")
    c.add_argument("--host", default="127.0.0.1", help="0.0.0.0 inside the pod")
    c.add_argument("--port", type=int, default=8000)
    c.set_defaults(func=_server)
    j = sub.add_parser("judge", help="play the demo scenarios through the API and judge them")
    j.add_argument("--url", default="http://127.0.0.1:8000", help="the server's API root")
    j.add_argument(
        "--scenario",
        choices=["demo", "all", "new_control", "one_press", "leave_home"],
        default="demo",
        help="demo: scenario 1 then the short scenario 3, as shown (default); all: also leave_home",
    )
    j.add_argument("--speed", type=float, default=1.0, help="1 for the numbers on the slides; up to 20 to go fast")
    j.add_argument("--rounds", type=int, default=1, help="play each scenario this many times")
    j.add_argument("--timeout", type=float, default=600, help="seconds for one scenario")
    j.add_argument("--json", help="also write the reports to this file")
    j.set_defaults(func=_judge)
    hd = sub.add_parser("hand", help="move the linear actuators by hand (bench, reset); the hub must not be running")
    hd.add_argument("action", choices=["ping", "press", "release", "stop", "reset"])
    hd.add_argument("actuator", nargs="?", default="A1")
    hd.add_argument("--ms", type=int, help="push time for press; default PUSH_MS, as the hub pushes")
    hd.add_argument("--hold-s", type=float, help="seconds on the switch before the release; default HOLD_S")
    hd.add_argument("--hold", action="store_true", help="press without the release after it")
    hd.add_argument("--port", help="instead of serial_port in settings/hub.yaml")
    hd.set_defaults(func=_hand)
    sub.add_parser("backup", help="back up the hub's database and crops").set_defaults(func=_backup)
    sub.add_parser("hash-password", help="print the hash for APP_PASSWORD_HASH").set_defaults(func=_hash_password)
    x = sub.add_parser("export-runs", help="write the run log as JSON Lines (L-08)")
    x.add_argument("--out", help="the file to write (default: standard output)")
    x.add_argument("--since", help="only runs started at or after this ISO time, e.g. 2026-12-01 (UTC if no zone)")
    x.set_defaults(func=_export_runs)
    sub.add_parser("dashboard", help="the hub's local read-only screen (Streamlit)").set_defaults(func=_dashboard)
    ir = sub.add_parser("ir-learn", help="learn one button of a remote with the IR blaster (FR-03)")
    ir.add_argument("host", help="the Broadlink blaster's IP address")
    ir.add_argument("--wait", type=float, default=30, help="seconds to wait for the button")
    ir.set_defaults(func=_ir_learn)
    sub.add_parser("seed-demo", help="fill an empty hub database with the demo home").set_defaults(func=_seed_demo)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
