"""The runner and the API module, in this process, against the fake API."""

import fcntl
import json
import time

import pytest

from claude_batch.api import API_URL, Api, NotAccepted, Unclear, check_url
from claude_batch.errors import RunnerError
from claude_batch.jobs import parse
from claude_batch.ledger import Ledger
from claude_batch.prices import USD
from claude_batch.runner import Runner, check_out, dry_run_cost, read_result
from conftest import KEY, rows
from fake_api import api_error, message


class Bench:
    def __init__(self, tmp_path, fake, grace=300):
        self.ahead = 0  # error of the clock of this computer, in seconds
        self.ledger = Ledger(tmp_path / "ledger.db", clock=lambda: time.time() + self.ahead)
        self.fake = fake
        self.dir = tmp_path
        self.out = tmp_path / "out.jsonl"
        self.runner = Runner(self.ledger, Api(KEY, fake.url), tmp_path, grace)

    def submit(self, text=None, cap=5):
        jobs = parse(text or rows("a", "b", "c"))
        return self.runner.submit(jobs, str(self.out), cap * USD, 200 * USD)

    def states(self, run):
        return [b["state"] for b in self.ledger.batches(run)]

    def read(self):
        return [json.loads(line) for line in self.out.read_text().splitlines()]


@pytest.fixture
def bench(tmp_path, fake):
    b = Bench(tmp_path, fake)
    yield b
    b.ledger.close()


def lose_answer(fake, keep, status=None):
    """The server gets the batch, or not, and the client gets no usable answer."""

    def fault(handler, body):
        if keep:
            fake.add(body["requests"])
        if status:
            handler.reply(status, api_error("api_error", "broken"))
        else:
            handler.close_connection = True
        return True

    fake.on_create = fault


def test_submit_and_collect(bench, fake):
    fake.answer = lambda r: message(r["params"]["messages"][0]["content"].upper())
    seen = []
    jobs = parse(rows("a", "b", "c"))
    run = bench.runner.submit(jobs, str(bench.out), 5 * USD, 200 * USD, announce=seen.append)
    assert seen == [run] and bench.states(run) == ["submitted"]
    # 100 counted tokens become 169. Batch prices of Haiku 5.5: 0.05 and 0.25, times 1.1.
    assert bench.ledger.committed() == 3 * (169 * 55_000 + 100 * 275_000)
    assert fake.counts == 3 and fake.creates == 1
    assert bench.runner.collect(run)
    got = bench.read()
    assert [(g["id"], g["text"], g["status"]) for g in got] == [
        ("a", "A", "succeeded"),
        ("b", "B", "succeeded"),
        ("c", "C", "succeeded"),
    ]
    assert got[0]["cost_usd"] == "0.000008" and got[0]["batch"] == "msgbatch_1"
    assert got[0]["run"] == run and got[0]["message"]["usage"]["output_tokens"] == 10
    assert bench.ledger.committed() == 3 * (100 * 50_000 + 10 * 250_000)
    assert bench.ledger.run(run)["exported"]
    assert not [p for p in bench.dir.iterdir() if p.name.startswith(".claude-batch")]


def test_request_has_the_params_and_a_custom_id_of_the_run(bench, fake):
    run = bench.submit(rows("job/ä 1", system="s"))
    sent = fake.batches["msgbatch_1"]["requests"]
    assert sent[0]["custom_id"] == f"{run}-0"
    assert sent[0]["params"]["system"] == "s"


def test_a_batch_that_runs_is_not_ready(bench, fake):
    fake.auto_end = False
    run = bench.submit()
    assert not bench.runner.collect(run)
    assert not bench.out.exists() and bench.states(run) == ["submitted"]
    fake.batches["msgbatch_1"]["ended"] = True
    assert bench.runner.collect(run)


def test_collect_again_writes_only_to_a_new_path(bench):
    run = bench.submit()
    bench.runner.collect(run)
    first = bench.out.read_text()
    bench.out.write_text("results of a different run")
    assert bench.runner.collect(run)
    assert bench.out.read_text() == "results of a different run"
    copy = bench.dir / "copy.jsonl"
    assert bench.runner.collect(run, str(copy))
    assert copy.read_text() == first
    assert bench.ledger.run(run)["out"] == str(copy)


def test_the_export_does_not_replace_a_file(bench):
    run = bench.submit()
    bench.out.write_text("mine")
    with pytest.raises(RunnerError, match=f"exists. Use: claude-batch collect {run} --out"):
        bench.runner.collect(run)
    assert bench.out.read_text() == "mine"
    assert not [p for p in bench.dir.iterdir() if p.name.startswith(".claude-batch")]
    assert bench.runner.collect(run, str(bench.dir / "other"))


@pytest.mark.parametrize("state", ["submitted", "sending", "unknown"])
def test_abandon_lost_closes_a_run_whose_results_are_gone(bench, fake, state):
    run = bench.submit()
    held = bench.ledger.committed()
    fake.batches.clear()
    with pytest.raises(RunnerError, match="HTTP 404"):
        bench.runner.collect(run)
    bench.ledger.db.execute("UPDATE batches SET state = ?", (state,))
    bench.runner.abandon(run, lost=True)
    assert bench.runner.collect(run)
    assert bench.ledger.committed() == held
    assert {(g["status"], g["error"]["type"]) for g in bench.read()} == {("errored", "results_lost")}
    assert sum(float(g["cost_usd"]) for g in bench.read()) >= held / USD


def test_abandon_lost_keeps_the_results_that_are_ready(bench):
    run = bench.submit()
    bench.runner.abandon(run, lost=True)
    assert bench.runner.collect(run)
    assert {g["status"] for g in bench.read()} == {"succeeded"}


def test_collect_names_the_step_for_a_batch_that_was_not_sent(bench, fake):
    lose_answer(fake, keep=False, status=429)
    run = bench.submit()
    with pytest.raises(RunnerError, match=f"not sent. Use: claude-batch resume {run}"):
        bench.runner.collect(run)


def test_the_export_accepts_its_own_finished_file(bench):
    """A process that stops after the link leaves the file without the mark in the ledger."""
    run = bench.submit()
    assert bench.runner.collect(run)
    bench.ledger.db.execute("UPDATE runs SET exported = NULL")
    assert bench.runner.collect(run)
    assert bench.ledger.run(run)["exported"]


def test_collect_reads_the_run_after_the_lock(bench, monkeypatch):
    run = bench.submit()
    lock = bench.runner._alone

    def slow_lock(run_id):
        monkeypatch.setattr(bench.runner, "_alone", lock)
        bench.runner.collect(run_id)
        bench.out.unlink()
        return lock(run_id)

    monkeypatch.setattr(bench.runner, "_alone", slow_lock)
    assert bench.runner.collect(run)
    assert not bench.out.exists()


def test_a_long_name_of_the_output_file(bench):
    bench.out = bench.dir / ("x" * 255)
    run = bench.submit()
    assert bench.runner.collect(run)
    assert len(bench.read()) == 3


def test_abandon_lost_also_releases_what_was_not_sent(bench, fake):
    lose_answer(fake, keep=False, status=402)
    run = bench.submit()
    bench.runner.abandon(run, lost=True)
    assert bench.states(run) == ["abandoned"] and bench.ledger.committed() == 0


def test_a_cut_result_file_keeps_the_reservation(bench, fake):
    run = bench.submit()
    held = bench.ledger.committed()
    fake.cut_results = True
    with pytest.raises(RunnerError, match="gave 2 of 3 results"):
        bench.runner.collect(run)
    assert bench.ledger.committed() == held
    fake.cut_results = False
    assert bench.runner.collect(run)


def test_run_cap_stops_before_the_send(bench, fake):
    with pytest.raises(RunnerError, match="run cap"):
        bench.submit(cap=0)
    assert fake.creates == 0


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413, 429])
def test_a_refused_batch_can_be_sent_again(bench, fake, status):
    lose_answer(fake, keep=False, status=status)
    run = bench.submit()
    assert fake.creates == 1 and bench.states(run) == ["not_sent"]
    assert f"HTTP {status}: " in bench.ledger.batch(run, 0)["note"]
    assert "req_test" in bench.ledger.batch(run, 0)["note"]
    fake.on_create = None
    bench.runner.resume(run)
    assert bench.states(run) == ["submitted"] and fake.creates == 2


@pytest.mark.parametrize("status", [None, 408, 409, 500, 529])
def test_a_lost_answer_is_sent_one_time_and_found_again(bench, fake, status):
    fake.auto_end = False
    lose_answer(fake, keep=True, status=status)
    run = bench.submit()
    assert fake.creates == 1 and bench.states(run) == ["unknown"]
    # The batch runs, so its job ids are not visible and nothing can be sent.
    fake.clock_offset = 10_000
    bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1
    assert "msgbatch_1 can be this batch" in bench.ledger.batch(run, 0)["note"]
    fake.batches["msgbatch_1"]["ended"] = True
    assert bench.runner.collect(run)
    assert fake.creates == 1 and len(bench.read()) == 3


def test_a_batch_that_did_not_arrive_is_sent_again_after_the_wait(bench, fake):
    lose_answer(fake, keep=False)
    run = bench.submit()
    fake.on_create = None
    fake.clock_offset = 1000  # The wait starts at the first search, not at the send.
    bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1
    assert "looks again after 300 s" in bench.ledger.batch(run, 0)["note"]
    bench.ahead = 5000  # A wrong clock of this computer does not make the wait shorter.
    fake.clock_offset = 1297
    bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1
    fake.clock_offset = 1303
    with pytest.raises(RunnerError, match="the clock of this computer must agree"):
        bench.runner.resume(run)
    assert bench.states(run) == ["not_sent"] and fake.creates == 1
    bench.ahead = 1303
    bench.runner.resume(run)
    assert bench.states(run) == ["submitted"] and fake.creates == 2


def test_a_wrong_clock_cannot_cause_a_second_send(bench, fake):
    """The search must not use the clock: the answer is lost and the clock is 2 hours ahead."""
    fake.add([{"custom_id": "old-0", "params": {}}])
    lose_answer(fake, keep=True, status=500)
    run = bench.submit()
    bench.ledger.db.execute("UPDATE batches SET sent = sent + 7200")
    fake.on_create = None
    bench.runner.resume(run)
    assert bench.ledger.batch(run, 0)["batch_id"] == "msgbatch_2"
    assert fake.creates == 1


@pytest.mark.parametrize("ahead", [-310, 310])
def test_a_wrong_clock_stops_before_the_reservation(bench, fake, ahead):
    bench.ahead = ahead
    with pytest.raises(RunnerError, match="must agree with the server in 300 s"):
        bench.submit()
    assert bench.ledger.runs() == [] and fake.creates == 0
    bench.ahead = ahead * 0.9
    bench.submit()


def test_no_server_time_means_no_send(bench, fake, monkeypatch):
    lose_answer(fake, keep=False)
    run = bench.submit()
    monkeypatch.setattr("claude_batch.api.parsedate_to_datetime", lambda text: int("x"))
    bench.runner.grace = 0
    bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1
    with pytest.raises(RunnerError, match="must agree with the server"):
        bench.submit(rows("z"))


def test_the_search_does_not_take_a_different_batch(bench, fake):
    def other(run, n, **more):
        return fake.add([{"custom_id": f"{run}-{i}", "params": {}} for i in range(n)], **more)

    lose_answer(fake, keep=False)
    run = bench.submit()
    other("ffffffffffffffff", 3, ended=True)  # same size, different run
    other("ffffffffffffffff", 2, ended=False)  # different size
    bench.runner.resume(run)
    assert bench.states(run) == ["unknown"]
    assert "not found yet" in bench.ledger.batch(run, 0)["note"]


def test_the_search_stops_at_the_newest_batch_before_the_send(bench, fake):
    old = fake.add([{"custom_id": "a", "params": {}}])
    new = fake.add([{"custom_id": "b", "params": {}}])
    api = bench.runner.api
    assert api.newest_batch() == new
    assert [b.id for b in api.batches_after(old)] == [new]
    assert [b.id for b in api.batches_after("")] == [new, old]


def test_a_key_of_a_different_workspace_cannot_cause_a_second_send(bench, fake):
    fake.add([{"custom_id": "old-0", "params": {}}])
    lose_answer(fake, keep=True)
    run = bench.submit()
    fake.on_create = None
    first, fake.batches = fake.batches, {}
    bench.runner.grace = 0
    for _ in range(2):
        with pytest.raises(RunnerError, match="msgbatch_1 is not in .* different workspace"):
            bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1
    fake.batches = first
    bench.runner.resume(run)
    assert bench.states(run) == ["submitted"] and fake.creates == 1


def test_the_search_finds_the_batch_when_the_older_one_was_deleted(bench, fake):
    old = fake.add([{"custom_id": "old-0", "params": {}}])
    lose_answer(fake, keep=True)
    run = bench.submit()
    fake.on_create = None
    del fake.batches[old]
    bench.runner.resume(run)
    assert bench.states(run) == ["submitted"] and fake.creates == 1


def test_an_old_batch_of_a_different_workspace_does_not_hide_the_wrong_key(
    bench, fake, monkeypatch
):
    fake.add([{"custom_id": "old-0", "params": {}}])
    lose_answer(fake, keep=True)
    run = bench.submit()
    foreign = [{"custom_id": f"x-{i}", "params": {}} for i in range(3)]
    fake.batches = {"msgbatch_9": fake.batches["msgbatch_2"] | {"requests": foreign}}

    def results(batch_id):
        raise RunnerError("no results")

    monkeypatch.setattr(bench.runner.api, "results", results)
    with pytest.raises(RunnerError, match="msgbatch_1 is not in .* different workspace"):
        bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1


def test_a_different_batch_without_results_does_not_stop_the_search(bench, fake, monkeypatch):
    lose_answer(fake, keep=True)
    run = bench.submit()
    gone = fake.add([{"custom_id": f"x-{i}", "params": {}} for i in range(3)])
    real = bench.runner.api.results

    def results(batch_id):
        if batch_id == gone:
            raise RunnerError("no results")
        return real(batch_id)

    monkeypatch.setattr(bench.runner.api, "results", results)
    bench.runner.grace = 0
    bench.runner.resume(run)
    assert bench.ledger.batch(run, 0)["batch_id"] == "msgbatch_1"
    bench.ledger.db.execute("UPDATE batches SET state = 'unknown', batch_id = NULL")
    del fake.batches["msgbatch_1"]
    bench.runner.resume(run)
    assert bench.states(run) == ["unknown"] and fake.creates == 1
    assert f"{gone} can be this batch" in bench.ledger.batch(run, 0)["note"]
    note = bench.ledger.batch(run, 0)["note"]
    assert "Only if its results are gone for ever, use: abandon --lost" in note


def test_the_search_finds_the_correct_part_of_a_run(bench, fake, monkeypatch):
    monkeypatch.setattr("claude_batch.jobs.MAX_REQUESTS", 1)
    run = bench.submit(rows("a", "b"))
    assert bench.states(run) == ["submitted", "submitted"]
    bench.ledger.db.execute("UPDATE batches SET state = 'sending', batch_id = NULL")
    bench.runner.resume(run)
    assert [b["batch_id"] for b in bench.ledger.batches(run)] == ["msgbatch_1", "msgbatch_2"]
    assert fake.creates == 2


def test_a_problem_stops_the_next_batch_and_resume_sends_the_rest(bench, fake, monkeypatch):
    monkeypatch.setattr("claude_batch.jobs.MAX_REQUESTS", 1)
    lose_answer(fake, keep=False, status=429)
    run = bench.submit()
    assert bench.states(run) == ["not_sent", "planned", "planned"] and fake.creates == 1
    fake.on_create = None
    bench.runner.resume(run)
    assert bench.states(run) == ["submitted"] * 3
    assert bench.runner.collect(run)
    assert [g["id"] for g in bench.read()] == ["a", "b", "c"]
    assert [g["batch"] for g in bench.read()] == ["msgbatch_1", "msgbatch_2", "msgbatch_3"]


def test_abandon_gives_canceled_jobs_and_releases_the_money(bench, fake):
    lose_answer(fake, keep=False, status=402)
    run = bench.submit()
    bench.runner.abandon(run)
    assert bench.states(run) == ["abandoned"] and bench.ledger.committed() == 0
    assert bench.runner.collect(run)
    got = bench.read()
    assert {g["status"] for g in got} == {"canceled"} and got[0]["batch"] is None
    assert got[0]["error"]["type"] == "not_sent"


def test_abandon_keeps_a_batch_that_the_server_can_have(bench, fake):
    fake.auto_end = False
    lose_answer(fake, keep=True)
    run = bench.submit()
    bench.runner.abandon(run)
    assert bench.states(run) == ["unknown"] and bench.ledger.committed() > 0


@pytest.mark.parametrize("step", ["resume", "collect", "abandon"])
def test_one_process_at_a_time_works_on_a_run(bench, step):
    run = bench.submit()
    with open(bench.dir / "locks" / run, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(RunnerError, match=f"another process works on run {run}"):
            getattr(bench.runner, step)(run)


@pytest.mark.parametrize("step", ["resume", "collect", "abandon"])
def test_a_run_that_does_not_exist(bench, step):
    with pytest.raises(RunnerError, match="no run x"):
        getattr(bench.runner, step)("x")


def test_a_batch_with_a_job_of_a_different_run_stops(bench, fake):
    run = bench.submit()
    fake.batches["msgbatch_1"]["requests"][0]["custom_id"] = "else-0"
    with pytest.raises(RunnerError, match="msgbatch_1 holds a job of a different run"):
        bench.runner.collect(run)


def test_an_export_problem_leaves_no_file_and_can_be_done_again(bench, monkeypatch):
    run = bench.submit()
    with monkeypatch.context() as m:
        m.setattr("os.link", lambda a, b: (_ for _ in ()).throw(OSError("full")))
        with pytest.raises(OSError, match="full"):
            bench.runner.collect(run)
    assert not [p for p in bench.dir.iterdir() if p.name.startswith((".claude-batch", "out"))]
    assert bench.ledger.run(run)["exported"] is None
    assert bench.runner.collect(run)


ROW = {"model": "claude-opus-5-6", "reserved": 777}


def test_read_result_statuses():
    ok, cost = read_result(message("t"), ROW)
    assert (ok["status"], ok["stop_reason"], ok["text"]) == ("succeeded", "end_turn", "t")
    assert cost == 100 * 2_000_000 + 10 * 10_000_000
    assert read_result({"type": "canceled"}, ROW) == ({"status": "canceled"}, 0)
    assert read_result({"type": "expired"}, ROW) == ({"status": "expired"}, 0)
    inner = {"type": "invalid_request_error", "message": "bad"}
    expected = ({"status": "errored", "error": inner}, 0)
    assert read_result({"type": "errored", "error": api_error()}, ROW) == expected
    assert read_result({"type": "errored", "error": inner}, ROW) == expected


def test_refused_and_schema_problems_cost_money():
    refused, cost = read_result(message("", "refusal"), ROW)
    assert refused["status"] == "refused" and cost > 0
    schema, cost = read_result(message("", "schema_enforcement_failed"), ROW)
    assert schema["status"] == "errored" and cost > 0
    assert schema["error"]["type"] == "schema_enforcement_failed"


def test_text_joins_text_blocks_only():
    m = message("a")
    m["message"]["content"] += [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "b"}]
    assert read_result(m, ROW)[0]["text"] == "ab"


@pytest.mark.parametrize(
    "raw",
    [{"type": "new"}, {"type": "succeeded", "message": {}}, {"type": "errored", "error": None}],
)
def test_a_result_that_cannot_be_read_costs_the_reservation(raw):
    got, cost = read_result(raw, ROW)
    assert (got["status"], got["raw"], cost) == ("errored", raw, 777)
    assert got["error"]["type"] == "unknown_result"


def test_dry_run_cost_counts_each_byte():
    job = parse(rows("a"))[0]
    assert dry_run_cost([job, job]) == 2 * ((job.size + 2000) * 55_000 + 100 * 275_000)


def test_check_out(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert check_out("x.jsonl") == str(tmp_path / "x.jsonl")
    (tmp_path / "x.jsonl").touch()
    with pytest.raises(RunnerError, match="exists"):
        check_out("x.jsonl")
    with pytest.raises(RunnerError, match="cannot write to"):
        check_out("none/x.jsonl")


def test_the_key_goes_to_two_places_only():
    assert check_url(API_URL) == "https://api.anthropic.com"
    assert check_url("http://127.0.0.1:80") == "http://127.0.0.1:80"
    for bad in (
        "http://api.anthropic.com",
        "https://api.anthropic.com.evil.test",
        "http://127.0.0.1@evil.test",
        "http://127.0.0.2",
        "https://127.0.0.1",
    ):
        with pytest.raises(RunnerError, match="api_url must be"):
            Api(KEY, bad)


def test_reads_are_tried_again_two_times_at_most(fake, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    api = Api(KEY, fake.url)
    seen = len(fake.headers)
    with pytest.raises(RunnerError, match="HTTP 404"):
        api.retrieve("none")
    assert len(fake.headers) - seen == 1
    assert api.client.max_retries == 2


def test_the_count_waits_when_the_rate_limit_stops_it(fake, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fake.count_faults = [429] * 4
    assert Api(KEY, fake.url).count([{"model": "m", "messages": []}]) == [100]


def test_ctrl_c_stops_the_counts_that_wait(fake, monkeypatch):
    def stop(future):
        raise KeyboardInterrupt

    monkeypatch.setattr("concurrent.futures.Future.result", stop)
    with pytest.raises(KeyboardInterrupt):
        Api(KEY, fake.url).count([{"model": "m", "messages": []}] * 200)
    assert fake.counts < 100


def test_a_count_problem_names_the_job(fake):
    fake.count_faults = [400]
    jobs = [{"model": "m", "messages": []}]
    with pytest.raises(RunnerError, match="the token count did not succeed for job 1 of 1: HTTP 400"):
        Api(KEY, fake.url).count(jobs)


def test_create_errors(fake, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    api = Api(KEY, fake.url)
    lose_answer(fake, keep=False, status=400)
    with pytest.raises(NotAccepted, match="HTTP 400"):
        api.create([])
    fake.close()
    with pytest.raises(Unclear, match="APIConnectionError"):
        api.create([])
    with pytest.raises(RunnerError, match="the token count did not succeed"):
        api.count([{"model": "m", "messages": []}])
    with pytest.raises(RunnerError, match="no results for b"):
        list(api.results("b"))
    fake.close = lambda: None


@pytest.mark.parametrize("size, ended", [(2, True), (3, False)])
def test_the_search_goes_past_a_newer_batch_of_a_different_run(bench, fake, size, ended):
    """A search that stops early sends the batch a second time."""
    lose_answer(fake, keep=True)
    run = bench.submit()
    other = [{"custom_id": f"ffffffffffffffff-{i}", "params": {}} for i in range(size)]
    fake.add(other, ended=ended)
    bench.runner.grace = 0
    bench.runner.resume(run)
    assert bench.ledger.batch(run, 0)["batch_id"] == "msgbatch_1"
    assert fake.creates == 1


def test_the_search_reads_only_what_is_newer_than_the_send(bench, fake, monkeypatch):
    old = fake.add([{"custom_id": "old-0", "params": {}}])
    lose_answer(fake, keep=True)
    run = bench.submit()
    assert bench.ledger.batch(run, 0)["newest_before"] == old
    seen = []
    search = bench.runner.api.batches_after
    monkeypatch.setattr(
        bench.runner.api, "batches_after", lambda i: seen.append(i) or search(i)
    )
    bench.runner.resume(run)
    assert seen == [old]


def test_a_lost_answer_stops_the_next_batch(bench, fake, monkeypatch):
    monkeypatch.setattr("claude_batch.jobs.MAX_REQUESTS", 1)
    lose_answer(fake, keep=True)
    run = bench.submit()
    assert bench.states(run) == ["unknown", "planned", "planned"] and fake.creates == 1
    assert "APIConnectionError" in bench.ledger.batch(run, 0)["note"]


def test_abandon_lost_counts_each_batch_one_time(bench, fake, monkeypatch):
    monkeypatch.setattr("claude_batch.jobs.MAX_REQUESTS", 1)
    run = bench.submit()
    held = [b["reserved"] for b in bench.ledger.batches(run)]
    fake.batches.clear()
    bench.runner.abandon(run, lost=True)
    assert [b["cost"] for b in bench.ledger.batches(run)] == held


def test_abandon_looks_for_the_batch_first(bench, fake):
    lose_answer(fake, keep=True)
    run = bench.submit()
    bench.runner.abandon(run)
    assert bench.states(run) == ["submitted"] and bench.ledger.committed() > 0


def test_a_cache_write_makes_the_worst_case_larger(bench):
    """The price of a cache write for 1 hour is 2 times the input price."""
    marked = [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]
    text = rows("a", system=marked)
    job = parse(text)[0]
    assert dry_run_cost([job]) == (job.size + 2000) * 110_000 + 100 * 275_000
    bench.submit(text)
    assert bench.ledger.committed() == 169 * 110_000 + 100 * 275_000


def test_proxy_variables_do_not_move_the_key(fake, monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    api = Api(KEY, fake.url)
    assert api.client._client.trust_env is False
    assert api.newest_batch() == ""


def test_the_send_has_a_long_time_limit_and_no_second_try(fake, monkeypatch):
    api = Api(KEY, fake.url)
    seen = {}
    real = api.client.with_options
    monkeypatch.setattr(api.client, "with_options", lambda **o: seen.update(o) or real(**o))
    api.create([{"custom_id": "a", "params": {}}])
    assert seen == {"max_retries": 0, "timeout": 600}


def test_the_export_makes_its_file_in_the_folder_of_the_output(bench, fake, monkeypatch):
    """A link needs the two names on one file system. The text keeps its letters."""
    import tempfile

    seen = {}
    real = tempfile.mkstemp
    monkeypatch.setattr("tempfile.mkstemp", lambda **o: seen.update(o) or real(**o))
    fake.answer = lambda r: message("é")
    run = bench.submit(rows("a"))
    bench.runner.collect(run)
    assert seen == {"dir": bench.dir, "prefix": ".claude-batch."}
    assert '"text": "é"' in bench.out.read_text(encoding="utf-8")
