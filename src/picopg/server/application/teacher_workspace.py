"""Teacher workspace application service: aggregates classroom, assignments, submissions, review, learner, and AI."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone

from picopg.replica import Position, ReplicaLogStore
from picopg.server.application.student_submissions import detail_value
from picopg.server.domains.ai.access import AiAccess
from picopg.server.domains.ai.agent import CourseAgent
from picopg.server.domains.ai.context import AiCallContext, bind_ai_context
from picopg.server.domains.assignments.model import AssignmentRevision
from picopg.server.domains.assignments.protocol import teacher_value
from picopg.server.domains.assignments.service import AssignmentService
from picopg.server.domains.classroom.roster import ClassRosterRepository
from picopg.server.domains.content.lessons import LessonIndex
from picopg.server.domains.content.releases import PlaygroundPublisher
from picopg.server.domains.learner import LearnerProfiles, for_course
from picopg.server.domains.review.comments import CommentError, CommentPublisher
from picopg.server.domains.review.drafts import ReviewDrafts
from picopg.server.domains.submissions.reader import Submission, SubmissionReader, distinct
from picopg.server.domains.submissions.views import summary_value

logger = logging.getLogger("picopg.server")


class StudentNotInClassError(LookupError):
    pass


class TeacherAiNotPermittedError(PermissionError):
    pass


def assignment_overview(
    revision: AssignmentRevision,
    submissions: Iterable[Submission],
    reviewed: Callable[[Submission], bool],
) -> dict[str, object]:
    """每个被布置的学生：交了没有、最后一次交的是哪份、迟没迟、批了没有。"""
    mine = [item for item in distinct(submissions) if item.assignment_id == revision.assignment_id]
    students = []
    for student in revision.assignees:
        own = [item for item in mine if item.principal_id == student]
        accepted = [item for item in own if item.status == "completed"]
        last = accepted[-1] if accepted else None
        entry: dict[str, object] = {
            "principalId": student,
            "status": _submission_status(own, last),
            "attempts": len(accepted),
        }
        if last is not None:
            entry["requestRecordId"] = last.request.record_id
            entry["late"] = last.late
            entry["reviewed"] = reviewed(last)
            if last.submitted_at is not None:
                entry["submittedAt"] = last.submitted_at
            if last.received_at is not None:
                entry["receivedAt"] = last.received_at
        elif own and own[-1].status == "failed":
            entry["message"] = own[-1].message
        students.append(entry)
    return {**teacher_value(revision), "students": students}


def _submission_status(own: list[Submission], last: Submission | None) -> str:
    if last is not None:
        return "late" if last.late else "submitted"
    if any(item.status == "requested" for item in own):
        return "pending"
    return "rejected" if own else "missing"


class TeacherWorkspaceService:
    """Single orchestration facade for all teacher-facing classroom, assignment, and review workflows."""

    def __init__(
        self,
        *,
        store: ReplicaLogStore,
        class_rosters: ClassRosterRepository,
        playgrounds: PlaygroundPublisher,
        lessons: LessonIndex,
        learners: LearnerProfiles,
        assignments: AssignmentService,
        submissions: SubmissionReader,
        comments: CommentPublisher,
        review_drafts: ReviewDrafts,
        ai_access: AiAccess,
        course_agent: CourseAgent | None,
    ) -> None:
        self._store = store
        self._class_rosters = class_rosters
        self._playgrounds = playgrounds
        self._lessons = lessons
        self._learners = learners
        self._assignments = assignments
        self._submissions = submissions
        self._comments = comments
        self._review_drafts = review_drafts
        self._ai_access = ai_access
        self._course_agent = course_agent

    def is_teacher(self, principal_id: str) -> bool:
        return bool(self._class_rosters.directory().classes_of(principal_id))

    def classes_with_profiles(self, teacher: str) -> list[dict[str, object]]:
        directory = self._class_rosters.directory()
        return [
            {
                "classId": roster.class_id,
                "students": [
                    {"principalId": student, "profile": self._safe_profile(student)}
                    for student in sorted(roster.students)
                ],
            }
            for roster in directory.classes_of(teacher)
        ]

    def student_activity(self, teacher: str, student_id: str) -> list[dict[str, object]]:
        students = self._class_rosters.directory().students_of(teacher)
        if student_id not in students:
            raise StudentNotInClassError("student is not in your classes")
        return self._learners.activity(student_id)

    def available_courses(self) -> list[dict[str, object]]:
        return [
            {
                "playgroundId": release.playground_id,
                "versionId": release.version_id,
                "title": release.title or release.playground_id,
                "assignable": self._assignments.submittable(release.playground_id),
            }
            for release in self._playgrounds.catalog()
        ]

    def list_assignments(self, teacher: str) -> list[dict[str, object]]:
        classes = self._class_rosters.directory().classes_of(teacher)
        revisions = self._assignments.of_classes(roster.class_id for roster in classes)
        students = {student for revision in revisions for student in revision.assignees}
        submissions = self._submissions.list_for_principals(students)

        def is_reviewed(submission: Submission) -> bool:
            return any(
                comment.submission_request == submission.request
                for comment in self._comments.comments(
                    submission.principal_id, submission.playground_id
                )
            )

        ordered = sorted(revisions, key=lambda item: item.opens_at, reverse=True)
        return [assignment_overview(revision, submissions, is_reviewed) for revision in ordered]

    def publish_assignment(self, teacher: str, body: object) -> dict[str, object]:
        return teacher_value(self._assignments.publish(teacher, body))

    def revise_assignment(
        self, teacher: str, assignment_id: str, body: object
    ) -> dict[str, object]:
        return teacher_value(self._assignments.revise(teacher, assignment_id, body))

    def list_submissions(self, teacher: str) -> list[dict[str, object]]:
        students = self._class_rosters.directory().students_of(teacher)
        return [summary_value(item) for item in self._submissions.list_for_principals(students)]

    def submission_detail(self, teacher: str, request_record_id: str) -> dict[str, object]:
        submission = self._submission_of(teacher, request_record_id)
        return detail_value(self._store, self._comments, submission)

    def add_submission_comment(
        self, teacher: str, request_record_id: str, body: object
    ) -> Position:
        submission = self._submission_of(teacher, request_record_id)
        if not isinstance(body, dict) or "text" not in body:
            raise CommentError("comment body must contain text")
        extra = {key: value for key, value in body.items() if key != "text"}
        return self._comments.add_submission(
            submission.principal_id,
            submission.playground_id,
            teacher,
            body["text"],
            submission.submission_id,
            submission.request,
            submission.revision,
            extra,
        )

    def draft_ai_comment(self, teacher: str, request_record_id: str) -> str:
        submission = self._submission_of(teacher, request_record_id)
        # 和学生用 AI 同一道门：名单与预算都按老师算。
        agent = self._course_agent
        if agent is None or not self._ai_access.allows(teacher):
            raise TeacherAiNotPermittedError("AI is not enabled for this teacher")
        source = detail_value(self._store, self._comments, submission)["source"]
        release = next(
            (
                item
                for item in self._playgrounds.catalog()
                if item.playground_id == submission.playground_id
            ),
            None,
        )
        learner = for_course(
            self._learners.profile(submission.principal_id),
            submission.playground_id,
            self._lessons.knowledge(),
            datetime.now(timezone.utc),
        )
        with bind_ai_context(AiCallContext(principal_id=teacher, background=False)):
            return agent.draft_comment(
                submission.playground_id,
                "" if release is None else release.version_id,
                str(source),
                learner,
            )

    def get_review_draft(self, teacher: str, request_record_id: str) -> dict[str, object] | None:
        submission = self._submission_of(teacher, request_record_id)
        draft = self._review_drafts.get(teacher, submission.request.record_id)
        return None if draft is None else draft.value()

    def save_review_draft(
        self, teacher: str, request_record_id: str, body: object
    ) -> dict[str, object]:
        submission = self._submission_of(teacher, request_record_id)
        if not isinstance(body, Mapping) or set(body) != {"comments"}:
            raise CommentError("body must contain comments")
        saved = self._review_drafts.save(teacher, submission.request.record_id, body["comments"])
        return saved.value()

    def publish_review_draft(self, teacher: str, request_record_id: str) -> int:
        submission = self._submission_of(teacher, request_record_id)
        request = submission.request.record_id
        draft = self._review_drafts.get(teacher, request)
        if draft is None or not draft.items:
            raise CommentError("there is nothing to publish")
        positions = self._comments.publish(
            submission.principal_id,
            submission.playground_id,
            teacher,
            submission.submission_id,
            submission.request,
            submission.revision,
            draft.items,
            draft.id,
        )
        self._review_drafts.clear(teacher, request, draft)
        return len(positions)

    def _submission_of(self, teacher: str, request_record_id: str) -> Submission:
        students = self._class_rosters.directory().students_of(teacher)
        return self._submissions.get_for(request_record_id, students)

    def _safe_profile(self, student: str) -> dict[str, object] | None:
        """某个学生的画像算不出来时只缺他一个。"""
        try:
            return self._learners.profile(student)
        except Exception:
            logger.exception("learner profile failed")
            return None
