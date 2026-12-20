"""Live-lesson routes: teacher management, shared-lesson state sync, and playground message relay."""

from __future__ import annotations

import json
import queue
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote

from picopg.server.common.validation import require_non_blank_text
from picopg.server.live.broker import Mailbox, MessageTooLarge, Seat, Shown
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
_LIVE_ACTIONS = frozenset(("events", "messages", "design", "present", "view", "report", "observe", "hand"))
_NO_STORE = (("Cache-Control", "no-store"),)

#: 这么久没有消息就写一行注释：断掉的连接在写的时候才发现。
HEARTBEAT_SECONDS: float = 15
#: 全班跟着看的课要早一点知道谁断了：客户端两次多没等到心跳就当作断线。
LESSON_HEARTBEAT_SECONDS: float = 5


def dispatch_live(handler: PicoRequestHandler, path: str) -> bool:
    parts = path.split("/")
    is_teacher_route = parts[:5] == _TEACHER
    if not is_teacher_route and parts[:4] != _LIVE:
        return False
    try:
        identity = handler.authenticated_replica()
        if identity is None:
            handler.error(401, "auth.required", "valid Session required")
            return True
        service = handler.server.live
        if is_teacher_route:
            _dispatch_teacher(handler, service, identity.principal_id, parts[5:])
        else:
            _dispatch_live(handler, service, identity, parts[4:])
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


# ---------------------------------------------------------------------------
# 1. 教师专属路由：/api/v1/teacher/lessons/...
# ---------------------------------------------------------------------------


def _dispatch_teacher(
    handler: PicoRequestHandler,
    service: LiveService,
    teacher: str,
    rest: list[str],
) -> None:
    method = handler.command
    if rest == []:
        if method == "GET":
            lessons = [
                {**run.value(), "seats": [seat.value() for seat in service.broker.seats(run.run_id)]}
                for run in service.of_teacher(teacher)
            ]
            handler.send_json(200, {"lessons": lessons}, _NO_STORE)
            return
        if method == "POST":
            handler.send_json(201, {"lesson": service.start(teacher, handler.read_json()).value()})
            return
    elif rest == ["work"] and method == "GET":
        handler.send_json(200, {"lessons": service.history(teacher)}, _NO_STORE)
        return
    elif rest and rest[0] == "published":
        if _dispatch_published(handler, service, teacher, rest[1:]):
            return
    elif len(rest) == 2:
        if _dispatch_teacher_run(handler, service, teacher, unquote(rest[0]), rest[1]):
            return
    handler.error(405, "method.not_allowed", "method not allowed")


def _dispatch_published(
    handler: PicoRequestHandler,
    service: LiveService,
    teacher: str,
    tail: list[str],
) -> bool:
    method = handler.command
    if tail == []:
        if method == "GET":
            lessons = [lesson.value() for lesson in service.published(teacher)]
            handler.send_json(200, {"lessons": lessons}, _NO_STORE)
            return True
        if method == "POST":
            published = service.publish(teacher, handler.read_json())
            handler.send_json(201, {"lesson": published.value()})
            return True
        return False
    if len(tail) == 1:
        lesson_id = unquote(tail[0])
        if method == "GET":
            _send_json_bytes(handler, service.published_package(teacher, lesson_id))
            return True
        if method == "DELETE":
            body = handler.read_json()
            if not isinstance(body, dict) or set(body) != {"versionId"}:
                raise LessonError("expected versionId")
            version = require_non_blank_text(body["versionId"], "versionId", error_type=LessonError)
            service.withdraw(teacher, lesson_id, version)
            handler.send_json(200, {"lessonId": lesson_id})
            return True
    return False


def _dispatch_teacher_run(
    handler: PicoRequestHandler,
    service: LiveService,
    teacher: str,
    run_id: str,
    action: str,
) -> bool:
    method = handler.command
    if action == "design" and method == "GET":
        _send_json_bytes(handler, service.teacher_design(teacher, run_id))
        return True
    if action == "end" and method == "POST":
        handler.send_json(200, {"lesson": service.end(teacher, run_id).value()})
        return True
    if action in ("work", "collect", "resolve") and method == "POST":
        body, target = _read_teacher_action_body(handler, service)
        if action == "work":
            _handle_teacher_work(handler, service, teacher, run_id, body)
        elif action == "resolve":
            result = _handle_teacher_resolve(service, teacher, run_id, target, body)
            handler.send_json(200, result, _NO_STORE)
        else:
            result = _handle_teacher_collect(service, teacher, run_id, target, body)
            handler.send_json(200, result, _NO_STORE)
        return True
    return False


def _read_teacher_action_body(
    handler: PicoRequestHandler,
    service: LiveService,
) -> tuple[dict, Seat | None]:
    body = handler.read_json()
    if not isinstance(body, dict) or service.work is None:
        raise LessonError("invalid work request")
    target = _parse_seat(body["seat"]) if "seat" in body else None
    return body, target


def _handle_teacher_work(
    handler: PicoRequestHandler,
    service: LiveService,
    teacher: str,
    run_id: str,
    body: dict,
) -> None:
    assert service.work is not None
    run = service.archived(teacher, run_id)
    if body == {"design": True}:
        _send_json_bytes(handler, service.design(run))
        return
    if not body:
        result: dict = {"batches": service.work.list(run)}
    elif isinstance(body.get("id"), str) and type(body.get("index")) is int:
        result = service.work.read(run, body["id"], body["index"])
    else:
        raise LessonError("invalid work reference")
    handler.send_json(200, result, _NO_STORE)


def _handle_teacher_resolve(
    service: LiveService,
    teacher: str,
    run_id: str,
    target: Seat | None,
    body: dict,
) -> dict:
    service.presenting(teacher, run_id)
    if not target or not isinstance(body.get("hand"), str):
        raise LessonError("missing hand")
    service.views.resolve(run_id, target, body["hand"])
    service.broker.hands_changed(run_id, target)
    return {}


def _handle_teacher_collect(
    service: LiveService,
    teacher: str,
    run_id: str,
    target: Seat | None,
    body: dict,
) -> dict:
    assert service.work is not None
    run = service.presenting(teacher, run_id)
    slide = require_non_blank_text(body.get("slide"), "slide", error_type=LessonError)
    if target is None and body.get("all") is not True:
        raise LessonError("specify a seat or the whole class")
    captured = service.views.collect(run_id, service.roster(run), target, slide)
    service.teaching(teacher, run_id)
    return service.work.save(run, teacher, captured)


# ---------------------------------------------------------------------------
# 2. 课堂实时路由：/api/v1/live/...（明确区分共享 Lesson 与 Playground）
# ---------------------------------------------------------------------------


def _dispatch_live(
    handler: PicoRequestHandler,
    service: LiveService,
    identity: AuthenticatedReplica,
    rest: list[str],
) -> None:
    if rest == [] and handler.command == "GET":
        lessons = [run.value() for run in service.of_student(identity.principal_id)]
        handler.send_json(200, {"lessons": lessons}, _NO_STORE)
        return
    if len(rest) != 2 or not rest[0] or rest[1] not in _LIVE_ACTIONS:
        handler.error(404, "route.not_found", "route not found")
        return

    run_id, action = unquote(rest[0]), rest[1]
    if action in ("present", "view"):
        run = service.presenting(identity.principal_id, run_id)
        _handle_podium(handler, service, run, action)
        return

    run, seat = _resolve_role(service, identity, run_id)
    if action in ("report", "observe", "hand"):
        _handle_shared_participation(handler, service, run, seat, action)
    elif action == "design":
        if handler.command != "GET":
            handler.error(405, "method.not_allowed", "method not allowed")
            return
        _send_json_bytes(handler, service.design(run))
    elif action == "events":
        if handler.command != "GET":
            handler.error(405, "method.not_allowed", "method not allowed")
            return
        if run.lesson is None:
            _stream_playground(handler, service, run, seat)
        else:
            _stream_shared_lesson(handler, service, run, seat)
    elif action == "messages":
        _handle_playground_message(handler, service, run, seat)


def _handle_podium(
    handler: PicoRequestHandler,
    service: LiveService,
    run: LessonRun,
    action: str,
) -> None:
    """老师的页面接手这节课（回答此刻的样子，刷新后照它接着讲），或者写下变了的几片。"""
    if handler.command != "POST":
        handler.error(405, "method.not_allowed", "method not allowed")
        return
    run_id = run.run_id
    body = handler.read_json()
    if action == "present":
        presenter = service.views.claim(run_id)
        _, parts = service.views.since(run_id, 0)
        _send_json_bytes(handler, f'{{"presenter":"{presenter}","parts":{parts}}}'.encode())
        return
    if (
        not isinstance(body, Mapping)
        or set(body) != {"presenter", "seq", "parts"}
        or not isinstance(body["parts"], Mapping)
    ):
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


def _handle_shared_participation(
    handler: PicoRequestHandler,
    service: LiveService,
    run: LessonRun,
    seat: Seat | None,
    action: str,
) -> None:
    if run.lesson is None or (seat is None) != (action == "observe"):
        raise NotTheTeacher("invalid classroom role")
    if handler.command != "POST":
        handler.error(405, "method.not_allowed", "method not allowed")
        return
    body = handler.read_json()
    if not isinstance(body, dict):
        raise LessonError("expected object")
    if action == "hand":
        assert seat is not None
        hand = require_non_blank_text(body.get("hand"), "hand", error_type=LessonError)
        result = service.views.raise_hand(run.run_id, seat, hand)
        service.broker.hands_changed(run.run_id, seat)
    elif action == "report":
        assert seat is not None
        result = service.views.report(run.run_id, seat, body)
    else:
        offset = body.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise LessonError("invalid observation offset")
        result = service.views.observe(
            run.run_id,
            service.broker.seats(run.run_id),
            offset,
            body.get("known"),
        )
        result.update(
            runId=run.run_id,
            versionId=run.lesson.version_id,
            roster=service.roster(run),
        )
    handler.send_json(200, result, _NO_STORE)


def _handle_playground_message(
    handler: PicoRequestHandler,
    service: LiveService,
    run: LessonRun,
    seat: Seat | None,
) -> None:
    if run.lesson is not None:
        handler.error(403, "lesson.forbidden", "a shared lesson carries no messages")
        return
    if handler.command != "POST":
        handler.error(405, "method.not_allowed", "method not allowed")
        return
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
    to = _parse_seat(body["to"], prefix="to.")
    delivered = service.broker.from_teacher(run.run_id, to, body["message"])
    handler.send_json(202, {"delivered": delivered})


# ---------------------------------------------------------------------------
# 3. SSE 事件流：拆分 Playground 透传流与共享 Lesson 状态流，共享底层传输泵
# ---------------------------------------------------------------------------


def _stream_playground(
    handler: PicoRequestHandler,
    service: LiveService,
    run: LessonRun,
    seat: Seat | None,
) -> None:
    box = service.broker.open(run.run_id, seat)
    try:
        _pump_sse(handler, box, HEARTBEAT_SECONDS, on_shown=None)
    finally:
        service.broker.close(box)


def _stream_shared_lesson(
    handler: PicoRequestHandler,
    service: LiveService,
    run: LessonRun,
    seat: Seat | None,
) -> None:
    run_id = run.run_id
    box = service.broker.open(run_id, seat)
    heartbeat = min(HEARTBEAT_SECONDS, LESSON_HEARTBEAT_SECONDS)
    #: 这一路已经送到第几版：一连上从 0 起，送的就是整份。
    sent = 0
    connection: str | None = None

    if seat is None:
        if service.views.hands(run_id):
            box.shown()
    else:
        if handler.headers.get("X-Pico-Participation") == "1":
            connection = service.views.connect(run_id, seat)
        box.shown()

    def render_shown() -> str:
        nonlocal sent
        if seat is None:
            return json.dumps({"hands": service.views.hands(run_id)})
        online = json.dumps(service.broker.teacher_online(run_id))
        whole = json.dumps(sent == 0)
        sent, parts = service.views.since(run_id, sent, seat)
        payload = f'{{"view":{{"whole":{whole},"teacher":{online},"parts":{parts}}}}}'
        if connection:
            about = json.dumps({
                "connection": connection,
                "version": service.views.mark(run_id, sent),
                "hand": service.views.hand(run_id, seat),
            })
            payload = about[:-1] + "," + payload[1:]
        return payload

    try:
        _pump_sse(handler, box, heartbeat, on_shown=render_shown)
    finally:
        if connection and seat:
            service.views.disconnect(run_id, seat, connection)
        service.broker.close(box)


def _pump_sse(
    handler: PicoRequestHandler,
    box: Mailbox,
    heartbeat: float,
    on_shown: Callable[[], str] | None,
) -> None:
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
                if on_shown is None:
                    continue
                event = on_shown()
            handler.wfile.write(b"data: " + event.encode("utf-8") + b"\n\n")
            handler.wfile.flush()
    except (ConnectionError, BrokenPipeError, OSError):
        pass
    finally:
        handler.close_connection = True
        if box.overflowed.is_set():
            logger.warning("live stream fell behind; closing it so the client reconnects")


# ---------------------------------------------------------------------------
# 4. 辅助函数
# ---------------------------------------------------------------------------


def _parse_seat(raw: object, prefix: str = "") -> Seat:
    if not isinstance(raw, Mapping):
        raise LessonError("expected seat")
    return Seat(
        require_non_blank_text(raw.get("principalId"), f"{prefix}principalId", error_type=LessonError),
        require_non_blank_text(raw.get("replicaId"), f"{prefix}replicaId", error_type=LessonError),
    )


def _resolve_role(
    service: LiveService,
    identity: AuthenticatedReplica,
    run_id: str,
) -> tuple[LessonRun, Seat | None]:
    """教这个班的是老师（seat 为 None），在这个班里的是学生的一个座位。"""
    try:
        return service.teaching(identity.principal_id, run_id), None
    except LessonNotFound:
        return (
            service.attending(identity.principal_id, run_id),
            Seat(identity.principal_id, identity.replica_id),
        )


def _send_json_bytes(handler: PicoRequestHandler, body: bytes) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)
