import re

import pytest

from claude_batch import prices
from claude_batch.errors import RunnerError
from claude_batch.prices import parse_usd, real_cost, usd, worst_case

M = 10**6


def usage(i=0, o=0, **more):
    return {"input_tokens": i, "output_tokens": o} | more


def test_table_names_its_source_and_date():
    assert prices.TABLE["source"].startswith("https://platform.claude.com/")
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", prices.TABLE["date"])


@pytest.mark.parametrize(
    "model, i, o",
    [
        # The published batch prices, in USD for one million tokens.
        ("claude-fable-5-2", "4", "20"),
        ("claude-opus-5-6", "2", "10"),
        ("claude-sonnet-5-6", "1", "5"),
        ("claude-sonnet-4-6", "1.5", "7.5"),
        ("claude-haiku-4-5", "0.5", "2.5"),
        ("claude-haiku-5-5", "0.25", "1.25"),  # more than 100,000 tokens
    ],
)
def test_batch_price_of_one_million_tokens(model, i, o):
    assert real_cost(model, usage(i=M)) == parse_usd(i)
    assert real_cost(model, usage(i=M, o=M)) == parse_usd(i) + parse_usd(o)


def test_haiku_price_changes_after_100000_prompt_tokens():
    assert real_cost("claude-haiku-5-5", usage(100_000, 1000)) == parse_usd("0.00525")
    assert real_cost("claude-haiku-5-5", usage(100_001, 0)) == 100_001 * 250_000


def test_cache_tokens_count_for_the_prompt_length_and_have_their_own_price():
    u = usage(
        1000,
        cache_read_input_tokens=2000,
        cache_creation_input_tokens=5000,
        cache_creation={"ephemeral_1h_input_tokens": 4000, "ephemeral_5m_input_tokens": 1000},
    )
    # Opus 5.6 batch prices: input 2, read 0.10, 1 hour write 4, 5 minute write 2.50.
    assert real_cost("claude-opus-5-6", u) == parse_usd("0.0207")
    long = usage(1, cache_read_input_tokens=60_000, cache_creation_input_tokens=40_000)
    assert real_cost("claude-haiku-5-5", long) == 250_000 + 60_000 * 25_000 + 40_000 * 312_500


def test_us_inference_costs_ten_percent_more():
    assert real_cost("claude-opus-5-6", usage(M, inference_geo="us")) == parse_usd("2.2")
    assert real_cost("claude-opus-5-6", usage(M, inference_geo="global")) == parse_usd("2")


def test_none_in_usage_is_zero():
    u = usage(M, cache_read_input_tokens=None, cache_creation_input_tokens=None, cache_creation=None)
    assert real_cost("claude-opus-5-6", u) == parse_usd("2")


def test_worst_case_is_full_input_and_max_tokens_at_the_us_price():
    assert worst_case("claude-opus-5-6", M, M, cached=False) == parse_usd("13.2")
    # A cached job can write its full prompt at the price of the 1 hour cache.
    assert worst_case("claude-opus-5-6", M, M, cached=True) == parse_usd("15.4")


def test_worst_case_is_never_less_than_the_real_cost():
    for model in prices.known_models():
        for n in (1, 99_999, 100_001):
            w = worst_case(model, prices.counted_limit(n), 500, cached=False)
            assert w > real_cost(model, usage(n, 500, inference_geo="us"))


def test_worst_case_near_a_long_prompt_uses_the_higher_price():
    low, high = (worst_case("claude-haiku-5-5", n, 0, cached=False) for n in (90_909, 90_910))
    assert low == 90_909 * 55_000
    assert high == 90_910 * 275_000


def test_count_margin():
    assert prices.counted_limit(0) == 64
    assert prices.counted_limit(1000) == 1114
    assert prices.counted_limit(1001) == 1116  # rounded up


def test_usd_text():
    assert usd(0) == "0.000000"
    assert usd(1) == "0.000001"
    assert usd(12_345_678 * 10**6) == "12.345678"
    assert parse_usd("0.5") == 5 * 10**11
    assert parse_usd(2.25) == 225 * 10**10
    assert parse_usd("0") == 0


@pytest.mark.parametrize("text", ["-1", "abc", "nan", "inf", "1/0", ""])
def test_parse_usd_refuses(text):
    with pytest.raises(RunnerError, match="USD|less than 0"):
        parse_usd(text)
