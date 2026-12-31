"""The real command, as a user drives it, against the fake API."""

import json
import os
import subprocess
import sys

import pytest

from conftest import KEY, rows
from fake_api import api_error, message

CMD = [sys.executable, "-m", "claude_batch.cli"]
# Seconds. A start of the command uses 3 s of CPU, and a busy test computer is slow.
LIMIT = 300


@pytest.fixture
def cli(home, tmp_path):
    (tmp_path / "jobs.jsonl").write_text(rows("a", "b", "c"))
    # Each of these must have no effect. The profile is a login that the runner must not use.
    profile = home / ".config/anthropic"
    (profile / "configs").mkdir(parents=True)
    (profile / "active_config").write_text("default")
    env = os.environ | {
        "HOME": str(home),
        "ANTHROPIC_API_KEY": "sk-ant-api03-WRONG",
        "ANTHROPIC_AUTH_TOKEN": "WRONG",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
        "ANTHROPIC_CUSTOM_HEADERS": "x-wrong: 1",
        "ANTHROPIC_LOG": "debug",
        "HTTP_PROXY": "http://127.0.0.1:9",
    }

    def start(*args):
        return subprocess.Popen(
            [*CMD, *args],
            cwd=tmp_path,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def run(*args, code=0):
        p = start(*args)
        out, err = p.communicate(timeout=LIMIT)
        assert p.returncode == code, (out, err)
        assert KEY not in out + err
        return out + err

    run.start = start
    run.dir = tmp_path
    run.home = home
    return run


def run_id(text):
    return text.split("run ", 1)[1].split()[0]


def results(cli, name="out.jsonl"):
    return [json.loads(line) for line in (cli.dir / name).read_text().splitlines()]


def answers(request):
    """The second job does not succeed."""
    if request["custom_id"].endswith("-1"):
        return {"type": "errored", "error": api_error(text="bad schema")}
    return message(request["params"]["messages"][0]["content"].upper())


def test_three_jobs_one_error_and_results_in_a_different_order(cli, fake):
    fake.answer, fake.auto_end = answers, False
    out = cli("submit", "jobs.jsonl", "--out", "out.jsonl")
    run = run_id(out)
    assert "submitted  msgbatch_1  holds 0.000111 USD" in out
    cli("collect", run, code=75)
    assert not (cli.dir / "out.jsonl").exists()
    cli("collect", "--all")
    fake.batches["msgbatch_1"]["ended"] = True
    text = cli("collect", "--all")
    assert f"run {run}: 1 errored, 2 succeeded. Cost 0.000015 USD." in text
    got = results(cli)
    assert [(g["id"], g["status"], g.get("text")) for g in got] == [
        ("a", "succeeded", "A"),
        ("b", "errored", None),
        ("c", "succeeded", "C"),
    ]
    assert got[1]["error"]["message"] == "bad schema" and got[1]["cost_usd"] == "0.000000"
    assert "0.000015 USD of 200.000000 USD in use" in cli("status")
    assert f"{run}  " in cli("status", run)

    # Only the key of the file was used, for each request.
    for h in fake.headers:
        h = {k.lower(): v for k, v in h.items()}
        # SDK 2.x sends an API key as a bearer token.
        assert h["authorization"] == f"Bearer {KEY}"
        assert "x-api-key" not in h and "x-wrong" not in h
    # The files that hold job text are private, and none of them holds the key.
    state = cli.home / ".local/state/claude-batch"
    for p in [state / "ledger.db", cli.dir / "out.jsonl"]:
        assert p.stat().st_mode & 0o777 == 0o600
        assert KEY.encode() not in p.read_bytes()


@pytest.mark.parametrize("keep", [True, False], ids=["server-has-it", "server-has-nothing"])
def test_crash_in_the_submit_and_resume(cli, fake, keep):
    p = None
    fake.kill_client(lambda: p.pid, keep=keep)
    p = cli.start("submit", "jobs.jsonl", "--out", "out.jsonl")
    out, _ = p.communicate(timeout=LIMIT)
    assert p.returncode == -9
    run = run_id(out)
    fake.on_create = None
    assert "sending" in cli("status", run)
    # The same submit again must not make a second batch.
    assert f"claude-batch resume {run}" in cli("submit", "jobs.jsonl", "--out", "o2", code=2)
    assert fake.creates == 1
    cli("resume", run)
    assert fake.creates == (1 if keep else 2)
    assert len(fake.batches) == 1
    cli("collect", run)
    assert [g["id"] for g in results(cli)] == ["a", "b", "c"]


def test_two_submits_at_the_same_time_cannot_pass_the_cap(cli, fake):
    with open(cli.home / ".config/claude-batch/config.toml", "a") as f:
        f.write("monthly_cap_usd = 0.00025\n")
    started = []
    for i in range(4):
        (cli.dir / f"j{i}").write_text(rows(f"{i}a", f"{i}b", f"{i}c"))
        started.append(cli.start("submit", f"j{i}", "--out", f"o{i}"))
    [p.communicate(timeout=LIMIT) for p in started]
    assert sorted(p.returncode for p in started) == [0, 0, 2, 2]
    assert fake.creates == 2
