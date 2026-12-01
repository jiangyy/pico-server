"""The teacher's assignment routes: courses to assign, list with overview, publish, change."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import unquote

from picopg.server.assignments.protocol import AssignmentError, teacher_value
from picopg.server.assignments.service import AssignmentConflict, AssignmentNotFound
from picopg.server.submissions.reader import Submission
from picopg.server.teacher.views import assignment_overview

if TYPE_CHECKING:
    from picopg.server.app import PicoRequestHandler

_ROOT = ["", "api", "v1", "teacher", "assignments"]
_COURSES = "/api/v1/teacher/courses"


def dispatch_teacher_assignments(handler: PicoRequestHandler, path: str) -> bool:
    if path == _COURSES:
        _courses(handler)
        return True
    parts = path.split("/")
    if parts[:5] != _ROOT or len(parts) > 6 or (len(parts) == 6 and not parts[5]):
        return False
    try:
        identity = handler.authenticated_replica()
        if identity is None:
            handler.error(401, "auth.required", "valid Session required")
            return True
        teacher = identity.principal_id
        service = handler.server.assignments
        if len(parts) == 6:
            if handler.command != "POST":
                handler.error(405, "method.not_allowed", "method not allowed")
                return True
            revision = service.revise(teacher, unquote(parts[5]), handler.read_json())
            handler.send_json(200, {"assignment": teacher_value(revision)})
            return True
        if handler.command == "POST":
            revision = service.publish(teacher, handler.read_json())
            handler.send_json(201, {"assignment": teacher_value(revision)})
            return True
        if handler.command != "GET":
            handler.error(405, "method.not_allowed", "method not allowed")
            return True
        classes = handler.server.class_rosters.directory().classes_of(teacher)
        revisions = service.of_classes(roster.class_id for roster in classes)
        students = {student for revision in revisions for student in revision.assignees}
        submissions = handler.server.submissions.list_for_principals(students)
        comments = handler.server.comments

        def reviewed(submission: Submission) -> bool:
            return any(
                comment.submission_request == submission.request
                for comment in comments.comments(submission.principal_id, submission.playground_id)
            )

        handler.send_json(200, {"assignments": [
            assignment_overview(revision, submissions, reviewed)
            for revision in sorted(revisions, key=lambda item: item.opens_at, reverse=True)
        ]}, (("Cache-Control", "no-store"),))
    except AssignmentNotFound as error:
        handler.error(404, "assignment.not_found", str(error))
    except AssignmentConflict as error:
        handler.error(409, "assignment.conflict", str(error))
    except AssignmentError as error:
        handler.error(400, "assignment.invalid", str(error))
    return True


def _courses(handler: PicoRequestHandler) -> None:
    """能布置的课程：已发布的课程目录。老师不必有学生同步课程目录的权限，有班级就能看。"""
    identity = handler.authenticated_replica()
    if identity is None or not handler.server.class_rosters.directory().classes_of(identity.principal_id):
        handler.error(401, "auth.required", "valid teacher Session required")
        return
    if handler.command != "GET":
        handler.error(405, "method.not_allowed", "method not allowed")
        return
    handler.send_json(200, {"courses": [
        {"playgroundId": release.playground_id, "versionId": release.version_id, "title": release.title or release.playground_id}
        for release in handler.server.playgrounds.catalog()
    ]}, (("Cache-Control", "no-store"),))
