from __future__ import annotations

import json
import select
import socket
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from picopg.server.ai.agent import MAX_CONTENT
from picopg.server.ai.budget import AiLimited, current_background, current_principal
from picopg.server.ai.prompt import ANSWERS, TURNS, Course, Prompt, ai_request
from picopg.server.ai.model import ClientGone, CourseAiError, client_gone
from picopg.server.learner import due, for_coach, for_course
from picopg.server.replication import ResponseSent, logger

if TYPE_CHECKING:
    from picopg.server.app import PicoRequestHandler


def dispatch_ai(handler: PicoRequestHandler, path: str) -> bool:
    """POST /api/v1/ai/answer 一问一答；/turn 带工具的一轮，响应一行一帧；/reply 交回一帧的回信。"""
    route = {"/api/v1/ai/answer": _answer, "/api/v1/ai/turn": _turn, "/api/v1/ai/reply": _reply}.get(path)
    if route is None:
        return False
    _guarded(handler, lambda: route(handler))
    return True


def _guarded(handler: PicoRequestHandler, body: Callable[[], None]) -> None:
    """AI 接口共同的外壳：只收 POST；请求不对是 400，模型答得不合格是 502，其余意外是 500。"""
    try:
        if handler.command != "POST":
            handler.error(405, "method.not_allowed", "method not allowed")
            return
        body()
    except ValueError as error:
        handler.error(400, "ai.request.invalid", str(error))
    except CourseAiError as error:
        handler.error(502, "ai.reply.invalid", str(error))
    except AiLimited as error:
        handler.error(429, "ai.limited", str(error))
    except ClientGone:
        # 没有人在等回答：不写响应，关掉连接。
        handler.close_connection = True


def _answer(handler: PicoRequestHandler) -> None:
    asked = _asked(handler, ANSWERS)
    if asked is None:
        return
    prompt, service, course, parsed, principal = asked
    learner = _process(handler, principal, course) if prompt.process else None
    handler.send_json(200, {"value": prompt.run(service, course, parsed, learner)}, (("Cache-Control", "no-store"),))


def _turn(handler: PicoRequestHandler) -> None:
    """模型每想一步之前都重新查作业与额度：一轮可能跨过老师收回 AI 的那一刻。"""
    asked = _asked(handler, TURNS)
    if asked is None:
        return
    prompt, service, course, parsed, principal = asked
    task = prompt.run(service, course, parsed, _learner(handler, principal, course))
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    # nginx 默认攒满缓冲区才转发；这个头让它逐行放行。
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.close_connection = True

    def line(frame: dict[str, object] | None) -> None:
        handler.wfile.write((b"" if frame is None else json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + b"\n")
        handler.wfile.flush()

    # 响应头发出后不能再改状态码：中途失败写成一帧。
    failed: str | None = None
    try:
        with closing(service.model.turn(task)) as frames:
            for frame in frames:
                if frame is not None and frame["type"] == "step":
                    closed = _closed(handler, principal, course)
                    if closed is not None:
                        failed = closed
                        break
                line(frame)
    except (BrokenPipeError, ConnectionResetError, ClientGone):
        raise ResponseSent() from None
    except (CourseAiError, AiLimited) as error:
        failed = str(error)
    except Exception:
        logger.exception("ai turn failed")
        failed = "server failure"
    if failed is not None:
        line({"type": "failed", "message": failed})
    raise ResponseSent()


def _reply(handler: PicoRequestHandler) -> None:
    """key 随帧只发给那一轮的浏览器，认得它就是那一轮的人。"""
    if _permitted(handler) is None:
        return
    body = handler.read_json()
    if not isinstance(body, dict) or set(body) != {"key", "reply"} or not isinstance(body["key"], str) or not isinstance(body["reply"], dict):
        raise ValueError("body must contain key and reply")
    notes, content = body["reply"].get("notes", []), body["reply"].get("content", "")
    if (set(body["reply"]) - {"notes", "content"} or not isinstance(content, str) or len(content) > MAX_CONTENT
            or not isinstance(notes, list) or not all(isinstance(note, str) and len(note) <= MAX_CONTENT for note in notes)):
        raise ValueError("reply is invalid")
    agent = handler.server.course_agent
    if agent is None or not agent.model.reply(body["key"], body["reply"]):
        handler.error(410, "ai.turn.ended", "this turn has ended")
        return
    handler.send_json(200, {})


def _asked(handler: PicoRequestHandler, prompts: Mapping[str, Prompt]) -> tuple[Prompt, object, Course | None, object, str] | None:
    """谁、用哪个 prompt、问了什么；不能答时写好响应并给 None。"""
    principal = _permitted(handler)
    if principal is None:
        return None
    name, prompt, course, parsed = ai_request(prompts, handler.read_json())
    closed = _closed(handler, principal, course)
    if closed is not None:
        handler.error(403, "ai.closed_by_assignment", closed)
        return None
    service = getattr(handler.server, prompt.service)
    if service is None:
        handler.error(503, "ai.unavailable", f"prompt {name} is not configured")
        return None
    client_gone.set(lambda: _disconnected(handler))
    current_background.set(name.startswith("coach."))
    return prompt, service, course, parsed, principal


def _closed(handler: PicoRequestHandler, principal: str, course: Course | None) -> str | None:
    """关了 AI 的作业在收时不答：由服务端按作业判定，客户端不用（也没法）声明自己在做哪份作业。"""
    assignment = handler.server.assignments.without_ai(principal, None if course is None else course.playground_id)
    return None if assignment is None else f"做「{assignment.title}」时不能用 AI"


def _process(handler: PicoRequestHandler, principal: str, course: Course | None) -> dict[str, object] | None:
    """助教读的那一片过程画像：本课的概念他以前怎么教的。算不出来时照常回答，只是不带。"""
    if course is None:
        return None
    try:
        profile = handler.server.learners.profile(principal)
        text = for_coach(profile, course.playground_id, handler.server.lessons.knowledge())
        return None if text is None else {"process": text}
    except Exception:
        logger.exception("learner process failed")
        return None


def _disconnected(handler: PicoRequestHandler) -> bool:
    """请求体已经读完：连接上变得可读而读不到字节，就是客户端关了连接。"""
    connection = handler.connection
    try:
        readable, _, _ = select.select([connection], [], [], 0)
        return bool(readable) and connection.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _permitted(handler: PicoRequestHandler) -> str | None:
    """允许时返回提问的学生。"""
    replica = handler.authenticated_replica()
    if replica is None:
        handler.error(401, "auth.required", "valid Session required")
        return None
    if not handler.server.ai_access.allows(replica.principal_id):
        handler.error(403, "ai.not_permitted", "AI is not enabled for this principal")
        return None
    # 放行与记账在每一次模型调用时做（一次请求可能调用几次模型）：这里只记下是谁在用。
    current_principal.set(replica.principal_id)
    return replica.principal_id


def _learner(handler: PicoRequestHandler, principal: str, course: Course | None) -> dict[str, object] | None:
    """学生画像：课程里只给本课相关的部分，导师给全部。算不出来时照常回答，只是不带画像。"""
    try:
        profile = handler.server.learners.profile(principal)
        now = datetime.now(timezone.utc)
        if course is None:
            return {**profile, "due": due(profile, now)}
        return for_course(profile, course.playground_id, handler.server.lessons.knowledge(), now)
    except Exception:
        logger.exception("learner profile failed")
        return None
