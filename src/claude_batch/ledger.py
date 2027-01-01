"""The local ledger: one SQLite file with each run, batch and job, and the money they hold.

A batch moves through these states:

    planned -> sending -> submitted -> collected
                  |-> unknown -> submitted   (found again on the server)
                  |       |-> collected     (the user gave up: abandon --lost)
                  |-> not_sent -> sending    (resume)
                          |-> abandoned

Each state but `collected` and `abandoned` holds its full reservation. Each change of state is
one transaction that names the state it starts from, so two processes cannot both do it.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .errors import RunnerError
from .prices import usd

CLOSED = ("collected", "abandoned")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL,
    digest TEXT NOT NULL,
    out TEXT NOT NULL,
    cap INTEGER NOT NULL,
    exported REAL
);
CREATE TABLE IF NOT EXISTS batches (
    run TEXT NOT NULL REFERENCES runs(id),
    seq INTEGER NOT NULL,
    state TEXT NOT NULL,
    reserved INTEGER NOT NULL,
    cost INTEGER,
    batch_id TEXT UNIQUE,
    sent REAL,
    probed REAL,
    newest_before TEXT,
    period TEXT NOT NULL,
    settled_period TEXT,
    note TEXT,
    settled REAL,
    PRIMARY KEY (run, seq)
);
CREATE TABLE IF NOT EXISTS jobs (
    run TEXT NOT NULL,
    seq INTEGER NOT NULL,
    idx INTEGER NOT NULL,
    job_id TEXT NOT NULL,
    model TEXT NOT NULL,
    params TEXT,
    reserved INTEGER NOT NULL,
    cost INTEGER,
    result TEXT,
    PRIMARY KEY (run, idx),
    FOREIGN KEY (run, seq) REFERENCES batches(run, seq)
);
"""


def period_start(when: float, billing_day: int, billing_time: str = "00:00") -> datetime:
    """The start, in UTC, of the credit period that holds this moment. A period starts each
    month on `billing_day` at `billing_time`."""
    d = datetime.fromtimestamp(when, UTC)
    hour, minute = map(int, billing_time.split(":"))
    start = d.replace(day=billing_day, hour=hour, minute=minute, second=0, microsecond=0)
    if d < start:
        year, month = (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)
        start = start.replace(year=year, month=month)
    return start


def period_of(when: float, billing_day: int, billing_time: str = "00:00") -> str:
    """The first day of the credit period that holds this moment, in UTC."""
    return period_start(when, billing_day, billing_time).date().isoformat()


class Ledger:
    def __init__(
        self, path: Path, billing_day: int = 1, clock=time.time, billing_time: str = "00:00"
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.billing_day = billing_day
        self.billing_time = billing_time
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        # FULL: a commit is on the disk before the next step sends something.
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        if not self._has_settled():
            with self._write():
                if not self._has_settled():
                    self.db.execute("ALTER TABLE batches ADD COLUMN settled REAL")

    def _has_settled(self):
        return "settled" in [c["name"] for c in self.db.execute("PRAGMA table_info(batches)")]

    def close(self):
        self.db.close()

    @contextmanager
    def _write(self):
        """One write transaction. IMMEDIATE takes the write lock before the first read."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def period(self) -> str:
        return period_of(self.clock(), self.billing_day, self.billing_time)

    def period_start(self) -> datetime:
        return period_start(self.clock(), self.billing_day, self.billing_time)

    def committed(self) -> int:
        """Money that counts against the cap of this credit period.

        An open batch counts with its reservation, also when it is from an earlier period,
        because its cost can land in this period. A closed batch counts in the period of its
        submit and in the period of its end. A batch that was sent or ended after the start of
        this period counts too, also when an older configuration gave it a different label.
        For a batch that an earlier version closed, only the label of the end is known.
        """
        now = self.period()
        start, end = self.period_start().timestamp(), self.clock()
        return self.db.execute(
            "SELECT COALESCE(SUM(CASE WHEN state IN ('collected', 'abandoned') THEN cost"
            " ELSE reserved END), 0) FROM batches"
            " WHERE state NOT IN ('collected', 'abandoned') OR period = ? OR settled_period = ?"
            " OR sent BETWEEN ? AND ? OR settled BETWEEN ? AND ?",
            (now, now, start, end, start, end),
        ).fetchone()[0]

    def reserve(self, run_id, digest, out, batches, run_cap, monthly_cap):
        """Write a run and hold its worst case, or refuse. `batches` is a list of
        lists of (job, worst case)."""
        total = sum(worst for batch in batches for _, worst in batch)
        with self._write():
            twin = self.db.execute(
                "SELECT id FROM runs WHERE (digest = ? OR out = ?) AND exported IS NULL",
                (digest, out),
            ).fetchone()
            if twin:
                states = {b["state"] for b in self.batches(twin["id"])}
                step = "collect" if states <= {"submitted", *CLOSED} else "resume"
                raise RunnerError(
                    f"run {twin['id']} is open with the same jobs or the same output file. "
                    f"Use: claude-batch {step} {twin['id']}"
                )
            if total > run_cap:
                raise RunnerError(
                    f"the worst case is {usd(total)} USD and the run cap is {usd(run_cap)} USD"
                )
            held = self.committed()
            if held + total > monthly_cap:
                raise RunnerError(
                    f"the worst case is {usd(total)} USD, {usd(held)} USD of this credit period is "
                    f"in use, and the monthly cap is {usd(monthly_cap)} USD"
                )
            self.db.execute(
                "INSERT INTO runs (id, created, digest, out, cap) VALUES (?, ?, ?, ?, ?)",
                (run_id, self.clock(), digest, out, run_cap),
            )
            idx = 0
            for seq, batch in enumerate(batches):
                self.db.execute(
                    "INSERT INTO batches (run, seq, state, reserved, period)"
                    " VALUES (?, ?, 'planned', ?, ?)",
                    (run_id, seq, sum(worst for _, worst in batch), self.period()),
                )
                for job, worst in batch:
                    self.db.execute(
                        "INSERT INTO jobs (run, seq, idx, job_id, model, params, reserved)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (run_id, seq, idx, job.id, job.model, json.dumps(job.params), worst),
                    )
                    idx += 1
        return total

    def _move(self, run, seq, sources, state, **fields):
        """Change the state of one batch if it is in one of `sources`. Say if it changed."""
        names = "".join(f", {k} = ?" for k in fields)
        marks = ", ".join("?" * len(sources))
        done = self.db.execute(
            f"UPDATE batches SET state = ?{names} WHERE run = ? AND seq = ? AND state IN ({marks})",
            (state, *fields.values(), run, seq, *sources),
        )
        return done.rowcount == 1

    def start_send(self, run, seq, newest_before):
        """Write the intent to send, before the request. The period of the send counts.
        `newest_before` is the newest batch on the server: this batch can only be newer."""
        return self._move(
            run,
            seq,
            ("planned", "not_sent"),
            "sending",
            sent=self.clock(),
            newest_before=newest_before,
            period=self.period(),
            probed=None,
            note=None,
        )

    def sent(self, run, seq, batch_id):
        return self._move(
            run, seq, ("sending", "unknown"), "submitted", batch_id=batch_id, note=None
        )

    def not_sent(self, run, seq, note):
        return self._move(run, seq, ("sending", "unknown"), "not_sent", note=note)

    def unknown(self, run, seq, note):
        return self._move(run, seq, ("sending", "unknown"), "unknown", note=note)

    def probed(self, run, seq, server_time):
        """Write the server time of the first search that found nothing, and return it."""
        self.db.execute(
            "UPDATE batches SET probed = COALESCE(probed, ?) WHERE run = ? AND seq = ?",
            (server_time, run, seq),
        )
        return self.batch(run, seq)["probed"]

    def settle(self, run, seq, results, sources=("submitted",)):
        """Replace the reservation with the real cost. `results` maps idx to (result, cost).
        The params are not necessary after this step, so they go away."""
        with self._write():
            total = sum(cost for _, cost in results.values())
            if not self._move(
                run,
                seq,
                sources,
                "collected",
                cost=total,
                settled=self.clock(),
                settled_period=self.period(),
            ):
                return False
            for idx, (result, cost) in results.items():
                self._finish_job(run, idx, result, cost)
        return True

    def abandon(self, run, seq, result):
        """Release a batch that the server does not have."""
        with self._write():
            if not self._move(run, seq, ("planned", "not_sent"), "abandoned", cost=0):
                return False
            for row in self.jobs(run, seq):
                self._finish_job(run, row["idx"], result, 0)
        return True

    def _finish_job(self, run, idx, result, cost):
        self.db.execute(
            "UPDATE jobs SET result = ?, cost = ?, params = NULL WHERE run = ? AND idx = ?",
            (json.dumps(result), cost, run, idx),
        )

    def exported(self, run, out):
        self.db.execute(
            "UPDATE runs SET exported = ?, out = ? WHERE id = ?", (self.clock(), out, run)
        )

    def run(self, run_id):
        row = self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunnerError(f"no run {run_id}")
        return row

    def runs(self, only_open=False):
        where = "WHERE exported IS NULL" if only_open else ""
        return self.db.execute(f"SELECT * FROM runs {where} ORDER BY created").fetchall()

    def batch(self, run, seq):
        return self.db.execute(
            "SELECT * FROM batches WHERE run = ? AND seq = ?", (run, seq)
        ).fetchone()

    def batches(self, run):
        return self.db.execute(
            "SELECT * FROM batches WHERE run = ? ORDER BY seq", (run,)
        ).fetchall()

    def jobs(self, run, seq=None):
        where, args = ("AND seq = ?", (run, seq)) if seq is not None else ("", (run,))
        return self.db.execute(
            f"SELECT * FROM jobs WHERE run = ? {where} ORDER BY idx", args
        ).fetchall()

    def batch_ids(self):
        rows = self.db.execute("SELECT batch_id FROM batches WHERE batch_id IS NOT NULL")
        return {r[0] for r in rows}
