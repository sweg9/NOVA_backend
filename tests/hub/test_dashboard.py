"""dashboard.py: the hub's local screen reads the records and cannot change them (C-06, C-07)."""

import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.hub.dashboard import read_only_engine, snapshot
from backend.hub.db.models import Base
from backend.hub.db.session import make_engine, make_sessionmaker
from backend.hub.seed import seed_demo

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def hub_db():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "hub.db"
        engine = make_engine(f"sqlite:///{path}")
        Base.metadata.create_all(engine)
        with make_sessionmaker(engine)() as s:
            seed_demo(s, "Asia/Seoul", now=NOW)
        engine.dispose()
        yield f"sqlite:///{path}"


def test_the_screen_shows_runs_devices_mappings_and_routines(hub_db):
    engine = read_only_engine(hub_db)
    with Session(engine) as db:
        snap = snapshot(db, "Asia/Seoul", now=NOW)
    engine.dispose()
    assert snap["runs"] and snap["devices"] and snap["mappings"] and snap["routines"]
    run = snap["runs"][0]
    assert {"time", "device", "trigger", "decision", "channel", "result", "explanation"} <= set(run)
    assert all(r["explanation"] for r in snap["runs"])  # every run says why in plain words (C-07)
    assert snap["summary"]["verified"] == sum(1 for m in snap["mappings"] if m["status"] == "Verified")
    assert any(d["channels"].startswith("none") for d in snap["devices"])  # a device only the robot can press


def test_the_screen_cannot_write(hub_db):
    engine = read_only_engine(hub_db)
    with engine.connect() as c, pytest.raises(Exception, match="readonly"):
        c.execute(text("DELETE FROM devices"))
    engine.dispose()


def test_no_database_says_how_to_make_one(tmp_path):
    with pytest.raises(FileNotFoundError, match="seed-demo"):
        read_only_engine(f"sqlite:///{tmp_path / 'none.db'}")
    with pytest.raises(ValueError):
        read_only_engine("postgresql://x")


def test_tables_are_markdown_with_pipes_escaped():
    from backend.hub.dashboard import markdown_table

    t = markdown_table([{"device": "TV", "explanation": "a | b"}])
    assert t.splitlines() == ["| device | explanation |", "|---|---|", r"| TV | a \| b |"]
