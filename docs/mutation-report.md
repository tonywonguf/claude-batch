# Mutation report

Tool: mutmut 3.8.1, on all files in `src/claude_batch`, with the component tests only. The end-to-end tests are not part of a run. The runs are from 2026-12-21 and 2026-12-27, in the development repository.

| Run | Code | Mutants | Killed | Timeout | Survived | Score |
|---|---|---|---|---|---|---|
| 1 | first version | 1930 | 1653 | 1 | 276 | 85.7 percent |
| 2 | after new tests | 1930 | 1686 | 1 | 243 | 87.4 percent |
| 3 | credit period (2026-12-27) | 1992 | 1743 | 1 | 248 | 87.6 percent |

The gate is 80 percent. A timeout counts as killed.

## Gaps that got a test after run 1

- The search for a lost batch goes past a newer batch of a different run. A search that stops early can send a batch two times.
- The search uses the newest batch id from before the send.
- A lost answer stops the next batch of the run.
- `abandon --lost` counts each batch one time when a run has more than one batch.
- `abandon` looks on the server first.
- The worst case uses the price of a cache write, in the dry run and in the reservation.
- Proxy variables have no effect.
- The send has its own time limit and no second try.
- The temporary file is in the folder of the output file, because `os.link` needs one file system.
- `collect --all` reads open runs only. `collect` without a run, and a call without a command, stop with code 2.

## Survivors of run 2

These groups are from the changed lines of run 1. No product code changed between the two runs.

| Group | Where | Decision |
|---|---|---|
| Letter case of SQL text, column names and row keys | `ledger.py`, `runner.py`, `cli.py` | Equivalent. SQLite and `sqlite3.Row` ignore the letter case |
| Help text and program name | `build_parser` (64) | Text only |
| Text of a message | `_problem`, `_read_message`, `_give_up`, `abandon`, `count`, `results`, `load_config` | Text only. The tests check the `type` of an error |
| Encoding name, and no encoding on a system with UTF-8 | `submit`, `_export`, `read_key` | Equivalent on this system |
| Limits: threads, page size, database wait, length of the run id, default wait, length of the key read | `api.py`, `ledger.py`, `runner.py`, `key.py` | Tuning values |
| `>` and `>=` at the exact second | `_check_clock`, `_find` | One second has no effect |
| `strict=` of `zip` | `submit` | Equivalent. `count` gives one number for each job |
| `mode` of `to_dict` | `results` | Equivalent. A result has no dates |
| Range of job indexes from 0 | `_find` | Equivalent. An earlier batch of the run is known or waits before this search |
| `partition` in place of `rpartition` | `_index` | Equivalent. A run id has no hyphen |
| Mode bits `W_OK & X_OK` | `check_out` | Accepted. The export then stops with an error, and `collect --out` writes to a different folder |
| Cancel of the counts that wait | `count` | Accepted. The count is free, and only the time changes |
| State names in the exit code, order and spaces of `status` | `report_sent`, `print_run` | Accepted. Display only |
| Start values: `server_time`, an empty key, the id when there is no batch | `Api.__init__`, `read_key`, `newest_batch` | Equivalent. The next check refuses each of them, or no batch has that id |

## Run 3, changed lines

Survivors are the letter case of SQL text, a message text, a wait value and the microsecond of the start of a period. One gap got a test: the period label of the ledger must use `billing_time`.
