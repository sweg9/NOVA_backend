"""`backend export-runs`: the run log as JSON Lines (L-08)."""

import io
import json
from datetime import UTC, datetime

import pytest

from backend.hub.db.models import Base, Run
from backend.hub.db.session import make_engine, make_sessionmaker
from backend.hub.export import export_runs

DAY1 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
DAY2 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def db():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with make_sessionmaker(engine)() as s:
        s.add_all(
            [
                Run(
                    run_id="r_2",
                    started_at=DAY2,
                    ended_at=DAY2,
                    trigger="time",
                    decision="act",
                    result="success",
                    entry={"run_id": "r_2", "explanation": "I switched on the café lamp"},
                ),
                Run(
                    run_id="r_1",
                    started_at=DAY1,
                    ended_at=DAY1,
                    trigger="routine",
                    decision="ask",
                    result="cancelled",
                    entry={"run_id": "r_1", "reason": "a person in the work area"},
                ),
            ]
        )
        s.commit()
        yield s


@pytest.mark.fr("FR-12")
def test_one_entry_per_line_oldest_first(db):
    out = io.StringIO()
    assert export_runs(db, out) == 2
    lines = out.getvalue().splitlines()
    assert [json.loads(x)["run_id"] for x in lines] == ["r_1", "r_2"]
    assert "I switched on the café lamp" in lines[1]  # UTF-8 text as it is, not escaped (L-08)


@pytest.mark.fr("FR-12")
def test_since_keeps_later_runs_only(db):
    out = io.StringIO()
    assert export_runs(db, out, since=DAY2) == 1
    assert json.loads(out.getvalue())["run_id"] == "r_2"


@pytest.mark.fr("FR-12")
def test_export_leaves_the_log_as_it_was(db):
    export_runs(db, io.StringIO())
    assert db.query(Run).count() == 2
