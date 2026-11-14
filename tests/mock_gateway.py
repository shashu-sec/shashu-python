"""A stdlib mock of the Shashu gateway, recording every request verbatim.

This is the ONLY endpoint the retrieval-bus tests talk to, because the SDK's
one hop is client -> gateway. There is deliberately no mock *provider* here:
whether the gateway strips ``trustgate_metadata`` before forwarding upstream is
the gateway repo's test, not this one, and mocking a provider would let this
suite make a claim it cannot actually verify.

It records the raw request bytes, not a parsed body, so a test can assert the
zero-cost path byte-for-byte rather than "the parsed shapes look the same".
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

#: Routes the mock answers. Anything else is a 404, so a test that points the
#: SDK somewhere unexpected fails loudly instead of silently passing.
_ROUTES = ("/v1/chat/completions", "/v1/messages")

_CHAT_COMPLETION = {
    "id": "chatcmpl-mock",
    "object": "chat.completion",
    "created": 0,
    "model": "mock-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}

_MESSAGE = {
    "id": "msg_mock",
    "type": "message",
    "role": "assistant",
    "model": "mock-model",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


@dataclass
class RecordedRequest:
    """One request exactly as it arrived."""

    method: str
    path: str
    headers: dict[str, str]
    raw_body: bytes
    #: Every header line as it arrived, duplicates preserved and in order.
    #: ``headers`` is a dict, so two ``Authorization`` lines collapse to one
    #: there — which is precisely the shape a patched ``openai`` client sends.
    #: A test reading only the dict would assert against a header the gateway
    #: never chose.
    raw_headers: list[tuple[str, str]] = field(default_factory=list)

    @property
    def body(self) -> dict:
        """The parsed JSON body. Raises if the body was not JSON — deliberate:
        a test that expected JSON and got something else should fail here."""
        return json.loads(self.raw_body.decode("utf-8"))

    @property
    def trustgate_metadata(self) -> dict | None:
        """``trustgate_metadata`` if the request carried one, else None.

        The negative case asserts this is None, so it must not invent an empty
        dict — that is exactly the silent pass the harness exists to prevent.
        """
        return self.body.get("trustgate_metadata")

    @property
    def rag_context(self) -> dict | None:
        meta = self.trustgate_metadata
        return meta.get("rag_context") if isinstance(meta, dict) else None


@dataclass
class MockGateway:
    """A running mock gateway plus the log of what reached it."""

    url: str
    requests: list[RecordedRequest] = field(default_factory=list)
    #: When set, every routed request is answered with this ``(status, payload)``
    #: instead of the 200 fixture. The refusal tests need a gateway that
    #: refuses; without it they would have to stand up a second mock and the
    #: two would drift.
    respond_with: tuple[int, dict] | None = None
    #: Extra response headers sent with every routed answer. The decision
    #: envelope's third placement is HEADERS, and a mock that could not send
    #: them would let the header-reading tests assert against a carrier the
    #: gateway does emit and this harness never did.
    respond_with_headers: dict[str, str] | None = None
    #: When set, called with each routed request and returns
    #: ``(status, payload, headers)`` for THAT request. ``respond_with`` is one
    #: fixed answer for the whole test, which cannot express an agent's tool
    #: loop: the model call, the call carrying the tool result, and the final
    #: answer are three requests and the gateway answers them differently.
    #: Takes precedence over ``respond_with`` when set; ``None`` leaves every
    #: existing test's behaviour exactly as it was.
    responder: Callable[[RecordedRequest], tuple[int, dict, dict]] | None = None
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, request: RecordedRequest) -> None:
        with self._lock:
            self.requests.append(request)

    def clear(self) -> None:
        with self._lock:
            self.requests.clear()

    @property
    def only(self) -> RecordedRequest:
        """The single request that arrived, asserting there was exactly one."""
        with self._lock:
            assert len(self.requests) == 1, (
                f"expected exactly 1 request, got {len(self.requests)}: "
                f"{[r.path for r in self.requests]}"
            )
            return self.requests[0]

    def shutdown(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _make_handler(gateway: MockGateway) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's name
            raw = self._read_body()
            path = self.path.split("?", 1)[0]
            recorded = RecordedRequest(
                method="POST",
                path=path,
                headers={k.lower(): v for k, v in self.headers.items()},
                raw_body=raw,
                raw_headers=[(k.lower(), v) for k, v in self.headers.items()],
            )
            gateway.record(recorded)
            if path not in _ROUTES:
                self._respond(404, {"error": {"message": f"no route {path}"}})
                return
            if gateway.responder is not None:
                status, payload, headers = gateway.responder(recorded)
                self._respond(status, payload, headers)
                return
            if gateway.respond_with is not None:
                status, payload = gateway.respond_with
                self._respond(status, payload)
                return
            body = _MESSAGE if path == "/v1/messages" else _CHAT_COMPLETION
            self._respond(200, body)

        def _read_body(self) -> bytes:
            """The request body, chunked or not.

            httpx sends a generator body with `transfer-encoding: chunked` and
            no content-length, which is exactly the streaming-upload case the
            joiner must not consume — so the mock has to be able to receive it,
            or that test passes on an empty body and proves nothing.
            """
            if (self.headers.get("transfer-encoding") or "").lower() == "chunked":
                chunks = []
                while True:
                    size = int(self.rfile.readline().split(b";", 1)[0] or b"0", 16)
                    if size == 0:
                        self.rfile.readline()  # trailing CRLF after the last chunk
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()  # CRLF after each chunk
                return b"".join(chunks)
            length = int(self.headers.get("content-length") or 0)
            return self.rfile.read(length) if length else b""

        def _respond(
            self, status: int, payload: dict, extra_headers: dict | None = None
        ) -> None:
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(encoded)))
            for name, value in (
                extra_headers or gateway.respond_with_headers or {}
            ).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *args: object) -> None:
            """Silence the stderr access log; the recorded list is the record."""

    return _Handler


def start_mock_gateway() -> MockGateway:
    """Start the mock on an ephemeral loopback port and return it running."""
    gateway = MockGateway(url="")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(gateway))
    host, port = server.server_address[0], server.server_address[1]
    gateway.url = f"http://{host}:{port}"
    gateway._server = server
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    gateway._thread = thread
    return gateway
