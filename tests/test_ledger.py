import threading
from datetime import UTC, datetime

import pytest

from claude_batch.errors import RunnerError
from claude_batch.jobs import Job
from claude_batch.ledger import Ledger, period_of, period_start
from claude_batch.prices import USD


def at(*args):
    return datetime(*args, tzinfo=UTC).timestamp()


class Clock:
    def __init__(self, now=at(2026, 12, 21)):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def ledger(tmp_path, clock):
    book = Ledger(tmp_path / "state/ledger.db", clock=clock)
    yield book
    book.close()


def job(name="a"):
    return Job(name, {"model": "claude-haiku-5-5", "max_tokens": 1}, 10)


def reserve(ledger, run, *worst, cap=100, month=200, digest=None, out=None):
    batches = [[(job(f"{run}{i}"), int(w * USD))] for i, w in enumerate(worst)]
    return ledger.reserve(
        run, digest or run, out or f"/{run}", batches, int(cap * USD), int(month * USD)
    )


def submitted(ledger, run, seq=0):
    ledger.start_send(run, seq, "")
    ledger.sent(run, seq, f"b-{run}-{seq}")


def state(ledger, run, seq=0):
    return ledger.batch(run, seq)["state"]


@pytest.mark.parametrize(
    "when, day, period",
    [
        (at(2026, 12, 21), 1, "2026-12-01"),
        (at(2026, 12, 21), 21, "2026-12-21"),
        (at(2026, 12, 21), 22, "2026-11-22"),
        (at(2026, 1, 5), 6, "2025-12-06"),
        (at(2026, 2, 5), 6, "2026-01-06"),
    ],
)
def test_period(when, day, period):
    assert period_of(when, day) == period


def test_reserve_holds_the_worst_case(ledger):
    assert reserve(ledger, "r", 1, 2) == 3 * USD
    assert ledger.committed() == 3 * USD
    assert [b["reserved"] for b in ledger.batches("r")] == [USD, 2 * USD]
    assert [(j["seq"], j["idx"], j["job_id"]) for j in ledger.jobs("r")] == [
        (0, 0, "r0"),
        (1, 1, "r1"),
    ]


def test_caps_are_inclusive_and_a_refusal_writes_nothing(ledger):
    with pytest.raises(RunnerError, match="4.500000 USD and the run cap is 4.000000 USD"):
        reserve(ledger, "r", 4.5, cap=4)
    assert ledger.runs() == [] and ledger.committed() == 0
    reserve(ledger, "r", 4, cap=4, month=10)
    with pytest.raises(RunnerError, match="4.000000 USD of this credit period is in use"):
        reserve(ledger, "s", 6.5, month=10)
    assert len(ledger.runs()) == 1
    reserve(ledger, "s", 6, month=10)
    assert ledger.committed() == 10 * USD


def test_two_runs_at_the_same_time_cannot_pass_the_cap(tmp_path):
    path = tmp_path / "ledger.db"
    Ledger(path).close()
    start, passed, refused = threading.Barrier(8), [], []

    def run(name):
        book = Ledger(path)
        start.wait()
        try:
            reserve(book, name, 60, month=130)
            passed.append(name)
        except RunnerError as e:
            refused.append(str(e))
        book.close()

    threads = [threading.Thread(target=run, args=(f"r{i}",)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(passed) == 2
    assert len(refused) == 6 and all("monthly cap" in r for r in refused)


def test_the_real_cost_replaces_the_reservation(ledger):
    reserve(ledger, "r", 5)
    submitted(ledger, "r")
    assert ledger.settle("r", 0, {0: ({"status": "succeeded"}, USD)})
    assert ledger.committed() == USD
    row = ledger.jobs("r")[0]
    assert (row["cost"], row["params"], row["result"]) == (USD, None, '{"status": "succeeded"}')


def test_a_second_settle_changes_nothing(ledger):
    reserve(ledger, "r", 5)
    submitted(ledger, "r")
    ledger.settle("r", 0, {0: ({}, USD)})
    assert not ledger.settle("r", 0, {0: ({}, 3 * USD)})
    assert ledger.committed() == USD and ledger.jobs("r")[0]["cost"] == USD


def test_a_new_month_frees_closed_batches_and_keeps_open_ones(ledger, clock):
    reserve(ledger, "old", 5)
    submitted(ledger, "old")
    ledger.settle("old", 0, {0: ({}, 5 * USD)})
    reserve(ledger, "open", 7)
    submitted(ledger, "open")
    clock.now = at(2027, 1, 1)
    assert ledger.period() == "2027-01-01"
    assert ledger.committed() == 7 * USD
    # Sent in December and completed in January: it counts in both months.
    ledger.settle("open", 0, {0: ({}, 2 * USD)})
    assert ledger.committed() == 2 * USD
    clock.now = at(2026, 12, 31)
    assert ledger.committed() == 7 * USD
    clock.now = at(2027, 2, 1)
    assert ledger.committed() == 0


def test_billing_day_moves_the_month(tmp_path, clock):
    book = Ledger(tmp_path / "l.db", billing_day=22, clock=clock)
    assert book.period() == "2026-11-22"
    book.close()


def test_a_batch_counts_in_the_month_of_its_send(ledger, clock):
    reserve(ledger, "r", 5)
    clock.now = at(2027, 1, 2)
    submitted(ledger, "r")
    clock.now = at(2027, 2, 2)
    ledger.settle("r", 0, {0: ({}, USD)})
    clock.now = at(2027, 1, 3)
    assert ledger.committed() == USD
    clock.now = at(2026, 12, 30)
    assert ledger.committed() == 0


def test_an_open_run_blocks_the_same_jobs_and_the_same_output(ledger):
    reserve(ledger, "r", 1, digest="d", out="/x")
    for same in ({"digest": "d"}, {"out": "/x"}):
        with pytest.raises(RunnerError, match="claude-batch resume r"):
            reserve(ledger, "s", 1, **same)
    ledger.exported("r", "/x")
    reserve(ledger, "s", 1, digest="d", out="/x")


def test_state_changes_only_from_the_correct_state(ledger):
    reserve(ledger, "r", 1)
    assert not ledger.sent("r", 0, "b")
    assert not ledger.not_sent("r", 0, "n")
    assert not ledger.unknown("r", 0, "n")
    assert not ledger.settle("r", 0, {})
    assert ledger.start_send("r", 0, "b0")
    assert not ledger.start_send("r", 0, "b0")
    assert state(ledger, "r") == "sending"
    assert ledger.unknown("r", 0, "why")
    assert (state(ledger, "r"), ledger.batch("r", 0)["note"]) == ("unknown", "why")
    assert not ledger.start_send("r", 0, "b0")
    assert not ledger.abandon("r", 0, {})
    assert ledger.not_sent("r", 0, "gone")
    assert ledger.batch("r", 0)["note"] == "gone"
    assert ledger.committed() == USD
    assert ledger.start_send("r", 0, "b0")
    assert ledger.batch("r", 0)["note"] is None
    assert ledger.sent("r", 0, "b1")
    assert ledger.batch_ids() == {"b1"}
    assert not ledger.unknown("r", 0, "n")
    assert not ledger.abandon("r", 0, {})


def test_a_change_touches_one_batch_of_one_run(ledger):
    reserve(ledger, "r", 1, 1)
    reserve(ledger, "s", 1, 1)
    ledger.start_send("r", 1, "")
    assert [b["state"] for b in ledger.batches("r")] == ["planned", "sending"]
    assert [b["state"] for b in ledger.batches("s")] == ["planned", "planned"]
    ledger.probed("r", 1, 5)
    assert ledger.batch("r", 0)["probed"] is None and ledger.batch("s", 1)["probed"] is None


def test_abandon_releases_the_money(ledger):
    reserve(ledger, "r", 1, 2)
    submitted(ledger, "r", 0)
    assert ledger.abandon("r", 1, {"status": "canceled"})
    assert ledger.committed() == USD
    first, second = ledger.jobs("r")
    assert first["result"] is None and first["params"]
    assert (second["result"], second["cost"]) == ('{"status": "canceled"}', 0)


def test_probe_time_is_the_first_one_until_the_next_send(ledger, clock):
    reserve(ledger, "r", 1)
    ledger.start_send("r", 0, "b0")
    assert ledger.batch("r", 0)["newest_before"] == "b0"
    assert ledger.probed("r", 0, 10) == 10
    assert ledger.probed("r", 0, 60) == 10
    ledger.not_sent("r", 0, "")
    clock.now += 50
    ledger.start_send("r", 0, "b1")
    row = ledger.batch("r", 0)
    assert (row["probed"], row["sent"], row["newest_before"]) == (None, clock.now, "b1")


def test_a_lost_batch_can_close_with_its_reservation(ledger):
    reserve(ledger, "r", 5)
    lost = ("submitted", "unknown")
    assert not ledger.settle("r", 0, {0: ({}, 5 * USD)}, lost)
    ledger.start_send("r", 0, "")
    ledger.unknown("r", 0, "")
    assert ledger.settle("r", 0, {0: ({}, 5 * USD)}, lost)
    assert (state(ledger, "r"), ledger.committed()) == ("collected", 5 * USD)


def test_runs_are_in_order_and_can_be_open_only(ledger, clock):
    reserve(ledger, "z", 1)
    clock.now += 1
    reserve(ledger, "a", 1)
    ledger.exported("z", "/new")
    assert [r["id"] for r in ledger.runs()] == ["z", "a"]
    assert [r["id"] for r in ledger.runs(only_open=True)] == ["a"]
    assert ledger.run("z")["exported"] == clock.now
    assert (ledger.run("z")["out"], ledger.run("a")["out"]) == ("/new", "/a")
    with pytest.raises(RunnerError, match="no run q"):
        ledger.run("q")


def test_data_stays_after_a_restart(tmp_path, ledger):
    reserve(ledger, "r", 1)
    ledger.start_send("r", 0, "b0")
    again = Ledger(tmp_path / "state/ledger.db")
    assert state(again, "r") == "sending"
    assert again.db.execute("PRAGMA synchronous").fetchone()[0] == 2
    again.close()


@pytest.mark.parametrize(
    "when, start",
    [
        (at(2026, 12, 15, 12, 29, 59), at(2026, 11, 15, 12, 30)),
        (at(2026, 12, 15, 12, 30), at(2026, 12, 15, 12, 30)),
        (at(2027, 1, 15, 12, 29, 59), at(2026, 12, 15, 12, 30)),
        (at(2027, 1, 15, 12, 30), at(2027, 1, 15, 12, 30)),
    ],
)
def test_a_period_starts_at_the_time_of_the_day(when, start):
    assert period_start(when, 15, "12:30").timestamp() == start
    assert period_of(when, 15, "12:30") == datetime.fromtimestamp(start, UTC).date().isoformat()


def credit_book(tmp_path, clock, day=15, time="12:30"):
    return Ledger(tmp_path / "l.db", billing_day=day, clock=clock, billing_time=time)


def test_the_cap_holds_for_the_whole_credit_period(tmp_path, clock):
    clock.now = at(2026, 12, 15, 12, 30)
    book = credit_book(tmp_path, clock)
    reserve(book, "r", 9, month=10)
    submitted(book, "r")
    book.settle("r", 0, {0: ({}, 9 * USD)})
    clock.now = at(2027, 1, 15, 12, 29, 59)
    with pytest.raises(RunnerError, match="monthly cap"):
        reserve(book, "s", 2, month=10)
    clock.now = at(2027, 1, 15, 12, 30)
    assert book.committed() == 0
    reserve(book, "s", 2, month=10)
    book.close()


def test_a_new_configuration_keeps_what_was_sent_in_the_period(tmp_path, clock):
    """Spend with calendar month labels before the change still counts, if it is in the period."""
    old = Ledger(tmp_path / "l.db", clock=clock)
    for name, sent, cost in (("before", at(2026, 12, 13), 5), ("inside", at(2026, 12, 17), 3)):
        clock.now = sent
        reserve(old, name, cost)
        submitted(old, name)
        old.settle(name, 0, {0: ({}, cost * USD)})
    assert old.committed() == 8 * USD
    old.close()
    clock.now = at(2026, 12, 18)
    book = credit_book(tmp_path, clock)
    assert book.committed() == 3 * USD
    clock.now = at(2026, 12, 17)
    assert book.committed() == 3 * USD
    book.close()


def test_a_new_configuration_keeps_what_ended_in_the_period(tmp_path, clock):
    """An earlier version made this ledger, so it has no column for the time of the end."""
    clock.now = at(2026, 12, 20)
    book = Ledger(tmp_path / "l.db", clock=clock)
    book.db.execute("ALTER TABLE batches DROP COLUMN settled")
    book.close()
    book = Ledger(tmp_path / "l.db", clock=clock)
    reserve(book, "r", 50)
    book.start_send("r", 0, "")
    book.sent("r", 0, "b")
    clock.now = at(2027, 1, 3)
    book.settle("r", 0, {0: ({}, 50)})
    book.close()
    book = Ledger(tmp_path / "l.db", billing_day=2, clock=clock)
    assert book.committed() == 50
    clock.now = at(2027, 2, 2)
    assert book.committed() == 0


def test_two_programs_can_add_the_column_to_an_old_ledger(tmp_path, clock, monkeypatch):
    path = tmp_path / "l.db"
    book = Ledger(path, clock=clock)
    book.db.execute("ALTER TABLE batches DROP COLUMN settled")
    book.close()
    look = Ledger._has_settled

    def second_program_is_faster(self):
        answer = look(self)
        monkeypatch.setattr(Ledger, "_has_settled", look)
        Ledger(path, clock=clock).close()
        return answer

    monkeypatch.setattr(Ledger, "_has_settled", second_program_is_faster)
    book = Ledger(path, clock=clock)
    assert book.committed() == 0
    book.close()


def test_the_label_of_the_ledger_uses_the_time_of_the_day(tmp_path, clock):
    clock.now = at(2026, 12, 15, 10, 0)
    book = credit_book(tmp_path, clock)
    assert book.period() == "2026-11-15"
    book.close()
