"""`backend export-runs`: the run log as JSON Lines (L-08; wiki: Database > runs).

Each line is one row's `entry`, the whole run entry of execution-log.md, oldest run first. The `runs`
table is only read (L-02). Entries carry no images, faces or secrets (L-07), so the file can be handed to
the evaluation as it is.
"""

import json
from collections.abc import Iterator
from datetime import datetime
from typing import TextIO

from sqlalchemy import select
from sqlalchemy.orm import Session as Db

from backend.hub.db.models import Run


def run_entries(db: Db, since: datetime | None = None) -> Iterator[dict]:
    """The `entry` of every run, by `started_at` then `run_id`; only runs started at or after `since`."""
    q = select(Run.entry).order_by(Run.started_at, Run.run_id)
    if since is not None:
        q = q.where(Run.started_at >= since)
    yield from db.scalars(q)


def export_runs(db: Db, out: TextIO, since: datetime | None = None) -> int:
    """Writes one entry per line (UTF-8, L-08) and returns how many it wrote."""
    n = 0
    for entry in run_entries(db, since):
        out.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        n += 1
    return n
