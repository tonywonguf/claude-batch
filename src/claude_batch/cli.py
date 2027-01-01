"""Command line of claude-batch."""

import argparse
import os
import re
import sqlite3
import sys
import tomllib
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import jobs as job_files
from . import key as key_file
from . import prices
from .errors import Busy, RunnerError

DEFAULTS = {
    "monthly_cap_usd": "200",
    "run_cap_usd": "5",
    "billing_day": 1,
    "billing_time": "00:00",
    "recover_grace_seconds": 300,
    "api_url": "https://api.anthropic.com",
}
NOT_READY = 75  # EX_TEMPFAIL: try again later


def load_config(path: Path) -> dict:
    try:
        given = tomllib.loads(path.read_text())
    except FileNotFoundError:
        given = {}
    except ValueError as e:
        raise RunnerError(f"{path}: {e}") from None
    extra = sorted(set(given) - set(DEFAULTS))
    if extra:
        raise RunnerError(f"{path}: unknown names: {', '.join(extra)}")
    config = DEFAULTS | given
    day = config["billing_day"]
    if type(day) is not int or not 1 <= day <= 28:
        raise RunnerError(f"{path}: billing_day must be an integer from 1 to 28")
    at = config["billing_time"]
    if type(at) is not str or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", at):
        raise RunnerError(f'{path}: billing_time must be "HH:MM" in UTC, from 00:00 to 23:59')
    grace = config["recover_grace_seconds"]
    if type(grace) not in (int, float) or not grace >= 0:
        raise RunnerError(f"{path}: recover_grace_seconds must be 0 or more")
    return config


def build_parser():
    p = argparse.ArgumentParser(
        prog="claude-batch",
        description="Send a JSONL file of jobs through the Claude Message Batches API.",
    )
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("submit", help="reserve the worst case cost and send the jobs")
    s.add_argument("jobs", help='JSONL file. Each line: {"id": "...", "params": {...}}')
    s.add_argument("--out", help="JSONL file for the results. It must not exist")
    s.add_argument("--run-cap", metavar="USD", help="cap of this run")
    s.add_argument("--dry-run", action="store_true", help="print the count and cost, send nothing")
    s = sub.add_parser("status", help="show the runs and the money of this credit period, offline")
    s.add_argument("run", nargs="?")
    s = sub.add_parser("collect", help=f"get results. Exit code {NOT_READY}: not ready")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("run", nargs="?")
    g.add_argument("--all", action="store_true", help="each open run. Not ready is not an error")
    s.add_argument("--out", help="write the results of RUN to this new file")
    s = sub.add_parser("resume", help="continue a run that stopped")
    s.add_argument("run")
    s = sub.add_parser("abandon", help="release the batches that the server does not have")
    s.add_argument("run")
    s.add_argument(
        "--lost",
        action="store_true",
        help="also close batches whose results are gone. Their worst case counts as their cost",
    )
    return p


class App:
    def __init__(self, home: Path):
        self.config_dir = home / ".config/claude-batch"
        self.state_dir = home / ".local/state/claude-batch"
        self.config = load_config(self.config_dir / "config.toml")
        self.monthly_cap = prices.parse_usd(self.config["monthly_cap_usd"])

    def ledger(self):
        from .ledger import Ledger

        return Ledger(
            self.state_dir / "ledger.db",
            self.config["billing_day"],
            billing_time=self.config["billing_time"],
        )

    def runner(self, ledger):
        # Late import: the SDK loads slowly, and offline commands do not use it.
        from .api import Api
        from .runner import Runner

        api = Api(key_file.read_key(self.config_dir / "key"), self.config["api_url"])
        return Runner(ledger, api, self.state_dir, self.config["recover_grace_seconds"])

    def submit(self, args):
        try:
            text = Path(args.jobs).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise RunnerError(f"cannot read {args.jobs}: {e}") from None
        jobs = job_files.parse(text)
        given = args.run_cap
        run_cap = prices.parse_usd(self.config["run_cap_usd"] if given is None else given)
        if args.dry_run:
            return self.dry_run(jobs, run_cap)
        if not args.out:
            raise RunnerError("--out is necessary")
        from .runner import check_out

        out = check_out(args.out)
        ledger = self.ledger()
        run_id = self.runner(ledger).submit(
            jobs, out, run_cap, self.monthly_cap, announce=lambda r: print(f"run {r}", flush=True)
        )
        return self.report_sent(ledger, run_id)

    def dry_run(self, jobs, run_cap):
        from .runner import dry_run_cost

        ledger = self.ledger()
        print(f"jobs: {len(jobs)}")
        for model, count in sorted(Counter(j.model for j in jobs).items()):
            print(f"  {model}: {count}")
        print(f"batches: {len(job_files.pack(jobs))}")
        print(f"worst case: {prices.usd(dry_run_cost(jobs))} USD (1 token for each byte of input)")
        print(f"run cap: {prices.usd(run_cap)} USD")
        print(f"left this period: {prices.usd(max(0, self.monthly_cap - ledger.committed()))} USD")
        print("nothing was sent")
        return 0

    def report_sent(self, ledger, run_id):
        """Show the batches of a run. The exit code is 1 when one of them has no batch id."""
        self.print_run(ledger, ledger.run(run_id))
        states = {b["state"] for b in ledger.batches(run_id)}
        return 0 if states <= {"submitted", "collected", "abandoned"} else 1

    def status(self, args):
        ledger = self.ledger()
        for run in [ledger.run(args.run)] if args.run else ledger.runs():
            self.print_run(ledger, run)
        print(
            f"period from {ledger.period_start():%Y-%m-%d %H:%M} UTC: "
            f"{prices.usd(ledger.committed())} USD of "
            f"{prices.usd(self.monthly_cap)} USD in use"
        )
        return 0

    @staticmethod
    def print_run(ledger, run):
        made = datetime.fromtimestamp(run["created"]).strftime("%Y-%m-%d %H:%M")
        jobs = len(ledger.jobs(run["id"]))
        ready = f", results in {run['out']}" if run["exported"] else ""
        print(f"{run['id']}  {made}  {jobs} jobs{ready}")
        for b in ledger.batches(run["id"]):
            closed = b["cost"] is not None
            money = f"cost {prices.usd(b['cost'])}" if closed else f"holds {prices.usd(b['reserved'])}"
            note = f"  {b['note']}" if b["note"] else ""
            print(f"  batch {b['seq']}: {b['state']}  {b['batch_id'] or '-'}  {money} USD{note}")

    def collect(self, args):
        if args.all and args.out:
            raise RunnerError("--out needs one RUN")
        out = None
        if args.out:
            from .runner import check_out

            out = check_out(args.out)
        ledger = self.ledger()
        if args.all:
            return self.collect_all(ledger)
        if not self.runner(ledger).collect(args.run, out):
            self.print_run(ledger, ledger.run(args.run))
            return NOT_READY
        self.print_result(ledger, args.run)
        return 0

    def collect_all(self, ledger):
        runs = ledger.runs(only_open=True)
        if not runs:
            return 0  # The timer must not need a key when there is no work.
        runner, code = self.runner(ledger), 0
        for run in runs:
            try:
                if runner.collect(run["id"]):
                    self.print_result(ledger, run["id"])
            except Busy:
                continue
            except (RunnerError, OSError) as e:
                print(f"claude-batch: run {run['id']}: {e}", file=sys.stderr)
                code = 1
        return code

    @staticmethod
    def print_result(ledger, run_id):
        import json

        counts = Counter(json.loads(j["result"])["status"] for j in ledger.jobs(run_id))
        cost = sum(b["cost"] for b in ledger.batches(run_id))
        parts = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
        print(f"run {run_id}: {parts}. Cost {prices.usd(cost)} USD. {ledger.run(run_id)['out']}")

    def resume(self, args):
        ledger = self.ledger()
        self.runner(ledger).resume(args.run)
        return self.report_sent(ledger, args.run)

    def abandon(self, args):
        ledger = self.ledger()
        self.runner(ledger).abandon(args.run, args.lost)
        self.print_run(ledger, ledger.run(args.run))
        return 0


def main(argv=None) -> int:
    key_file.scrub_environment()
    os.umask(0o077)  # The ledger and the results hold the text of the jobs.
    args = build_parser().parse_args(argv)
    try:
        return getattr(App(Path.home()), args.command)(args)
    except (RunnerError, OSError) as e:
        print(f"claude-batch: {e}", file=sys.stderr)
        return 2
    except sqlite3.Error as e:
        print(f"claude-batch: ledger: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
