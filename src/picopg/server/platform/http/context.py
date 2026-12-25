"""HTTP exchange wrapper decoupling route handlers from BaseHTTPRequestHandler and the server instance."""

from __future__ import annotations

import json
import queue
import select
import socket
import threading
from collections.abc import Callable, Iterable
from email.message import Message
from typing import BinaryIO, Protocol, TypeVar
from urllib.parse import parse_qs, urlsplit

from picopg.replica import InvalidReplicaData
from picopg.replica.strict_json import strict_json_loads
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.sse import pump_sse_stream

T = TypeVar("T")

NO_STORE_HEADERS: tuple[tuple[str, str], ...] = (("Cache-Control", "no-store"),)
MAX_BODY_BYTES = 4 * 1024 * 1024
#: 没人要的请求体最多替对端收这么多；比任何一个接口收的都大。
MAX_DISCARDED_BYTES = 16 * 1024 * 1024


class ReplicaIdentity(Protocol):
    @property
    def principal_id(self) -> str: ...

    @property
    def replica_id(self) -> str: ...


class RawHttpHandler(Protocol):
    """What an exchange needs from the request handler; routes never see it."""

    command: str
    path: str
    headers: Message
    client_address: tuple[str, int]
    close_connection: bool
    connection: socket.socket
    rfile: BinaryIO
    wfile: BinaryIO

    def send_response(self, code: int, message: str | None = None) -> None: ...
    def send_header(self, keyword: str, value: str) -> None: ...
    def end_headers(self) -> None: ...
    def send_json(
        self, status: int, value: object, headers: Iterable[tuple[str, str]] = ()
    ) -> None: ...
    def error(self, status: int, code: str, message: str) -> None: ...
    def authenticated_replica(self) -> ReplicaIdentity | None: ...
    def operator_authorized(self) -> bool: ...
    def cookie_token(self, name: str) -> str | None: ...
    def bearer_token(self) -> str | None: ...


class HttpExchange:
    """Narrow per-request facade: everything a route may do with the request and its response."""

    def __init__(self, handler: RawHttpHandler) -> None:
        self._handler = handler
        split = urlsplit(handler.path)
        self.method: str = handler.command
        self.path: str = split.path
        self.query: dict[str, list[str]] = parse_qs(split.query)
        self._body_taken = False

    # --- 请求 ---

    @property
    def headers(self) -> Message:
        return self._handler.headers

    @property
    def client_address(self) -> str:
        """直连时是对端地址；在本机的 nginx 后面时取它转来的 X-Real-IP（只信来自本机的这个头）。"""
        peer = self._handler.client_address[0]
        forwarded = self.headers.get("X-Real-IP")
        return forwarded.strip() if forwarded and peer in ("127.0.0.1", "::1") else peer

    def query_first(self, key: str, default: str = "") -> str:
        return self.query.get(key, [default])[0]

    def read_bytes(
        self, limit: int = MAX_BODY_BYTES, *, too_large: str = "request.too_large"
    ) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise InvalidReplicaData("content-length is required")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise InvalidReplicaData("content-length is invalid") from error
        if length < 0:
            raise InvalidReplicaData("content-length is invalid")
        if length > limit:
            raise HttpError(413, too_large, "request body is too large")
        self._body_taken = True
        data = self._handler.rfile.read(length)
        if len(data) != length:
            raise InvalidReplicaData("request body ended early")
        return data

    def discard_body(self) -> None:
        """没读请求体就回答了（没登录、太大）：收完再关连接，否则对端还在发就被重置，看不到这个回答。"""
        length = self.headers.get("Content-Length", "")
        if self._body_taken or not (length.isascii() and length.isdigit()):
            return
        self._body_taken = True
        remaining = min(int(length), MAX_DISCARDED_BYTES)
        try:
            while remaining > 0 and (chunk := self._handler.rfile.read(min(remaining, 65536))):
                remaining -= len(chunk)
        except OSError:
            pass

    def read_json(self) -> object:
        if self.headers.get_content_type() != "application/json":
            raise InvalidReplicaData("content-type must be application/json")
        data = self.read_bytes()
        try:
            return strict_json_loads(data.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise InvalidReplicaData("request body is invalid JSON") from error

    # --- 身份 ---

    def authenticated_replica(self) -> ReplicaIdentity | None:
        return self._handler.authenticated_replica()

    def operator_authorized(self) -> bool:
        return self._handler.operator_authorized()

    def cookie_token(self, name: str) -> str | None:
        return self._handler.cookie_token(name)

    def bearer_token(self) -> str | None:
        return self._handler.bearer_token()

    # --- 响应 ---

    def send_json(
        self, status: int, payload: object, headers: Iterable[tuple[str, str]] = ()
    ) -> None:
        self._handler.send_json(status, payload, headers)

    def send_no_store_json(self, status: int, payload: object) -> None:
        self.send_json(status, payload, NO_STORE_HEADERS)

    def send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        headers: Iterable[tuple[str, str]] = NO_STORE_HEADERS,
    ) -> None:
        self._handler.send_response(status)
        self._handler.send_header("Content-Type", content_type)
        self._handler.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self._handler.send_header(name, value)
        self._handler.end_headers()
        self._handler.wfile.write(body)

    def send_empty(self, status: int) -> None:
        self._handler.send_response(status)
        self._handler.end_headers()

    def error(self, status: int, code: str, message: str) -> None:
        self._handler.error(status, code, message)

    def close_without_response(self) -> None:
        self._handler.close_connection = True

    # --- 长连接 ---

    def is_client_disconnected(self) -> bool:
        """请求体已经读完：连接上变得可读而读不到字节，就是客户端关了连接。"""
        connection = self._handler.connection
        try:
            # 不用 select：它不认 1024 以上的描述符，连着的设备一多就会把每个人都当成走了。
            poll = select.poll()
            poll.register(connection, select.POLLIN)
            return bool(poll.poll(0)) and connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def stream_sse(
        self,
        events: queue.Queue[T],
        overflowed: threading.Event,
        *,
        heartbeat_seconds: float,
        render_event: Callable[[T], str | None],
        overflow_warning: str,
    ) -> None:
        """Serve one event stream until the client leaves, it falls behind, or a None event ends it."""
        pump_sse_stream(
            self._handler,
            events,
            overflowed,
            heartbeat_seconds=heartbeat_seconds,
            render_event=render_event,
            overflow_warning=overflow_warning,
        )

    def open_ndjson_stream(self) -> Callable[[dict[str, object] | None], None]:
        """Start an NDJSON streaming response and return a frame writer; a None frame is a heartbeat."""
        self._handler.send_response(200)
        self._handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self._handler.send_header("Cache-Control", "no-store")
        # nginx 默认攒满缓冲区才转发；这个头让它逐行放行。
        self._handler.send_header("X-Accel-Buffering", "no")
        self._handler.end_headers()
        self._handler.close_connection = True

        def write_line(frame: dict[str, object] | None) -> None:
            text = (
                ""
                if frame is None
                else json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
            )
            self._handler.wfile.write(text.encode("utf-8") + b"\n")
            self._handler.wfile.flush()

        return write_line
