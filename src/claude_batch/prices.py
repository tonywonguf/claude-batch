"""Cost calculation. All money is an integer count of pico-USD (1 USD = 10**12), so no cent is lost.

The prices are in prices.json, with their source and date.
"""

import json
import math
from fractions import Fraction
from importlib.resources import files

from .errors import RunnerError

USD = 10**12
# The count endpoint gives an estimate, so the reservation adds this margin.
COUNT_MARGIN = Fraction(105, 100)
COUNT_EXTRA = 64
NEAR_LONG = Fraction(110, 100)
# A dry run has no count. A token holds one byte or more, so the size of the request in bytes
# is an upper limit. The extra covers text that the API adds, for example for tools.
DRY_RUN_EXTRA = 2000

TABLE = json.loads(files("claude_batch").joinpath("prices.json").read_text())


def usd(pico: int) -> str:
    """Show an amount, rounded up to 6 decimals so that a cost never shows as smaller."""
    micro = math.ceil(Fraction(pico, 10**6))
    return f"{micro // 10**6}.{micro % 10**6:06d}"


def parse_usd(text) -> int:
    """Change a USD amount to pico-USD."""
    try:
        value = Fraction(str(text))
    except (ValueError, ZeroDivisionError):
        raise RunnerError(f"{text!r} is not an amount in USD") from None
    if value < 0:
        raise RunnerError(f"{text!r} is less than 0")
    if value * USD >= 2**63:  # the largest integer of SQLite
        raise RunnerError(f"{text!r} is too large")
    return int(value * USD)


def known_models():
    return sorted(TABLE["models"])


def _rates(model, prompt_tokens):
    """Standard prices of one model for a prompt of this length."""
    row = TABLE["models"][model]
    long = row.get("long_prompt")
    return long if long and prompt_tokens > long["over_tokens"] else row


def _batch_cost(pairs, multiplier=Fraction(1)):
    # A price in USD for 10**6 tokens is price * 10**6 pico-USD for one token.
    total = sum(Fraction(price) * 10**6 * tokens for tokens, price in pairs)
    return math.ceil(total * Fraction(TABLE["batch_multiplier"]) * multiplier)


def counted_limit(count: int) -> int:
    """Upper limit of the input tokens, from the count endpoint."""
    return math.ceil(count * COUNT_MARGIN) + COUNT_EXTRA


def worst_case(model: str, input_limit: int, max_tokens: int, cached: bool) -> int:
    """The largest cost of one job: full input at its highest price, and max_tokens of output."""
    # Near the limit of a long prompt, a small error of the count would change the full price.
    r = _rates(model, math.ceil(input_limit * NEAR_LONG))
    price = r["cache_write_1h"] if cached else r["input"]
    return _batch_cost(
        [(input_limit, price), (max_tokens, r["output"])],
        Fraction(TABLE["us_inference_multiplier"]),
    )


def real_cost(model: str, usage: dict) -> int:
    """The cost of one completed job from its usage fields."""
    fresh = usage["input_tokens"]
    read = usage.get("cache_read_input_tokens") or 0
    written = usage.get("cache_creation_input_tokens") or 0
    hour = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    r = _rates(model, fresh + read + written)
    us = usage.get("inference_geo") == "us"
    return _batch_cost(
        [
            (fresh, r["input"]),
            (read, r["cache_read"]),
            (hour, r["cache_write_1h"]),
            (written - hour, r["cache_write_5m"]),
            (usage["output_tokens"], r["output"]),
        ],
        Fraction(TABLE["us_inference_multiplier"]) if us else Fraction(1),
    )
