import json

import pytest

from claude_batch import jobs
from claude_batch.errors import RunnerError
from claude_batch.jobs import Job, digest, pack, parse
from conftest import params, rows


def one(**more):
    return json.dumps({"id": "a", "params": params(**more)})


def test_parse_keeps_order_and_params_and_skips_empty_lines():
    got = parse("\n" + rows("b", "a") + "  \n")
    assert [j.id for j in got] == ["b", "a"]
    assert got[0].params == params("b")
    assert (got[0].model, got[0].max_tokens, got[0].cached) == ("claude-haiku-5-5", 100, False)


def test_size_is_the_utf8_size_of_the_params():
    a, b = parse(one(text="e"))[0], parse(one(text="é"))[0]
    assert b.size == a.size + 1
    assert a.size == len(json.dumps(params("e"), separators=(",", ":")))


def test_line_separator_in_a_string_is_not_a_new_line():
    text = json.dumps({"id": "a", "params": params("x\u2028y")}, ensure_ascii=False)
    assert len(parse(text)) == 1


@pytest.mark.parametrize(
    "line, reason",
    [
        ("{", "line 1: not valid JSON"),
        ('{"id": "a", "params": {"x": NaN}}', "NaN is not JSON"),
        ('{"id": "\\ud800", "params": {}}', "not valid JSON"),
        ("[]", 'the keys "id" and "params" only'),
        ('{"id": "a"}', 'the keys "id" and "params" only'),
        ('{"id": 1, "params": {}}', '"id" must be a string'),
        ('{"id": "", "params": {}}', '"id" must be a string'),
        ('{"id": "a", "params": []}', '"params" must be an object'),
        (one(stream=True, inference_geo="us"), "not supported: inference_geo, stream"),
        (one(fallbacks="default"), "not supported: fallbacks"),
        (one(model="claude-x"), "no price for model 'claude-x'. Known: claude-fable-5, "),
        (one(model=["x"]), "no price for model"),
        (one(metadata={"user_id": 0}).replace('": 0}', '": 1e999}'), "line 1: not valid JSON"),
        (one(metadata="@").replace('"@"', "[" * 700 + "]" * 700), "line 1: too many levels"),
        (one(max_tokens=0), '"max_tokens" must be'),
        (one(max_tokens=True), '"max_tokens" must be'),
        (one(max_tokens=1.5), '"max_tokens" must be'),
        (one(messages=[]), '"messages" must be'),
        (one(messages="hi"), '"messages" must be'),
        (one(tools={}), "only custom tools"),
        (one(tools=["x"]), "only custom tools"),
        (one(tools=[{"type": "web_search_20260318", "name": "web_search"}]), "only custom tools"),
        (one(messages=[{"role": "user", "content": [{"type": "image"}]}]), "images and documents"),
        (one(system=[{"type": "document"}]), "images and documents"),
        ("", "the job file holds no jobs"),
    ],
)
def test_parse_refuses(line, reason):
    with pytest.raises(RunnerError) as e:
        parse(line)
    assert reason in str(e.value)


def test_error_names_the_line_of_a_repeated_id():
    with pytest.raises(RunnerError, match="line 3: the id 'a' occurs two times"):
        parse(rows("a") + "\n" + rows("a"))


def test_accepts_one_token_and_custom_tools():
    tools = [{"name": "t", "input_schema": {}}, {"type": "custom", "name": "u"}]
    assert parse(one(max_tokens=1, tools=tools))[0].max_tokens == 1


def test_cached_finds_a_deep_cache_control():
    block = {"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}
    assert parse(one(system=[block]))[0].cached
    assert parse(one(cache_control={"type": "ephemeral"}))[0].cached


def test_counted_params_leave_out_the_fields_that_the_count_endpoint_refuses():
    job = parse(one(system="s", stop_sequences=["x"], metadata={}))[0]
    assert job.counted_params() == {
        "model": "claude-haiku-5-5",
        "messages": params()["messages"],
        "system": "s",
    }


def test_digest_depends_on_id_params_and_order():
    base = digest(parse(rows("a", "b")))
    assert base == digest(parse(rows("a", "b")))
    others = [rows("b", "a"), rows("a"), rows("a", "b", max_tokens=5), rows("a", "c")]
    assert len({base, *(digest(parse(o)) for o in others)}) == 5


def sized(*sizes):
    return [Job(str(i), {}, s) for i, s in enumerate(sizes)]


def ids(batches):
    return [[j.id for j in b] for b in batches]


@pytest.fixture
def limits(monkeypatch):
    def change(requests=100, size=10**6):
        monkeypatch.setattr(jobs, "MAX_REQUESTS", requests)
        monkeypatch.setattr(jobs, "MAX_BYTES", size)

    return change


def test_pack_by_count(limits):
    limits(requests=2)
    assert ids(pack(sized(1, 1, 1, 1, 1))) == [["0", "1"], ["2", "3"], ["4"]]
    assert ids(pack(sized(1, 1))) == [["0", "1"]]


def test_pack_by_bytes_includes_the_envelope(limits):
    # Each job needs its size and 100 bytes.
    limits(size=400)
    assert ids(pack(sized(100, 100, 100, 100))) == [["0", "1"], ["2", "3"]]
    limits(size=399)
    assert ids(pack(sized(100, 100, 100))) == [["0"], ["1"], ["2"]]


def test_pack_refuses_a_job_that_is_too_large(limits):
    limits(size=400)
    assert len(pack(sized(300))) == 1
    with pytest.raises(RunnerError, match="job '0' is too large"):
        pack(sized(301))


def test_limits_stay_inside_the_api_limits():
    assert jobs.MAX_REQUESTS == 100_000
    assert jobs.MAX_BYTES < 256_000_000
