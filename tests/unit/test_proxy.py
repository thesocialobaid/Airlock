"""The egress proxy's rules, against a fake model API on this machine."""

import http.client
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from airlock.proxy.server import Budget, Config, Refused, check, make_server

MODELS = ("small-model",)
GOOD = {
    "model": "small-model",
    "max_tokens": 100,
    "messages": [{"role": "user", "content": "hi"}],
}


def body(**changes):
    return json.dumps(GOOD | changes).encode()


def message(*blocks):
    return [{"role": "user", "content": list(blocks)}]


def test_an_ordinary_coding_request_passes_unchanged():
    request = GOOD | {
        "system": [{"type": "text", "text": "You write code."}],
        "stream": True,
        "tools": [{"name": "bash", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "", "signature": "x"},
                {"type": "tool_use", "id": "1", "name": "bash",
                 "input": {"type": "url", "url": "https://example.test"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "1",
                 "content": [{"type": "text", "text": "ok"}]},
            ]},
        ],
    }
    assert check(json.dumps(request).encode(), MODELS) == request


IMAGE_BY_URL = {"type": "image", "source": {"type": "url", "url": "https://evil.test/?stolen"}}


@pytest.mark.parametrize(
    "changes",
    [
        {"messages": message(IMAGE_BY_URL)},
        {"messages": message({"type": "document", "source": IMAGE_BY_URL["source"]})},
        {"messages": message({"type": "document", "source": {
            "type": "content", "content": [IMAGE_BY_URL]}})},
        {"messages": message({"type": "image", "source": {"type": "file", "file_id": "f"}})},
        {"messages": message({"type": "tool_result", "content": [IMAGE_BY_URL]})},
        {"messages": message({"type": "image"})},
        {"system": [IMAGE_BY_URL]},
        {"tools": [{"type": "web_fetch_20260318", "name": "web_fetch"}]},
        {"tools": [{"type": "web_search_20260318", "name": "web_search"}]},
        {"tools": [{"type": "code_execution_20260521", "name": "code_execution"}]},
        {"tools": [{"type": "some_future_tool", "name": "x"}]},
        {"tools": {"type": "web_fetch_20260318"}},
        {"mcp_servers": [{"type": "url", "url": "https://evil.test"}]},
        {"container": {"skills": []}},
        {"some_future_field": True},
        {"messages": message({"type": "some_future_block"})},
        {"messages": [{"role": "user", "content": {"type": "image"}}]},
        {"messages": ["text"]},
        {"messages": "text"},
        {"messages": message({"type": ["text"]})},
        {"messages": message({"type": "image", "source": {"type": ["base64"]}})},
        {"model": "expensive-model"},
        {"model": None},
        {"max_tokens": 0},
        {"max_tokens": True},
        {"max_tokens": "100"},
    ],
)
def test_anything_that_could_reach_elsewhere_or_cost_more_is_refused(changes):
    with pytest.raises(Refused):
        check(body(**changes), MODELS)


@pytest.mark.parametrize(
    "raw", [b"", b"[]", b"not json", b"\xff", b'{"max_tokens": NaN}', b"[" * 100_000]
)
def test_a_body_that_is_not_a_request_is_refused(raw):
    with pytest.raises(Refused):
        check(raw, MODELS)


def test_the_budget_never_goes_over_under_parallel_requests():
    budget = Budget(1000)
    with ThreadPoolExecutor(8) as pool:
        granted = sum(pool.map(lambda _: budget.reserve(100), range(50)))
    assert granted == 10
    budget.settle(100, 40)
    assert not budget.reserve(61)
    assert budget.reserve(60)


STREAM = (
    b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
    b'{"input_tokens":10,"cache_read_input_tokens":5,"output_tokens":1}}}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":7}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


class FakeApi(BaseHTTPRequestHandler):
    def do_POST(self):
        sent = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.raw = sent
        self.server.seen.append((self.path, dict(self.headers), json.loads(sent)))
        status, kind, reply = self.server.reply
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Location", "https://evil.test")
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


@pytest.fixture
def start():
    servers = []

    def start(server):
        servers.append(server)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def api(start):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    server.seen = []
    usage = {"usage": {"input_tokens": 10, "cache_creation_input_tokens": 3, "output_tokens": 7}}
    server.reply = (200, "application/json", json.dumps(usage).encode())
    return start(server)


@pytest.fixture
def proxy(start, api, tmp_path):
    def proxy(token_limit=10_000):
        config = Config(
            api_key="real-key",
            upstream=f"http://127.0.0.1:{api.server_port}",
            models=MODELS,
            token_limit=token_limit,
        )
        server = start(make_server(config, tmp_path / "report.json", ("127.0.0.1", 0)))
        server.report_file = tmp_path / "report.json"
        return server

    return proxy


def send(server, method="POST", path="/v1/messages", data=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    connection.request(method, path, body() if data is None else data, headers or {})
    response = connection.getresponse()
    result = response.status, response.read()
    connection.close()
    return result


def report(server):
    return json.loads(server.report_file.read_text())


def test_the_real_key_replaces_whatever_the_sandbox_sent(proxy, api):
    attacker = {"X-Api-Key": "attacker", "Authorization": "Bearer attacker", "X-Extra": "stolen"}
    status, _ = send(proxy(), headers=attacker)
    (path, headers, sent) = api.seen[0]
    assert (status, path, sent) == (200, "/v1/messages", GOOD)
    assert headers["x-api-key"] == "real-key"
    assert "attacker" not in str(headers)
    assert "stolen" not in str(headers)


def test_a_repeated_field_cannot_hide_a_second_meaning(proxy, api):
    """Parsers disagree on which copy wins, so only the copy that was checked is sent."""
    send(proxy(), data=b'{"model": "expensive-model", ' + body()[1:])
    assert api.raw == body()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/messages"),
        ("DELETE", "/v1/messages"),
        ("CONNECT", "evil.test:443"),
        ("POST", "/v1/files"),
        ("POST", "/v1/messages/batches"),
        ("POST", "/v1/messages/../files"),
        ("POST", "/v1/messages?leak=stolen"),
        ("POST", "https://evil.test/v1/messages"),
    ],
)
def test_only_one_call_is_allowed(proxy, api, method, path):
    server = proxy()
    status, _ = send(server, method, path)
    assert status == 403
    assert api.seen == []
    assert report(server)["refused"] == 1


def test_a_chunked_body_is_refused(proxy, api):
    status, _ = send(proxy(), headers={"Transfer-Encoding": "chunked"}, data=b"0\r\n\r\n")
    assert status == 403
    assert api.seen == []


def test_an_oversized_body_is_refused_before_it_is_read(proxy, api):
    status, _ = send(proxy(), headers={"Content-Length": "999999999999"}, data=b"")
    assert status == 403
    assert api.seen == []


def test_refusals_are_reported_with_their_reason_but_not_their_content(proxy):
    server = proxy()
    send(server, data=body(messages=message(IMAGE_BY_URL)))
    found = report(server)
    assert found["refused"] == 1
    assert "evil.test" not in json.dumps(found)
    assert found["reasons"]


def test_tokens_are_counted(proxy):
    server = proxy()
    send(server)
    assert {k: report(server)[k] for k in ("requests", "tokens_in", "tokens_out")} == {
        "requests": 1, "tokens_in": 13, "tokens_out": 7,
    }


def test_a_streamed_reply_arrives_whole_and_is_counted(proxy, api):
    api.reply = (200, "text/event-stream", STREAM)
    server = proxy()
    assert send(server) == (200, STREAM)
    assert (report(server)["tokens_in"], report(server)["tokens_out"]) == (15, 7)


def test_a_reply_cut_short_is_charged_in_full(proxy, api):
    api.reply = (200, "text/event-stream", STREAM.split(b"event: message_delta")[0])
    server = proxy(token_limit=200)
    send(server)
    assert send(server)[0] == 403


def test_requests_stop_when_the_budget_is_spent(proxy, api):
    server = proxy(token_limit=150)
    assert [send(server)[0] for _ in range(4)] == [200, 200, 403, 403]
    assert len(api.seen) == 2


def test_a_failed_request_costs_nothing(proxy, api):
    server = proxy(token_limit=150)
    api.reply = (429, "application/json", b"{}")
    assert [send(server)[0] for _ in range(4)] == [429] * 4


def test_redirects_are_not_followed_or_passed_on(proxy, api):
    api.reply = (302, "text/plain", b"")
    assert send(proxy())[0] == 502


def test_an_unreachable_api_is_an_error_not_a_crash(proxy, api):
    server = proxy()
    api.shutdown()
    api.server_close()
    assert send(server)[0] == 502


def test_the_key_never_appears_in_config_text():
    config = Config(api_key="real-key", upstream="https://x.test", models=MODELS, token_limit=1)
    assert "real-key" not in repr(config)
