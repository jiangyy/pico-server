"""Live classroom routes (/api/v1/live/*): podium sync, event streams, participation, and playground relay."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from picopg.server.api.lesson_contract import LESSON_ERRORS, parse_seat, read_object
from picopg.server.domains.live.broker import Mailbox, Seat, Shown
from picopg.server.domains.live.runs import LessonError, LessonRun
from picopg.server.domains.live.service import LessonNotFound, LiveService, NotTheTeacher
from picopg.server.platform.http.context import HttpExchange, ReplicaIdentity
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.guards import require_authenticated
from picopg.server.platform.http.router import Router
from picopg.server.platform.validation import is_int, require_non_blank_text

#: 这么久没有消息就写一行注释：断掉的连接在写的时候才发现。
HEARTBEAT_SECONDS: float = 15
#: 全班跟着看的课要早一点知道谁断了：客户端两次多没等到心跳就当作断线。
LESSON_HEARTBEAT_SECONDS: float = 5

Params = Mapping[str, str]


def _resolve_role(
    service: LiveService, identity: ReplicaIdentity, run_id: str
) -> tuple[LessonRun, Seat | None]:
    """教这个班的是老师（seat 为 None），在这个班里的是学生的一个座位。"""
    try:
        return service.teaching(identity.principal_id, run_id), None
    except LessonNotFound:
        return (
            service.attending(identity.principal_id, run_id),
            Seat(identity.principal_id, identity.replica_id),
        )


def build_live_router(service: LiveService) -> Router:
    router = Router(error_map=LESSON_ERRORS)

    def role(req: HttpExchange, params: Params) -> tuple[LessonRun, Seat | None]:
        return _resolve_role(service, require_authenticated(req), params["run_id"])

    def presented(req: HttpExchange, params: Params) -> LessonRun:
        return service.presenting(require_authenticated(req).principal_id, params["run_id"])

    def attended(req: HttpExchange, params: Params) -> tuple[LessonRun, Seat]:
        run, seat = role(req, params)
        if run.lesson is None or seat is None:
            raise NotTheTeacher("invalid classroom role")
        return run, seat

    def list_attended(req: HttpExchange, _params: Params) -> None:
        student = require_authenticated(req).principal_id
        lessons = [run.value() for run in service.of_student(student)]
        req.send_no_store_json(200, {"lessons": lessons})

    def claim_podium(req: HttpExchange, params: Params) -> None:
        """老师的页面接手这节课：回答此刻的样子，刷新后照它接着讲。"""
        run = presented(req, params)
        req.read_json()
        presenter = service.views.claim(run.run_id)
        _, parts = service.views.since(run.run_id, 0)
        req.send_bytes(200, f'{{"presenter":"{presenter}","parts":{parts}}}'.encode())

    def write_view(req: HttpExchange, params: Params) -> None:
        """写下变了的几片。"""
        run = presented(req, params)
        body = req.read_json()
        if (
            not isinstance(body, Mapping)
            or set(body) != {"presenter", "seq", "parts"}
            or not isinstance(body["parts"], Mapping)
        ):
            raise LessonError("body must contain presenter, seq and parts")
        seq, parts = body["seq"], body["parts"]
        if not is_int(seq):
            raise LessonError("seq must be an integer")
        showcase = parts.get("showcase")
        if isinstance(showcase, Mapping) and showcase.get("author") not in service.roster(run):
            raise LessonError("a showcase comes from a student of this class")
        presenter = require_non_blank_text(body["presenter"], "presenter", error_type=LessonError)
        if service.views.write(run.run_id, presenter, seq, parts):
            service.broker.shown(run.run_id)
        req.send_json(200, {"seq": seq})

    def get_design(req: HttpExchange, params: Params) -> None:
        run, _ = role(req, params)
        req.send_bytes(200, service.design(run))

    def raise_hand(req: HttpExchange, params: Params) -> None:
        run, seat = attended(req, params)
        hand = require_non_blank_text(read_object(req).get("hand"), "hand", error_type=LessonError)
        result = service.views.raise_hand(run.run_id, seat, hand)
        service.broker.hands_changed(run.run_id, seat)
        req.send_no_store_json(200, result)

    def report(req: HttpExchange, params: Params) -> None:
        run, seat = attended(req, params)
        req.send_no_store_json(200, service.views.report(run.run_id, seat, read_object(req)))

    def observe(req: HttpExchange, params: Params) -> None:
        run, seat = role(req, params)
        if run.lesson is None or seat is not None:
            raise NotTheTeacher("invalid classroom role")
        body = read_object(req)
        offset = body.get("offset", 0)
        if not is_int(offset) or offset < 0:
            raise LessonError("invalid observation offset")
        seats = service.broker.seats(run.run_id)
        result = service.views.observe(run.run_id, seats, offset, body.get("known"))
        result.update(
            runId=run.run_id,
            versionId=run.lesson.version_id,
            roster=service.roster(run),
        )
        req.send_no_store_json(200, result)

    def post_message(req: HttpExchange, params: Params) -> None:
        run, seat = role(req, params)
        if run.lesson is not None:
            raise HttpError(403, "lesson.forbidden", "a shared lesson carries no messages")
        body = req.read_json()
        if not isinstance(body, Mapping) or not isinstance(body.get("message"), Mapping):
            raise LessonError("body must carry a message object")
        if seat is not None:
            if set(body) != {"message"}:
                raise LessonError("a student posts only a message")
            service.broker.from_student(run.run_id, seat, body["message"])
            req.send_json(202, {"delivered": True})
            return
        if set(body) != {"to", "message"} or not isinstance(body["to"], Mapping):
            raise LessonError("a teacher posts a message to a seat")
        to = parse_seat(body["to"], prefix="to.")
        delivered = service.broker.from_teacher(run.run_id, to, body["message"])
        req.send_json(202, {"delivered": delivered})

    def stream_events(req: HttpExchange, params: Params) -> None:
        run, seat = role(req, params)
        box = service.broker.open(run.run_id, seat)
        try:
            # 挂上信箱以前就下了课，等不到那一声结束：挂上以后再认一次。
            role(req, params)
            if run.lesson is None:
                _stream_mailbox(req, box, HEARTBEAT_SECONDS, on_shown=None)
            else:
                _stream_shared_lesson(req, service, box)
        finally:
            service.broker.close(box)

    def list_released(req: HttpExchange, _params: Params) -> None:
        student = require_authenticated(req).principal_id
        lessons = [run.value() for run in service.released(student)]
        req.send_no_store_json(200, {"lessons": lessons})

    def get_released(req: HttpExchange, params: Params) -> None:
        student = require_authenticated(req).principal_id
        req.send_no_store_json(200, service.released_examples(student, params["run_id"]))

    router.get("/api/v1/live", list_attended)
    router.get("/api/v1/live/released", list_released)
    router.get("/api/v1/live/{run_id}/released", get_released)
    router.post("/api/v1/live/{run_id}/present", claim_podium)
    router.post("/api/v1/live/{run_id}/view", write_view)
    router.get("/api/v1/live/{run_id}/design", get_design)
    router.post("/api/v1/live/{run_id}/hand", raise_hand)
    router.post("/api/v1/live/{run_id}/report", report)
    router.post("/api/v1/live/{run_id}/observe", observe)
    router.post("/api/v1/live/{run_id}/messages", post_message)
    router.get("/api/v1/live/{run_id}/events", stream_events)
    return router


def _stream_shared_lesson(req: HttpExchange, service: LiveService, box: Mailbox) -> None:
    run_id, seat = box.run_id, box.seat
    heartbeat = min(HEARTBEAT_SECONDS, LESSON_HEARTBEAT_SECONDS)
    #: 这一路已经送到第几版：一连上从 0 起，送的就是整份。
    sent = 0
    connection: str | None = None

    if seat is None:
        if service.views.hands(run_id):
            box.shown()
    else:
        if req.headers.get("X-Pico-Participation") == "1":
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
        _stream_mailbox(req, box, heartbeat, on_shown=render_shown)
    finally:
        if connection and seat:
            service.views.disconnect(run_id, seat, connection)


def _stream_mailbox(
    req: HttpExchange,
    box: Mailbox,
    heartbeat: float,
    on_shown: Callable[[], str] | None,
) -> None:
    def render(event: str | Shown | None) -> str | None:
        if not isinstance(event, Shown):
            return event
        box.taking()
        return None if on_shown is None else on_shown()

    req.stream_sse(
        box.events,
        box.overflowed,
        heartbeat_seconds=heartbeat,
        render_event=render,
        overflow_warning="live stream fell behind; closing it so the client reconnects",
    )
