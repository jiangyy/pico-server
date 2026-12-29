"""Publishing and changing Assignments, and reading their current Revision."""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timezone

from picopg.replica import ReplicatedRecord
from picopg.server.domains.assignments.model import AssignmentRevision, LessonSource
from picopg.server.domains.assignments.protocol import (
    AssignmentError,
    assigned_data,
    class_assignments_log_id,
    class_of_log,
    decode_published,
    feed_log_id,
    optional_time,
    parse_time,
    published_data,
    time_value,
)
from picopg.server.domains.classroom.roster import TeachingDirectory
from picopg.server.domains.content.releases import PlaygroundRelease
from picopg.server.platform.persistence.writer import LogWriter
from picopg.server.platform.persistence.projector import LogCursorProjector
from picopg.server.platform.persistence.reads import read_all
from picopg.server.platform.validation import require_non_blank_text

logger = logging.getLogger("picopg.server")

MAX_TITLE = 120
MAX_INSTRUCTIONS = 4_000
_PUBLISH = frozenset((
    "classId", "playgroundId", "lectureId", "runId", "title",
    "instructions", "opensAt", "dueAt", "closesAt", "ai",
))
_REVISE = frozenset(("title", "instructions", "opensAt", "dueAt", "closesAt", "ai"))


class AssignmentNotFound(AssignmentError):
    pass


class AssignmentConflict(AssignmentError):
    pass


class AssignmentNotSubmittable(AssignmentError):
    """这门课没有配置提交仓库：布置下去，每个学生交的时候都会失败。"""


class AssignmentService:
    def __init__(
        self,
        log: LogWriter,
        directory: Callable[[], TeachingDirectory],
        releases: Callable[[], Iterable[PlaygroundRelease]],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        *,
        submittable: Callable[[str], bool] = lambda _playground_id: True,
        lesson: Callable[[str, str], LessonSource | None] = lambda _class_id, _run_id: None,
    ) -> None:
        self._log = log
        self._store = log.store
        self._directory = directory
        self._releases = releases
        self._clock = clock
        self.submittable = submittable
        #: 按班级和 runId 找那次开课；不是这个班的就当没有。
        self._lesson = lesson
        self._lock = threading.Lock()
        self._projector = LogCursorProjector()
        self._revisions: dict[str, AssignmentRevision] = {}
        # 每个学生的 Feed 里，每份作业最后写的是哪个 Revision；用到时从 Feed 读出。
        self._fed: dict[str, dict[str, str]] = {}
        try:
            with self._lock:
                self._feed_unlocked()
        except Exception:
            logger.exception("cannot complete the assignment feeds")

    def publish(self, teacher: str, body: object) -> AssignmentRevision:
        fields = _body(body, _PUBLISH, required=("classId", "playgroundId", "title"))
        class_id = _text(fields["classId"], "classId")
        roster = next(
            (item for item in self._directory().classes_of(teacher) if item.class_id == class_id),
            None,
        )
        if roster is None:
            raise AssignmentNotFound("class is not yours")
        playground_id = _text(fields["playgroundId"], "playgroundId")
        release = next(
            (item for item in self._releases() if item.playground_id == playground_id),
            None,
        )
        if release is None:
            raise AssignmentError("playground is not published")
        if not self.submittable(playground_id):
            raise AssignmentNotSubmittable("this course has no submission repository")
        source = None
        if fields.get("runId") is not None:
            source = self._lesson(class_id, _text(fields["runId"], "runId"))
            if source is None:
                raise AssignmentNotFound("this class had no such lesson")
        lecture = fields.get("lectureId")
        now = self._clock()
        revision = _checked(
            AssignmentRevision(
                assignment_id=f"a-{secrets.token_hex(6)}",
                revision="",
                class_id=class_id,
                teacher=teacher,
                assignees=tuple(sorted(roster.students)),
                playground_id=playground_id,
                version_id=release.version_id,
                lecture_id=None if lecture is None else _text(lecture, "lectureId"),
                title=_title(fields["title"]),
                instructions=_instructions(fields.get("instructions", "")),
                opens_at=now
                if fields.get("opensAt") is None
                else parse_time(fields["opensAt"], "opensAt"),
                due_at=optional_time(fields.get("dueAt"), "dueAt"),
                closes_at=optional_time(fields.get("closesAt"), "closesAt"),
                published_at=time_value(now) or "",
                ai=_flag(fields.get("ai", True)),
                source=source,
            )
        )
        with self._lock:
            return self._append_unlocked(revision)

    def revise(self, teacher: str, assignment_id: str, body: object) -> AssignmentRevision:
        fields = _body(body, _REVISE, required=())
        changes: dict[str, object] = {
            "teacher": teacher,
            "published_at": time_value(self._clock()) or "",
        }
        if "title" in fields:
            changes["title"] = _title(fields["title"])
        if "instructions" in fields:
            changes["instructions"] = _instructions(fields["instructions"])
        if "opensAt" in fields:
            changes["opens_at"] = parse_time(fields["opensAt"], "opensAt")
        if "dueAt" in fields:
            changes["due_at"] = optional_time(fields["dueAt"], "dueAt")
        if "closesAt" in fields:
            changes["closes_at"] = optional_time(fields["closesAt"], "closesAt")
        if "ai" in fields:
            changes["ai"] = _flag(fields["ai"])
        # 读当前的 Revision 与写下一份之间不放锁：两位老师同时改不同的项，谁都不会盖掉谁。
        with self._lock:
            current = self._current_unlocked().get(assignment_id)
            if current is None or not any(
                item.class_id == current.class_id for item in self._directory().classes_of(teacher)
            ):
                raise AssignmentNotFound("assignment not found")
            return self._append_unlocked(_checked(replace(current, **changes)))

    def latest(self, assignment_id: str) -> AssignmentRevision | None:
        with self._lock:
            return self._current_unlocked().get(assignment_id)

    def current(self) -> Mapping[str, AssignmentRevision]:
        """每份作业此刻的 Revision；要对着一串提交查时读这一份，不逐条去问 latest。"""
        with self._lock:
            return dict(self._current_unlocked())

    def without_ai(self, student: str, playground_id: str | None) -> AssignmentRevision | None:
        """此刻在收、关了 AI 的那份作业：给了课程只看这门课的，没给（跨课程的问答）看这个学生所有在收的作业。"""
        now = self._clock()
        with self._lock:
            return next(
                (
                    item
                    for item in self._current_unlocked().values()
                    if not item.ai
                    and student in item.assignees
                    and item.accepts(now)
                    and (playground_id is None or item.playground_id == playground_id)
                ),
                None,
            )

    def of_classes(self, class_ids: Iterable[str]) -> tuple[AssignmentRevision, ...]:
        wanted = frozenset(class_ids)
        with self._lock:
            return tuple(
                item for item in self._current_unlocked().values() if item.class_id in wanted
            )

    def _current_unlocked(self) -> dict[str, AssignmentRevision]:
        for log_id in sorted(self._store.log_ids()):
            class_id = class_of_log(log_id)
            if class_id is None:
                continue

            def apply_record(record: ReplicatedRecord, cid: str = class_id) -> None:
                revision = decode_published(record, cid)
                self._revisions[revision.assignment_id] = revision

            self._projector.catch_up_log(self._store, log_id, apply_record)
        return self._revisions

    def _append_unlocked(self, revision: AssignmentRevision) -> AssignmentRevision:
        self._feed_unlocked()
        for other in self._current_unlocked().values():
            if (
                other.assignment_id != revision.assignment_id
                and other.playground_id == revision.playground_id
                and set(other.assignees) & set(revision.assignees)
                and other.overlaps(revision)
            ):
                raise AssignmentConflict(f"“{other.title}” is still open for this course")
        log_id = class_assignments_log_id(revision.class_id)
        record = self._log.add(log_id, published_data(revision))
        published = decode_published(record, revision.class_id)
        self._revisions[published.assignment_id] = published
        self._projector.advance(log_id, record.position)
        self._feed_unlocked()
        return published

    def _feed_unlocked(self) -> None:
        """Feed 是投影，班级 Log 才是事实：哪个学生的 Feed 里不是此刻的 Revision 就补上。
        启动时和每次发布前后都做，发布到一半断掉的，剩下的学生也收得到。"""
        for revision in self._current_unlocked().values():
            for student in revision.assignees:
                fed = self._fed.get(student)
                if fed is None:
                    fed = self._fed[student] = {
                        str(record.data["assignmentId"]): str(record.data["revision"])
                        for record in read_all(self._store, feed_log_id(student))
                    }
                if fed.get(revision.assignment_id) != revision.revision:
                    self._log.add(feed_log_id(student), assigned_data(revision))
                    fed[revision.assignment_id] = revision.revision


def _checked(revision: AssignmentRevision) -> AssignmentRevision:
    if revision.due_at is not None and revision.due_at < revision.opens_at:
        raise AssignmentError("dueAt must not be before opensAt")
    if revision.closes_at is not None and revision.closes_at < revision.opens_at:
        raise AssignmentError("closesAt must not be before opensAt")
    if not revision.assignees:
        raise AssignmentError("the class has no students")
    return revision


def _body(body: object, allowed: frozenset[str], *, required: tuple[str, ...]) -> Mapping[str, object]:
    if not isinstance(body, Mapping):
        raise AssignmentError("body must be an object")
    unknown = set(body) - allowed
    if unknown:
        raise AssignmentError(f"unknown field: {min(unknown)}")
    missing = [name for name in required if name not in body]
    if missing:
        raise AssignmentError(f"{missing[0]} is required")
    return body


def _text(value: object, name: str) -> str:
    return require_non_blank_text(value, name, error_type=AssignmentError)


def _title(value: object) -> str:
    title = _text(value, "title").strip()
    if len(title) > MAX_TITLE:
        raise AssignmentError("title is too long")
    return title


def _instructions(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_INSTRUCTIONS:
        raise AssignmentError("instructions must be text of at most 4000 characters")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise AssignmentError("ai must be a boolean")
    return value
