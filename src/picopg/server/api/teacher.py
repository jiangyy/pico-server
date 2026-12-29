"""Teacher routes (/api/v1/teacher/*): classes, assignments, submissions, reviews, and taught lessons.

每一组路由有自己的错误码，所以各是一张路由表。
"""

from __future__ import annotations

from collections.abc import Mapping

from picopg.replica import InvalidReplicaData
from picopg.server.api.lesson_contract import LESSON_ERRORS, parse_seat, read_object
from picopg.server.application.teacher_workspace import (
    StudentNotInClassError,
    TeacherAiNotPermittedError,
    TeacherWorkspaceService,
)
from picopg.server.domains.ai.budget import AiLimited
from picopg.server.domains.ai.model import CourseAiError
from picopg.server.domains.assignments.protocol import AssignmentError
from picopg.server.domains.assignments.service import (
    AssignmentConflict,
    AssignmentNotFound,
    AssignmentNotSubmittable,
)
from picopg.server.domains.live.runs import LessonError
from picopg.server.domains.live.service import LiveService
from picopg.server.domains.review.comments import CommentError
from picopg.server.domains.submissions.protocol import SubmissionError
from picopg.server.domains.submissions.reader import SubmissionNotFound
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.guards import require_authenticated, require_teacher
from picopg.server.platform.http.router import Router
from picopg.server.platform.validation import require_non_blank_text

Params = Mapping[str, str]


def build_teacher_routers(
    *, workspace: TeacherWorkspaceService, live: LiveService
) -> tuple[Router, ...]:
    return (
        _class_router(workspace),
        _assignment_router(workspace),
        _submission_router(workspace),
        _review_router(workspace),
        _lesson_router(live),
        _work_router(live),
    )


def _teacher(req: HttpExchange) -> str:
    """登录的人。不教班的人看到的是空列表与“不在你的班里”，不用单独拦。"""
    return require_authenticated(req).principal_id


def _class_router(workspace: TeacherWorkspaceService) -> Router:
    router = Router(error_map={StudentNotInClassError: (404, "student.not_found")})

    def get_classes(req: HttpExchange, _params: Params) -> None:
        req.send_no_store_json(200, {"classes": workspace.classes_with_profiles(_teacher(req))})

    def get_student_activity(req: HttpExchange, params: Params) -> None:
        activity = workspace.student_activity(_teacher(req), params["student_id"])
        req.send_no_store_json(200, {"activity": activity})

    router.get("/api/v1/teacher/classes", get_classes)
    router.get("/api/v1/teacher/students/{student_id}/activity", get_student_activity)
    return router


def _assignment_router(workspace: TeacherWorkspaceService) -> Router:
    router = Router(
        error_map={
            AssignmentError: (400, "assignment.invalid"),
            AssignmentNotSubmittable: (400, "assignment.not_submittable"),
            AssignmentNotFound: (404, "assignment.not_found"),
            AssignmentConflict: (409, "assignment.conflict"),
        }
    )

    def get_courses(req: HttpExchange, _params: Params) -> None:
        """能布置的课程。老师不必有学生同步课程目录的权限，有班级就能看。"""
        require_teacher(req, workspace.is_teacher)
        req.send_no_store_json(200, {"courses": workspace.available_courses()})

    def get_assignments(req: HttpExchange, _params: Params) -> None:
        req.send_no_store_json(200, {"assignments": workspace.list_assignments(_teacher(req))})

    def publish_assignment(req: HttpExchange, _params: Params) -> None:
        published = workspace.publish_assignment(_teacher(req), req.read_json())
        req.send_json(201, {"assignment": published})

    def revise_assignment(req: HttpExchange, params: Params) -> None:
        revised = workspace.revise_assignment(
            _teacher(req), params["assignment_id"], req.read_json()
        )
        req.send_json(200, {"assignment": revised})

    router.get("/api/v1/teacher/courses", get_courses)
    router.get("/api/v1/teacher/assignments", get_assignments)
    router.post("/api/v1/teacher/assignments", publish_assignment)
    router.post("/api/v1/teacher/assignments/{assignment_id}", revise_assignment)
    return router


def _submission_router(workspace: TeacherWorkspaceService) -> Router:
    router = Router(
        error_map={
            SubmissionError: (400, "submission.invalid"),
            CommentError: (400, "submission.invalid"),
            InvalidReplicaData: (400, "submission.invalid"),
            TeacherAiNotPermittedError: (403, "ai.not_permitted"),
            SubmissionNotFound: (404, "submission.not_found"),
            AiLimited: (429, "ai.limited"),
            CourseAiError: (502, "ai.reply.invalid"),
        }
    )

    def list_submissions(req: HttpExchange, _params: Params) -> None:
        req.send_no_store_json(200, {"submissions": workspace.list_submissions(_teacher(req))})

    def get_submission(req: HttpExchange, params: Params) -> None:
        detail = workspace.submission_detail(_teacher(req), params["record_id"])
        req.send_no_store_json(200, detail)

    def add_comment(req: HttpExchange, params: Params) -> None:
        position = workspace.add_submission_comment(
            _teacher(req), params["record_id"], req.read_json()
        )
        req.send_json(201, {"position": position.to_value()})

    def draft_comment_with_ai(req: HttpExchange, params: Params) -> None:
        text = workspace.draft_ai_comment(_teacher(req), params["record_id"])
        req.send_no_store_json(200, {"text": text})

    router.get("/api/v1/teacher/submissions", list_submissions)
    router.get("/api/v1/teacher/submissions/{record_id}", get_submission)
    router.post("/api/v1/teacher/submissions/{record_id}/comments", add_comment)
    router.post("/api/v1/teacher/submissions/{record_id}/draft", draft_comment_with_ai)
    return router


def _review_router(workspace: TeacherWorkspaceService) -> Router:
    router = Router(
        error_map={
            CommentError: (400, "review.invalid"),
            SubmissionError: (400, "review.invalid"),
            SubmissionNotFound: (404, "submission.not_found"),
        }
    )

    def get_draft(req: HttpExchange, params: Params) -> None:
        draft = workspace.get_review_draft(_teacher(req), params["record_id"])
        req.send_no_store_json(200, {"draft": draft})

    def save_draft(req: HttpExchange, params: Params) -> None:
        draft = workspace.save_review_draft(_teacher(req), params["record_id"], req.read_json())
        req.send_json(200, {"draft": draft})

    def publish(req: HttpExchange, params: Params) -> None:
        published = workspace.publish_review_draft(_teacher(req), params["record_id"])
        req.send_json(201, {"published": published})

    router.get("/api/v1/teacher/submissions/{record_id}/review", get_draft)
    router.post("/api/v1/teacher/submissions/{record_id}/review", save_draft)
    router.post("/api/v1/teacher/submissions/{record_id}/review/publish", publish)
    return router


def _lesson_router(live: LiveService) -> Router:
    """开课、下课，与老师发布的课。"""
    router = Router(error_map=LESSON_ERRORS)

    def list_running(req: HttpExchange, _params: Params) -> None:
        lessons = [
            {**run.value(), "seats": [seat.value() for seat in live.broker.seats(run.run_id)]}
            for run in live.of_teacher(_teacher(req))
        ]
        req.send_no_store_json(200, {"lessons": lessons})

    def list_taught(req: HttpExchange, _params: Params) -> None:
        lessons = [run.value() for run in live.taught(_teacher(req))]
        req.send_no_store_json(200, {"lessons": lessons})

    def start(req: HttpExchange, _params: Params) -> None:
        req.send_json(201, {"lesson": live.start(_teacher(req), req.read_json()).value()})

    def end(req: HttpExchange, params: Params) -> None:
        req.send_json(200, {"lesson": live.end(_teacher(req), params["run_id"]).value()})

    def get_design(req: HttpExchange, params: Params) -> None:
        req.send_bytes(200, live.teacher_design(_teacher(req), params["run_id"]))

    def list_published(req: HttpExchange, _params: Params) -> None:
        lessons = [lesson.value() for lesson in live.published(_teacher(req))]
        req.send_no_store_json(200, {"lessons": lessons})

    def publish(req: HttpExchange, _params: Params) -> None:
        req.send_json(201, {"lesson": live.publish(_teacher(req), req.read_json()).value()})

    def get_published(req: HttpExchange, params: Params) -> None:
        req.send_bytes(200, live.published_package(_teacher(req), params["lesson_id"]))

    def withdraw(req: HttpExchange, params: Params) -> None:
        teacher = _teacher(req)
        body = req.read_json()
        if not isinstance(body, dict) or set(body) != {"versionId"}:
            raise LessonError("expected versionId")
        version = require_non_blank_text(body["versionId"], "versionId", error_type=LessonError)
        live.withdraw(teacher, params["lesson_id"], version)
        req.send_json(200, {"lessonId": params["lesson_id"]})

    def get_examples(req: HttpExchange, params: Params) -> None:
        run = live.archived(_teacher(req), params["run_id"])
        req.send_no_store_json(200, live.examples(run, draft=req.query_first("draft") == "1"))

    def save_examples(req: HttpExchange, params: Params) -> None:
        live.save_examples(_teacher(req), params["run_id"], req.read_json())
        req.send_no_store_json(200, {})

    def release(req: HttpExchange, params: Params) -> None:
        req.send_no_store_json(200, live.release(_teacher(req), params["run_id"], req.read_json()))

    router.get("/api/v1/teacher/lessons", list_running)
    router.post("/api/v1/teacher/lessons", start)
    router.get("/api/v1/teacher/lessons/taught", list_taught)
    router.get("/api/v1/teacher/lessons/published", list_published)
    router.post("/api/v1/teacher/lessons/published", publish)
    router.get("/api/v1/teacher/lessons/published/{lesson_id}", get_published)
    router.delete("/api/v1/teacher/lessons/published/{lesson_id}", withdraw)
    router.get("/api/v1/teacher/lessons/{run_id}/design", get_design)
    router.post("/api/v1/teacher/lessons/{run_id}/end", end)
    router.get("/api/v1/teacher/lessons/{run_id}/examples", get_examples)
    router.post("/api/v1/teacher/lessons/{run_id}/examples", save_examples)
    router.post("/api/v1/teacher/lessons/{run_id}/release", release)
    return router


def _work_router(live: LiveService) -> Router:
    """课上处理举手、收集成果，课后读收集到的成果。"""
    router = Router(error_map=LESSON_ERRORS)

    def list_taught(req: HttpExchange, _params: Params) -> None:
        req.send_no_store_json(200, {"lessons": live.history(_teacher(req))})

    def resolve_hand(req: HttpExchange, params: Params) -> None:
        run_id = params["run_id"]
        live.presenting(_teacher(req), run_id)
        body = read_object(req)
        seat = parse_seat(body.get("seat"))
        hand = require_non_blank_text(body.get("hand"), "hand", error_type=LessonError)
        live.views.resolve(run_id, seat, hand)
        live.broker.hands_changed(run_id, seat)
        req.send_no_store_json(200, {})

    def collect(req: HttpExchange, params: Params) -> None:
        teacher, run_id = _teacher(req), params["run_id"]
        run = live.presenting(teacher, run_id)
        body = read_object(req)
        seat = parse_seat(body["seat"]) if "seat" in body else None
        slide = require_non_blank_text(body.get("slide"), "slide", error_type=LessonError)
        if seat is None and body.get("all") is not True:
            raise LessonError("specify a seat or the whole class")
        captured = live.views.collect(run_id, live.roster(run), seat, slide)
        # 收集要等学生的设备几秒：存下之前再确认这节课还在上、还是这位老师的。
        live.teaching(teacher, run_id)
        req.send_no_store_json(200, live.collections().save(run, teacher, captured))

    def list_batches(req: HttpExchange, params: Params) -> None:
        run = live.archived(_teacher(req), params["run_id"])
        req.send_no_store_json(200, {"batches": live.collections().list(run)})

    def get_design(req: HttpExchange, params: Params) -> None:
        req.send_bytes(200, live.design(live.archived(_teacher(req), params["run_id"])))

    def get_entry(req: HttpExchange, params: Params) -> None:
        run = live.archived(_teacher(req), params["run_id"])
        raw = params["index"]
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 6):
            raise LessonError("invalid work reference")
        entry = live.collections().read(run, params["batch_id"], int(raw))
        req.send_no_store_json(200, entry)

    run = "/api/v1/teacher/lessons/{run_id}"
    router.get("/api/v1/teacher/lessons/work", list_taught)
    router.post(f"{run}/resolve", resolve_hand)
    router.post(f"{run}/collect", collect)
    router.get(f"{run}/work", list_batches)
    router.get(f"{run}/work/design", get_design)
    router.get(f"{run}/work/{{batch_id}}/entries/{{index}}", get_entry)
    return router
