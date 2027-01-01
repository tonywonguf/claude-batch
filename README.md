# claude-batch

claude-batch sends a JSONL file of prompts through the Claude Message Batches API, writes a JSONL file of answers, and refuses a run that can pass your money limit.

## Why

A batch costs half of the standard API price, which suits evals and bulk classification. Two things make batches risky to script: the cost is known only after the run, and a crash during submit can leave you unsure whether to send again. This tool handles both.

## How it works

- Before it sends, it counts the input tokens and reserves the worst case cost in a local SQLite ledger. A run cap and a monthly cap apply.
- It writes the intent to disk before the request leaves. After a crash, `resume` searches the server for the batch instead of sending it again.
- It reads the key only from `~/.config/claude-batch/key` (mode 600, no symlink) and ignores `ANTHROPIC_*` variables and proxies.
- Results keep the order of the input file, with the status and cost of each job.

Design notes: [docs/design.md](docs/design.md).

## Quick start

Needs Python 3.13+ and [uv](https://docs.astral.sh/uv/). A dry run needs no key and sends nothing.

```sh
uv sync --locked
uv run claude-batch submit examples/jobs.jsonl --dry-run
```

To send for real, put an API key in `~/.config/claude-batch/key`. Then `submit` with `--out` and `--run-cap` instead of `--dry-run`, which spends money, and `collect` the run id that it prints. Exit code 75 means the batch is not ready.

`scripts/install.sh` installs the command and a systemd timer that collects results.

## Tests

```sh
uv run pytest
```

The tests use a fake API on 127.0.0.1, including a process killed during submit. [docs/mutation-report.md](docs/mutation-report.md) lists the mutation runs and the faults that no test caught.

## Limits

- Server tools, images and documents are refused, because their worst case cost is unknown.
- Prices live in `src/claude_batch/prices.json`. You update them by hand.
- A failed job is not retried.
- The ledger and results hold your prompt and answer text on disk.
