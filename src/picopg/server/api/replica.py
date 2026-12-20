"""Replica synchronization protocol routes: health, handshake, identity, SSE change stream, and log access."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping

from picopg.replica import (
    AppendResult,
    InvalidReplicaData,
    MissingDependency,
    Position,
    ReplicaLogError,
    ReplicaLogStore,
    ReplicatedRecord,
    UnknownPosition,
)
from picopg.server.domains.auth.model import (
    AuthenticatedReplica,
    Authenticator,
    LogAuthorization,
    permits_log,
)
from picopg.server.domains.telemetry.analysis import validate_evidence_size
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.router import Router
from picopg.server.platform.http.sse import BoundedEventQueue

MAX_PAGE_RECORDS = 128
PROTOCOL_VERSION = 1
HANDSHAKE_CAPABILITIES = ("replicate",)
SUBSCRIBER_QUEUE = 64
HEARTBEAT_SECONDS = 15


class Subscriber(BoundedEventQueue[str]):
    """One SSE connection and the Logs it observes; after a reconnect it realigns from each Log's head."""

    def __init__(self, observes: Callable[[str], bool], size: int = SUBSCRIBER_QUEUE) -> None:
        super().__init__(maxsize=size)
        self.observes = observes


class ReplicaBroadcaster:
    """Manages active Replica Log SSE subscribers and broadcasts head advances."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.subscribers: list[Subscriber] = []

    def register(self, subscriber: Subscriber) -> None:
        with self.lock:
            self.subscribers.append(subscriber)

    def unregister(self, subscriber: Subscriber) -> None:
        with self.lock:
            if subscriber in self.subscribers:
                self.subscribers.remove(subscriber)

    def broadcast(self, log_id: str, head: Position | None) -> None:
        event = json.dumps(
            {"logId": log_id, "head": None if head is None else head.to_value()},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        with self.lock:
            current = list(self.subscribers)
        for subscriber in current:
            if subscriber.observes(log_id):
                subscriber.offer(event)


def build_replica_router(
    *,
    store: ReplicaLogStore,
    bindings: Mapping[str, str],
    authenticator: Authenticator | None,
    log_authorization: LogAuthorization | None,
    broadcaster: ReplicaBroadcaster,
    append_and_broadcast: Callable[
        [str, Position | None, tuple[ReplicatedRecord, ...]], AppendResult
    ],
) -> Router:
    router = Router(
        error_map={
            ValueError: (400, "request.invalid"),
            InvalidReplicaData: (400, "request.invalid"),
            MissingDependency: (400, "request.invalid"),
            UnknownPosition: (400, "request.invalid"),
            ReplicaLogError: (400, "replica.invalid"),
        }
    )

    def require_replica_auth(req: HttpExchange) -> AuthenticatedReplica | None:
        """配了账号的 Server 只认会话；没配的只有一个 operator token，这时没有身份。"""
        identity = req.authenticated_replica()
        if identity is None and (authenticator is not None or not req.operator_authorized()):
            raise HttpError(401, "auth.required", "valid bearer token required")
        return identity  # type: ignore[return-value]

    def authorize(req: HttpExchange, log_id: str, action: str) -> None:
        identity = require_replica_auth(req)
        if identity is not None and log_authorization is not None:
            access = log_authorization.access(identity, log_id)
        else:
            access = bindings.get(log_id)
        if access is None:
            raise HttpError(403, "log.not_exposed", f"Log {log_id} is not exposed")
        if not permits_log(access, action, req.method):
            raise HttpError(
                403, "capability.denied", f"Log {log_id} does not permit this operation"
            )

    def healthz(req: HttpExchange, _params: Mapping[str, str]) -> None:
        req.send_json(200, {"status": "ok"})

    def handshake(req: HttpExchange, _params: Mapping[str, str]) -> None:
        req.send_json(
            200,
            {
                "protocol": PROTOCOL_VERSION,
                "server": "picopg-server",
                "capabilities": list(HANDSHAKE_CAPABILITIES),
            },
        )

    def identity(req: HttpExchange, _params: Mapping[str, str]) -> None:
        found = req.authenticated_replica()
        if found is None:
            raise HttpError(401, "auth.required", "valid bearer token required")
        req.send_json(
            200, {"principalId": found.principal_id, "replicaId": found.replica_id}
        )

    def stream_events(req: HttpExchange, _params: Mapping[str, str]) -> None:
        found = require_replica_auth(req)
        if found is not None and log_authorization is not None:

            def observes(log_id: str) -> bool:
                return log_authorization.access(found, log_id) is not None

            has_access = log_authorization.has_access(found)
        else:
            readable_logs = frozenset(
                log_id for log_id, access in bindings.items() if access == "read"
            )
            observes = readable_logs.__contains__
            has_access = bool(readable_logs)
        if not has_access:
            raise HttpError(403, "log.not_exposed", "no readable Logs available")
        subscriber = Subscriber(observes)
        broadcaster.register(subscriber)
        try:
            req.stream_sse(
                subscriber.events,
                subscriber.overflowed,
                heartbeat_seconds=HEARTBEAT_SECONDS,
                render_event=lambda event: event,
                overflow_warning="event stream fell behind; closing it so the client resynchronizes",
            )
        finally:
            broadcaster.unregister(subscriber)

    def log_head(req: HttpExchange, params: Mapping[str, str]) -> None:
        log_id = params["log_id"]
        authorize(req, log_id, "head")
        head = store.head(log_id)
        req.send_json(200, {"head": None if head is None else head.to_value()})

    def log_has(req: HttpExchange, params: Mapping[str, str]) -> None:
        log_id, record_id = params["log_id"], params["record_id"]
        authorize(req, log_id, "has")
        status = 204 if store.has(Position(log_id, record_id)) else 404
        req.send_empty(status)

    def read_records(req: HttpExchange, params: Mapping[str, str]) -> None:
        log_id = params["log_id"]
        authorize(req, log_id, "records")
        query = req.query
        if set(query) - {"after", "limit"}:
            raise InvalidReplicaData("unknown query parameter")
        after_values = query.get("after", [])
        limit_values = query.get("limit", ["100"])
        if len(after_values) > 1 or len(limit_values) != 1:
            raise InvalidReplicaData("query parameter is repeated")
        try:
            limit = int(limit_values[0])
        except ValueError as error:
            raise InvalidReplicaData("limit must be an integer") from error
        if not 1 <= limit <= MAX_PAGE_RECORDS:
            raise InvalidReplicaData(f"limit must be between 1 and {MAX_PAGE_RECORDS}")
        after = None if not after_values else Position(log_id, after_values[0])
        req.send_json(200, store.read(log_id, after, limit).to_value())

    def append_records(req: HttpExchange, params: Mapping[str, str]) -> None:
        log_id = params["log_id"]
        authorize(req, log_id, "records")
        value = req.read_json()
        if not isinstance(value, dict) or set(value) != {"expectedHead", "records"}:
            raise InvalidReplicaData("append body shape is invalid")
        expected_value = value["expectedHead"]
        expected = (
            None
            if expected_value is None
            else Position.from_value(expected_value, log_id=log_id)
        )
        records_value = value["records"]
        if not isinstance(records_value, list):
            raise InvalidReplicaData("records must be an array")
        if len(records_value) > MAX_PAGE_RECORDS:
            raise InvalidReplicaData("too many records")
        records = tuple(
            ReplicatedRecord.from_value(record, log_id=log_id) for record in records_value
        )
        validate_evidence_size(log_id, records)
        result = append_and_broadcast(log_id, expected, records)
        req.send_json(409 if result.kind == "changed" else 200, result.to_value())

    router.get("/healthz", healthz)
    router.head("/healthz", healthz)
    router.get("/api/v1/replica/handshake", handshake)
    router.get("/api/v1/replica/identity", identity)
    router.get("/api/v1/replica/events", stream_events)
    router.get("/api/v1/replica/logs/{log_id}/head", log_head)
    router.get("/api/v1/replica/logs/{log_id}/records", read_records)
    router.post("/api/v1/replica/logs/{log_id}/records", append_records)
    router.head("/api/v1/replica/logs/{log_id}/records/{record_id}", log_has)
    return router
