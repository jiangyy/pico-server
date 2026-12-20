"""Low-level stdlib ThreadingHTTPServer + JSON/Cookie request handler executing injected Router tables."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from picopg.replica import AppendResult, Position, ReplicaLogStore, ReplicatedRecord
from picopg.server.api.replica import ReplicaBroadcaster, Subscriber, build_replica_router
from picopg.server.api.session import OPERATOR_SESSION_COOKIE, SESSION_COOKIE
from picopg.server.domains.auth.model import (
    AuthenticatedReplica,
    Authenticator,
    LogAuthorization,
    PrincipalLogAuthorization,
    PrincipalLogRule,
    PrincipalSession,
    StaticAuthenticator,
    StaticReplicaDirectory,
)
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.router import Router
from picopg.server.platform.validation import same_secret

logger = logging.getLogger("picopg.server")

LogAccess = str
LogBinding = tuple[str, LogAccess]


class ReplicaHttpServer(ThreadingHTTPServer):
    daemon_threads = True

    @staticmethod
    def _compile_bindings(bindings: Iterable[LogBinding] | None) -> Mapping[str, LogAccess]:
        if bindings is None:
            return {}
        compiled: dict[str, LogAccess] = {}
        for log_id, access in bindings:
            if not isinstance(log_id, str) or not log_id:
                raise ValueError("binding logId must be a non-empty string")
            if access not in ("read", "append"):
                raise ValueError(
                    f"binding access for {log_id!r} must be 'read' or 'append', got {access!r}"
                )
            if log_id in compiled:
                raise ValueError(f"duplicate binding for {log_id!r}")
            compiled[log_id] = access
        return compiled

    def __init__(
        self,
        address: tuple[str, int],
        store: ReplicaLogStore,
        token: str,
        bindings: Iterable[LogBinding] | None = None,
        handler_class: type[BaseHTTPRequestHandler] | None = None,
        principal_sessions: Iterable[PrincipalSession] = (),
        principal_log_rules: Iterable[PrincipalLogRule] = (),
        authenticator: Authenticator | None = None,
        log_authorization: LogAuthorization | None = None,
        operator_authenticator: Callable[[str], bool] | None = None,
    ) -> None:
        if not token:
            raise ValueError("replica token must be non-empty")
        self.store = store
        self.replica_token = token
        self.bindings: Mapping[str, LogAccess] = self._compile_bindings(bindings)
        sessions = tuple(principal_sessions)
        if sessions and (authenticator is not None or log_authorization is not None):
            raise ValueError("principal_sessions cannot be combined with explicit authentication")
        self.authenticator = authenticator or (StaticAuthenticator(sessions) if sessions else None)
        directory = StaticReplicaDirectory(sessions)
        self.log_authorization = log_authorization or (
            PrincipalLogAuthorization(sessions, directory, rules=principal_log_rules)
            if sessions
            else None
        )
        self.operator_authenticator = operator_authenticator
        self._broadcaster = ReplicaBroadcaster()
        self.replica_router = build_replica_router(
            store=self.store,
            bindings=self.bindings,
            authenticator=self.authenticator,
            log_authorization=self.log_authorization,
            broadcaster=self._broadcaster,
            append_and_broadcast=self.append_and_broadcast,
        )
        self.routers: tuple[Router, ...] = (self.replica_router,)
        super().__init__(address, handler_class or ReplicaRequestHandler)

    @property
    def _subscribers(self) -> list[Subscriber]:
        return self._broadcaster.subscribers

    def broadcast(self, log_id: str, head: Position | None) -> None:
        self._broadcaster.broadcast(log_id, head)

    def append_and_broadcast(
        self,
        log_id: str,
        expected_head: Position | None,
        records: tuple[ReplicatedRecord, ...],
    ) -> AppendResult:
        result = self.store.append(log_id, expected_head, records)
        if result.kind == "accepted":
            self.broadcast(log_id, result.head)
        return result


class ReplicaRequestHandler(BaseHTTPRequestHandler):
    server: ReplicaHttpServer
    # 一次读写最多等这么久：慢慢发请求头、发到一半不动的连接不会一直占着线程。SSE 每 15 秒写一次心跳，不受影响。
    timeout = 60

    def handle_one_request(self) -> None:
        # 同一条连接上的下一个请求从头开始：没有写过响应。
        self.responded = False
        super().handle_one_request()

    def do_GET(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def do_DELETE(self) -> None:
        self._dispatch()

    def send_response(self, code: int, message: str | None = None) -> None:
        self.responded = True
        super().send_response(code, message)

    def _dispatch(self) -> None:
        """HTTP 的错误契约在这里，各路由表不再各写一份：坏输入（ValueError，含 InvalidReplicaData）是 400；其余意外记下来回 500。"""
        try:
            exchange = HttpExchange(self)
            if not any(router.dispatch(exchange) for router in self.server.routers):
                self.error(404, "route.not_found", "route not found")
        except ValueError as error:
            self.error(400, "request.invalid", str(error))
        except Exception:
            logger.exception("request failed")
            self.error(500, "server.failure", "server failure")

    def authenticated_replica(self) -> AuthenticatedReplica | None:
        if self.server.authenticator is None:
            return None
        token = self.bearer_token() or self.cookie_token(SESSION_COOKIE)
        if token is None:
            return None
        return self.server.authenticator.authenticate(token)

    def operator_authorized(self) -> bool:
        expected = f"Bearer {self.server.replica_token}"
        actual = self.headers.get("Authorization", "")
        if same_secret(actual, expected):
            return True
        token = self.cookie_token(OPERATOR_SESSION_COOKIE)
        return (
            token is not None
            and self.server.operator_authenticator is not None
            and self.server.operator_authenticator(token)
        )

    def bearer_token(self) -> str | None:
        actual = self.headers.get("Authorization", "")
        return actual[7:] if actual.startswith("Bearer ") and len(actual) > 7 else None

    def cookie_token(self, name: str) -> str | None:
        source = self.headers.get("Cookie")
        if source is None:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(source)
        except CookieError:
            return None
        value = cookies.get(name)
        return None if value is None or not value.value else value.value

    def send_json(
        self,
        status: int,
        value: object,
        headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        body = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, header_value in headers:
            self.send_header(name, header_value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, status: int, code: str, message: str) -> None:
        # 响应已经开始（流式接口发到一半）时不能再写第二个状态行：只关连接，客户端按断流处理。
        if getattr(self, "responded", False):
            logger.warning("%s after the response started; closing the connection", code)
            self.close_connection = True
            return
        self.send_json(status, {"error": {"code": code, "message": message}})

    def log_message(self, format: str, *args: object) -> None:
        logger.info("%s - %s", self.address_string(), format % args)
