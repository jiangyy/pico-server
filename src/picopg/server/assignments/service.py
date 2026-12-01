"""Publishing and changing Assignments, and reading their current Revision."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Protocol

from picopg.server.assignments.model import AssignmentRevision
from picopg.server.assignments.protocol import (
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
from picopg.server.classroom.roster import TeachingDirectory
from picopg.server.common.reads import read_after
from picopg.server.common.validation import require_non_blank_text
from picopg.server.playgrounds.releases import PlaygroundRelease
from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord, record_id_of


MAX_TITLE = 120
MAX_INSTRUCTIONS = 4_000
_PUBLISH = frozenset(("classId", "playgroundId", "lectureId", "title", "instructions", "opensAt", "dueAt", "closesAt", "ai"))
_REVISE = frozenset(("title", "instructions", "opensAt", "dueAt", "closesAt", "ai"))


class AssignmentNotFound(AssignmentError):
    pass


class AssignmentConflict(AssignmentError):
    pass


class AssignmentServer(Protocol):
    @property
    def store(self) -> ReplicaLogStore: ...

    def append_and_broadcast(
        self, log_id: str, expected_head: Position | None, records: tuple[ReplicatedRecord, ...]
    ) -> object: ...


class AssignmentService:
    def __init__(
        self,
        server: AssignmentServer,
        directory: Callable[[], TeachingDirectory],
        releases: Callable[[], Iterable[PlaygroundRelease]],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._server = server
        self._store = server.store
        self._directory = directory
        self._releases = releases
        self._clock = clock
        self._lock = threading.Lock()
        self._cursors: dict[str, Position] = {}
        self._revisions: dict[str, AssignmentRevision] = {}

    def publish(self, teacher: str, body: object) -> AssignmentRevision:
        fields = _body(body, _PUBLISH, required=("classId", "playgroundId", "title"))
        class_id = _text(fields["classId"], "classId")
        roster = next((item for item in self._directory().classes_of(teacher) if item.class_id == class_id), None)
        if roster is None:
            raise AssignmentNotFound("class is not yours")
        playground_id = _text(fields["playgroundId"], "playgroundId")
        release = next((item for item in self._releases() if item.playground_id == playground_id), None)
        if release is None:
            raise AssignmentError("playground is not published")
        lecture = fields.get("lectureId")
        now = self._clock()
        revision = _checked(AssignmentRevision(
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
            opens_at=now if fields.get("opensAt") is None else parse_time(fields["opensAt"], "opensAt"),
            due_at=optional_time(fields.get("dueAt"), "dueAt"),
            closes_at=optional_time(fields.get("closesAt"), "closesAt"),
            published_at=time_value(now) or "",
            ai=_flag(fields.get("ai", True)),
        ))
        return self._append(revision)

    def revise(self, teacher: str, assignment_id: str, body: object) -> AssignmentRevision:
        fields = _body(body, _REVISE, required=())
        current = self.latest(assignment_id)
        if current is None or not any(
            item.class_id == current.class_id for item in self._directory().classes_of(teacher)
        ):
            raise AssignmentNotFound("assignment not found")
        changes: dict[str, object] = {"teacher": teacher, "published_at": time_value(self._clock()) or ""}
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
        return self._append(_checked(replace(current, **changes)))

    def latest(self, assignment_id: str) -> AssignmentRevision | None:
        with self._lock:
            return self._current_unlocked().get(assignment_id)

    def without_ai(self, student: str, playground_id: str | None) -> AssignmentRevision | None:
        """此刻在收、关了 AI 的那份作业：给了课程只看这门课的，没给（跨课程的问答）看这个学生所有在收的作业。"""
        now = self._clock()
        with self._lock:
            return next((
                item for item in self._current_unlocked().values()
                if not item.ai and student in item.assignees and item.accepts(now)
                and (playground_id is None or item.playground_id == playground_id)
            ), None)

    def of_classes(self, class_ids: Iterable[str]) -> tuple[AssignmentRevision, ...]:
        wanted = frozenset(class_ids)
        with self._lock:
            return tuple(item for item in self._current_unlocked().values() if item.class_id in wanted)

    def _current_unlocked(self) -> dict[str, AssignmentRevision]:
        for log_id in sorted(self._store.log_ids()):
            class_id = class_of_log(log_id)
            if class_id is None:
                continue
            after = self._cursors.get(log_id)
            for record in read_after(self._store, log_id, after):
                revision = decode_published(record, class_id)
                self._revisions[revision.assignment_id] = revision
                after = record.position
            if after is not None:
                self._cursors[log_id] = after
        return self._revisions

    def _append(self, revision: AssignmentRevision) -> AssignmentRevision:
        with self._lock:
            for other in self._current_unlocked().values():
                if (
                    other.assignment_id != revision.assignment_id
                    and other.playground_id == revision.playground_id
                    and set(other.assignees) & set(revision.assignees)
                    and other.overlaps(revision)
                ):
                    raise AssignmentConflict(f"“{other.title}” is still open for this course")
            log_id = class_assignments_log_id(revision.class_id)
            record = self._write(log_id, published_data(revision))
            published = decode_published(record, revision.class_id)
            self._revisions[published.assignment_id] = published
            self._cursors[log_id] = record.position
            # Feed 是投影：班级 Log 已经是事实，Feed 写到一半也能从它重建。
            for student in published.assignees:
                self._write(feed_log_id(student), assigned_data(published))
            return published

    def _write(self, log_id: str, data: Mapping[str, object]) -> ReplicatedRecord:
        parent = self._store.head(log_id)
        record = ReplicatedRecord(record_id_of(log_id, parent, (), data), log_id, parent, (), data)
        result = self._server.append_and_broadcast(log_id, parent, (record,))
        if getattr(result, "kind", None) != "accepted":
            raise RuntimeError(f"{log_id} changed during a locked append")
        return record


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


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise AssignmentError("ai must be a boolean")
    return value


def _title(value: object) -> str:
    title = _text(value, "title").strip()
    if len(title) > MAX_TITLE:
        raise AssignmentError("title is too long")
    return title


def _instructions(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_INSTRUCTIONS:
        raise AssignmentError("instructions must be text of at most 4000 characters")
    return value


def _text(value: object, name: str) -> str:
    return require_non_blank_text(value, name, error_type=AssignmentError)
