import json
import os

import pytest

from fake_api import FakeApi

KEY = "sk-ant-api03-FAKE-test-key"


@pytest.fixture
def fake():
    api = FakeApi()
    yield api
    api.close()


@pytest.fixture
def home(tmp_path, fake):
    """A scratch home folder with a fake key and a configuration for the fake API."""
    config = tmp_path / "home/.config/claude-batch"
    config.mkdir(parents=True)
    (config / "key").write_text(KEY + "\n")
    os.chmod(config / "key", 0o600)
    (config / "config.toml").write_text(f'api_url = "{fake.url}"\nrecover_grace_seconds = 0\n')
    return tmp_path / "home"


def params(text="hi", **more):
    base = {
        "model": "claude-haiku-5-5",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": text}],
    }
    return base | more


def rows(*ids, **more):
    return "".join(json.dumps({"id": i, "params": params(i, **more)}) + "\n" for i in ids)
