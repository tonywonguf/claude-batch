"""Read the job file, refuse what the spend guard cannot price, and pack jobs into batches."""

import hashlib
import json
from dataclasses import dataclass

from . import prices
from .errors import RunnerError

# Limits of one batch: https://platform.claude.com/docs/en/build-with-claude/batch-processing
MAX_REQUESTS = 100_000
# The API limit is 256 MB. The lower value leaves room for the text around each request.
MAX_BYTES = 240_000_000

# Fields that the count endpoint also reads. They set the number of input tokens.
COUNTED = (
    "model",
    "messages",
    "system",
    "output_config",
    "thinking",
    "tools",
    "tool_choice",
    "cache_control",
)
# A field that is not in this list can change the price (server tools, inference_geo) or is
# not permitted in a batch (stream, speed, fallbacks), so the runner refuses it.
ALLOWED = {*COUNTED, "max_tokens", "stop_sequences", "metadata"}


@dataclass(frozen=True)
class Job:
    id: str
    params: dict
    size: int  # bytes of the params as JSON

    @property
    def model(self):
        return self.params["model"]

    @property
    def max_tokens(self):
        return self.params["max_tokens"]

    @property
    def cached(self):
        return _has_key(self.params, "cache_control")

    def counted_params(self):
        return {k: self.params[k] for k in COUNTED if k in self.params}


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _has_key(value, key):
    if isinstance(value, dict):
        return key in value or any(_has_key(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_has_key(v, key) for v in value)
    return False


def _has_media(value):
    if isinstance(value, dict):
        return value.get("type") in ("image", "document") or _has_media(list(value.values()))
    return isinstance(value, list) and any(_has_media(v) for v in value)


def _refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def _problem(row):
    """Say what is wrong with one row, or return None."""
    if not isinstance(row, dict) or set(row) != {"id", "params"}:
        return 'the row must be an object with the keys "id" and "params" only'
    if not isinstance(row["id"], str) or not row["id"]:
        return '"id" must be a string that is not empty'
    params = row["params"]
    if not isinstance(params, dict):
        return '"params" must be an object'
    extra = sorted(set(params) - ALLOWED)
    if extra:
        return f"these params are not supported: {', '.join(extra)}"
    if params.get("model") not in prices.known_models():
        return f"no price for model {params.get('model')!r}. Known: {', '.join(prices.known_models())}"
    limit = params.get("max_tokens")
    if type(limit) is not int or limit < 1:
        return '"max_tokens" must be an integer of 1 or more'
    if not isinstance(params.get("messages"), list) or not params["messages"]:
        return '"messages" must be a list that is not empty'
    if _has_media([params["messages"], params.get("system")]):
        return "images and documents are not supported, because a dry run cannot give their cost"
    tools = params.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(t, dict) or t.get("type", "custom") != "custom" for t in tools
    ):
        return "only custom tools are supported, because a server tool has its own price"
    return None


def parse(text: str) -> list[Job]:
    """Change JSONL text to jobs. One bad row refuses the full file."""
    jobs, seen = [], set()
    # split("\n") and not splitlines(): JSON strings can hold U+2028.
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, parse_constant=_refuse_constant)
            dumps(row).encode()  # refuses half of a surrogate pair
            _has_key(row, "")  # a row with too many levels must stop here, not in the run
            problem = _problem(row)
        except ValueError as e:
            raise RunnerError(f"line {number}: not valid JSON: {e}") from None
        except RecursionError:
            raise RunnerError(f"line {number}: too many levels") from None
        if problem is None and row["id"] in seen:
            problem = f"the id {row['id']!r} occurs two times"
        if problem:
            raise RunnerError(f"line {number}: {problem}")
        seen.add(row["id"])
        jobs.append(Job(row["id"], row["params"], len(dumps(row["params"]).encode())))
    if not jobs:
        raise RunnerError("the job file holds no jobs")
    return jobs


def digest(jobs) -> str:
    """Identity of a job set. The ledger uses it to stop a second submit of an open run."""
    h = hashlib.sha256()
    for j in jobs:
        h.update(dumps([j.id, j.params]).encode())
        h.update(b"\n")
    return h.hexdigest()


def pack(jobs) -> list[list[Job]]:
    """Put the jobs, in order, into as few batches as the limits permit."""
    batches, size = [[]], 0
    for job in jobs:
        # 100 bytes: the custom_id (64 at most) and the JSON around it.
        need = job.size + 100
        if need > MAX_BYTES:
            raise RunnerError(f"job {job.id!r} is too large for one batch")
        if len(batches[-1]) == MAX_REQUESTS or size + need > MAX_BYTES:
            batches.append([])
            size = 0
        batches[-1].append(job)
        size += need
    return batches
