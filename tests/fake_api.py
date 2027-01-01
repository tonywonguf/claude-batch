"""A local fake of the Message Batches API, with the shapes from the API reference (2026-12-21)."""

import json
import os
import signal
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def message(text="yes", stop="end_turn", **usage):
    return {
        "type": "succeeded",
        "message": {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 10} | usage,
        },
    }


def api_error(kind="invalid_request_error", text="bad"):
    return {"type": "error", "error": {"type": kind, "message": text}, "request_id": None}


class FakeApi:
    """Set `answer` to choose the result of a job, and `on_create` to cause a fault."""

    def __init__(self):
        self.batches = {}  # id -> {"requests", "ended", "created"}
        self.headers = []
        self.creates = 0
        self.counts = 0
        self.count_faults = []  # status codes of the next counts
        self.tokens = 100
        self.answer = lambda request: message()
        self.on_create = None  # function(handler) -> True when it handled the answer
        self.auto_end = True
        self.cut_results = False
        self.clock_offset = 0
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def date_time_string(self, timestamp=None):
                return formatdate(time.time() + fake.clock_offset, usegmt=True)

            def log_message(self, *args):
                pass

            def reply(self, status, body, kind="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                self.send_header("request-id", "req_test")
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.headers.append(dict(self.headers))
                if self.path == "/v1/messages/count_tokens":
                    with fake.lock:
                        fake.counts += 1
                        fault = fake.count_faults.pop() if fake.count_faults else None
                    if fault:
                        return self.reply(fault, api_error())
                    return self.reply(200, {"input_tokens": fake.tokens})
                if self.path == "/v1/messages/batches":
                    fake.creates += 1
                    if fake.on_create and fake.on_create(self, body):
                        return None
                    return self.reply(200, fake.view(fake.add(body["requests"])))
                return self.reply(404, api_error("not_found_error"))

            def do_GET(self):
                fake.headers.append(dict(self.headers))
                parts = self.path.split("?")[0].strip("/").split("/")
                if parts == ["v1", "messages", "batches"]:
                    data = [fake.view(i) for i in reversed(fake.batches)]
                    return self.reply(
                        200, {"data": data, "has_more": False, "first_id": None, "last_id": None}
                    )
                if len(parts) == 4 and parts[3] in fake.batches:
                    return self.reply(200, fake.view(parts[3]))
                if len(parts) == 5 and parts[4] == "results":
                    # The reverse order shows that the client uses custom_id.
                    rows = [
                        {"custom_id": r["custom_id"], "result": fake.answer(r)}
                        for r in reversed(fake.batches[parts[3]]["requests"])
                    ]
                    if fake.cut_results:
                        rows.pop()
                    lines = "".join(json.dumps(r) + "\n" for r in rows)
                    return self.reply(200, lines.encode(), "application/x-jsonl")
                return self.reply(404, api_error("not_found_error"))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def add(self, requests, ended=None, age=0):
        batch_id = f"msgbatch_{len(self.batches) + 1}"
        self.batches[batch_id] = {
            "requests": requests,
            "ended": self.auto_end if ended is None else ended,
            "created": datetime.now(UTC) - timedelta(seconds=age),
        }
        return batch_id

    def view(self, batch_id):
        b = self.batches[batch_id]
        n = len(b["requests"])
        created = b["created"]
        stamp = created.isoformat()
        counts = dict.fromkeys(("processing", "succeeded", "errored", "canceled", "expired"), 0)
        counts["succeeded" if b["ended"] else "processing"] = n
        return {
            "id": batch_id,
            "type": "message_batch",
            "processing_status": "ended" if b["ended"] else "in_progress",
            "request_counts": counts,
            "created_at": stamp,
            "expires_at": (created + timedelta(hours=24)).isoformat(),
            "ended_at": stamp if b["ended"] else None,
            "archived_at": None,
            "cancel_initiated_at": None,
            "results_url": f"{self.url}/v1/messages/batches/{batch_id}/results"
            if b["ended"]
            else None,
        }

    def kill_client(self, get_pid, keep):
        """Kill the client while it waits for the answer. `keep`: the server has the batch."""

        def fault(handler, body):
            if keep:
                self.add(body["requests"])
            os.kill(get_pid(), signal.SIGKILL)
            handler.close_connection = True
            return True

        self.on_create = fault

    def close(self):
        self.server.shutdown()
        self.server.server_close()
