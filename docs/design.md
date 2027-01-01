# Design

## A crash must not lose a batch or send it two times

The API has no idempotency key for a batch, and a batch has no name. The runner thus uses these steps:

1. One transaction writes the run, its jobs and its reservation. The state is `planned`.
2. The runner reads the id of the newest batch on the server. A second transaction writes this id and the state `sending`. It is on the disk before the request leaves.
3. The runner sends one time. The retries of the SDK are off for this request.
4. If the answer has an id, the state becomes `submitted`.
5. If the server refuses the batch (a 4xx status, but not 408 or 409), the state becomes `not_sent`.
6. For each other end, the batch can exist. The state is `unknown`, or `sending` after a crash.

`resume` and `collect` then look for the batch in the batch list of the server, from the newest one back to the id of step 2. No clock is necessary for this search. Each `custom_id` holds the run id, so a result proves the owner. If the search finds nothing and the server does not know the batch of step 2, the key can belong to a different workspace, and the runner sends nothing. This check is not possible when the workspace had no batch before the send. The API shows the ids only after the end of a batch. Until then the runner waits and sends nothing.

A slow request can arrive late. The runner decides that the server does not have a batch only when two searches, 5 minutes apart, find nothing. The `Date` header of the server measures the 5 minutes.

If the results are gone from the server, no step can end the run. `abandon --lost` collects each batch that has an id and gives its results at once. It closes the rest, and the reservation becomes the cost. Use it only when the results are gone: answers that the server still has are then lost for the run.

## Money

- Amounts are integers of 10^-12 USD. SQLite adds them without a rounding error.
- The worst case is the counted input plus 5 percent and 64 tokens, `max_tokens` of output, the price of the 1 hour cache if the job uses a cache, and the 10 percent surcharge of US inference.
- An open batch holds its reservation in each month. A closed batch counts in the month of its send and in the month of its end. The guard can thus count too much, but not too little.
- The clock of this computer selects the month. If it differs from the server by more than 5 minutes, the runner sends nothing. A smaller difference can put a batch into the wrong month, when a month starts.
- Haiku 5.5 costs 5 times more for a prompt of more than 100,000 tokens. The worst case uses the higher price from about 86,500 counted tokens.
- The runner refuses server tools, `inference_geo`, images and documents, because it cannot give their worst case.

## Two runs at the same time

`BEGIN IMMEDIATE` takes the write lock of SQLite before the guard reads the total. A file lock for each run lets one process work on a run. The system releases this lock when the process stops.

## Not included

- Automatic retries of a job. The results name each job without an answer, and a new job file sends it again.
- A cancel command. The Console has one.
