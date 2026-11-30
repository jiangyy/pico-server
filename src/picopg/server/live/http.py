"""Live-lesson routes: the teacher opens and ends a lesson; both sides hold an event stream and post messages."""

from __future__ import annotations

import queue
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote

from picopg.server.common.validation import require_non_blank_text
from picopg.server.live.broker import MessageTooLarge, Seat
from picopg.server.live.runs import LessonError, LessonRun
from picopg.server.live.service import LessonNotFound, LiveService
from picopg.server.replication import logger

if TYPE_CHECKING:
    from picopg.server.app import PicoRequestHandler
    from picopg.server.auth.model import AuthenticatedReplica

_TEACHER = ["", "api", "v1", "teacher", "lessons"]
_LIVE = ["", "api", "v1", "live"]
#: 这么久没有消息就写一行注释：断掉的连接在写的时候才发现。
HEARTBEAT_SECONDS: float = 15


def dispatch_live(handler: PicoRequestHandler, path: str) -> bool:
    parts = path.split("/")
    teacher = parts[:5] == _TEACHER
    if not teacher and parts[:4] != _LIVE:
        return False
    try:
        identity = handler.authenticated_replica()
        if identity is None:
            handler.error(401, "auth.required", "valid Session required")
            return True
        service = handler.server.live
        if teacher:
            _teacher(handler, service, identity.principal_id, parts[5:])
        else:
            _live(handler, service, identity, parts[4:])
    except LessonNotFound as error:
        handler.error(404, "lesson.not_found", str(error))
    except MessageTooLarge as error:
        handler.error(413, "lesson.message_too_large", str(error))
    except LessonError as error:
        handler.error(400, "lesson.invalid", str(error))
    return True


def _teacher(handler: PicoRequestHandler, service: LiveService, teacher: str, rest: list[str]) -> None:
    if rest == [] and handler.command == "GET":
        handler.send_json(200, {"lessons": [
            {**run.value(), "seats": [seat.value() for seat in service.broker.seats(run.run_id)]}
            for run in service.of_teacher(teacher)
        ]}, (("Cache-Control", "no-store"),))
    elif rest == [] and handler.command == "POST":
        handler.send_json(201, {"lesson": service.start(teacher, handler.read_json()).value()})
    elif len(rest) == 2 and rest[1] == "end" and handler.command == "POST":
        handler.send_json(200, {"lesson": service.end(teacher, unquote(rest[0])).value()})
    else:
        handler.error(405, "method.not_allowed", "method not allowed")


def _live(handler: PicoRequestHandler, service: LiveService, identity: AuthenticatedReplica, rest: list[str]) -> None:
    if rest == [] and handler.command == "GET":
        handler.send_json(200, {"lessons": [run.value() for run in service.of_student(identity.principal_id)]},
                          (("Cache-Control", "no-store"),))
        return
    if len(rest) != 2 or not rest[0] or rest[1] not in ("events", "messages"):
        handler.error(404, "route.not_found", "route not found")
        return
    run, seat = _role(service, identity, unquote(rest[0]))
    if rest[1] == "events" and handler.command == "GET":
        _stream(handler, service, run, seat)
    elif rest[1] == "messages" and handler.command == "POST":
        body = handler.read_json()
        if not isinstance(body, Mapping) or not isinstance(body.get("message"), Mapping):
            raise LessonError("body must carry a message object")
        if seat is not None:
            if set(body) != {"message"}:
                raise LessonError("a student posts only a message")
            service.broker.from_student(run.run_id, seat, body["message"])
            handler.send_json(202, {"delivered": True})
            return
        if set(body) != {"to", "message"} or not isinstance(body["to"], Mapping):
            raise LessonError("a teacher posts a message to a seat")
        to = Seat(
            require_non_blank_text(body["to"].get("principalId"), "to.principalId", error_type=LessonError),
            require_non_blank_text(body["to"].get("replicaId"), "to.replicaId", error_type=LessonError),
        )
        handler.send_json(202, {"delivered": service.broker.from_teacher(run.run_id, to, body["message"])})
    else:
        handler.error(405, "method.not_allowed", "method not allowed")


def _role(service: LiveService, identity: AuthenticatedReplica, run_id: str) -> tuple[LessonRun, Seat | None]:
    """教这个班的是老师（seat 为 None），在这个班里的是学生的一个座位。"""
    try:
        return service.teaching(identity.principal_id, run_id), None
    except LessonNotFound:
        return service.attending(identity.principal_id, run_id), Seat(identity.principal_id, identity.replica_id)


def _stream(handler: PicoRequestHandler, service: LiveService, run: LessonRun, seat: Seat | None) -> None:
    box = service.broker.open(run.run_id, seat)
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        handler.end_headers()
        handler.wfile.write(b": connected\n\n")
        handler.wfile.flush()
        while not box.overflowed.is_set():
            try:
                event = box.events.get(timeout=HEARTBEAT_SECONDS)
            except queue.Empty:
                handler.wfile.write(b": heartbeat\n\n")
                handler.wfile.flush()
                continue
            if event is None:
                break
            handler.wfile.write(b"data: " + event.encode("utf-8") + b"\n\n")
            handler.wfile.flush()
    except (ConnectionError, BrokenPipeError, OSError):
        pass
    finally:
        handler.close_connection = True
        if box.overflowed.is_set():
            logger.warning("live stream fell behind; closing it so the client reconnects")
        service.broker.close(box)
