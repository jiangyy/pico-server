from __future__ import annotations

import json
import select
import socket
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from picopg.server.ai.budget import AiLimited, current_background, current_principal
from picopg.server.ai.step import step_request
from picopg.server.ai.model import ClientGone, CourseAiError, client_gone
from picopg.server.learner import due, for_coach, for_course
from picopg.server.replication import ResponseSent, logger

if TYPE_CHECKING:
    from picopg.server.app import PicoRequestHandler


def dispatch_ai(handler: PicoRequestHandler, path: str) -> bool:
    """AI 只有一个路由：POST /api/v1/ai/step，按 prompt 的名字分派（见 step.py）。"""
    if path != "/api/v1/ai/step":
        return False
    _guarded(handler, "ai step", lambda: _step(handler))
    return True


def _guarded(handler: PicoRequestHandler, label: str, body: Callable[[], None]) -> None:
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


def _step(handler: PicoRequestHandler) -> None:
    principal = _permitted(handler)
    if principal is None:
        return
    name, prompt, course, parsed = step_request(handler.read_json())
    # 关了 AI 的作业在收时不答：由服务端按作业判定，客户端不用（也没法）声明自己在做哪份作业。
    closed = handler.server.assignments.without_ai(principal, None if course is None else course.playground_id)
    if closed is not None:
        handler.error(403, "ai.closed_by_assignment", f"做「{closed.title}」时不能用 AI")
        return
    service = getattr(handler.server, prompt.service)
    if service is None:
        handler.error(503, "ai.unavailable", f"prompt {name} is not configured")
        return
    course_id = None if course is None else course.playground_id
    if prompt.tools and prompt.learner:
        learner = _learner(handler, principal, course_id)
    elif prompt.process:
        learner = _process(handler, principal, course_id)
    else:
        learner = None
    client_gone.set(lambda: _disconnected(handler))
    current_background.set(name.startswith("coach."))
    run = lambda on_text: prompt.run(service, course, parsed, on_text, learner)  # noqa: E731
    if "application/x-ndjson" in (handler.headers.get("Accept") or ""):
        _stream(handler, run)
    else:
        handler.send_json(200, {"turn": run(None)}, (("Cache-Control", "no-store"),))


def _process(handler: PicoRequestHandler, principal: str, course: str | None) -> dict[str, object] | None:
    """助教读的那一片过程画像：本课的概念他以前怎么教的。算不出来时照常回答，只是不带。"""
    if course is None:
        return None
    try:
        profile = handler.server.learners.profile(principal)
        text = for_coach(profile, course, handler.server.lessons.knowledge())
        return None if text is None else {"process": text}
    except Exception:
        logger.exception("learner process failed")
        return None


def _stream(handler: PicoRequestHandler, run: Callable[[Callable[[str], None] | None], dict[str, object]]) -> None:
    """一行一个 JSON：正文片段 {"text"} 随模型到达，最后一行是这一步 {"turn"}，失败时是 {"error"}。
    响应头发出后不能再改状态码，所以中途失败也写成一行。"""
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    # nginx 默认攒满缓冲区才转发；这个头让它逐行放行。
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.close_connection = True

    def line(value: dict[str, object]) -> None:
        handler.wfile.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        handler.wfile.flush()

    try:
        turn = run(lambda text: line({"text": text}))
    except (BrokenPipeError, ConnectionResetError, ClientGone):
        raise ResponseSent() from None
    except CourseAiError as error:
        line({"error": {"code": "ai.reply.invalid", "message": str(error)}})
        raise ResponseSent() from None
    except AiLimited as error:
        line({"error": {"code": "ai.limited", "message": str(error)}})
        raise ResponseSent() from None
    except Exception:
        logger.exception("ai step stream failed")
        line({"error": {"code": "server.failure", "message": "server failure"}})
        raise ResponseSent() from None
    line({"turn": turn})
    raise ResponseSent()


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


def _learner(handler: PicoRequestHandler, principal: str, course: str | None) -> dict[str, object] | None:
    """学生画像：课程里只给本课相关的部分，导师给全部。算不出来时照常回答，只是不带画像。"""
    try:
        profile = handler.server.learners.profile(principal)
        now = datetime.now(timezone.utc)
        if course is None:
            return {**profile, "due": due(profile, now)}
        return for_course(profile, course, handler.server.lessons.knowledge(), now)
    except Exception:
        logger.exception("learner profile failed")
        return None
