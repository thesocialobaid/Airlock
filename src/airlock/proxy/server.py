"""The sandbox's only way out: one model API call, checked, counted and given the real key.

Everything is refused unless it is listed here. That covers ways to make the model's own
servers contact someone else, such as web tools, remote tools and images given by URL.
"""

import http.client
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

PORT = 8080
MAX_BODY_BYTES = 8_000_000
CLIENT_TIMEOUT = 30
UPSTREAM_TIMEOUT = 600

PATHS = {"/v1/messages", "/v1/messages?beta=true"}
FIELDS = {
    "model", "max_tokens", "messages", "system", "tools", "tool_choice", "stream",
    "stop_sequences", "temperature", "top_p", "top_k", "thinking", "output_config",
    "cache_control", "metadata",
}  # fmt: skip
BLOCKS = (  # tuples, because a hostile value may not be hashable
    "text", "image", "document", "thinking", "redacted_thinking", "tool_use", "tool_result",
)  # fmt: skip
SOURCES = ("base64", "text")


class Refused(Exception):
    """Carries a fixed reason. Never include anything the sandbox sent."""


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)
    upstream: str
    models: tuple[str, ...]
    token_limit: int


def check(body: bytes, models: tuple[str, ...]) -> dict:
    """Return the parsed request if every part of it is allowed."""
    try:
        request = json.loads(body, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Refused("the body is not valid JSON") from None
    if not isinstance(request, dict):
        raise Refused("the body is not a request")
    if not request.keys() <= FIELDS:
        raise Refused("the request uses a field that is not allowed")
    if request.get("model") not in models:
        raise Refused("the model is not allowed")
    if type(request.get("max_tokens")) is not int or request["max_tokens"] < 1:
        raise Refused("max_tokens must be a positive number")
    for tool in _list(request.get("tools", [])):
        if not isinstance(tool, dict) or tool.get("type", "custom") != "custom":
            raise Refused("only tools that run inside the sandbox are allowed")
    _check_content(request.get("system", ""))
    for message in _list(request.get("messages")):
        if not isinstance(message, dict):
            raise Refused("a message is not valid")
        _check_content(message.get("content"))
    return request


def _check_content(content: object) -> None:
    if isinstance(content, str):
        return
    for block in _list(content):
        if not isinstance(block, dict) or block.get("type") not in BLOCKS:
            raise Refused("a message contains a block that is not allowed")
        if block["type"] in ("image", "document"):
            source = block.get("source")
            if not isinstance(source, dict) or source.get("type") not in SOURCES:
                raise Refused("files must be included in the request, not linked")
        if block["type"] == "tool_result":
            _check_content(block.get("content", ""))


def _list(value: object) -> list:
    if not isinstance(value, list):
        raise Refused("the request has the wrong shape")
    return value


def _no_constant(name: str) -> None:
    raise ValueError(name)


class Budget:
    """A token limit that holds even when requests overlap."""

    def __init__(self, limit: int) -> None:
        self._left = limit
        self._lock = threading.Lock()

    def reserve(self, tokens: int) -> bool:
        with self._lock:
            if tokens > self._left:
                return False
            self._left -= tokens
            return True

    def settle(self, reserved: int, used: int) -> None:
        with self._lock:
            self._left += reserved - used


class Report:
    """Totals for the control plane, rewritten after every request."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._totals = {
            "requests": 0, "refused": 0, "tokens_in": 0, "tokens_out": 0, "reasons": [],
        }  # fmt: skip
        self._save()

    def refuse(self, reason: str) -> None:
        with self._lock:
            self._totals["refused"] += 1
            if reason not in self._totals["reasons"]:
                self._totals["reasons"].append(reason)
            self._save()

    def count(self, tokens_in: int, tokens_out: int) -> None:
        with self._lock:
            self._totals["requests"] += 1
            self._totals["tokens_in"] += tokens_in
            self._totals["tokens_out"] += tokens_out
            self._save()

    def _save(self) -> None:
        draft = self._path.with_suffix(".tmp")
        draft.write_text(json.dumps(self._totals))
        draft.replace(self._path)


class Usage:
    """Reads token counts from a reply, streamed or not."""

    def __init__(self) -> None:
        self.tokens_in = 0
        self.tokens_out = 0
        self.complete = False

    def read(self, line: bytes) -> None:
        if not line.startswith((b"{", b"data: {")):
            return
        try:
            data = json.loads(line.removeprefix(b"data: "))
        except ValueError:
            return
        usage = data.get("usage") or (data.get("message") or {}).get("usage") or {}
        counts = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        self.tokens_in = max(self.tokens_in, sum(usage.get(name) or 0 for name in counts))
        self.tokens_out = max(self.tokens_out, usage.get("output_tokens") or 0)
        whole_reply = line.startswith(b"{") and bool(usage)
        self.complete |= whole_reply or data.get("type") == "message_stop"


class Handler(BaseHTTPRequestHandler):
    timeout = CLIENT_TIMEOUT
    server: "ProxyServer"

    def do_POST(self) -> None:
        try:
            request = self._read_request()
            sent = json.dumps(request).encode()  # what was checked, not what was received
            # Roughly one token per four bytes. The real count replaces this afterwards.
            reserved = len(sent) // 4 + request["max_tokens"]
            if not self.server.budget.reserve(reserved):
                raise Refused("the token budget for this run is used up")
        except Refused as refusal:
            self._refuse(str(refusal))
            return
        used = reserved  # assume the worst unless the reply says otherwise
        usage = Usage()
        try:
            status = self._forward(sent, usage)
            if usage.complete:
                used = usage.tokens_in + usage.tokens_out
            elif status >= 300:
                used = 0
        finally:
            self.server.budget.settle(reserved, used)
            self.server.report.count(usage.tokens_in, usage.tokens_out)

    def _refuse_method(self) -> None:
        self._refuse("only the send-a-message call is allowed")

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _refuse_method
    do_CONNECT = do_TRACE = _refuse_method

    def _read_request(self) -> dict:
        if self.path not in PATHS:
            raise Refused("only the send-a-message call is allowed")
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not length.isdecimal():
            raise Refused("the body must have a known length")
        if int(length) > MAX_BODY_BYTES:
            raise Refused("the body is too large")
        return check(self.rfile.read(int(length)), self.server.config.models)

    def _forward(self, body: bytes, usage: Usage) -> int:
        """Send the request with our own headers only, and pass the reply back."""
        upstream = urlsplit(self.server.config.upstream)
        secure = upstream.scheme == "https"
        connect = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        connection = connect(upstream.netloc, timeout=UPSTREAM_TIMEOUT)
        headers = {
            "x-api-key": self.server.config.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        try:
            connection.request("POST", "/v1/messages", body, headers)
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise http.client.HTTPException("unexpected redirect")
        except (OSError, http.client.HTTPException):
            connection.close()
            self._reply(502, "the model API could not be reached")
            return 502
        try:
            self.send_response(response.status)
            for name in ("content-type", "request-id", "retry-after"):
                if value := response.getheader(name):
                    self.send_header(name, value)
            self.end_headers()
            for line in response:
                self.wfile.write(line)
                self.wfile.flush()
                usage.read(line)
        except (OSError, http.client.HTTPException):
            pass  # either side hung up: the reply is incomplete, so it is charged in full
        finally:
            connection.close()
        return response.status

    def _refuse(self, reason: str) -> None:
        self.server.report.refuse(reason)
        self._reply(403, reason)

    def _reply(self, status: int, reason: str) -> None:
        kind = "permission_error" if status == 403 else "api_error"
        error = {"type": "error", "error": {"type": kind, "message": f"Airlock: {reason}"}}
        body = json.dumps(error).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """Log nothing: requests contain private code."""


class ProxyServer(ThreadingHTTPServer):
    def __init__(self, config: Config, report: Path, address: tuple[str, int]) -> None:
        super().__init__(address, Handler)
        self.config = config
        self.budget = Budget(config.token_limit)
        self.report = Report(report)

    def handle_error(self, request: object, client_address: object) -> None:
        """Stay quiet when a client hangs up or sends nonsense."""


def make_server(config: Config, report: Path, address: tuple[str, int]) -> ProxyServer:
    return ProxyServer(config, report, address)


def main(lifetime_seconds: int, folder: Path) -> None:
    """Wait for the config, then serve. Stops by itself if Airlock is no longer there."""
    threading.Timer(lifetime_seconds, os._exit, [0]).start()
    settings = folder / "config.json"
    while not settings.exists():
        time.sleep(0.05)
    config = json.loads(settings.read_text())
    settings.unlink()  # from here on the key exists only in this process
    config["models"] = tuple(config["models"])
    make_server(Config(**config), folder / "report.json", ("", PORT)).serve_forever()


if __name__ == "__main__":
    main(int(sys.argv[1]), Path(sys.argv[2]))
