"""The steps of a run: submit, resume, collect, abandon."""

import fcntl
import filecmp
import json
import os
import secrets
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

from . import jobs as job_files
from . import prices
from .api import NotAccepted, Unclear
from .errors import Busy, RunnerError
from .ledger import CLOSED

# The guard uses the clock of this computer to find the month. More seconds of difference from
# the clock of the server stop a send.
CLOCK_LIMIT = 300


def dry_run_cost(jobs) -> int:
    """Worst case without a request: each byte counts as one token."""
    return sum(
        prices.worst_case(j.model, j.size + prices.DRY_RUN_EXTRA, j.max_tokens, j.cached)
        for j in jobs
    )


def check_out(path: str) -> str:
    """Make sure, before money moves, that the results have a place to go."""
    out = Path(path).absolute()
    if out.exists():
        raise RunnerError(f"output file {out} exists")
    if not os.access(out.parent, os.W_OK | os.X_OK):
        raise RunnerError(f"cannot write to {out.parent}")
    return str(out)


class Runner:
    def __init__(self, ledger, api, state_dir: Path, grace: float = 300):
        self.ledger = ledger
        self.api = api
        self.state_dir = state_dir
        self.grace = grace

    @contextmanager
    def _alone(self, run_id):
        """Hold the run. The system releases the lock when the process stops for any reason."""
        locks = self.state_dir / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        with open(locks / run_id, "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy(f"another process works on run {run_id}") from None
            yield

    def submit(self, jobs, out, run_cap, monthly_cap, announce=lambda run_id: None):
        """Count, reserve, then send. Return the run id."""
        counts = self.api.count([j.counted_params() for j in jobs])
        self._check_clock()
        worst = {
            j.id: prices.worst_case(j.model, prices.counted_limit(n), j.max_tokens, j.cached)
            for j, n in zip(jobs, counts, strict=True)
        }
        packed = [[(j, worst[j.id]) for j in batch] for batch in job_files.pack(jobs)]
        run_id = secrets.token_hex(8)
        with self._alone(run_id):
            self.ledger.reserve(
                run_id, job_files.digest(jobs), out, packed, run_cap, monthly_cap
            )
            announce(run_id)
            self._send_all(run_id)
        return run_id

    def resume(self, run_id):
        """Find batches with an unclear state, then send what the server does not have."""
        self.ledger.run(run_id)
        with self._alone(run_id):
            self._recover(run_id)
            self._send_all(run_id)

    def _check_clock(self):
        server = self.api.server_time
        if server is None or abs(self.ledger.clock() - server) > CLOCK_LIMIT:
            raise RunnerError(
                f"the clock of this computer must agree with the server in {CLOCK_LIMIT} s"
            )

    def _send_all(self, run_id):
        for batch in self.ledger.batches(run_id):
            if batch["state"] in ("planned", "not_sent") and not self._send(run_id, batch["seq"]):
                # The next batch would meet the same problem. `resume` sends the rest.
                return

    def _send(self, run_id, seq) -> bool:
        requests = [
            {"custom_id": f"{run_id}-{row['idx']}", "params": json.loads(row["params"])}
            for row in self.ledger.jobs(run_id, seq)
        ]
        newest = self.api.newest_batch()
        self._check_clock()
        # The intent is on the disk before the request leaves.
        self.ledger.start_send(run_id, seq, newest)
        try:
            batch_id = self.api.create(requests)
        except NotAccepted as e:
            self.ledger.not_sent(run_id, seq, str(e))
            return False
        except Unclear as e:
            self.ledger.unknown(run_id, seq, str(e))
            return False
        self.ledger.sent(run_id, seq, batch_id)
        return True

    def _recover(self, run_id):
        for batch in self.ledger.batches(run_id):
            if batch["state"] in ("sending", "unknown"):
                self._find(run_id, batch)

    def _find(self, run_id, batch):
        """Look on the server for a batch that has no id in the ledger."""
        seq = batch["seq"]
        size = len(self.ledger.jobs(run_id, seq))
        first = self.ledger.jobs(run_id, seq)[0]["idx"]
        mine = range(first, first + size)
        known = self.ledger.batch_ids()
        waiting, closed = [], []
        for found in self.api.batches_after(batch["newest_before"]):
            total = sum(
                getattr(found.request_counts, k)
                for k in ("processing", "succeeded", "errored", "canceled", "expired")
            )
            if found.id in known or total != size:
                continue
            if found.processing_status != "ended":
                # The API shows the ids of the jobs only after the end of the batch.
                waiting.append(found.id)
                continue
            try:
                custom_id = next(self.api.results(found.id), ("", None))[0]
            except RunnerError as e:
                closed.append(
                    f"{found.id} can be this batch, but: {e}. "
                    "Only if its results are gone for ever, use: abandon --lost"
                )
                continue
            if self._index(run_id, custom_id) in mine:
                self.ledger.sent(run_id, seq, found.id)
                return
        if waiting:
            self.ledger.unknown(
                run_id, seq, f"{', '.join(waiting)} can be this batch. Its end will show it"
            )
            return
        # A slow request can still arrive, so one search that finds nothing is not proof.
        # Only the clock of the server measures the wait, from one search to the next.
        now = self.api.server_time
        if batch["newest_before"]:
            self.api.check_workspace(batch["newest_before"])
        if closed:
            self.ledger.unknown(run_id, seq, "; ".join(closed))
            return
        if now is not None and now - self.ledger.probed(run_id, seq, now) >= self.grace:
            self.ledger.not_sent(run_id, seq, "the server does not have this batch")
        else:
            self.ledger.unknown(
                run_id, seq, f"not found yet. The runner looks again after {self.grace:g} s"
            )

    @staticmethod
    def _index(run_id, custom_id):
        """The job index in a custom_id of this run, or None."""
        prefix, _, index = custom_id.rpartition("-")
        return int(index) if prefix == run_id and index.isdecimal() else None

    def collect(self, run_id, out=None) -> bool:
        """Get the results that are ready. Return True when the output file is complete.
        `out` writes the file to a different path, also when the run has a file already."""
        self.ledger.run(run_id)
        with self._alone(run_id):
            run = self.ledger.run(run_id)
            self._recover(run_id)
            for batch in self.ledger.batches(run_id):
                if batch["state"] == "submitted":
                    self._collect_batch(run_id, batch)
            states = {b["state"] for b in self.ledger.batches(run_id)}
            if states & {"planned", "not_sent"}:
                raise RunnerError(
                    f"a batch of run {run_id} was not sent. Use: claude-batch resume {run_id}"
                )
            if states - set(CLOSED):
                return False
            if out or not run["exported"]:
                self._export(run_id, Path(out or run["out"]))
            return True

    def _collect_batch(self, run_id, batch):
        if self.api.retrieve(batch["batch_id"]).processing_status != "ended":
            return
        rows = {r["idx"]: r for r in self.ledger.jobs(run_id, batch["seq"])}
        results = {}
        for custom_id, raw in self.api.results(batch["batch_id"]):
            idx = self._index(run_id, custom_id)
            if idx not in rows:
                raise RunnerError(f"batch {batch['batch_id']} holds a job of a different run")
            results[idx] = read_result(raw, rows[idx])
        if len(results) != len(rows):
            # A cut stream looks like this. The reservation stays, and the next collect reads again.
            raise RunnerError(
                f"batch {batch['batch_id']} gave {len(results)} of {len(rows)} results"
            )
        self.ledger.settle(run_id, batch["seq"], results)

    def abandon(self, run_id, lost=False):
        """Release the batches that the server does not have. Their jobs become canceled.
        `lost` also closes each batch that has no results, with its reservation as the cost."""
        self.ledger.run(run_id)
        with self._alone(run_id):
            if lost:
                self._give_up(run_id)
            else:
                self._recover(run_id)
            error = {"type": "not_sent", "message": "the run was abandoned before the send"}
            for batch in self.ledger.batches(run_id):
                self.ledger.abandon(
                    run_id, batch["seq"], {"status": "canceled", "error": error}
                )

    def _give_up(self, run_id):
        """Close the batches that give no results. The server can have done the work, so it all
        counts."""
        error = {"type": "results_lost", "message": "the run was abandoned without its results"}
        for batch in self.ledger.batches(run_id):
            if batch["state"] == "submitted":
                with suppress(RunnerError):
                    self._collect_batch(run_id, batch)
            results = {
                row["idx"]: ({"status": "errored", "error": error}, row["reserved"])
                for row in self.ledger.jobs(run_id, batch["seq"])
            }
            states = ("submitted", "sending", "unknown")
            self.ledger.settle(run_id, batch["seq"], results, states)

    def _export(self, run_id, out):
        """Write the output file in the order of the input. A reader never sees half a file,
        and a file that exists stays."""
        ids = {b["seq"]: b["batch_id"] for b in self.ledger.batches(run_id)}
        fd, temporary = tempfile.mkstemp(dir=out.parent, prefix=".claude-batch.")
        try:
            # For half of a surrogate pair, this writes the JSON escape.
            with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as f:
                for row in self.ledger.jobs(run_id):
                    line = {
                        "id": row["job_id"],
                        **json.loads(row["result"]),
                        "cost_usd": prices.usd(row["cost"]),
                        "run": run_id,
                        "batch": ids[row["seq"]],
                    }
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.link(temporary, out)  # Unlike a rename, this never replaces a file.
        except FileExistsError:
            # The same content: an earlier export stopped before the mark in the ledger.
            if not filecmp.cmp(temporary, out, shallow=False):
                raise RunnerError(
                    f"{out} exists. Use: claude-batch collect {run_id} --out OTHER_FILE"
                ) from None
        finally:
            os.unlink(temporary)
        self.ledger.exported(run_id, str(out))


def read_result(raw, row):
    """Change one API result to (output fields, cost). Only a message costs money."""
    kind = raw["type"]
    if kind in ("canceled", "expired"):
        return {"status": kind}, 0
    try:
        if kind == "errored":
            error = raw["error"].get("error", raw["error"])
            return {"status": "errored", "error": error}, 0
        return _read_message(raw["message"], row["model"])
    except (KeyError, TypeError, AttributeError) as e:
        # The job can have a cost, so the reservation becomes the cost.
        error = {"type": "unknown_result", "message": f"cannot read the result: {e!r}"}
        return {"status": "errored", "error": error, "raw": raw}, row["reserved"]


def _read_message(message, model):
    stop = message["stop_reason"]
    fields = {
        "status": "succeeded",
        "stop_reason": stop,
        "text": "".join(b["text"] for b in message["content"] if b["type"] == "text"),
        "message": message,
    }
    if stop == "refusal":
        fields["status"] = "refused"
    elif stop == "schema_enforcement_failed":
        fields["status"] = "errored"
        fields["error"] = {"type": stop, "message": "the output does not match the schema"}
    return fields, prices.real_cost(model, message["usage"])
