"""Assignment Log IDs and Records: the class Log is the truth, each student's Feed is a rebuildable copy."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone

from picopg.server.domains.assignments.model import AssignmentRevision, LessonSource
from picopg.server.platform.ids import encode_component
from picopg.server.platform.validation import require_non_blank_text
from picopg.replica import ReplicatedRecord


PUBLISHED_KIND = "assignment.published"
ASSIGNED_KIND = "assignment.assigned"
_CLASS_PREFIX = "class/"
_CLASS_SUFFIX = "/assignments"
_FIELDS = frozenset((
    "type", "assignmentId", "teacher", "assignees", "playgroundId", "versionId", "lectureId",
    "title", "instructions", "opensAt", "dueAt", "closesAt", "publishedAt", "ai", "source",
))


class AssignmentError(ValueError):
    pass


def class_assignments_log_id(class_id: str) -> str:
    return f"{_CLASS_PREFIX}{class_id}{_CLASS_SUFFIX}"


def class_of_log(log_id: str) -> str | None:
    if not log_id.startswith(_CLASS_PREFIX) or not log_id.endswith(_CLASS_SUFFIX):
        return None
    class_id = log_id[len(_CLASS_PREFIX):-len(_CLASS_SUFFIX)]
    return class_id if class_id and "/" not in class_id else None


def feed_log_id(principal_id: str) -> str:
    """学生自己的作业 Feed：Server 单写，学生只读。"""
    return f"principal/{encode_component(principal_id, 'principalId')}/assignments"


def parse_time(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise AssignmentError(f"{name} must be an ISO 8601 time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise AssignmentError(f"{name} must be an ISO 8601 time") from error
    if parsed.tzinfo is None:
        raise AssignmentError(f"{name} must carry a time zone")
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as error:
        raise AssignmentError(f"{name} is out of range") from error


def optional_time(value: object, name: str) -> datetime | None:
    return None if value is None else parse_time(value, name)


def time_value(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def published_data(revision: AssignmentRevision) -> dict[str, object]:
    """班级作业 Log 里的一条 Revision；它自己的 Record ID 就是 revision，不写进正文。"""
    return {
        "type": PUBLISHED_KIND,
        "assignmentId": revision.assignment_id,
        "teacher": revision.teacher,
        "assignees": revision.assignees,
        **_task(revision),
    }


def assigned_data(revision: AssignmentRevision) -> dict[str, object]:
    """学生 Feed 里的一条：不带名单和老师，学生只看到自己的作业。"""
    return {
        "type": ASSIGNED_KIND,
        "assignmentId": revision.assignment_id,
        "revision": revision.revision,
        "classId": revision.class_id,
        **_task(revision),
    }


def teacher_value(revision: AssignmentRevision) -> dict[str, object]:
    return {
        "assignmentId": revision.assignment_id,
        "revision": revision.revision,
        "classId": revision.class_id,
        "teacher": revision.teacher,
        "assignees": list(revision.assignees),
        **_task(revision),
    }


def decode_published(record: ReplicatedRecord, class_id: str) -> AssignmentRevision:
    data = record.data
    if not isinstance(data, Mapping) or data.get("type") != PUBLISHED_KIND or not set(data) <= _FIELDS:
        raise AssignmentError("record is not an Assignment Revision")
    assignees = data.get("assignees")
    if not isinstance(assignees, (list, tuple)) or any(not isinstance(item, str) or not item for item in assignees):
        raise AssignmentError("assignees must be an array of Principal IDs")
    lecture = data.get("lectureId")
    ai = data.get("ai", True)
    if not isinstance(ai, bool):
        raise AssignmentError("ai must be a boolean")
    return AssignmentRevision(
        assignment_id=_text(data.get("assignmentId"), "assignmentId"),
        revision=record.id,
        class_id=class_id,
        teacher=_text(data.get("teacher"), "teacher"),
        assignees=tuple(assignees),
        playground_id=_text(data.get("playgroundId"), "playgroundId"),
        version_id=_text(data.get("versionId"), "versionId"),
        lecture_id=None if lecture is None else _text(lecture, "lectureId"),
        title=_text(data.get("title"), "title"),
        instructions=data.get("instructions") if isinstance(data.get("instructions"), str) else "",
        opens_at=parse_time(data.get("opensAt"), "opensAt"),
        due_at=optional_time(data.get("dueAt"), "dueAt"),
        closes_at=optional_time(data.get("closesAt"), "closesAt"),
        published_at=_text(data.get("publishedAt"), "publishedAt"),
        ai=ai,
        source=None if data.get("source") is None else _source(data["source"]),
    )


def _source(value: object) -> LessonSource:
    if not isinstance(value, Mapping):
        raise AssignmentError("source must be an object")
    return LessonSource(
        run_id=_text(value.get("runId"), "source.runId"),
        lesson_id=_text(value.get("lessonId"), "source.lessonId"),
        version_id=_text(value.get("versionId"), "source.versionId"),
    )


def _task(revision: AssignmentRevision) -> dict[str, object]:
    value: dict[str, object] = {
        "playgroundId": revision.playground_id,
        "versionId": revision.version_id,
        "title": revision.title,
        "instructions": revision.instructions,
        "opensAt": time_value(revision.opens_at),
        "dueAt": time_value(revision.due_at),
        "closesAt": time_value(revision.closes_at),
        "publishedAt": revision.published_at,
        "ai": revision.ai,
    }
    if revision.lecture_id is not None:
        value["lectureId"] = revision.lecture_id
    if revision.source is not None:
        value["source"] = {
            "runId": revision.source.run_id,
            "lessonId": revision.source.lesson_id,
            "versionId": revision.source.version_id,
        }
    return value


def _text(value: object, name: str) -> str:
    return require_non_blank_text(value, name, error_type=AssignmentError)
