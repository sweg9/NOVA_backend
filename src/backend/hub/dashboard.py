"""The hub's local screen (Streamlit), read-only on the hub's database. Works while the server or the
internet is unreachable, so the resident can always see what the system did and why (C-06, C-07).

    backend dashboard          # http://127.0.0.1:<dashboard_port> on the hub laptop

It opens the SQLite file read-only (`mode=ro`), so it can never change a record. It shows:
- the last runs with their plain-language explanation, channel and result (the run log, L-01);
- the devices with their risk and wireless channels;
- the mappings with their status and confidence (C-08);
- the routines, with their time, independence and priority (FR-04).

The data functions below need no Streamlit; `render()` draws them.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from backend.hub.db.models import ChannelRow, Control, Device, Mapping, Routine, Run

RUNS_SHOWN = 50


def read_only_engine(database_url: str) -> Engine:
    """The hub's SQLite file, opened read-only: a write raises (`attempt to write a readonly database`)."""
    if not database_url.startswith("sqlite:///"):
        raise ValueError("the hub's database is a SQLite file (database_url: sqlite:///...)")
    path = Path(database_url.removeprefix("sqlite:///")).resolve()
    if not path.exists():
        raise FileNotFoundError(f"no hub database at {path}; start the hub or run `backend seed-demo` first")
    return create_engine(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true", connect_args={"uri": True})


def _local(t: datetime | None, tz: ZoneInfo) -> str:
    if t is None:
        return ""
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(tz).strftime("%m-%d %H:%M")


def snapshot(db: Session, time_zone: str, now: datetime | None = None) -> dict[str, Any]:
    """Everything the screen shows, as plain rows."""
    tz = ZoneInfo(time_zone)
    now = now or datetime.now(UTC)
    names = {d.device_id: d.name for d in db.scalars(select(Device))}
    runs = db.scalars(select(Run).order_by(Run.started_at.desc()).limit(RUNS_SHOWN)).all()
    today = now.astimezone(tz).date()
    todays = [
        r
        for r in runs
        if (r.started_at if r.started_at.tzinfo else r.started_at.replace(tzinfo=UTC)).astimezone(tz).date() == today
    ]
    channels: dict[str, list[str]] = {}
    for c in db.scalars(select(ChannelRow).order_by(ChannelRow.success_score.desc())):
        channels.setdefault(c.device_id, []).append(f"{c.channel} {c.success_score:.2f}")
    status = dict(db.execute(select(Mapping.status, func.count()).group_by(Mapping.status)).all())
    return {
        "summary": {
            "runs_today": len(todays),
            "success_today": sum(1 for r in todays if r.result == "success"),
            "devices": len(names),
            "verified": status.get("Verified", 0),
            "pending": status.get("Pending", 0),
            "routines": db.scalar(select(func.count()).select_from(Routine).where(Routine.removed_at.is_(None))),
        },
        "runs": [
            {
                "time": _local(r.started_at, tz),
                "device": names.get(r.device_id or "", r.device_id or ""),
                "trigger": r.trigger,
                "decision": r.decision,
                "channel": r.channel or "",
                "result": r.result,
                "explanation": (r.entry or {}).get("explanation", ""),
            }
            for r in runs
        ],
        "devices": [
            {
                "device": d.name,
                "type": d.type,
                "room": d.room,
                "risk": d.risk,
                "channels": ", ".join(channels.get(d.device_id, [])) or "none (pressed by the robot)",
            }
            for d in db.scalars(select(Device).order_by(Device.room, Device.name))
        ],
        "mappings": [
            {
                "control": m.control_id,
                "kind": kind,
                "device": names.get(m.device_id or "", "(not known yet)"),
                "status": m.status,
                "confidence": round(m.confidence, 2),
                "updated": _local(m.updated_at, tz),
            }
            for m, kind in db.execute(
                select(Mapping, Control.kind)
                .join(Control, Control.control_id == Mapping.control_id)
                .order_by(Mapping.status, Mapping.updated_at.desc())
            ).all()
        ],
        "routines": [
            {
                "device": names.get(device_id or "", ""),
                "action": r.action,
                "time": r.time or "",
                "source": r.source,
                "independence": r.independence.replace("_", " "),
                "priority": round(r.priority, 2),
            }
            for r, device_id in db.execute(
                select(Routine, Mapping.device_id)
                .join(Mapping, Mapping.mapping_id == Routine.mapping_id)
                .where(Routine.removed_at.is_(None))
                .order_by(Routine.priority.desc())
            ).all()
        ],
    }


def markdown_table(rows: list[dict[str, Any]]) -> str:
    """Rows as a Markdown table; `|` in a cell is escaped."""
    heads = list(rows[0])

    def cell(v: Any) -> str:
        return str(v).replace("|", "\\|").replace("\n", " ")

    lines = ["| " + " | ".join(heads) + " |", "|" + "---|" * len(heads)]
    lines += ["| " + " | ".join(cell(r[h]) for h in heads) + " |" for r in rows]
    return "\n".join(lines)


def render() -> None:  # pragma: no cover - drawn by Streamlit
    import streamlit as st

    from backend.common.settings import HubSettings, load

    s = load(HubSettings, "hub.yaml")
    st.set_page_config(page_title="NOVA hub", layout="wide")
    st.title("NOVA hub")
    st.caption("Read-only view of the records on this laptop. It works without the server or the internet.")
    try:
        engine = read_only_engine(s.database_url)
    except (FileNotFoundError, ValueError) as e:
        st.error(str(e))
        return
    with Session(engine) as db:
        snap = snapshot(db, s.time_zone)
    m = snap["summary"]
    cols = st.columns(5)
    cols[0].metric("Runs today", f"{m['success_today']} / {m['runs_today']} worked")
    cols[1].metric("Devices", m["devices"])
    cols[2].metric("Verified links", m["verified"])
    cols[3].metric("Pending links", m["pending"])
    cols[4].metric("Routines", m["routines"])
    if st.button("Refresh"):
        st.rerun()
    # Markdown tables, not st.dataframe: no pandas, so the screen also runs where its DLLs are blocked.
    for tab, key in zip(
        st.tabs(["Runs", "Devices", "Mappings", "Routines"]), ("runs", "devices", "mappings", "routines"), strict=True
    ):
        with tab:
            st.markdown(markdown_table(snap[key]) if snap[key] else "_Nothing yet._")


if __name__ == "__main__":  # `streamlit run` runs the file as __main__
    render()
