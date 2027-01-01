"""The command line in this process, so that these tests are fast."""

import fcntl
import json
import os

import pytest

from claude_batch import cli as cli_module
from conftest import KEY, rows
from fake_api import api_error, message


@pytest.fixture
def cli(home, tmp_path, monkeypatch, capsys):
    (tmp_path / "jobs.jsonl").write_text(rows("a", "b", "c"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-WRONG")
    mask = os.umask(0o022)

    def run(*args, code=0):
        try:
            got = cli_module.main(args)
        except SystemExit as e:
            got = e.code
        out, err = capsys.readouterr()
        assert got == code, (out, err)
        assert KEY not in out + err
        # Results go to stdout and problems go to stderr.
        assert bool(err) == (code == 2 or "claude-batch: " in err), err
        return out + err

    run.dir = tmp_path
    run.home = home
    yield run
    os.umask(mask)


def run_id(text):
    return text.split("run ", 1)[1].split()[0]


def results(cli, name="out.jsonl"):
    return [json.loads(line) for line in (cli.dir / name).read_text().splitlines()]


def test_dry_run_sends_nothing_and_needs_no_key(cli, fake):
    (cli.home / ".config/claude-batch/key").unlink()
    out = cli("submit", "jobs.jsonl", "--dry-run")
    assert "jobs: 3\n  claude-haiku-5-5: 3\nbatches: 1\nworst case: 0.0004" in out
    assert "run cap: 5.000000 USD\nleft this period: 200.000000 USD\nnothing was sent" in out
    assert fake.headers == []


def test_caps(cli, fake):
    assert "run cap is 0.000100 USD" in cli(
        "submit", "jobs.jsonl", "--out", "o", "--run-cap", "0.0001", code=2
    )
    with open(cli.home / ".config/claude-batch/config.toml", "a") as f:
        f.write("monthly_cap_usd = 0.0002\n")
    cli("submit", "jobs.jsonl", "--out", "o")
    (cli.dir / "more.jsonl").write_text(rows("x", "y", "z"))
    assert "the monthly cap is 0.000200 USD" in cli("submit", "more.jsonl", "--out", "p", code=2)
    assert fake.creates == 1


def test_a_refused_batch_and_abandon(cli, fake):
    fake.on_create = lambda h, b: h.reply(402, api_error("billing_error", "no credit")) or True
    out = cli("submit", "jobs.jsonl", "--out", "out.jsonl", code=1)
    assert "not_sent" in out and "HTTP 402" in out and "no credit" in out
    run = run_id(out)
    cli("resume", run, code=1)
    assert "abandoned" in cli("abandon", run)
    assert "3 canceled. Cost 0.000000 USD" in cli("collect", run)


def test_the_key_file_rules_stop_the_command(cli, fake):
    key = cli.home / ".config/claude-batch/key"
    key.chmod(0o644)
    assert "has mode 644" in cli("submit", "jobs.jsonl", "--out", "o", code=2)
    assert fake.headers == []


def test_collect_all_with_no_work_needs_no_key(cli):
    (cli.home / ".config/claude-batch/key").unlink()
    assert cli("collect", "--all") == ""


def test_collect_all_continues_after_a_problem(cli, fake):
    fake.auto_end = True
    first = run_id(cli("submit", "jobs.jsonl", "--out", "out.jsonl"))
    (cli.dir / "more.jsonl").write_text(rows("x"))
    cli("submit", "more.jsonl", "--out", "more.out")
    fake.batches["msgbatch_1"]["requests"][0]["custom_id"] = "else-0"
    text = cli("collect", "--all", code=1)
    assert f"claude-batch: run {first}: batch msgbatch_1 holds a job" in text
    assert [g["id"] for g in results(cli, "more.out")] == ["x"]


@pytest.mark.parametrize(
    "line, reason",
    [
        ("cap = 1", "unknown names: cap"),
        ("billing_day = 0", "billing_day must be"),
        ("billing_day = 29", "billing_day must be"),
        ("billing_day = true", "billing_day must be"),
        ('billing_time = "24:00"', "billing_time must be"),
        ('billing_time = "12:60"', "billing_time must be"),
        ('billing_time = "9:00"', "billing_time must be"),
        ('billing_time = "09:00:00"', "billing_time must be"),
        ("billing_time = 900", "billing_time must be"),
        ("recover_grace_seconds = -1", "recover_grace_seconds must be"),
        ("recover_grace_seconds = nan", "recover_grace_seconds must be"),
        ("monthly_cap_usd = -5", "less than 0"),
        ("x", "config.toml: "),
    ],
)
def test_a_bad_configuration_stops(cli, line, reason):
    (cli.home / ".config/claude-batch/config.toml").write_text(line)
    assert reason in cli("status", code=2)


def test_the_configuration_limits_are_correct(cli):
    config = cli.home / ".config/claude-batch/config.toml"
    for day in (1, 28):
        config.write_text(f"billing_day = {day}\nrecover_grace_seconds = 0.5\n")
        assert f"-{day:02d} 00:00 UTC: 0.000000 USD" in cli("status")
    config.unlink()
    assert "of 200.000000 USD in use" in cli("status")


def test_bad_input(cli):
    assert "cannot read none" in cli("submit", "none", "--out", "o", code=2)
    assert "--out is necessary" in cli("submit", "jobs.jsonl", code=2)
    assert "no run x" in cli("status", "x", code=2)
    cli("collect", code=2)


def test_status_of_a_full_run(cli, fake):
    fake.auto_end = False
    run = run_id(cli("submit", "jobs.jsonl", "--out", "out.jsonl"))
    text = cli("status")
    assert text.startswith(f"{run}  20") and "  3 jobs\n" in text
    assert "  batch 0: submitted  msgbatch_1  holds 0.000111 USD\n" in text
    assert "0.000111 USD of 200.000000 USD in use" in text
    assert "batch 0: submitted" in cli("collect", run, code=75)
    fake.batches["msgbatch_1"]["ended"] = True
    text = cli("collect", run)
    assert text == f"run {run}: 3 succeeded. Cost 0.000023 USD. {cli.dir / 'out.jsonl'}\n"
    text = cli("status", run)
    assert f"3 jobs, results in {cli.dir / 'out.jsonl'}\n" in text
    assert "  batch 0: collected  msgbatch_1  cost 0.000023 USD\n" in text
    cli("resume", run)
    for p in (cli.home / ".local/state/claude-batch/ledger.db", cli.dir / "out.jsonl"):
        assert p.stat().st_mode & 0o777 == 0o600
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_an_output_file_that_exists_stops_before_the_send(cli, fake):
    (cli.dir / "out.jsonl").touch()
    assert "out.jsonl exists" in cli("submit", "jobs.jsonl", "--out", "out.jsonl", code=2)
    assert fake.headers == []


def test_the_left_amount_does_not_go_under_zero(cli):
    cli("submit", "jobs.jsonl", "--out", "o")
    with open(cli.home / ".config/claude-batch/config.toml", "a") as f:
        f.write("monthly_cap_usd = 0\n")
    assert "left this period: 0.000000 USD" in cli("submit", "jobs.jsonl", "--dry-run")


def test_resume_uses_the_configured_wait(cli, fake):
    config = cli.home / ".config/claude-batch/config.toml"
    config.write_text(config.read_text().replace("seconds = 0", "seconds = 60"))
    fake.on_create = lambda h, b: h.reply(500, api_error()) or True
    run = run_id(cli("submit", "jobs.jsonl", "--out", "o", code=1))
    assert "looks again after 60 s" in cli("resume", run, code=1)


def test_collect_out_and_abandon_lost(cli, fake):
    run = run_id(cli("submit", "jobs.jsonl", "--out", "out.jsonl"))
    assert "--out needs one RUN" in cli("collect", "--all", "--out", "x", code=2)
    cli("collect", run, "--out", "x.jsonl")
    assert len(results(cli, "x.jsonl")) == 3 and not (cli.dir / "out.jsonl").exists()
    assert "x.jsonl exists" in cli("collect", run, "--out", "x.jsonl", code=2)
    (cli.dir / "more.jsonl").write_text(rows("x"))
    run = run_id(cli("submit", "more.jsonl", "--out", "more.out"))
    fake.batches.clear()
    assert "submitted" in cli("abandon", run)
    assert "collected" in cli("abandon", run, "--lost")
    assert "1 errored" in cli("collect", run)


def test_a_command_with_a_missing_part_stops(cli):
    assert "required: command" in cli(code=2)
    assert "one of the arguments run --all is required" in cli("collect", code=2)


def test_after_abandon_the_message_names_the_command_that_helps(cli, fake):
    fake.on_create = lambda h, b: h.reply(402, api_error("billing_error", "no credit")) or True
    run = run_id(cli("submit", "jobs.jsonl", "--out", "out.jsonl", code=1))
    assert f"claude-batch resume {run}" in cli("submit", "jobs.jsonl", "--out", "b", code=2)
    cli("abandon", run)
    fake.on_create = None
    assert f"claude-batch collect {run}" in cli("submit", "jobs.jsonl", "--out", "b", code=2)
    cli("collect", run)
    cli("submit", "jobs.jsonl", "--out", "b")


def test_collect_all_skips_a_run_that_another_process_holds(cli):
    run = run_id(cli("submit", "jobs.jsonl", "--out", "out.jsonl"))
    with open(cli.home / ".local/state/claude-batch/locks" / run, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert cli("collect", "--all") == ""
    assert "3 succeeded" in cli("collect", "--all")


def test_half_of_a_surrogate_pair_in_an_answer_does_not_stop_the_export(cli, fake):
    fake.answer = lambda r: message("cut \ud83d")
    cli("submit", "jobs.jsonl", "--out", "out.jsonl")
    cli("collect", "--all")
    assert results(cli)[0]["text"] == "cut \ud83d"


@pytest.mark.parametrize("cap, reason", [("", "not an amount"), ("99999999", "too large")])
def test_a_run_cap_without_a_usable_value_stops(cli, fake, cap, reason):
    assert reason in cli("submit", "jobs.jsonl", "--out", "o", "--run-cap", cap, code=2)
    assert fake.headers == []


def test_a_damaged_ledger_is_a_message(cli):
    state = cli.home / ".local/state/claude-batch"
    state.mkdir(parents=True)
    (state / "ledger.db").write_text("x" * 5000)
    assert "ledger: file is not a database" in cli("status", code=2)


def test_collect_all_shows_open_runs_only(cli):
    first = run_id(cli("submit", "jobs.jsonl", "--out", "out.jsonl"))
    text = cli("collect", "--all")
    assert text.startswith(f"run {first}: 3 succeeded. Cost 0.000023 USD. ")
    assert text.endswith("out.jsonl\n")
    assert cli("collect", "--all") == ""


def test_the_period_starts_at_the_configured_time(cli):
    config = cli.home / ".config/claude-batch/config.toml"
    config.write_text('billing_day = 15\nbilling_time = "12:30"\n')
    assert " 12:30 UTC: 0.000000 USD of 200.000000 USD in use" in cli("status")
