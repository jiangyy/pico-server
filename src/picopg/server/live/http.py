"""Live-lesson routes: the teacher opens and ends a lesson; both sides hold an event stream and post messages."""

from __future__ import annotations

import json
import queue
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote

from picopg.server.common.validation import require_non_blank_text
from picopg.server.live.broker import MessageTooLarge, Seat, Shown
from picopg.server.live.published import LessonConflict
from picopg.server.live.runs import LessonError, LessonRun
from picopg.server.live.service import LessonInClass, LessonNotFound, LiveService, NotTheTeacher
from picopg.server.live.view import NotPresenting, StaleConnection, Unclaimed, ViewTooLarge
from picopg.server.playgrounds.packages import PackageError
from picopg.server.replication import logger

if TYPE_CHECKING:
    from picopg.server.app import PicoRequestHandler
    from picopg.server.auth.model import AuthenticatedReplica

_TEACHER = ["", "api", "v1", "teacher", "lessons"]
_LIVE = ["", "api", "v1", "live"]
#: 这么久没有消息就写一行注释：断掉的连接在写的时候才发现。
HEARTBEAT_SECONDS: float = 15
#: 全班跟着看的课要早一点知道谁断了：客户端两次多没等到心跳就当作断线。
LESSON_HEARTBEAT_SECONDS: float = 5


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
    except PackageError:
        handler.error(404, "lesson.missing", "work unavailable")
    except LessonNotFound as error:
        handler.error(404, "lesson.not_found", str(error))
    except LessonInClass as error:
        handler.error(409, "lesson.in_class", str(error))
    except LessonConflict as error:
        handler.error(409, "lesson.conflict", str(error))
    except MessageTooLarge as error:
        handler.error(413, "lesson.message_too_large", str(error))
    except NotTheTeacher as error:
        handler.error(403, "lesson.forbidden", str(error))
    except NotPresenting as error:
        handler.error(409, "lesson.superseded", str(error))
    except StaleConnection as error:
        handler.error(409, "lesson.reconnected", str(error))
    except Unclaimed as error:
        handler.error(409, "lesson.unclaimed", str(error))
    except ViewTooLarge as error:
        handler.error(413, "lesson.view_too_large", str(error))
    except LessonError as error:
        handler.error(400, "lesson.invalid", str(error))
    return True


def _teacher(handler: PicoRequestHandler, service: LiveService, teacher: str, rest: list[str]) -> None:
    if rest == [] and handler.command == "GET":
        handler.send_json(200, {"lessons": [
            {**run.value(), "seats": [seat.value() for seat in service.broker.seats(run.run_id)]}
            for run in service.of_teacher(teacher)
        ]}, (("Cache-Control", "no-store"),))
    elif len(rest) == 2 and rest[1] == "design" and rest[0] != "published" and handler.command == "GET":
        _send_text(handler, service.teacher_design(teacher, unquote(rest[0])))
    elif rest == ["work"] and handler.command == "GET":
        handler.send_json(200, {"lessons": service.history(teacher)}, (("Cache-Control", "no-store"),))
    elif rest == ["published"] and handler.command == "GET":
        handler.send_json(200, {"lessons": [lesson.value() for lesson in service.published(teacher)]}, (("Cache-Control", "no-store"),))
    elif rest == ["published"] and handler.command == "POST":
        handler.send_json(201, {"lesson": service.publish(teacher, handler.read_json()).value()})
    elif len(rest) == 2 and rest[0] == "published" and handler.command == "GET":
        _send_text(handler, service.published_package(teacher, unquote(rest[1])))
    elif len(rest) == 2 and rest[0] == "published" and handler.command == "DELETE":
        body = handler.read_json()
        if not isinstance(body, dict) or set(body) != {"versionId"}:
            raise LessonError("expected versionId")
        version = require_non_blank_text(body["versionId"], "versionId", error_type=LessonError)
        service.withdraw(teacher, unquote(rest[1]), version)
        handler.send_json(200, {"lessonId": unquote(rest[1])})
    elif rest == [] and handler.command == "POST":
        handler.send_json(201, {"lesson": service.start(teacher, handler.read_json()).value()})
    elif len(rest) == 2 and rest[1] in ("work", "collect", "resolve") and handler.command == "POST":
        body = handler.read_json()
        if not isinstance(body, dict) or service.work is None:
            raise LessonError("invalid work request")
        run_id = unquote(rest[0])
        target = None
        if "seat" in body:
            seat = body["seat"]
            if not isinstance(seat, dict):
                raise LessonError("expected seat")
            target = Seat(require_non_blank_text(seat.get("principalId"), "principalId", error_type=LessonError),
                          require_non_blank_text(seat.get("replicaId"), "replicaId", error_type=LessonError))
        if rest[1] == "work":
            run = service.archived(teacher, run_id)
            if body == {"design": True}:
                _send_text(handler, service.design(run))
                return
            if not body:
                result = {"batches": service.work.list(run)}
            elif isinstance(body.get("id"), str) and type(body.get("index")) is int:
                result = service.work.read(run, body["id"], body["index"])
            else:
                raise LessonError("invalid work reference")
        elif rest[1] == "resolve":
            run = service.presenting(teacher, run_id)
            if not target or not isinstance(body.get("hand"), str):
                raise LessonError("missing hand")
            service.views.resolve(run_id, target, body["hand"])
            service.broker.hands_changed(run_id, target)
            result = {}
        else:
            run = service.presenting(teacher, run_id)
            slide = require_non_blank_text(body.get("slide"), "slide", error_type=LessonError)
            if target is None and body.get("all") is not True:
                raise LessonError("specify a seat or the whole class")
            captured = service.views.collect(run_id, service.roster(run), target, slide)
            service.teaching(teacher, run_id)
            result = service.work.save(run, teacher, captured)
        handler.send_json(200, result, (("Cache-Control", "no-store"),))
    elif len(rest) == 2 and rest[1] == "end" and handler.command == "POST":
        handler.send_json(200, {"lesson": service.end(teacher, unquote(rest[0])).value()})
    else:
        handler.error(405, "method.not_allowed", "method not allowed")


def _live(handler: PicoRequestHandler, service: LiveService, identity: AuthenticatedReplica, rest: list[str]) -> None:
    if rest == [] and handler.command == "GET":
        handler.send_json(200, {"lessons": [run.value() for run in service.of_student(identity.principal_id)]},
                          (("Cache-Control", "no-store"),))
        return
    if len(rest) != 2 or not rest[0] or rest[1] not in ("events", "messages", "design", "present", "view", "report", "observe", "hand"):
        handler.error(404, "route.not_found", "route not found")
        return
    if rest[1] in ("present", "view"):
        _present(handler, service, service.presenting(identity.principal_id, unquote(rest[0])), rest[1])
        return
    run, seat = _role(service, identity, unquote(rest[0]))
    if rest[1] in ("report", "observe", "hand"):
        if run.lesson is None or (seat is None) != (rest[1] == "observe"):
            raise NotTheTeacher("invalid classroom role")
        if handler.command != "POST":
            handler.error(405, "method.not_allowed", "method not allowed")
            return
        body = handler.read_json()
        if not isinstance(body, dict):
            raise LessonError("expected object")
        if rest[1] == "hand":
            hand = require_non_blank_text(body.get("hand"), "hand", error_type=LessonError)
            result = service.views.raise_hand(run.run_id, seat, hand)
            service.broker.hands_changed(run.run_id, seat)
        elif seat is not None:
            result = service.views.report(run.run_id, seat, body)
        else:
            offset = body.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise LessonError("invalid observation offset")
            result = service.views.observe(run.run_id, service.broker.seats(run.run_id), offset, body.get("known"))
            result.update(runId=run.run_id, versionId=run.lesson.version_id, roster=service.roster(run))
        handler.send_json(200, result, (("Cache-Control", "no-store"),))
        return
    if rest[1] == "design":
        if handler.command != "GET":
            handler.error(405, "method.not_allowed", "method not allowed")
            return
        _send_text(handler, service.design(run))
        return
    if rest[1] == "messages" and run.lesson is not None:
        handler.error(403, "lesson.forbidden", "a shared lesson carries no messages")
        return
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


def _present(handler: PicoRequestHandler, service: LiveService, run: LessonRun, route: str) -> None:
    """老师的页面接手这节课（回答此刻的样子，刷新后照它接着讲），或者写下变了的几片。"""
    if handler.command != "POST":
        handler.error(405, "method.not_allowed", "method not allowed")
        return
    run_id = run.run_id
    body = handler.read_json()
    if route == "present":
        presenter = service.views.claim(run_id)
        _, parts = service.views.since(run_id, 0)
        _send_text(handler, f'{{"presenter":"{presenter}","parts":{parts}}}'.encode())
        return
    if not isinstance(body, Mapping) or set(body) != {"presenter", "seq", "parts"} or not isinstance(body["parts"], Mapping):
        raise LessonError("body must contain presenter, seq and parts")
    seq = body["seq"]
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise LessonError("seq must be an integer")
    showcase = body["parts"].get("showcase")
    if isinstance(showcase, Mapping) and showcase.get("author") not in service.roster(run):
        raise LessonError("a showcase comes from a student of this class")
    presenter = require_non_blank_text(body["presenter"], "presenter", error_type=LessonError)
    if service.views.write(run_id, presenter, seq, body["parts"]):
        service.broker.shown(run_id)
    handler.send_json(200, {"seq": seq})


def _send_text(handler: PicoRequestHandler, body: bytes) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _role(service: LiveService, identity: AuthenticatedReplica, run_id: str) -> tuple[LessonRun, Seat | None]:
    """教这个班的是老师（seat 为 None），在这个班里的是学生的一个座位。"""
    try:
        return service.teaching(identity.principal_id, run_id), None
    except LessonNotFound:
        return service.attending(identity.principal_id, run_id), Seat(identity.principal_id, identity.replica_id)


def _stream(handler: PicoRequestHandler, service: LiveService, run: LessonRun, seat: Seat | None) -> None:
    box = service.broker.open(run.run_id, seat)
    heartbeat = HEARTBEAT_SECONDS if run.lesson is None else min(HEARTBEAT_SECONDS, LESSON_HEARTBEAT_SECONDS)
    #: 这一路已经送到第几版：一连上从 0 起，送的就是整份。
    sent = 0
    connection = None
    if run.lesson is not None and seat is None and service.views.hands(run.run_id):
        box.shown()
    if run.lesson is not None and seat is not None:
        if handler.headers.get("X-Pico-Participation") == "1":
            connection = service.views.connect(run.run_id, seat)
        box.shown()
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        # 反向代理攒着不发，上课的人就一直看着旧的样子。
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        handler.wfile.write(b": connected\n\n")
        handler.wfile.flush()
        while not box.overflowed.is_set():
            try:
                event = box.events.get(timeout=heartbeat)
            except queue.Empty:
                handler.wfile.write(b": heartbeat\n\n")
                handler.wfile.flush()
                continue
            if event is None:
                break
            if isinstance(event, Shown):
                box.taking()
                if run.lesson is None:
                    continue
                if seat is None:
                    event = json.dumps({"hands": service.views.hands(run.run_id)})
                    handler.wfile.write(b"data: " + event.encode() + b"\n\n")
                    handler.wfile.flush()
                    continue
                online = json.dumps(service.broker.teacher_online(run.run_id))
                whole = json.dumps(sent == 0)
                sent, parts = service.views.since(run.run_id, sent, seat)
                event = f'{{"view":{{"whole":{whole},"teacher":{online},"parts":{parts}}}}}'
                if connection:
                    about = json.dumps({"connection": connection, "version": service.views.mark(run.run_id, sent),
                                        "hand": service.views.hand(run.run_id, seat)})
                    event = about[:-1] + "," + event[1:]
            handler.wfile.write(b"data: " + event.encode("utf-8") + b"\n\n")
            handler.wfile.flush()
    except (ConnectionError, BrokenPipeError, OSError):
        pass
    finally:
        handler.close_connection = True
        if box.overflowed.is_set():
            logger.warning("live stream fell behind; closing it so the client reconnects")
        if connection and seat:
            service.views.disconnect(run.run_id, seat, connection)
        service.broker.close(box)
