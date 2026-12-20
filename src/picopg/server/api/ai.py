"""AI endpoints (/api/v1/ai/*).

/answer 一问一答；/turn 带工具的一轮，响应一行一帧；/reply 交回一帧的回信。
请求不对是 400，模型答得不合格是 502。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from picopg.server.domains.ai.access import AiAccess
from picopg.server.domains.ai.agent import MAX_CONTENT
from picopg.server.domains.ai.budget import AiLimited
from picopg.server.domains.ai.context import AiCallContext, bind_ai_context
from picopg.server.domains.ai.model import ClientGone, CourseAiError
from picopg.server.domains.ai.prompt import (
    ANSWERS,
    TURNS,
    AiServices,
    Course,
    Prompt,
    ai_request,
)
from picopg.server.domains.assignments.service import AssignmentService
from picopg.server.domains.content.lessons import LessonIndex
from picopg.server.domains.learner import LearnerProfiles, due, for_coach, for_course
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.guards import require_authenticated
from picopg.server.platform.http.router import Router

logger = logging.getLogger("picopg.server")


@dataclass(frozen=True, slots=True)
class _Asked:
    prompt: Prompt
    service: Any
    course: Course | None
    parsed: object
    context: AiCallContext

    @property
    def principal(self) -> str:
        assert self.context.principal_id is not None
        return self.context.principal_id


def build_ai_router(
    *,
    ai_access: AiAccess,
    services: AiServices,
    assignments: AssignmentService,
    learners: LearnerProfiles,
    lessons: LessonIndex,
) -> Router:
    router = Router(
        error_map={
            CourseAiError: (502, "ai.reply.invalid"),
            AiLimited: (429, "ai.limited"),
            ValueError: (400, "ai.request.invalid"),
        }
    )

    def require_ai_principal(req: HttpExchange) -> str:
        identity = require_authenticated(req)
        if not ai_access.allows(identity.principal_id):
            raise HttpError(403, "ai.not_permitted", "AI is not enabled for this principal")
        return identity.principal_id

    def closed_by_assignment(principal: str, course: Course | None) -> str | None:
        """关了 AI 的作业在收时不答：由服务端按作业判定，客户端不用（也没法）声明自己在做哪份作业。"""
        active = assignments.without_ai(principal, None if course is None else course.playground_id)
        return None if active is None else f"做「{active.title}」时不能用 AI"

    def asked(req: HttpExchange, prompts: Mapping[str, Prompt]) -> _Asked:
        """谁、用哪个 prompt、问了什么。"""
        principal = require_ai_principal(req)
        name, prompt, course, parsed = ai_request(prompts, req.read_json())
        closed = closed_by_assignment(principal, course)
        if closed is not None:
            raise HttpError(403, "ai.closed_by_assignment", closed)
        service = services.resolve(prompt.service)
        if service is None:
            raise HttpError(503, "ai.unavailable", f"prompt {name} is not configured")
        # 放行与记账在每一次模型调用时做（一次请求可能调用几次模型）：这里只记下是谁在用。
        context = AiCallContext(
            principal_id=principal,
            background=name.startswith("coach."),
            is_client_gone=req.is_client_disconnected,
        )
        return _Asked(prompt, service, course, parsed, context)

    def process_of(principal: str, course: Course | None) -> dict[str, object] | None:
        """助教读的那一片过程画像：本课的概念他以前怎么教的。算不出来时照常回答，只是不带。"""
        if course is None:
            return None
        try:
            text = for_coach(
                learners.profile(principal), course.playground_id, lessons.knowledge()
            )
            return None if text is None else {"process": text}
        except Exception:
            logger.exception("learner process failed")
            return None

    def profile_of(principal: str, course: Course | None) -> dict[str, object] | None:
        """学生画像：课程里只给本课相关的部分，导师给全部。算不出来时照常回答，只是不带画像。"""
        try:
            profile = learners.profile(principal)
            now = datetime.now(timezone.utc)
            if course is None:
                return {**profile, "due": due(profile, now)}
            return for_course(profile, course.playground_id, lessons.knowledge(), now)
        except Exception:
            logger.exception("learner profile failed")
            return None

    def handle_answer(req: HttpExchange, _params: Mapping[str, str]) -> None:
        ask = asked(req, ANSWERS)
        learner = process_of(ask.principal, ask.course) if ask.prompt.process else None
        try:
            with bind_ai_context(ask.context):
                value = ask.prompt.run(ask.service, ask.course, ask.parsed, learner)
        except ClientGone:
            # 没有人在等回答：不写响应，关掉连接。
            req.close_without_response()
            return
        req.send_no_store_json(200, {"value": value})

    def handle_turn(req: HttpExchange, _params: Mapping[str, str]) -> None:
        """模型每想一步之前都重新查作业与额度：一轮可能跨过老师收回 AI 的那一刻。"""
        ask = asked(req, TURNS)
        learner = profile_of(ask.principal, ask.course)
        task = ask.prompt.run(ask.service, ask.course, ask.parsed, learner)
        write_line = req.open_ndjson_stream()
        # 响应头发出后不能再改状态码：中途失败写成一帧。
        failed: str | None = None
        try:
            with bind_ai_context(ask.context), closing(ask.service.model.turn(task)) as frames:
                for frame in frames:
                    if frame is not None and frame["type"] == "step":
                        failed = closed_by_assignment(ask.principal, ask.course)
                        if failed is not None:
                            break
                    write_line(frame)
        except (BrokenPipeError, ConnectionResetError, ClientGone):
            return
        except (CourseAiError, AiLimited) as error:
            failed = str(error)
        except Exception:
            logger.exception("ai turn failed")
            failed = "server failure"
        if failed is not None:
            write_line({"type": "failed", "message": failed})

    def handle_reply(req: HttpExchange, _params: Mapping[str, str]) -> None:
        """key 随帧只发给那一轮的浏览器，认得它就是那一轮的人。"""
        require_ai_principal(req)
        key, reply = _reply_body(req.read_json())
        agent = services.course_agent
        if agent is None or not agent.model.reply(key, reply):
            raise HttpError(410, "ai.turn.ended", "this turn has ended")
        req.send_json(200, {})

    router.post("/api/v1/ai/answer", handle_answer)
    router.post("/api/v1/ai/turn", handle_turn)
    router.post("/api/v1/ai/reply", handle_reply)
    return router


def _reply_body(body: object) -> tuple[str, dict[str, object]]:
    if (
        not isinstance(body, dict)
        or set(body) != {"key", "reply"}
        or not isinstance(body["key"], str)
        or not isinstance(body["reply"], dict)
    ):
        raise ValueError("body must contain key and reply")
    reply = body["reply"]
    notes, content = reply.get("notes", []), reply.get("content", "")
    if (
        set(reply) - {"notes", "content"}
        or not isinstance(content, str)
        or len(content) > MAX_CONTENT
        or not isinstance(notes, list)
        or not all(isinstance(note, str) and len(note) <= MAX_CONTENT for note in notes)
    ):
        raise ValueError("reply is invalid")
    return body["key"], reply
