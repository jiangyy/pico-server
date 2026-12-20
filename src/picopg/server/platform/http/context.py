"""HTTP exchange wrapper decoupling route handlers from BaseHTTPRequestHandler and God-server attributes."""

from __future__ import annotations

import json
import select
import socket
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from picopg.server.platform.http.errors import ResponseSent

NO_STORE_HEADERS: tuple[tuple[str, str], ...] = (("Cache-Control", "no-store"),)


class ReplicaIdentity(Protocol):
    @property
    def principal_id(self) -> str: ...

    @property
    def replica_id(self) -> str: ...

    @property
    def capabilities(self) -> frozenset[str]: ...


class RawHttpHandler(Protocol):
    command: str
    path: str
    headers: Mapping[str, str]
    client_address: tuple[str, int]
    close_connection: bool
    connection: socket.socket

    def read_json(self) -> object: ...
    def read_body(self, max_bytes: int | None = None) -> bytes: ...
    def send_json(
        self,
        status: int,
        payload: object,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None: ...
    def error(self, status: int, code: str, message: str) -> None: ...
    def authenticated_replica(self) -> ReplicaIdentity | None: ...
    def operator_authorized(self) -> bool: ...
    def cookie_token(self, name: str) -> str | None: ...
    def bearer_token(self) -> str | None: ...


class HttpExchange:
    """Narrow per-request facade hiding the underlying server instance from route modules."""

    def __init__(self, handler: BaseHTTPRequestHandler) -> None:
        self._handler = handler
        split = urlsplit(handler.path)
        self.method: str = handler.command
        self.path: str = split.path
        self.raw_query: str = split.query
        self.query: dict[str, list[str]] = parse_qs(split.query, keep_blank_values=True)

    @property
    def headers(self) -> Mapping[str, str]:
        return self._handler.headers  # type: ignore[return-value]

    @property
    def client_ip(self) -> str:
        address = getattr(self._handler, "client_address", None)
        return str(address[0]) if address else ""

    @property
    def raw_handler(self) -> BaseHTTPRequestHandler:
        return self._handler

    def query_first(self, key: str, default: str | None = None) -> str | None:
        values = self.query.get(key)
        return values[0] if values else default

    def read_json(self) -> object:
        return self._handler.read_json()  # type: ignore[attr-defined]

    def read_bytes(self, max_bytes: int | None = None) -> bytes:
        return self._handler.read_body(max_bytes)  # type: ignore[attr-defined]

    def send_json(
        self,
        status: int,
        payload: object,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._handler.send_json(status, payload, headers)  # type: ignore[attr-defined]

    def send_no_store_json(self, status: int, payload: object) -> None:
        self.send_json(status, payload, NO_STORE_HEADERS)

    def send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        headers: tuple[tuple[str, str], ...] = NO_STORE_HEADERS,
    ) -> None:
        self._handler.send_response(status)
        self._handler.send_header("Content-Type", content_type)
        self._handler.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self._handler.send_header(name, value)
        self._handler.end_headers()
        self._handler.wfile.write(body)

    def error(self, status: int, code: str, message: str) -> None:
        self._handler.error(status, code, message)  # type: ignore[attr-defined]

    def close_without_response(self) -> None:
        self._handler.close_connection = True

    def authenticated_replica(self) -> ReplicaIdentity | None:
        return self._handler.authenticated_replica()  # type: ignore[attr-defined]

    def operator_authorized(self) -> bool:
        return bool(self._handler.operator_authorized())  # type: ignore[attr-defined]

    def cookie_token(self, name: str) -> str | None:
        return self._handler.cookie_token(name)  # type: ignore[attr-defined]

    def bearer_token(self) -> str | None:
        return self._handler.bearer_token()  # type: ignore[attr-defined]

    def is_client_disconnected(self) -> bool:
        """True if the client has closed the TCP socket after sending the request body."""
        connection = self._handler.connection
        try:
            readable, _, _ = select.select([connection], [], [], 0)
            return bool(readable) and connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def open_ndjson_stream(self) -> Callable[[dict[str, object] | None], None]:
        """Start an NDJSON streaming response and return a frame writer."""
        self._handler.send_response(200)
        self._handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self._handler.send_header("Cache-Control", "no-store")
        self._handler.send_header("X-Accel-Buffering", "no")
        self._handler.end_headers()
        self._handler.close_connection = True

        def write_line(frame: dict[str, object] | None) -> None:
            encoded = (
                b""
                if frame is None
                else json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            self._handler.wfile.write(encoded + b"\n")
            self._handler.wfile.flush()

        return write_line

    def finish_stream(self) -> None:
        raise ResponseSent()
