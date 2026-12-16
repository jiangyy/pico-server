"""Who may open, join and talk in a live lesson."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from picopg.server.classroom.roster import TeachingDirectory
from picopg.server.common.validation import require_non_blank_text
from picopg.server.live.broker import Broker
from picopg.server.live.evidence import Collections
from picopg.server.live.runs import LessonError, LessonRef, LessonRun, LessonRuns
from picopg.server.live.view import LessonViews
from picopg.server.playgrounds.packages import FilePackageStore, PackageError, validate_playground_id, version_id
from picopg.server.playgrounds.releases import PlaygroundRelease


class LessonNotFound(LessonError):
    pass


class NotTheTeacher(LessonError):
    """在这个班里，但不是教这个班的。"""


class LiveService:
    def __init__(
        self,
        runs: LessonRuns,
        broker: Broker,
        directory: Callable[[], TeachingDirectory],
        releases: Callable[[], Iterable[PlaygroundRelease]],
        designs: FilePackageStore | None = None,
        work: Path | None = None,
    ) -> None:
        self.runs = runs
        self.broker = broker
        self._directory = directory
        self._releases = releases
        #: 上过的每一版 Lesson，按内容存：一节课从头到尾、每台设备都读同一份。
        self._designs = designs
        self.views = LessonViews()
        self.work = Collections(work) if work else None

    def start(self, teacher: str, body: object) -> LessonRun:
        if isinstance(body, Mapping) and "design" in body:
            return self._start_lesson(teacher, body)
        if not isinstance(body, Mapping) or not set(body) <= {"classId", "playgroundId", "versionId"} or not {"classId", "playgroundId"} <= set(body):
            raise LessonError("body must contain classId and playgroundId")
        class_id = require_non_blank_text(body["classId"], "classId", error_type=LessonError)
        playground_id = require_non_blank_text(body["playgroundId"], "playgroundId", error_type=LessonError)
        if class_id not in self._taught(teacher):
            raise LessonNotFound("class is not yours")
        release = next((item for item in self._releases() if item.playground_id == playground_id), None)
        if release is None:
            raise LessonError("playground is not published")
        requested_version = body.get("versionId")
        if requested_version is not None:
            version_id = require_non_blank_text(requested_version, "versionId", error_type=LessonError)
            if version_id != release.version_id:
                raise LessonError("playground version is not current")
        else:
            version_id = release.version_id
        return self._opened(class_id, lambda: self.runs.start(class_id, teacher, playground_id, version_id))

    def _start_lesson(self, teacher: str, body: Mapping[str, object]) -> LessonRun:
        if set(body) != {"classId", "design"}:
            raise LessonError("body must contain classId and design")
        class_id = require_non_blank_text(body["classId"], "classId", error_type=LessonError)
        if class_id not in self._taught(teacher):
            raise LessonNotFound("class is not yours")
        if self._designs is None:
            raise LessonError("this server does not keep lessons")
        design = body["design"]
        if not isinstance(design, Mapping) or not isinstance(design.get("slides"), list) or not design["slides"]:
            raise LessonError("design must have slides")
        # 全班都读得到这一份：老师只给自己看的不能在里面。
        if any(not isinstance(slide, Mapping) or "notes" in slide for slide in design["slides"]):
            raise LessonError("design must not carry speaker notes")
        try:
            lesson_id = validate_playground_id(design.get("id"))
        except PackageError as error:
            raise LessonError("design id must be a lowercase slug") from error
        title = require_non_blank_text(design.get("title"), "design.title", error_type=LessonError)
        payload = json.dumps(design, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
        lesson = LessonRef(lesson_id, title, version_id(payload))
        self._designs.put(lesson.lesson_id, lesson.version_id, payload)
        return self._opened(class_id, lambda: self.runs.start_lesson(class_id, teacher, lesson))

    def _opened(self, class_id: str, start: Callable[[], LessonRun]) -> LessonRun:
        """新的一节开了，原来那节的每一路流也要收到下课。"""
        before = self.runs.active(frozenset((class_id,)))
        started = start()
        for run in before:
            self._closed(run.run_id)
        return started

    def _closed(self, run_id: str) -> None:
        self.broker.end(run_id)
        self.views.drop(run_id)

    def design(self, run: LessonRun) -> bytes:
        if run.lesson is None or self._designs is None:
            raise LessonNotFound("this class has no shared lesson")
        return self._designs.read(run.lesson.lesson_id, run.lesson.version_id)

    def presenting(self, principal: str, run_id: str) -> LessonRun:
        """讲这节课的人；在这个班里的学生是 NotTheTeacher，别的人连有这节课都不知道。"""
        try:
            run = self.teaching(principal, run_id)
        except LessonNotFound:
            self.attending(principal, run_id)
            raise NotTheTeacher("only the teacher presents") from None
        if run.lesson is None:
            raise LessonNotFound("this class has no shared lesson")
        return run

    def end(self, teacher: str, run_id: str) -> LessonRun:
        run = self.teaching(teacher, run_id)
        ended = self.runs.end(run)
        self._closed(run_id)
        return ended

    def history(self, teacher: str) -> list[dict]:
        classes = self._taught(teacher)
        if not self.work:
            return []
        return [run.value() for run in sorted(self.runs.all(), key=lambda item: item.started_at, reverse=True)
                if run.lesson and run.class_id in classes and self.work.has_work(run)]

    def archived(self, teacher: str, run_id: str) -> LessonRun:
        run = self.runs.get(run_id)
        if not run or not run.lesson or run.class_id not in self._taught(teacher):
            raise LessonNotFound("lesson not found")
        return run

    def teaching(self, teacher: str, run_id: str) -> LessonRun:
        run = self.runs.get(run_id)
        if run is None or run.ended_at is not None or run.class_id not in self._taught(teacher):
            raise LessonNotFound("lesson not found")
        return run

    def attending(self, student: str, run_id: str) -> LessonRun:
        run = self.runs.get(run_id)
        if run is None or run.ended_at is not None or run.class_id not in self._attended(student):
            raise LessonNotFound("lesson not found")
        return run

    def roster(self, run: LessonRun) -> list[str]:
        return sorted(student for roster in self._directory().rosters if roster.class_id == run.class_id
                      for student in roster.students)

    def of_teacher(self, teacher: str) -> tuple[LessonRun, ...]:
        return self.runs.active(self._taught(teacher))

    def of_student(self, student: str) -> tuple[LessonRun, ...]:
        return self.runs.active(self._attended(student))

    def _taught(self, teacher: str) -> frozenset[str]:
        return frozenset(roster.class_id for roster in self._directory().classes_of(teacher))

    def _attended(self, student: str) -> frozenset[str]:
        return frozenset(roster.class_id for roster in self._directory().rosters if student in roster.students)
