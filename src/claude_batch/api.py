"""The only module that talks to the Claude API."""

from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import anthropic
import httpx2

from .errors import RunnerError

API_URL = "https://api.anthropic.com"
# An upload of a large batch is slow. After this time the runner looks for the batch instead.
CREATE_TIMEOUT = 600
# A file with many jobs can pass the rate limit of the count endpoint.
COUNT_RETRIES = 5


class NotAccepted(RunnerError):
    """The server refused the batch, so it does not exist and costs nothing."""


class Unclear(RunnerError):
    """The answer did not arrive. The batch can exist or not."""


def check_url(url: str) -> str:
    """Permit the real API, or a test server on this computer. The key goes nowhere else."""
    parts = urlsplit(url)
    if url != API_URL and not (parts.scheme == "http" and parts.hostname == "127.0.0.1"):
        raise RunnerError(f"api_url must be {API_URL} or a http://127.0.0.1 address")
    return url


def _text(error) -> str:
    if isinstance(error, anthropic.APIStatusError):
        return f"HTTP {error.status_code}: {error.message} (request {error.request_id})"
    return f"{type(error).__name__}: {error}"


class Api:
    def __init__(self, key: str, url: str = API_URL):
        self.server_time = None
        # api_key stops the search for a login profile. trust_env=False ignores proxies and
        # netrc. The SDK tries a read again two times at most.
        self.client = anthropic.Anthropic(
            api_key=key,
            base_url=check_url(url),
            max_retries=2,
            http_client=anthropic.DefaultHttpxClient(
                trust_env=False, event_hooks={"response": [self._read_clock]}
            ),
        )

    def _read_clock(self, response):
        """Keep the time of the server. The clock of this computer can be wrong."""
        try:
            self.server_time = parsedate_to_datetime(response.headers["date"]).timestamp()
        except (KeyError, ValueError):
            self.server_time = None

    def count(self, params_list) -> list[int]:
        """Count the input tokens of each job. The endpoint is free."""
        client = self.client.with_options(max_retries=COUNT_RETRIES)
        counts = []

        def one(params):
            return client.messages.count_tokens(**params).input_tokens

        with ThreadPoolExecutor(8) as pool:
            futures = [pool.submit(one, p) for p in params_list]
            try:
                for f in futures:
                    counts.append(f.result())
            except anthropic.AnthropicError as e:
                where = f"job {len(counts) + 1} of {len(futures)}"
                raise RunnerError(f"the token count did not succeed for {where}: {_text(e)}") from None
            finally:
                pool.shutdown(cancel_futures=True)
        return counts

    def create(self, requests) -> str:
        """Send one batch one time. A second try could make a second batch, so retries are off."""
        client = self.client.with_options(max_retries=0, timeout=CREATE_TIMEOUT)
        try:
            return client.messages.batches.create(requests=requests).id
        except anthropic.APIStatusError as e:
            if 400 <= e.status_code < 500 and e.status_code not in (408, 409):
                raise NotAccepted(_text(e)) from None
            raise Unclear(_text(e)) from None
        except anthropic.AnthropicError as e:
            raise Unclear(_text(e)) from None

    def retrieve(self, batch_id):
        return self._read(lambda: self.client.messages.batches.retrieve(batch_id))

    def results(self, batch_id):
        """Yield (custom_id, result as a dict), in the order of the server."""
        try:
            for item in self.client.messages.batches.results(batch_id):
                yield item.custom_id, item.result.to_dict(mode="json")
        except (anthropic.AnthropicError, httpx2.HTTPError, ValueError) as e:
            # The SDK does not wrap an error in the middle of the stream.
            raise RunnerError(f"no results for {batch_id}: {_text(e)}") from None

    def newest_batch(self) -> str:
        """The id of the newest batch of the workspace, or an empty text."""
        page = self._read(lambda: self.client.messages.batches.list(limit=1))
        return page.data[0].id if page.data else ""

    def batches_after(self, batch_id: str) -> list:
        """The batches that are newer than `batch_id`, newest first."""

        def read():
            found = []
            for batch in self.client.messages.batches.list(limit=100):
                if batch.id == batch_id:
                    return found
                found.append(batch)
            return found

        return self._read(read)

    def check_workspace(self, batch_id: str):
        """A key sees the batches of one workspace only. Stop if it does not see this batch."""
        try:
            self.client.messages.batches.retrieve(batch_id)
        except anthropic.AnthropicError as e:
            if getattr(e, "status_code", None) != 404:
                raise RunnerError(_text(e)) from None
            raise RunnerError(
                f"batch {batch_id} is not in the list of the server. The key belongs to a "
                "different workspace, or the batch was deleted (then use: abandon --lost)"
            ) from None

    @staticmethod
    def _read(call):
        try:
            return call()
        except anthropic.AnthropicError as e:
            raise RunnerError(_text(e)) from None
